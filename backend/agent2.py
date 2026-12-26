# -*- coding: utf-8 -*-
"""PaperPilot Agent 2.0 —— Planner / Executor / Critic + SSE 流式思考链

设计目标：
  1. 规划-执行-反思三段式，替代原来"一次 tool call 就汇总"的单轮结构；
  2. /agent 改为 SSE 流式：前端能逐条 pop 出思考链，而不是 await 完一次性返回；
  3. Critic 做确定性的页码溯源校验（不靠模型自觉），不通过自动带反馈修订；
  4. 会话级 Memory：最近 N 轮写入 memory/{conversation_id}.json，支持追问；
  5. 工具从 6 个扩到 10 个：新增 search_local / read_pages / python_eval / cite_check。

接入方式（main.py 末尾，详见 README-施工手册 §4）：
    from agent2 import build_agent2_router
    app.include_router(build_agent2_router({
        "cfg": CONFIG,
        "collection": collection,
        "llm": call_llm,                       # 同步 (prompt, is_json=False) -> response
        "llm_stream": call_llm_stream,         # 同步 (messages) -> OpenAI stream
        "legacy_tool": _execute_tool_sync,     # 原 6 个工具的同步执行函数
        "parse_json_loose": parse_json_loose,
        "load_registry": _load_registry,
        "format_rag_context": format_rag_context,
        "is_reference_page": is_reference_page,
        "is_reference_type": is_reference_type,
    }))
    并删除原来的 @app.post("/agent") 处理函数（否则先注册的旧路由会拦截请求）。

说明：所有新配置项都走 cfg.get(key, default)，不改 config.py 也能跑；
      想调参再往 CONFIG 里加同名键即可。
"""
from __future__ import annotations

import ast
import asyncio
import difflib
import json
import math
import os
import re
import statistics
import time
import uuid
from typing import Any, Dict, List

from fastapi import APIRouter
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

# 配置默认值（cfg 里没写时生效）
DEFAULTS = {
    "agent_max_rounds": 3,            # 总生成轮数上限（含首轮；至少留 1 轮修订余量）
    "agent_plan_max_steps": 3,        # 单次规划最多步骤数
    "agent_search_k": 6,              # search_local 返回片段数
    "agent_chunk_chars": 1000,        # 单个片段截断长度（600 会截掉页中后段的关键句，如 warmup_steps=4000）
    "agent_read_pages_max": 6,        # read_pages 最多返回片段数
    "agent_result_preview_chars": 260,
    "agent_memory_dir": "",           # 空 = 登记表同级的 memory/ 目录
    "agent_memory_turns": 6,          # 拼进 prompt 的历史轮数
    "agent_memory_max_turns": 12,     # 落盘保留轮数
    "cite_check_threshold": 0.62,
}

LEGACY_TOOLS = (
    "search_arxiv", "citation_graph", "generate_review",
    "generate_framework", "translate_academic", "future_work",
)

_TOOL_CATALOG = """可用工具（tool 名 + 参数）：
1. search_local(query, doc_names?: string[])  本地文献库混合检索，返回带《第 N 页》标注的原文片段。绝大多数"这篇文献里…/讲了什么/数值是多少"的第一步都用它。
2. read_pages(doc_name: string, pages: number[])  按精确页码精读原文。用户明确提到"第 N 页"或需要核对某一页公式/表格时用。
3. python_eval(code: string)  受限沙箱执行一个 Python 表达式（算术、math/statistics 白名单函数、列表/下标）。做指标换算、百分比、均值方差时用；只能写单个表达式，不能赋值、不能 import。
4. cite_check(refs: string[])  把参考文献名与本地已入库文献白名单比对，返回真实存在/疑似伪造。
5. search_arxiv(query, category?)  arXiv 检索最新论文。
6. citation_graph(doc_name?, doc_names?)  生成引用图谱并挖掘基石论文；已选多篇时把全部文献名放进 doc_names 一次调用（不要按篇拆开）。
7. generate_review(topic, doc_names?)  基于本地文献生成领域综述；已选多篇时把全部文献名放进 doc_names 一起综述。
8. generate_framework(idea)  根据 idea 生成论文框架 + References + Mermaid + TikZ。
9. translate_academic(text)  中译英（学术风格）。
10. future_work(doc_name?, doc_names?)  提取 Future Work、按时间线过滤已解决方向；多篇一起时放进 doc_names。"""

_PLAN_SYSTEM = """你是 PaperPilot 的任务规划器 Planner。把用户请求拆成 1~3 个工具步骤，只输出 JSON。
{catalog}

规则：
- 输出格式严格为：{{"steps":[{{"id":1,"tool":"工具名","args":{{...}},"why":"一句话理由"}}]}}
- 步骤之间确有数据依赖才写 "depends_on":[前置步骤id]，否则不要写。
- 纯闲聊 / 明显拒答 / 不需要任何工具时输出 {{"steps":[]}}。
- 问论文内容 → search_local；用户明确提到"第 N 页" → read_pages；算数换算 → python_eval；核对参考文献真假 → cite_check。
- 不要凭猜测给 read_pages 填页码（用户没写"第 N 页"且无目录依据时一律 search_local）；"Table 2 / Figure 2 / 表 2 / 图 2" 是图表编号不是页码，不要因此 read_pages(page=2)。
- 概览类问题（"主要内容是什么 / 讲了什么 / 分三点总结 / 概述全文 / 用到什么方法"）：只规划 1 步 search_local(query="主要内容")，不要为"总结/结论/摘要/方法"重复发多条近义检索。
- 多文献对比（已选文献 ≥2 且问"对比/区别/异同/差异"）：只规划 1 步 search_local(query="对比方法" 或 "对比主要内容")，一次会返回各篇文献档案；不要按每篇各发一次检索，不要加 python_eval 算数量或差值。
- 同一个意图不要拆成多条近义查询；只有确实要查不同事实（不同指标、不同章节）时才多步。
- 写论文框架/大纲 → generate_framework；写综述 → generate_review；引用图谱 → citation_graph；找论文 → search_arxiv；中译英 → translate_academic；未来方向 → future_work。
- 不确定工具参数时宁可少填，不要编造不存在的文献名。"""

_RULES = """【格式硬性要求（最高优先级）】
1. 事实性陈述句末必须附来源页码，格式严格写成 [Page X]（X 为纯数字，整个回答最多 3 个）。不要加反引号、不要写成 Markdown 链接、不要省略方括号。
2. 页码铁律：真实页码只来自参考内容的 `《第 N 页》` 标注；正文里出现的其它数字（页眉、页脚、印刷页码）统统是干扰项。
3. 禁止把一个细节跨页拼凑成无出处的结论；参考内容里有相关原文时应基于原文作答并标页码（答案分散在多处可分别概述并各自标页），只有参考内容与问题确实无关时才回答"未在文献中找到相关数据。"，且不附带任何页码。
4. 只基于【参考内容】和【工具结果】作答，严禁使用通用世界知识。
5. 与科研无关的问题，回答"抱歉，我是科研助手，只能回答与学术文献相关的问题。"（不附页码）
6. 无论用户使用什么语言，统一用简体中文输出，学术专有名词可保留英文。
7. 提到的文献名必须是工具结果里真实出现过的，禁止编造文献。
8. 用户要求"概述主要内容 / 分 N 点总结 / 这篇文献讲了什么 / 用到什么方法"时：严格按用户要求的点数作答，围绕文献档案里的摘要与章节结构提炼（研究对象/方法、覆盖内容、结论或贡献），关键点末尾标注对应章节起始页（写成 [Page 15] 这种形式，不要加反引号）；不得把致谢名单、作者贡献者列表、OCR 提取失败提示、参考文献列表、图表题注、课后习题当作主要内容。若问"用到什么方法"：严格按【参考内容】里"方法概览"给出的类别逐条列出，类别名和顺序照抄、不要自增（如模型与架构、训练与优化、生成与强化学习、任务与数据评估）；某类为空就不写、不要写"未找到"；每条末尾标 [Page X]，最多 3 个页码，不要逐章罗列，不得抄无关公式片段。用户指定"分 N 点"时，必须用 1./2./… 编号恰好列出 N 个要点；回答中的数值（如 BLEU 28.4）必须能在它所标注的那一页原文中找到，不能把别页的数值配到错的页码上。"""
_RULES += """
9. 公式排版：回答里的数学公式（含上下标）必须用 LaTeX 包裹——行内公式用 $...$，独立公式用 $$...$$（前端 KaTeX 渲染），不要让 _、^ 裸露在 $ 外面（会被 Markdown 当斜体/上标吃掉而显示错乱）。PDF 文本提取常把上下标拉平（如把 d_model 的 −0.5 次方提取成“d−0.5 / model”），遇到时只做排版还原、不改数值：写成 $d_{\\text{model}}^{-0.5}\\cdot\\min(\\text{step\\_num}^{-0.5},\\ \\text{step\\_num}\\cdot\\text{warmup\\_steps}^{-1.5})$ 这类合法 KaTeX；无法确定还原方式时改用文字描述公式，禁止输出裸公式文本。"""
_RULES += """
10. 表格类问题（Table N / 表 N 或问题指向某张表）：先看原文里表头的列顺序，把每一行数值按列对齐后再作答（例如某表 BLEU 表头分 EN-DE、EN-FR 两列，同一行第一个 BLEU 数归 EN-DE、第二个归 EN-FR；Training Cost 同理）。同一行不同列必须各自给出原文对应的数值，严禁把一列的值复制到另一列，也严禁因为某行少一个数就把相邻列的值重复一遍；原文没给某列数值就写“未给出”，不要猜。"""


# ==========================================
# 基础设施
# ==========================================
def _sse(obj: Dict[str, Any]) -> str:
    return "data: " + json.dumps(obj, ensure_ascii=False) + "\n\n"


def _cfg(deps: Dict[str, Any], key: str):
    cfg = deps.get("cfg") or {}
    if key in cfg:
        return cfg[key]
    return DEFAULTS[key]


class Agent2Req(BaseModel):
    message: str = ""
    doc_filter: str = ""
    doc_filters: List[str] = []
    conversation_id: str = ""
    bucket: str = ""


def _snippet(text: str, n: int) -> str:
    text = "" if text is None else str(text)
    return text if len(text) <= n else text[:n] + "…"


# ==========================================
# 会话级 Memory（落盘 JSON）
# ==========================================
def _memory_path(deps: Dict[str, Any], conv_id: str) -> str:
    base = _cfg(deps, "agent_memory_dir")
    if not base:
        reg = (deps.get("cfg") or {}).get("doc_registry_path", "registry.json")
        base = os.path.join(os.path.dirname(reg) or ".", "memory")
    return os.path.join(base, f"{conv_id}.json")


def _load_memory(deps: Dict[str, Any], conv_id: str) -> List[Dict[str, str]]:
    try:
        with open(_memory_path(deps, conv_id), "r", encoding="utf-8") as f:
            data = json.load(f)
        turns = data.get("turns", []) if isinstance(data, dict) else []
        return [t for t in turns if isinstance(t, dict)][-int(_cfg(deps, "agent_memory_turns")):]
    except Exception:
        return []


def _save_memory(deps: Dict[str, Any], conv_id: str, message: str, answer: str,
                 bucket: str = "", focus_doc: str = "", docs: List[str] | None = None) -> None:
    try:
        path = _memory_path(deps, conv_id)
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        prev_bucket = ""
        try:
            with open(path, "r", encoding="utf-8") as f:
                old = json.load(f)
            if isinstance(old, dict):
                prev_bucket = str(old.get("bucket") or "")
        except Exception:
            prev_bucket = ""
        turns = _load_memory_raw(deps, conv_id)
        turn: Dict[str, Any] = {"user": message[:500], "assistant": (answer or "")[:800]}
        if focus_doc:
            turn["focus_doc"] = focus_doc
        if docs:
            turn["docs"] = [str(d) for d in docs][:8]
        turns.append(turn)
        turns = turns[-int(_cfg(deps, "agent_memory_max_turns")):]
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"conversation_id": conv_id, "bucket": bucket or prev_bucket or "default", "turns": turns},
                      f, ensure_ascii=False, indent=1)
    except Exception:
        pass


def _load_memory_raw(deps: Dict[str, Any], conv_id: str) -> List[Dict[str, str]]:
    try:
        with open(_memory_path(deps, conv_id), "r", encoding="utf-8") as f:
            data = json.load(f)
        turns = data.get("turns", []) if isinstance(data, dict) else []
        return [t for t in turns if isinstance(t, dict)]
    except Exception:
        return []


_HISTORY_REFUSAL_RE = re.compile(
    r"抱歉，我是科研助手|未在提供的文献中找到|未在文献中找到相关数据|无法进行对比|无法对比|未找到关于.{0,16}相关")


def _history_text(deps: Dict[str, Any], history: List[Dict[str, str]]) -> str:
    if not history:
        return "（无）"
    lines = []
    for t in history:
        ans = str(t.get("assistant", ""))
        if _HISTORY_REFUSAL_RE.search(ans):
            ans = "（上一轮为拒答/未找到内容，仅作记录，不代表本轮结论）"
        lines.append("用户：" + str(t.get("user", ""))[:160])
        lines.append("助手：" + ans[:200])
    return "\n".join(lines)


# ==========================================
# 新工具 1：python_eval（AST 白名单受限沙箱）
# ==========================================
MAX_CODE_LEN = 600
MAX_AST_NODES = 200

_SAFE_FUNCS: Dict[str, Any] = {
    "abs": abs, "round": round, "min": min, "max": max, "sum": sum, "len": len,
    "pow": pow, "int": int, "float": float, "bool": bool, "str": str,
    "sqrt": math.sqrt, "log": math.log, "log2": math.log2, "log10": math.log10,
    "exp": math.exp, "sin": math.sin, "cos": math.cos, "tan": math.tan,
    "floor": math.floor, "ceil": math.ceil, "pi": math.pi, "e": math.e,
    "mean": statistics.mean, "median": statistics.median,
    "fmean": statistics.fmean, "stdev": statistics.stdev,
    "pstdev": statistics.pstdev, "variance": statistics.variance,
}

_ALLOWED_NODES = {
    ast.Expression, ast.BinOp, ast.UnaryOp, ast.Constant, ast.Name, ast.Load,
    ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod, ast.Pow,
    ast.UAdd, ast.USub, ast.Not, ast.BoolOp, ast.And, ast.Or,
    ast.Compare, ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE,
    ast.IfExp, ast.Tuple, ast.List, ast.Dict, ast.Set, ast.Subscript, ast.Slice,
    ast.Call, ast.keyword,
}


def python_eval(code: str) -> Dict[str, Any]:
    """只接受单个表达式；禁止属性访问/下标外的容器逃逸/赋值/import/推导式。"""
    code = (code or "").strip()
    if not code:
        return {"ok": False, "error": "code 为空"}
    if len(code) > MAX_CODE_LEN:
        return {"ok": False, "error": f"代码过长（>{MAX_CODE_LEN} 字符）"}
    try:
        tree = ast.parse(code, mode="eval")
    except SyntaxError as e:
        return {"ok": False, "error": f"语法错误: {e.msg}（只支持单个表达式，不能赋值/import）"}

    count = 0
    for node in ast.walk(tree):
        count += 1
        if count > MAX_AST_NODES:
            return {"ok": False, "error": "表达式过于复杂"}
        if type(node) not in _ALLOWED_NODES:
            return {"ok": False, "error": f"不支持的语法: {type(node).__name__}"}
        if isinstance(node, ast.Name) and node.id not in _SAFE_FUNCS:
            return {"ok": False, "error": f"未授权的名称: {node.id}"}
        if isinstance(node, ast.Call):
            if not (isinstance(node.func, ast.Name) and node.func.id in _SAFE_FUNCS):
                return {"ok": False, "error": "只允许调用白名单函数"}
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Pow):
            r = node.right
            if not (isinstance(r, ast.Constant) and isinstance(r.value, (int, float))
                    and abs(r.value) <= 64):
                return {"ok": False, "error": "指数过大或不是常量"}
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mult):
            sides = (node.left, node.right)
            if any(isinstance(s, ast.Constant) and isinstance(s.value, str) for s in sides):
                other = [s for s in sides
                         if not (isinstance(s, ast.Constant) and isinstance(s.value, str))]
                if not (len(other) == 1 and isinstance(other[0], ast.Constant)
                        and isinstance(other[0].value, int) and abs(other[0].value) <= 10000):
                    return {"ok": False, "error": "字符串重复次数过大或不是常量"}

    try:
        val = eval(compile(tree, "<python_eval>", "eval"), {"__builtins__": {}}, dict(_SAFE_FUNCS))
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}

    if isinstance(val, float):
        out: Any = round(val, 6)
    elif isinstance(val, (int, str, bool)) or val is None:
        out = val
    else:
        out = repr(val)[:300]
    return {"ok": True, "result": out, "repr": str(val)[:300]}


# ==========================================
# 新工具 2：cite_check（参考文献白名单）
# ==========================================
def _registry_names(deps: Dict[str, Any]) -> List[str]:
    loader = deps.get("load_registry")
    try:
        reg = loader() if callable(loader) else {}
    except Exception:
        reg = {}
    return [str(k) for k in (reg or {}).keys()]


def cite_check(refs: Any, deps: Dict[str, Any]) -> Dict[str, Any]:
    th = float(_cfg(deps, "cite_check_threshold"))
    names = _registry_names(deps)
    lowered = [(n, n.lower()) for n in names]
    out_refs = refs if isinstance(refs, list) else [refs]
    valid, suspect = [], []
    for raw in out_refs:
        ref = str(raw or "").strip()
        if not ref:
            continue
        low = ref.lower()
        hit = None
        for n, nl in lowered:
            if nl == low or nl in low or low in nl:
                hit = n
                break
            if difflib.SequenceMatcher(None, nl, low).ratio() >= th:
                hit = n
                break
        if hit:
            valid.append({"ref": ref, "matched": hit})
        else:
            suspect.append(ref)
    return {"valid": valid, "suspect": suspect, "library_size": len(names),
            "note": "suspect 表示未在本地已入库文献中找到对应，引用前需核实" if suspect else "全部命中本地文献白名单"}


# ==========================================
# 新工具 3/4：search_local / read_pages
# ==========================================
def _where_for(docs: List[str]) -> Dict[str, Any]:
    if len(docs) == 1:
        return {"source": docs[0]}
    if len(docs) > 1:
        return {"source": {"$in": docs}}
    return {}


_JUNK_TEXT_RE = re.compile(r"OCR提取失败|本地知识库暂无相关文献|未生成引用")
_OVERVIEW_RE = re.compile(
    r"(主要内容|主要讲|讲了什么|讲的什么|讲什么|讲啥|讲了啥|讲的是什么|内容是什么|主要内容是啥|"
    r"主要说啥|说了什么|大概讲什么|介绍(?:一下|下)?|概述|概览|简介|概括|摘要|总结(?:一下|下)?|梳理(?:一下|下)?|"
    r"核心内容|核心贡献|主要贡献|分\s*[一二两三四五2-5]\s*点|overview|summary|"
    r"(?:用到|用了|使用|采用|运用|涉及|包含)(?:了|的)?(?:什么|啥|哪些|哪几种|几种)?的?(?:方法|技术|招|手段)|"
    r"方法(?:有)?(?:哪些|哪几种|什么|啥)|技术(?:有)?(?:哪些|什么|啥)|方法体系|技术路线|"
    # 整篇主旨/写作意图类（中文近义问法统一直取文献档案：摘要+目录，避免近义改写关键词零重合被误拒答）
    r"研究主题|研究的问题|研究问题|研究目标|研究目的|写作目的|写作背景|研究背景|研究动机|"
    r"研究了?(?:什么|啥|哪些)(?:问题|内容|方向|课题)?|"
    r"(?:解决|针对|面向|聚焦|关注)(?:了)?(?:什么|啥|哪些|哪个|怎样|如何)(?:的)?(?:问题|痛点|难题|挑战|任务|场景|领域)|"
    r"创新点|创新之处|创新性|主要创新|核心思想|主要思想|核心观点|主要观点|中心思想|主要工作|核心工作|"
    r"研究意义|理论意义|实践意义|现实意义|学术价值|"
    r"(?:论文|文章|本文|这篇|这本书|该书|文献|研究).{0,8}"
    r"(?:背景|动机|目的|意义|主题|创新点|创新|贡献|亮点|核心思想|主要思想|观点|主要工作))",
    re.I,
)
_SPECIFIC_RE = re.compile(
    r"(第\s*\d+\s*[章节页篇]|chapter\s*\d+|section\s*\d+|[图表公式]|实验|B?LEU|准确率|"
    r"参数|引用|参考文献|公式|定理)"
)
_META_QUERIES = {
    "主要内容", "主要内容是什么", "总结", "总结一下", "结论", "摘要", "概述", "简介", "概括",
    "全文总结", "内容", "讲了什么", "书的主要内容", "论文的主要内容", "文献的主要内容",
    "核心内容", "核心贡献", "主要贡献", "全文概述", "主要内容概括",
}


_METHOD_Q_RE = re.compile(
    r"(?:用到|用了|使用|采用|运用|涉及|包含)(?:了|的)?(?:什么|啥|哪些|哪几种|几种)?的?(?:方法|技术|招|手段)|"
    r"(?:方法|技术)(?:是|为)?(?:什么|啥|哪些|哪几种)|(?:什么|啥)方法|(?:什么|啥)技术|"
    r"用的(?:什么|啥)(?:方法|招|技术|手段)|方法体系|技术路线",
    re.I,
)


_COMPARE_RE = re.compile(
    r"(对比|比较|对照|比一比|区别|差异|异同|不同之处|不同点|相同点|相同之处|有何不同|差别|"
    r"有啥(?:不一样|不同|区别|差别)|有什么(?:不一样|不同|区别|差别)|哪里(?:不一样|不同)|"
    r"不同在哪|区别在哪|差别在哪|谁更(?:好|强|准|准确)|哪个更(?:好|强|准|准确)|"
    r"\bvs\.?\b|versus|\bcompare\b|\bdifference)",
    re.I,
)


def _is_method_query(text: str) -> bool:
    return bool(_METHOD_Q_RE.search((text or "").strip()))


def _is_compare_query(text: str) -> bool:
    return bool(_COMPARE_RE.search((text or "").strip()))


# ---------- 多文献场景：单数指代消解 / 分点数量 / 数值归页 ----------
_CHAPTER_NUM_RE = re.compile(r"第\s*([0-9一二三四五六七八九十两]+)\s*[章篇]")
_LAST_CHAPTER_RE = re.compile(
    r"(?:最后|末尾|末)\s*一?\s*[章篇]|"
    r"(?:最后|结尾|末尾)\s*(?:那?一?[章篇节]|部分)?\s*(?:讲|说|写|内容|是什么|是啥|啥)")
