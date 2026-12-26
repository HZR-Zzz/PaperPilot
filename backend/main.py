import os
# 禁用 Chroma 遥测，防止在 Render 512MB 内存下阻塞
os.environ["ANONYMIZED_TELEMETRY"] = "False"

import re
import json
import base64
import io
import math
import shutil
import hashlib
import asyncio
import difflib
import time
from datetime import datetime
from typing import Any, Dict, List
import threading

import fitz
import chromadb
import networkx as nx
import pandas as pd
import matplotlib.pyplot as plt
import matplotlib
import requests
import xml.etree.ElementTree as ET
from fastapi import FastAPI, UploadFile, File, Form, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse, FileResponse, Response
from pydantic import BaseModel
from openai import OpenAI
from dotenv import load_dotenv
from tenacity import retry, wait_fixed, stop_after_attempt
from langchain_text_splitters import RecursiveCharacterTextSplitter
from rapidocr_onnxruntime import RapidOCR

from mpl_toolkits.mplot3d import Axes3D  # noqa: F401

from config import (
    CONFIG, recent_cutoff_date, format_page_label, format_page_marker,
    format_chunk_id, format_rag_context, is_reference_page,
    is_reference_type, wrap_citation_anchors, clean_ref_name,
)
from doc_struct import (
    StructureScanner,
    infer_toc_from_pages,
    is_figure_caption_line,
    is_formula_line,
    is_same_paper,
    is_table_caption_line,
    parse_reference_entries,
    text_structure_from_pages,
)

matplotlib.use('Agg')
load_dotenv()

app = FastAPI()

# ===== 部署兼容：CORS 支持环境变量覆盖，兜底使用 CONFIG =====
_cors_env = os.getenv("CORS_ORIGINS", "")
_cors_origins = [o.strip() for o in _cors_env.split(",") if o.strip()]
if not _cors_origins:
    _cors_origins = CONFIG.get("cors_origins", ["http://localhost:3000", "http://127.0.0.1:3000"])

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
# ===== 部署兼容改动结束 =====

client = OpenAI(api_key=os.getenv("API_KEY"), base_url=os.getenv("BASE_URL"))
chroma_client = chromadb.PersistentClient(path=CONFIG["chroma_path"])
collection = chroma_client.get_or_create_collection(name="papers")
ocr_engine = RapidOCR()


@retry(wait=wait_fixed(2), stop=stop_after_attempt(3))
def call_llm(prompt, is_json=False):
    kwargs = {
        "model": CONFIG["llm_model"],
        "messages": [{"role": "user", "content": prompt}],
        "temperature": CONFIG["llm_temperature"],
        "top_p": 1.0,
        "timeout": CONFIG["llm_timeout"],
    }
    if is_json:
        kwargs["response_format"] = {"type": "json_object"}
    return client.chat.completions.create(**kwargs)


@retry(wait=wait_fixed(2), stop=stop_after_attempt(3))
def call_llm_stream(messages):
    return client.chat.completions.create(
        model=CONFIG["llm_model"], messages=messages, stream=True,
        temperature=CONFIG["llm_temperature"], top_p=1.0,
        timeout=CONFIG["llm_timeout"],
    )


# ==========================================
# 文档登记表
# ==========================================
def _load_registry() -> dict:
    path = CONFIG["doc_registry_path"]
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception as e:
        print(f"⚠️ 读取登记表失败: {e}")
        return {}


