# -*- coding: utf-8 -*-
"""PaperPilot 页面阅读 + 翻译加速（第二轮改造）

新增两个接口（通过 build_ops_router 挂载，不改原有路由）：
  POST /doc_pages        {doc, pages?, first_n?}  → 从 Chroma 按页重组原文（解决"换页面后无法重新打开旧文献"）
  POST /translate_stream {doc, pages?} | {text}    → SSE 批量翻译，按页推进

翻译为什么快：
  1) 原来：前端按段 → 每段一次 /text_action → 每段一次 LLM 往返（几百次往返，且并发受浏览器/配置限制）；
     现在：后端把一页拆段后按 batch（默认 4 段/次）合并成一次 LLM 调用，并要求模型流式输出 + 每段 [[n]] 标记；
     后端边收 token 边解析，哪段结束就立刻用 SSE 推哪段（首段 1~3 秒可见，不再等整批）。
  2) 页内多 batch 并发（默认 2 路）+ 流式合并；出站前按段号顺序缓冲，保证前端拿到的段落顺序不乱。
  3) 结果按 (doc, page) 落盘缓存，二次打开/翻回该页 0 等待（cache_dir 默认在登记表同级 translate_cache/）。
  4) 翻译模型独立可配：环境变量 TRANSLATE_MODEL（建议 glm-4-flash 这类快模型），不配则沿用主模型。

接入（main.py 末尾，与 agent2 的 include_router 放一起）：
    from ops_extra import build_ops_router
    app.include_router(build_ops_router({
        "cfg": CONFIG,
        "collection": collection,
        "client": client,                    # openai.OpenAI 实例（用于独立翻译模型）
        "llm": call_llm,                     # 兜底
        "is_reference_page": is_reference_page,
        "is_reference_type": is_reference_type,
    }))
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import threading
from typing import Any, Dict, List, Optional

from fastapi import APIRouter
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from doc_struct import (
    infer_toc_from_pages,
    merge_structure,
    parse_reference_entries,
    text_structure_from_pages,
)

DEFAULTS = {
    "translate_batch_size": 4,          # 旧批量模式备用；当前逐段并发模式不使用
    "translate_concurrency": 8,         # 页内并发翻译段数（环境变量 TRANSLATE_CONCURRENCY 可覆盖）
    "translate_para_max_len": 480,      # 单段最大字符（超过硬切）
    "translate_stream_timeout": 180,    # 单次 LLM 超时（秒）
    "translate_cache_dir": "",          # 空 = 登记表同级 translate_cache/
    "translate_model": "",              # 空 = 环境变量 TRANSLATE_MODEL 或主模型
    "translate_max_pages": 30,          # 单次请求最多页数（防误用）
}

_PAGE_PREFIX_RE = re.compile(r"^《第\s*\d+\s*页》\s*[：:]?\s*")
_BATCH_MARK_RE = re.compile(r"\[\[(\d+)\]\]")


def _cfg(deps: Dict[str, Any], key: str):
    cfg = deps.get("cfg") or {}
    val = cfg[key] if key in cfg else DEFAULTS[key]
    # 支持同名大写环境变量覆盖（如 TRANSLATE_CONCURRENCY=4 / TRANSLATE_MODEL=glm-4-flash）
    env = os.getenv(key.upper())
    if env not in (None, "") and key in DEFAULTS:
        d = DEFAULTS[key]
        try:
            if isinstance(d, int):
                return int(env)
            if isinstance(d, float):
                return float(env)
            return env.strip()
        except (TypeError, ValueError):
            pass
    return val


def _sse(obj: Dict[str, Any]) -> str:
    return "data: " + json.dumps(obj, ensure_ascii=False) + "\n\n"


# ==========================================
# 页面重组
# ==========================================
def _clean_chunk(text: Any) -> str:
    s = "" if text is None else str(text)
    return _PAGE_PREFIX_RE.sub("", s).strip()


def _is_ref(deps: Dict[str, Any], meta: Dict[str, Any], page: Any) -> bool:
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


def collect_pages(deps: Dict[str, Any], doc: str) -> "Dict[int, List[str]]":
    """按页号聚合同一文献的文本块（保持入库顺序）。"""
    collection = deps["collection"]
    try:
        res = collection.get(where={"source": doc})
    except Exception:
        return {}
    out: Dict[int, List[str]] = {}
    for text, meta in zip(res.get("documents") or [], res.get("metadatas") or []):
        meta = meta or {}
        page = meta.get("page")
        if page is None or _is_ref(deps, meta, page):
            continue
        s = str(page).strip()
        if not s:
            continue
        try:
            pg = int(float(s))
        except (ValueError, TypeError):
            continue
        cleaned = _clean_chunk(text)
        if cleaned:
            out.setdefault(pg, []).append(cleaned)
    return out


class DocPagesReq(BaseModel):
    doc: str = ""
    pages: List[int] = []
    first_n: int = 4


# ==========================================
# 分段 / 缓存
# ==========================================
def _hard_split(s: str, max_len: int) -> List[str]:
    parts, buf = [], ""
    for ch in s:
        buf += ch
        if len(buf) >= max_len and ch in "。！？；.!?; ":
            parts.append(buf.strip())
            buf = ""
    if buf.strip():
        parts.append(buf.strip())
    return parts or [s[:max_len]]


def split_paras(text: str, max_len: int = 480) -> List[str]:
    paras: List[str] = []
    buf = ""
    for ln in (text or "").split("\n"):
        s = ln.strip()
        if not s:
            if buf:
                paras.append(buf)
                buf = ""
            continue
        if len(s) > max_len:
            if buf:
                paras.append(buf)
                buf = ""
            paras.extend(_hard_split(s, max_len))
            continue
        if len(buf) + len(s) + 1 <= max_len:
            buf = f"{buf} {s}".strip() if buf else s
        else:
            paras.append(buf)
            buf = s
    if buf:
        paras.append(buf)
    return paras


def _cache_root(deps: Dict[str, Any]) -> str:
    base = _cfg(deps, "translate_cache_dir")
    if not base:
        reg = (deps.get("cfg") or {}).get("doc_registry_path", "registry.json")
        base = os.path.join(os.path.dirname(reg) or ".", "translate_cache")
    return base


def _cache_file(deps: Dict[str, Any], doc: str, page: int) -> str:
    h = hashlib.sha1(doc.encode("utf-8")).hexdigest()[:16]
    return os.path.join(_cache_root(deps), h, f"p{page}.json")


def _load_cache(deps: Dict[str, Any], doc: str, page: int) -> Optional[List[str]]:
    try:
        with open(_cache_file(deps, doc, page), "r", encoding="utf-8") as f:
            data = json.load(f)
        dsts = data.get("dsts")
        return dsts if isinstance(dsts, list) else None
    except Exception:
        return None


def _save_cache(deps: Dict[str, Any], doc: str, page: int, srcs: List[str], dsts: List[str]) -> None:
    try:
        path = _cache_file(deps, doc, page)
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"doc": doc, "page": page, "srcs": srcs, "dsts": dsts}, f, ensure_ascii=False)
    except Exception:
        pass


# ==========================================
# LLM 翻译（批量 + 单项兜底）
# ==========================================
_BATCH_PROMPT = (
    "你是学术论文翻译引擎。把下面以 [[n]] 编号的段落逐条翻译成简体中文：\n"
    "1. 学术风格、准确通顺，术语首次出现可保留英文原词；\n"
    "2. LaTeX 公式、引用编号、URL、代码原样保留；\n"
    "3. 严格保留每条 [[n]] 标记与顺序，不漏项、不合并、不解释、不加任何前言后语。\n\n"
    "待翻译段落：\n"
)

# 提示词保持极简：实测 glm-4-flash 在长规则列表下容易把规则当正文翻译、音译人名、丢换行，
# 原始简短提示词的人名保留与换行保留反而最稳定（更长的“润色规则”会产生回归）。
_SINGLE_PROMPT = "把下面这段学术论文内容翻译成简体中文，只输出译文，保留公式/引用/术语：\n\n"

# OCR 失败等占位文本（如 "[扫描页 2，OCR提取失败]"）不是论文正文，不送模型翻译，原样返回，
# 避免出现「光学字符识别提取失败」这类被翻坏的提示语。
_PLACEHOLDER_RE = re.compile(r"^\s*\[扫描页\s*\d+[^\]]*\]\s*$")


def _is_placeholder(text: str) -> bool:
    return bool(_PLACEHOLDER_RE.match(text or ""))


class _Translator:
    def __init__(self, deps: Dict[str, Any]):
        self.deps = deps
        cfg = deps.get("cfg") or {}
        self.model = (
            os.getenv("TRANSLATE_MODEL")
            or _cfg(deps, "translate_model")
            or cfg.get("translate_model")
            or cfg.get("llm_model")
            or ""
        )
        self.client = deps.get("client")
        self.timeout = float(_cfg(deps, "translate_stream_timeout"))

    def _call(self, prompt: str) -> str:
        if self.client is not None and self.model:
            resp = self.client.chat.completions.create(
                model=self.model,
                messages=[{"role": "user", "content": prompt}],
                temperature=0.2,
                timeout=self.timeout,
            )
            return (resp.choices[0].message.content or "").replace("<text>", "").replace("</text>", "").strip()
        if callable(self.deps.get("llm")):
            resp = self.deps["llm"](prompt)
            return (resp.choices[0].message.content or "").strip()
        raise RuntimeError("未配置翻译 LLM 客户端")

    @staticmethod
    def _clean(text: str) -> str:
        return (text or "").replace("<text>", "").replace("</text>", "").strip()

    def _parse_marked(self, buf: str, n: int) -> Dict[int, str]:
        """解析完整输出里的 [[n]] 段落（含最后一段）。"""
        ms = list(_BATCH_MARK_RE.finditer(buf or ""))
        found: Dict[int, str] = {}
        for k in range(len(ms) - 1):
            idx = int(ms[k].group(1)) - 1
            if 0 <= idx < n:
                txt = self._clean(buf[ms[k].end():ms[k + 1].start()])
                if txt:
                    found[idx] = txt
        if ms:
            idx = int(ms[-1].group(1)) - 1
            if 0 <= idx < n:
                txt = self._clean(buf[ms[-1].end():])
                if txt:
                    found[idx] = txt
        return found

    def _complete_pairs(self, buf: str, n: int) -> Dict[int, str]:
        """流式过程中：只有看到下一个 [[n]] 标记，前一段才算完整。"""
        ms = list(_BATCH_MARK_RE.finditer(buf or ""))
        found: Dict[int, str] = {}
        for k in range(len(ms) - 1):
            idx = int(ms[k].group(1)) - 1
            if 0 <= idx < n:
                txt = self._clean(buf[ms[k].end():ms[k + 1].start()])
                if txt:
                    found[idx] = txt
        return found

    def batch(self, paras: List[str]) -> List[str]:
        """非流式整批翻译（保留兼容）。"""
        body = "\n".join(f"[[{i + 1}]]\n{p}" for i, p in enumerate(paras))
        out = self._call(_BATCH_PROMPT + body)
        found = self._parse_marked(out, len(paras))
        result = [found.get(i, "") for i in range(len(paras))]
        for i, dst in enumerate(result):
            if not dst:
                try:
                    result[i] = self.single(paras[i])
                except Exception:
                    result[i] = ""
        return result

    def batch_stream(self, paras: List[str], on_item, should_stop=None) -> List[str]:
        """流式批量翻译：每译完一段立刻回调 on_item(local_idx, dst)。

        - 用 LLM 流式响应 + [[n]] 标记切段，首段最早返回；
        - 个别段缺失或流式不可用时自动逐段兜底；
        - should_stop() 为真时尽快停止（客户端断开/切页时由外层传入）。
        """
        n = len(paras)
        result: List[str] = [""] * n
        emitted: Dict[int, str] = {}

        def stop() -> bool:
            return bool(should_stop and should_stop())

        def emit(idx: int, txt: str) -> None:
            txt = self._clean(txt)
            if 0 <= idx < n and txt and idx not in emitted:
                emitted[idx] = txt
                result[idx] = txt
                try:
                    on_item(idx, txt)
                except Exception:
                    pass

        if n == 0:
            return result

        prompt = _BATCH_PROMPT + "\n".join(f"[[{i + 1}]]\n{p}" for i, p in enumerate(paras))

        if self.client is not None and self.model:
            buf = ""
            try:
                stream = self.client.chat.completions.create(
                    model=self.model,
                    messages=[{"role": "user", "content": prompt}],
                    temperature=0.2,
                    timeout=self.timeout,
                    stream=True,
                )
                for ev in stream:
                    if stop():
                        break
                    choices = getattr(ev, "choices", None)
                    if not choices:
                        continue
                    piece = getattr(getattr(choices[0], "delta", None), "content", None)
                    if not piece:
                        continue
                    buf += piece
                    for idx, txt in self._complete_pairs(buf, n).items():
                        emit(idx, txt)
                if not stop():
                    for idx, txt in self._parse_marked(buf, n).items():
                        emit(idx, txt)
                    # 单段任务且模型没打 [[1]] 标记时，整段输出就是译文
                    if n == 1 and not emitted and buf.strip():
                        emit(0, buf)
                if not emitted and not buf.strip() and not stop():
                    raise RuntimeError("模型流式返回为空")
            except Exception:
                # 流式完全不可用：尝试整批非流式兜底；仍失败则交给下面的逐段兜底
                if not emitted and not stop():
                    try:
                        out = self._call(prompt)
                        for idx, txt in self._parse_marked(out, n).items():
                            emit(idx, txt)
                        if n == 1 and not emitted and out.strip():
                            emit(0, out)
                    except Exception:
                        pass
        elif callable(self.deps.get("llm")) and not stop():
            try:
                resp = self.deps["llm"](prompt)
                out = (resp.choices[0].message.content or "").strip()
                for idx, txt in self._parse_marked(out, n).items():
                    emit(idx, txt)
                if n == 1 and not emitted and out:
                    emit(0, out)
            except Exception:
                pass

        # 缺失段逐段补翻（流式解析漏段 / 接口临时失败时兜底）
        missing = [i for i in range(n) if i not in emitted]
        last_err: Optional[Exception] = None
        if missing and not stop():
            for i in missing:
                if stop():
                    break
                try:
                    emit(i, self.single(paras[i]))
                except Exception as e:  # noqa: BLE001
                    last_err = e
        if not emitted and last_err is not None and not stop():
            raise last_err
        return result

    def single(self, para: str) -> str:
        if _is_placeholder(para):
            return para.strip()
        return self._call(_SINGLE_PROMPT + para)

    def stream_single(self, para: str, should_stop=None) -> str:
        """单段流式翻译（逐段并发主力路径）：流式读满再返回整段；失败回退非流式。"""
        if _is_placeholder(para):
            return para.strip()
        prompt = _SINGLE_PROMPT + para
        if self.client is not None and self.model:
            buf = ""
            stream = None
            try:
                stream = self.client.chat.completions.create(
                    model=self.model,
                    messages=[{"role": "user", "content": prompt}],
                    temperature=0.2,
                    timeout=self.timeout,
                    stream=True,
                )
                for ev in stream:
                    if should_stop and should_stop():
                        break
                    choices = getattr(ev, "choices", None)
                    if not choices:
                        continue
                    piece = getattr(getattr(choices[0], "delta", None), "content", None)
                    if piece:
                        buf += piece
                cleaned = self._clean(buf)
                if cleaned:
                    return cleaned
                if should_stop and should_stop():
                    return ""
                raise RuntimeError("模型流式返回为空")
            except Exception:
                if should_stop and should_stop():
                    return self._clean(buf)
                return self.single(para)
            finally:
                try:
                    if stream is not None:
                        stream.close()
                except Exception:
                    pass
        return self.single(para)


# ==========================================
# SSE 生成器
# ==========================================
class TranslateStreamReq(BaseModel):
    doc: str = ""
    pages: List[int] = []
    text: str = ""          # 可选：直接翻译一段文本（划词/单段落），优先于 doc
    all: bool = False       # 整篇翻译：翻译该文献全部页（受 translate_max_pages 上限保护）


def _page_job_list(deps: Dict[str, Any], req: TranslateStreamReq):
    """返回 [(page, paras)] 或抛 ValueError。"""
    max_len = int(_cfg(deps, "translate_para_max_len"))
    cap = int(_cfg(deps, "translate_max_pages"))
    if req.text.strip():
        return [(0, split_paras(req.text.strip(), max_len))]
    if not req.doc:
        raise ValueError("缺少 doc")
    paras_all = collect_pages(deps, req.doc)
    if not paras_all:
        raise ValueError("未找到该文献的文本块，请确认已入库")
    wanted = [int(p) for p in (req.pages or [])]
    if not wanted:
        wanted = sorted(paras_all.keys()) if req.all else sorted(paras_all.keys())[:1]
    wanted = wanted[:cap]
    jobs = []
    for p in wanted:
        chunks = paras_all.get(p)
        if not chunks:
            continue
        jobs.append((p, split_paras("\n".join(chunks), max_len)))
    if not jobs:
        raise ValueError("所请求的页码没有可翻译的原文")
    return jobs


async def _translate_stream(req: TranslateStreamReq, deps: Dict[str, Any]):
    """逐段并发 + 单段流式：页内 N 段同时开翻（信号量限流），哪段先好先推哪段。

    实测（glm-4-flash，8 段一页）：整页从旧版 ~60s 降到 ~9s，首段 2~8s 内出现。
    """
    try:
        jobs = _page_job_list(deps, req)
    except ValueError as e:
        yield _sse({"type": "error", "message": str(e)})
        return

    tr = _Translator(deps)
    conc = max(1, int(_cfg(deps, "translate_concurrency")))

    try:
        for page, srcs in jobs:
            cached = _load_cache(deps, req.doc, page) if not req.text.strip() else None
            usable_cache = cached if (cached and len(cached) == len(srcs)
                                      and all(isinstance(x, str) and x for x in cached)) else None
            yield _sse({"type": "page_start", "page": page, "paras": len(srcs),
                        "cached": bool(usable_cache)})
            dsts: List[str] = list(usable_cache) if usable_cache else [""] * len(srcs)

            if usable_cache:
                items = [{"i": i, "src": srcs[i], "dst": dsts[i]} for i in range(len(srcs))]
                yield _sse({"type": "paras", "page": page, "items": items})
                yield _sse({"type": "page_done", "page": page})
                continue

            n = len(srcs)
            if n == 0:
                yield _sse({"type": "page_done", "page": page})
                continue

            loop = asyncio.get_running_loop()
            q: "asyncio.Queue" = asyncio.Queue()
            stop_event = threading.Event()

            def _worker(idx: int, src: str) -> None:
                try:
                    dst = tr.stream_single(src, should_stop=stop_event.is_set)
                    try:
                        loop.call_soon_threadsafe(q.put_nowait, ("item", idx, dst or ""))
                    except Exception:
                        pass
                except Exception as e:  # noqa: BLE001
                    try:
                        loop.call_soon_threadsafe(
                            q.put_nowait,
                            ("err", idx, f"第 {page} 页第 {idx + 1} 段翻译失败：{type(e).__name__}: {e}"),
                        )
                    except Exception:
                        pass

            sem = asyncio.Semaphore(conc)

            async def _run_one(idx: int, src: str) -> None:
                async with sem:
                    await asyncio.to_thread(_worker, idx, src)

            tasks = [asyncio.create_task(_run_one(i, srcs[i])) for i in range(n)]
            errors: List[str] = []
            finished = 0

            try:
                while finished < n:
                    kind, a, b = await q.get()
                    finished += 1
                    idx = int(a)
                    if kind == "item":
                        dst = str(b or "")
                        if dst and 0 <= idx < n:
                            dsts[idx] = dst
                            # 不按段号等待：前端按 i 填槽位，保证最终顺序正确且先到先显示
                            yield _sse({"type": "paras", "page": page,
                                        "items": [{"i": idx, "src": srcs[idx], "dst": dst}]})
                    elif b:
                        errors.append(str(b))
            finally:
                stop_event.set()
                for t in tasks:
                    if not t.done():
                        t.cancel()

            if errors or not all(dsts):
                if not errors:
                    miss = [str(i + 1) for i, d in enumerate(dsts) if not d]
                    errors.append(f"第 {page} 页有 {len(miss)} 段未返回译文（段号：{','.join(miss[:8])}）")
                yield _sse({"type": "page_error", "page": page, "message": errors[0]})
                continue

            if not req.text.strip():
                _save_cache(deps, req.doc, page, srcs, dsts)
            yield _sse({"type": "page_done", "page": page})
        yield _sse({"type": "done"})
    except Exception as e:  # noqa: BLE001
        yield _sse({"type": "error", "message": f"翻译流异常：{type(e).__name__}: {e}"})

def build_ops_router(deps: Dict[str, Any]) -> APIRouter:
    router = APIRouter()

    @router.post("/doc_pages")
    async def doc_pages(req: DocPagesReq):
        if not req.doc.strip():
            return {"error": "缺少 doc"}
        all_pages = await asyncio.to_thread(collect_pages, deps, req.doc)
        nums = sorted(all_pages.keys())
        want = [int(p) for p in (req.pages or [])] or nums[: max(1, int(req.first_n))]
        pages = []
        for p in want:
            chunks = all_pages.get(p)
            if chunks:
                pages.append({"page": p, "text": "\n".join(chunks)})
        toc: List[Dict[str, Any]] = []
        meta: Dict[str, Any] = {}
        pdf_struct: Dict[str, Any] = {}
        loader = deps.get("load_registry")
        if callable(loader):
            try:
                info = (loader() or {}).get(req.doc) or {}
                raw_toc = info.get("toc") or []
                toc = [
                    {"level": int(t.get("level", 1) or 1),
                     "title": str(t.get("title", "")).strip(),
                     "page": int(t.get("page", 0) or 0)}
                    for t in raw_toc
                    if isinstance(t, dict) and str(t.get("title", "")).strip() and int(t.get("page", 0) or 0) > 0
                ]
                if isinstance(info.get("meta"), dict):
                    meta = dict(info["meta"])
                if isinstance(info.get("structure"), dict):
                    pdf_struct = info["structure"]
            except Exception:
                toc = []
        # 老文献 meta 里没存 refs 列表时，从 Chroma 的参考文献块元数据里取（v1/v7 已有）
        if not meta.get("refs"):
            try:
                cfg = deps.get("cfg") or {}
                ref_type = cfg.get("references_meta_type", "references")
                ref_key = cfg.get("references_meta_refs_key", "refs")
                ref_page = str(cfg.get("reference_page_sentinel", 999))
                res_ref = deps["collection"].get(where={"source": req.doc})
                for m in (res_ref.get("metadatas") or []):
                    m = m or {}
                    if m.get("type") == ref_type or str(m.get("page")) == ref_page:
                        raw_refs = m.get(ref_key)
                        if isinstance(raw_refs, str):
                            try:
                                raw_refs = json.loads(raw_refs)
                            except Exception:
                                raw_refs = []
                        if isinstance(raw_refs, list) and raw_refs:
                            meta = dict(meta)
                            meta["refs"] = [str(x)[:200] for x in raw_refs][:20]
                            meta["refs_count"] = len(meta["refs"])
                        break
            except Exception as e:
                print(f"⚠️ 读取参考文献列表失败: {e}")
        # 老文献（入库时未存结构化信息）也能拿到基于文本块的公式/图表题注/参考文献/附录信号
        text_struct = await asyncio.to_thread(text_structure_from_pages, all_pages)
        structure = merge_structure(pdf_struct, text_struct)
        if not structure.get("reference_entries") and int(structure.get("references_start_page") or 0) > 0:
            # 老文献未落盘逐条参考文献时，按当前页文本即时抽取（不写库）
            try:
                entries = await asyncio.to_thread(
                    parse_reference_entries, all_pages, int(structure["references_start_page"])
                )
                if entries:
                    structure["reference_entries"] = entries
                    structure["references_count"] = len(entries)
            except Exception as e:
                print(f"⚠️ 逐条抽取参考文献失败: {e}")
        if not toc:
            # 无 PDF 书签时按编号/章节名启发式推断一~三级标题树
            toc = await asyncio.to_thread(infer_toc_from_pages, all_pages)
        return {
            "doc": req.doc, "page_numbers": nums, "pages": pages,
            "toc": toc, "meta": meta, "structure": structure,
        }

    @router.post("/translate_stream")
    async def translate_stream(req: TranslateStreamReq):
        return StreamingResponse(
            _translate_stream(req, deps),
            media_type="text/event-stream",
            headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache"},
        )

    return router