_META_Q_RE = re.compile(
    r"(作者(?:是|为)?谁|作者(?:们|有谁|是哪些人)|作者(?:来自|在)(?:哪|什么)|"
    r"作者.{0,6}(?:哪个|哪所|哪家|什么)(?:大学|学校|公司|机构|单位|实验室)|"
    r"作者(?:的)?(?:机构|单位|大学|公司|署名|名单)|"
    r"谁写(?:的)?|谁发表|来自(?:哪|哪个)(?:大学|公司|机构|单位)|(?:所属|所在)?机构|affiliation|"
    r"哪(?:个|家|所|间)(?:大学|学校|公司|机构|单位|实验室)|"
    r"(?:论文|文章|文献)?(?:标题|题目)(?:是|叫|为)?(?:什么|啥)|"
    r"发表(?:时间|年份|日期)|出版(?:时间|年份|日期)|什么时候发表|啥时候(?:发表|出版|写的?)|"
    r"哪一?年(?:发表|出版|写的?)?|年份|摘要|abstract|authors?\b)",
    re.I)
_CAPTION_RE = re.compile(
    r"(?i)第\s*([0-9]+|[一二三四五六七八九十]+)\s*[个张]?\s*(?:表|图)|"
    r"(?:table|tab\.?|figure|fig\.?)\s*([0-9]+|[一二三四五六七八九十]+)|"
    r"(?:表格|表|图)\s*([0-9]+|[一二三四五六七八九十]+)")
_OFFTOPIC_RE = re.compile(
    r"(?:帮我|请|给我)?\s*(?:写|实现|生成|编写|做个).{0,8}(?:代码|程序|脚本|函数|算法|排序)|"
    r"冒泡排序|快速排序|写诗|写作文|讲个笑话|讲个故事|写首歌|菜谱|红烧肉|今天吃什么|推荐.{0,4}(?:电影|音乐|餐馆)|"
    r"天气(?:怎么样|如何|预报)?|"
    r"^(?:你好|您好|嗨|哈喽|hi|hello|hey|在吗|谢谢|多谢|感谢|再见|拜拜|你是谁|你叫什么|介绍一下你)[\s!！。,.，?？~]*$",
    re.I)
_TEXT_ANCHOR_RE = re.compile(
    r"(文献|论文|文章|书中|本书|该图|该表|第\s*\d+\s*页|第\s*[0-9一二三四五六七八九十]+\s*章|"
    r"作者|公式|图\s*\d|表\s*\d|Table|Figure|fig\.?)", re.I)
# 数据集列举题：书/论文里用了哪些数据集 / 测试数据是哪个数据集
_DATASET_Q_RE = re.compile(
    r"(?:数据集|测试数据|训练数据|验证数据|哪些数据|什么数据|"
    r"(?:用了|用的|用的是|使用的|使用的是|使用了|用到的)(?:哪些|什么|哪[个些]|哪类|几种)?\s*"
    r"(?:数据(?!处理|增强|分析|预处理|清洗|加载|划分|分布|质量|结构|格式)|语料)|"
    r"基于(?:哪些|什么|哪[个些])(?:数据|语料)|"
    r"\bdatasets?\b)", re.I)
# 常见数据集/评测集名称（按最长优先写正则，避免 MNIST 误匹配 MNIST-1D/Fashion-MNIST）
_DATASET_PATTERNS = (
    ("MNIST-1D", r"(?<![A-Za-z0-9-])MNIST-1D(?![A-Za-z0-9])"),
    ("Fashion-MNIST", r"(?<![A-Za-z0-9-])Fashion-MNIST(?![A-Za-z0-9])"),
    ("MNIST", r"(?<![A-Za-z0-9-])MNIST(?![A-Za-z0-9-])"),
    ("CIFAR-10", r"(?<![A-Za-z0-9-])CIFAR-10(?![A-Za-z0-9])"),
    ("CIFAR-100", r"(?<![A-Za-z0-9-])CIFAR-100(?![A-Za-z0-9])"),
    ("ImageNet", r"(?<![A-Za-z0-9-])ImageNet(?![A-Za-z0-9])"),
    ("CelebA", r"(?<![A-Za-z0-9-])CelebA(?![A-Za-z0-9])"),
    ("SVHN", r"(?<![A-Za-z0-9-])SVHN(?![A-Za-z0-9])"),
    ("WMT 2014", r"WMT\s*2014"),
    ("Penn Treebank", r"Penn\s+Treebank"),
    ("SQuAD", r"(?<![A-Za-z0-9-])SQuAD(?![A-Za-z0-9])"),
    ("GLUE", r"(?<![A-Za-z0-9-])GLUE(?![A-Za-z0-9])"),
)


def _dataset_like(message: str) -> bool:
    return bool(_DATASET_Q_RE.search(message or ""))


def _is_chapter_like(message: str) -> bool:
    m = message or ""
    if _CHAPTER_NUM_RE.search(m) or _LAST_CHAPTER_RE.search(m):
        return True
    return bool(re.search(r"(?:章节|小节).{0,10}(?:讲|内容|什么|介绍|概览|总结)|(?:讲|内容|介绍|总结).{0,8}[章节]", m))


def _is_meta_like(message: str) -> bool:
    return bool(_META_Q_RE.search(message or ""))


def _caption_like(message: str) -> bool:
    return bool(_CAPTION_RE.search(message or ""))


_FUTURE_Q_RE = re.compile(
    r"(未来(?:的)?(?:研究|工作|方向|发展|可以|能|怎么|如何|趋势|该)|"
    r"后续(?:研究|工作|方向)|下一步(?:研究|工作)|"
    r"还有哪些(?:问题|方向|未解决|可以研究)|"
    r"研究空白|尚未解决|待解决|可以进一步|进一步(?:研究|探索|改进)|"
    r"future\s*work|future\s*directions?|open\s*(?:problems|questions))", re.I)
_REVIEW_Q_RE = re.compile(
    r"(写.{0,8}(?:一段|一篇|个)?\s*(?:文献)?综述|"
    r"(?:文献)?综述(?!里|中|的|指出|提到|部分|章节)|"
    r"研究现状|"
    r"(?:这两篇|两篇|这些|多篇|全部).{0,10}(?:综合(?:起来)?|综述|整体(?:介绍|总结|分析))|"
    r"literature\s+review)", re.I)
# 中译英（学术风格）：必须在元信息/检索路由之前拦截，否则“中文摘要”里的“摘要”会被当元信息题
_TRANSLATE_Q_RE = re.compile(
    r"(?:中译英|中文.{0,8}(?:翻译|译)(?:成|为|作)?\s*(?:学术)?英|"
    r"(?:翻译|译)(?:成|为|作)?\s*(?:一段|一份|一篇)?\s*(?:学术)?英文|"
    r"翻译.{0,10}学术(?:英文|英语)|"
    r"translate.{0,40}\b(?:into|to)\s+(?:academic\s+)?english)", re.I)


def _translate_text(message: str) -> str:
    """从“把下面这段中文摘要翻译成学术英文：<正文>”里取出待译正文。"""
    m = message or ""
    parts = re.split(r"[：:]", m, maxsplit=1)
    if len(parts) == 2 and parts[1].strip():
        return parts[1].strip().strip("“”\"'")
    t = _TRANSLATE_Q_RE.sub("", m)
    return re.sub(r"^(?:请|帮我|帮忙|把|将|下面|以下|这段|一段|的|中文|摘要|文字|内容)+", "", t).strip() or m.strip()


def _is_offtopic_request(message: str) -> bool:
    m = message or ""
    return bool(_OFFTOPIC_RE.search(m)) and not _TEXT_ANCHOR_RE.search(m)


_QUERY_EXPAND = (
    ("代码", "code python notebook github"),
    ("练习题", "exercises problems notebook"),
    ("习题", "exercises problems"),
    ("配套", "accompanying notebook"),
    ("学习率", "learning rate"),
    ("优化器", "optimizer"),
    ("准确率", "accuracy"),
    ("数据集", "dataset datasets MNIST MNIST-1D CIFAR-10 CIFAR-100 ImageNet"),
    ("测试集", "test set test data MNIST CIFAR-10 ImageNet"),
    ("测试数据", "test data test set MNIST MNIST-1D CIFAR-10 ImageNet"),
    ("验证集", "validation set"),
    ("训练集", "training set"),
    ("用了哪些数据", "datasets MNIST MNIST-1D CIFAR-10 ImageNet WMT 2014"),
    ("哪些数据", "datasets MNIST MNIST-1D CIFAR-10 ImageNet"),
    ("什么数据", "data datasets MNIST MNIST-1D CIFAR-10 ImageNet"),
    ("公式", "equation formula"),
    ("图表", "figure table"),
    ("隐藏层", "hidden layer"),
    ("隐藏单元", "hidden unit"),
    ("激活", "activation relu sigmoid"),
    ("损失", "loss"),
    ("梯度", "gradient"),
    ("反向传播", "backpropagation backprop"),
    ("过拟合", "overfitting"),
    ("欠拟合", "underfitting"),
    ("正则", "regularization"),
    ("卷积", "convolution convolutional"),
    ("残差", "residual"),
    ("归一化", "normalization layer norm batch norm"),
    ("注意力", "attention"),
    ("自注意力", "self-attention"),
    ("多头", "multi-head"),
    ("transformer", "transformer attention"),
    ("编码器", "encoder"),
    ("解码器", "decoder"),
    ("位置编码", "positional encoding"),
    ("嵌入", "embedding"),
    ("词向量", "embedding word"),
    ("权重", "weight"),
    ("偏置", "bias"),
    ("交叉熵", "cross-entropy"),
    ("softmax", "softmax"),
    ("训练数据", "training data"),
    ("批大小", "batch size"),
    ("批处理", "batching batch"),
    ("机器翻译", "machine translation"),
    ("伦理", "ethics ethical"),
    ("图神经网络", "graph neural network"),
    ("扩散", "diffusion"),
    ("生成对抗", "generative adversarial"),
    ("变分自编码", "variational autoencoder"),
    ("强化学习", "reinforcement learning"),
    ("无监督", "unsupervised"),
    ("模型架构", "model architecture"),
    ("预训练", "pre-training pretraining"),
    ("微调", "fine-tuning"),
    ("性能", "performance"),
    ("评估", "evaluation measure"),
    ("实验", "experiment"),
    ("引用", "references citation"),
    ("结论", "conclusion"),
    ("总结", "summary conclusion"),
    ("作者", "author"),
    ("参数", "parameter"),
    ("改进", "improvement advantage previous"),
    ("优点", "advantage strength"),
    ("优势", "advantage strength"),
    ("缺点", "limitation drawback"),
    ("局限", "limitation"),
    ("创新", "novel contribution"),
    ("贡献", "contribution"),
    ("原理", "principle mechanism"),
    ("作用", "role effect"),
    ("影响", "impact effect influence"),
    ("意义", "significance"),
    ("原因", "reason why"),
    ("为什么", "why"),
    ("流程", "pipeline process procedure"),
    ("步骤", "steps procedure"),
    ("结构", "architecture structure"),
    ("架构", "architecture"),
    ("训练", "training train"),
    ("推理", "inference"),
    ("测试", "test evaluation"),
    ("结果", "result"),
    ("方法", "method approach"),
    ("应用", "application"),
    ("例子", "example"),
    ("示例", "example"),
    ("定义", "definition"),
    ("含义", "meaning definition"),
    ("证明", "proof"),
    ("推导", "derivation derive"),
    ("计算", "compute calculation"),
    ("挑战", "challenge"),
    ("未来", "future"),
    ("问题", "problem issue"),
)


def _expand_query(q: str) -> str:
    """中文问法补英文检索词（文档多为英文，避免「配套代码/练习题」召不回 notebook/exercises）。"""
    low = (q or "").lower()
    extra = [en for zh, en in _QUERY_EXPAND if zh in low]
    return q if not extra else q + " " + " ".join(extra)


_SINGULAR_REF_RE = re.compile(
    r"(它|其|这篇|该篇|该文献|该论文|本文|这篇文章|这篇论文|这篇文献|这本书|该书|这本|本论文|本文章)")
_MULTI_HINT_RE = re.compile(r"(两篇|这两篇|多篇|分别|各自|两者|二者|异同|区别|差异|不同点|相同点|共同点|差别)")
_POINT_REQ_RE = re.compile(
    r"(?:分|分成|分为|总结成?|归纳成?|概括成?|列出|写)\s*([一二两三四五六七八九十\d]+)\s*(?:个)?\s*(?:点|条|方面|部分)")
_CN_DIGITS = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
              "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
_TITLE_STOP = {
    "with", "from", "that", "this", "have", "been", "were", "will", "into", "over", "under",
    "using", "based", "towards", "toward", "about", "which", "their", "there", "these",
    "those", "through", "between", "among", "more", "most", "such", "than", "then", "also",
    "only", "paper", "study", "analysis", "novel", "approach", "method", "methods", "model",
    "models", "neural", "network", "networks", "deep", "learning", "machine", "data",
    "system", "systems",
}


def _cn_to_int(s: str) -> int:
    s = (s or "").strip()
    if s.isdigit():
        return int(s)
    if s in _CN_DIGITS:
        return _CN_DIGITS[s]
    if len(s) == 2 and s[0] == "十" and s[1] in _CN_DIGITS:
        return 10 + _CN_DIGITS[s[1]]
    if len(s) == 2 and s[1] == "十" and s[0] in _CN_DIGITS:
        return _CN_DIGITS[s[0]] * 10
    return 0


def _registry(deps: Dict[str, Any]) -> Dict[str, Any]:
    loader = deps.get("load_registry")
    try:
        reg = loader() if callable(loader) else {}
    except Exception:  # noqa: BLE001
        reg = {}
    return reg if isinstance(reg, dict) else {}


def _doc_terms(reg: Dict[str, Any], doc: str, docs: List[str],
               cache: Dict[Any, Any] | None = None) -> Dict[str, int]:
    """构造某篇文献的识别词：标题/文件名别名 + 仅该篇出现的摘要与目录词（用于消解单数指代）。"""
    key = (doc, tuple(sorted(docs)))
    if cache is not None and key in cache:
        return cache[key]
    rec = reg.get(doc) or {}
    meta = rec.get("meta") or {}
    title = str(meta.get("title") or "").strip()
    terms: Dict[str, int] = {}
    low_title = title.lower()
    if len(low_title) >= 6:
        terms[low_title] = 6
    stem = re.sub(r"\.pdf$", "", doc, flags=re.I)
    low_stem = stem.lower()
    if len(low_stem) >= 6:
        terms[low_stem] = 5
    for base in re.findall(r"\d{4}\.\d{4,5}", stem):
        terms[base.lower()] = 4
    for ver in re.findall(r"(?i)(?<![a-z0-9])v\d{1,2}(?![a-z0-9])", stem):
        terms[ver.lower()] = 4
    words = [w.lower() for w in re.findall(r"[A-Za-z]{3,}", title)]
    if 2 <= len(words) <= 6:
        ini = "".join(w[0] for w in words)
        if len(ini) >= 2:
            terms[ini] = 3
    raw_terms = set(words)
    raw_terms.update(w.lower() for w in re.findall(r"[A-Za-z]{4,}", str(meta.get("abstract") or "")))
    for t in (rec.get("toc") or [])[:40]:
        raw_terms.update(w.lower() for w in re.findall(r"[A-Za-z]{4,}", str(t.get("title") or "")))
    others = set()
    for od in docs:
        if od == doc:
            continue
        orec = reg.get(od) or {}
        ometa = orec.get("meta") or {}
        otext = str(ometa.get("title") or "") + " " + str(ometa.get("abstract") or "")
        otext += " " + " ".join(str(t.get("title") or "") for t in (orec.get("toc") or [])[:40])
        others.update(w.lower() for w in re.findall(r"[A-Za-z]{4,}", otext))
    for w in raw_terms:
        if len(w) >= 4 and w not in _TITLE_STOP and w not in others:
            terms.setdefault(w, 1)
    if cache is not None:
        cache[key] = terms
    return terms


def _doc_scores(text: str, reg: Dict[str, Any], docs: List[str],
                cache: Dict[Any, Any] | None = None) -> Dict[str, float]:
    low = (text or "").lower()
    scores: Dict[str, float] = {}
    for d in docs:
        s = 0.0
        for term, w in _doc_terms(reg, d, docs, cache).items():
            if not term:
                continue
            if len(term) <= 3:
                if re.search(rf"(?<![a-z]){re.escape(term)}(?![a-z0-9])", low):
                    s += w
            elif term in low:
                s += w
        scores[d] = s
    return scores


def _focus_from_history(reg: Dict[str, Any], history: List[Dict[str, str]],
                        target_docs: List[str], cache: Dict[Any, Any] | None = None) -> str:
    """倒序找最近一次可判定的单篇焦点（优先用记录的 focus_doc，旧数据用关键词兜底）。"""
    for turn in reversed(list(history or [])[-8:]):
        if not isinstance(turn, dict):
            continue
        f = str(turn.get("focus_doc") or "").strip()
        if f and f in target_docs:
            return f
        ds = turn.get("docs")
        if isinstance(ds, list) and len(ds) == 1 and str(ds[0]) in target_docs:
            return str(ds[0])
        # 多文献对比轮（或历史里明确是对比/两篇问题）不代表单篇焦点：跳过文本兜底，避免"这本书"猜错
        if isinstance(ds, list) and len(ds) > 1:
            continue
        utxt = str(turn.get("user") or "")
        if _is_compare_query(utxt) or _MULTI_HINT_RE.search(utxt):
            continue
        text = utxt + "\n" + str(turn.get("assistant") or "")
        scores = _doc_scores(text, reg, target_docs, cache)
        ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
        if ranked and ranked[0][1] > 0 and (len(ranked) == 1 or ranked[0][1] > ranked[1][1]):
            return ranked[0][0]
    return ""


def _resolve_query_docs(deps: Dict[str, Any], message: str, target_docs: List[str],
                        history: List[Dict[str, str]]) -> tuple[List[str], str]:
    """多文献场景：对比/多篇问题用全部文献；单数指代或单篇属性问题收敛到一篇。
    返回 (docs, status)：status 为 "" 用全部；"single" 已聚焦单篇；"ambiguous" 无法判断需用户指明。"""
    if len(target_docs) <= 1:
        return list(target_docs), ""
    msg = (message or "").strip()
    if _is_compare_query(msg) or _MULTI_HINT_RE.search(msg):
        return list(target_docs), ""
    reg = _registry(deps)
    cache: Dict[Any, Any] = {}
    scores = _doc_scores(msg, reg, target_docs, cache)
    ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
    if ranked and ranked[0][1] > 0:
        if len(ranked) == 1 or ranked[0][1] > ranked[1][1]:
            return [ranked[0][0]], "single"
        return list(target_docs), ""
    single_q = bool(_is_overview_query(msg) or _is_method_query(msg)
                    or _SPECIFIC_RE.search(msg) or _SINGULAR_REF_RE.search(msg)
                    or _is_meta_like(msg) or _is_chapter_like(msg) or _caption_like(msg))
    if not single_q:
        return list(target_docs), ""
    focus = _focus_from_history(reg, history, target_docs, cache)
    if focus:
        return [focus], "single"
    return [], "ambiguous"


def _is_junk_text(text: str) -> bool:
    """OCR 失败占位、系统兜底提示等脏块：既不算检索证据，也不该进上下文。"""
    return bool(_JUNK_TEXT_RE.search(text or ""))


def _is_overview_query(query: str, message: str = "") -> bool:
    """概览类问题（整篇讲了什么/分几点总结）：直取文献档案（摘要+目录），不走相似片段。"""
    q = (query or "").strip()
    m = (message or "").strip()
    if not q and not m:
        return False
    if _SPECIFIC_RE.search(q) or _SPECIFIC_RE.search(m):
        return False
    if q in _META_QUERIES:
        return True
    if len(q) <= 30 and _OVERVIEW_RE.search(q):
        return True
    if len(m) <= 40 and _OVERVIEW_RE.search(m):
        return True
    return False


_METHOD_GROUPS = ("模型与架构", "训练与优化", "生成与强化学习", "任务与数据评估")


def _method_digest(deps: Dict[str, Any], names: List[str], subs: List[str]) -> str:
    """把章节目录压成固定 4 类“方法概览”（一次轻量 LLM 调用）；失败返回空串走目录兜底。"""
    llm = deps.get("llm")
    if not callable(llm) or not names:
        return ""
    prompt = (
        "把下面文献的章节名归到以下固定 4 类中，每类只列方法/技术/任务名称（不超过 8 个），"
        "非方法章节（引言/背景/伦理/附录/参考文献/索引等）忽略。\n"
        "类别固定为：" + "、".join(_METHOD_GROUPS) + "\n"
        "章节：" + "；".join(names[:30]) + "\n"
        + (("小节：" + "；".join(subs[:24]) + "\n") if subs else "")
        + "只输出 JSON：" + json.dumps({k: [] for k in _METHOD_GROUPS}, ensure_ascii=False) + "\n"
        "名称保留原文（可并列中文常见名），不要编造目录里没有的内容。"
    )
    try:
        raw = llm(prompt, is_json=True).choices[0].message.content
        parse = deps.get("parse_json_loose")
        data = parse(raw) if callable(parse) else json.loads(raw)
    except Exception:  # noqa: BLE001
        return ""
    if not isinstance(data, dict):
        return ""
    lines: List[str] = []
    for key in _METHOD_GROUPS:
        arr = data.get(key)
        if isinstance(arr, str):
            arr = [arr]
        if not isinstance(arr, list):
            continue
        ms = [str(x).strip() for x in arr if str(x).strip()][:8]
        if ms:
            lines.append(f"{key}：" + "、".join(ms))
    return "；".join(lines)[:560]


def _doc_has_archive(deps: Dict[str, Any], doc: str) -> bool:
    """登记表里是否有可用的文献档案（题名/摘要/目录）；扫描件常三者全空 → False。"""
    try:
        rec = (_registry(deps).get(doc) or {})
    except Exception:  # noqa: BLE001
        return False
    meta = rec.get("meta") or {}
    toc = rec.get("toc") or []
    return bool(str(meta.get("title") or "").strip()
                or str(meta.get("abstract") or "").strip()
                or (isinstance(toc, list) and len(toc) > 0))