def _save_registry(data: dict):
    try:
        with open(CONFIG["doc_registry_path"], "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"⚠️ 保存登记表失败: {e}")


def _asset_dir(doc_name: str) -> str:
    """某篇文献的图表页预览图目录（按文件名哈希，避免路径穿越/非法字符）。"""
    h = hashlib.sha1((doc_name or "").encode("utf-8")).hexdigest()[:16]
    return os.path.join(CONFIG["doc_asset_dir"], h)


def _render_page_assets(pdf_doc, doc_name: str, pages: List[int]) -> List[int]:
    """把图表所在页渲染成 PNG，供前端「文献解析」卡片展示原图（无框线图/矢量图也能看到）。"""
    out_dir = _asset_dir(doc_name)
    saved: List[int] = []
    try:
        if os.path.isdir(out_dir):
            shutil.rmtree(out_dir, ignore_errors=True)
        pages = [int(x) for x in sorted(set(pages or [])) if 1 <= int(x) <= len(pdf_doc)]
        limit = max(1, int(CONFIG.get("structure_max_assets", 12)))
        pages = pages[:limit]
        if not pages:
            return []
        os.makedirs(out_dir, exist_ok=True)
        dpi = int(CONFIG.get("asset_render_dpi", 110))
        for pg in pages:
            try:
                pix = pdf_doc[pg - 1].get_pixmap(dpi=dpi)
                pix.save(os.path.join(out_dir, f"p{pg}.png"))
                saved.append(pg)
            except Exception as e:
                print(f"⚠️ 渲染第 {pg} 页预览图失败: {e}")
    except Exception as e:
        print(f"⚠️ 生成预览图目录失败: {e}")
    return saved


def _delete_doc_entry(filename: str):
    """删除一篇文献的全部数据：向量块 + 登记表条目 + 图表预览图。"""
    try:
        collection.delete(where={"source": filename})
    except Exception as e:
        print(f"⚠️ 删除向量块失败: {e}")
    try:
        registry = _load_registry()
        if filename in registry:
            registry.pop(filename, None)
            _save_registry(registry)
    except Exception as e:
        print(f"⚠️ 删除登记表条目失败: {e}")
    try:
        ad = _asset_dir(filename)
        if os.path.isdir(ad):
            shutil.rmtree(ad, ignore_errors=True)
    except Exception:
        pass


def _extract_pdf_toc(contents: bytes) -> list:
    try:
        doc = fitz.open(stream=contents, filetype="pdf")
        raw_toc = doc.get_toc() or []
        doc.close()
        return [
            {"level": int(lv), "title": str(t).strip(), "page": int(pg)}
            for lv, t, pg in raw_toc if t and str(t).strip()
        ]
    except Exception as e:
        print(f"⚠️ 抽取 TOC 失败: {e}")
        return []


def _pages_map_from_full_text(full_text: str) -> dict:
    """把带《第 N 页》：标签的全文还原成 {页: [文本]}，供无书签（扫描件）推断标题树。"""
    out: dict = {}
    pat = re.compile(r"《第 (\d+) 页》[：:](.*?)(?=《第 \d+ 页》[：:]|\Z)", re.S)
    for m in pat.finditer(full_text or ""):
        out.setdefault(int(m.group(1)), []).append(m.group(2))
    return out


def _pages_map_from_collection(doc: str) -> dict:
    """从向量库按页重组 {页: [块文本]}（跳过后台写入的参考文献摘要块）。"""
    out: dict = {}
    ref_type = CONFIG["references_meta_type"]
    ref_page = str(CONFIG["reference_page_sentinel"])
    try:
        res = collection.get(where={"source": doc}, include=["documents", "metadatas"])
    except Exception as e:
        print(f"⚠️ 读取向量块失败: {e}")
        return out
    for t, m in zip(res.get("documents") or [], res.get("metadatas") or []):
        m = m or {}
        if m.get("type") == ref_type or str(m.get("page")) == ref_page:
            continue
        try:
            pg = int(float(m.get("page")))
        except (TypeError, ValueError):
            continue
        out.setdefault(pg, []).append(str(t or ""))
    return out


def _pdf_ref_pages_map(contents: bytes, start: int, end: int = 0) -> dict:
    """用 PyMuPDF 按页取原文供参考文献逐条抽取使用（start 为参考文献起始页，end>0 时只取到 end 页）。
    双栏页面按“先左栏、再右栏”的阅读顺序拼接（按文本块中心 x 分栏），避免 sort=True 把两栏
    逐行交错导致条目粘连、条数骤减；单栏页面按 (y, x) 顺序拼接。"""
    out: dict = {}
    try:
        import fitz  # PyMuPDF
        doc = fitz.open(stream=contents, filetype="pdf")
        last = min(len(doc), int(end) if end else len(doc))
        for pno in range(max(1, int(start)), last + 1):
            page = doc[pno - 1]
            blocks = [b for b in page.get_text("blocks") if len(b) >= 5 and str(b[4]).strip()]
            if not blocks:
                continue
            w = page.rect.width or 1.0
            mid = w / 2.0
            narrow = [b for b in blocks if (b[2] - b[0]) < 0.55 * w]
            left = [b for b in blocks if (b[0] + b[2]) / 2.0 < mid]
            right = [b for b in blocks if (b[0] + b[2]) / 2.0 >= mid]
            two_col = len(left) >= 3 and len(right) >= 3 and len(narrow) >= 0.7 * len(blocks)
            if two_col:
                blocks.sort(key=lambda b: (0 if (b[0] + b[2]) / 2.0 < mid else 1, round(b[1], 1), b[0]))
            else:
                blocks.sort(key=lambda b: (round(b[1], 1), b[0]))
            t = "\n".join(str(b[4]).strip() for b in blocks if str(b[4]).strip())
            if t.strip():
                out[pno] = [t]
        doc.close()
    except Exception as e:
        print(f"⚠️ PDF 页文本读取失败（参考文献抽取）: {e}")
    return out


def _fill_reference_entries(structure: dict, pages_map: dict) -> None:
    """按参考文献起始页逐条抽取参考文献，写入 structure.reference_entries（序号/文本/页码）。"""
    try:
        start = int((structure or {}).get("references_start_page") or 0)
        if start <= 0 or not pages_map:
            return
        entries = parse_reference_entries(pages_map, start)
        if entries:
            structure["reference_entries"] = entries
            structure["references_count"] = len(entries)
    except Exception as e:
        print(f"⚠️ 参考文献逐条抽取失败: {e}")


def _preview_pdf_text(contents: bytes) -> str:
    """取 PDF 前 N 页做查重比对（不解压全文，快）"""
    try:
        pre_doc = fitz.open(stream=contents, filetype="pdf")
        n_preview = min(CONFIG["dedup_preview_pages"], len(pre_doc))
        text = ""
        for i in range(n_preview):
            text += pre_doc[i].get_text() or ""
        pre_doc.close()
        return text[:CONFIG["dedup_preview_chars"]]
    except Exception:
        return ""


# ===== 语义去重：embedding 余弦 + 扫描件首页 OCR 预览 =====
_EMB_CACHE: dict = {}


def _embed_text(text: str):
    """用 Chroma 现成的 embedding 模型把文本编码成向量（带内存缓存）。失败返回 None。"""
    t = str(text or "").strip()
    if not t:
        return None
    key = hashlib.sha1(t[:6000].encode("utf-8", "ignore")).hexdigest()
    hit = _EMB_CACHE.get(key)
    if hit is not None:
        return hit
    try:
        ef = collection._embedding_function
        vec = ef([t[:6000]])[0]
        _EMB_CACHE[key] = vec
        if len(_EMB_CACHE) > 200:
            _EMB_CACHE.pop(next(iter(_EMB_CACHE)))
        return vec
    except Exception as e:
        print(f"⚠️ embedding 计算失败，退回字面相似度: {e}")
        return None


def _semantic_sim_pct(a: str, b: str) -> float:
    """两段文本的语义相似度（embedding 余弦，0~100）；不可用时返回 0。"""
    va, vb = _embed_text(a), _embed_text(b)
    if va is None or vb is None:
        return 0.0
    try:
        dot = sum(float(x) * float(y) for x, y in zip(va, vb))
        na = math.sqrt(sum(float(x) * float(x) for x in va))
        nb = math.sqrt(sum(float(y) * float(y) for y in vb))
        if na <= 0 or nb <= 0:
            return 0.0
        cos = max(0.0, min(1.0, dot / (na * nb)))
        return round(cos * 100, 1)
    except Exception:
        return 0.0


def _ocr_preview_text(contents: bytes) -> str:
    """扫描件 PDF 无文本层时，OCR 首页作为查重/语义比对文本（仅扫描件才走这条路）。"""
    try:
        d = fitz.open(stream=contents, filetype="pdf")
        try:
            if len(d) == 0:
                return ""
            pix = d[0].get_pixmap(dpi=110)
            res, _ = ocr_engine(pix.tobytes("png"))
            return _ocr_result_to_text(res) if res else ""
        finally:
            d.close()
    except Exception as e:
        print(f"⚠️ 扫描件首页 OCR 查重预览失败: {e}")
        return ""


def _preview_for_dedup(contents: bytes) -> str:
    """上传查重用的正文预览：文本层 PDF 直接取前几页文本；扫描件用首页 OCR 文本兜底。"""
    preview = _preview_pdf_text(contents)
    if len((preview or "").strip()) < 200:
        ocr_preview = _ocr_preview_text(contents)
        if ocr_preview.strip():
            return ocr_preview[:CONFIG["dedup_preview_chars"]]
    return preview


# 版本号智能提示
def _build_version_hint(existing_name: str, new_name: str) -> str:
    """基于文件名中的 vN 版本号，生成智能建议（避免误匹配 conv2 等词）"""
    old_ver = re.search(r'(?<![A-Za-z])[vV](\d+)', existing_name)
    new_ver = re.search(r'(?<![A-Za-z])[vV](\d+)', new_name)
    if not (old_ver and new_ver):
        return ""
    ov, nv = int(old_ver.group(1)), int(new_ver.group(1))
    if ov > nv:
        return f"库中已有较新版本 v{ov}，当前 v{nv} 较旧，建议保留 v{ov}"
    if ov < nv:
        return f"当前 v{nv} 比库中 v{ov} 更新，建议覆盖旧版"
    return f"两版版本号相同（v{ov}），建议对比后决定"


def _dup_score(preview: str, old_preview: str, existing_name: str, new_name: str):
    """判断新上传文件与库中某篇是否构成重复/同源；命中返回综合相似度(0~100)，否则 None。

    - 同一论文的不同版本（同 arXiv 编号，或去掉 vN 后文件名主体相同）：按同源标识直接判重，
      不看文本相似度（扫描版、换排版也能拦住）；相似度仅作参考信息返回；
    - 普通文献（文件名看不出关系）：字面相似度达到 dedup_threshold（默认 75%）
      或语义相似度（embedding 余弦）达到 dedup_embed_threshold（默认 85%）即判重；
    - 扫描件无文本层：上传时用首页 OCR 文本参与语义比对，避免改名后漏判。
    """
    same = is_same_paper(existing_name, new_name)
    text_sim = 0.0
    if (preview or "").strip() and (old_preview or "").strip():
        text_sim = round(difflib.SequenceMatcher(None, preview, old_preview).ratio() * 100, 1)
    sem_sim = 0.0
    if (preview or "").strip() and (old_preview or "").strip():
        sem_sim = _semantic_sim_pct(preview, old_preview)
    sim = max(text_sim, sem_sim)
    if same:
        return sim
    if text_sim >= CONFIG["dedup_threshold"] or sem_sim >= CONFIG["dedup_embed_threshold"]:
        return sim
    return None


def _dup_desc(existing_name: str, sim: float, same: bool) -> str:
    """生成重复提示中的描述短语，区分「同源直接判重」与「内容高度相似」。"""
    if same:
        return f"《{existing_name}》为同一论文的不同版本（按 arXiv 编号/文件名主体直接判重）"
    return f"《{existing_name}》内容高度相似（综合相似度 {sim:.1f}%，含字面与语义比对）"


def _find_duplicate(preview: str, filename: str, items):
    """从 [(name, preview)] 中找最合适的重复/同源文献。

    同源多篇命中时（如库中同时有 v1_img 与 v7），优先推荐版本号最大的那篇，
    返回 (existing_name, similarity, version_hint) 或 None。
    """
    hits = []
    for name, old_preview in items or []:
        if name == filename:
            continue
        sim = _dup_score(preview, old_preview or "", name, filename)
        if sim is not None:
            hits.append((name, sim))
    if not hits:
        return None
    same_hits = [h for h in hits if is_same_paper(h[0], filename)]
    pool = same_hits or hits

    def _ver(n: str) -> int:
        m = re.search(r"(?<![A-Za-z])[vV](\d+)", n or "")
        return int(m.group(1)) if m else -1

    name, sim = max(pool, key=lambda x: (_ver(x[0]), x[1]))
    return name, sim, _build_version_hint(name, filename)


# ==========================================
# 模块一：PDF 解析与入库
# ==========================================
# RapidOCR 输出是"碎片框"（往往一词一框），且偶发把模型特殊标记识别成文字。
# 这里按坐标重排：先判定单栏/双栏，再按行聚类、行内按 x 排序，拼回正常段落行。
_OCR_SPECIAL_TOKEN_RE = re.compile(
    r"<(?:\s*/?\s*(?:eos|bos|sos|pad|ped|unk|sep|cls|mask|s|unk)\s*)>",
    re.IGNORECASE,
)


def _clean_ocr_fragment(text: str) -> str:
    t = _OCR_SPECIAL_TOKEN_RE.sub(" ", str(text or ""))
    t = re.sub(r"[\x00-\x1f\x7f]", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    if not t:
        return ""
    if len(t) <= 1 and not re.search(r"[\u4e00-\u9fffA-Za-z0-9]", t):
        return ""
    return t


def _ocr_items_to_boxes(result) -> list:
    boxes = []
    for item in result or []:
        try:
            quad, text = item[0], item[1]
            score = float(item[2]) if len(item) > 2 and item[2] is not None else 1.0
        except Exception:
            continue
        txt = _clean_ocr_fragment(text)
        if not txt or score < 0.25:
            continue
        try:
            xs = [float(p[0]) for p in quad]
            ys = [float(p[1]) for p in quad]
        except Exception:
            continue
        x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
        boxes.append({
            "text": txt, "x0": x0, "x1": x1, "y0": y0, "y1": y1,
            "cx": (x0 + x1) / 2.0, "cy": (y0 + y1) / 2.0,
            "h": max(1.0, y1 - y0), "w": max(1.0, x1 - x0),
        })
    return boxes


def _join_ocr_line(boxes: list) -> str:
    boxes = sorted(boxes, key=lambda b: (b["x0"], b["y0"]))
    out = ""
    for b in boxes:
        t = b["text"]
        if not out:
            out = t
            continue
        prev = out[-1]
        nxt = t[0]
        # 英文/数字之间补空格；中文与标点直接相接
        need_space = prev.isascii() and prev.isalnum() and nxt.isascii() and nxt.isalnum()
        out += (" " if need_space else "") + t
    out = re.sub(r"\s+", " ", out).strip()
    out = re.sub(r"\s+([,.;:!?%)\]}])", r"\1", out)
    return out


# 章节标题/常见标题词：命中时作为段落边界，不与上下行合并
# 小节号后必须跟大写标题词，避免把 "3.5 days." / "0.4 seconds." 这类续行误判为标题
_OCR_HEADING_RE = re.compile(
    r"^(?:[1-9]\d?(?:\.\d{1,2})+\s*[A-Z]"
    r"|[1-9]\d?\s+[A-Z][a-z]"
    r"|\d+\.\s+[A-Z]"
    r"|(?:Abstract|Introduction|Background|Conclusion|References|Acknowledg(?:e)?ments?|Appendix)\b)"
)
# 题注、列表项、公式编号等行首：同样不合并
_OCR_NON_BODY_RE = re.compile(r"^(?:[-•*·]|\(?\d+\)|\[\d+\]|(?:Figure|Fig\.|Table)\s*\d)")


def _fix_ocr_text(text: str) -> str:
    """OCR 后处理：修复常见粘连/误识别，不改动识别引擎。"""
    t = re.sub(r"\s+", " ", str(text or "")).strip()
    if not t:
        return ""
    # 数字与全大写缩写粘连：8NVIDIA -> 8 NVIDIA（不影响 3D/5G 这类单字母）
    t = re.sub(r"(?<=\d)(?=[A-Z]{2,})", " ", t)
    # 小节号与标题粘连：5.2Hardware -> 5.2 Hardware；7Conclusion -> 7 Conclusion；标题内驼峰式粘连拆分
    if re.match(r"^[1-9]\d?(?:\.\d{1,2})+(?=[A-Za-z])", t):
        t = re.sub(r"^([1-9]\d?(?:\.\d{1,2})+)(?=[A-Za-z])", r"\1 ", t)
        t = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", t)
    else:
        t = re.sub(r"^([1-9]\d?)(?=[A-Z][a-z])", r"\1 ", t)
    # 常见 GPU 型号误识别：Pi0o / P1OO -> P100
    t = re.sub(r"\bP[i1l][0oO][0oO]\b", "P100", t)
    # 标点后缺空格：models,(described -> models, (described
    t = re.sub(r",(?=[A-Za-z(])", ", ", t)
    return re.sub(r"\s+", " ", t).strip()


_OCR_STOPWORDS = {
    "a", "an", "the", "of", "to", "in", "is", "are", "was", "were", "we", "our", "that",
    "this", "for", "with", "on", "by", "as", "at", "from", "and", "or", "be", "it", "not",
}


def _looks_like_table_row(text: str) -> bool:
    """表格行/表头：不能与相邻行合并，否则整张表会被压成一行。"""
    t = (text or "").strip()
    toks = t.split()
    if len(toks) < 2 or t.endswith((".", "?", "!", ";", ":")):
        return False
    num_re = re.compile(r"(?:\([A-Za-z]\))?[-+]?\d+(?:[.,]\d+)*[KkMm%]?")
    num = sum(1 for x in toks if num_re.fullmatch(x))
    # 1) 大量数字列（如 Table 3 的数值行）
    if len(toks) >= 3 and num >= 3 and num / len(toks) >= 0.35:
        return True
    # 2) 行尾是数值/评分，且带引用编号、年份或数字占比高（如 Table 4 的结果行）
    if num >= 1 and num_re.fullmatch(toks[-1]) and (
        re.search(r"\[\d+\]|\(\d{4}\)", t) or num / len(toks) >= 0.25
    ):
        return True
    # 3) 短表头：无停用词且含数字/编号（如 Parser Training WSJ23F1）
    low = [re.sub(r"[^a-z]", "", x.lower()) for x in toks]
    if (
        len(toks) <= 6
        and len(t) <= 60
        and not any(w in _OCR_STOPWORDS for w in low)
        and any(re.search(r"\d", x) for x in toks)
    ):
        return True
    return False


def _should_merge_ocr_line(prev: dict, pt: str, nt: str, col_right: float, col_w: float) -> bool:
    if not pt or not nt:
        return False
    if _OCR_HEADING_RE.match(pt) or _OCR_HEADING_RE.match(nt):
        return False
    if _OCR_NON_BODY_RE.match(nt):
        return False
    if pt[-1] in ".?!。！？:;":
        return False
    # 纯数字/表格行不参与合并
    if re.fullmatch(r"[\d\s.,%+\-]+", pt):
        return False
    if _looks_like_table_row(pt) or _looks_like_table_row(nt):
        return False
    if pt.endswith("-") and len(pt) > 1 and pt[-2].isalpha():
        return True
    if len(pt) < 8:
        return False
    # 下一行以小写/数字/括号标点开头：明显是上一行的续行
    if nt[0].islower() or nt[0].isdigit() or nt[0] in ",;:)]}\"'（(“‘":
        return True
    # 下一行以大写开头：仅当上一行排满到栏右边界时才合并，避免吞并新段落
    return prev["x1"] >= col_right - 0.12 * col_w


def _merge_ocr_lines(lines: list) -> list:
    """把同一栏内被 OCR 切碎的续行合并成段落，减少断句和半截行。"""
    if not lines:
        return []
    col_left = min(l["x0"] for l in lines)
    col_right = max(l["x1"] for l in lines)
    col_w = max(1.0, col_right - col_left)
    merged = []
    for line in lines:
        if not merged:
            merged.append(dict(line))
            continue
        prev = merged[-1]
        pt, nt = prev["text"].strip(), line["text"].strip()
        if not nt:
            continue
        if _should_merge_ocr_line(prev, pt, nt, col_right, col_w):
            if pt.endswith("-") and len(pt) > 1 and pt[-2].isalpha() and nt[:1].islower():
                joined = pt[:-1] + nt
            else:
                joined = pt + " " + nt
            prev["text"] = _fix_ocr_text(joined)
            prev["x1"] = max(prev["x1"], line["x1"])
            prev["y1"] = max(prev["y1"], line["y1"])
            prev["cy"] = (prev["y0"] + prev["y1"]) / 2.0
        else:
            merged.append(dict(line))
    return merged


def _cluster_ocr_lines(boxes: list, merge: bool = True) -> list:
    if not boxes:
        return []
    hs = sorted(b["h"] for b in boxes)
    med_h = hs[len(hs) // 2]
    lines = []
    for b in sorted(boxes, key=lambda b: (b["cy"], b["x0"])):
        placed = False
        for line in lines:
            ly0, ly1 = line["y0"], line["y1"]
            lcy, lh = (ly0 + ly1) / 2.0, max(1.0, ly1 - ly0)
            overlap = min(ly1, b["y1"]) - max(ly0, b["y0"])
            if overlap > 0.45 * min(lh, b["h"]) or abs(b["cy"] - lcy) <= 0.45 * min(lh, b["h"], med_h) * 1.2:
                line["items"].append(b)
                line["x0"] = min(line["x0"], b["x0"])
                line["x1"] = max(line["x1"], b["x1"])
                line["y0"] = min(line["y0"], b["y0"])
                line["y1"] = max(line["y1"], b["y1"])
                placed = True
                break
        if not placed:
            lines.append({
                "items": [b], "x0": b["x0"], "x1": b["x1"],
                "y0": b["y0"], "y1": b["y1"],
            })
    for line in lines:
        line["text"] = _fix_ocr_text(_join_ocr_line(line["items"]))
        line["cy"] = (line["y0"] + line["y1"]) / 2.0
    lines.sort(key=lambda l: (l["y0"], l["x0"]))
    lines = [l for l in lines if l["text"]]
    return _merge_ocr_lines(lines) if merge else lines


def _ocr_result_to_text(result, merge: bool = True) -> str:
    """把 RapidOCR 的碎片结果按版面重排为正常文本行；失败时退回原始顺序。"""
    try:
        boxes = _ocr_items_to_boxes(result)
        if not boxes:
            return ""
        page_min_x = min(b["x0"] for b in boxes)
        page_max_x = max(b["x1"] for b in boxes)
        page_w = max(1.0, page_max_x - page_min_x)
        mid_x = (page_min_x + page_max_x) / 2.0

        left = [b for b in boxes if b["cx"] < mid_x]
        right = [b for b in boxes if b["cx"] >= mid_x]
        crossing = [b for b in boxes if b["x0"] < mid_x < b["x1"]]
        # 判定双栏：左右都有足量内容、极少有框横跨中线
        two_col = (
            len(left) >= max(3, int(len(boxes) * 0.12))
            and len(right) >= max(3, int(len(boxes) * 0.12))
            and len(crossing) <= max(2, int(len(boxes) * 0.08))
        )

        if not two_col:
            lines = _cluster_ocr_lines(boxes, merge=merge)
            return "\n".join(l["text"] for l in lines)

        full_boxes = [b for b in boxes if b["x0"] < mid_x - 2 and b["x1"] > mid_x + 2]
        full_ids = {id(b) for b in full_boxes}
        left_boxes = [b for b in boxes if id(b) not in full_ids and b["cx"] < mid_x]
        right_boxes = [b for b in boxes if id(b) not in full_ids and b["cx"] >= mid_x]
        full_lines = _cluster_ocr_lines(full_boxes, merge=merge)
        left_lines = _cluster_ocr_lines(left_boxes, merge=merge)
        right_lines = _cluster_ocr_lines(right_boxes, merge=merge)

        out = []
        li = ri = 0
        for fl in sorted(full_lines, key=lambda l: l["y0"]):
            # 输出位于该通栏行上方的左右栏行（左栏读完再右栏）
            while li < len(left_lines) and left_lines[li]["cy"] < fl["y0"]:
                out.append(left_lines[li]["text"]); li += 1
            while ri < len(right_lines) and right_lines[ri]["cy"] < fl["y0"]:
                out.append(right_lines[ri]["text"]); ri += 1
            out.append(fl["text"])
        out.extend(l["text"] for l in left_lines[li:])
        out.extend(l["text"] for l in right_lines[ri:])
        return "\n".join(t for t in out if t)
    except Exception as e:
        print(f"⚠️ OCR 版面重排失败，改用原始顺序: {e}")
        return "\n".join(str(line[1]) for line in (result or []) if len(line) > 1 and line[1])


def _large_heading_lines(page) -> List[str]:
    """抽取页面中明显大于正文的标题行（用于定位参考文献/附录起始页，避免误取目录页或正文提及）。"""
    out: List[str] = []
    try:
        d = page.get_text("dict")
        for b in d.get("blocks", []) or []:
            for ln in b.get("lines", []) or []:
                spans = ln.get("spans", []) or []
                txt = "".join(str(sp.get("text", "")) for sp in spans).strip()
                if not txt or len(txt) > 80:
                    continue
                sz = max((float(sp.get("size") or 0) for sp in spans), default=0.0)
                if sz >= float(CONFIG.get("heading_min_size", 13.5)):
                    out.append(txt)
    except Exception:
        pass
    return out


def _ocr_raw_lines(result) -> list:
    """RapidOCR 结果 → 未合并的原始文本行（含像素坐标），用于扫描件表格/公式原页裁剪定位。"""
    try:
        boxes = _ocr_items_to_boxes(result)
        if not boxes:
            return []
        return _cluster_ocr_lines(boxes, merge=False)
    except Exception:
        return []


def _norm_crop(x0: float, y0: float, x1: float, y1: float, W: float, H: float) -> list:
    """把像素裁剪框归一化为 [x0,y0,x1,y1]（0~1，相对整页），与渲染 DPI 无关。"""
    return [
        round(max(0.0, min(1.0, x0 / W)), 4),
        round(max(0.0, min(1.0, y0 / H)), 4),
        round(max(0.0, min(1.0, x1 / W)), 4),
        round(max(0.0, min(1.0, y1 / H)), 4),
    ]


def _formula_crop_box(line: dict, W: float, H: float) -> list:
    x0, x1 = line["x0"] - 0.012 * W, line["x1"] + 0.012 * W
    y0, y1 = line["y0"] - 0.008 * H, line["y1"] + 0.012 * H
    return _norm_crop(x0, y0, x1, y1, W, H)


def _table_crop_box(cap_line: dict, lines: list, W: float, H: float) -> list:
    """扫描件表格：从题注行向下按行间距聚类出「题注+表体」区域（行距突然变大/遇到下一题注即停）。"""
    inc = [cap_line]
    cap_y0 = float(cap_line["y0"])
    last_y1 = float(cap_line["y1"])
    gap_max = 0.026 * H
    later = [x for x in lines if x is not cap_line and x["y0"] > cap_y0 - 0.004 * H]
    for l in sorted(later, key=lambda x: x["y0"]):
        t = str(l.get("text") or "").strip()
        if is_table_caption_line(t) or is_figure_caption_line(t):
            if l["y0"] > last_y1 + 0.004 * H:
                break
        if float(l["y0"]) - last_y1 > gap_max:
            break
        inc.append(l)
        last_y1 = max(last_y1, float(l["y1"]))
    x0 = min(float(l["x0"]) for l in inc)
    x1 = max(float(l["x1"]) for l in inc)
    y1 = last_y1
    if len(inc) <= 1 or (y1 - cap_y0) < 0.04 * H:
        # 没扫到表体：向下扩一块，至少把题注下方区域带出来
        y1 = min(H, float(cap_line["y1"]) + 0.30 * H)
    return _norm_crop(x0 - 0.012 * W, cap_y0 - 0.008 * H, x1 + 0.012 * W, y1 + 0.010 * H, W, H)


def _attach_scanned_crops(structure: dict, scan_info: dict, tables: list) -> dict:
    """扫描件：给表格补「题注+原页裁剪」条目、给公式挂原页裁剪框（OCR 文本不可靠，不再转 LaTeX）。"""
    for pg, info in (scan_info or {}).items():
        pg = int(pg)
        lines = info.get("lines") or []
        W, H = float(info.get("w") or 0), float(info.get("h") or 0)
        if not lines or W <= 0 or H <= 0:
            continue
        # 1) 表格：该页有题注但未抽到结构化表格 → 追加扫描件条目
        caps = [c for c in (structure.get("table_captions") or []) if int(c.get("page") or 0) == pg]
        if caps and not any(int(t.get("page") or 0) == pg and not t.get("scanned") for t in tables):
            cap_lines = [l for l in lines if is_table_caption_line(str(l.get("text") or ""))]
            for cap in caps:
                label = str(cap.get("label") or "")
                norm_lbl = re.sub(r"\s+", "", label.lower())[:40]
                best, best_r = None, 0.0
                for cl in cap_lines:
                    r = difflib.SequenceMatcher(
                        None, norm_lbl, re.sub(r"\s+", "", str(cl.get("text") or "").lower())[:40]
                    ).ratio()
                    if r > best_r:
                        best, best_r = cl, r
                if best is None or best_r < 0.5:
                    continue
                crop = _table_crop_box(best, lines, W, H)
                tables.append({
                    "page": pg, "rows": 0, "cols": 0, "scanned": True,
                    "label": label, "crop": crop,
                })
        # 2) 公式：按原文行框给结构里的公式挂裁剪框
        f_items = [f for f in (structure.get("formulas") or []) if int(f.get("page") or 0) == pg]
        if f_items:
            raw_f = [l for l in lines if is_formula_line(str(l.get("text") or ""))]
            used = set()
            for f in f_items:
                raw = re.sub(r"[^a-z0-9]", "", str(f.get("raw") or "").lower())
                best_i, best_r = -1, 0.0
                for i, l in enumerate(raw_f):
                    if i in used:
                        continue
                    cand = re.sub(r"[^a-z0-9]", "", str(l.get("text") or "").lower())
                    r = difflib.SequenceMatcher(None, raw, cand).ratio() if raw and cand else 0.0
                    if r > best_r:
                        best_i, best_r = i, r
                crop = None
                if best_i >= 0 and best_r >= 0.45:
                    used.add(best_i)
                    crop = _formula_crop_box(raw_f[best_i], W, H)
                elif raw_f:
                    crop = _formula_crop_box(raw_f[min(len(raw_f) - 1, len(used))], W, H)
                f.pop("latex", None)
                f["scanned"] = True
                if crop:
                    f["crop"] = crop
    return structure


def _parse_pdf_bytes(contents: bytes, filename: str, save_assets: bool = False):
    doc = fitz.open(stream=contents, filetype="pdf")
    text_splitter = RecursiveCharacterTextSplitter(
        chunk_size=CONFIG["chunk_size"],
        chunk_overlap=CONFIG["chunk_overlap"],
        length_function=len,
    )
    all_chunks, all_metadatas, all_ids, full_text = [], [], [], ""
    total_pages = len(doc)
    log_iv = CONFIG["parse_log_interval"]
    print(f"📖 解析 [{filename}] 共 {total_pages} 页...")
    scanner = StructureScanner()   # 细粒度结构信号：题注/公式/参考文献/附录/图片页
    tables: List[dict] = []
    scan_info: dict = {}           # 扫描件页：原始 OCR 行框（供表格/公式原页裁剪定位）

    for page_num, page in enumerate(doc, start=1):
        if (log_iv > 0 and page_num % log_iv == 0) or page_num == 1:
            print(f"⏳ 第 {page_num}/{total_pages} 页，{len(all_chunks)} 块")

        page_text = page.get_text()

        if not page_text.strip():
            print(f"📄 第 {page_num} 页为扫描件，启动 OCR...")
            pix = page.get_pixmap(dpi=CONFIG["ocr_dpi"])
            img_bytes = pix.tobytes("png")
            try:
                result, _ = ocr_engine(img_bytes)
                if result:
                    page_text = _ocr_result_to_text(result)
                    raw_lines = _ocr_raw_lines(result)
                    if raw_lines and pix.width > 0 and pix.height > 0:
                        scan_info[page_num] = {"lines": raw_lines, "w": pix.width, "h": pix.height}
            except Exception as e:
                print(f"⚠️ 本地 OCR 失败: {e}")

            if not page_text.strip():
                b64 = base64.b64encode(img_bytes).decode("utf-8")
                try:
                    resp = client.chat.completions.create(
                        model=CONFIG["llm_model"],
                        messages=[{"role": "user", "content": [
                            {"type": "text", "text": CONFIG["vision_ocr_prompt"]},
                            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
                        ]}],
                        temperature=CONFIG["llm_temperature"],
                        timeout=CONFIG["llm_timeout"] + 30,
                    )
                    page_text = resp.choices[0].message.content
                except Exception as e:
                    print(f"Vision OCR 失败: {e}")
                    page_text = CONFIG["fallback_ocr_failed"].format(page=page_num)

        if not page_text.strip():
            continue

        dot_count = page_text.count(CONFIG["toc_dot_char"])
        if (dot_count > CONFIG["toc_dot_threshold"]
                and len(page_text.split("\n")) > CONFIG["toc_line_threshold"]):
            print(f"⏭️ 第 {page_num} 页疑似目录，跳过")
            continue

        # ---- 结构化解析：文本行信号（图表题注/公式/参考文献/附录）----
        # 用 sort=True 的按版面顺序重建的行：原始 get_text() 会把分式/上下标拆散到行尾碎片，
        # 导致公式只剩半截（如 softmax(QKT 与分母 √dk 分家）
        try:
            try:
                scan_text = page.get_text("text", sort=True) or page_text
            except Exception:
                scan_text = page_text
            for ln in scan_text.splitlines():
                scanner.add_line(page_num, ln)
        except Exception:
            pass
        try:
            for hl in _large_heading_lines(page):
                scanner.add_heading_line(page_num, hl)
        except Exception:
            pass
        # 表格抽取：只在本页出现「Table N / 表 N」题注时才跑 find_tables。
        # find_tables 约 0.4~0.5s/页，539 页的书全书跑要 4 分钟；按题注页过滤后只需几秒。
        if len(tables) < int(CONFIG.get("structure_max_tables", 20)) and page_num in scanner.table_pages():
            try:
                finder = page.find_tables()
                for tb in (getattr(finder, "tables", None) or []):
                    rows = tb.extract() or []
                    if len(rows) < 2:
                        continue
                    ncols = max((len(r or []) for r in rows), default=0)
                    if ncols < 2:
                        continue
                    preview = [
                        [str(c if c is not None else "").replace("\n", " ").strip()[:40] for c in (row or [])[:6]]
                        for row in rows[:4]
                    ]
                    tables.append({"page": page_num, "rows": len(rows), "cols": ncols, "preview": preview})
                    if len(tables) >= int(CONFIG.get("structure_max_tables", 20)):
                        break
            except Exception:
                pass

        # 把页标签注入 full_text（供前端 [Page X] 跳转与 TOC 定位）
        page_label = format_page_label(page_num)
        full_text += f"{page_label}：{page_text}\n"
        chunks = text_splitter.split_text(page_text)
        for i, chunk in enumerate(chunks):
            all_chunks.append(f"{page_label}：{chunk}")
            all_metadatas.append({"page": page_num, "source": filename})
            all_ids.append(format_chunk_id(filename, page_num, i))

    print(f"✅ [{filename}] 解析完成，{len(all_chunks)} 块")
    structure = scanner.result()
    _attach_scanned_crops(structure, scan_info, tables)
    structure["tables"] = tables
    if save_assets:
        asset_pages = set(int(x) for x in (structure.get("figure_pages") or []))
        asset_pages |= set(int(t.get("page", 0)) for t in tables if t.get("page"))
        if any(f.get("crop") for f in (structure.get("formulas") or [])):
            asset_pages |= set(int(x) for x in (structure.get("formula_pages") or []))
        _render_page_assets(doc, filename, sorted(asset_pages))
    try:
        doc.close()
    except Exception:
        pass
    return all_chunks, all_metadatas, all_ids, full_text, structure


def extract_title_and_refs(text: str) -> dict:
    text = re.sub(r'《第 \d+ 页》：', '', text)
    head = text[:CONFIG["meta_head_chars"]]
    ref_start = re.search(CONFIG["references_section_pattern"], text)
    if ref_start:
        ref_text = text[ref_start.start():ref_start.start() + CONFIG["meta_ref_chars"]]
    else:
        ref_text = text[-CONFIG["meta_ref_chars"]:]

    rmin, rmax = CONFIG["meta_refs_min"], CONFIG["meta_refs_max"]
    prompt = f"""你是学术文献解析器。根据下面的论文开头与参考文献片段，返回严格 JSON：
{{"paper_title": "完整标题", "authors": ["作者姓名，保留原文拼写，按出现顺序，最多10个"], "affiliations": ["作者机构，保留原文，最多8个"], "abstract": "用中文概括摘要，120字以内", "refs": ["作者 (年份) 标题核心词", "..."]}}
affiliations 必须把开头出现的所有不同机构都列出（含只出现一次的机构，如 University of Toronto），按原文顺序去重，不要只挑出现次数多的机构。
refs 提取 {rmin}-{rmax} 篇核心参考文献，格式如 "Vaswani (2017) Attention"。无法确定的字段返回空字符串或空数组。
只输出 JSON，无任何解释。

论文开头：
{head}

参考文献片段：
{ref_text}"""

    def _str_list(v, cap: int) -> List[str]:
        if not isinstance(v, list):
            return []
        out: List[str] = []
        for x in v:
            if isinstance(x, (str, int, float)):
                s = str(x).strip()
                if s:
                    out.append(s[:120])
            if len(out) >= cap:
                break
        return out

    try:
        res = call_llm(prompt, is_json=True)
        data = json.loads(res.choices[0].message.content)
        title = data.get("paper_title") or ""
        abstract = data.get("abstract") or ""
        return {
            "paper_title": title.strip() if isinstance(title, str) else "",
            "authors": _str_list(data.get("authors"), 10),
            "affiliations": _str_list(data.get("affiliations"), 8),
            "abstract": abstract.strip()[:600] if isinstance(abstract, str) else "",
            "refs": _str_list(data.get("refs"), 20),
        }
    except Exception:
        return {"paper_title": "", "authors": [], "affiliations": [], "abstract": "", "refs": []}


def _meta_fields(meta: dict) -> dict:
    """注册表里保存的精简文献元信息（供前端文献信息卡展示）。"""
    return {
        "title": str(meta.get("paper_title") or "").strip(),
        "authors": list(meta.get("authors") or []),
        "affiliations": list(meta.get("affiliations") or []),
        "abstract": str(meta.get("abstract") or "").strip(),
        "refs": list(meta.get("refs") or [])[:20],
    }


_FORMULA_LATEX_PROMPT = """你是学术论文排版助手。下面是从论文 PDF 文本层提取的候选公式行（可能夹带 OCR/提取噪声，也可能有些其实不是公式）。
请把每条尽量转换成标准 LaTeX 数学表达式，规则：
1. 只输出 JSON：{"items":[{"i":1,"latex":"..."}]}，i 与输入编号一致；
2. 不要加 $ 或 \\begin{equation} 等包裹；
3. 下标/上标用 _ 和 ^，乘以用 \\cdot，希腊字母用 \\alpha 等，分式用 \\frac，根号用 \\sqrt，矩阵/多行可省略；
4. 文本层提取会把公式打散：分母/根号/指数常掉到行尾或断成数字连写，必须按数学含义还原成标准结构，例如：
   - "Attention(Q, K, V ) = softmax(QKT )V √dk" → "Attention(Q,K,V)=\\mathrm{softmax}\\left(\\frac{QK^T}{\\sqrt{d_k}}\\right)V"（行尾的 √dk 是分母，不是乘数）
   - "PE(pos,2i) = sin(pos/100002i/dmodel)" → "PE_{(pos,2i)}=\\sin\\left(\\frac{pos}{10000^{2i/d_{model}}}\\right)"
   - "lrate = d−0.5model · min(step_num−0.5, step_num · warmup_steps−1.5)" → "\\mathrm{lrate}=d_{\\mathrm{model}}^{-0.5}\\cdot\\min\\left(\\mathrm{step\\_num}^{-0.5},\\mathrm{step\\_num}\\cdot\\mathrm{warmup\\_steps}^{-1.5}\\right)"
5. 多字母名字要作为一个整体：变量下标用 _{...}（d_{ff}、P_{drop}、W_i^Q），英文单词/带下划线的名字（step_num、warmup_steps）用 \\mathrm{...} 或 \\text{...} 包裹，避免被逐字母斜体或把下划线误当下标；
6. 每条 LaTeX 命令与紧随其后的字母之间要有分隔（如 \\Omega T 不能写成 \\OmegaT），保证 KaTeX 能渲染；
7. 一个符号上不能叠加两个上标：撇号（prime）后不能再直接接 ^，要写成 {h'}_m^{...} 或 h_m'；幂次用 \\{...\\} 包裹；
8. 如果某行明显是正文叙述/无法完整还原，latex 返回空字符串 "";
9. 只输出 JSON，不要解释。

候选行：
{lines}"""


# KaTeX 可识别的常见命令（用于修正模型把命令与后续字母粘连，如 \OmegaT → \Omega T）
_KNOWN_TEX_CMDS = set("""
alpha beta gamma delta epsilon varepsilon zeta eta theta vartheta iota kappa lambda mu nu xi pi varpi rho varrho
sigma varsigma tau upsilon phi varphi chi psi omega Gamma Delta Theta Lambda Xi Pi Sigma Upsilon Phi Psi Omega
frac dfrac tfrac sqrt sum prod int oint lim limsup liminf min max arg sin cos tan cot sec arcsin arccos arctan
sinh cosh tanh exp log ln lg det dim ker gcd deg hom sup inf Pr
cdot times div pm mp ast star circ bullet oplus otimes cap cup setminus
leq geq neq approx sim simeq cong equiv propto ll gg prec succ subset supset subseteq supseteq in notin ni
rightarrow leftarrow leftrightarrow Rightarrow Leftarrow Leftrightarrow mapsto to gets
infty partial nabla prime emptyset varnothing forall exists neg land lor
hat widehat bar overline underline vec dot ddot tilde widetilde check breve acute grave
mathrm mathbf mathit mathcal mathbb mathfrak mathsf mathtt mathnormal text textrm textbf textit
operatorname left right big Big bigg Bigg middle
quad qquad hspace vspace
ldots cdots vdots ddots dots
begin end aligned align array cases matrix pmatrix bmatrix Bmatrix vmatrix Vmatrix
binom dbinom tbinom over atop choose
overbrace underbrace overrightarrow overleftarrow xrightarrow xleftarrow
displaystyle textstyle scriptstyle scriptscriptstyle limits nolimits
langle rangle lfloor rfloor lceil rceil vert Vert mid nmid backslash
coprod bigcup bigcap iint iiint
ell hbar bmod pmod mod boxed color colorbox phantom hphantom vphantom
""".split())


def _fix_tex_commands(t: str) -> str:
    """修正 \OmegaT 这类“已知命令 + 紧贴字母”粘连：拆成 \Omega T，避免 KaTeX 报未定义命令。"""
    def rep(m):
        name = m.group(1)
        if name in _KNOWN_TEX_CMDS:
            return m.group(0)
        for cut in range(len(name) - 1, 1, -1):
            if name[:cut] in _KNOWN_TEX_CMDS:
                return "\\" + name[:cut] + " " + name[cut:]
        return m.group(0)
    return re.sub(r"\\([A-Za-z]+)", rep, t)


def _balance_parens(tex: str) -> str:
    """补齐模型偶发丢失的右括号（如 Attention(... 缺结尾 )），圆括号/方括号分开配平。"""
    t = str(tex or "")
    for op, cl in (("(", ")"), ("[", "]")):
        n = t.count(op) - t.count(cl)
        if 0 < n <= 3:
            t = t + cl * n
    return t


def _latex_sanity(tex: str) -> bool:
    """轻量 LaTeX 合法性检查（对应 KaTeX 的硬报错来源）：括号配平 + 不出现未定义命令。"""
    t = str(tex or "")
    if not t.strip():
        return False
    for op, cl in (("{", "}"), ("(", ")"), ("[", "]")):
        depth = 0
        for ch in t:
            if ch == op:
                depth += 1
            elif ch == cl:
                depth -= 1
                if depth < 0:
                    return False
        if depth != 0:
            return False
    if re.search(r"\\\\(?=[A-Za-z])", t):   # 双反斜杠粘命令（模型多转义成 \\mathrm{...}）会让命令失效
        return False
    if re.search(r"\^(?:\\[A-Za-z]+|\{[^{}]*\}|[^\s{}\\])\s*\^", t):   # 同一基上叠两个上标，KaTeX 直接报错
        return False
    if re.search(r"'[^\s']*\^", t):                      # 撇号已是上标，后面不能再接 ^
        return False
    for m in re.finditer(r"\\([A-Za-z]+)", t):
        if m.group(1) not in _KNOWN_TEX_CMDS:
            return False
    return True


def _clean_latex(tex: str) -> str:
    t = str(tex or "").strip()
    if t.startswith("$$") and t.endswith("$$") and len(t) > 4:
        t = t[2:-2].strip()
    elif t.startswith("$") and t.endswith("$") and len(t) > 2:
        t = t[1:-1].strip()
    if t.startswith("\\[") and t.endswith("\\]"):
        t = t[2:-2].strip()
    # 去掉模型偶发的尾部多余反斜杠（如 \right\} 后面多一个 \），否则 KaTeX 报错整条变红
    while t.endswith("\\"):
        t = t[:-1].rstrip()
    # 模型偶发把公式用单/双引号包起来（如 ''=E[x]+1''），去掉外层引号
    if len(t) > 4 and t[0] == "'" and t[-1] == "'":
        t = t.strip("'").strip()
    if len(t) > 4 and t[0] == "`" and t[-1] == "`":
        t = t.strip("`").strip()
    # 模型 JSON 里漏转义反斜杠产生的控制字符（\x0c 实为 \f、\x08 实为 \b、tab 实为 \t）
    t = t.replace("\x0c", "\\f").replace("\x08", "\\b").replace("\t", "\\t")
    # 只修正“双反斜杠粘着命令名”的情况（\\mathrm → \mathrm）；矩阵/分段函数里的换行 \\ 必须保留
    t = re.sub(r"\\\\(?=[A-Za-z])", r"\\", t)
    t = _fix_tex_commands(t[:300])
    t = _balance_parens(t)
    return t[:300]


def _latex_alnum(text: str) -> str:
    t = re.sub(r"\\[a-zA-Z]+", " ", str(text or ""))
    return re.sub(r"[^a-z0-9]+", "", t.lower())


def _latex_matches_raw(raw: str, tex: str) -> bool:
    """校验模型返回的 LaTeX 是否确实对应这条原文行（防止批量返回的编号错位）。"""
    a = re.sub(r"[^a-z0-9]+", "", str(raw or "").lower())
    b = _latex_alnum(tex)
    if not a or not b:
        return False
    return difflib.SequenceMatcher(None, a, b).ratio() >= 0.5


def _parse_latex_items(content: str) -> dict:
    chunks = []
    try:
        chunks = [json.loads(content)]
    except Exception:
        for ln in content.splitlines():
            ln = ln.strip().strip(",")
            if not ln:
                continue
            try:
                chunks.append(json.loads(ln))
            except Exception:
                pass
    mapping = {}
    for ch in chunks:
        items = ch.get("items") if isinstance(ch, dict) else None
        if items is None and isinstance(ch, dict) and "i" in ch:
            items = [ch]
        for it in (items or []):
            if not isinstance(it, dict):
                continue
            try:
                idx = int(it.get("i"))
            except (ValueError, TypeError):
                continue
            tex = _clean_latex(it.get("latex") or "")
            if tex:
                mapping[idx] = tex
    if not mapping:
        for m in re.finditer(r'\{\s*"i"\s*:\s*(\d+)\s*,\s*"latex"\s*:\s*"((?:\\.|[^"\\])*)"\s*\}', content):
            try:
                tex = _clean_latex(json.loads('"' + m.group(2) + '"'))
            except Exception:
                tex = _clean_latex(m.group(2))
            if tex:
                mapping.setdefault(int(m.group(1)), tex)
    return mapping


def _convert_formulas_to_latex(formulas):
    """调用 LLM 把候选公式行转成 LaTeX（分批 + 对齐校验，失败/错位时保留原文 raw）。
    扫描件公式（带 scanned/crop）：OCR 文本不可靠，不转 LaTeX，保留原页裁剪框由前端直接看图。"""
    items = [dict(x) for x in (formulas or []) if isinstance(x, dict) and str(x.get("raw", "")).strip()]
    if not items:
        return []
    todo = [x for x in items if not x.get("scanned") and not x.get("crop")]
    if not todo:
        return items
    todo = todo[: max(1, int(CONFIG.get("structure_max_formulas", 200)))]
    # 已有 latex 的条目跳过（支持重复调用 / 二次补转）
    todo = [x for x in todo if not x.get("latex")]
    batch_size = 6
    for start in range(0, len(todo), batch_size):
        batch = todo[start:start + batch_size]
        lines = "\n".join(f"{i + 1}. {str(it.get('raw', ''))[:160]}" for i, it in enumerate(batch))
        try:
            prompt = _FORMULA_LATEX_PROMPT.replace("{lines}", lines)
            res = call_llm(prompt, is_json=True)
            mapping = _parse_latex_items(str(res.choices[0].message.content or ""))
        except Exception as e:
            print(f"⚠️ 公式 LaTeX 转换失败（保留原文行）: {e}")
            continue
        for i, it in enumerate(batch):
            tex = _clean_latex(mapping.get(i + 1) or "")
            if not tex:
                continue
            if _latex_matches_raw(it.get("raw", ""), tex) and _latex_sanity(tex):
                it["latex"] = tex
            else:
                print(f"⚠️ 公式对齐/合法性校验未通过，丢弃错位 LaTeX: {str(it.get('raw'))[:40]!r} -> {tex[:50]!r}")
    # 二次补转：批量中未通过对齐校验/被模型跳过/批次超时的条目，逐条单独请求。
    # 单条请求不存在编号错位风险，拿到非空 LaTeX 即可直接采用（修 \hat/\argmax/\frac 等命令
    # 被字数比对误杀的情况）。
    for it in todo:
        if it.get("latex"):
            continue
        raw = str(it.get("raw", ""))[:160]
        if not raw.strip():
            continue
        try:
            prompt = _FORMULA_LATEX_PROMPT.replace("{lines}", f"1. {raw}")
            res = call_llm(prompt, is_json=True)
            mp = _parse_latex_items(str(res.choices[0].message.content or ""))
            tex = _clean_latex(mp.get(1) or "")
            if tex and _latex_sanity(tex):
                it["latex"] = tex
        except Exception as e:  # noqa: BLE001
            print(f"⚠️ 单条公式补转失败（保留原文行）: {raw[:40]!r} {e}")
            continue
    return items   # 保留全部公式条目（含未转写/扫描件裁剪），只替换成功转写的 latex


def process_meta_task(filename: str, full_text: str, formulas=None):
    if filename not in _load_registry():
        print(f"⏭️ [{filename}] 已不在库中，跳过后台元信息任务")
        return
    print(f"⏳ 后台提取 [{filename}] 元数据...")
    meta = extract_title_and_refs(full_text)
    # LLM 抽取期间文献可能已被删除/覆盖：写向量块前再确认一次，避免留下孤儿参考文献块
    if filename not in _load_registry():
        print(f"⏭️ [{filename}] 已不在库中，放弃写入后台结果")
        return
    real_refs = meta["refs"]
    ref_id = f"{filename}{CONFIG['references_block_id_suffix']}"
    empty_doc = CONFIG["fallback_no_refs_found"]
    try:
        collection.add(
            documents=["-".join(real_refs) if real_refs else empty_doc],
            metadatas=[{
                "page": CONFIG["reference_page_sentinel"],
                "source": filename,
                "type": CONFIG["references_meta_type"],
                CONFIG["references_meta_refs_key"]: json.dumps(real_refs),
                CONFIG["references_meta_title_key"]: meta["paper_title"],
            }],
            ids=[ref_id],
        )
        print(f"✅ [{filename}] 参考文献 {len(real_refs)} 条")
    except Exception as e:
        print(f"❌ 后台写入失败: {e}")
    # 把标题/作者/机构/摘要/参考文献列表写入登记表，供 /doc_pages 返回给前端展示
    try:
        fields = _meta_fields(meta)
        fields["refs_count"] = len(real_refs)
        registry = _load_registry()
        if filename in registry:
            registry[filename]["meta"] = fields
            st = registry[filename].get("structure") or {}
            if formulas:
                conv = _convert_formulas_to_latex(formulas)
                st["formulas"] = conv
                if conv:
                    st["formula_count"] = sum(1 for x in conv if x.get("latex")) or len(conv)
            if st.get("references_start_page") and not st.get("reference_entries"):
                _fill_reference_entries(st, _pages_map_from_collection(filename))
            registry[filename]["structure"] = st
            _save_registry(registry)
    except Exception as e:
        print(f"❌ 元信息写入登记表失败: {e}")


def _ingest_pdf(contents: bytes, filename: str, background_tasks: BackgroundTasks):
    all_chunks, all_metadatas, all_ids, full_text, structure = _parse_pdf_bytes(contents, filename, save_assets=True)
    # 表格坐标重建：只对结构里已识别的表格页，按词坐标重建“列对齐”的 markdown 表（失败不影响入库）
    try:
        from tablegrid import extract_pdf_grids
        tbls = structure.get("tables") or []
        tpages = [int(t.get("page") or 0) for t in tbls if int(t.get("page") or 0) > 0]
        if tpages:
            grids = extract_pdf_grids(contents, tpages)
            for t in tbls:
                g = grids.get(int(t.get("page") or 0))
                if g:
                    t["grid"] = g
            print(f"🧮 [{filename}] 表格坐标重建：{sum(1 for t in tbls if t.get('grid'))}/{len(tbls)} 张")
    except Exception as e:  # noqa: BLE001
        print(f"⚠️ [{filename}] 表格坐标重建失败（回退原文）：{e}")
    # 参考文献逐条抽取：直接用 PDF 原文按页文本（不走带 overlap 的向量块，避免条目粘连/污染）
    try:
        if not structure.get("reference_entries") and int(structure.get("references_start_page") or 0) > 0:
            _start = int(structure["references_start_page"])
            _apx = int(structure.get("appendix_start_page") or 0)
            _end = (_apx - 1) if _apx > _start else 0
            _rmap = _pdf_ref_pages_map(contents, _start, _end)
            if _rmap:
                _fill_reference_entries(structure, _rmap)
                print(f"📚 [{filename}] 参考文献条目 {len(structure.get('reference_entries') or [])} 条（PDF 原文抽取）")
    except Exception as e:  # noqa: BLE001
        print(f"⚠️ [{filename}] 参考文献条目抽取失败（回退后台任务）: {e}")

    toc = _extract_pdf_toc(contents)
    if not toc:
        # 扫描件/无书签 PDF：用 OCR 文本按编号与章节名推断一~三级标题树
        try:
            toc = infer_toc_from_pages(_pages_map_from_full_text(full_text))
            if toc:
                print(f"🧭 [{filename}] 无书签，已由正文推断标题树 {len(toc)} 条")
        except Exception as e:
            print(f"⚠️ 推断标题树失败: {e}")

    if all_chunks:
        print("🧹 清理旧数据...")
        try:
            collection.delete(where={"source": filename})
        except Exception:
            pass
        batch_size = CONFIG["ingest_batch_size"]
        for i in range(0, len(all_chunks), batch_size):
            collection.add(
                documents=all_chunks[i:i + batch_size],
                metadatas=all_metadatas[i:i + batch_size],
                ids=all_ids[i:i + batch_size],
            )

    background_tasks.add_task(process_meta_task, filename, full_text, structure.get("formulas") or [])

    registry = _load_registry()
    registry[filename] = {
        "preview": full_text[:CONFIG["dedup_preview_chars"]],
        "chunks": len(all_chunks),
        "upload_time": datetime.now().isoformat(),
        "toc": toc,
        "meta": {},          # 后台任务写入：标题 / 作者 / 机构 / 摘要
        "structure": structure,  # 表格 / 图表题注 / 公式页 / 参考文献页 / 附录页
    }
    _save_registry(registry)
    return all_chunks, full_text, toc


# ==========================================
# 文件接口
# ==========================================
@app.post("/upload")
def upload_pdf(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    force: bool = Form(False),
):
    """单文件上传（保留原有行为，前端循环调用可处理批量）"""
    try:
        contents = file.file.read()

        if not force:
            preview = _preview_for_dedup(contents)
            registry = _load_registry()
            hit = _find_duplicate(
                preview, file.filename,
                [(n, info.get("preview", "")) for n, info in registry.items()],
            )
            if hit:
                existing_name, sim, vhint = hit
                same = is_same_paper(existing_name, file.filename)
                return {
                    "status": "duplicate",
                    "similarity": sim,
                    "same_source": same,
                    "existing": existing_name,
                    "version_hint": vhint,
                    "message": f"检测到与{_dup_desc(existing_name, sim, same)}，是否覆盖？",
                }

        if force:
            # 确认覆盖旧版：同源旧版本一并移除，避免库中同时残留两版
            registry = _load_registry()
            for old in [n for n in list(registry.keys()) if n != file.filename and is_same_paper(n, file.filename)]:
                _delete_doc_entry(old)

        all_chunks, full_text, toc = _ingest_pdf(contents, file.filename, background_tasks)
        html_text = wrap_citation_anchors(full_text)
        return {
            "status": "success",
            "message": f"成功解析 {len(all_chunks)} 个文本块！(参考文献后台提取中)",
            "text": html_text,
            "toc": toc,
        }
    except Exception as e:
        print(f"❌ 上传失败: {e}")
        return {"status": "error", "message": str(e)}


@app.post("/upload_batch")
def upload_pdf_batch(
    background_tasks: BackgroundTasks,
    files: List[UploadFile] = File(...),
    force: bool = Form(False),
):
    """
    批量上传 PDF（支持 1~N 篇）
    - 批内去重：与本批已入库文件比对
    - 库内去重：与 registry 已有文献比对
    - 返回汇总结果（success 结果里包含完整 text，供前端直接阅读）
    """
    results = []
    uploaded_in_batch: List[tuple] = []

    for file in files:
        try:
            contents = file.file.read()

            duplicate_found = False
            if not force:
                preview = _preview_for_dedup(contents)

                # 1) 与已有库比对（同源直接判重；普通文献按字面/语义相似度阈值；同源多篇优先推荐最新版）
                registry = _load_registry()
                hit = _find_duplicate(
                    preview, file.filename,
                    [(n, info.get("preview", "")) for n, info in registry.items()],
                )
                scope = "库中"
                # 2) 与本批已入库比对
                if not hit:
                    hit = _find_duplicate(preview, file.filename, uploaded_in_batch)
                    scope = "本批"
                if hit:
                    existing_name, sim, vhint = hit
                    same = is_same_paper(existing_name, file.filename)
                    results.append({
                        "filename": file.filename,
                        "status": "duplicate",
                        "similarity": sim,
                        "same_source": same,
                        "existing": existing_name,
                        "version_hint": vhint,
                        "message": f"与{scope}{_dup_desc(existing_name, sim, same)}",
                    })
                    duplicate_found = True

            if duplicate_found:
                continue

            if force:
                # 确认覆盖旧版：同源旧版本一并移除，避免库中同时残留两版
                registry = _load_registry()
                for old in [n for n in list(registry.keys()) if n != file.filename and is_same_paper(n, file.filename)]:
                    _delete_doc_entry(old)

            all_chunks, full_text, toc = _ingest_pdf(contents, file.filename, background_tasks)
            uploaded_in_batch.append((file.filename, full_text[:CONFIG["dedup_preview_chars"]]))
            results.append({
                "filename": file.filename,
                "status": "success",
                "chunks": len(all_chunks),
                "toc": toc,
                "text": wrap_citation_anchors(full_text),
            })
        except Exception as e:
            results.append({
                "filename": file.filename,
                "status": "error",
                "message": str(e),
            })

    success_count = sum(1 for r in results if r["status"] == "success")
    duplicate_count = sum(1 for r in results if r["status"] == "duplicate")
    error_count = sum(1 for r in results if r["status"] == "error")

    return {
        # 全为重复时返回 duplicate（供前端弹窗确认），只有确实全部报错才是 all_failed
        "status": "success" if success_count > 0 else ("duplicate" if duplicate_count > 0 else "all_failed"),
        "total": len(files),
        "success_count": success_count,
        "duplicate_count": duplicate_count,
        "error_count": error_count,
        "results": results,
    }


@app.post("/list_docs")
def list_docs():
    registry = _load_registry()
    docs = [
        {"name": name, "chunks": info.get("chunks", 0),
         "upload_time": info.get("upload_time", ""), "toc": info.get("toc", [])}
        for name, info in registry.items()
    ]
    docs.sort(key=lambda x: x.get("upload_time", ""), reverse=True)
    return {"status": "success", "docs": docs}


@app.post("/delete_doc")
async def delete_doc(filename: str = Form(...)):
    try:
        _delete_doc_entry(filename)
        return {"status": "success", "message": f"已删除 {filename}"}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@app.post("/rename_doc")
def rename_doc(old: str = Form(...), new: str = Form(...)):
    """重命名文献（CRUD 的 Update）：同步更新向量块 source、登记表、图表预览图与翻译缓存目录。"""
    old_name = (old or "").strip()
    new_name = (new or "").strip()
    if not old_name or not new_name:
        return {"status": "error", "message": "缺少文件名"}
    if any(ch in new_name for ch in "/\\:"):
        return {"status": "error", "message": "文件名不能包含路径分隔符"}
    if not new_name.lower().endswith(".pdf"):
        new_name += ".pdf"
    if new_name == old_name:
        return {"status": "success", "name": new_name}
    registry = _load_registry()
    if old_name not in registry:
        return {"status": "error", "message": "文献不存在"}
    if new_name in registry:
        return {"status": "error", "message": "已存在同名文献"}
    try:
        res = collection.get(where={"source": old_name})
        ids = res.get("ids") or []
        metas = res.get("metadatas") or []
        if ids:
            new_metas = []
            for m in metas:
                m = dict(m or {})
                m["source"] = new_name
                new_metas.append(m)
            collection.update(ids=ids, metadatas=new_metas)
    except Exception as e:
        return {"status": "error", "message": f"更新向量库失败: {e}"}
    # 迁移图表预览图目录
    try:
        od, nd = _asset_dir(old_name), _asset_dir(new_name)
        if os.path.isdir(od):
            if os.path.isdir(nd):
                shutil.rmtree(nd, ignore_errors=True)
            os.replace(od, nd)
    except Exception as e:
        print(f"⚠️ 迁移预览图失败: {e}")
    # 迁移翻译缓存目录（缓存按 sha1(doc)[:16] 分目录）
    try:
        cbase = os.path.join(os.path.dirname(CONFIG["doc_registry_path"]), "translate_cache")
        oc = os.path.join(cbase, hashlib.sha1(old_name.encode("utf-8")).hexdigest()[:16])
        nc = os.path.join(cbase, hashlib.sha1(new_name.encode("utf-8")).hexdigest()[:16])
        if os.path.isdir(oc):
            if os.path.isdir(nc):
                shutil.rmtree(nc, ignore_errors=True)
            os.replace(oc, nc)
    except Exception as e:
        print(f"⚠️ 迁移翻译缓存失败: {e}")
    entry = registry.pop(old_name)
    registry[new_name] = entry
    _save_registry(registry)
    return {"status": "success", "old": old_name, "new": new_name, "message": f"已重命名为 {new_name}"}


@app.get("/doc_asset")
def doc_asset(doc: str, page: int, x0: float = 0.0, y0: float = 0.0, x1: float = 0.0, y1: float = 0.0):
    """返回某篇文献某页的渲染图（图表/表格预览）；带 x0,y0,x1,y1（0~1 归一化）时返回原页裁剪图。"""
    path = os.path.join(_asset_dir(doc), f"p{int(page)}.png")
    if not os.path.isfile(path):
        return Response(status_code=404, content=b"")
    if x1 > x0 and y1 > y0:
        try:
            from PIL import Image
            with Image.open(path) as im:
                w, h = im.size
                box = (
                    int(max(0.0, min(1.0, x0)) * w),
                    int(max(0.0, min(1.0, y0)) * h),
                    int(max(0.0, min(1.0, x1)) * w),
                    int(max(0.0, min(1.0, y1)) * h),
                )
                if box[2] - box[0] >= 8 and box[3] - box[1] >= 8:
                    crop = im.crop(box)
                    buf = io.BytesIO()
                    crop.save(buf, format="PNG")
                    return Response(
                        content=buf.getvalue(),
                        media_type="image/png",
                        headers={"Cache-Control": "public, max-age=3600"},
                    )
        except Exception as e:
            print(f"⚠️ 原页裁剪失败，返回整页图: {e}")
    return FileResponse(path, media_type="image/png", headers={"Cache-Control": "public, max-age=3600"})


@app.post("/parse_only")
def parse_only(file: UploadFile = File(...)):
    try:
        contents = file.file.read()
        _, _, _, full_text, _ = _parse_pdf_bytes(contents, file.filename)
        return {"status": "success", "text": wrap_citation_anchors(full_text)}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@app.post("/doc_analyze")
def doc_analyze(doc: str = Form(...)):
    """对库中已有文献补跑结构化元信息解析（标题/作者/机构/摘要 + 参考文献），结果写回登记表。"""
    try:
        res = collection.get(where={"source": doc})
        docs = res.get("documents") or []
        metas = res.get("metadatas") or []
        ref_type = CONFIG["references_meta_type"]
        ref_page = CONFIG["reference_page_sentinel"]
        parts: List[str] = []
        total = 0
        for text, m in zip(docs, metas):
            m = m or {}
            if m.get("type") == ref_type or str(m.get("page")) == str(ref_page):
                continue
            s = str(text or "")
            parts.append(s)
            total += len(s)
            if total >= CONFIG.get("meta_head_chars", 3000) * 8:
                break
        full_text = "\n".join(parts)
        if not full_text.strip():
            return {"status": "error", "message": "该文献暂无可解析文本（可能为扫描件 OCR 失败）"}
        meta = extract_title_and_refs(full_text)
        fields = _meta_fields(meta)
        fields["refs_count"] = len(meta.get("refs") or [])

        # 从 Chroma 全量文本重建页面级结构信号（公式片段等），并做 LaTeX 转换
        formula_struct = {}
        pages_map = {}
        try:
            res_all = collection.get(where={"source": doc})
            for t, m in zip(res_all.get("documents") or [], res_all.get("metadatas") or []):
                m = m or {}
                if m.get("type") == ref_type or str(m.get("page")) == str(ref_page):
                    continue
                try:
                    pg = int(float(m.get("page")))
                except (ValueError, TypeError):
                    continue
                cleaned = re.sub(r"^《第 \d+ 页》[：:]?\s*", "", str(t or ""))
                pages_map.setdefault(pg, []).append(cleaned)
            formula_struct = text_structure_from_pages(pages_map)
        except Exception as e:
            print(f"⚠️ 重建结构信号失败: {e}")

        registry = _load_registry()
        if doc in registry:
            registry[doc]["meta"] = fields
            prev = registry[doc].get("structure") or {}
            if formula_struct:
                forms = formula_struct.get("formulas") or []
                prev_forms = prev.get("formulas") or []
                scanned_forms = [x for x in prev_forms if isinstance(x, dict) and (x.get("scanned") or x.get("crop"))]
                if scanned_forms:
                    # 扫描件公式已用「原页裁剪图」呈现：不用 OCR 文本重建，避免覆盖裁剪框/写入不可靠 LaTeX
                    prev["formulas"] = prev_forms
                elif forms:
                    conv = _convert_formulas_to_latex(forms)
                    prev["formulas"] = conv
                    prev["formula_count"] = sum(1 for x in conv if x.get("latex")) or len(conv)
                if formula_struct.get("formula_pages"):
                    prev["formula_pages"] = sorted(set(prev.get("formula_pages") or []) | set(formula_struct["formula_pages"]))
                if formula_struct.get("references_start_page") and not prev.get("references_start_page"):
                    prev["references_start_page"] = formula_struct["references_start_page"]
                if formula_struct.get("appendix_start_page") and not prev.get("appendix_start_page"):
                    prev["appendix_start_page"] = formula_struct["appendix_start_page"]
                registry[doc]["structure"] = prev
            start_ref = int(prev.get("references_start_page") or (formula_struct or {}).get("references_start_page") or 0)
            if start_ref > 0:
                prev["references_start_page"] = start_ref
                if not prev.get("reference_entries"):
                    _fill_reference_entries(prev, pages_map)
                registry[doc]["structure"] = prev
            ents_n = len(prev.get("reference_entries") or [])
            if ents_n:
                # 参考文献条数以逐条抽取结果为准，不用 LLM 摘要列表（最多 20 条）冒充总数
                fields["refs_count"] = ents_n
                registry[doc]["meta"] = fields
            if not (registry[doc].get("toc") or []) and pages_map:
                try:
                    toc_inf = infer_toc_from_pages(pages_map)
                    if toc_inf:
                        registry[doc]["toc"] = toc_inf
                except Exception as e:
                    print(f"⚠️ 推断标题树失败: {e}")
            _save_registry(registry)
        return {"status": "success", "meta": fields}
    except Exception as e:
        return {"status": "error", "message": f"解析失败: {e}"}


# ==========================================
# 模块二：RAG 问答
# ==========================================
class ChatRequest(BaseModel):
    message: str
    doc_filter: str = ""
    doc_filters: List[str] = []


@app.post("/chat")
async def chat_endpoint(req: ChatRequest):
    try:
        target_docs: List[str] = req.doc_filters or (
            [req.doc_filter] if req.doc_filter else []
        )

        search_queries = [req.message]
        if re.search('[\u4e00-\u9fa5]', req.message):
            try:
                trans_prompt = CONFIG["trans_expand_prompt_template"].format(
                    n=CONFIG["trans_keywords_count"], message=req.message
                )
                ans_text = call_llm(trans_prompt).choices[0].message.content
                for line in ans_text.split('\n'):
                    if "翻译：" in line:
                        search_queries.append(line.replace("翻译：", "").strip())
                    elif "关键词：" in line:
                        search_queries.append(line.replace("关键词：", "").strip())
            except Exception as e:
                print("翻译扩展失败:", e)

        query_kwargs = {"query_texts": search_queries, "n_results": CONFIG["rag_top_k"]}
        if len(target_docs) == 1:
            query_kwargs["where"] = {"source": target_docs[0]}
        elif len(target_docs) > 1:
            query_kwargs["where"] = {"source": {"$in": target_docs}}
        results = collection.query(**query_kwargs)

        context = ""
        top_page = None
        if results and results['documents'] and results['documents'][0]:
            seen_docs = set()
            for i, doc in enumerate(results['documents'][0]):
                meta = results['metadatas'][0][i]
                page = meta.get('page')
                if is_reference_page(page) or is_reference_type(meta):
                    continue
                if doc in seen_docs:
                    continue
                seen_docs.add(doc)
                source = meta.get('source', CONFIG["fallback_unknown_source"])
                context += format_rag_context(source, page, doc) + "\n\n"
                if top_page is None:
                    top_page = page

        if target_docs:
            try:
                min_len = CONFIG["rag_min_token_len"]
                token_pattern = rf'[a-zA-Z]{{{min_len},}}|\d+\.\d+|β\d?|α\d?|γ\d?'
                dynamic_tokens = re.findall(token_pattern, req.message)
                if dynamic_tokens:
                    token_max = CONFIG["rag_tokens_max"]
                    dynamic_tokens = list(set([t.lower() for t in dynamic_tokens]))[:token_max]
                    hard_match_docs = []
                    where_clause = (
                        {"source": target_docs[0]} if len(target_docs) == 1
                        else {"source": {"$in": target_docs}}
                    )
                    for token in dynamic_tokens:
                        if len(token) < min_len and token.isalpha():
                            continue
                        match_res = collection.get(
                            where=where_clause,
                            where_document={"$contains": token},
                            limit=CONFIG["rag_sparse_top_k"],
                        )
                        if match_res and match_res['documents']:
                            for d, m in zip(match_res['documents'], match_res['metadatas']):
                                if not is_reference_type(m) and d not in context and d not in hard_match_docs:
                                    hard_match_docs.append(
                                        format_rag_context(
                                            m.get('source', CONFIG["fallback_unknown_source"]),
                                            m.get('page'), d, sparse=True,
                                        )
                                    )
                                    if top_page is None:
                                        top_page = m.get('page')
                    if hard_match_docs:
                        print(f"✅ 稀疏检索命中 {len(hard_match_docs)} 块")
                        context = "\n\n".join(hard_match_docs[:CONFIG["rag_sparse_top_k"]]) + "\n\n" + context
            except Exception as e:
                print("稀疏检索失败:", e)

        multi_hint = ""
        if len(target_docs) > 1:
            multi_hint = (
                f"\n【多文献对比模式】用户同时选中了 {len(target_docs)} 篇文献：{', '.join(target_docs)}。\n"
                "🚨【强制格式要求】：在回答对比类问题时，必须分条作答，并明确指出该信息属于哪一篇文献。\n"
                "格式示例：\n"
                "1. 在《文献A》中，使用了... [Page 3]\n"
                "2. 在《文献B》中，使用了... [Page 5]\n"
                "你必须尽可能同时给出两篇文献各自的页码锚点。"
            )

        ctx_example = format_rag_context("xxx.pdf", "12", "正文内容...")
        page_example = format_page_marker("X")
        system_prompt = f"""你是 PaperPilot 科研助手。你的任务是阅读学术文献并回答用户问题。
{multi_hint}
【格式硬性要求（最高优先级）】：
1. 所有回答必须在句末附带来源物理页码，格式严格为：`{page_example}`（X 为纯数字）。
2. 🚨【多文献页码规则】：如果是多文献对比模式，请使用类似 "《文献名A》指出... [Page X]，《文献名B》指出... [Page Y]" 的格式，分别给出各篇文献的页码。
3. 🚨【页码来源铁律】：系统的真实页码已以如下格式标注在参考内容开头：`{ctx_example}`。正文中出现的所有其它纯数字（页眉、页脚、印刷数字）统统是干扰项！
4. 🚨【禁止跨页合并】：你必须严格核对「提取出的答案」是否真的出现在该「[Page X]」对应的文本块中。如果答案由多个块拼凑而成，请选择最核心答案所在的块并标注对应的页码。若实在无法确定确切页码，请直接回答"未在文献中找到相关数据"，严禁推测页码。
5. 🚨【页码输出限制】：无论参考内容中有多少个页码，你**最多只能输出 2 个最核心的 `[Page X]`**。绝对禁止像报菜名一样罗列多个页码！如果回答中实在找不到答案，直接说"未在文献中找到"，不要附带任何页码。

【内容最高指令】：
1. 只基于参考内容回答，严禁使用通用世界知识。
2. 若问题与科研完全无关，回答："抱歉，我是科研助手，只能回答与学术文献相关的问题。"（🚨不要附页码）
3. 若参考内容确实未提及，回答"未在文献中找到相关数据。"（🚨不要附页码）
4. 若用户问"这篇文献讲了什么"，提炼核心贡献并附页码。
5. 🚨 无论用户使用何种语言，统一用中文（简体）输出，学术专有名词可保留英文。

【参考内容】：
{context if context else CONFIG["fallback_no_context"]}
"""
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": req.message},
        ]

        def generate():
            full_text = ""
            try:
                response = call_llm_stream(messages)
                for chunk in response:
                    if chunk.choices[0].delta.content:
                        text = chunk.choices[0].delta.content
                        full_text += text
                        yield f"data: {text}\n\n"

                if top_page is not None and CONFIG["page_marker_probe"] not in full_text:
                    refusal_keywords = CONFIG["rag_refusal_keywords"]
                    if not any(kw in full_text for kw in refusal_keywords):
                        yield f"data: {format_page_marker(top_page)}\n\n"
            except Exception as e:
                yield f"data: [Error] 网络失败: {str(e)}\n\n"

        return StreamingResponse(
            generate(), 
            media_type="text/event-stream",
            headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache"}
        )
    except Exception as e:
        return {"error": str(e)}


class CompareReq(BaseModel):
    doc_names: List[str]
    aspect: str = ""


@app.post("/compare")
async def compare_docs(req: CompareReq):
    aspect = req.aspect.strip() or CONFIG["compare_default_aspect"]
    if len(req.doc_names) < CONFIG["compare_min_docs"]:
        return {"error": f"至少选择 {CONFIG['compare_min_docs']} 篇文献"}
    if len(req.doc_names) > CONFIG["compare_max_docs"]:
        return {"error": f"单次最多对比 {CONFIG['compare_max_docs']} 篇"}

    contexts = []
    per_doc = CONFIG["compare_per_doc_chunks"]
    for doc in req.doc_names:
        try:
            res = collection.query(query_texts=[aspect], n_results=per_doc, where={"source": doc})
            chunks = []
            if res and res.get("documents") and res["documents"][0]:
                for d, m in zip(res["documents"][0], res["metadatas"][0]):
                    if is_reference_type(m):
                        continue
                    chunks.append(f"[{doc} | Page {m.get('page')}] {d}")
            if chunks:
                contexts.append(f"=== 文献《{doc}》===\n" + "\n\n".join(chunks))
        except Exception as e:
            print(f"对比检索 {doc} 失败: {e}")

    if not contexts:
        return {"error": "未从所选文献中检索到相关内容"}

    prompt = f"""你是学术对比专家。请基于以下真实文献片段，对 {', '.join(req.doc_names)} 进行结构化对比。

要求：
1. 使用 Markdown 表格对比核心维度（架构 / 贡献 / 参数 / 数据集 / 指标）。
2. 指出论文之间的承袭与差异关系。
3. 每处结论必须标注页码或来源文件名。
4. 中文输出，专有名词保留英文。

【文献片段】：
{chr(10).join(contexts)}"""

    try:
        res = call_llm(prompt)
        return {"compare": res.choices[0].message.content, "docs": req.doc_names}
    except Exception as e:
        return {"error": str(e)}


# ==========================================
# 模块一：去重与差异
# ==========================================
@app.post("/dedup")
async def check_dedup(
    text1: str = Form(...),
    text2: str = Form(...),
    name1: str = Form(""),
    name2: str = Form(""),
):
    try:
        cap = CONFIG["dedup_compare_chars"]
        matcher = difflib.SequenceMatcher(None, text1[:cap], text2[:cap])
        text_score = round(matcher.ratio() * 100, 1)
        sem_score = _semantic_sim_pct(text1[:cap], text2[:cap])
        similarity_score = max(text_score, sem_score)
        same_source = bool(name1 and name2 and is_same_paper(name1, name2))
        is_duplicate = (
            same_source
            or text_score >= CONFIG["dedup_threshold"]
            or sem_score >= CONFIG["dedup_embed_threshold"]
        )
        prompt_cap = CONFIG["dedup_prompt_chars"]

        same_note = (
            "注：两份文件名同源（同一论文的不同版本，已按 arXiv 编号/文件名主体直接判重）。\n"
            if same_source else ""
        )
        prompt = f"""你是学术查重引擎。系统底层算法已确定两段文本相似度为 {similarity_score}%。
{same_note}请对比这两段文本，指出具体细微差异，并给用户提出处理建议。
🚨 无论原文语言，必须严格使用中文（简体）输出，学术专有名词可保留英文。

返回严格 JSON：
{{"message": "一段话描述差异和建议"}}

文本1片段：
{text1[:prompt_cap]}

文本2片段：
{text2[:prompt_cap]}"""

        try:
            res = call_llm(prompt, is_json=True)
            data = json.loads(res.choices[0].message.content)
            message = data.get("message", "文本高度相似，建议保留最新版本。")
        except Exception as e:
            print("大模型分析差异失败:", e)
            message = "文本高度相似，建议检查引用的准确性和完整性。"

        return {"similarity": similarity_score, "is_duplicate": is_duplicate, "same_source": same_source, "message": message}
    except Exception as e:
        return {"similarity": 0, "is_duplicate": False, "same_source": False, "message": f"比对失败: {str(e)}"}


@app.post("/diff")
async def compare_diff(text_old: str = Form(...), text_new: str = Form(...)):
    try:
        cap = CONFIG["diff_prompt_chars"]
        n = CONFIG["diff_summary_sentences"]
        prompt = (
            f"你是一个学术审稿人。请用 {n} 句话总结【新版】相较于【旧版】的主要修订差异。\n"
            "无论原文是中文还是英文，必须严格使用简体中文输出（论文专有名词、数据集名、指标名可保留英文）。\n"
            f"旧版片段：\n{text_old[:cap]}\n\n新版片段：\n{text_new[:cap]}"
        )
        response = call_llm(prompt)
        return {"diff_summary": response.choices[0].message.content}
    except Exception as e:
        return {"error": f"大模型接口报错: {str(e)}"}


# ==========================================
# 模块三：翻译与重写
# ==========================================
class TextActionRequest(BaseModel):
    text: str
    action: str


@app.post("/text_action")
async def text_action(req: TextActionRequest):
    try:
        if req.action == "translate":
            prompt = f"【翻译规则】1.保持术语英文原文。2.公式、引用编号保留。3.保留换行。4.只输出纯中文译文。\n待翻译：\n{req.text}"
        elif req.action == "rewrite":
            prompt = f"【重写规则】1.用严谨学术英语重写。2.保持原意不捏造。3.去冗余。4.只输出纯英文。\n待重写：\n{req.text}"
        elif req.action == "academic_en":
            prompt = f"【学术中译英规则】1.使用地道严谨学术英语。2.术语采用国际通用表达。3.公式、引用编号保留。4.保持原意不增删。5.只输出纯英文译文。\n待翻译：\n{req.text}"
        else:
            return {"error": "未知操作"}

        response = call_llm(prompt)
        result = response.choices[0].message.content.replace("<text>", "").replace("</text>", "").strip()
        return {"result": result}
    except Exception as e:
        return {"error": str(e)}


# ==========================================
# 模块四：arXiv
# ==========================================
class ArxivReq(BaseModel):
    query: str = ""
    category: str = ""
    max_results: int = 10


def _looks_like_arxiv_category(s: str) -> bool:
    if not s or not isinstance(s, str):
        return False
    return bool(re.match(r'^[a-z\-]+(\.[A-Za-z]{2,})*$', s.strip()))


def _extract_github_url(text: str) -> str:
    if not text:
        return ""
    m = re.findall(r'https?://github\.com/[A-Za-z0-9_.\-]+/[A-Za-z0-9_.\-]+', text)
    return m[0].rstrip('.,;') if m else ""


def _load_mock_arxiv() -> list:
    path = CONFIG["mock_arxiv_path"]
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception as e:
        print(f"⚠️ 读取 mock 失败: {e}")
        return []


@retry(wait=wait_fixed(2), stop=stop_after_attempt(2))
def _fetch_arxiv_live(query: str, category: str, max_results: int, field: str = "all") -> list:
    is_all = (category or "").strip().lower() in {"all", "*"}
    if is_all:
        category = ""
    if _looks_like_arxiv_category(query) and not category:
        category = query
        query = ""
    parts = []
    if query:
        parts.append(f"{field}:{query}")
    if category:
        parts.append(f"cat:{category}")
    if parts:
        search_q = "+AND+".join(parts)
    elif is_all:
        # 全部分类 + 无关键词：按最新提交取全站论文
        search_q = "all:*"
    else:
        search_q = f"cat:{CONFIG['arxiv_default_category']}"

    url = (
        "http://export.arxiv.org/api/query"
        f"?search_query={search_q}&start=0&max_results={max_results}"
        f"&sortBy={CONFIG['arxiv_sort_by']}&sortOrder={CONFIG['arxiv_sort_order']}"
    )
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    }
    resp = requests.get(url, headers=headers, timeout=CONFIG["arxiv_timeout"])
    if resp.status_code != 200:
        raise Exception(f"arXiv HTTP {resp.status_code}")

    root = ET.fromstring(resp.content)
    ns = {"atom": "http://www.w3.org/2005/Atom",
          "arxiv": "http://arxiv.org/schemas/atom"}
    entries = root.findall("atom:entry", ns)

    results = []
    amax = CONFIG["arxiv_authors_max"]
    for entry in entries:
        title_el = entry.find("atom:title", ns)
        summary_el = entry.find("atom:summary", ns)
        published_el = entry.find("atom:published", ns)
        id_el = entry.find("atom:id", ns)
        comment_el = entry.find("arxiv:comment", ns)
        authors = [a.find("atom:name", ns).text for a in entry.findall("atom:author", ns)
                   if a.find("atom:name", ns) is not None]

        title = (title_el.text or "").strip().replace("\n", " ") if title_el is not None else ""
        summary = (summary_el.text or "").strip().replace("\n", " ") if summary_el is not None else ""
        published = (published_el.text or "")[:10] if published_el is not None else ""
        arxiv_url = (id_el.text or "").strip() if id_el is not None else ""
        comment = (comment_el.text or "").strip() if comment_el is not None else ""
        github_url = _extract_github_url(comment) or _extract_github_url(summary)

        authors_short = ", ".join(authors[:amax]) + (
            CONFIG["arxiv_authors_etc_suffix"] if len(authors) > amax else ""
        )
        results.append({
            "title": title, "authors": authors_short, "published": published,
            "summary": summary, "arxiv_url": arxiv_url,
            "github_url": github_url, "source": "arxiv_live",
        })
    return results


def _compute_local_relevance(paper_title: str, paper_summary: str) -> tuple:
    try:
        cap = CONFIG["relevance_summary_chars"]
        query_text = f"{paper_title} {paper_summary[:cap]}".strip()
        if not query_text or collection.count() == 0:
            return 0.0, ""
        results = collection.query(query_texts=[query_text], n_results=1)
        if (results and results.get("distances") and results["distances"][0]
                and results["distances"][0][0] is not None):
            dist = float(results["distances"][0][0])
            score = round(100.0 / (CONFIG["relevance_smoothing"] + max(dist, 0.0)), 1)
            top_source = ""
            if results.get("metadatas") and results["metadatas"][0]:
                top_source = results["metadatas"][0][0].get("source", "")
            return score, top_source
    except Exception as e:
        print(f"⚠️ 相关性计算失败: {e}")
    return 0.0, ""


def _generate_recommend_reason(paper: dict, local_score: float, top_source: str) -> str:
    reasons = []
    gh = paper.get("github_url", "")
    if gh:
        repo = gh.split("github.com/")[-1].strip("/")
        reasons.append(f"✅ 附带开源代码 {repo}，复现性强")
    if local_score >= CONFIG["relevance_high"]:
        reasons.append(f"🔥 与本地《{top_source}》高度相关（{local_score}分）")
    elif local_score >= CONFIG["relevance_medium"]:
        reasons.append(f"📎 与本地文献有一定关联（{local_score}分）")
    pub = paper.get("published", "")
    if pub and pub >= recent_cutoff_date():
        reasons.append("🆕 近期新作")
    if not reasons:
        reasons.append("📄 匹配检索关键词")
    return " · ".join(reasons)


@app.post("/arxiv_search")
async def arxiv_search(req: ArxivReq):
    query = (req.query or "").strip()
    category = (req.category or "").strip()
    if category.lower() in {"all", "*"}:
        category = "all"
    elif category and not _looks_like_arxiv_category(category):
        category = CONFIG["arxiv_default_category"]
    if not category:
        category = CONFIG["arxiv_default_category"]

    cap = CONFIG["arxiv_max_results_cap"]
    max_results = max(1, min(int(req.max_results or CONFIG["arxiv_max_results"]), cap))

    raw_results, offline = [], False
    try:
        raw_results = _fetch_arxiv_live(query, category, max_results)
        if not raw_results:
            raise Exception("空结果")
        print(f"✅ arXiv 实时 {len(raw_results)} 篇")
    except Exception as e:
        print(f"🌐 arXiv 失败，离线兜底: {e}")
        offline = True
        raw_results = _load_mock_arxiv()

    if not raw_results:
        return {"status": "error", "message": "arXiv 与本地 mock 均无数据", "data": []}

    enriched = []
    for p in raw_results:
        score, top_src = _compute_local_relevance(p.get("title", ""), p.get("summary", ""))
        p["local_relevance"] = score
        p["top_local_source"] = top_src
        p["recommend_reason"] = _generate_recommend_reason(p, score, top_src)
        enriched.append(p)

    enriched.sort(key=lambda x: (1 if x.get("github_url") else 0, x.get("local_relevance", 0)), reverse=True)
    return {"status": "success", "offline": offline, "count": len(enriched), "data": enriched}


class FeedbackReq(BaseModel):
    arxiv_url: str = ""
    title: str = ""
    action: str


def _load_feedback() -> dict:
    path = CONFIG["user_feedback_path"]
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_feedback(data: dict):
    try:
        with open(CONFIG["user_feedback_path"], "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"⚠️ 保存反馈失败: {e}")


@app.post("/arxiv_feedback")
async def arxiv_feedback(req: FeedbackReq):
    if req.action not in ("like", "dislike"):
        return {"error": "action 必须为 like 或 dislike"}
    key = (req.arxiv_url or req.title or "").strip()
    if not key:
        return {"error": "arxiv_url 与 title 不能同时为空"}
    data = _load_feedback()
    record = data.get(key, {"like": 0, "dislike": 0, "title": req.title})
    record[req.action] = int(record.get(req.action, 0)) + 1
    record["title"] = req.title or record.get("title", "")
    data[key] = record
    _save_feedback(data)
    return {"status": "success", "record": record}


@app.post("/arxiv_download")
def arxiv_download(background_tasks: BackgroundTasks, arxiv_url: str = Form(...)):
    try:
        arxiv_url = (arxiv_url or "").strip()
        if not arxiv_url or "arxiv.org" not in arxiv_url:
            return {"error": "无效的 arXiv 链接"}

        pdf_url = arxiv_url.replace("/abs/", "/pdf/").replace("http://", "https://")
        if not pdf_url.endswith(".pdf"):
            pdf_url += ".pdf"

        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "application/pdf,text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }

        resp = None
        for attempt in range(3):
            try:
                # ===== 部署兼容：去掉 verify=False，恢复默认 SSL 校验 =====
                resp = requests.get(pdf_url, headers=headers, timeout=90, stream=True)
                if resp.status_code == 200:
                    break
            except requests.exceptions.RequestException as e:
                print(f"下载尝试 {attempt+1} 失败: {e}")
                if attempt == 2:
                    return {"error": f"网络异常，下载失败: {str(e)}"}
                time.sleep(2)

        if not resp or resp.status_code != 200:
            return {"error": f"PDF 下载失败，HTTP {resp.status_code if resp else 'Timeout'}"}

        MAX_BYTES = CONFIG["pdf_max_bytes"]
        buf = bytearray()
        for chunk in resp.iter_content(chunk_size=8192):
            if not chunk:
                continue
            buf.extend(chunk)
            if len(buf) > MAX_BYTES:
                return {"error": f"PDF 超过 {MAX_BYTES // (1024*1024)}MB，已拒绝下载"}

        contents = bytes(buf)
        arxiv_id = arxiv_url.rstrip("/").split("/")[-1] or CONFIG["fallback_arxiv_id"]
        safe_id = re.sub(r'[^A-Za-z0-9._\-]', '_', arxiv_id)
        filename = f"{safe_id}.pdf"

        all_chunks, full_text, toc = _ingest_pdf(contents, filename, background_tasks)
        if not all_chunks:
            return {"error": "PDF 解析后无有效文本"}

        return {"status": "success", "filename": filename,
                "message": f"已下载并入库 {len(all_chunks)} 个文本块", "toc": toc}
    except Exception as e:
        print(f"❌ arXiv 下载失败: {e}")
        return {"error": f"下载入库失败: {str(e)}"}


# ==========================================
# 模块四（增强）：引用含金量 / 参考文献下钻 / arXiv 定期追踪
# ==========================================
_PERF_CTX_RE = re.compile(
    r"(?i)(see also|see\s*\[|for more details|for details|for an overview|for a review|"
    r"and references therein|such as\s*\[|e\.g\.,?\s*\[|many works|several works|"
    r"a number of works|respectively|详见|参见|更多见|如\s*\[)")
_SUBST_CTX_RE = re.compile(
    r"(?i)(propose|present|introduce|show|demonstrate|employ|adopt|use|use of|compare|"
    r"achieve|outperform|train|evaluate|improve|extend|design|develop|argue|investigate|"
    r"study|report|observe|explore|apply|built on|build on|follow|following|"
    r"提出|采用|使用|表明|证明|优于|改进|基于|对比)")


def _sentence_around(text: str, start: int, end: int, pad: int = 120) -> str:
    seg = text[max(0, start - pad): min(len(text), end + pad)]
    left = max(seg.rfind("。", 0, pad), seg.rfind(". ", 0, pad), seg.rfind("！", 0, pad), seg.rfind("？", 0, pad))
    if left >= 0:
        seg = seg[left + 1:]
    right_candidates = [p for p in (seg.find("。", pad), seg.find(". ", pad), seg.find("！", pad), seg.find("？", pad)) if p >= 0]
    if right_candidates:
        seg = seg[: min(right_candidates) + 1]
    return re.sub(r"\s+", " ", seg).strip()


def _ref_quality(doc: str) -> dict:
    """引用含金量：按正文引用上下文给每条参考文献打分，区分实质引用 / 弱引用 / 应付式引用。"""
    reg = _load_registry() or {}
    st = ((reg.get(doc) or {}).get("structure") or {})
    entries = st.get("reference_entries") or []
    if not entries:
        return {"doc": doc, "total": 0, "kept": 0, "dropped": 0, "items": [],
                "message": "该文献未抽取到逐条参考文献（可能为扫描件或参考文献页缺失）"}

    ctx_by_n: Dict[str, List[str]] = {}
    ay_ctx: Dict[tuple, List[str]] = {}   # 作者-年份制引用（如 Abdal et al. (2019)）的上下文
    try:
        got = collection.get(where={"source": doc}, include=["documents", "metadatas"])
        ref_start = int(st.get("references_start_page") or 0)
        for text, m in zip(got.get("documents") or [], got.get("metadatas") or []):
            m = m or {}
            if is_reference_type(m):
                continue
            t = str(text or "")
            pg_s = str(m.get("page") or "")
            pg = int(pg_s) if pg_s.isdigit() else 0
            # 作者-年份制：只在正文页（参考文献起始页之前）扫描括号里的年份，取年份前最近的大写姓氏作键
            if not (ref_start and pg >= ref_start):
                for pm in re.finditer(r"\(([^()]{0,140})\)", t):
                    inner = pm.group(1)
                    if not re.search(r"(?:19|20)\d{2}", inner):
                        continue
                    for ym in re.finditer(r"((?:19|20)\d{2})[a-z]?", inner):
                        pre = inner[max(0, ym.start() - 60): ym.start()]
                        names = re.findall(r"([A-Z][A-Za-z\-']{2,})", pre)
                        if not names:
                            win = t[max(0, pm.start() - 70): pm.start()]
                            names = re.findall(r"([A-Z][A-Za-z\-']{2,})", win)
                        if not names:
                            continue
                        sent = _sentence_around(t, pm.start(), pm.end())
                        ay_ctx.setdefault((names[-1].lower(), ym.group(1)), []).append(sent)
            for mm in re.finditer(r"\[([\d,，\s\-–]+)\]", t):
                raw = mm.group(1)
                nums = set()
                for part in re.split(r"[,，]", raw):
                    part = part.strip()
                    r = re.fullmatch(r"(\d+)\s*[-–]\s*(\d+)", part)
                    if r:
                        a, b = int(r.group(1)), int(r.group(2))
                        if 0 < a <= b <= a + 30:
                            nums.update(str(x) for x in range(a, b + 1))
                    elif part.isdigit():
                        nums.add(part)
                if not nums:
                    continue
                sent = _sentence_around(t, mm.start(), mm.end())
                for n in nums:
                    ctx_by_n.setdefault(n, []).append(sent)
    except Exception as e:
        print(f"引用上下文扫描失败: {e}")

    items = []
    for i, e in enumerate(entries):
        n = str(e.get("n") or (i + 1)).strip()
        text = re.sub(r"\s+", " ", str(e.get("text") or "")).strip()
        ctxs = ctx_by_n.get(n, [])
        if not ctxs:
            # 作者-年份制文献（如教材/综述）：用「第一作者姓 + 年份」回退匹配正文引用
            sm = re.match(r"^([A-Z][A-Za-z\-']+)", text)
            ym2 = re.search(r"\(((?:19|20)\d{2})[a-z]?\)", text)
            if sm and ym2:
                ctxs = ay_ctx.get((sm.group(1).lower(), ym2.group(1)), [])
        sub = perf = neutral = 0
        for c in ctxs:
            if _SUBST_CTX_RE.search(c) and not _PERF_CTX_RE.search(c):
                sub += 1
            elif _PERF_CTX_RE.search(c) or c.count("[") >= 2:
                perf += 1
            else:
                neutral += 1
        score = 0
        if ctxs:
            score += 35
        score += min(30, sub * 15)
        if re.search(r"(?:19|20)\d{2}", text):
            score += 10
        if re.search(r"(?i)(arxiv|doi|https?://|proceedings|conference|journal|press|ieee|acl|emnlp|neurips|icml|iclr|cvpr)", text):
            score += 10
        if len(text) >= 80:
            score += 10
        if perf and sub == 0:
            score -= 20
        score = max(0, min(100, int(score)))

        if not ctxs:
            grade, keep = "应付式（正文未引用）", False
            reason = "正文未检索到该条目的 [N] 引用：疑似只列在参考文献表/综述列举中"
        elif sub == 0 and perf >= 1:
            grade, keep = "应付式引用", False
            reason = f"仅出现在客套/列举语境（{perf} 处），无实质使用"
        elif sub >= 1:
            grade, keep = "实质引用", True
            reason = f"正文实质引用 {sub} 处（客套/列举 {perf} 处，中性提及 {neutral} 处），条目完整度 {'高' if score >= 70 else '中'}"
        else:
            grade, keep = ("弱引用", len(ctxs) >= 2 and score >= 45)
            reason = f"正文出现 {len(ctxs)} 处（中性提及 {neutral} 处），未见明确使用动词：按引用深度排在末位"
        items.append({
            "n": n, "text": text[:220], "page": int(e.get("page") or 0) if str(e.get("page") or "").isdigit() else e.get("page"),
            "in_text": len(ctxs), "substantive": sub, "perfunctory": perf,
            "score": score, "grade": grade, "keep": keep, "reason": reason,
            "contexts": [c[:120] for c in ctxs[:2]],
        })

    items.sort(key=lambda x: (-x["score"], int(x["n"]) if str(x["n"]).isdigit() else 9999))
    kept = sum(1 for x in items if x["keep"])
    return {"doc": doc, "total": len(items), "kept": kept, "dropped": len(items) - kept, "items": items}


class RefQualityReq(BaseModel):
    doc_filter: str = ""
    doc_filters: List[str] = []


@app.post("/ref_quality")
async def ref_quality(req: RefQualityReq):
    try:
        doc = (req.doc_filter or (req.doc_filters[0] if req.doc_filters else "")).strip()
        if not doc:
            return {"error": "缺少 doc"}
        return _ref_quality(doc)
    except Exception as e:
        return {"error": str(e)}


_VENUE_SEG_RE = re.compile(
    r"(?i)(arxiv|preprint|proceedings|conference|journal|press|workshop|symposium|"
    r"vol\.|pp\.|https?://|doi|ieee|acm|acl|emnlp|neurips|icml|iclr|cvpr|in\s+\w+)")
_AUTHOR_SEG_RE = re.compile(r"(?i)(\band\b|,.*,)|(?:\b[A-Z]\.){2,}")


def _guess_ref_title(text: str) -> str:
    """从参考文献条目里猜标题：跳过作者段（含 and/多逗号/缩写名）与出处段（arxiv/proceedings/年份）。"""
    t = re.sub(r"^\[\d+\]\s*", "", (text or "").strip())
    segs = [s.strip(" .") for s in re.split(r"\.\s+", t) if s.strip(" .")]
    cand = ""
    for idx, s in enumerate(segs):
        if len(s) < 8 or len(s) > 180:
            continue
        if _VENUE_SEG_RE.search(s) or _AUTHOR_SEG_RE.search(s):
            continue
        if re.search(r"(?:19|20)\d{2}\s*$", s):
            continue
        cand = s
        break
    if not cand:
        cand = segs[1] if len(segs) >= 2 else t
    cand = re.sub(r"(?i)\barxiv:.*$", "", cand).strip(" .")
    return cand[:140]


def _ref_key(text: str) -> tuple:
    """参考文献规范化键：优先用标题（跨文献可合并同一篇被引文献），否则用清洗后的条目文本。"""
    title = _guess_ref_title(text)
    norm = re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()
    if len(norm) >= 10:
        return "ref:" + norm[:90], title
    cleaned = re.sub(r"\s+", " ", clean_ref_name(text or "")).strip()
    return "ref:" + re.sub(r"[^a-z0-9]+", " ", cleaned.lower()).strip()[:80], cleaned[:90]


class RefDrillReq(BaseModel):
    doc: str = ""
    top_k: int = 4


@app.post("/ref_drill")
async def ref_drill(req: RefDrillReq):
    """参考文献下钻：按引用含金量取高价值条目 → arXiv 标题匹配 → 给出可下载入库的候选。"""
    doc = (req.doc or "").strip()
    if not doc:
        return {"error": "缺少 doc"}
    top_k = max(1, min(int(req.top_k or 4), 8))
    q = _ref_quality(doc)
    if not q.get("items"):
        return {"error": q.get("message") or "未抽取到参考文献"}
    picked = [it for it in q["items"] if it.get("keep")][:top_k]
    out = []
    for it in picked:
        title = _guess_ref_title(it.get("text") or "")
        matches = []
        err = ""
        try:
            matches = _fetch_arxiv_live(title, "all", 2, field="ti")
        except Exception as e:
            err = f"arXiv 检索失败：{e}"
        for m in matches:
            m["local_relevance"], m["top_local_source"] = _compute_local_relevance(m.get("title", ""), m.get("summary", ""))
            m["recommend_reason"] = _generate_recommend_reason(m, m["local_relevance"], m["top_local_source"])
        out.append({"ref": it, "query_title": title, "matches": matches[:2], "error": err})
    return {"doc": doc, "total": q.get("total", 0), "kept": q.get("kept", 0), "items": out}


_TRACK_STATE: Dict[str, Any] = {"last_refresh": 0.0, "items": [], "seen": [], "category": "", "error": ""}
_TRACK_LOCK = threading.Lock()


def _track_path() -> str:
    return CONFIG.get("arxiv_track_path") or os.path.join(BASE_DIR, "arxiv_track.json")


def _load_track() -> None:
    p = _track_path()
    if not os.path.exists(p):
        return
    try:
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            _TRACK_STATE.update({k: data.get(k, _TRACK_STATE.get(k)) for k in ("last_refresh", "items", "seen", "category", "error")})
    except Exception as e:
        print(f"读取 arXiv 追踪缓存失败: {e}")


def _save_track() -> None:
    try:
        with open(_track_path(), "w", encoding="utf-8") as f:
            json.dump(_TRACK_STATE, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"保存 arXiv 追踪缓存失败: {e}")


def _refresh_arxiv_track(force: bool = False) -> dict:
    """定期追踪：拉取默认分类最新论文，标注新论文 / 本地相关性 / GitHub 与推荐理由。"""
    with _TRACK_LOCK:
        now = time.time()
        interval = float(CONFIG.get("arxiv_track_interval_hours", 6)) * 3600
        last = float(_TRACK_STATE.get("last_refresh") or 0)
        if not force and last and now - last < interval and _TRACK_STATE.get("items"):
            return dict(_TRACK_STATE)
        cat = CONFIG["arxiv_default_category"]
        try:
            items = _fetch_arxiv_live("", cat, int(CONFIG.get("arxiv_track_max", 12)))
        except Exception as e:
            _TRACK_STATE["error"] = f"arXiv 刷新失败：{e}"
            return dict(_TRACK_STATE)
        seen = set(str(x) for x in (_TRACK_STATE.get("seen") or []))
        first_run = not seen
        new_cnt = 0
        for p in items:
            key = str(p.get("arxiv_url") or p.get("title") or "")
            p["is_new"] = first_run or key not in seen
            if p["is_new"]:
                new_cnt += 1
            p["local_relevance"], p["top_local_source"] = _compute_local_relevance(p.get("title", ""), p.get("summary", ""))
            p["recommend_reason"] = _generate_recommend_reason(p, p["local_relevance"], p["top_local_source"])
            p["first_seen"] = datetime.fromtimestamp(now).strftime("%Y-%m-%d %H:%M")
        items.sort(key=lambda x: (1 if x.get("github_url") else 0, x.get("local_relevance", 0)), reverse=True)
        keys = [str(p.get("arxiv_url") or p.get("title") or "") for p in items]
        _TRACK_STATE.update({
            "last_refresh": now,
            "items": items,
            "seen": sorted(seen | set(keys))[-500:],
            "category": cat,
            "error": "",
            "new_count": new_cnt,
        })
        _save_track()
        return dict(_TRACK_STATE)


@app.get("/arxiv_track")
async def arxiv_track_get():
    if not _TRACK_STATE.get("last_refresh"):
        _load_track()
    st = dict(_TRACK_STATE)
    return {
        "last_refresh": st.get("last_refresh") or 0,
        "last_refresh_text": datetime.fromtimestamp(st["last_refresh"]).strftime("%Y-%m-%d %H:%M")
        if st.get("last_refresh") else "",
        "interval_hours": CONFIG.get("arxiv_track_interval_hours", 6),
        "category": st.get("category") or CONFIG["arxiv_default_category"],
        "items": st.get("items") or [],
        "new_count": st.get("new_count", 0),
        "error": st.get("error") or "",
    }


@app.post("/arxiv_track")
async def arxiv_track_refresh():
    try:
        st = await asyncio.to_thread(_refresh_arxiv_track, True)
        return {
            "last_refresh": st.get("last_refresh") or 0,
            "last_refresh_text": datetime.fromtimestamp(st["last_refresh"]).strftime("%Y-%m-%d %H:%M")
            if st.get("last_refresh") else "",
            "items": st.get("items") or [],
            "new_count": st.get("new_count", 0),
            "error": st.get("error") or "",
        }
    except Exception as e:
        return {"error": str(e)}


@app.on_event("startup")
async def _start_arxiv_tracker():
    """启动后台定时刷新（默认每 6 小时一次，启动 90 秒后先刷一次；ARXIV_TRACK_AUTO=0 可关闭）。"""
    if not CONFIG.get("arxiv_track_auto", True):
        return

    async def _loop():
        await asyncio.sleep(90)
        while True:
            try:
                await asyncio.to_thread(_refresh_arxiv_track, False)
            except Exception as e:
                print(f"arXiv 定时追踪失败: {e}")
            await asyncio.sleep(1800)
    try:
        asyncio.create_task(_loop())
    except Exception as e:
        print(f"启动 arXiv 定时追踪失败: {e}")


# ==========================================
# 模块五：图谱 / 综述 / 未来方向
# ==========================================
class GraphRequest(BaseModel):
    doc_filter: str = ""
    doc_filters: List[str] = []


def _get_doc_refs(doc_name: str) -> List[str]:
    try:
        ref_res = collection.get(where={"source": doc_name})
        if ref_res and ref_res.get("metadatas"):
            refs_key = CONFIG["references_meta_refs_key"]
            for meta in ref_res["metadatas"]:
                if is_reference_type(meta) and refs_key in meta:
                    loaded = json.loads(meta.get(refs_key) or "[]")
                    if isinstance(loaded, list):
                        return [r for r in loaded if isinstance(r, str)]
    except Exception as e:
        print(f"读取 {doc_name} refs 失败: {e}")
    return []


def _doc_identity(doc: str) -> dict:
    """文献身份信息：标题 / 第一作者姓 / arXiv 编号 / 年份（用于跨文献互引匹配）。"""
    try:
        rec = (_load_registry() or {}).get(doc) or {}
    except Exception:
        rec = {}
    meta = rec.get("meta") or {}
    title = str(meta.get("title") or "").strip()
    raw_authors = meta.get("authors")
    authors: List[str] = []
    if isinstance(raw_authors, list):
        authors = [str(a).strip() for a in raw_authors if str(a).strip()]
    elif isinstance(raw_authors, str) and raw_authors.strip():
        authors = [a or b for a, b in re.findall(r"'([^']+)'|\"([^\"]+)\"", raw_authors)]
        if not authors:
            authors = [raw_authors.strip("[]() ")]
    surname = ""
    if authors:
        parts = [p for p in re.split(r"\s+", authors[0].strip()) if p]
        surname = parts[-1] if parts else ""
    m = re.search(r"(\d{2})(\d{2})\.\d{4,5}", doc)
    return {
        "title": title or re.sub(r"\.pdf$", "", os.path.basename(doc)),
        "surname": surname,
        "arxiv": m.group(0) if m else "",
        "year": f"20{m.group(1)}" if m else "",
    }


def _doc_cites(a: str, b: str, refs_a: List[str], entries_a: List[dict]) -> bool:
    """a 是否引用了 b：在 a 的参考文献条目里按 arXiv 编号 / 标题 / 第一作者姓+年份 匹配。"""
    idb = _doc_identity(b)
    blob = " ".join(refs_a or []) + " " + " ".join(str(e.get("text") or "") for e in (entries_a or []))
    low = blob.lower()
    if not low.strip():
        return False
    if idb["arxiv"] and idb["arxiv"].lower() in low:
        return True
    t_norm = re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]+", " ", idb["title"].lower())).strip()
    if len(t_norm) >= 12 and t_norm in re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]+", " ", low)):
        return True
    sur = idb["surname"].lower()
    if len(sur) >= 3:
        for m in re.finditer(re.escape(sur), low):
            win = low[max(0, m.start() - 100): m.start() + 200]
            if idb["year"] and idb["year"] in win:
                return True
    return False


