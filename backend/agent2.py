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
    "agent_max_rounds": 2,            # 总生成轮数上限（含首轮）
    "agent_plan_max_steps": 3,        # 单次规划最多步骤数
    "agent_search_k": 6,              # search_local 返回片段数
    "agent_chunk_chars": 600,         # 单个片段截断长度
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
6. citation_graph(doc_name)  生成引用图谱，挖掘基石论文。
7. generate_review(topic)  基于本地文献生成领域综述。
8. generate_framework(idea)  根据 idea 生成论文框架 + References + Mermaid + TikZ。
9. translate_academic(text)  中译英（学术风格）。
10. future_work(doc_name)  提取 Future Work 并过滤已解决方向。"""

_PLAN_SYSTEM = """你是 PaperPilot 的任务规划器 Planner。把用户请求拆成 1~3 个工具步骤，只输出 JSON。
{catalog}

规则：
- 输出格式严格为：{{"steps":[{{"id":1,"tool":"工具名","args":{{...}},"why":"一句话理由"}}]}}
- 步骤之间确有数据依赖才写 "depends_on":[前置步骤id]，否则不要写。
- 纯闲聊 / 明显拒答 / 不需要任何工具时输出 {{"steps":[]}}。
- 问论文内容 → search_local；提到"第 N 页" → read_pages；算数换算 → python_eval；核对参考文献真假 → cite_check。
- 写论文框架/大纲 → generate_framework；写综述 → generate_review；引用图谱 → citation_graph；找论文 → search_arxiv；中译英 → translate_academic；未来方向 → future_work。
- 不确定工具参数时宁可少填，不要编造不存在的文献名。"""

_RULES = """【格式硬性要求（最高优先级）】
1. 事实性陈述句末必须附来源页码，格式严格为 `[Page X]`（X 为纯数字，整个回答最多 2 个）。
2. 页码铁律：真实页码只来自参考内容的 `《第 N 页》` 标注；正文里出现的其它数字（页眉、页脚、印刷页码）统统是干扰项。
3. 禁止跨页合并；无法确认确切页码时直接回答"未在文献中找到相关数据。"，且不附带任何页码。
4. 只基于【参考内容】和【工具结果】作答，严禁使用通用世界知识。
5. 与科研无关的问题，回答"抱歉，我是科研助手，只能回答与学术文献相关的问题。"（不附页码）
6. 无论用户使用什么语言，统一用简体中文输出，学术专有名词可保留英文。
7. 提到的文献名必须是工具结果里真实出现过的，禁止编造文献。"""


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


def _save_memory(deps: Dict[str, Any], conv_id: str, message: str, answer: str) -> None:
    try:
        path = _memory_path(deps, conv_id)
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        turns = _load_memory_raw(deps, conv_id)
        turns.append({"user": message[:500], "assistant": (answer or "")[:800]})
        turns = turns[-int(_cfg(deps, "agent_memory_max_turns")):]
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"conversation_id": conv_id, "turns": turns}, f, ensure_ascii=False, indent=1)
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


def _history_text(deps: Dict[str, Any], history: List[Dict[str, str]]) -> str:
    if not history:
        return "（无）"
    lines = []
    for t in history:
        lines.append("用户：" + str(t.get("user", ""))[:160])
        lines.append("助手：" + str(t.get("assistant", ""))[:200])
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


def _push_chunk(ctx: Dict[str, Any], source: str, page: Any, text: str) -> None:
    if page is None:
        return
    pg = str(page).strip()
    if not pg:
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
        if _is_ref_meta(deps, meta, meta.get("page")):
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
                if _is_ref_meta(deps, meta, meta.get("page")):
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


def _tool_search_local(args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    deps = ctx["deps"]
    cfg = deps.get("cfg") or {}
    collection = deps["collection"]
    query = str(args.get("query") or ctx["message"]).strip()
    k = int(_cfg(deps, "agent_search_k"))
    docs = args.get("doc_names") or ctx["target_docs"]
    if isinstance(docs, str):
        docs = [docs]
    docs = [str(d) for d in (docs or []) if str(d).strip()]
    where = _where_for(docs)

    hybrid_on = bool(cfg.get("hybrid_retrieval", True))
    hits: List[Dict[str, Any]] = []
    err = ""
    if hybrid_on:
        hits, err = _hybrid_retrieve(deps, collection, query, docs, where, k)
    else:
        qk: Dict[str, Any] = {"query_texts": [query], "n_results": k}
        if where:
            qk["where"] = where
        try:
            res = collection.query(**qk)
            if res and res.get("documents") and res["documents"][0]:
                for text, meta in zip(res["documents"][0], res["metadatas"][0]):
                    meta = meta or {}
                    if _is_ref_meta(deps, meta, meta.get("page")):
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
    tokens = re.findall(rf"[a-zA-Z]{{{min_len},}}|\d+\.\d+|β\d?|α\d?|γ\d?", query)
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
            if _is_ref_meta(deps, meta, meta.get("page")) or text in seen:
                continue
            seen.add(text)
            _push_chunk(ctx, meta.get("source", "未知文献"), meta.get("page"), text)

    lim = int(_cfg(deps, "agent_chunk_chars"))
    new_items = ctx["chunks"][ctx["_served"]:ctx["_served"] + k]
    ctx["_served"] += len(new_items)
    out = [{"source": c["source"], "page": c["page"], "text": _snippet(c["text"], lim)} for c in new_items]
    method = "Dense+BM25 混合检索（RRF 融合 + 词项覆盖重排）" if hybrid_on else "Dense 检索"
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
        if _is_ref_meta(deps, meta, meta.get("page")):
            continue
        _push_chunk(ctx, doc, pg, text)
        if len(out) < max_n * 2:
            out.append({"page": pg, "text": _snippet(text, lim)})
        if len(out) >= max_n * 2:
            break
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
        res = fn(name, args, ctx["default_doc"])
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


def _tool_digest(trace: List[Dict[str, Any]], limit: int = 1200) -> str:
    parts = []
    for t in trace:
        if t["tool"] in ("search_local", "read_pages"):
            continue
        s = json.dumps(t.get("result"), ensure_ascii=False)
        parts.append(f"- {t['tool']} → {s[:limit]}")
    return "\n".join(parts)


def _build_answer_messages(ctx: Dict[str, Any], trace: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    cfg = ctx["deps"].get("cfg") or {}
    history = ctx["history"]
    ctx_text = _context_text(ctx) or str(cfg.get("fallback_no_context") or "（无检索上下文，请依据工具结果回答；没有可溯源信息就如实说明未找到。）")
    digest = _tool_digest(trace)
    multi = ""
    if len(ctx["target_docs"]) > 1:
        multi = ("\n【多文献对比模式】用户同时选中了 " + str(len(ctx["target_docs"])) + " 篇文献："
                 + "、".join(ctx["target_docs"])
                 + "。对比类问题必须分条作答，并注明信息属于哪篇文献。")
    system_prompt = (
        "你是 PaperPilot 智能科研 Agent，具备任务规划、工具调用与自我校验能力。\n"
        + _RULES + multi
        + "\n\n【对话历史】\n" + _history_text(ctx["deps"], history)
        + "\n\n【工具结果摘要】\n" + (digest or "（无）")
        + "\n\n【参考内容（唯一可信的页码来源）】\n" + ctx_text
    )
    return [{"role": "system", "content": system_prompt},
            {"role": "user", "content": ctx["message"]}]


def critic_check(answer: str, ctx: Dict[str, Any]) -> List[str]:
    """确定性校验：回答中的 [Page X] 必须在检索上下文真实出现过。"""
    issues: List[str] = []
    if not answer or not answer.strip():
        return ["回答为空"]
    cited = re.findall(r"\[Page\s*(\d+)\]", answer)
    valid = ctx["pages"]
    if cited and valid:
        bad = sorted({c for c in cited if c not in valid})
        if bad:
            issues.append("引用了未出现在检索上下文中的页码：" + "、".join(f"[Page {b}]" for b in bad)
                          + f"（上下文实际页码：{', '.join(sorted(valid, key=lambda x: (len(x), x))[:10])}）")
        uniq = sorted(set(cited))
        if len(uniq) > 2:
            issues.append(f"页码标注过多（{len(uniq)} 个），只保留最核心的最多 2 个")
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


async def agent_stream(req: Agent2Req, deps: Dict[str, Any]):
    message = (req.message or "").strip()
    if not message:
        yield _sse({"type": "error", "message": "message 不能为空"})
        return

    conv_id = (req.conversation_id or "").strip() or uuid.uuid4().hex[:12]
    target_docs = [str(d) for d in (req.doc_filters or ([req.doc_filter] if req.doc_filter else [])) if str(d).strip()]
    history = _load_memory(deps, conv_id)
    ctx: Dict[str, Any] = {
        "deps": deps, "message": message, "target_docs": target_docs,
        "default_doc": target_docs[0] if target_docs else "",
        "history": history, "chunks": [], "pages": set(), "_served": 0,
    }

    yield _sse({"type": "meta", "conversation_id": conv_id, "mode": "agent2"})

    try:
        # ---------- 1. Planner ----------
        yield _sse({"type": "stage", "stage": "plan", "text": "Planner：拆解任务、生成执行计划…"})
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

        # ---------- 4. Critic（确定性校验 + 最多 agent_max_rounds 轮修订） ----------
        max_rounds = max(1, int(_cfg(deps, "agent_max_rounds")))
        issues = critic_check(answer, ctx)
        round_no = 1
        while issues and round_no < max_rounds:
            yield _sse({"type": "critic", "pass": False, "issues": issues})
            yield _sse({"type": "stage", "stage": "revise",
                        "text": f"Critic：拦截 {len(issues)} 处问题，自动修订（第 {round_no + 1} 轮）…"})
            fix_msgs = messages + [
                {"role": "assistant", "content": answer},
                {"role": "user", "content": "【自检未通过】" + "；".join(issues)
                 + "。请重写完整答案：只允许引用参考内容里明确标注过的《第 N 页》页码，"
                   "最多 2 个；无法确认就回答“未在文献中找到相关数据。”且不要带任何页码。"},
            ]
            revised = ""
            try:
                for delta in _stream_answer(deps, fix_msgs):
                    revised += delta
            except Exception:  # noqa: BLE001
                break
            if not revised.strip():
                break
            answer = revised
            round_no += 1
            issues = critic_check(answer, ctx)
            yield _sse({"type": "revision", "text": answer})
        yield _sse({"type": "critic", "pass": not issues, "issues": issues})

        # ---------- 5. Done ----------
        yield _sse({"type": "done", "answer": answer, "conversation_id": conv_id,
                    "framework_payload": framework_payload, "pages": sorted(ctx["pages"]),
                    "steps": [{"id": t["id"], "tool": t["tool"], "ok": t["ok"], "ms": t["ms"]} for t in trace]})
        _save_memory(deps, conv_id, message, answer)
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