def _overview_hits(deps: Dict[str, Any], docs: List[str], method_only: bool = False) -> List[Dict[str, Any]]:
    """从登记表构造文献档案：①标题/作者/摘要 ②一级章节目录（含起始页）。
    method_only=True 时目录只给章节名、不给逐章页码，避免模型逐章罗列并刷出大量页码。"""
    loader = deps.get("load_registry")
    if not callable(loader):
        return []
    try:
        reg = loader() or {}
    except Exception:  # noqa: BLE001
        return []
    out: List[Dict[str, Any]] = []
    for doc in docs:
        rec = reg.get(doc) or {}
        meta = rec.get("meta") or {}
        title = str(meta.get("title") or doc)
        authors = meta.get("authors") or []
        if isinstance(authors, str):
            authors = [authors]
        year = meta.get("year") or ""
        abstract = re.sub(r"\s+", " ", str(meta.get("abstract") or "")).strip()
        bits = [f"标题：{title}"]
        if authors:
            bits.append("作者：" + "、".join(str(a) for a in authors[:8]))
        if year:
            bits.append(f"年份：{year}")
        if abstract:
            bits.append("摘要/简介：" + abstract[:420])
        out.append({"source": doc, "page": 1, "text": "《文献档案·元数据》；" + "；".join(bits)})

        toc = rec.get("toc") or []
        lv1 = [t for t in toc if int(t.get("level") or 1) == 1 and t.get("title")]
        if not lv1:
            lv1 = [t for t in toc if t.get("title")]
        cut = int((rec.get("structure") or {}).get("appendix_start_page") or 0)
        if cut > 0:
            # 目录里附录/参考文献/索引不算正文章节（否则概览会列到 Notation/Probability/Bibliography）
            lv1 = [t for t in lv1 if int(t.get("page") or 0) < cut] or lv1
        if lv1:
            # 书类文献条目多：先剔除前言/致谢/目录/索引这类前置与后置项，只留正文章节
            if len(lv1) > 10:
                lv1 = [
                    t for t in lv1
                    if not re.match(r"^(preface|acknowledg|contents|dedication|foreword|prologue|index)\w*",
                                    str(t.get("title") or "").strip(), re.I)
                ] or lv1
            parts = []
            if method_only:
                names = [re.sub(r"^\d+(?:\.\d+)*\s*", "", str(t.get("title") or "").strip()) for t in lv1[:28]]
                subs: List[str] = []
                if len(lv1) <= 8:
                    subs = [re.sub(r"^\d+(?:\.\d+)*\s*", "", str(t.get("title") or "").strip())
                            for t in toc if 2 <= int(t.get("level") or 1) <= 3 and t.get("title")][:24]
                digest = _method_digest(deps, names, subs)
                if digest:
                    text = f"《文献档案·方法概览》（据目录归纳）：{digest}"
                else:
                    parts = list(names)
                    if subs:
                        parts.append("小节：" + "；".join(subs))
                    body = "；".join(parts)
                    if len(body) > 880:
                        body = body[:877] + "…"
                    text = f"《文献档案·方法目录》：共 {len(lv1)} 个一级章节，涉及的方法/主题依次为：{body}"
                out.append({
                    "source": doc,
                    "page": int(lv1[0].get("page") or 1),
                    "text": text,
                })
                continue
            for t in lv1[:28]:
                nm = re.sub(r"^\d+(?:\.\d+)*\s*", "", str(t.get("title") or "").strip())
                parts.append(f"{nm} P{t.get('page')}")
            if len(lv1) <= 8:
                lv2 = [t for t in toc if int(t.get("level") or 1) == 2 and t.get("title")]
                if lv2:
                    extra = [
                        re.sub(r"^\d+(?:\.\d+)*\s*", "", str(t.get("title") or "").strip()) + f" P{t.get('page')}"
                        for t in lv2[:18]
                    ]
                    parts.append("小节：" + "；".join(extra))
            body = "；".join(parts)
            if len(body) > 880:
                body = body[:877] + "…"
            out.append({
                "source": doc,
                "page": int(lv1[0].get("page") or 1),
                "text": f"《文献档案·目录结构》：共 {len(lv1)} 个一级章节/部分，起始页依次为：{body}",
            })
    return out


_TOC_STOP = {
    "deep", "learning", "neural", "network", "networks", "model", "models", "paper", "papers",
    "method", "methods", "approach", "approaches", "compare", "comparison", "difference",
    "differences", "different", "between", "about", "please", "summary", "overview", "content",
    "contents", "discuss", "discusses", "talk", "talks", "same", "both", "this", "that", "with",
    "from", "have", "what", "which", "their", "them", "these", "those", "being", "used", "using",
    "show", "shows", "main", "mainly", "introduce", "introduces", "write", "know", "tell",
}
_TOC_CONCEPTS = (
    ("注意力", ("attention", "transformer")),
    ("自注意力", ("attention", "self-attention")),
    ("多头", ("multi-head", "attention")),
    ("训练", ("training", "optimizer")),
    ("学习率", ("optimizer", "training")),
    ("优化", ("optimizer", "training")),
    ("损失", ("loss",)),
    ("正则", ("regularization",)),
    ("卷积", ("convolutional",)),
    ("图神经", ("graph neural",)),
    ("扩散", ("diffusion",)),
    ("强化", ("reinforcement",)),
    ("对抗", ("adversarial",)),
    ("伦理", ("ethic",)),
    ("编码器", ("encoder",)),
    ("解码器", ("decoder",)),
)


def _toc_keywords(message: str) -> List[str]:
    q = (message or "").lower()
    kws: List[str] = []
    for w in re.findall(r"[a-z][a-z\-]{2,}", q):
        w = w.strip("-")
        if len(w) < 4 or w in _TOC_STOP:
            continue
        if w.startswith("transformer"):
            kws += ["transformer", "attention"]
        elif w.startswith("attention"):
            kws += ["attention", "transformer"]
        elif w.startswith("ethic"):
            kws.append("ethic")
        elif w.startswith("optimiz") or w.startswith("optimis"):
            kws.append("optim")
        elif w.endswith("ies"):
            kws.append(w[:-3] + "y")
        elif w.endswith("s"):
            kws.append(w[:-1])
        else:
            kws.append(w)
    for zh, ens in _TOC_CONCEPTS:
        if zh in q:
            kws.extend(ens)
    return list(dict.fromkeys(x for x in kws if len(x) >= 4))


def _related_toc_hits(deps: Dict[str, Any], docs: List[str], message: str,
                      per_doc: int = 3) -> List[Dict[str, Any]]:
    """多文献对比：按问题主题在各自目录里找相关章/小节（只给目录定位条目与起始页）。
    例如“对比 attention 讲法”→ UDL 的 Transformers / Dot-product self-attention 等小节、
    v7 的 Attention / Scaled Dot-Product Attention；避免模型把没有内容依据的“全面介绍”编出来。"""
    kws = _toc_keywords(message)
    if not kws:
        return []
    reg = _registry(deps)
    out: List[Dict[str, Any]] = []
    for doc in docs:
        rec = reg.get(doc) or {}
        cut = int((rec.get("structure") or {}).get("appendix_start_page") or 0)
        toc = rec.get("toc") or []
        pages: Dict[int, List[str]] = {}
        for t in toc:
            lv = int(t.get("level") or 1)
            if lv > 3:
                continue
            title = str(t.get("title") or "").strip()
            if not title:
                continue
            if re.match(r"(?i)^(bibliography|references|index|preface|acknowledg|contents|dedication)\b", title):
                continue
            pg = int(t.get("page") or 0)
            if pg <= 0 or (cut > 0 and pg >= cut):
                continue
            low = title.lower()
            if any(k in low for k in kws):
                nm = re.sub(r"^\d+(?:\.\d+)*\s*", "", title)
                arr = pages.setdefault(pg, [])
                if nm and nm not in arr:
                    arr.append(nm)
        picked = sorted(pages.items(), key=lambda kv: kv[0])[:per_doc]
        for pg, names in picked:
            if not names:
                continue
            head = "；".join(names[:3])[:72]
            out.append({
                "source": doc, "page": str(pg),
                "text": f"《文献档案·相关章节（据目录定位）》{doc}：{head}（[Page {pg}]）。"
                        "仅可据此指出该主题所在章节/小节及页码（引用写成 [Page 页码]）、按标题概括其范围；"
                        "不要扩写标题之外的页内细节。",
            })
    return out


def _is_ref_meta(deps: Dict[str, Any], meta: Dict[str, Any], page: Any) -> bool:
    f1 = deps.get("is_reference_page")
    f2 = deps.get("is_reference_type")
    try:
        if callable(f1) and f1(page):
            return True
        if callable(f2) and f2(meta):
            return True
    except Exception:
        pass
    return False


_REF_START_CACHE: Dict[str, Any] = {"t": 0.0, "map": {}}


def _ref_start_pages(deps: Dict[str, Any]) -> Dict[str, int]:
    """各文献 references_start_page 的 5 秒缓存（避免每个片段都重读登记表 JSON）。"""
    now = time.time()
    if now - float(_REF_START_CACHE.get("t") or 0) < 5.0 and _REF_START_CACHE.get("map") is not None:
        return _REF_START_CACHE["map"]
    m: Dict[str, int] = {}
    try:
        for d, rec in (_registry(deps) or {}).items():
            rs = int(((rec or {}).get("structure") or {}).get("references_start_page") or 0)
            if rs > 0:
                m[str(d)] = rs
    except Exception:  # noqa: BLE001
        m = {}
    _REF_START_CACHE["t"] = now
    _REF_START_CACHE["map"] = m
    return m


def _is_ref_chunk(deps: Dict[str, Any], meta: Dict[str, Any], page: Any, text: str = "") -> bool:
    """该片段是否属于参考文献/文献列表页：除 meta.type=references 与 999 哨兵外，
    再按登记表的 references_start_page 过滤——否则参考文献条目页会被当正文检索命中，
    模型把作者/文献编号当依据，答案跑偏（例如问“解决了什么问题”却召回参考文献页）。"""
    if _is_ref_meta(deps, meta, page):
        return True
    try:
        source = str(meta.get("source") or "")
        rs = int(_ref_start_pages(deps).get(source) or 0)
        if rs <= 0:
            return False
        pg = int(str(page).strip())
        if pg > rs:
            return True
        if pg == rs:
            body = re.sub(r"^《第\s*\d+\s*页》[:：]?\s*", "", str(text or "")).strip()
            if re.match(r"(?i)^references\b", body) or len(re.findall(r"\[\d+\]\s*[A-Z]", body)) >= 2:
                return True
        return False
    except Exception:  # noqa: BLE001
        return False


def _push_chunk(ctx: Dict[str, Any], source: str, page: Any, text: str) -> None:
    if page is None:
        return
    pg = str(page).strip()
    if not pg:
        return
    if _is_junk_text(text):
        return
    for c in ctx["chunks"]:
        if c["page"] == pg and c["source"] == source and c["text"][:40] == text[:40]:
            return
    ctx["pages"].add(pg)
    ctx["chunks"].append({"source": source, "page": pg, "text": text})


_BM25_STOP = {
    "the", "and", "for", "with", "that", "this", "from", "are", "was", "were", "have", "has",
    "what", "which", "how", "why", "does", "did", "can", "could", "about", "into", "than",
    "then", "their", "there", "these", "those", "will", "would", "should", "your", "you",
    "论文", "文章", "什么", "怎么", "如何", "这个", "那个", "以及", "其中", "是否", "可以",
}


def _bm25_tokens(text: str) -> List[str]:
    """中英混合分词：英文/数字按词切，中文按二元组切，过滤停用词。"""
    s = (text or "").lower()
    toks: List[str] = []
    for t in re.findall(r"[a-z]+|\d+(?:\.\d+)?", s):
        if len(t) >= 2 and t not in _BM25_STOP:
            toks.append(t)
    for run in re.findall(r"[\u4e00-\u9fff]+", s):
        if len(run) == 1:
            if run not in _BM25_STOP:
                toks.append(run)
        else:
            for i in range(len(run) - 1):
                bg = run[i:i + 2]
                if bg not in _BM25_STOP:
                    toks.append(bg)
    return toks


_QUERY_CORE_FILLER_RE = re.compile(
    r"(请问|请帮我|帮我|帮忙|告诉我|给我|介绍一下|介绍|讲解一下|讲解|讲一下|讲讲|说说|说一下|"
    r"总结一下|总结|概括一下|概括|分析一下|分析|关于|有关|针对|对于|文献中|论文中|书中|本文|"
    r"这篇论文|这篇文献|这本书|该文献|里面|当中|的内容|内容|的部分|部分|章节|小节|是什么|有哪些|"
    r"有什么|是怎么|怎么|如何|为什么|为何|是否|能不能|可不可以|哪些|哪几|哪一|哪个|哪里|在哪|"
    r"是多少|有多少|多少|什么|一下|问题|知识|方面|"
    r"相关|主要|大概|简要|吗|呢|啊|呀|吧|的|了|和|与|及|在|中|里|是|有)")


def _query_core(text: str) -> str:
    """取问题里的实词核心（去掉“关于/内容/怎么/是什么”等虚词），用于判断主题词是否真的出现在原文。"""
    s = re.sub(r"[\s？?！!。，,、；;：:（）()《》“”\"']+", "", str(text or "").lower())
    prev = None
    while prev != s:
        prev = s
        s = _QUERY_CORE_FILLER_RE.sub("", s)
    return s.strip()


def _build_bm25_index(deps: Dict[str, Any], collection: Any, docs: List[str], where: Dict[str, Any]) -> Dict[str, Any]:
    """按当前文献范围构建 BM25 倒排（带缓存；文献库块数变化时自动重建）。"""
    cache = deps.setdefault("_bm25_cache", {})
    try:
        total = int(collection.count())
    except Exception:
        total = -1
    key = ("|".join(sorted(docs)), total)
    if key in cache:
        return cache[key]

    max_docs = int((deps.get("cfg") or {}).get("bm25_max_docs", 12000) or 12000)
    getk: Dict[str, Any] = {"include": ["documents", "metadatas"]}
    if where:
        getk["where"] = where
    if max_docs > 0:
        getk["limit"] = max_docs
    try:
        got = collection.get(**getk)
    except TypeError:
        getk.pop("limit", None)
        got = collection.get(**getk)

    docs_text = got.get("documents") or []
    metas = got.get("metadatas") or []
    items: List[Dict[str, Any]] = []
    df: Dict[str, int] = {}
    total_len = 0
    for text, meta in zip(docs_text, metas):
        meta = meta or {}
        if _is_ref_chunk(deps, meta, meta.get("page"), str(text or "")) or _is_junk_text(str(text or "")):
            continue
        toks = _bm25_tokens(str(text or ""))
        if not toks:
            continue
        tf: Dict[str, int] = {}
        for t in toks:
            tf[t] = tf.get(t, 0) + 1
        for t in tf:
            df[t] = df.get(t, 0) + 1
        items.append({"text": str(text or ""), "meta": meta, "tf": tf, "dl": len(toks)})
        total_len += len(toks)

    index = {
        "items": items,
        "df": df,
        "n": len(items),
        "avgdl": (total_len / len(items)) if items else 0.0,
    }
    # 只保留最近 4 个范围的索引，避免多文献切换时内存持续增长
    if len(cache) >= 4:
        cache.clear()
    cache[key] = index
    return index


def _bm25_rank(deps: Dict[str, Any], collection: Any, query: str, docs: List[str],
               where: Dict[str, Any], k: int) -> List[Dict[str, Any]]:
    q_terms = list(dict.fromkeys(_bm25_tokens(query)))[:24]
    if not q_terms:
        return []
    index = _build_bm25_index(deps, collection, docs, where)
    items, df, n, avgdl = index["items"], index["df"], index["n"], index["avgdl"]
    if not n or avgdl <= 0:
        return []
    k1, b = 1.5, 0.75
    idf = {
        t: math.log(1.0 + (n - df.get(t, 0) + 0.5) / (df.get(t, 0) + 0.5))
        for t in q_terms
    }
    scored = []
    for it in items:
        tf_map = it["tf"]
        s = 0.0
        for t in q_terms:
            f = tf_map.get(t)
            if not f:
                continue
            denom = f + k1 * (1.0 - b + b * it["dl"] / avgdl)
            s += idf[t] * (f * (k1 + 1.0) / denom)
        if s > 0:
            scored.append((s, it))
    scored.sort(key=lambda x: x[0], reverse=True)
    return [
        {"text": it["text"], "meta": it["meta"], "score": s, "via": "bm25"}
        for s, it in scored[: max(k * 3, 12)]
    ]


def _hybrid_retrieve(deps: Dict[str, Any], collection: Any, query: str, docs: List[str],
                     where: Dict[str, Any], k: int) -> tuple[List[Dict[str, Any]], str]:
    """Dense(Chroma) + BM25 稀疏检索 → RRF 融合 → 词项覆盖轻量重排。"""
    cfg = deps.get("cfg") or {}
    pool_k = max(int(cfg.get("hybrid_pool_k", k * 4)), k)
    rrf_k = float(cfg.get("hybrid_rrf_k", 60) or 60)
    w_dense = float(cfg.get("hybrid_dense_weight", 1.0) or 1.0)
    w_bm25 = float(cfg.get("hybrid_bm25_weight", 1.0) or 1.0)
    err = ""

    dense_hits: List[Dict[str, Any]] = []
    qk: Dict[str, Any] = {"query_texts": [query], "n_results": pool_k}
    if where:
        qk["where"] = where
    try:
        res = collection.query(**qk)
        if res and res.get("documents") and res["documents"][0]:
            for text, meta in zip(res["documents"][0], res["metadatas"][0]):
                meta = meta or {}
                if _is_ref_chunk(deps, meta, meta.get("page"), str(text or "")) or _is_junk_text(str(text or "")):
                    continue
                dense_hits.append({"text": str(text or ""), "meta": meta, "via": "dense"})
    except Exception as e:  # noqa: BLE001
        err = f"{type(e).__name__}: {e}"

    sparse_hits: List[Dict[str, Any]] = []
    try:
        sparse_hits = _bm25_rank(deps, collection, query, docs, where, k)
    except Exception as e:  # noqa: BLE001
        err = (err + " | " if err else "") + f"bm25: {type(e).__name__}: {e}"

    # RRF 融合（按文本去重，保留两路排名）
    fused: Dict[str, Dict[str, Any]] = {}
    for rank, hit in enumerate(dense_hits, 1):
        key = hit["text"][:160]
        slot = fused.setdefault(key, {"text": hit["text"], "meta": hit["meta"], "score": 0.0,
                                      "via": [], "q_terms": set()})
        slot["score"] += w_dense / (rrf_k + rank)
        slot["via"].append("dense")
    for rank, hit in enumerate(sparse_hits, 1):
        key = hit["text"][:160]
        slot = fused.setdefault(key, {"text": hit["text"], "meta": hit["meta"], "score": 0.0,
                                      "via": [], "q_terms": set()})
        slot["score"] += w_bm25 / (rrf_k + rank)
        slot["via"].append("bm25")
        slot["q_terms"] = set(hit.get("q_terms") or [])

    q_terms = list(dict.fromkeys(_bm25_tokens(query)))[:24]
    q_lower = query.strip().lower()
    ranked: List[Dict[str, Any]] = []
    for slot in fused.values():
        text = slot["text"]
        # 轻量重排：RRF 分为主，叠加查询词覆盖率与整串命中加成（不额外调模型）
        toks_text = text.lower()
        cover = 0.0
        if q_terms:
            hit_terms = sum(1 for t in q_terms if t in toks_text)
            cover = hit_terms / len(q_terms)
        phrase_bonus = 0.002 if len(q_lower) >= 4 and q_lower in toks_text else 0.0
        final = slot["score"] * (0.8 + 0.2 * cover) + phrase_bonus
        meta = slot["meta"]
        ranked.append({
            "text": text,
            "source": meta.get("source", "未知文献"),
            "page": meta.get("page"),
            "score": final,
            "via": "+".join(slot["via"]),
        })
    ranked.sort(key=lambda x: x["score"], reverse=True)
    return ranked[: pool_k], err


def _as_list(v: Any) -> List[Any]:
    if isinstance(v, list):
        return v
    if isinstance(v, str):
        s = v.strip()
        if not s:
            return []
        try:
            parsed = ast.literal_eval(s)
            if isinstance(parsed, (list, tuple)):
                return [x for x in parsed]
        except Exception:
            pass
        return [s]
    return [v] if v else []


def _page_text_from_collection(collection: Any, doc: str, page: Any,
                               prefer: str = "", max_chars: int = 0) -> str:
    try:
        got = collection.get(where={"source": doc}, include=["documents", "metadatas"])
    except Exception:
        return ""
    want = str(page)
    parts = []
    for text, meta in zip(got.get("documents") or [], got.get("metadatas") or []):
        m = meta or {}
        if str(m.get("page")) == want and not _is_junk_text(str(text or "")):
            parts.append(str(text or ""))
    if not parts:
        return ""
    if prefer:
        low = prefer.lower()
        parts.sort(key=lambda t: 0 if low in t.lower() else 1)
    if not max_chars:
        return parts[0]
    out = ""
    for p in parts:
        if len(out) + len(p) + 1 > max_chars:
            out += " " + p[: max(0, max_chars - len(out))]
            break
        out += (" " if out else "") + p
    return out


_ROW_SYNONYMS = (
    ("自注意力", ("self-attention",)),
    ("多头", ("multi-head",)),
    ("循环", ("recurrent", "rnn", "lstm")),
    ("卷积", ("convolution",)),
    ("前馈", ("feed-forward", "feed forward", "ffn")),
    ("位置编码", ("positional encoding",)),
)


def _table_row_score(row_name: str, question: str) -> int:
    rn = (row_name or "").lower().strip()
    q = (question or "").lower()
    if not rn:
        return 0
    key = re.sub(r"\(.*?\)", "", rn).strip()
    if rn in q:
        return 5
    if len(key) >= 4 and key in q:
        return 4
    for inner in re.findall(r"\((.*?)\)", rn):
        if len(inner.strip()) >= 2 and inner.strip() in q:
            return 3
    for zh, ens in _ROW_SYNONYMS:
        if zh in q:
            if rn in ens:
                return 4
            if any(e in rn for e in ens):
                return 3
    return 0


def _norm_expr(s: str) -> str:
    """复杂度/公式表达式归一：统一 ² → 2、·/× → *、去 ^ 与空格，便于字符串比对。"""
    t = (s or "").lower().replace("²", "2").replace("·", "*").replace("×", "*").replace("−", "-")
    return t.replace("^", "").replace(" ", "").replace("\u2009", "")


def _table_focus_rows(grid: Any, question: str) -> List[tuple]:
    """重点行：优先取问题点名的行（Self-Attention / Transformer (big) …），否则取最后 2 行（作者自提模型）。"""
    if not isinstance(grid, dict):
        return []
    header = [str(h or "").strip() for h in (grid.get("header") or [])]
    rows = [[str(c if c is not None else "").strip() for c in r] for r in (grid.get("rows") or [])]
    rows = [r for r in rows if r and r[0]]
    if not rows:
        return []
    scored = [(_table_row_score(r[0], question), r) for r in rows]
    best = max((s for s, _ in scored), default=0)
    named = [r for s, r in scored if best > 0 and s == best]
    if not named:
        named = rows[-2:] if len(rows) > 2 else rows
    out: List[tuple] = []
    for r in named:
        cells = []
        for i, val in enumerate(r):
            col = header[i] if i < len(header) else f"列{i + 1}"
            cells.append((col, val))
        out.append((r[0], cells))
    return out


def _table_focus_text(focus: List[tuple]) -> str:
    if not focus:
        return ""
    lines = ["【重点行逐列数值（逐格照抄，不得遗漏或改动；未给出=原表该格为空）】"]
    for row_name, cells in focus:
        parts = [f"{col}={val}" for col, val in cells[1:]] or [f"{col}={val}" for col, val in cells]
        lines.append(f"- {row_name}：" + " ｜ ".join(parts))
    return "\n".join(lines)


def _table_focus_issues(answer: str, ctx: Dict[str, Any]) -> List[str]:
    """表格重点行数值校验：问题点名的行（或作者模型行）里的数字与复杂度表达式必须全部出现在回答中。"""
    focus = ctx.get("_table_focus") or []
    if not focus:
        return []
    body = answer or ""
    norm_body = _norm_expr(body)
    missing: List[str] = []
    for row_name, cells in focus:
        for col, val in cells:
            v = str(val or "").strip()
            if not v or v == "未给出":
                continue
            if re.fullmatch(r"\d+(?:\.\d+)?", v):
                if not re.search(rf"(?<![\d.]){re.escape(v)}(?!\d)", body):
                    missing.append(f"{row_name} 的「{col}」= {v}")
            elif re.fullmatch(r"O\([^)]*\)", v.replace(" ", "")) and re.search(r"complex|复杂度", col, re.I):
                if _norm_expr(v) not in norm_body:
                    missing.append(f"{row_name} 的「{col}」= {v}")
    if missing:
        return ["表格重点行数值遗漏或写错：" + "；".join(missing[:6])
                + "。请按参考内容里的【重点行逐列数值】逐格照抄（列与值一一对应），原文没有的列写“未给出”，"
                  "不要漏列，也不要把一列的值套到另一列"]
    return []