def _short_label(text: str, n: int = 34) -> str:
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    return s if len(s) <= n else s[: n - 1] + "…"


def _build_graph(target_docs: List[str]) -> dict:
    """引用拓扑图谱：节点 = 已选文献 + 其参考文献；边 = 参考文献关系 + 已选文献之间的真实互引；
    计算 PageRank / 入度 / 出度 / 被库内文献引用次数，区分基石论文（pillar）与边缘衍生（edge）。"""
    if not target_docs:
        return {"nodes": [], "links": [], "message": "请先选择文献"}
    try:
        reg = _load_registry() or {}
    except Exception:
        reg = {}
    G = nx.DiGraph()
    for d in target_docs:
        G.add_node(d, local=True)

    total_refs = 0
    ref_nodes = 0
    ref_labels: Dict[str, str] = {}
    entries_cache: Dict[str, List[dict]] = {}
    per_doc_refs: Dict[str, List[str]] = {}
    key_docs: Dict[str, set] = {}
    for d in target_docs:
        entries = ((reg.get(d) or {}).get("structure") or {}).get("reference_entries") or []
        entries_cache[d] = entries
        # 优先用逐条参考文献原文（完整，能抽标题）；没有时退回 Chroma 里的 refs
        refs = [str(e.get("text") or "") for e in entries if str(e.get("text") or "").strip()]
        if not refs:
            refs = _get_doc_refs(d)
        total_refs += len(refs)
        lst: List[str] = []
        for ref in refs:
            clean = clean_ref_name(ref)
            if not clean:
                continue
            key, label = _ref_key(clean)
            ref_labels.setdefault(key, label)
            lst.append(key)
            key_docs.setdefault(key, set()).add(d)
        per_doc_refs[d] = lst

    # 被多篇已选文献共同引用的条目（跨文献合并后入度 >= 2）一定保留，其余按上限均匀抽样
    shared = {k for k, ds in key_docs.items() if len(ds) >= 2}
    for d in target_docs:
        lst = per_doc_refs.get(d) or []
        cap = 60
        if len(lst) > cap:
            must = [k for k in lst if k in shared]
            rest = [k for k in lst if k not in shared]
            need = max(0, cap - len(must))
            if need and rest:
                step = len(rest) / float(need)
                rest = [rest[int(i * step)] for i in range(need)]
            use = must + rest
        else:
            use = lst
        seen_k = set()
        for k in use:
            if k in seen_k:
                continue
            seen_k.add(k)
            G.add_edge(d, k, kind="ref")
            ref_nodes += 1

    # 已选文献之间的互引（正文引用关系由参考文献条目里的 arXiv/标题/作者+年匹配得到）
    local_edges: List[Dict[str, str]] = []
    for a in target_docs:
        refs_a = _get_doc_refs(a)
        for b in target_docs:
            if a == b:
                continue
            if _doc_cites(a, b, refs_a, entries_cache.get(a) or []):
                G.add_edge(a, b, kind="local")
                local_edges.append({"source": a, "target": b})

    if total_refs == 0 and not local_edges:
        local_sz = CONFIG["graph_node_local_size"]
        nodes = [
            {"name": d, "display_name": _short_label(d), "value": 1.0, "symbolSize": local_sz,
             "role": "user_paper", "is_local": True, "in_degree": 0, "out_degree": 0,
             "cited_by_local": 0, "pagerank": 0.0}
            for d in target_docs
        ]
        return {"nodes": nodes, "links": [],
                "message": "未从所选文献解析到参考文献（不伪造引用）",
                "summary": {"total_papers": len(target_docs), "total_refs": 0, "pillar_count": 0,
                            "edge_count": 0, "local_edges": 0}}

    try:
        pagerank = nx.pagerank(G, alpha=0.85)
    except Exception:
        fb = CONFIG["graph_fallback_pr"]
        pagerank = {n: fb / max(len(G.nodes()), 1) for n in G.nodes()}
    in_deg = dict(G.in_degree())
    out_deg = dict(G.out_degree())
    cited_by_local: Dict[str, int] = {n: 0 for n in G.nodes()}
    for d in target_docs:
        for n in G.successors(d):
            cited_by_local[n] = cited_by_local.get(n, 0) + 1

    scores = list(pagerank.values())
    avg = sum(scores) / len(scores) if scores else 0.0
    max_score = max(scores) if scores else 1.0
    pillar_threshold = avg * CONFIG["pillar_ratio"]
    base_sz = CONFIG["graph_node_base_size"]
    range_sz = CONFIG["graph_node_size_range"]
    fb_sz = CONFIG["graph_node_fallback_size"]
    scale = CONFIG["pagerank_scale"]

    nodes = []
    for n in G.nodes():
        score = float(pagerank.get(n, 0.0))
        if n in target_docs:
            role = "user_paper"
        elif in_deg.get(n, 0) >= 2 or cited_by_local.get(n, 0) >= 2 or score >= pillar_threshold:
            role = "pillar"   # 被多篇引用 / 高 PageRank：基石论文
        else:
            role = "edge"     # 仅被单篇引用：边缘衍生节点
        nodes.append({
            "name": n,
            "display_name": _short_label(ref_labels.get(n, n), 40),
            "value": round(score * scale, 2),
            "symbolSize": base_sz + (score / max_score) * range_sz if max_score > 0 else fb_sz,
            "role": role,
            "is_local": n in target_docs,
            "in_degree": int(in_deg.get(n, 0)),
            "out_degree": int(out_deg.get(n, 0)),
            "cited_by_local": int(cited_by_local.get(n, 0)),
            "pagerank": round(score, 4),
        })

    links = [{"source": s, "target": t, "kind": (data.get("kind") or "ref")}
             for s, t, data in G.edges(data=True)]
    pillar_nodes = sorted(
        [n for n in nodes if n["role"] == "pillar"],
        key=lambda x: (x["cited_by_local"], x["pagerank"]), reverse=True,
    )
    return {
        "nodes": nodes, "links": links, "message": "ok",
        "summary": {
            "total_papers": len(target_docs),
            "total_refs": total_refs,
            "ref_nodes": ref_nodes,
            "node_count": len(nodes),
            "pillar_count": len(pillar_nodes),
            "edge_count": sum(1 for n in nodes if n["role"] == "edge"),
            "local_edges": len(local_edges),
            "local_pairs": local_edges,
            "top_pillars": [
                {"name": n["display_name"], "cited_by_local": n["cited_by_local"],
                 "in_degree": n["in_degree"], "pagerank": n["pagerank"]}
                for n in pillar_nodes[:8]
            ],
        },
    }


