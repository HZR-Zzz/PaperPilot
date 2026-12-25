# -*- coding: utf-8 -*-
"""跨对话记忆 M1：摘要 + 同意开关 + 分桶

设计（见 跨对话记忆方案-摘要+同意开关+分桶.md 的 M1）：
  1. 旧对话每满 2 轮，后台线程把对话记录提炼成一段摘要（summary/decisions/todos/preferences/keywords），
     写到 memory/{conv_id}.sum.json；失败不阻塞主流程；
  2. 分桶：bucket = 已选文献集合（排序后 join("|")），未选文献时为 "default"；同桶才允许带入；
  3. 同意开关：新对话首次提问前 GET /memory/candidates 拿同桶候选，用户点「带入 / 空白开始」后
     POST /memory/consent → 写 memory/attach/{conv_id}.json；只有 accepted=true 时 agent 才会注入；
  4. 注入：agent2._build_answer_messages 通过 deps["memory_block"](conv_id) 拿到摘要块，
     放在 system prompt 的「历史对话记忆」小节，并附「与当前说法冲突以当前为准」；
  5. 摘要前正则剔除密钥/密码/证件号等敏感串。

注意：本模块不依赖 Chroma / embedding；M1 的关键词检索只做桶内过滤 + 时间排序（候选最多 5 条）。
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from typing import Any, Dict, List

from fastapi import APIRouter
from pydantic import BaseModel

DEFAULTS = {
    "conv_memory_days": 30,          # 候选记忆保留天数
    "conv_memory_candidates": 5,     # 一次最多列出几条候选
    "conv_memory_top_k": 4,          # 一次最多带入几条摘要
    "conv_memory_block_chars": 1400, # 注入块长度上限
    "conv_memory_item_chars": 40,    # 单条决定/偏好/待办字数上限
    "conv_memory_turns_window": 24,  # 提炼时取最近多少轮
}

_SUM_PROMPT = """你是对话记忆提炼器。只输出一个 JSON 对象，不要解释。
规则：
1. summary：用 1~2 句概括这场对话在讨论什么、已经得出哪些关键结论（<=120 字）。
2. facts：已确认的关键结论/数据/事实（每条 <=40 字，最多 6 条）；decisions：已确认的决定；preferences：用户的偏好/口径；todos：未完成事项。
3. 闲聊、过程尝试、失败的命令、临时页码、工具调用细节都不写。
4. 不确定的内容不写；不要编造；没有的字段留空数组。
5. 输出 schema：{"summary":"","facts":[],"decisions":[],"todos":[],"preferences":[],"keywords":[]}
"""

_SECRET_RE = re.compile(
    r"(sk-[A-Za-z0-9_\-]{8,}|api[_-]?key\s*[:=]\s*\S+|password\s*[:=]\s*\S+"
    r"|密码\s*[:：]\s*\S+|身份证\s*[:：]?\s*\d{6,}|Bearer\s+[A-Za-z0-9._\-]{10,})",
    re.I,
)

_BUSY_LOCK = threading.Lock()
_BUSY: set = set()


def _cfg(deps: Dict[str, Any], key: str):
    cfg = deps.get("cfg") or {}
    if key in cfg:
        return cfg[key]
    return DEFAULTS.get(key)


def _memory_dir(deps: Dict[str, Any]) -> str:
    base = str(_cfg(deps, "agent_memory_dir") or "")
    if not base:
        reg = (deps.get("cfg") or {}).get("doc_registry_path", "registry.json")
        base = os.path.join(os.path.dirname(reg) or ".", "memory")
    os.makedirs(base, exist_ok=True)
    return base


def _safe_id(conv_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_\-]", "", conv_id or "")[:64] or uuid.uuid4().hex[:12]


def _bucket(bucket: str) -> str:
    b = (bucket or "").strip()
    return b[:400] or "default"


def _sum_path(deps: Dict[str, Any], conv_id: str) -> str:
    return os.path.join(_memory_dir(deps), f"{_safe_id(conv_id)}.sum.json")


def _turns_path(deps: Dict[str, Any], conv_id: str) -> str:
    return os.path.join(_memory_dir(deps), f"{_safe_id(conv_id)}.json")


def _attach_path(deps: Dict[str, Any], conv_id: str) -> str:
    d = os.path.join(_memory_dir(deps), "attach")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, f"{_safe_id(conv_id)}.json")


def _read_json(path: str, default: Any) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _write_json(path: str, data: Any) -> None:
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except Exception as e:  # noqa: BLE001
        print(f"⚠️ 写记忆文件失败 {path}: {e}")


def _strip_secret(text: str) -> str:
    return _SECRET_RE.sub("", str(text or "")).strip()


def _load_turns(deps: Dict[str, Any], conv_id: str) -> List[Dict[str, str]]:
    data = _read_json(_turns_path(deps, conv_id), {})
    turns = data.get("turns", []) if isinstance(data, dict) else []
    return [t for t in turns if isinstance(t, dict)]


def _clean_list(x: Any, item_chars: int, lim: int = 6) -> List[str]:
    out: List[str] = []
    if isinstance(x, list):
        for v in x:
            s = _strip_secret(str(v or ""))
            if not s:
                continue
            s = s[:item_chars]
            if s not in out:
                out.append(s)
            if len(out) >= lim:
                break
    return out


# ==========================================
# 摘要：提炼 + 落盘
# ==========================================
def summarize(deps: Dict[str, Any], conv_id: str, bucket: str = "", force: bool = False) -> Dict[str, Any]:
    conv_id = _safe_id(conv_id)
    raw = _read_json(_turns_path(deps, conv_id), {})
    turns = _load_turns(deps, conv_id)
    if not turns:
        return {"ok": False, "error": "没有可提炼的对话记录"}

    win = int(_cfg(deps, "conv_memory_turns_window"))
    lines: List[str] = []
    for t in turns[-win:]:
        lines.append("用户：" + _strip_secret(str(t.get("user", ""))[:300]))
        lines.append("助手：" + _strip_secret(str(t.get("assistant", ""))[:500]))
    old = _read_json(_sum_path(deps, conv_id), {})
    if not force and isinstance(old, dict) and old.get("turn_count") == len(turns) and old.get("summary"):
        return {"ok": True, "cached": True, "summary": old}

    prompt = _SUM_PROMPT + "\n对话记录：\n" + "\n".join(lines) + "\nJSON："
    try:
        resp = deps["llm"](prompt, is_json=True)
        content = resp.choices[0].message.content
        parse = deps.get("parse_json_loose")
        data = parse(content) if callable(parse) else json.loads(content)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"摘要生成失败：{type(e).__name__}: {e}"}
    if not isinstance(data, dict):
        return {"ok": False, "error": "摘要格式异常（非 JSON 对象）"}

    item_chars = int(_cfg(deps, "conv_memory_item_chars"))
    summary = _strip_secret(str(data.get("summary") or ""))[:120]
    facts = _clean_list(data.get("facts"), item_chars)
    decisions = _clean_list(data.get("decisions"), item_chars)
    todos = _clean_list(data.get("todos"), item_chars)
    prefs = _clean_list(data.get("preferences"), item_chars)
    keywords = _clean_list(data.get("keywords"), 20, lim=8)
    if not summary:
        # 模型偶尔只给条目不给 summary：用前两条要点兜底，保证卡片/注入块有内容
        fb = facts or decisions or prefs or todos
        if fb:
            summary = "；".join(fb[:2])[:120]
    if not (summary or facts or decisions or todos or prefs):
        return {"ok": False, "error": "摘要为空（模型没有提炼出可用内容）"}

    title_src = str(turns[0].get("user") or "").strip()
    item = {
        "conv_id": conv_id,
        "bucket": _bucket(bucket or (raw.get("bucket") if isinstance(raw, dict) else "") or "default"),
        "title": (title_src[:26] or "上一个对话"),
        "summary": summary,
        "facts": facts,
        "decisions": decisions,
        "todos": todos,
        "preferences": prefs,
        "keywords": keywords,
        "turn_count": len(turns),
        "updated_at": int(time.time()),
    }
    _write_json(_sum_path(deps, conv_id), item)
    return {"ok": True, "summary": item}


def _bg_summarize(deps: Dict[str, Any], conv_id: str, bucket: str) -> None:
    try:
        res = summarize(deps, conv_id, bucket)
        if not res.get("ok"):
            print(f"⚠️ 会话摘要失败({conv_id}): {res.get('error')}")
    except Exception as e:  # noqa: BLE001
        print(f"⚠️ 会话摘要异常({conv_id}): {e}")
    finally:
        with _BUSY_LOCK:
            _BUSY.discard(conv_id)


def after_turn(deps: Dict[str, Any], conv_id: str, bucket: str = "") -> None:
    """每满 2 轮在后台线程提炼一次摘要；任何异常都不影响主对话。"""
    try:
        cid = _safe_id(conv_id)
        turns = _load_turns(deps, cid)
        if len(turns) < 2 or len(turns) % 2 != 0:
            return
        with _BUSY_LOCK:
            if cid in _BUSY:
                return
            _BUSY.add(cid)
        threading.Thread(target=_bg_summarize, args=(deps, cid, bucket), daemon=True).start()
    except Exception:  # noqa: BLE001
        pass


# ==========================================
# 候选 / 同意 / 注入块
# ==========================================
def _iter_summaries(deps: Dict[str, Any]) -> List[Dict[str, Any]]:
    base = _memory_dir(deps)
    out: List[Dict[str, Any]] = []
    try:
        names = os.listdir(base)
    except Exception:
        return out
    for n in names:
        if not n.endswith(".sum.json"):
            continue
        data = _read_json(os.path.join(base, n), {})
        if isinstance(data, dict) and data.get("conv_id"):
            out.append(data)
    return out


def candidates(deps: Dict[str, Any], bucket: str = "", exclude_conv: str = "", days: int = 0) -> List[Dict[str, Any]]:
    b = _bucket(bucket)
    days = int(days or _cfg(deps, "conv_memory_days"))
    cutoff = time.time() - days * 86400
    exc = _safe_id(exclude_conv) if exclude_conv else ""
    max_n = int(_cfg(deps, "conv_memory_candidates"))
    found = [
        s for s in _iter_summaries(deps)
        if _bucket(s.get("bucket") or "default") == b
        and int(s.get("updated_at") or 0) >= cutoff
        and _safe_id(s.get("conv_id") or "") != exc
    ]
    found.sort(key=lambda s: int(s.get("updated_at") or 0), reverse=True)
    out = []
    for s in found[:max_n]:
        out.append({
            "id": s["conv_id"],
            "conv_id": s["conv_id"],
            "title": s.get("title") or "上一个对话",
            "bucket": s.get("bucket") or b,
            "updated_at": s.get("updated_at") or 0,
            "summary": s.get("summary") or "",
            "summary_head": ((s.get("summary") or "") or "；".join((s.get("facts") or [])[:2]))[:60],
            "facts": s.get("facts") or [],
            "decisions": s.get("decisions") or [],
            "todos": s.get("todos") or [],
            "preferences": s.get("preferences") or [],
            "turn_count": s.get("turn_count") or 0,
        })
    return out


def _fmt_date(ts: Any) -> str:
    try:
        return time.strftime("%Y-%m-%d", time.localtime(int(ts)))
    except Exception:
        return ""


def _render_block(deps: Dict[str, Any], sums: List[Dict[str, Any]]) -> str:
    parts: List[str] = []
    for s in sums:
        lines = []
        if s.get("summary"):
            lines.append("摘要：" + str(s["summary"]))
        for label, key in (("关键结论", "facts"), ("决定", "decisions"), ("偏好", "preferences"), ("未完成", "todos")):
            vals = s.get(key) or []
            if vals:
                lines.append(label + "：" + "；".join(str(v) for v in vals))
        head = f"【历史对话记忆｜来源：《{s.get('title') or '上一个对话'}》｜{_fmt_date(s.get('updated_at'))}】"
        parts.append(head + "\n" + "\n".join(lines))
    block = "\n\n".join(parts)
    lim = int(_cfg(deps, "conv_memory_block_chars"))
    if len(block) > lim:
        block = block[:lim].rstrip() + "…"
    return block + "\n（以上仅为背景参考，可能已过期；与用户当前说法冲突时，以用户当前说法为准。）"


def consent(deps: Dict[str, Any], conv_id: str, bucket: str = "", source_ids: List[str] = None,
            accept: bool = False) -> Dict[str, Any]:
    conv_id = _safe_id(conv_id)
    b = _bucket(bucket)
    ids = [_safe_id(x) for x in (source_ids or []) if str(x or "").strip()]
    chosen: List[Dict[str, Any]] = []
    if accept:
        top_k = int(_cfg(deps, "conv_memory_top_k"))
        for sid in ids:
            data = _read_json(_sum_path(deps, sid), {})
            if not isinstance(data, dict) or not data.get("conv_id"):
                continue
            # 同桶才允许带入，跨桶直接忽略
            if _bucket(data.get("bucket") or "default") != b:
                continue
            chosen.append(data)
            if len(chosen) >= top_k:
                break
        if not chosen:
            return {"ok": False, "count": 0, "text": "", "message": "所选记忆已失效或不属于当前文献"}
        text = _render_block(deps, chosen)
        rec = {
            "conversation_id": conv_id,
            "bucket": b,
            "accepted": True,
            "source_ids": [s["conv_id"] for s in chosen],
            "count": len(chosen),
            "text": text,
            "created_at": int(time.time()),
        }
    else:
        rec = {
            "conversation_id": conv_id,
            "bucket": b,
            "accepted": False,
            "source_ids": [],
            "count": 0,
            "text": "",
            "created_at": int(time.time()),
        }
    _write_json(_attach_path(deps, conv_id), rec)
    return {"ok": True, "asked": True, "attached": bool(rec["accepted"]),
            "accepted": bool(rec["accepted"]), "count": rec["count"], "text": rec["text"],
            "source_ids": rec["source_ids"]}


def attached(deps: Dict[str, Any], conv_id: str) -> Dict[str, Any]:
    data = _read_json(_attach_path(deps, _safe_id(conv_id)), {})
    if not isinstance(data, dict) or not data.get("conversation_id"):
        return {"asked": False, "accepted": False, "count": 0, "text": "", "source_ids": []}
    return {
        "asked": True,
        "accepted": bool(data.get("accepted")),
        "count": int(data.get("count") or 0),
        "text": str(data.get("text") or ""),
        "source_ids": data.get("source_ids") or [],
    }


def memory_block(deps: Dict[str, Any], conv_id: str) -> str:
    """给 agent2 注入用：只有明确同意（accepted=true）才返回文本。"""
    if not conv_id:
        return ""
    st = attached(deps, conv_id)
    return st["text"] if (st.get("accepted") and st.get("count")) else ""


def delete_summary(deps: Dict[str, Any], conv_id: str) -> Dict[str, Any]:
    cid = _safe_id(conv_id)
    removed = False
    for p in (_sum_path(deps, cid), _attach_path(deps, cid)):
        try:
            if os.path.exists(p):
                os.remove(p)
                removed = True
        except Exception:
            pass
    return {"ok": True, "removed": removed}


def delete_conversation(deps: Dict[str, Any], conv_id: str) -> Dict[str, Any]:
    """删除一个会话的全部记忆痕迹：轮次记录、摘要、带入记录，以及别处带入过它的 attach。"""
    cid = _safe_id(conv_id)
    removed = []
    for p in (_turns_path(deps, cid), _sum_path(deps, cid), _attach_path(deps, cid)):
        try:
            if os.path.exists(p):
                os.remove(p)
                removed.append(os.path.basename(p))
        except Exception:
            pass
    # 别的会话若带入过这个会话的摘要，也一并清掉，避免已删记忆仍被注入
    adir = os.path.join(_memory_dir(deps), "attach")
    try:
        for fn in os.listdir(adir):
            if not fn.endswith(".json"):
                continue
            p = os.path.join(adir, fn)
            rec = _read_json(p, {})
            if isinstance(rec, dict) and cid in (rec.get("source_ids") or []):
                os.remove(p)
                removed.append("attach/" + fn)
    except Exception:
        pass
    return {"ok": True, "removed": removed}


# ==========================================
# 路由
# ==========================================
class ConsentReq(BaseModel):
    conversation_id: str = ""
    bucket: str = ""
    source_ids: List[str] = []
    accept: bool = False


class SummarizeReq(BaseModel):
    conversation_id: str = ""
    bucket: str = ""


def build_conv_memory_router(deps: Dict[str, Any]) -> APIRouter:
    router = APIRouter()

    @router.get("/memory/candidates")
    def mem_candidates(bucket: str = "", exclude_conv: str = "", days: int = 0):
        return {"pending": candidates(deps, bucket, exclude_conv, days)}

    @router.post("/memory/consent")
    def mem_consent(req: ConsentReq):
        return consent(deps, req.conversation_id, req.bucket, req.source_ids, req.accept)

    @router.get("/memory/attached")
    def mem_attached(conversation_id: str = ""):
        return attached(deps, conversation_id)

    @router.post("/memory/summarize")
    def mem_summarize(req: SummarizeReq):
        return summarize(deps, req.conversation_id, req.bucket, force=True)

    @router.delete("/memory/summary/{conversation_id}")
    def mem_del(conversation_id: str):
        return delete_summary(deps, conversation_id)

    @router.delete("/memory/conversation/{conversation_id}")
    def mem_del_conv(conversation_id: str):
        return delete_conversation(deps, conversation_id)

    return router