def _caption_result(deps: Dict[str, Any], docs: List[str], message: str,
                    ctx: Dict[str, Any], lim: int) -> Dict[str, Any] | None:
    """图表题号定位：Table 2 / Figure 1 → 登记表题注页 → 取该页原文（题号不是页码）。"""
    m = _CAPTION_RE.search(message or "")
    if not m:
        return None
    raw_num = m.group(1) or m.group(2) or m.group(3)
    num = str(_cn_to_int(raw_num)) if raw_num else ""
    is_table = bool(re.search(r"(?i)table|tab|表格|表", m.group(0)))
    reg = _registry(deps)
    hits: List[Dict[str, Any]] = []
    for d in docs:
        st = ((reg.get(d) or {}).get("structure") or {})
        caps = (st.get("table_captions") or []) if is_table else (st.get("figure_captions") or [])
        for cap in caps:
            lab = str(cap.get("label") or "")
            if re.match(rf"(?i)^\s*(?:table|tab\.?|figure|fig\.?)\s*{re.escape(num)}\b", lab) or \
               re.match(rf"^\s*(?:表|图)\s*{re.escape(num)}\b", lab):
                hits.append({"source": d, "page": int(cap.get("page") or 0), "label": lab})
    if not hits or not deps.get("collection"):
        return None
    chunks = []
    for h in hits[:2]:
        caption = _snippet(re.sub(r"\s+", " ", h["label"]).strip(), 200)
        body = _page_text_from_collection(deps["collection"], h["source"], h["page"])
        grid_md = ""
        grid_obj: Any = None
        if is_table:
            st = ((reg.get(h["source"]) or {}).get("structure") or {})
            for t in (st.get("tables") or []):
                if int(t.get("page") or 0) == int(h["page"]) and isinstance(t.get("grid"), dict):
                    grid_obj = t["grid"]
                    grid_md = str(t["grid"].get("markdown") or "").strip()
                    break
        if grid_md:
            focus = _table_focus_rows(grid_obj, message)
            focus_txt = _table_focus_text(focus)
            text = (f"《图表题注定位》{caption}\n"
                    f"【表格重建（按 PDF 坐标对齐列，逐列对应；未给出=原表该格为空）】\n{grid_md}")
            if focus_txt:
                text += "\n" + focus_txt
            _push_chunk(ctx, h["source"], str(h["page"]), text)
            chunks.append({"source": h["source"], "page": str(h["page"]), "text": text})
            if focus:
                ctx["_table_focus"] = focus
                ctx["_table_page"] = str(h["page"])
                ctx["_table_grid_md"] = grid_md
                ctx["_table_caption"] = caption
        else:
            text = f"《图表题注定位》{caption}；该页原文：{_snippet(body, lim)}"
            _push_chunk(ctx, h["source"], str(h["page"]), text)
            chunks.append({"source": h["source"], "page": str(h["page"]), "text": _snippet(text, lim)})
    if not chunks:
        return None
    ctx["_served"] = len(ctx["chunks"])
    if is_table:
        ctx["_caption_mode"] = True
    return {"chunks": chunks, "count": len(chunks), "query": message,
            "retrieval": "图表题注定位（题注→原文页）",
            "hint": "图表编号已按题注定位到原文页：有【表格重建】时优先依据该行列对齐表作答（逐列给值、空列写未给出），"
                    "没有重建时只依据该页原文；参考内容末尾的【重点行逐列数值】是逐格转录的权威数值，"
                    "回答里必须把其中每个数值都按列写出来（漏一个都算错，禁止说某列未给出而实际原表有值）；"
                    "引用其 [Page X]，Table/Figure 后的编号不是页码，不要引用无关页"}


def _meta_result(deps: Dict[str, Any], docs: List[str], message: str,
                 ctx: Dict[str, Any]) -> Dict[str, Any] | None:
    """元数据直答：作者/机构/标题/年份/摘要等，取登记表 meta，统一引 [Page 1]。"""
    reg = _registry(deps)
    chunks = []
    for d in docs:
        meta = (reg.get(d) or {}).get("meta") or {}
        if not meta:
            continue
        title = str(meta.get("title") or d)
        authors = [str(x) for x in _as_list(meta.get("authors"))][:10]
        affs = list(dict.fromkeys(str(x) for x in _as_list(meta.get("affiliations"))))[:10]
        bits = [f"标题：{title}"]
        if authors:
            bits.append("作者：" + "、".join(authors))
        if affs:
            bits.append("作者机构：" + "、".join(affs))
        for k in ("year", "published", "date", "venue", "journal", "conference"):
            if meta.get(k):
                bits.append(f"{k}：{meta.get(k)}")
        abstract = re.sub(r"\s+", " ", str(meta.get("abstract") or "")).strip()
        if abstract:
            bits.append("摘要：" + abstract[:300])
        text = "《文献元数据》" + "；".join(bits)
        _push_chunk(ctx, d, "1", text)
        chunks.append({"source": d, "page": "1", "text": text})
    if not chunks:
        return None
    ctx["_served"] = len(ctx["chunks"])
    ctx["_meta_mode"] = True
    ctx["_meta_docs"] = list(docs)
    if len(docs) > 1:
        hint = ("参考内容包含 " + str(len(docs)) + " 篇已选文献的元数据：必须逐篇分别作答（每篇以《标题》开头标明属于哪篇），"
                "每篇给出标题、作者、机构（该篇元数据没有机构就写“该篇未提供机构”），不得只答其中一篇；"
                "每篇结论标注 [Page 1]；不得回答未找到，也不要补充元数据里没有的机构或人名")
    else:
        hint = "元数据已给出：直接据此回答并标注 [Page 1]；不得回答未找到，也不要补充元数据里没有的机构或人名"
    return {"chunks": chunks, "count": len(chunks), "query": message,
            "retrieval": "文献元数据（标题/作者/机构/年份/摘要）",
            "hint": hint}


# 结构信息题：这本书多少章 / 附录从哪页开始 / 参考文献多少条从哪页 / 全书多少页
_DOCINFO_Q_RE = re.compile(
    r"(?:多少|几|共|总共|一共)\s*(?:个|章)?\s*[章节]|"
    r"章节(?:数|数量|总数)|"
    r"附录.{0,12}(?:哪(?:一?页|页开始|页起|几页|页)|起始页|从哪|第几页|位置|多少页)|"
    r"(?:哪(?:一?页|页)|起始页|从哪).{0,8}附录|"
    r"参考文献.{0,12}(?:哪(?:一?页|页开始|页起|几页|页)|起始页|从哪|第几页|多少条|几条|多少篇|有多少(?:条|篇)?)|"
    r"(?:总|一共|共|全书|全文)?\s*(?:多少页|几页|总页数|页数|篇幅)",
    re.I)


def _docinfo_like(message: str) -> bool:
    return bool(_DOCINFO_Q_RE.search(message or ""))


def _docinfo_result(deps: Dict[str, Any], docs: List[str], message: str,
                    ctx: Dict[str, Any]) -> Dict[str, Any] | None:
    """文献结构信息直答：章数、附录/参考文献起始页、参考文献条数、总页数。
    取登记表 toc/structure（总页数取向量库最大页码）；每条事实按其来历页注册 chunk，
    hint 要求逐条引用对应页码。不依赖相似片段检索（“多少章/附录从哪页”这类词零重合会误拒答）。"""
    reg = _registry(deps)
    front_re = re.compile(
        r"(?i)^(preface|acknowledg|contents|dedication|foreword|prologue|index|bibliography|"
        r"references|appendix|about the author|list of)")
    chunks = []
    for d in docs:
        rec = reg.get(d) or {}
        st = rec.get("structure") or {}
        toc = rec.get("toc") or []
        meta = rec.get("meta") or {}
        title = str(meta.get("title") or d)
        lv1 = [t for t in toc if int(t.get("level") or 1) == 1 and t.get("title")]
        if not lv1:
            lv1 = [t for t in toc if t.get("title")]
        cut = int(st.get("appendix_start_page") or 0)
        pool = [t for t in lv1 if not front_re.match(str(t.get("title") or "").strip())] or lv1
        if cut > 0:
            pool = [t for t in pool if int(t.get("page") or 0) < cut] or pool

        def _nm(t: Dict[str, Any]) -> str:
            return re.sub(r"^\d+(?:\.\d+)*\s*", "", str(t.get("title") or "").strip())

        total_pages = 0
        col = deps.get("collection")
        if col is not None:
            try:
                got = col.get(where=_where_for([d]), include=["metadatas"])
                pgs = [int((m or {}).get("page") or 0) for m in (got.get("metadatas") or [])]
                pgs = [p for p in pgs if 0 < p < 999] or pgs  # 999 是整篇档案的哨兵页，不计入页数
                total_pages = max(pgs) if pgs else 0
            except Exception:  # noqa: BLE001
                total_pages = 0
        bits: List[str] = []
        if pool:
            bits.append(
                f"正文共 {len(pool)} 个一级章节/部分（第 1 章「{_nm(pool[0])}」起始 P{int(pool[0].get('page') or 1)}，"
                f"第 {len(pool)} 章「{_nm(pool[-1])}」起始 P{int(pool[-1].get('page') or 1)}）")
        if total_pages:
            bits.append(f"全书共 {total_pages} 页（按入库页码/PDF 页计）")
        if bits:
            text = f"《文献结构信息》《{title}》" + "；".join(bits) + "。"
            _push_chunk(ctx, d, "1", text)
            chunks.append({"source": d, "page": "1", "text": _snippet(text, 900)})
        if cut > 0:
            text = f"《文献结构信息·附录》《{title}》附录从第 {cut} 页开始（起始页 P{cut}）。"
            _push_chunk(ctx, d, str(cut), text)
            chunks.append({"source": d, "page": str(cut), "text": text})
        rstart = int(st.get("references_start_page") or 0)
        rcnt = int(st.get("references_count") or 0) or len(st.get("reference_entries") or [])
        if rstart > 0:
            extra = f"，共 {rcnt} 条" if rcnt else ""
            text = f"《文献结构信息·参考文献》《{title}》参考文献从第 {rstart} 页开始{extra}。"
            _push_chunk(ctx, d, str(rstart), text)
            chunks.append({"source": d, "page": str(rstart), "text": text})
    if not chunks:
        return None
    ctx["_served"] = len(ctx["chunks"])
    ctx["_docinfo_mode"] = True
    return {"chunks": chunks, "count": len(chunks), "query": message,
            "retrieval": "文献结构信息（登记表目录 + 结构字段）",
            "hint": "以上是文献结构信息：只依据这些条目回答并引用每条自带页码"
                    "（附录起始页引 [Page 附录页]、参考文献起始页引 [Page 参考文献页]、章数与总页数引 [Page 1]）；"
                    "用户只问哪项就答哪项，问章数必须给出总章数；不得回答未找到，也不要编造条目里没有的信息"}


def _chapter_result(deps: Dict[str, Any], docs: List[str], message: str,
                    ctx: Dict[str, Any]) -> Dict[str, Any] | None:
    """章节概览：第 N 章 / 最后一章 / 某章讲什么 → 目录定位起止页与该章小节。"""
    reg = _registry(deps)
    m = _CHAPTER_NUM_RE.search(message or "")
    want_num = _cn_to_int(m.group(1)) if m else 0
    last = bool(_LAST_CHAPTER_RE.search(message or ""))
    front_re = re.compile(
        r"(?i)^(preface|acknowledg|contents|dedication|foreword|prologue|index|bibliography|"
        r"references|appendix|about the author|list of)")
    chunks = []
    chapters = []
    for d in docs:
        rec = reg.get(d) or {}
        toc = rec.get("toc") or []
        lv1 = [t for t in toc if int(t.get("level") or 1) == 1 and t.get("title")]
        if not lv1:
            lv1 = [t for t in toc if t.get("title")]
        st = rec.get("structure") or {}
        cut = int(st.get("appendix_start_page") or 0)
        pool = [t for t in lv1 if not front_re.match(str(t.get("title") or "").strip())] or lv1
        if cut > 0:
            # 书类文献目录把附录（Notation/Mathematics/Probability 等）列成一级条目：
            # 按 structure 的附录起始页切掉，避免“最后一章”答成附录 P463 而不是第 21 章伦理。
            pool = [t for t in pool if int(t.get("page") or 0) < cut] or pool
        pick = None
        if last:
            pick = pool[-1] if pool else None
        elif want_num:
            for t in pool:
                tt = str(t.get("title") or "").strip()
                mm = re.match(r"(?i)^(?:chapter\s*)?(\d{1,2})\b", tt)
                if mm and int(mm.group(1)) == want_num:
                    pick = t
                    break
            if pick is None and 1 <= want_num <= len(pool):
                pick = pool[want_num - 1]
        if not pick:
            continue
        start = int(pick.get("page") or 1)
        title = re.sub(r"^\d+(?:\.\d+)*\s*", "", str(pick.get("title") or "").strip())
        nxt = None
        for t in lv1:
            pg = int(t.get("page") or 0)
            if pg > start and (nxt is None or pg < nxt):
                nxt = pg
        end = (nxt - 1) if nxt and nxt > start else start
        subs: List[tuple[str, int]] = []
        seen_sub = set()
        for t in toc:
            pg = int(t.get("page") or 0)
            lv = int(t.get("level") or 1)
            if lv in (2, 3) and start <= pg <= end and t.get("title"):
                nm = re.sub(r"^\d+(?:\.\d+)*\s*", "", str(t.get("title") or "").strip())
                if nm and nm != title and (nm, pg) not in seen_sub:
                    seen_sub.add((nm, pg))
                    subs.append((nm, pg))
        label = f"第 {want_num} 章" if want_num else ("最后一章" if last else "章节")
        text = f"《章节目录》{label} {title}（起始页 P{start}，至 P{end}）"
        if subs:
            text += "；本章小节：" + "；".join(f"{nm} P{pg}" for nm, pg in subs[:10])[:340]
        start_body = ""
        if deps.get("collection"):
            start_body = _page_text_from_collection(deps["collection"], d, start,
                                                    prefer=title, max_chars=700)
        if start_body:
            text += "；起始页原文：" + _snippet(start_body, 520)
        _push_chunk(ctx, d, str(start), text)
        chunks.append({"source": d, "page": str(start), "text": _snippet(text, 1000)})
        chapters.append({"doc": d, "label": label, "title": title, "start": start, "subs": subs})
        # 章节概览补每个小节首页原文（最多 4 个），让“第 N 章讲什么”有据列出 2~4 个要点，
        # 而不是只有起始页一两句话（也避免模型写“具体页码未在文献中找到”这种残句）。
        if deps.get("collection") and subs:
            for nm, pg in subs[:4]:
                body = _page_text_from_collection(deps["collection"], d, pg, prefer=nm, max_chars=420)
                if not body:
                    continue
                sub_text = f"《本章小节》{label} {title} · {nm}（P{pg}）：{_snippet(body, 380)}"
                _push_chunk(ctx, d, str(pg), sub_text)
                chunks.append({"source": d, "page": str(pg), "text": _snippet(sub_text, 800)})
    if not chunks:
        return None
    ctx["_served"] = len(ctx["chunks"])
    ctx["_chapter_mode"] = True
    return {"chunks": chunks, "count": len(chunks), "query": message,
            "retrieval": "目录章节（章节→起止页 + 小节原文）",
            "hint": "已按目录定位本章并附小节与原文：请依据本章小节，用 1./2./… 列出 2~4 个要点"
                    "（每点 1~2 句），句末标所在小节起始页 [Page X]（最多 4 个，不得编造页码）；"
                    "不得写“未在文献中找到相关数据”。"}


def _window_text(text: str, pos: int, budget: int, lead: int = 120) -> str:
    """取包含 pos 处关键词的窗口片段（关键词前留 lead 字，总长不超过 budget）。"""
    t = str(text or "")
    if len(t) <= budget:
        return t
    left = max(0, pos - lead)
    seg = t[left:left + budget]
    if len(seg) < budget:
        seg = t[max(0, len(t) - budget):]
    return seg