@app.post("/graph")
async def get_citation_graph(req: GraphRequest):
    try:
        target_docs: List[str] = req.doc_filters or (
            [req.doc_filter] if req.doc_filter else []
        )
        return _build_graph(target_docs)
    except Exception as e:
        print(f"❌ 图谱失败: {e}")
        return {"nodes": [], "links": [], "message": f"图谱生成失败: {e}"}


class ReviewRequest(BaseModel):
    topic: str = ""
    docs: List[str] = []


def _doc_profile(doc: str, reg: dict) -> dict:
    rec = reg.get(doc) or {}
    meta = rec.get("meta") or {}
    title = str(meta.get("title") or doc)
    abstract = str(meta.get("abstract") or "").strip()
    lv1 = []
    for t in (rec.get("toc") or []):
        if int(t.get("level") or 1) == 1 and str(t.get("title") or "").strip():
            lv1.append(f"{str(t.get('title')).strip()} (P{int(t.get('page') or 0)})")
    return {"doc": doc, "title": title, "abstract": abstract, "toc": lv1[:24]}


def _build_review(topic: str = "", docs: List[str] = None) -> dict:
    """领域综述：多篇联合（文献档案 + 正文片段 + 图谱互引/基石节点），引用页码只取片段真实页。"""
    docs = [str(d) for d in (docs or []) if str(d).strip()]
    if not docs and (topic or "").strip():
        docs = [topic.strip()]
    if not docs:
        return {"error": "缺少 topic / docs"}
    reg = _load_registry() or {}
    profiles = [_doc_profile(d, reg) for d in docs]

    chunks_by_doc: List[tuple] = []
    page_map = []
    for d in docs:
        try:
            res = collection.query(
                query_texts=["方法 架构 贡献 主要结论 实验 数据集"],
                n_results=6, where={"source": d},
            )
            parts = []
            if res and res.get("documents") and res["documents"][0]:
                for doc_txt, m in zip(res["documents"][0], res["metadatas"][0]):
                    if is_reference_type(m) or is_reference_page((m or {}).get("page")):
                        continue
                    pg = str((m or {}).get("page") or "").strip()
                    parts.append(f"[{d} | Page {pg}] {doc_txt}")
                    if pg:
                        page_map.append({"page": pg, "doc": d})
            chunks_by_doc.append((d, parts))
        except Exception as e:
            print(f"综述检索失败 {d}: {e}")
            chunks_by_doc.append((d, []))

    try:
        gs = (_build_graph(docs) or {}).get("summary") or {}
    except Exception:
        gs = {}
    local_pairs = gs.get("local_pairs") or []
    pillars = gs.get("top_pillars") or []

    prof_txt = "\n".join(
        f"《{p['title']}》（{p['doc']}）摘要：{p['abstract'] or '（无摘要）'}\n目录：{'；'.join(p['toc']) or '（无目录）'}"
        for p in profiles
    )
    body_txt = "\n\n".join("\n".join(parts) for _, parts in chunks_by_doc if parts)
    graph_txt = ""
    if local_pairs:
        graph_txt += "已选文献互引：" + "；".join(f"{e['source']} → {e['target']}" for e in local_pairs) + "\n"
    if pillars:
        graph_txt += "图谱基石/高被引节点：" + "；".join(
            f"{p['name']}（被库内引用 {p['cited_by_local']} 次）" for p in pillars[:8]) + "\n"

    prompt = f"""你是顶尖学术综述专家。请基于以下本地文献的真实内容，用中文写一段领域简短综述（约 450~650 字）。
结构：
1. 研究背景与核心问题（1 段）
2. 核心方法与基石贡献（逐篇写清各自贡献，每篇至少标 1 个页码）
3. 共性与差异 / 演进关系（结合图谱里的互引与基石节点）
4. 仍待解决的开放方向（2~3 条）
严格要求：
- 只依据下面给出的文献档案与片段，不得引入未给出的论文或外部知识；
- 引用只能写成 [Page X]，且 X 必须是片段里出现过的页码；
- 不要编造实验数值；
- 只输出综述正文，不要输出提示词或解释。

【文献档案】
{prof_txt}

【图谱信息】
{graph_txt or '（无）'}

【文献片段】
{body_txt or '（无可用片段）'}"""
    try:
        res = call_llm(prompt)
        text = res.choices[0].message.content.strip()
    except Exception as e:
        return {"error": str(e)}
    return {"review": text, "docs": docs, "page_map": page_map}


@app.post("/generate_review")
async def generate_review(req: ReviewRequest):
    try:
        return _build_review(req.topic, req.docs)
    except Exception as e:
        return {"error": str(e)}


class FutureWorkReq(BaseModel):
    doc_filter: str = ""
    doc_filters: List[str] = []


def _build_future_work(doc_filter: str = "", doc_filters: List[str] = None) -> dict:
    """Future Work 提炼：多篇聚合 + 时间线排序 + 逐条判定状态（已解决/仍开放/待考证）并说明依据。"""
    target_docs = [str(d) for d in (doc_filters or []) if str(d).strip()] or ([doc_filter] if doc_filter else [])
    if not target_docs:
        return {"error": "请先选择文献"}
    max_docs = CONFIG["future_work_max_docs"]
    per_doc = CONFIG["future_work_chunks_per_doc"]
    all_fw = []
    timeline = []
    for doc in target_docs[:max_docs]:
        idt = _doc_identity(doc)
        timeline.append({"doc": doc, "title": idt["title"], "year": idt["year"]})
        try:
            res = collection.query(
                query_texts=[CONFIG["future_work_query"]],
                n_results=per_doc, where={"source": doc},
            )
            chunks = []
            if res and res.get("documents") and res["documents"][0]:
                for d, m in zip(res["documents"][0], res["metadatas"][0]):
                    if is_reference_type(m):
                        continue
                    chunks.append(f"[{doc} | Page {(m or {}).get('page')}] {d}")
            if chunks:
                all_fw.append(
                    f"=== 文献《{idt['title']}》（{doc}，{idt['year'] or '年份未知'}）===\n"
                    + "\n\n".join(chunks))
        except Exception as e:
            print(f"提取 {doc} 失败: {e}")

    if not all_fw:
        return {"error": "未能提取到 Future Work 相关内容"}

    tl = "\n".join(f"- {t['year'] or '年份未知'} · {t['title']}"
                   for t in sorted(timeline, key=lambda x: x["year"] or "9999"))
    prompt = f"""你是学术洞察专家。请基于以下文献片段提炼未来方向，输出一份精简清单（中文，全文不超过 14 行）。
要求：
1. 只从片段中找 Future Work / Future Direction / Limitations 类内容，不要整段照抄原文，每条用一句话概括（≤50 字）。
2. 结合时间线判断每条 idea 现在是否已被后续工作解决；只列「仍开放」的方向（最多 5 条），已解决的不要列为方向。
   多篇文献时，只要某篇片段里有明确的 Future Work / Limitations 内容，就必须至少列出该篇 1 条（不要把名额全给同一篇）；
   每条必须写明来源文献的完整标题与片段中真实出现的页码。
3. 严格按下列格式输出，不要额外解释、不要贴英文长引文：
- **方向标题**（来源：《文献完整标题》 · [Page X]）— 一句话说明
- 已排除（已被后续工作解决）：…（没有就写“无”）

【时间线】
{tl}

【文献片段】
{chr(10).join(all_fw)}"""
    try:
        res = call_llm(prompt)
        text = res.choices[0].message.content
    except Exception as e:
        return {"error": str(e)}
    # 页码归属：按“（来源：《标题》 · [Page X]）”把页码映射回文献
    page_map = []
    title_doc = {}
    for t in timeline:
        if t.get("title"):
            title_doc[str(t["title"]).strip().lower()] = t["doc"]
        title_doc[str(t["doc"]).strip().lower()] = t["doc"]
    for mm in re.finditer(r"来源[：:]\s*《([^》]+)》[^\[\n]{0,12}\[Page\s*(\d{1,4})\]", text or ""):
        ttl = mm.group(1).strip().lower()
        doc = title_doc.get(ttl) or next((d for k, d in title_doc.items() if k and (k in ttl or ttl in k)), "")
        if doc:
            page_map.append({"page": mm.group(2), "doc": doc})
    return {"future_work": text, "docs": target_docs[:max_docs], "timeline": timeline,
            "page_map": page_map}