def _dataset_result(deps: Dict[str, Any], docs: List[str], message: str,
                    ctx: Dict[str, Any], lim: int) -> Dict[str, Any] | None:
    """数据集列举题：扫描整篇已入库正文（排除参考文献页），按数据集名各取一页（定义/使用处），
    每条上下文显式带「数据集名 + 页码」，确定性保证列全且页码对得上。"""
    if len(docs) != 1:
        return None
    collection = deps.get("collection")
    if collection is None:
        return None
    try:
        got = collection.get(where=_where_for(docs), include=["documents", "metadatas"])
    except Exception:  # noqa: BLE001
        return None
    texts = list(zip(got.get("documents") or [], got.get("metadatas") or []))
    reg = _registry(deps)
    refs_start = 0
    try:
        refs_start = int((((reg.get(docs[0]) or {}).get("structure") or {}).get("references_start_page")) or 0)
    except Exception:  # noqa: BLE001
        refs_start = 0
    found = []
    for label, pat in _DATASET_PATTERNS:
        rx = re.compile(pat, re.I)
        best = None
        count = 0
        for text, meta in texts:
            t = str(text or "")
            if not t or _is_junk_text(t):
                continue
            page = str((meta or {}).get("page") or "").strip()
            if not page:
                continue
            pg_num = int(page) if page.isdigit() else 0
            if refs_start and pg_num >= refs_start:
                continue  # 参考文献条目不算正文使用
            for m in rx.finditer(t):
                count += 1
                near = t[max(0, m.start() - 40): m.end() + 70]
                seg = t[m.start(): m.start() + 120]
                adj = bool(re.search(
                    re.escape(label) + r"\s*(Dataset|Data Set)|(?:dataset|data set)\s+[\w\- ]{0,12}" + re.escape(label)
                    + r"|" + re.escape(label) + r"[^.;]{0,40}?(?:dataset|data set)",
                    seg, re.I))
                defn = bool(re.search(
                    r"contain|consist|example|image|trained on|training|test set|label|classif|benchmark|corpus|task",
                    near, re.I))
                score = (4 if adj else 0) + (2 if defn else 0) + (1 if 120 <= len(t) <= 1200 else 0)
                cand = (score, -pg_num)
                if best is None or cand > best[0]:
                    best = (cand, label, page, t, m.start())
        if best and count >= 2:
            found.append((count, best[1], best[2], best[3], best[4]))
    if not found:
        return None
    found.sort(key=lambda x: -x[0])
    found = found[:6]
    labels: List[str] = []
    chunks: List[Dict[str, Any]] = []
    for count, label, page, text, pos in found:
        if label in labels:
            continue
        prefix = f"【数据集条目】名称：{label}；所在页：第 {page} 页。原文："
        budget = max(220, lim - len(prefix))
        excerpt = _window_text(text, pos, budget, lead=min(140, budget // 5))
        full = prefix + excerpt
        _push_chunk(ctx, docs[0], page, full)
        chunks.append({"source": docs[0], "page": page, "text": _snippet(full, lim)})
        labels.append(label)
    if not chunks:
        return None
    ctx["_served"] = len(ctx["chunks"])
    ctx["_dataset_mode"] = True
    ctx["_dataset_labels"] = labels
    return {"chunks": chunks, "count": len(chunks), "query": message,
            "retrieval": "数据集扫描（全文按数据集名定位，各取定义/使用页）",
            "hint": "检测到文献提到多个数据集：" + "、".join(labels)
                    + "。每条参考内容开头已标注该数据集对应页码，请逐个列出并照抄各自页码（最多 "
                    + str(len(labels)) + " 个），问“哪个”也要列全，不要只答一个。"}


_TABLE_TOPIC_RULES = (
    (re.compile(r"复杂度|complexity", re.I), re.compile(r"complexity|复杂度", re.I)),
    (re.compile(r"bleu", re.I), re.compile(r"bleu", re.I)),
    (re.compile(r"参数量|参数规模|模型大小|\bparams?\b|parameters?", re.I), re.compile(r"parameter|参数量|model size", re.I)),
    (re.compile(r"训练成本|算力|\bflops?\b|计算成本", re.I), re.compile(r"flop|training cost", re.I)),
)


def _table_topic_result(deps: Dict[str, Any], docs: List[str], message: str,
                        ctx: Dict[str, Any], lim: int) -> Dict[str, Any] | None:
    """指标类问题（复杂度/BLEU/参数量/训练成本）自动定位到对应表格，注入重建网格 + 重点行逐格数值。"""
    if len(docs) != 1:
        return None
    q = message or ""
    pat = None
    for q_re, cap_re in _TABLE_TOPIC_RULES:
        if q_re.search(q):
            pat = cap_re
            break
    if pat is None:
        return None
    reg = _registry(deps)
    d = docs[0]
    st = ((reg.get(d) or {}).get("structure") or {})
    hit = None
    for cap in (st.get("table_captions") or []):
        lab = str(cap.get("label") or "")
        if pat.search(lab):
            hit = {"source": d, "page": int(cap.get("page") or 0), "label": lab}
            break
    if not hit:
        return None
    grid_obj = None
    for t in (st.get("tables") or []):
        if int(t.get("page") or 0) == int(hit["page"]) and isinstance(t.get("grid"), dict):
            grid_obj = t["grid"]
            break
    if not grid_obj:
        return None
    grid_md = str(grid_obj.get("markdown") or "").strip()
    if not grid_md:
        return None
    caption = _snippet(re.sub(r"\s+", " ", hit["label"]).strip(), 200)
    focus = _table_focus_rows(grid_obj, q)
    focus_txt = _table_focus_text(focus)
    text = (f"《表格指标定位》{caption}\n"
            f"【表格重建（按 PDF 坐标对齐列，逐列对应；未给出=原表该格为空）】\n{grid_md}")
    if focus_txt:
        text += "\n" + focus_txt
    _push_chunk(ctx, d, str(hit["page"]), text)
    ctx["_served"] = len(ctx["chunks"])
    ctx["_table_topic_mode"] = True
    if focus:
        ctx["_table_focus"] = focus
        ctx["_table_page"] = str(hit["page"])
        ctx["_table_grid_md"] = grid_md
        ctx["_table_caption"] = caption
    return {"chunks": [{"source": d, "page": str(hit["page"]), "text": text}],
            "count": 1, "query": message,
            "retrieval": "表格指标定位（指标→题注→重建表）",
            "hint": "问题问的是表格里的某个指标（复杂度/BLEU/参数量/训练成本），已定位到原文表格并给出重建网格："
                    "必须依据【重点行逐列数值】逐格给出数值（每个数值都要出现，列与值一一对应），"
                    "复杂度表达式照抄原表（如 O(n2 · d) 写作 O(n²·d)），禁止自行推导或改写；"
                    f"引用其 [Page {hit['page']}]"}


def _tool_search_local(args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    deps = ctx["deps"]
    ctx.pop("_low_rel", None)
    cfg = deps.get("cfg") or {}
    collection = deps["collection"]
    query = str(args.get("query") or ctx["message"]).strip()
    k = int(_cfg(deps, "agent_search_k"))
    docs = args.get("doc_names") or ctx["target_docs"]
    if isinstance(docs, str):
        docs = [docs]
    docs = [str(d) for d in (docs or []) if str(d).strip()]
    where = _where_for(docs)
    lim = int(_cfg(deps, "agent_chunk_chars"))
    mq = str(ctx.get("message") or "")

    # 特殊题型确定性路由（不依赖 Planner 是否正确理解题型）：
    # 图表题号→题注页原文；章节→目录起止页与小节；作者/机构/标题/摘要→元数据。
    if _caption_like(mq):
        res = _caption_result(deps, docs, mq, ctx, lim)
        if res:
            return res
    # 指标类问题（复杂度/BLEU/参数量/训练成本）未点名表号时，按题注关键词自动定位到表格
    if len(docs) == 1 and any(q_re.search(mq) for q_re, _ in _TABLE_TOPIC_RULES):
        res = _table_topic_result(deps, docs, mq, ctx, lim)
        if res:
            return res
    # 数据集类问题：整篇扫描所有数据集并各取一页（问“哪个数据集”也要列全，不能只答一个）
    if _dataset_like(mq) and len(docs) == 1:
        res = _dataset_result(deps, docs, mq, ctx, lim)
        if res:
            return res
    if _is_chapter_like(mq):
        res = _chapter_result(deps, docs, mq, ctx)
        if res:
            return res
    if _is_meta_like(mq):
        res = _meta_result(deps, docs, mq, ctx)
        if res:
            return res
    # 结构信息题：一共多少章 / 附录从哪页开始 / 参考文献多少条 / 全书多少页
    if _docinfo_like(mq):
        res = _docinfo_result(deps, docs, mq, ctx)
        if res:
            return res

    # 概览类问题（主要内容/分三点总结/讲了什么/用到什么方法）与多文献对比：
    # 直接返回文献档案（元数据摘要 + 目录/方法概览），不再走"相似片段"检索——
    # 否则容易把 OCR 失败占位、致谢名单、图表题注、零散公式当成主要内容或方法。
    multi_target = len(ctx.get("target_docs") or []) > 1
    compare_msg = bool(ctx.get("_compare_mode")) or _is_compare_query(mq) or _is_compare_query(query)
    method_only = _is_method_query(mq) or _is_method_query(query)
    if compare_msg and re.search(r"方法|技术|架构|method|approach|technique", mq + " " + query, re.I):
        method_only = True
    archive_mode = (
        _is_overview_query(query, mq)
        or (multi_target and compare_msg and not _SPECIFIC_RE.search(mq))
    )
    if archive_mode:
        ov = _overview_hits(deps, docs, method_only=method_only)
        ov = ov[:max(k, len(docs) * 2)] if compare_msg else ov[:k]
        # 扫描件等没有题名/摘要/目录的文献：文献档案是空壳，改用它自己的检索片段兜底
        poor_docs = [d for d in docs if not _doc_has_archive(deps, d)]
        if poor_docs:
            ov = [h for h in ov if str(h.get("source")) not in poor_docs]
        out: List[Dict[str, Any]] = []
        for h in ov:
            _push_chunk(ctx, h["source"], h["page"], h["text"])
            out.append({"source": h["source"], "page": h["page"], "text": _snippet(h["text"], lim)})
        if poor_docs:
            ctx["_archive_poor_docs"] = poor_docs
            try:
                ph, _perr = _hybrid_retrieve(deps, collection, _expand_query(query or mq),
                                             poor_docs, _where_for(poor_docs), k)
            except Exception:  # noqa: BLE001
                ph = []
            for h in ph[:k]:
                _push_chunk(ctx, h["source"], h["page"], h["text"])
                out.append({"source": h["source"], "page": h["page"], "text": _snippet(h["text"], lim)})
        if out:
            if compare_msg:
                # 按主题给每篇找出相关章/小节（目录定位 + 起始页），避免模型把“没有专门章节/全面介绍”编反
                rel = _related_toc_hits(deps, docs, mq)
                topic_pages: Dict[str, List[str]] = {}
                for h in rel:
                    _push_chunk(ctx, h["source"], h["page"], h["text"])
                    tp = topic_pages.setdefault(str(h["source"]), [])
                    if str(h["page"]) not in tp:
                        tp.append(str(h["page"]))
                if topic_pages:
                    ctx["_topic_pages"] = topic_pages
                out += [{"source": h["source"], "page": h["page"], "text": _snippet(h["text"], lim)} for h in rel]
            ctx["_served"] = len(ctx["chunks"])
            # 目录里的正文章节起始页也是文献档案给出的证据（hint 明确可引章节起始页），同步放行
            for d in docs:
                rec = _registry(deps).get(d) or {}
                cut = int((rec.get("structure") or {}).get("appendix_start_page") or 0)
                for t in (rec.get("toc") or []):
                    if int(t.get("level") or 1) != 1:
                        continue
                    pg = int(t.get("page") or 0)
                    if pg > 0 and not (cut > 0 and pg >= cut):
                        ctx["pages"].add(str(pg))
            if compare_msg:
                ctx["_archive_multi"] = True
                hint = ("这是一次多文献对比：请按文献分条作答并注明属于哪篇文献，再给一段主要区别/共同点；"
                        "参考内容里的《相关章节（据目录定位）》给出与本题主题相关的章/小节及起始页，优先据此作答并可引其起始页；"
                        "每篇至少引用 1 个页码、每篇最多 2 个、全文最多 4 个，不要编造其它页码；"
                        "某篇没有对应内容时才可说明“该篇未涉及…”，严禁整篇拒答或说没有两篇文献；"
                        "目录里明明有相关章节时不得声称“没有专门章节/没有涉及”，"
                        "也不要把参考内容没写的细节概括成“全面介绍/历史发展/图像处理”之类")
                retrieval = "文献档案（多文献对比：" + ("方法概览 + 元数据 + 相关目录" if method_only else "元数据摘要 + 目录 + 相关目录") + "）"
            elif method_only:
                hint = ("严格按方法概览给出的类别逐条列出（类别名与顺序照抄，某类为空就不写）；"
                        "只引用这里给出的页码（最多 2 个），不要编造其它页码")
                retrieval = "文献档案（元数据摘要 + 目录章节；方法类问题直取）"
            else:
                hint = "按目录章节与摘要概括即可；引用页码用这里给出的页码（章节起始页），不要编造其它页码"
                retrieval = "文献档案（元数据摘要 + 目录章节；概览类问题直取）"
            if poor_docs:
                names = "》《".join(poor_docs)
                hint += (f"；其中《{names}》未提取到题名/摘要/目录（扫描件），参考内容里改用该篇的检索片段："
                         "只依据这些片段概括该篇内容并引用片段所标 [Page X]，"
                         "严禁根据文件名里的字样（如 img/图像、v1 等）猜测研究主题")
                retrieval += f"；扫描件《{names}》档案缺失→回退该篇混合检索片段"
            return {
                "chunks": out, "count": len(out), "query": query,
                "retrieval": retrieval,
                "hint": hint,
            }

    hybrid_on = bool(cfg.get("hybrid_retrieval", True))
    search_q = _expand_query(query)
    hits: List[Dict[str, Any]] = []
    err = ""
    if hybrid_on:
        hits, err = _hybrid_retrieve(deps, collection, search_q, docs, where, k)
    else:
        qk: Dict[str, Any] = {"query_texts": [search_q], "n_results": k}
        if where:
            qk["where"] = where
        try:
            res = collection.query(**qk)
            if res and res.get("documents") and res["documents"][0]:
                for text, meta in zip(res["documents"][0], res["metadatas"][0]):
                    meta = meta or {}
                    if _is_ref_chunk(deps, meta, meta.get("page"), str(text or "")) or _is_junk_text(str(text or "")):
                        continue
                    hits.append({"text": str(text or ""), "source": meta.get("source", "未知文献"),
                                 "page": meta.get("page"), "via": "dense"})
        except Exception as e:  # noqa: BLE001
            err = f"{type(e).__name__}: {e}"

    seen = set()
    for hit in hits:
        if len(ctx["chunks"]) - ctx["_served"] >= k:
            break
        text, source, page = hit["text"], hit["source"], hit["page"]
        if text in seen:
            continue
        seen.add(text)
        _push_chunk(ctx, source, page, text)

    # 稀疏兜底：混合检索不足 k 条时，对 query 里的英文 token / 小数 / 希腊字母做精确包含匹配
    min_len = int(cfg.get("rag_min_token_len", 4) or 4)
    tokens = re.findall(rf"[a-zA-Z]{{{min_len},}}|\d+\.\d+|β\d?|α\d?|γ\d?", search_q)
    tokens = list(dict.fromkeys(t.lower() for t in tokens))[:6]
    for tok in tokens:
        if len(ctx["chunks"]) - ctx["_served"] >= k:
            break
        try:
            getk: Dict[str, Any] = {"where_document": {"$contains": tok}, "limit": 2}
            if where:
                getk["where"] = where
            got = collection.get(**getk)
        except Exception:
            continue
        for text, meta in zip(got.get("documents") or [], got.get("metadatas") or []):
            meta = meta or {}
            if _is_ref_chunk(deps, meta, meta.get("page"), str(text or "")) or text in seen or _is_junk_text(str(text or "")):
                continue
            seen.add(text)
            _push_chunk(ctx, meta.get("source", "未知文献"), meta.get("page"), text)

    new_items = ctx["chunks"][ctx["_served"]:ctx["_served"] + k]
    ctx["_served"] += len(new_items)
    out = [{"source": c["source"], "page": c["page"], "text": _snippet(c["text"], lim)} for c in new_items]
    method = "Dense+BM25 混合检索（RRF 融合 + 词项覆盖重排）" if hybrid_on else "Dense 检索"
    # 低相关兜底：问题检索词（中文二元组 + 英文/数字/扩展词）在召回片段里一个都没出现 → 不硬答
    core = _query_core(query)
    core_terms = list(dict.fromkeys(_bm25_tokens(core))) if core else []
    ctx["_query_core"] = core
    low_rel = False
    if out:
        q_terms = list(dict.fromkeys(_bm25_tokens(search_q)))[:24]
        blob = " ".join(str(c.get("text") or "").lower() for c in new_items)
        # 中文问法扩展出的“具体概念”英文词（如 自注意力→self-attention）：命中任一 → 主题确实在片段里；
        # 只由“计算/问题/方法”等泛词扩展出的英文词不算依据（否则“量子计算”会被 compute 误判成有内容）
        _generic_src = ("计算", "问题", "方法", "结果", "作用", "影响", "意义", "原因", "为什么", "例子", "示例",
                        "定义", "含义", "过程", "流程", "步骤", "应用", "测试", "实验", "性能", "评估",
                        "总结", "结论", "内容", "结构")
        anchors: List[str] = []
        for zh, en in _QUERY_EXPAND:
            if zh in (query or "").lower() and zh not in _generic_src:
                anchors += [t for t in en.split() if len(t) >= 3]
        anchor_hit = any(t in blob for t in anchors)
        if q_terms:
            best = 0.0
            for c in new_items:
                low = str(c.get("text") or "").lower()
                hit = sum(1 for t in q_terms if t in low)
                best = max(best, hit / len(q_terms))
            core_hit = 0.0
            if core_terms:
                if core and core in blob:
                    core_hit = 1.0
                else:
                    for c in new_items:
                        low = str(c.get("text") or "").lower()
                        core_hit = max(core_hit, sum(1 for t in core_terms if t in low) / len(core_terms))
            absent_confident = bool(core) and core not in blob and not anchor_hit and core_hit < 0.5
            if best <= 0.0 or absent_confident:
                low_rel = True
    if low_rel:
        ctx["_low_rel"] = True
        return {"chunks": out, "count": len(out), "query": query,
                "retrieval": (method if not err else "Dense 检索（BM25 降级）") + "；低相关提示",
                "hint": "检索片段与问题主题词（“" + (core or "问题关键词") + "”）几乎没有字面重合，文献很可能没有涉及这个主题："
                        "先通读参考内容——只有原文确实出现了该主题或直接相关的内容时，才据原文作答并在关键句末标 [Page X]；"
                        "若原文没有涉及，整条回答只输出这一句“未在文献中找到相关数据。”（不要道歉、不要概括其它无关内容、不要带任何 [Page X]）；"
                        "严禁凭常识/背景知识介绍文献之外的内容（如教材常识、外部算法介绍），也不要把常识内容硬挂到检索页码上"}
    return {"chunks": out, "count": len(out), "query": query,
            "retrieval": method if not err else "Dense 检索（BM25 降级）",
            "hint": "引用片段时请使用 page 字段作为 [Page X] 来源" + (f"；query 检索异常: {err}" if err else "")}


def _tool_read_pages(args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    deps = ctx["deps"]
    collection = deps["collection"]
    doc = str(args.get("doc_name") or "").strip()
    if not doc:
        doc = ctx["target_docs"][0] if ctx["target_docs"] else ""
    if not doc:
        return {"error": "缺少 doc_name"}
    pages = args.get("pages") or []
    if isinstance(pages, (int, float, str)):
        pages = [pages]
    want = {str(p).strip() for p in pages if str(p).strip()}
    try:
        got = collection.get(where={"source": doc})
    except Exception as e:  # noqa: BLE001
        return {"error": f"读取失败: {e}"}
    max_n = int(_cfg(deps, "agent_read_pages_max"))
    lim = int(_cfg(deps, "agent_chunk_chars"))
    out = []
    for text, meta in zip(got.get("documents") or [], got.get("metadatas") or []):
        pg = str(meta.get("page", "")).strip()
        if pg not in want:
            continue
        if _is_ref_chunk(deps, meta, meta.get("page"), str(text or "")):
            continue
        _push_chunk(ctx, doc, pg, text)
        if len(out) < max_n * 2:
            out.append({"page": pg, "text": _snippet(text, lim)})
        if len(out) >= max_n * 2:
            break
    if out:
        ctx.pop("_low_rel", None)  # 已按页码读到原文：清除前一步检索的低相关标记
    return {"doc": doc, "pages": sorted(want), "chunks": out[:max_n], "count": len(out[:max_n])}


def _tool_cite_check(args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    return cite_check(args.get("refs", []), ctx["deps"])


def _dispatch_tool(name: str, args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    if name == "search_local":
        return _tool_search_local(args, ctx)
    if name == "read_pages":
        return _tool_read_pages(args, ctx)
    if name == "python_eval":
        return python_eval(str(args.get("code") or ""))
    if name == "cite_check":
        return _tool_cite_check(args, ctx)
    if name in LEGACY_TOOLS:
        fn = ctx["deps"].get("legacy_tool")
        if not callable(fn):
            return {"error": "legacy_tool 未注入"}
        res = fn(name, args, ctx["default_doc"], ctx.get("target_docs") or [])
        return res if isinstance(res, dict) else {"result": res}
    return {"error": f"未知工具 {name}"}


# ==========================================
# Planner
# ==========================================
def _normalize_plan(raw_steps: Any, max_steps: int) -> List[Dict[str, Any]]:
    steps_in = raw_steps if isinstance(raw_steps, list) else []
    steps: List[Dict[str, Any]] = []
    for i, s in enumerate(steps_in[:max_steps]):
        if not isinstance(s, dict):
            continue
        tool = str(s.get("tool") or "").strip()
        if not tool:
            continue
        args = s.get("args") if isinstance(s.get("args"), dict) else {}
        sid = str(s.get("id") if s.get("id") not in (None, "") else i + 1)
        deps_in = s.get("depends_on") if isinstance(s.get("depends_on"), list) else []
        steps.append({"id": sid, "tool": tool, "args": args,
                      "depends_on": [str(d) for d in deps_in], "why": str(s.get("why") or "")[:80]})
    valid_ids = {s["id"] for s in steps}
    for s in steps:
        s["depends_on"] = [d for d in s["depends_on"] if d in valid_ids and d != s["id"]]
    # 依赖成环时执行器会自动退化为按序执行，这里不额外处理
    return steps


def plan_task(deps: Dict[str, Any], message: str, target_docs: List[str],
              history: List[Dict[str, str]]) -> List[Dict[str, Any]]:
    docs_txt = "、".join(target_docs) if target_docs else "（未限定文献）"
    prompt = (
        _PLAN_SYSTEM.format(catalog=_TOOL_CATALOG)
        + "\n对话历史：\n" + _history_text(deps, history)
        + "\n已选文献：" + docs_txt
        + "\n用户请求：" + message + "\nJSON："
    )
    try:
        raw = deps["llm"](prompt, is_json=True).choices[0].message.content
        parse = deps.get("parse_json_loose")
        data = parse(raw) if callable(parse) else json.loads(raw)
        steps = data.get("steps") if isinstance(data, dict) else []
    except Exception:  # noqa: BLE001
        steps = [{"id": 1, "tool": "search_local", "args": {"query": message}, "why": "规划器降级：直接检索"}]
    return _normalize_plan(steps, int(_cfg(deps, "agent_plan_max_steps")))


# ==========================================
# Synthesizer / Critic
# ==========================================
def _context_text(ctx: Dict[str, Any]) -> str:
    deps = ctx["deps"]
    fmt = deps.get("format_rag_context")
    lim = int(_cfg(deps, "agent_chunk_chars"))
    if ctx.get("_caption_mode") or ctx.get("_table_topic_mode"):
        lim = max(lim, 2200)  # 表格重建的 markdown 表较长，不能截半张表
    lines = []
    for c in ctx["chunks"][:14]:
        text = _snippet(c["text"], lim)
        if callable(fmt):
            try:
                lines.append(fmt(c["source"], c["page"], text))
                continue
            except Exception:
                pass
        lines.append(f"《第 {c['page']} 页》（{c['source']}）：{text}")
    return "\n\n".join(lines)


def _tool_digest(trace: List[Dict[str, Any]], limit: int = 1400) -> str:
    parts = []
    for t in trace:
        if t["tool"] in ("search_local", "read_pages"):
            continue
        res = t.get("result")
        if t["tool"] == "citation_graph" and isinstance(res, dict) and res.get("report"):
            # 图谱工具只给 report 文本，避免模型拿 summary/pillars 按文献重复拼两遍
            res = {"report": res.get("report"), "note": res.get("note")}
        elif t["tool"] in ("generate_review", "future_work") and isinstance(res, dict):
            # 综述/未来工作：优先保留正文与 page_map（页码→文献），便于模型按文献归属引用
            res = {k: res.get(k) for k in ("review", "future_work", "page_map", "timeline", "docs") if k in res}
        cap = max(limit, 2800) if t["tool"] in ("generate_review", "future_work", "citation_graph", "ref_quality", "ref_drill") else limit
        s = json.dumps(res, ensure_ascii=False)
        parts.append(f"- {t['tool']} → {s[:cap]}")
    return "\n".join(parts)


def _memory_section(deps: Dict[str, Any], conv_id: str) -> str:
    """跨对话记忆注入块：仅当用户在本对话点过「带入记忆」才有内容。"""
    fn = deps.get("memory_block")
    if not callable(fn) or not conv_id:
        return ""
    try:
        block = str(fn(conv_id) or "").strip()
    except Exception:  # noqa: BLE001
        return ""
    if not block:
        return ""
    return ("\n\n【历史对话记忆（上一个对话的摘要，仅作背景参考；"
            "与用户当前说法冲突时，以用户当前说法为准）】\n" + block)


def _build_answer_messages(ctx: Dict[str, Any], trace: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    cfg = ctx["deps"].get("cfg") or {}
    history = ctx["history"]
    ctx_text = _context_text(ctx) or str(cfg.get("fallback_no_context") or "（无检索上下文，请依据工具结果回答；没有可溯源信息就如实说明未找到。）")
    digest = _tool_digest(trace)
    reg = _registry(ctx["deps"])

    def _title_of(d: str) -> str:
        meta = (reg.get(d) or {}).get("meta") or {}
        return str(meta.get("title") or d)

    multi = ""
    orig_docs = ctx.get("orig_docs") or ctx["target_docs"]
    if len(ctx["target_docs"]) > 1:
        title_list = "；".join(f"{d}（《{_title_of(d)}》）" for d in ctx["target_docs"])
        multi = ("\n【多文献对比模式】用户同时选中了 " + str(len(ctx["target_docs"])) + " 篇文献："
                 + title_list
                 + "。参考内容按文献分别给出档案；请按文献分条作答并注明每条属于哪篇文献（用文献标题或文件名），"
                   "再给一段主要区别/共同点；每篇至少引用 1 个页码、每篇最多 2 个、全文最多 4 个；"
                   "优先使用参考内容里的《相关章节（据目录定位）》：可以引其起始页说明该主题在各篇里对应哪些章/小节，"
                   "但只按章节标题概括范围，不要编造参考内容没写的细节（如“全面介绍/历史发展/图像处理”）；"
                   "只要某篇档案出现在参考内容里，就必须基于该档案作答，严禁整篇回答“未找到该文献/未找到相关数据”"
                   "或“没有两篇具体文献内容”；某篇确实没有对应内容时，先写清该篇实际讲了什么，再如实说“该篇未涉及…”，"
                   "并保留该篇的页码；"
                   "忽略历史对话里助手曾说过的“未找到 v7/未找到该文献”之类说法；"
                   "但若本轮工具结果是 citation_graph / generate_review / future_work 这类跨文献全局结果，"
                   "则按全局结果输出一份即可，不要按文献拆成重复的两份；"
                   "只使用【参考内容】里给出的信息，不要编造档案外的细节。")
    elif len(orig_docs) > 1 and ctx["target_docs"]:
        d0 = ctx["target_docs"][0]
        multi = (f"\n【单篇聚焦】用户虽然选了 {len(orig_docs)} 篇文献，但本轮问题明确只针对其中一篇："
                 f"《{_title_of(d0)}》（{d0}）。只依据这一篇的参考内容作答，不要混入其它文献，"
                 "也不要回答未找到该文献。")
    elif ctx.get("_dataset_mode"):
        labels = [str(x) for x in (ctx.get("_dataset_labels") or []) if str(x).strip()]
        multi = ("\n【数据集列举模式】用户问的是文献里用到了哪些数据集/测试数据。参考内容已按数据集逐条给出（共 "
                 + str(len(labels)) + " 个：" + "、".join(labels) + "）。要求："
                 "①把参考内容里出现的每个数据集都列出，一个数据集一条（可用 1./2./… 编号），"
                 "每条参考内容开头已写明「名称：X；所在页：第 N 页」，每条句末的 [Page X] 必须照抄该条目开头的页码，不要凭印象另行配页；"
                 "②即使用户问“哪个/是哪个数据集”，也必须把多个都列全，禁止只答一个；"
                 "③本模式下全文最多允许 " + str(max(2, len(labels))) + " 个页码，"
                 "不受前面“整个回答最多 3 个”的限制，但其它规则照旧；"
                 "④只列参考内容里出现过的数据集，不要补充参考内容以外的数据集，也不要写“未在文献中找到”。")
    elif ctx.get("_caption_mode") or ctx.get("_table_topic_mode"):
        multi = ("\n【表格题作答模式】用户问的是某张表格（Table N / 表 N）或表内指标（复杂度 / BLEU / 参数量 / 训练成本）。要求："
                 "①参考内容末尾的【重点行逐列数值】是逐格转录的权威数值，回答必须把其中每个数值都写出来（按列对齐），"
                 "漏一个都算错，也不得把一列的值复制到另一列；"
                 "②用户点名了具体模型/行就只答这些；用户没有点名时只答最后 2 个模型行（作者自提模型/最佳结果），"
                 "复杂度题只答对应行（如 Self-Attention），整条回答控制在 4 行以内；"
                 "③复杂度表达式照抄原表（如 O(n2 · d) 写作 O(n²·d)），严禁自行推导或改写复杂度；"
                 "④原表某列没有数值就写“未给出”；⑤引用该表所在页 [Page X]。")
    _tool_ok = [t for t in trace if t.get("ok") and t.get("tool") not in (
        "search_local", "read_pages", "cite_check", "python_eval")]
    if not ctx.get("chunks") and not _tool_ok:
        multi += ("\n【无可用检索内容】本轮没有检索到任何文献片段（可能该文献尚未解析完成、为扫描件，或问题与文献无关）。"
                  "若用户问的是文献内容，请回答“当前文献暂无可用文本片段（可能尚未完成解析或为扫描件），"
                  "请确认已上传并完成解析后再试。”，不要编造任何内容与页码；若问题明显与学术无关，按规则 5 回答。")
    elif not ctx.get("chunks") and _tool_ok:
        multi += ("\n【工具结果模式】本轮没有检索片段，但工具已成功返回结果（见【工具结果摘要】）："
                  "请直接依据工具结果作答，严禁回答“暂无可用文本片段”或“未找到”；"
                  "图谱类结果按 summary/pillars/local_edges 的字段如实整理（基石论文列出名称、被引次数/入度）；"
                  "若工具是 citation_graph 且返回了 report，就直接以 report 的全局结论为骨架输出一份"
                  "（概览行、已选文献互引、基石论文列表），严禁按文献拆开把同一份基石清单重复罗列多遍；"
                  "若工具是 generate_review / future_work：直接以返回的 review / future_work 文本为正文整理输出，"
                  "保留其中每个 [Page X] 及其所属文献（对照 page_map），不要删改来源或另行编造页码；"
                  "严禁写“未在参考内容中提供/未在工具结果中提供”，也严禁基于标题给一般性建议或自行补充方向；"
                  "工具结果里没有覆盖的文献内容就不要展开，只如实整理工具已返回的部分；"
                  "综述/框架/检索类结果按返回字段整理；若工具是 translate_academic：只输出英文译文本身，"
                  "严禁在译文末尾或任何位置附加 [Page X] / Page N 等页码；不得编造工具结果里没有的内容。")
    system_prompt = (
        "你是 PaperPilot 智能科研 Agent，具备任务规划、工具调用与自我校验能力。\n"
        + _RULES + multi
        + _memory_section(ctx["deps"], ctx.get("conv_id") or "")
        + "\n\n【对话历史（仅用于理解追问指代，不是本轮事实来源；与参考内容冲突时以参考内容为准）】\n"
        + _history_text(ctx["deps"], history)
        + "\n\n【工具结果摘要】\n" + (digest or "（无）")
        + "\n\n【参考内容（唯一可信的页码来源）】\n" + ctx_text
    )
    return [{"role": "system", "content": system_prompt},
            {"role": "user", "content": ctx["message"]}]


_NUM_ITEM_RE = re.compile(
    r"^\s*(?:#{1,4}\s*)?(?:\*\*)?\s*(?:"
    r"\d{1,2}\s*[.、)）]|"
    r"[（(]\s*\d{1,2}\s*[）)]|"
    r"[一二三四五六七八九十]\s*[、.．]|"
    r"第[一二三四五六七八九十\d]{1,2}\s*[点条方面]|"
    r"[①②③④⑤⑥⑦⑧⑨⑩]"
    r")")
_BULLET_LINE_RE = re.compile(r"^\s*[-*•·]\s+")


def _page_texts(ctx: Dict[str, Any]) -> Dict[str, str]:
    lim = int(_cfg(ctx["deps"], "agent_chunk_chars"))
    pages: Dict[str, str] = {}
    for c in ctx.get("chunks") or []:
        pg = str(c.get("page", "")).strip()
        if not pg:
            continue
        pages[pg] = pages.get(pg, "") + "\n" + _snippet(c.get("text", ""), lim)
    return pages


def _contains_num(text: str, tok: str) -> bool:
    plain = (text or "").replace(",", "")
    digits = (tok or "").replace(",", "").rstrip("%％").strip()
    if not digits:
        return False
    return bool(re.search(rf"(?<![\d.]){re.escape(digits)}(?!\d)", plain))


_PAGE_CITE_RE = re.compile(r"\[Page\s*(\d+(?:\s*[,，、]\s*\d+)*)\]")


def _cited_pages(text: str) -> List[str]:
    """解析所有引用页码，兼容 [Page 8] 与界面支持的多页写法 [Page 221, 222, 227]。"""
    out: List[str] = []
    for m in _PAGE_CITE_RE.finditer(text or ""):
        out.extend(re.findall(r"\d+", m.group(1)))
    return out


def _numeric_issues(answer: str, ctx: Dict[str, Any]) -> List[str]:
    """数值归页校验：回答中带小数的/3 位以上的数值，必须真的出现在所引 [Page X] 那一页的原文里。"""
    pages = _page_texts(ctx)
    if not pages:
        return []
    issues: List[str] = []
    seen = set()
    num_re = re.compile(r"(?<![A-Za-z0-9_.])(\d{1,3}(?:,\d{3})+|\d+\.\d+|\d{3,})(?:\s*[%％])?(?![A-Za-z0-9_.])")
    for raw_line in (answer or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        cps = _cited_pages(line)
        if not cps:
            continue
        plain_line = _PAGE_CITE_RE.sub(" ", line)
        for m in num_re.finditer(plain_line):
            tok = m.group(1)
            digits = tok.replace(",", "")
            if re.fullmatch(r"(?:19|20)\d{2}", digits):
                continue  # 年份不做归页校验
            if digits in seen:
                continue
            cited_text = "".join(pages.get(p, "") for p in cps)
            if _contains_num(cited_text, tok):
                continue
            hit_pages = [p for p, t in pages.items() if _contains_num(t, tok)]
            if hit_pages:
                hp = sorted(hit_pages, key=lambda x: (len(x), x))[:2]
                ref = "、".join(f"[Page {p}]" for p in hp)
                cited = "、".join(f"[Page {p}]" for p in sorted(set(cps)))
                issues.append(f"数值 {digits} 的引用页不对：所引 {cited} 原文不含该数值，"
                              f"它实际出现在 {ref}，请把该数值所在句的引用改为实际页码")
            else:
                issues.append(f"数值 {digits} 在所引页码的原文中找不到依据，"
                              "请删除该数值或改为有依据的表述")
            seen.add(digits)
            if len(issues) >= 4:
                return issues
    return issues


_SENT_SPLIT_RE = re.compile(r"(?<=[。！？!?；;])")
_NUM_CHECK_RE = re.compile(
    r"(?<![A-Za-z0-9_.])(\d{1,3}(?:,\d{3})+|\d+\.\d+|\d{3,})(?:\s*[%％])?(?![A-Za-z0-9_.])")


_CITE_ONLY_LINE_RE = re.compile(r"^(?:\s*\[Page\s*\d+(?:\s*[,，、]\s*\d+)*\])+\s*$")
_CITE_ONLY_SEG_RE = re.compile(r"^(?:\s*\[Page[^\]]*\])+\s*$")
_PAGE_QUOTED_RE = re.compile(
    r"《\s*第\s*(\d+)\s*页\s*》|[（(【\[]\s*第\s*(\d+)\s*页\s*[）)】\]]")
_PAGE_PLAIN_ZH_RE = re.compile(r"第\s*(\d+)\s*页")
# “起始页 P221 / 见 P221 / 页码：P221”这类抄目录的写法 → [Page 221]
_PAGE_LEAD_RE = re.compile(
    r"(?:起始页|起始于|页码|参见|见)\s*[:：]?\s*(?:[Pp]\s*(\d{1,4})|(\d{1,4})\s*页)")
_PAGE_PAREN_P_RE = re.compile(r"[（(]\s*[Pp]\s*(\d{1,4})\s*[）)]")


def _normalize_page_forms(text: str) -> str:
    """把模型偶发的页码写法统一成合法引用格式 [Page X]：
    ① 带括号/书名号的“《第 7 页》/（第 7 页）/【第 7 页】”一律转 [Page 7]；
    ② “起始页 P221 / 见 P221 / （P221）”这类抄目录的写法转 [Page 221]（不动 NVIDIA P100 这类型号）；
    ③ 整条回答一个 [Page X] 都没有时，把裸写的“第 7 页”也转成 [Page 7]。"""
    if not text:
        return text

    def _rep(m: "re.Match") -> str:
        num = m.group(1) or m.group(2)
        return f"[Page {num}]"

    t = re.sub(r"[\[【（(]\s*[^\[\]【】（）()\n]{0,80}?[|｜]\s*Page\s*(\d+(?:\s*[,，、]\s*\d+)*)\s*[\]】）)]",
               lambda m: f"[Page {m.group(1)}]", text)
    t = _PAGE_QUOTED_RE.sub(_rep, t)
    t = _PAGE_LEAD_RE.sub(lambda m: f"[Page {m.group(1) or m.group(2)}]", t)
    t = _PAGE_PAREN_P_RE.sub(lambda m: f" [Page {m.group(1)}] ", t)
    t = re.sub(r"[（(]\s*(\[Page \d+\])\s*[）)]", r"\1", t)
    if not _PAGE_CITE_RE.search(t):
        t = _PAGE_PLAIN_ZH_RE.sub(lambda m: f"[Page {m.group(1)}]", t)
    # ④ 清掉非法的纯数字引用（如句尾孤立的 [7]）：规则要求引用只能写 [Page X]；表格行内的 [18] 属原表内容，保留
    t = "\n".join(
        ln if ln.lstrip().startswith("|") else re.sub(r"[ \t]*\[\d{1,3}\]", "", ln)
        for ln in t.split("\n")
    )
    return t


_TOPIC_FLUFF_FIX = (
    (re.compile(r"(?:较为|非常|比较)?全面(?:地)?介绍"), "介绍"),
    (re.compile(r"(?:较为|非常|比较)?全面理解"), "理解"),
    (re.compile(r"(?:较为|非常|比较)?全面"), ""),
    (re.compile(r"历史的?发展"), "发展脉络"),
    (re.compile(r"(?:不同|各个)领域的应用"), "相关应用"),
)


def _clean_topic_fluff(answer: str, ctx: Dict[str, Any]) -> str:
    """多文献主题对比：把模型爱用的目录外泛化辞令（全面介绍/较为全面…）确定性替换成中性表述，
    避免 Critic 与模型在“全面/泛化”措辞上反复拉锯（提示词里越禁越说）。"""
    if not (ctx.get("_topic_pages") or {}):
        return answer
    t = answer or ""
    for rx, rep in _TOPIC_FLUFF_FIX:
        t = rx.sub(rep, t)
    t = re.sub(r"[，,、]\s*([。；;.!?！？])", r"\1", t)
    t = re.sub(r"[，,]\s*([，,])", r"\1", t)
    return t


def _fold_standalone_cites(answer: str) -> str:
    """把独占一行（模型常把 [Page X] 另起一行放在段末）的引用并回上一行，便于之后按句归页。"""
    out: List[str] = []
    for raw in (answer or "").splitlines():
        st = raw.strip()
        if out and st and _CITE_ONLY_LINE_RE.match(st):
            out[-1] = out[-1].rstrip() + " " + st
        else:
            out.append(raw)
    return "\n".join(out)


def _align_cites(answer: str, ctx: Dict[str, Any]) -> str:
    """确定性引用归页（自检前执行，只改 [Page X]、不改正文）：
    ① 独占一行的 [Page X] 先并回上一句；
    ② 句中 3 位以上数字/小数不在所引页原文里 → 改引该数字真实出现的页（如“附录从第 451 页开始 [Page 1]”→ [Page 451]）；
    ③ 句中强专有名词（RNN / MNIST / BLEU…）在所引页一个都没出现 → 改引出现该术语的页。
    """
    pages = _page_texts(ctx)
    if not pages or not answer:
        return answer
    lim = max(1, _cite_limit(ctx))
    folded = _fold_standalone_cites(answer)
    out: List[str] = []
    for raw in folded.split("\n"):
        if not _PAGE_CITE_RE.search(raw):
            out.append(raw)
            continue
        segs = _SENT_SPLIT_RE.split(raw)
        # 引用单独成句段的，并回前一句
        merged_segs: List[str] = []
        for s in segs:
            if merged_segs and s.strip() and _CITE_ONLY_SEG_RE.match(s):
                merged_segs[-1] = merged_segs[-1] + s
            else:
                merged_segs.append(s)
        new_segs: List[str] = []
        for seg in merged_segs:
            cps = _cited_pages(seg)
            if not cps:
                new_segs.append(seg)
                continue
            plain = _PAGE_CITE_RE.sub(" ", seg)
            keep: List[str] = []
            hits: List[str] = []
            for m in _NUM_CHECK_RE.finditer(plain):
                tok = m.group(1)
                digits = tok.replace(",", "")
                if re.fullmatch(r"(?:19|20)\d{2}", digits):
                    continue  # 年份不做归页
                cov = [p for p in cps if _contains_num(pages.get(p, ""), tok)]
                if cov:
                    for p in cov:
                        if p not in keep:
                            keep.append(p)
                    continue
                hp = [p for p, t in pages.items() if _contains_num(t, tok)]
                hp.sort(key=lambda x: (len(x), x))
                for p in hp[:2]:
                    if p not in hits:
                        hits.append(p)
            # 强专有名词归页：所引页一个术语都没出现 → 改引出现该术语的页（优先已引页相容的页）
            ents = [mm.group(0).strip("-–") for mm in _STRONG_ENTITY_RE.finditer(plain)]
            ents = [e for e in ents if len(e) >= 3 and e not in _ENTITY_STOP][:4]
            if ents and not any(any(e.lower() in pages.get(p, "").lower() for e in ents) for p in cps):
                for e in ents:
                    ep = [p for p, t in pages.items() if e.lower() in t.lower() and p not in cps]
                    ep.sort(key=lambda x: (len(x), x))
                    for p in ep[:1]:
                        if p not in hits:
                            hits.append(p)
            if not hits:
                new_segs.append(seg)
                continue
            merged = (keep + hits)[:lim]
            if not merged:
                new_segs.append(seg)
                continue
            stripped = _PAGE_CITE_RE.sub("", seg).rstrip()
            stripped = re.sub(r"[ \t]+([。！？!?；;，,.])", r"\1", stripped)
            cite_md = " ".join(f"[Page {p}]" for p in merged)
            m_end = re.search(r"([。！？!?；;])\s*$", stripped)
            if m_end:
                new_segs.append(stripped[:m_end.start()].rstrip() + " " + cite_md + m_end.group(1))
            else:
                new_segs.append(stripped.rstrip() + " " + cite_md)
        out.append("".join(new_segs))
    return "\n".join(out)


def _align_docinfo_cites(answer: str, ctx: Dict[str, Any]) -> str:
    """兼容旧调用名：现在统一走通用引用归页 _align_cites。"""
    return _align_cites(answer, ctx)


def _preclean_cites(answer: str, ctx: Dict[str, Any]) -> str:
    """自检前的机械清理：删掉不在上下文里的 [Page X]、超限只留前 lim 个（只动引用，不改正文）。
    机械问题由确定性代码先修掉，避免 Critic 为“多标/引了不存在页”白拦一轮；
    若清理后一个合法引用都不剩，则原样返回，交给 Critic 要求补引用。"""
    text = answer or ""
    valid = {str(p) for p in (ctx.get("pages") or set())}
    if not text:
        return text
    if not valid and not ctx.get("chunks"):
        # 纯工具结果（图谱/综述/arXiv/翻译等）没有可溯源页码：删掉模型自造的 [Page X] 与裸写 Page N
        cleaned = _PAGE_CITE_RE.sub("", text)
        cleaned = re.sub(r"(?<![A-Za-z\[])Page\s+\d+(?:\s*[,，、]\s*\d+)*", "", cleaned)
        cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
        cleaned = re.sub(r"[ \t]+([，。；、,.;])", r"\1", cleaned)
        return cleaned.strip()
    if not _PAGE_CITE_RE.search(text):
        return text
    if not valid:
        return text
    lim = max(1, _cite_limit(ctx))
    kept: List[str] = []
    # 多文献主题对比：只允许引该篇《相关章节》给出的起始页（与 Critic 的主题页校验一致）
    topic = ctx.get("_topic_pages") or {}
    src_by_page: Dict[str, set] = {}
    if topic:
        for c in ctx.get("chunks") or []:
            src_by_page.setdefault(str(c.get("page")), set()).add(str(c.get("source")))

    def _ok(p: str) -> bool:
        if p not in valid:
            return False
        if not topic:
            return True
        for s in (src_by_page.get(p) or set()):
            if s in topic and p not in {str(x) for x in (topic.get(s) or [])}:
                return False
        return True

    def _cap(m: "re.Match") -> str:
        nums = [x.strip() for x in re.split(r"[,，、]", m.group(1)) if x.strip()]
        parts: List[str] = []
        for p in nums:
            if not _ok(p):
                continue
            if p not in kept:
                if len(kept) >= lim:
                    continue
                kept.append(p)
            parts.append(f"[Page {p}]")
        return " ".join(parts)

    cleaned = _PAGE_CITE_RE.sub(_cap, text)
    if not kept:
        return text
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"[ \t]+([，。；、,.;])", r"\1", cleaned)
    return cleaned


def _ensure_cited_if_single_page(answer: str, ctx: Dict[str, Any]) -> str:
    """回答没有任何 [Page X] 且本轮参考内容只来自一个页面：全部内容都只能出自该页，
    在文末补一个 [Page X]（如 Table 题模型只输出 markdown 表、漏标页），避免 Critic 白拦一轮。"""
    text = answer or ""
    if not text.strip() or _PAGE_CITE_RE.search(text) or ctx.get("_no_cite_mode"):
        return text
    if _REFUSAL_TEXT_RE.search(text) or len(text.strip()) < 12:
        return text
    chunks = ctx.get("chunks") or []
    pgs = list(dict.fromkeys(str(c.get("page")) for c in chunks if str(c.get("page") or "").strip()))
    if len(pgs) != 1:
        return text
    pg = pgs[0]
    if pg not in {str(p) for p in (ctx.get("pages") or set())}:
        return text
    # 末句本身是否定/未提供结论时不要在文末硬挂页码（否则“无法给出机构信息 [Page 1]”像有出处）
    tail = [s for s in re.split(r"[。！？!?\n]+", text) if s.strip()]
    if tail and _ABSENT_CLAUSE_RE.search(tail[-1]):
        return text
    return text.rstrip() + f" [Page {pg}]"


_ABSENT_CLAUSE_RE = re.compile(
    r"(未在文献中找到|未能在文献中找到|未找到|没有找到|未能找到|未提及|未涉及|没有提到|没有提及|"
    r"未包含|没有包含|未给出|没有给出|未提供|没有提供|并未提供|并未提及|并未给出|并未涉及|"
    r"没有涉及|没有提供|不涉及|不包含|未讨论|没有讨论|无法确认|无法回答|无法给出|"
    r"抱歉，我是科研助手)")

_NEG_HEAD_FILLER_RE = re.compile(
    r"(参考内容|参考文献|参考材料|参考|文献|书中|文中|本书|本文|原文|内容|上下文|材料|资料|提供|上述|以上|"
    r"这些|该|本|的|在|中|里|根据|从|其中|但|但是|而|而且|并且|且|也|同样|另外|此外|因此|所以|不过|"
    r"然而|并|还|又|都|均|则|就|是|有|显示|表明|介绍|讨论|提到|提及|说明|指出|总结|概括|来说|综上)")


def _has_positive_claim(head: str) -> bool:
    rest = _NEG_HEAD_FILLER_RE.sub("", head or "")
    rest = re.sub(r"[\s，,。；;：:、（）()《》“”\"'—\-…·]+", "", rest)
    return len(rest) >= 4


def _strip_cites_on_absent(answer: str) -> str:
    """否定表述不挂依据页码：按句处理——
    1) 整句只是否定结论（否定词前没有实质肯定内容）→ 删掉该句全部 [Page X]；
    2) 一句里先肯定后否定（“介绍了…但没有提及量子计算 [Page 39]”）→ 只删否定词之后的 [Page X]，
       肯定部分自己的页码保留。"""
    text = answer or ""
    if not text.strip() or not _PAGE_CITE_RE.search(text):
        return text
    out: List[str] = []
    changed = False
    segs = re.split(r"(?<=[。！？!?\n])", text)
    merged: List[str] = []
    for seg in segs:
        # 句号之后单独飘着的 " [Page 1]" 并回上一句，才能跟着上一句一起判定
        if merged and not re.sub(r"\[Page[^\]]*\]", "", seg).strip(" \t\r\n"):
            merged[-1] = merged[-1] + seg
        else:
            merged.append(seg)
    for seg in merged:
        if not seg.strip() or not _PAGE_CITE_RE.search(seg):
            out.append(seg)
            continue
        m = _ABSENT_CLAUSE_RE.search(seg)
        if not m:
            out.append(seg)
            continue
        if not _has_positive_claim(seg[: m.start()]):
            new_seg = _PAGE_CITE_RE.sub("", seg)
        else:
            new_seg = _PAGE_CITE_RE.sub(
                lambda cm: "" if cm.start() > m.start() else cm.group(0), seg)
        if new_seg != seg:
            changed = True
        out.append(new_seg)
    if not changed:
        return text
    cleaned = "".join(out)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"[ \t]+([，。；、,.;])", r"\1", cleaned)
    cleaned = re.sub(r"(?m)[ \t]+$", "", cleaned)
    return cleaned.strip()


_OFFTOPIC_ECHO_RE = re.compile(
    r"抱歉[，,]\s*我是科研助手[，,]\s*只能回答与学术文献相关的问题[。！!]?\s*")


def _strip_offtopic_echo(answer: str) -> str:
    """模型把“只能回答学术文献问题”的拒答套话串进正常回答开头时删掉该句（整篇只有这句才保留）。"""
    text = answer or ""
    if not _OFFTOPIC_ECHO_RE.search(text):
        return text
    rest = _OFFTOPIC_ECHO_RE.sub("", text).strip()
    if len(rest) < 6:
        return text
    return rest


def _low_rel_finalize(answer: str, ctx: Dict[str, Any]) -> str:
    """低相关题（问题主题词在参考内容里完全没出现）且最终回答没有任何原文页码 → 统一收口为干净拒答，
    避免“抱歉我是科研助手… / 根据参考内容概括…”之类脏话术或常识性描述混进答案。"""
    if not ctx.get("_low_rel"):
        return answer
    text = (answer or "").strip()
    if not text:
        return text
    if _PAGE_CITE_RE.search(text):
        return text
    if len(text) <= 30 and _ABSENT_CLAUSE_RE.search(text):
        return text
    return "未在文献中找到相关数据。"


def _dup_value_issues(answer: str, ctx: Dict[str, Any]) -> List[str]:
    """表格题防串列：同一数值（3 位以上/小数）在回答里被重复套用，但所引页原文里只出现 1 次
    → 疑似把一列的值复制到另一列（如把 EN-DE 的 27.3 也写成 EN-FR 的 27.3）。"""
    if not ctx.get("_caption_mode"):
        return []
    pages = _page_texts(ctx)
    if not pages:
        return []
    body = _PAGE_CITE_RE.sub(" ", answer or "")
    cps = [p for p in dict.fromkeys(_cited_pages(answer or "")) if p in pages]
    if not cps:
        return []
    src = "".join(pages.get(p, "") for p in cps).replace(",", "")
    plain_body = body.replace(",", "")
    issues: List[str] = []
    seen = set()
    for m in _NUM_CHECK_RE.finditer(body):
        digits = m.group(1).replace(",", "")
        if digits in seen or re.fullmatch(r"(?:19|20)\d{2}", digits):
            continue
        pat = re.compile(rf"(?<![\d.]){re.escape(digits)}(?!\d)")
        n_ans = len(pat.findall(plain_body))
        n_src = len(pat.findall(src))
        if n_ans > max(1, n_src):
            issues.append(
                f"数值 {digits} 在回答里出现了 {n_ans} 次，但在所引原文中只出现 {n_src} 次："
                "疑似把同一列的数值复制到了另一列（如把 EN-DE 的 BLEU 也写成 EN-FR 的 BLEU）；"
                "请按表头列顺序逐列核对原文后分别给出各列数值，原文没有的列写“未给出”，不要重复套用")
            seen.add(digits)
            if len(issues) >= 3:
                break
    return issues


# 强专有名词（全大写缩写/型号、驼峰产品名、带编号缩写）：如 MNIST、CIFAR-10、ImageNet、BLEU
_STRONG_ENTITY_RE = re.compile(
    r"\b(?:[A-Z]{3,}|[A-Z]{2,}[-–][A-Za-z0-9]+|[A-Z]{2,}\d+[A-Za-z0-9\-]*|[A-Z]\d+[A-Za-z0-9]*|"
    r"[A-Z][a-z]+[A-Z][A-Za-z0-9]+)\b")
_ENTITY_STOP = {"PDF", "OCR", "TODO", "THE", "AND", "FOR", "WITH", "NOT", "URL", "DOI"}


def _entity_cite_issues(answer: str, ctx: Dict[str, Any]) -> List[str]:
    """专有名词归页校验（按句）：某句提到的强专有名词（MNIST/CIFAR-10/BLEU 等），
    该句所引页面里至少有一个得真的出现；一个都没出现 → 视为疑似乱引。
    按句比对而非全篇比对，避免把“没有专有名词的概括句”所引的页判成乱引。
    数据集列举模式每页对应各自的数据集名，跳过此校验（由数据集覆盖校验负责）。"""
    if len(ctx.get("target_docs") or []) != 1 or ctx.get("_dataset_mode"):
        return []
    pages = _page_texts(ctx)
    if not pages:
        return []
    body = re.sub(r"《[^》]*》", " ", answer or "")
    issues: List[str] = []
    seen = set()
    all_low = "\n".join(pages.values()).lower()
    for seg in _SENT_SPLIT_RE.split(body.replace("\n", "。")):
        cps = [p for p in dict.fromkeys(_cited_pages(seg)) if p in pages]
        if not cps:
            continue
        ents: List[str] = []
        low_seen = set()
        for m in _STRONG_ENTITY_RE.finditer(seg):
            t = m.group(0).strip("-–")
            if len(t) < 3 or t in _ENTITY_STOP:
                continue
            if t.lower() in low_seen:
                continue
            low_seen.add(t.lower())
            ents.append(t)
        # 只校验参考内容里确实出现过的术语：上下文一次都没出现的缩写（如模型自己写的 NLP）
        # 无处可归，属于模型自造表述，不按乱引处理
        ents = [e for e in ents if e.lower() in all_low]
        if not ents:
            continue
        for p in cps:
            low = pages[p].lower()
            if any(e.lower() in low for e in ents):
                continue
            msg = (f"第 {p} 页原文没有出现该句提到的专有名词（{'、'.join(ents[:4])}），"
                   f"属于乱引：请删除该页的引用，或改引真正出现该术语的页码")
            if msg not in seen:
                seen.add(msg)
                issues.append(msg)
    return issues[:4]


def _point_issues(answer: str, ctx: Dict[str, Any]) -> List[str]:
    """分 N 点数量校验：用户明确要求分 N 点时，编号要点数量必须刚好为 N。"""
    msg = str(ctx.get("message") or "")
    m = _POINT_REQ_RE.search(msg)
    if not m:
        return []
    want = _cn_to_int(m.group(1))
    if want < 2 or want > 8:
        return []
    lines = [raw for raw in (answer or "").splitlines() if raw.strip()]
    cnt = sum(1 for raw in lines if _NUM_ITEM_RE.match(raw))
    if cnt == 0:
        cnt = sum(1 for raw in lines if _BULLET_LINE_RE.match(raw))
    if cnt == want:
        return []
    if cnt == 0:
        return [f"用户要求分 {want} 点，但回答没有用 1./2./… 编号分点列出；"
                f"请改为恰好 {want} 个编号要点"]
    return [f"用户要求分 {want} 点，当前回答列出了 {cnt} 个要点；请合并/补齐为恰好 {want} 个编号要点"]


def _dataset_coverage_issues(answer: str, ctx: Dict[str, Any]) -> List[str]:
    """数据集列举校验：参考内容给出了多个数据集时，回答必须逐个列出，不能只答一个。"""
    if not ctx.get("_dataset_mode"):
        return []
    labels = [str(x) for x in (ctx.get("_dataset_labels") or []) if str(x).strip()]
    if len(labels) < 2:
        return []
    body = re.sub(r"《[^》]*》", " ", answer or "")
    masked = body.lower()
    missing: List[str] = []
    for lb in sorted(labels, key=len, reverse=True):
        if lb.lower() in masked:
            masked = masked.replace(lb.lower(), " ")
        else:
            missing.append(lb)
    if not missing:
        return []
    return [f"参考内容涉及 {len(labels)} 个数据集（{'、'.join(labels)}），回答漏掉了："
            f"{'、'.join(missing)}；请把每个数据集各列一条并标其对应页码 [Page X]，"
            "即使用户问“哪个/是哪个数据集”也要全部列出，不要只答一个"]


def _cite_limit(ctx: Dict[str, Any]) -> int:
    """允许的最大引用页数：章节题/结构信息/多文献 4 个，普通单篇 3 个；数据集列举按数据集个数（≤6）。"""
    if ctx.get("_chapter_mode"):
        return 4
    if ctx.get("_docinfo_mode"):
        return 4
    if ctx.get("_dataset_mode"):
        return max(2, min(6, len(ctx.get("_dataset_labels") or [])))
    return 4 if len(ctx.get("target_docs") or []) > 1 else 3


_SLASH_PAIR_RE = re.compile(
    r"[\u4e00-\u9fffA-Za-z][\u4e00-\u9fffA-Za-z0-9.\-]{0,7}\s*[/／]\s*"
    r"[\u4e00-\u9fffA-Za-z][\u4e00-\u9fffA-Za-z0-9.\-]{0,7}")
_VALUE_ASK_RE = re.compile(
    r"(多少|几多|几个|数值|值|等于|BLEU|准确率|精度|参数|多长|多大|多高|比例|百分比|率)", re.I)
_VALUE_NUM_RE = re.compile(
    r"(?<![A-Za-z0-9_.])(\d{1,3}(?:,\d{3})+|\d+\.\d+|\d{3,})(?:\s*[%％])?(?![A-Za-z0-9_.])")


def _multi_value_issues(answer: str, ctx: Dict[str, Any]) -> List[str]:
    """并列多值校验：题目问“A/B 分别是多少/英德/英法 BLEU”时不能只答一个数值。"""
    q = str(ctx.get("message") or "")
    m = _SLASH_PAIR_RE.search(q)
    paired = bool(m) or bool(re.search(r"(分别|各自|各是|各为)", q))
    if not paired or not _VALUE_ASK_RE.search(q) or _POINT_REQ_RE.search(q):
        return []
    # 对称两项共用同一数值（如“编码器和解码器各有 6 层 / 均为 512 维”）是正常答法，不强制拆成两个数
    if re.search(r"(各有|均为|都是|都为|同为|相同|一样|同一)", answer or "") and re.search(r"\d", answer or ""):
        return []

    def _vals(text: str) -> set:
        t = _PAGE_CITE_RE.sub(" ", text or "")
        t = re.sub(r"《第\s*\d+\s*页》|Table\s*\d+|Figure\s*\d+|表\s*\d+|图\s*\d+", " ", t)
        out = set()
        for mm in _VALUE_NUM_RE.finditer(t):
            d = mm.group(1).replace(",", "")
            if re.fullmatch(r"(?:19|20)\d{2}", d):
                continue
            out.add(d)
        return out

    ans_v = _vals(answer)
    if len(ans_v) >= 2:
        return []
    ctx_v = _vals(" ".join(str(c.get("text") or "") for c in (ctx.get("chunks") or [])))
    if len(ctx_v) < 2:
        return []
    pair = m.group(0).strip() if m else "并列的几项"
    return [f"题目并列问了「{pair}」等多项，但回答只给出了 {len(ans_v)} 个数值；"
            "请分别给出每一项对应的数值并各自标注所在页码（不得编造）"]


_ABSENT_TEXT_RE = re.compile(
    r"(未提及|未涉及|未找到|未在文献|没有找到|没有相关|无相关|未给出|没有给出|未包含|没有包含|没有专门)")
_REFUSAL_COMPARE_RE = re.compile(
    r"(抱歉，我是科研助手|无法进行对比|无法对比|不能对比|没有两篇|没有提供两篇|没有具体的文献|"
    r"没有具体文献|无法回答|无法进行分析|未找到该文献|未找到相关文献|未能在文献中找到)")


def _compare_sources_issues(answer: str, ctx: Dict[str, Any]) -> List[str]:
    """多文献对比：回答不能只引其中一篇的页码（每篇至少 1 页依据）。"""
    body = answer or ""
    if len(ctx.get("target_docs") or []) < 2:
        return []
    cited = _cited_pages(body)
    if not cited or _ABSENT_TEXT_RE.search(body):
        return []
    page_src: Dict[str, set] = {}
    for c in ctx.get("chunks") or []:
        page_src.setdefault(str(c.get("page")), set()).add(str(c.get("source")))
    for p, s in (ctx.get("_tool_page_src") or {}).items():
        page_src.setdefault(str(p), set()).update(s)
    srcs = set()
    for p in cited:
        srcs |= page_src.get(p, set())
    if len(srcs) >= 2:
        return []
    names = "、".join(f"《{str((((_registry(ctx['deps']).get(d)) or {}).get('meta') or {}).get('title') or d)}》"
                      for d in (ctx.get("target_docs") or [])[:2])
    return [f"多文献对比必须分别给出两篇的依据页码（{names}）：当前回答只引用了 {len(srcs)} 篇的来源页；"
            "请为每篇至少标注 1 个 [Page X]（每篇最多 2 个、全文最多 4 个）"]


def _page_attribution_issues(answer: str, ctx: Dict[str, Any]) -> List[str]:
    """段落级页码归属：整段只讲某一篇文献，却引用了另一篇的页码（如 UDL 段误标 v7 的 [Page 8]）。"""
    docs = ctx.get("target_docs") or []
    if len(docs) < 2:
        return []
    reg = _registry(ctx.get("deps") or {})
    titles: Dict[str, str] = {}
    for d in docs:
        t = str((((reg.get(d) or {}).get("meta") or {}).get("title")) or "").strip().lower()
        if t:
            titles[d] = re.sub(r"\s+", " ", t)
    if len(titles) < 2:
        return []
    src_by_page: Dict[str, set] = {}
    for c in ctx.get("chunks") or []:
        src_by_page.setdefault(str(c.get("page")), set()).add(str(c.get("source")))
    for p, s in (ctx.get("_tool_page_src") or {}).items():
        src_by_page.setdefault(str(p), set()).update(s)
    issues: List[str] = []
    for seg in re.split(r"\n+", answer or ""):
        seg = seg.strip()
        if not seg:
            continue
        cited = _cited_pages(seg)
        if not cited:
            continue
        low = re.sub(r"\s+", " ", seg.lower())
        mentioned = {d for d, t in titles.items() if t in low}
        if len(mentioned) != 1:
            continue
        d = next(iter(mentioned))
        bad = [p for p in dict.fromkeys(cited)
               if src_by_page.get(p) and d not in src_by_page[p]]
        if bad:
            issues.append("页码归属错误：这段话讲《" + titles[d] + "》，但 "
                          + "、".join(f"[Page {p}]" for p in bad[:3])
                          + " 属于另一篇文献；请只引用所讲那篇自己的来源页（没有依据就删掉该句引用），不要两篇混用页码")
            if len(issues) >= 2:
                break
    return issues


_TOPIC_FLUFF_RE = re.compile(
    r"(较为全面|非常全面|全面(?:地)?介绍|历史的?发展|不同领域的应用|各个领域的应用)")


def _topic_page_issues(answer: str, ctx: Dict[str, Any]) -> List[str]:
    """对比题的主题页归属：某篇命中《相关章节》后，该篇引用的页码必须落在对应章/小节起始页内。
    例如 UDL 的注意力主题在 Transformers 章（P221 起）/Dot-product self-attention（P222），
    不能再引 P15（Introduction 起始页）或 P1（档案页）。"""
    topic = ctx.get("_topic_pages") or {}
    if not topic:
        return []
    src_by_page: Dict[str, set] = {}
    for c in ctx.get("chunks") or []:
        src_by_page.setdefault(str(c.get("page")), set()).add(str(c.get("source")))
    cited = _cited_pages(answer)
    if not cited:
        return []
    issues: List[str] = []
    for doc, pages in topic.items():
        allowed = {str(p) for p in pages}
        if not allowed:
            continue
        own = [p for p in dict.fromkeys(cited) if doc in (src_by_page.get(p) or set())]
        bad = [p for p in own if p not in allowed]
        if bad:
            issues.append(
                "页码与主题章节不对应：《相关章节（据目录定位）》给出该主题所在章/小节的起始页只有 "
                + "、".join(f"[Page {p}]" for p in sorted(allowed, key=lambda x: (len(x), x)))
                + "；但回答还引用了 " + "、".join(f"[Page {p}]" for p in bad[:3])
                + "（目录页/其它章，不是该主题章节）。请只引《相关章节》给出的起始页，"
                "按目录标题说明该章/小节讲了什么，不要扩写标题之外的细节")
        if len(issues) >= 2:
            break
    return issues


def _topic_fluff_issues(answer: str, ctx: Dict[str, Any]) -> List[str]:
    """对比题命中《相关章节》后，禁止“全面介绍/历史发展/多个领域”等目录标题没有的泛化说法。"""
    if not (ctx.get("_topic_pages") or {}):
        return []
    m = _TOPIC_FLUFF_RE.search(answer or "")
    if not m:
        return []
    return [f"回答用了目录标题没有的泛化说法（“{m.group(1)}”）：不要概括成“全面介绍/历史发展/多个领域”；"
            "只依据《相关章节》给出的章/小节标题与起始页，说明该篇在哪个章/小节讲到这个主题、侧重是什么"]


def _meta_coverage_issues(answer: str, ctx: Dict[str, Any]) -> List[str]:
    """多篇已选时问元信息（标题/作者/机构）：回答必须覆盖每一篇，不得只答其中一篇；
    问的是机构时，每篇还必须给出机构名或明确写“该篇未提供机构”。"""
    if not ctx.get("_meta_mode"):
        return []
    docs = [str(d) for d in (ctx.get("_meta_docs") or []) if str(d).strip()]
    if len(docs) < 2:
        return []
    reg = _registry(ctx.get("deps") or {})
    body = answer or ""
    msg = str(ctx.get("message") or "")
    ask_org = bool(re.search(r"机构|单位|大学|公司|所属|实验室|affiliation", msg, re.I))
    missing: List[str] = []
    miss_org: List[str] = []
    # 各篇在回答里的起始位置（标题或第一作者），用来切出“属于这一篇的那段话”
    starts: Dict[str, int] = {}
    metas: Dict[str, Dict[str, Any]] = {}
    for d in docs:
        meta = (reg.get(d) or {}).get("meta") or {}
        metas[d] = meta
        title = str(meta.get("title") or "").strip()
        authors = [str(x).strip() for x in _as_list(meta.get("authors")) if str(x).strip()]
        keys = [k for k in ([title] + authors[:1]) if k]
        pos = [body.find(k[:18]) for k in keys if k and body.find(k[:18]) >= 0]
        if keys and not pos:
            missing.append(f"《{title or d}》")
        elif pos:
            starts[d] = min(pos)
    ordered = sorted(starts.items(), key=lambda kv: kv[1])
    seg_of: Dict[str, str] = {}
    for i, (d, st) in enumerate(ordered):
        en = ordered[i + 1][1] if i + 1 < len(ordered) else len(body)
        seg_of[d] = body[st:en]
    if ask_org and not missing:
        for d in docs:
            meta = metas[d]
            title = str(meta.get("title") or "").strip() or d
            affs = [str(x).strip() for x in _as_list(meta.get("affiliations")) if str(x).strip()]
            seg = seg_of.get(d, "")
            ok = any(a and a in seg for a in affs) or bool(re.search(
                r"(?:未提供|未给出|未注明|未标明|没有|无|缺少|未列出|未写).{0,4}(?:机构|单位|所属)"
                r"|(?:机构|单位|所属).{0,6}(?:未提供|未给出|未注明|未标明|没有|缺失|为空|不详)", seg))
            if not ok:
                miss_org.append(f"《{title}》")
    if missing or miss_org:
        bits = []
        if missing:
            bits.append("回答缺少 " + "、".join(missing) + " 的信息")
        if miss_org:
            bits.append("回答没有说明 " + "、".join(miss_org) + " 的机构（该篇没有机构也要明确写“该篇未提供机构”）")
        return ["已选多篇文献且问的是文献元信息：" + "；".join(bits)
                + "；请逐篇分别给出标题、作者、机构（该篇没有机构就写“该篇未提供机构”），"
                  "每篇以《标题》开头标明归属并标 [Page 1]，不得只答其中一篇"]
    return []


def _topic_absent_issues(answer: str, ctx: Dict[str, Any]) -> List[str]:
    """低相关题防“拿常识硬答再挂页码”：检索片段里没有出现问题主题词，却引用了某页 → 该页原文也没这个主题，
    属于用背景知识编的回答。要求改为如实拒答（不带页码）。"""
    if not ctx.get("_low_rel"):
        return []
    core = str(ctx.get("_query_core") or "").strip()
    if len(core) < 2:
        return []
    body = answer or ""
    if _ABSENT_CLAUSE_RE.search(body):
        return []
    if not _cited_pages(body):
        # 参考内容没有这个主题，回答却既没拒答也没标页码地介绍该主题 → 纯常识编造
        return [f"问题主题「{core}」在参考内容中没有出现，回答却在介绍该主题的内容：属于用常识/背景知识作答；"
                f"必须只回答“未在文献中找到相关数据。”，不得介绍文献之外的内容"]
    pages = _page_texts(ctx)
    cps = [p for p in dict.fromkeys(_cited_pages(answer or "")) if p in pages]
    if not cps:
        return []
    blob = "".join(str(pages.get(p) or "") for p in cps).lower()
    if core in blob:
        return []
    toks = list(dict.fromkeys(_bm25_tokens(core)))
    hit = sum(1 for t in toks if t in blob)
    if toks and hit / len(toks) >= 0.5:
        return []
    return [f"问题主题「{core}」在参考内容与所引页原文中都没有出现：这是用常识/背景知识编的回答并硬挂页码；"
            f"必须只回答“未在文献中找到相关数据。”（不要带任何 [Page X]），不得介绍文献之外的内容"]


def critic_check(answer: str, ctx: Dict[str, Any]) -> List[str]:
    """确定性校验：回答中的 [Page X] 必须在检索上下文真实出现过。"""
    issues: List[str] = []
    if not answer or not answer.strip():
        return ["回答为空"]
    cited = _cited_pages(answer)
    valid = ctx["pages"]
    if cited and valid:
        bad = sorted({c for c in cited if c not in valid})
        if bad:
            issues.append("引用了未出现在检索上下文中的页码：" + "、".join(f"[Page {b}]" for b in bad)
                          + f"（上下文实际页码：{', '.join(sorted(valid, key=lambda x: (len(x), x))[:10])}）")
        uniq = sorted(set(cited))
        max_cites = _cite_limit(ctx)
        if len(uniq) > max_cites:
            issues.append(f"页码标注过多（{len(uniq)} 个），只保留最核心的最多 {max_cites} 个")
    if ctx.get("chunks") and not cited and not ctx.get("_no_cite_mode"):
        # 有检索上下文（说明是事实类提问）却一个页码都没有：修订时把引用删光了，必须打回
        body = answer.strip()
        no_cite_ok = bool(_ABSENT_CLAUSE_RE.search(body)) or any(k in body for k in (
            "未在文献中找到相关数据", "未找到相关", "没有找到相关", "无法确认",
            "抱歉，我是科研助手", "无法回答", "未在文献中找到", "未提及", "没有提到", "未涉及",
        ))
        if not no_cite_ok and len(body) >= 24:
            issues.append("回答缺少来源页码：事实性陈述句末必须附 [Page X]（保留最核心的 1~2 个，不要删光）")
    if ctx.get("chunks") and not ctx.get("_no_cite_mode"):
        issues.extend(_numeric_issues(answer, ctx))
        issues.extend(_dup_value_issues(answer, ctx))
        issues.extend(_entity_cite_issues(answer, ctx))
        issues.extend(_dataset_coverage_issues(answer, ctx))
        issues.extend(_point_issues(answer, ctx))
        issues.extend(_multi_value_issues(answer, ctx))
        issues.extend(_meta_coverage_issues(answer, ctx))
        issues.extend(_topic_absent_issues(answer, ctx))
        issues.extend(_table_focus_issues(answer, ctx))
    if not ctx.get("chunks") and re.search(
            r"未在(?:参考内容|工具结果|工具|检索结果)(?:中|里)?(?:提供|给出|包含|找到)|"
            r"参考内容(?:中|里)?(?:未|没有)(?:提供|给出|包含)|"
            r"基于(?:其|该文献的?|文献)?标题.{0,12}(?:一般性|推测|建议)|一般性建议", answer or ""):
        issues.append("工具结果模式：不得声称参考内容未提供某篇文献，也不得基于标题给一般性建议或自行补充内容；"
                      "请只按工具返回结果如实整理（工具结果没有覆盖的文献内容就不要展开）")
    if ctx.get("_chapter_mode") and re.search(r"未在文献中找到|未找到相关|没有找到相关|具体页码未", answer or ""):
        issues.append("章节概览已提供本章小节与原文依据，不要写“未在文献中找到相关数据”之类残句；"
                      "请按本章小节列出 2~4 个编号要点，并给每个要点标所在小节页 [Page X]")
    body = answer.strip()
    if ctx.get("chunks") and (ctx.get("_archive_multi") or ctx.get("_compare_mode")):
        cited_n = len(cited)
        refusal = bool(_REFUSAL_COMPARE_RE.search(body))
        only_absent = cited_n == 0 and any(k in body for k in (
            "未在文献中找到相关数据", "未找到关于", "未找到相关", "没有找到相关", "未找到该文献"))
        if refusal or only_absent:
            issues.append("参考内容已给出每篇已选文献的档案，不能整篇拒答或声称没有文献内容；"
                          "请按文献分别作答并给出主要区别（每篇至少 1 个 [Page X]，每篇最多 2 个、全文最多 4 个）")
        else:
            issues.extend(_compare_sources_issues(answer, ctx))
        issues.extend(_page_attribution_issues(answer, ctx))
        issues.extend(_topic_page_issues(answer, ctx))
        issues.extend(_topic_fluff_issues(answer, ctx))
    return issues


# ==========================================
# 流式主流程
# ==========================================
def _stream_answer(deps: Dict[str, Any], messages: List[Dict[str, str]]):
    stream = deps["llm_stream"](messages)
    for chunk in stream:
        try:
            choices = chunk.choices
            if not choices:
                continue
            delta = choices[0].delta.content
        except Exception:
            continue
        if delta:
            yield delta


_REFUSAL_TEXT_RE = re.compile(
    r"未在文献中找到相关数据|未在文献中找到|未找到相关|没有找到相关|抱歉，我是科研助手|无法确认|无法回答|未能找到")


def _sanitize_answer(answer: str, ctx: Dict[str, Any]) -> str:
    """Critic 轮次用尽仍不通过时的确定性收尾：删非法页码、页码超限只留前 max 个；删光引用则转拒答。"""
    text = _normalize_page_forms(answer or "")
    text = _clean_topic_fluff(text, ctx)
    valid = {str(p) for p in (ctx.get("pages") or set())}
    max_cites = _cite_limit(ctx)
    kept: List[str] = []

    def _cap(m: "re.Match") -> str:
        # 兼容 [Page 8] 与 [Page 221, 222, 227]：非法页删掉、超限只留前 max 个合法页
        nums = [x.strip() for x in re.split(r"[,，、]", m.group(1)) if x.strip()]
        parts: List[str] = []
        for p in nums:
            if valid and p not in valid:
                continue
            if p not in kept:
                if len(kept) >= max_cites:
                    continue
                kept.append(p)
            parts.append(f"[Page {p}]")
        return " ".join(parts)

    text = _PAGE_CITE_RE.sub(_cap, text)
    text = re.sub(r"[ \t]+([，。；、,.;])", r"\1", text)
    text = re.sub(r"(?m)[ \t]+$", "", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    # 表格重点行仍缺数值：确定性附上原文重建表，保证数值完整、可逐格核对
    if ctx.get("_table_focus") and ctx.get("_table_grid_md") and _table_focus_issues(text, ctx):
        pg = str(ctx.get("_table_page") or "")
        cap = str(ctx.get("_table_caption") or "")
        add = "\n\n【原文表格重建（逐格转录）】" + (f" {cap}" if cap else "") + "\n" + str(ctx["_table_grid_md"])
        if pg and f"[Page {pg}]" not in text:
            add += f"\n[Page {pg}]"
        text = text.rstrip() + add
    if (ctx.get("chunks") and valid and not _PAGE_CITE_RE.search(text)
            and not ctx.get("_no_cite_mode")
            and not _REFUSAL_TEXT_RE.search(text or "")):
        return "未能在文献中找到有据可查的相关内容。"
    return text


def _graph_report_clean(answer: str, trace: List[Dict[str, Any]]) -> str:
    """图谱题兜底：模型若把同一份全局基石清单按文献重复罗列两遍，直接用工具 report 输出一份。"""
    rep = ""
    for t in (trace or []):
        if t.get("tool") == "citation_graph" and t.get("ok") and isinstance(t.get("result"), dict):
            rep = str(t["result"].get("report") or "").strip()
    if not rep:
        return answer
    names = [x.strip() for x in re.findall(r"(?m)^\s*\d+[.、]\s*([^（(\n]+)", rep) if x.strip()]
    dup = answer.count("引用图谱概览") >= 2 or (answer.count("引用图谱") >= 2 and answer.count("基石论文") >= 2)
    if names and len(names[0]) >= 4 and answer.count(names[0][:14]) >= 2:
        dup = True
    if not dup:
        return answer
    return "以下是已选文献合并后的引用图谱与基石论文（全局一份）：\n\n" + rep



async def agent_stream(req: Agent2Req, deps: Dict[str, Any]):
    message = (req.message or "").strip()
    if not message:
        yield _sse({"type": "error", "message": "message 不能为空"})
        return

    conv_id = (req.conversation_id or "").strip() or uuid.uuid4().hex[:12]
    orig_docs = [str(d) for d in (req.doc_filters or ([req.doc_filter] if req.doc_filter else [])) if str(d).strip()]
    bucket = (req.bucket or "").strip() or ("|".join(sorted(orig_docs)) if orig_docs else "default")
    history = _load_memory(deps, conv_id)
    target_docs, focus_status = _resolve_query_docs(deps, message, orig_docs, history)
    compare_ctx = bool(
        len(orig_docs) >= 2
        and (_is_compare_query(message) or _MULTI_HINT_RE.search(message))
    )
    if compare_ctx:
        # 双文献对比永远同时看两篇（不因某轮单篇聚焦把 target_docs 缩成单篇 → 否则可能只剩一篇
        # 检索不到另一篇，模型直接回“没有两篇文献内容”）
        target_docs = list(orig_docs)
        focus_status = ""
    elif len(orig_docs) >= 2 and _is_meta_like(message) and not _is_compare_query(message):
        # 已选多篇时问“这篇论文的标题/作者/机构/摘要”：逐篇作答，不静默收敛成只答其中一篇
        target_docs = list(orig_docs)
        focus_status = ""
    ctx: Dict[str, Any] = {
        "deps": deps, "message": message, "target_docs": target_docs,
        "orig_docs": orig_docs,
        "compare_ctx": compare_ctx,
        "_compare_mode": compare_ctx,
        "focus_doc": target_docs[0] if (focus_status == "single" and len(target_docs) == 1) else "",
        "default_doc": target_docs[0] if target_docs else "",
        "history": history, "chunks": [], "pages": set(), "_served": 0,
        "conv_id": conv_id,
    }

    yield _sse({"type": "meta", "conversation_id": conv_id, "mode": "agent2"})

    try:
        if focus_status == "ambiguous":
            reg = _registry(deps)
            names = "、".join(
                f"《{str((((reg.get(d) or {}).get('meta')) or {}).get('title') or d)}》" for d in orig_docs)
            answer = (f"你当前选中了 {len(orig_docs)} 篇文献：{names}。请先指明你要问的是哪一篇"
                      "（或直接说“对比两篇的方法 / 对比两篇的主要内容”），我再按单篇作答，避免把两篇内容混在一起。")
            yield _sse({"type": "stage", "stage": "clarify", "text": "需要先确认针对哪篇文献…"})
            yield _sse({"type": "delta", "text": answer})
            yield _sse({"type": "done", "answer": answer, "conversation_id": conv_id,
                        "framework_payload": None, "pages": [], "steps": []})
            return
        if _is_offtopic_request(message):
            answer = "抱歉，我是科研助手，只能回答与学术文献相关的问题。"
            yield _sse({"type": "delta", "text": answer})
            yield _sse({"type": "done", "answer": answer, "conversation_id": conv_id,
                        "framework_payload": None, "pages": [], "steps": []})
            return
        # ---------- 1. Planner ----------
        yield _sse({"type": "stage", "stage": "plan", "text": "Planner：拆解任务、生成执行计划…"})
        if _TRANSLATE_Q_RE.search(message):
            # 中译英：确定性单步路由到 translate_academic，避免被“摘要”误判成元信息题去检索
            plan = [{
                "id": 1, "tool": "translate_academic",
                "args": {"text": _translate_text(message)},
                "depends_on": [], "why": "学术翻译：中译英（只输出译文，不附页码）",
            }]
        elif _caption_like(message) or _is_chapter_like(message) or _is_meta_like(message) \
                or _docinfo_like(message):
            # 特殊题型（图表题号 / 章节 / 元数据）：确定性单步路由，避免 Planner 把 Table 2 当第 2 页、
            # 把「第 2 章」当第 2 页、对作者机构问题去普通检索后误拒答。
            plan = [{
                "id": 1, "tool": "search_local", "args": {"query": message},
                "depends_on": [], "why": "特殊题型路由：图表题注/章节目录/文献元数据",
            }]
        elif _FUTURE_Q_RE.search(message) and target_docs:
            plan = [{
                "id": 1, "tool": "future_work",
                "args": {"doc_name": target_docs[0], "doc_names": target_docs},
                "depends_on": [], "why": "未来工作：确定性聚合各篇文献的未来方向与时间线",
            }]
        elif _REVIEW_Q_RE.search(message) and target_docs:
            plan = [{
                "id": 1, "tool": "generate_review",
                "args": {"topic": message, "doc_names": target_docs},
                "depends_on": [], "why": "文献综述：确定性聚合各篇文献生成综述",
            }]
        elif compare_ctx and not _SPECIFIC_RE.search(message):
            # 多文献对比：确定性收敛为单步档案检索（逐篇摘要 + 目录/方法概览），
            # 避免 Planner 按文献拆成多条关键词检索（召回零散片段）或额外加 python_eval。
            cmp_method = bool(re.search(r"方法|技术|架构|method|approach|technique", message, re.I))
            plan = [{
                "id": 1, "tool": "search_local",
                "args": {"query": "对比方法" if cmp_method else "对比主要内容"},
                "depends_on": [],
                "why": "多文献对比：一次取各篇文献档案（摘要 + 目录/方法概览）",
            }]
        else:
            plan = await asyncio.to_thread(plan_task, deps, message, target_docs, history)
        yield _sse({"type": "plan", "steps": [{"id": s["id"], "tool": s["tool"], "args": s["args"],
                                               "depends_on": s["depends_on"], "why": s["why"]} for s in plan]})

        # ---------- 2. Executor ----------
        trace: List[Dict[str, Any]] = []
        framework_payload = None
        done_ids = set()
        remaining = list(plan)
        while remaining:
            ready = [s for s in remaining if all(d in done_ids for d in s["depends_on"])]
            if not ready:
                ready = [remaining[0]]
            for s in ready:
                remaining.remove(s)
                yield _sse({"type": "step_start", "id": s["id"], "tool": s["tool"], "args": s["args"]})

            def _run(step: Dict[str, Any]):
                t0 = time.time()
                try:
                    res = _dispatch_tool(step["tool"], step["args"] or {}, ctx)
                except Exception as e:  # noqa: BLE001
                    res = {"error": f"{type(e).__name__}: {e}"}
                if not isinstance(res, dict):
                    res = {"result": res}
                return step, res, int((time.time() - t0) * 1000)

            # 无依赖的步骤并发执行（占位：依赖链上的步骤会在下一轮被调度）
            gathered = await asyncio.gather(*[asyncio.to_thread(_run, s) for s in ready])
            for s, res, ms in gathered:
                ok = "error" not in res
                preview = _snippet(json.dumps(res, ensure_ascii=False), int(_cfg(deps, "agent_result_preview_chars")))
                trace.append({"id": s["id"], "tool": s["tool"], "args": s["args"], "ok": ok,
                              "ms": ms, "result": res})
                done_ids.add(s["id"])
                yield _sse({"type": "step_end", "id": s["id"], "tool": s["tool"], "ok": ok,
                            "ms": ms, "preview": preview})
                if s["tool"] == "generate_framework" and ok:
                    framework_payload = res
                    yield _sse({"type": "framework", "payload": res})

        # ---------- 3. Synthesizer（流式） ----------
        # 综述/未来工作工具自带的页码归属（page_map）登记为合法页，供引用清理与 Critic 校验使用
        for t in trace:
            if t.get("ok") and t.get("tool") in ("generate_review", "future_work") \
                    and isinstance(t.get("result"), dict):
                for item in (t["result"].get("page_map") or []):
                    pg = str(item.get("page") or "").strip()
                    doc = str(item.get("doc") or "").strip()
                    if not pg:
                        continue
                    ctx["pages"].add(pg)
                    if doc:
                        ctx.setdefault("_tool_page_src", {}).setdefault(pg, set()).add(doc)
        # 纯翻译：直接输出工具译文（不经 LLM 二次改写，避免混入中文残词/页码）
        _tr = [t for t in trace if t.get("ok") and t.get("tool") == "translate_academic"]
        if _tr and all(t.get("tool") == "translate_academic" for t in trace):
            _txt = str((_tr[0].get("result") or {}).get("result") or "").strip()
            if _txt:
                yield _sse({"type": "stage", "stage": "write", "text": "Synthesizer：输出学术英文译文…"})
                yield _sse({"type": "delta", "text": _txt})
                yield _sse({"type": "critic", "pass": True, "issues": []})
                yield _sse({"type": "done", "answer": _txt, "conversation_id": conv_id,
                            "framework_payload": None, "pages": [],
                            "steps": [{"id": t["id"], "tool": t["tool"], "ok": t["ok"], "ms": t["ms"]}
                                      for t in trace]})
                _save_memory(deps, conv_id, message, _txt, bucket,
                             focus_doc=ctx.get("focus_doc") or "", docs=target_docs)
                fn_after = deps.get("after_turn")
                if callable(fn_after):
                    try:
                        fn_after(conv_id, bucket)
                    except Exception:  # noqa: BLE001
                        pass
                return
        yield _sse({"type": "stage", "stage": "write", "text": "Synthesizer：基于工具结果生成回答…"})
        messages = _build_answer_messages(ctx, trace)
        answer = ""
        try:
            for delta in _stream_answer(deps, messages):
                answer += delta
                yield _sse({"type": "delta", "text": delta})
        except Exception as e:  # noqa: BLE001
            yield _sse({"type": "error", "message": f"生成阶段失败：{type(e).__name__}: {e}"})
            if not answer:
                return

        # ---------- 3.5 拒答复核：参考内容已有相关原文却直接拒答时，给一次基于原文作答的机会 ----------
        if _REFUSAL_TEXT_RE.search(answer or "") and not ctx.get("_low_rel"):
            served = [c for c in (ctx.get("chunks") or []) if str(c.get("page") or "").strip()]
            if served:
                pg_list: List[str] = []
                for c in served:
                    pg = str(c.get("page"))
                    if pg not in pg_list:
                        pg_list.append(pg)
                yield _sse({"type": "stage", "stage": "reopen",
                            "text": "复核：参考内容含相关原文，尝试基于原文作答…"})
                reopen_msgs = messages + [
                    {"role": "assistant", "content": answer},
                    {"role": "user", "content": "【拒答前复核】参考内容中已经有与问题相关的原文（涉及页："
                     + "、".join(pg_list[:8]) + "）。请重新阅读【参考内容】：只要能基于其中原文给出明确或概括性的回答"
                     "（问题涉及多个点时分别列出并各自标页），就直接作答，不要因为答案分散在多页、或没有一句原话与问题完全对应就拒答；"
                     "引用只能来自参考内容给出的页码（写成 [Page X]，最多 3 个），不得编造参考内容以外的信息。"
                     "只有参考内容确实完全没有涉及该问题时，才维持“未在文献中找到相关数据。”"},
                ]
                retry = ""
                try:
                    for delta in _stream_answer(deps, reopen_msgs):
                        retry += delta
                except Exception:  # noqa: BLE001
                    retry = ""
                if retry.strip() and not _REFUSAL_TEXT_RE.search(retry) and not _ABSENT_CLAUSE_RE.search(retry):
                    answer = retry
                    yield _sse({"type": "revision", "text": answer})

        # 纯翻译结果：翻译正文不应带页码（Planner 可能先跑了检索，chunks 非空导致 _preclean_cites 未清）
        _ok_tools = [t.get("tool") for t in trace if t.get("ok")]
        _content_tools = ("generate_review", "future_work", "citation_graph", "generate_framework",
                          "ref_quality", "ref_drill", "search_arxiv")
        if "translate_academic" in _ok_tools and not any(n in _ok_tools for n in _content_tools):
            ctx["_no_cite_mode"] = True
            tclean = _PAGE_CITE_RE.sub("", answer or "")
            tclean = re.sub(r"(?<![A-Za-z\[])Page\s+\d+(?:\s*[,，、]\s*\d+)*", "", tclean)
            tclean = re.sub(r"[ \t]{2,}", " ", tclean)
            tclean = re.sub(r"[ \t]+([，。；、,.;])", r"\1", tclean)
            tclean = re.sub(r"\n{3,}", "\n\n", tclean).strip()
            if tclean and tclean != answer:
                answer = tclean
                yield _sse({"type": "revision", "text": answer})
        # ---------- 3.8 自检前确定性清理：页码格式统一 + 引用归页 + 非法/超限页码清理 ----------
        # 机械类引用问题先用代码修掉（模型写成《第7页》、数字挂错页、超限、引了不存在页），避免 Critic 白拦一轮
        norm = _normalize_page_forms(answer)
        norm = _clean_topic_fluff(norm, ctx)
        norm = _strip_offtopic_echo(norm)
        if norm != answer and norm.strip():
            answer = norm
            yield _sse({"type": "revision", "text": answer})
        aligned = _align_cites(answer, ctx)
        if aligned.strip() and aligned != answer:
            answer = aligned
            yield _sse({"type": "revision", "text": answer})
        cleaned = _preclean_cites(answer, ctx)
        if cleaned.strip() and cleaned != answer:
            answer = cleaned
            yield _sse({"type": "revision", "text": answer})
        absent = _strip_cites_on_absent(answer)
        if absent and absent != answer:
            answer = absent
            yield _sse({"type": "revision", "text": answer})
        cited_ok = _ensure_cited_if_single_page(answer, ctx)
        if cited_ok.strip() and cited_ok != answer:
            answer = cited_ok
            yield _sse({"type": "revision", "text": answer})
        gclean = _graph_report_clean(answer, trace)
        if gclean.strip() and gclean != answer:
            answer = gclean
            yield _sse({"type": "revision", "text": answer})

        # ---------- 4. Critic（确定性校验 + 最多 agent_max_rounds 轮修订） ----------
        max_rounds = max(1, int(_cfg(deps, "agent_max_rounds")))
        issues = critic_check(answer, ctx)
        round_no = 1
        while issues and round_no < max_rounds:
            yield _sse({"type": "critic", "pass": False, "issues": issues})
            yield _sse({"type": "stage", "stage": "revise",
                        "text": f"Critic：拦截 {len(issues)} 处问题，自动修订（第 {round_no + 1} 轮）…"})
            max_cites = _cite_limit(ctx)
            if ctx.get("_low_rel"):
                # 低相关题：参考内容里根本没有这个主题，修订时绝不能再催“必须保留页码”，否则逼模型编造
                fix_msgs = messages + [
                    {"role": "assistant", "content": answer},
                    {"role": "user", "content": "【自检未通过】" + "；".join(issues)
                     + "。问题主题在参考内容中没有出现：只允许回答“未在文献中找到相关数据。”（不要带任何 [Page X]），"
                       "不得用常识/背景知识介绍该主题，不得给文献外内容挂页码，也不要改写为其它拒答套话。"},
                ]
            else:
                fix_msgs = messages + [
                    {"role": "assistant", "content": answer},
                    {"role": "user", "content": "【自检未通过】" + "；".join(issues)
                     + f"。请重写完整答案：必须至少保留 1 个最核心的来源页码（严格写成 [Page X]，最多 {max_cites} 个），"
                       "不要写成 [7]、《第7页》或（第7页），也不要删光引用；只允许引用参考内容中给出的页码；"
                       "被指出乱引的页面必须删除或改引真正出现该术语/数值的页（不能仅因该页码在上下文里就保留）；"
                       "数值必须出现在它所标注的那一页原文里（不确定页码就删掉该数值）；"
                       "并列两项（如 英德/英法）必须分别给出各自数值并各标页码；"
                       "多文献对比须为每篇至少标 1 个页码并写明属于哪篇，且只引《相关章节（据目录定位）》给出的起始页，"
                       "按章节标题概括，不写“全面介绍/历史发展/多个领域/生成模型/强化学习”等标题没有的内容；"
                       "章节题按小节列 2~4 个要点并分别标页，不得写“未在文献中找到”残句；"
                       "用户指定“分 N 点”时必须用 1./2./… 编号恰好列出 N 个要点；"
                       "确无依据时才回答“未在文献中找到相关数据。”且不要带任何页码。"
                       f"（这是第 {round_no} 次修订；若再违反，系统会直接删除非法页码并只保留前 {max_cites} 个合法页码）"},
                ]
            revised = ""
            try:
                for delta in _stream_answer(deps, fix_msgs):
                    revised += delta
            except Exception:  # noqa: BLE001
                break
            if not revised.strip():
                break
            # 修订稿同样先做确定性清理，避免“改对了内容却把页码写错/标多了”又白拦一轮
            fixed = _normalize_page_forms(revised)
            fixed = _clean_topic_fluff(fixed, ctx)
            fixed = _strip_offtopic_echo(fixed)
            fixed = _align_cites(fixed, ctx)
            fixed = _preclean_cites(fixed, ctx)
            fixed = _strip_cites_on_absent(fixed) or fixed
            fixed = _graph_report_clean(fixed, trace)
            answer = fixed if fixed.strip() else revised
            round_no += 1
            issues = critic_check(answer, ctx)
            yield _sse({"type": "revision", "text": answer})
        if issues:
            cleaned = _sanitize_answer(answer, ctx)
            if cleaned and cleaned != answer:
                answer = cleaned
                issues = critic_check(answer, ctx)
                yield _sse({"type": "revision", "text": answer})
        final_ans = _strip_offtopic_echo(answer)
        final_ans = _low_rel_finalize(final_ans, ctx)
        if final_ans.strip() and final_ans != answer:
            answer = final_ans
            issues = critic_check(answer, ctx)
            yield _sse({"type": "revision", "text": answer})
        yield _sse({"type": "critic", "pass": not issues, "issues": issues})

        # ---------- 5. Done ----------
        yield _sse({"type": "done", "answer": answer, "conversation_id": conv_id,
                    "framework_payload": framework_payload, "pages": sorted(ctx["pages"]),
                    "steps": [{"id": t["id"], "tool": t["tool"], "ok": t["ok"], "ms": t["ms"]} for t in trace]})
        _save_memory(deps, conv_id, message, answer, bucket,
                     focus_doc=ctx.get("focus_doc") or "", docs=target_docs)
        fn_after = deps.get("after_turn")
        if callable(fn_after):
            try:
                fn_after(conv_id, bucket)
            except Exception:  # noqa: BLE001
                pass
    except Exception as e:  # noqa: BLE001
        yield _sse({"type": "error", "message": f"Agent 异常：{type(e).__name__}: {e}"})


def build_agent2_router(deps: Dict[str, Any]) -> APIRouter:
    """注册 POST /agent（SSE）。deps 见模块 docstring。"""
    router = APIRouter()

    @router.post("/agent")
    async def agent_v2(req: Agent2Req):
        return StreamingResponse(
            agent_stream(req, deps),
            media_type="text/event-stream",
            headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache"},
        )

    return router