@app.post("/future_work")
async def extract_future_work(req: FutureWorkReq):
    try:
        return _build_future_work(req.doc_filter, req.doc_filters)
    except Exception as e:
        return {"error": str(e)}


# ==========================================
# 模块六：CSV / 框架
# ==========================================
class CSVRequest(BaseModel):
    csv_text: str
    chart_type: str = "auto"


def dataframe_to_markdown(df: pd.DataFrame, max_rows: int) -> str:
    d = df.head(max_rows).copy()
    cols = [str(c) for c in d.columns]
    lines = ["| " + " | ".join(cols) + " |", "| " + " | ".join(["---"] * len(cols)) + " |"]
    for _, row in d.iterrows():
        vals = []
        for v in row:
            s = "" if pd.isna(v) else str(v)
            s = s.replace("|", "\\|").replace("\n", " ")
            vals.append(s)
        lines.append("| " + " | ".join(vals) + " |")
    return "\n".join(lines)


@app.post("/csv_to_chart")
async def csv_to_chart(req: CSVRequest):
    fig = None
    try:
        if not req.csv_text.strip():
            return {"error": "CSV 内容为空"}
        if len(req.csv_text.encode("utf-8")) > CONFIG["csv_max_bytes"]:
            return {"error": f"CSV 文件过大，请控制在 {CONFIG['csv_max_bytes'] // 1024 // 1024}MB 以内"}

        df = pd.read_csv(io.StringIO(req.csv_text))
        df = df.dropna(how="all").dropna(axis=1, how="all")
        if df.empty:
            return {"error": "CSV 解析后为空"}
        if len(df.columns) > CONFIG["csv_max_columns"]:
            return {"error": f"列数过多，请控制在 {CONFIG['csv_max_columns']} 列以内"}
        if len(df) > CONFIG["csv_max_rows"]:
            df = df.head(CONFIG["csv_max_rows"])

        df.columns = [str(c).strip() for c in df.columns]
        numeric_cols = df.select_dtypes(include="number").columns.tolist()
        if not numeric_cols:
            return {"error": "未检测到数值列"}

        first_col_name = df.columns[0]
        if first_col_name in numeric_cols and len(numeric_cols) > 1:
            diffs = df[first_col_name].diff().dropna()
            if not diffs.empty and (diffs > 0).all():
                numeric_cols.remove(first_col_name)

        table_markdown = dataframe_to_markdown(df, max_rows=CONFIG["csv_preview_rows"])

        chart_type = (req.chart_type or "auto").lower()
        allowed = set(CONFIG["csv_chart_types"])
        if chart_type not in allowed:
            chart_type = "auto"

        if chart_type == "auto":
            if (len(numeric_cols) >= CONFIG["csv_radar_min_cols"]
                    and 1 < len(df) <= CONFIG["csv_radar_max_rows"]):
                chart_type = "radar3d"
            elif len(df) >= CONFIG["csv_line_min_rows"]:
                chart_type = "line"
            else:
                chart_type = "bar"

        image_base64 = ""
        if chart_type != "table":
            fig = plt.figure(figsize=(CONFIG["csv_figsize_w"], CONFIG["csv_figsize_h"]))
            first_col = df.columns[0]

            if chart_type == "line":
                ax = fig.add_subplot(111)
                for y in numeric_cols:
                    ax.plot(df[first_col].astype(str), df[y], marker="o", label=str(y))
                ax.set_xlabel(str(first_col))
                ax.set_ylabel("Value")
                ax.set_title("Line Chart")
                ax.legend()
                ax.tick_params(axis="x", rotation=CONFIG["csv_xlabel_rotation"])

            elif chart_type == "bar":
                ax = fig.add_subplot(111)
                plot_df = df.head(CONFIG["csv_bar_max_rows"]).copy()
                x = range(len(plot_df))
                width = CONFIG["csv_bar_width_ratio"] / len(numeric_cols)
                for i, col in enumerate(numeric_cols):
                    ax.bar([p + width * i for p in x], plot_df[col], width=width, label=str(col))
                ax.set_xticks([p + width * (len(numeric_cols) - 1) / 2 for p in x])
                ax.set_xticklabels(plot_df[first_col].astype(str), rotation=0)
                ax.set_xlabel(str(first_col))
                ax.set_title("Bar Chart")
                ax.legend()
                ax.grid(axis='y', linestyle='--', alpha=0.7)

            elif chart_type in {"radar", "radar3d"}:
                use_cols = numeric_cols[:CONFIG["csv_radar_max_dims"]]
                if len(use_cols) < CONFIG["csv_radar_min_cols"]:
                    ax = fig.add_subplot(111)
                    plot_df = df.head(CONFIG["csv_bar_max_rows"]).copy()
                    plot_df.set_index(first_col)[numeric_cols].plot(kind="bar", ax=ax)
                    ax.set_title("Bar Chart")
                    ax.tick_params(axis="x", rotation=CONFIG["csv_xlabel_rotation"])
                    chart_type = "bar"
                else:
                    norm = df[use_cols].apply(pd.to_numeric, errors="coerce").fillna(0).astype(float)
                    max_rows = CONFIG["csv_radar_max_rows"]
                    if len(norm) > max_rows:
                        norm = norm.head(max_rows)
                    labels = (df[first_col].astype(str).head(len(norm)).tolist()
                              if first_col not in numeric_cols
                              else [str(i + 1) for i in range(len(norm))])
                    for c in use_cols:
                        mn, mx = norm[c].min(), norm[c].max()
                        norm[c] = (norm[c] - mn) / (mx - mn) if mx > mn else 0.5

                    angles = [i * 2 * math.pi / len(use_cols) for i in range(len(use_cols))]
                    angles += angles[:1]

                    if chart_type == "radar":
                        ax = fig.add_subplot(111, polar=True)
                        for zi, (_, row) in enumerate(norm.iterrows()):
                            vals = row.tolist()
                            vals += vals[:1]
                            ax.plot(angles, vals, label=labels[zi])
                            ax.fill(angles, vals, alpha=0.05)
                        ax.set_xticks(angles[:-1])
                        ax.set_xticklabels(use_cols)
                        ax.set_yticklabels([])
                        ax.set_title("Radar Chart")
                        ax.legend(loc="upper right", bbox_to_anchor=(1.3, 1.1), fontsize=8)
                    else:
                        ax = fig.add_subplot(111, projection="3d")
                        for zi, (_, row) in enumerate(norm.iterrows()):
                            vals = row.tolist()
                            vals += vals[:1]
                            xs = [v * math.cos(a) for v, a in zip(vals, angles)]
                            ys = [v * math.sin(a) for v, a in zip(vals, angles)]
                            zs = [zi] * len(vals)
                            ax.plot(xs, ys, zs, label=labels[zi])
                            ax.scatter(xs, ys, zs, s=8)
                        ax.set_zticks(list(range(len(norm))))
                        ax.set_zticklabels(labels, fontsize=7)
                        ax.set_xticks([])
                        ax.set_yticks([])
                        ax.set_title("3D Radar Chart (normalized)")
                        ax.legend(loc="upper right", bbox_to_anchor=(1.2, 1.0), fontsize=7)

            fig.tight_layout()
            buf = io.BytesIO()
            fig.savefig(buf, format="png", dpi=CONFIG["csv_dpi"], bbox_inches="tight")
            buf.seek(0)
            image_base64 = base64.b64encode(buf.read()).decode("utf-8")

        stats_text = df.describe(include="all").to_string()[:CONFIG["csv_stats_chars"]]
        fig_no = CONFIG["csv_caption_figure_no"]
        prompt = f"""你是学术写作专家。请严格根据以下 CSV 的真实列名、前几行和统计量，为图表生成学术规范 Figure Caption。
禁止编造数据中不存在的数值、趋势或结论。
图表类型：{chart_type}
列名：{list(df.columns)}
前5行：
{df.head(5).to_string()}
统计量：
{stats_text}

输出格式（只输出两行）：
第一行：英文 Figure Caption，以 "Figure {fig_no}." 开头。
第二行：中文核心结论，以 "中文结论：" 开头。"""
        try:
            caption = call_llm(prompt).choices[0].message.content.strip()
        except Exception:
            caption = (
                f"Figure {fig_no}. {chart_type} chart generated from uploaded CSV data. "
                f"中文结论：数据共 {len(df)} 行，数值列包括 {', '.join(numeric_cols)}。"
            )

        return {"image_base64": image_base64, "table_markdown": table_markdown,
                "caption": caption, "chart_type": chart_type,
                "columns": [str(c) for c in df.columns], "rows": int(len(df))}
    except Exception as e:
        return {"error": f"CSV 图表失败: {str(e)}"}
    finally:
        if fig is not None:
            plt.close(fig)


# ==========================================
# 模块六：论文框架生成 (重点修改区)
# ==========================================
class FrameworkReq(BaseModel):
    idea: str
    doc_filter: str = ""


def parse_json_loose(text: str) -> dict:
    """增强版 JSON 解析器，容错 LaTeX 单反斜杠问题"""
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.S)
    text = re.sub(r"\s*```$", "", text, flags=re.S)
    
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end != -1:
        text = text[start:end + 1]
        
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # 容错处理：大模型输出的 TikZ 经常出现单反斜杠，导致非法转义
        fixed = re.sub(
            r'(?<!\\)\\(begin|end|draw|node|path|fill|tikz|documentclass|usepackage)',
            r'\\\\\1', text
        )
        return json.loads(fixed)


def _citation_of(doc: str) -> str:
    """用登记表元信息拼规范引用（作者 + 年份 + 标题 + 来源），不调模型、不编造。"""
    try:
        reg = _load_registry() or {}
    except Exception:
        reg = {}
    meta = ((reg.get(doc) or {}).get("meta") or {})
    title = str(meta.get("title") or "").strip() or re.sub(r"\.pdf$", "", os.path.basename(doc))
    raw_authors = meta.get("authors")
    authors: List[str] = []
    if isinstance(raw_authors, list):
        authors = [str(a).strip() for a in raw_authors if str(a).strip()]
    elif isinstance(raw_authors, str) and raw_authors.strip():
        s = raw_authors.strip()
        quoted = [a or b for a, b in re.findall(r"'([^']+)'|\"([^\"]+)\"", s)]
        if quoted:
            authors = [x.strip() for x in quoted if x.strip()]
        else:
            authors = [x.strip() for x in re.split(r"[,，、;；]", s.strip("[]() ")) if x.strip()]

    def _short(name: str) -> str:
        parts = [p for p in re.split(r"\s+", name.strip()) if p]
        if len(parts) >= 2:
            sur = parts[-1]
            initials = " ".join(f"{p[0]}." for p in parts[:-1] if p)
            return f"{sur}, {initials}"
        return name.strip()

    head = ""
    if authors:
        head = ", ".join(_short(a) for a in authors[:3])
        if len(authors) > 3:
            head += ", et al."
        if not head.endswith("et al."):
            head = head.rstrip(".")
    m = re.search(r"(\d{2})(\d{2})\.\d{4,5}", doc)
    year = f"20{m.group(1)}" if m else ""
    parts: List[str] = []
    if head:
        parts.append(f"{head} ({year})" if year else head)
    parts.append(title)
    if m:
        parts.append(f"arXiv:{m.group(0)}")
    else:
        parts.append(f"本地文献：{doc}")
    return ". ".join(parts)


def _build_framework(idea: str, doc_filter: str = "") -> dict:
    """论文框架生成（HTTP 接口与 Agent 工具共用）：无幻觉 References + 四种拓扑图脚本。"""
    idea = (idea or "").strip()
    if not idea:
        return {"error": "Idea 不能为空"}
    context_parts, candidates = [], []
    try:
        query_kwargs = {"query_texts": [idea], "n_results": CONFIG["framework_rag_k"]}
        if doc_filter:
            query_kwargs["where"] = {"source": doc_filter}
        results = collection.query(**query_kwargs)
        if results and results["documents"] and results["documents"][0]:
            for doc, meta in zip(results["documents"][0], results["metadatas"][0]):
                if is_reference_type(meta):
                    continue
                src = meta.get("source", CONFIG["fallback_unknown_source"])
                page = meta.get("page", "?")
                context_parts.append(f"[{src} | Page {page}] {doc}")
                if src not in candidates:
                    candidates.append(src)
                if len(candidates) >= CONFIG["framework_max_candidates"]:
                    break
    except Exception as e:
        print(f"框架检索失败: {e}")

    candidate_text = ("\n".join(f"- {c}" for c in candidates)
                      if candidates else CONFIG["fallback_no_candidates"])
    context_text = ("\n\n".join(context_parts)
                    if context_parts else CONFIG["fallback_no_context_fragment"])

    prompt = f"""你是顶会审稿人。请根据用户 Idea 和本地真实文献片段，生成论文框架与架构拓扑图脚本。
严格要求：
1. 必须输出完整的 Markdown 框架，必须包含以下五个二级标题：## Abstract、## Introduction、## Related Work、## Method、## Conclusion。每个章节写 100-200 字，不能敷衍。
2. Related Work 只依据【本地真实文献片段】和【候选参考文献】里的工作来写，严禁引入候选之外的论文（如 Roformer、BERT 等外部工作）。
3. References 只能从【候选参考文献】中选择（写候选文件名），严禁编造候选列表之外的文献；候选为空则返回空数组。
4. Conclusion 不得写还没做的实验结果（不要写“实验结果表明……提升”），用“预期/将验证”等表述。
5. 生成 Mermaid 架构图脚本，以 "flowchart TD" 开头，至少 5 个核心模块节点（如 Input, Embedding, Encoder, Decoder, Output）。
6. 生成 TikZ 架构图脚本（LaTeX），直接输出 \\begin{{tikzpicture}}...\\end{{tikzpicture}}，不要 Markdown 代码围栏，至少 3 个模块。
7. 生成 Graphviz DOT 脚本，以 "digraph G {{" 开头、以 "}}" 结尾，至少 5 个节点。
8. 生成 Matplotlib 架构示意图脚本（Python，使用 matplotlib 绘制方框+箭头，含 plt.savefig 或 plt.show），只写代码。
9. 严格返回 JSON，不要输出 Markdown 代码围栏：
{{"framework_markdown": "完整 Markdown 框架", "references": ["候选文献文件名"], "mermaid": "flowchart TD\\n    A[Input] --> B[Embedding]", "tikz": "\\\\begin{{tikzpicture}}...\\\\end{{tikzpicture}}", "graphviz": "digraph G {{\\n  rankdir=LR;\\n  Input -> Embedding -> Encoder -> Decoder -> Output;\\n}}", "matplotlib": "import matplotlib.pyplot as plt\\n..."}}

用户 Idea：
{idea}

【候选参考文献】：
{candidate_text}

【本地真实文献片段】：
{context_text}"""

    try:
        res = call_llm(prompt, is_json=True)
        data = parse_json_loose(res.choices[0].message.content)
    except Exception:
        try:
            res = call_llm(prompt)
            data = parse_json_loose(res.choices[0].message.content)
        except Exception as e:
            return {"error": f"论文框架生成失败: {str(e)}"}
    if not isinstance(data, dict):
        data = {}

    framework_md = data.get("framework_markdown") or ""
    if not isinstance(framework_md, str):
        framework_md = ""
    framework_md = framework_md.strip()

    raw_refs = data.get("references") or []
    if not isinstance(raw_refs, list):
        raw_refs = []

    def _norm_ref(s: str) -> str:
        s = os.path.basename(str(s)).strip().lower()
        return re.sub(r"\.pdf$", "", s)

    cand_map = {_norm_ref(c): c for c in candidates}
    ref_docs: List[str] = []
    for r in raw_refs:
        key = _norm_ref(r)
        if key in cand_map and cand_map[key] not in ref_docs:
            ref_docs.append(cand_map[key])
    if not ref_docs and candidates:
        ref_docs = candidates[:2]
    citations = [_citation_of(d) for d in ref_docs]

    mermaid = data.get("mermaid") or ""
    if not isinstance(mermaid, str):
        mermaid = ""
    mermaid = re.sub(r"^```(?:mermaid)?\s*|\s*```$", "", mermaid.strip(), flags=re.S).strip()

    tikz = data.get("tikz") or ""
    if not isinstance(tikz, str):
        tikz = ""
    tikz = re.sub(r"^```(?:latex|tex)?\s*|\s*```$", "", tikz.strip(), flags=re.S).strip()

    graphviz = data.get("graphviz") or ""
    if not isinstance(graphviz, str):
        graphviz = ""
    graphviz = re.sub(r"^```(?:dot|graphviz)?\s*|\s*```$", "", graphviz.strip(), flags=re.S).strip()

    mpl = data.get("matplotlib") or ""
    if not isinstance(mpl, str):
        mpl = ""
    mpl = re.sub(r"^```(?:python|py)?\s*|\s*```$", "", mpl.strip(), flags=re.S).strip()

    if not framework_md:
        framework_md = CONFIG["fallback_framework_template"].format(
            idea=idea, refs_note=CONFIG["fallback_no_refs_found"],
        )
    if not re.match(r"^\s*(flowchart|graph)\s+", mermaid):
        mermaid = CONFIG["fallback_mermaid_flowchart"]
    if not tikz.startswith("\\begin{tikzpicture}"):
        tikz = ""
    if not re.match(r"(?i)^\s*(di)?graph\s+[\w\"\s]*\{", graphviz):
        graphviz = ""
    if not re.search(r"matplotlib|plt\.", mpl):
        mpl = ""

    # 模型有时把 Mermaid/TikZ/Graphviz/Matplotlib 也写进框架 Markdown：前端单独渲染这些代码块，这里截掉避免重复
    framework_md = re.split(r"(?m)^#{2,3}\s*(?:Mermaid|TikZ|Graphviz|Matplotlib)\s*$", framework_md)[0].rstrip()

    # References 段落统一替换成规范引用条目（作者 + 年份 + 标题 + 来源），杜绝文件名裸列
    if citations:
        ref_block = "## References\n\n" + "\n".join(f"{i + 1}. {c}" for i, c in enumerate(citations))
        if re.search(r"(?m)^#{2,3}\s*References\s*$", framework_md):
            framework_md = re.sub(
                r"(?ms)^#{2,3}\s*References\s*$.*?(?=^#{1,3}\s|\Z)",
                ref_block + "\n\n", framework_md,
            ).rstrip()
        else:
            framework_md = framework_md.rstrip() + "\n\n" + ref_block

    return {"framework": framework_md, "references": citations, "sources": ref_docs,
            "mermaid": mermaid, "tikz": tikz, "graphviz": graphviz, "matplotlib": mpl}


@app.post("/generate_framework")
async def generate_framework(req: FrameworkReq):
    try:
        return _build_framework(req.idea, req.doc_filter)
    except Exception as e:
        return {"error": f"论文框架生成失败: {str(e)}"}


# ==========================================
# Agent 路由
# ==========================================
class AgentReq(BaseModel):
    message: str
    doc_filter: str = ""
    doc_filters: List[str] = []


AGENT_TOOLS = [
    {"type": "function", "function": {
        "name": "search_arxiv",
        "description": "在 arXiv 检索最新论文。当用户想找论文/查最新进展时调用。",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "description": "英文关键词"},
            "category": {"type": "string", "description": "arXiv 分类", "enum": CONFIG["arxiv_categories"]},
        }, "required": ["query"]},
    }},
    {"type": "function", "function": {
        "name": "citation_graph",
        "description": "生成引用图谱，挖掘基石论文。",
        "parameters": {"type": "object", "properties": {
            "doc_name": {"type": "string", "description": "本地已入库文献名"},
        }, "required": ["doc_name"]},
    }},
    {"type": "function", "function": {
        "name": "generate_review",
        "description": "基于某篇文献自动生成领域综述。",
        "parameters": {"type": "object", "properties": {
            "topic": {"type": "string", "description": "综述主题（本地文献名）"},
        }, "required": ["topic"]},
    }},
    {"type": "function", "function": {
        "name": "generate_framework",
        "description": "根据用户 idea 生成论文框架与 References、Mermaid架构图、TikZ架构图。",
        "parameters": {"type": "object", "properties": {
            "idea": {"type": "string", "description": "用户核心研究 Idea"},
        }, "required": ["idea"]},
    }},
    {"type": "function", "function": {
        "name": "translate_academic",
        "description": "将中文翻译成地道学术英文。",
        "parameters": {"type": "object", "properties": {
            "text": {"type": "string", "description": "待翻译中文"},
        }, "required": ["text"]},
    }},
    {"type": "function", "function": {
        "name": "future_work",
        "description": "提取 Future Work 并过滤已解决的旧 idea。",
        "parameters": {"type": "object", "properties": {
            "doc_name": {"type": "string", "description": "文献名"},
        }, "required": ["doc_name"]},
    }},
]


def _execute_tool_sync(name: str, args: dict, default_doc: str = "", target_docs: List[str] = None) -> dict:
    target_docs = [str(d) for d in (target_docs or []) if str(d).strip()]
    try:
        if name == "search_arxiv":
            query = (args.get("query") or "").strip()
            category = (args.get("category") or CONFIG["arxiv_default_category"]).strip()
            if category and not _looks_like_arxiv_category(category):
                category = CONFIG["arxiv_default_category"]
            fetch_n = CONFIG["arxiv_agent_fetch_n"]
            try:
                papers = _fetch_arxiv_live(query, category, fetch_n)
            except Exception:
                papers = _load_mock_arxiv()[:fetch_n]
            for p in papers:
                p["recommend_reason"] = _generate_recommend_reason(p, 0.0, "")
            return {"papers": papers, "count": len(papers)}

        if name == "citation_graph":
            docs = [d for d in (args.get("doc_names") or []) if str(d).strip()]
            if not docs:
                doc = (args.get("doc_name") or default_doc).strip()
                docs = [doc] if doc else []
            if not docs:
                return {"error": "缺少 doc_name"}
            g = _build_graph(docs)
            s_ = g.get("summary") or {}
            pillars_ = s_.get("top_pillars") or []
            pairs_ = s_.get("local_pairs") or []
            lines = [
                f"引用图谱概览：{s_.get('total_papers', len(docs))} 篇文献 · 参考文献 {s_.get('total_refs', 0)} 条 · "
                f"节点 {s_.get('node_count', len(g.get('nodes') or []))} 个（基石 {s_.get('pillar_count', 0)} / "
                f"边缘 {s_.get('edge_count', 0)}）· 已选文献互引 {s_.get('local_edges', 0)} 条",
            ]
            if pairs_:
                lines.append("已选文献互引：" + "；".join(
                    f"{str(e.get('source'))[:40]} 引用了 {str(e.get('target'))[:40]}" for e in pairs_))
            if pillars_:
                lines.append("基石论文（被库内多篇共同引用，按被引次数/入度/PageRank 排序，全局一份）：")
                for i, p in enumerate(pillars_[:8], 1):
                    lines.append(f"{i}. {p.get('name')}（被库内 {p.get('cited_by_local')} 篇引用，入度 {p.get('in_degree')}，PageRank {p.get('pagerank')}）")
            else:
                lines.append("未识别到被多篇共同引用的基石论文（单篇文献图谱里所有被引节点入度均为 1）。")
            return {"summary": s_, "pillars": pillars_, "local_edges": pairs_,
                    "total_refs": s_.get("total_refs", 0), "node_count": len(g.get("nodes") or []),
                    "report": "\n".join(lines),
                    "note": "report 是可直接整理成回答的图谱结论（全局一份，不要按文献拆开重复罗列）；"
                            "该结果没有可引用的页码，回答时不要标 [Page X]"}

        if name == "generate_review":
            topic = (args.get("topic") or default_doc).strip()
            docs = [str(d) for d in (args.get("doc_names") or []) if str(d).strip()]
            if not docs and target_docs:
                docs = [str(d) for d in target_docs if str(d).strip()]
            if not docs and topic:
                docs = [topic]
            if not docs:
                return {"error": "缺少 topic"}
            return _build_review(topic, docs)

        if name == "generate_framework":
            idea = (args.get("idea") or "").strip()
            if not idea:
                return {"error": "缺少 idea"}
            return _build_framework(idea, default_doc)

        if name == "translate_academic":
            text = (args.get("text") or "").strip()
            if not text:
                return {"error": "缺少 text"}
            prompt = ("请将以下中文翻译为地道学术英文，只输出译文，不要附加任何解释或页码，译文中不得残留任何中文字符。"
                      "术语按领域规范译法：检索增强→retrieval-augmented，结构感知→structure-aware，"
                      "多通道→multi-channel，确定性校验→deterministic verification，端侧→on-device。\n"
                      f"{text}")
            res = call_llm(prompt)
            out = res.choices[0].message.content or ""
            if re.search(r"[\u4e00-\u9fff]", out):
                # 残留中文时严格重试一次
                res2 = call_llm("把下面文字完整翻译成英文，一个中文字都不能留下，只输出英文译文：\n" + text)
                out2 = res2.choices[0].message.content or ""
                if out2.strip() and not re.search(r"[\u4e00-\u9fff]", out2):
                    out = out2
            if re.search(r"[\u4e00-\u9fff]", out):
                # 仍有个别词未译（模型偶发保留“幻觉”等词）：按术语表确定性替换
                _cjk_map = {"幻觉": "hallucination", "问答": "question answering", "摘要": "abstract",
                            "检索增强": "retrieval-augmented", "结构感知": "structure-aware",
                            "多通道": "multi-channel", "确定性": "deterministic", "端侧": "on-device",
                            "实验": "experiment", "模型": "model", "方法": "method", "文献": "literature"}
                out = re.sub(r"[\u4e00-\u9fff]+",
                             lambda m: (" " + _cjk_map.get(m.group(0), "") + " ")
                             if m.group(0) in _cjk_map else " ", out)
                out = re.sub(r"[ \t]{2,}", " ", out)
                out = re.sub(r"[ \t]+([,.;:!?])", r"\1", out).strip()
            return {"result": out}

        if name == "future_work":
            doc = (args.get("doc_name") or default_doc).strip()
            docs = [str(d) for d in (args.get("doc_names") or []) if str(d).strip()]
            if not docs and target_docs:
                docs = [str(d) for d in target_docs if str(d).strip()]
            if not docs and doc:
                docs = [doc]
            if not docs:
                return {"error": "缺少 doc_name"}
            return _build_future_work("", docs)

        return {"error": f"未知工具 {name}"}
    except Exception as e:
        return {"error": str(e)}


# ==========================================
# 配置外发
# ==========================================
@app.get("/config")
def get_config():
    return {
        "arxiv_categories": CONFIG["arxiv_categories"],
        "arxiv_default_category": CONFIG["arxiv_default_category"],
        "arxiv_max_results": CONFIG["arxiv_max_results"],
        "relevance_high": CONFIG["relevance_high"],
        "relevance_medium": CONFIG["relevance_medium"],
        "page_marker_pattern": CONFIG["page_marker_pattern"],
    }

# ==========================================
# 健康检查（Docker healthcheck / 上线自检）
# ==========================================
@app.get("/healthz")
def healthz():
    try:
        n = collection.count()
    except Exception:
        n = -1
    return {"ok": n >= 0, "chunks": n}


# ==========================================
# Agent 2.0（Planner / Executor / Critic + SSE 流式思考链）
# 说明：原来的单轮 @app.post("/agent") 已在上方删除；
#       AGENT_TOOLS 与 _execute_tool_sync 保留，供 agent2 复用旧 6 个工具。
# ==========================================
from agent2 import build_agent2_router
from conv_memory import build_conv_memory_router, memory_block, after_turn

_MEM_DEPS = {
    "cfg": CONFIG,
    "llm": call_llm,
    "parse_json_loose": parse_json_loose,
}

app.include_router(build_agent2_router({
    "cfg": CONFIG,
    "collection": collection,
    "llm": call_llm,
    "llm_stream": call_llm_stream,
    "legacy_tool": _execute_tool_sync,
    "parse_json_loose": parse_json_loose,
    "load_registry": _load_registry,
    "format_rag_context": format_rag_context,
    "is_reference_page": is_reference_page,
    "is_reference_type": is_reference_type,
    # 跨对话记忆 M1：同意后才注入（memory_block），每 2 轮后台提炼摘要（after_turn）
    "memory_block": lambda conv_id: memory_block(_MEM_DEPS, conv_id),
    "after_turn": lambda conv_id, bucket="": after_turn(_MEM_DEPS, conv_id, bucket),
}))

# 跨对话记忆 M1：/memory/candidates、/memory/consent、/memory/attached、/memory/summarize
app.include_router(build_conv_memory_router(_MEM_DEPS))


# ==========================================
# 页面阅读 + 流式翻译（ops_extra：/doc_pages、/translate_stream）
# ==========================================
from ops_extra import build_ops_router

app.include_router(build_ops_router({
    "cfg": CONFIG,
    "collection": collection,
    "client": client,
    "llm": call_llm,
    "is_reference_page": is_reference_page,
    "is_reference_type": is_reference_type,
    "load_registry": _load_registry,
}))
