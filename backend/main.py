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
from typing import List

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
        try:
            for ln in page_text.splitlines():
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
{{"paper_title": "完整标题", "authors": ["作者姓名，保留原文拼写，按出现顺序，最多10个"], "affiliations": ["作者机构，保留原文，最多5个"], "abstract": "用中文概括摘要，120字以内", "refs": ["作者 (年份) 标题核心词", "..."]}}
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
            "affiliations": _str_list(data.get("affiliations"), 5),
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
4. 如果某行明显是正文叙述/无法可靠还原，latex 返回空字符串 ""；
5. 只输出 JSON，不要解释。

候选行：
{lines}"""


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
    todo = todo[: max(1, int(CONFIG.get("structure_max_formulas", 40)))]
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
            tex = mapping.get(i + 1)
            if not tex:
                continue
            if _latex_matches_raw(it.get("raw", ""), tex):
                it["latex"] = tex
            else:
                print(f"⚠️ 公式对齐校验未通过，丢弃错位 LaTeX: {str(it.get('raw'))[:40]!r} -> {tex[:50]!r}")
    return todo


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
def _fetch_arxiv_live(query: str, category: str, max_results: int) -> list:
    is_all = (category or "").strip().lower() in {"all", "*"}
    if is_all:
        category = ""
    if _looks_like_arxiv_category(query) and not category:
        category = query
        query = ""
    parts = []
    if query:
        parts.append(f"all:{query}")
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


@app.post("/graph")
async def get_citation_graph(req: GraphRequest):
    try:
        target_docs: List[str] = req.doc_filters or (
            [req.doc_filter] if req.doc_filter else []
        )
        if not target_docs:
            return {"nodes": [], "links": [], "message": "请先选择文献"}

        G = nx.DiGraph()
        for d in target_docs:
            G.add_node(d)

        total_refs = 0
        for d in target_docs:
            refs = _get_doc_refs(d)
            total_refs += len(refs)
            for ref in refs:
                clean = clean_ref_name(ref)
                if clean:
                    G.add_edge(d, clean)

        if total_refs == 0:
            local_sz = CONFIG["graph_node_local_size"]
            nodes = [
                {"name": d, "value": 1.0, "symbolSize": local_sz, "role": "user_paper", "is_local": True}
                for d in target_docs
            ]
            return {"nodes": nodes, "links": [],
                    "message": "未从所选文献解析到参考文献（不伪造引用）",
                    "summary": {"total_papers": len(target_docs), "total_refs": 0, "pillar_count": 0}}

        try:
            pagerank = nx.pagerank(G)
        except Exception:
            fb = CONFIG["graph_fallback_pr"]
            pagerank = {n: fb / max(len(G.nodes()), 1) for n in G.nodes()}

        scores = list(pagerank.values())
        avg = sum(scores) / len(scores) if scores else 0
        max_score = max(scores) if scores else 1
        pillar_threshold = avg * CONFIG["pillar_ratio"]
        base_sz = CONFIG["graph_node_base_size"]
        range_sz = CONFIG["graph_node_size_range"]
        fb_sz = CONFIG["graph_node_fallback_size"]
        scale = CONFIG["pagerank_scale"]

        nodes = []
        for n in G.nodes():
            score = pagerank[n]
            if n in target_docs:
                role = "user_paper"
            elif score > pillar_threshold:
                role = "pillar"
            else:
                role = "edge"
            nodes.append({
                "name": n,
                "value": round(score * scale, 2),
                "symbolSize": base_sz + (score / max_score) * range_sz if max_score > 0 else fb_sz,
                "role": role,
                "is_local": n in target_docs,
            })

        links = [{"source": s, "target": t} for s, t in G.edges()]
        pillar_count = sum(1 for n in nodes if n["role"] == "pillar")
        return {"nodes": nodes, "links": links, "message": "ok",
                "summary": {"total_papers": len(target_docs), "total_refs": total_refs, "pillar_count": pillar_count}}
    except Exception as e:
        print(f"❌ 图谱失败: {e}")
        return {"nodes": [], "links": [], "message": f"图谱生成失败: {e}"}


class ReviewRequest(BaseModel):
    topic: str


@app.post("/generate_review")
async def generate_review(req: ReviewRequest):
    try:
        all_chunks = collection.get(where={"source": req.topic})
        macro_context_parts = []
        if all_chunks and all_chunks['documents']:
            sorted_chunks = sorted(zip(all_chunks['ids'], all_chunks['documents']), key=lambda x: x[0])
            prefix = CONFIG["review_macro_label_prefix"]
            macro_limit = CONFIG["review_macro_chunks"]
            macro_context_parts = [doc for _, doc in sorted_chunks[:macro_limit] if prefix in doc]

        search_results = collection.query(
            query_texts=CONFIG["review_queries"],
            n_results=CONFIG["review_local_chunks"], where={"source": req.topic},
        )
        local_context_parts = []
        if search_results and search_results['documents'] and search_results['documents'][0]:
            for doc, meta in zip(search_results['documents'][0], search_results['metadatas'][0]):
                if not is_reference_page(meta.get('page')) and not is_reference_type(meta) and doc not in local_context_parts:
                    local_context_parts.append(doc)

        context = "\n\n".join(macro_context_parts + local_context_parts)
        prompt = f"""你是顶尖学术综述专家。请针对「{req.topic}」这一方向，严格根据以下【论文真实内容】生成一段精炼的学术综述。

要求：
1. 第一段：总结核心架构及其演进意义。
2. 第二段：指出论文中的"基石算法"或机制的真实贡献。
3. 第三段：基于论文内容展望未来方向（Future Work）。
4. 🚨 必须使用中文（简体）输出！

【论文真实内容】：
{context if context else CONFIG["fallback_no_detail"]}"""

        response = call_llm(prompt)
        return {"review": response.choices[0].message.content}
    except Exception as e:
        return {"error": str(e)}


class FutureWorkReq(BaseModel):
    doc_filter: str = ""
    doc_filters: List[str] = []


@app.post("/future_work")
async def extract_future_work(req: FutureWorkReq):
    target_docs: List[str] = req.doc_filters or (
        [req.doc_filter] if req.doc_filter else []
    )
    if not target_docs:
        return {"error": "请先选择文献"}

    all_fw = []
    max_docs = CONFIG["future_work_max_docs"]
    per_doc = CONFIG["future_work_chunks_per_doc"]
    for doc in target_docs[:max_docs]:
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
                    chunks.append(f"[{doc} | Page {m.get('page')}] {d}")
            if chunks:
                all_fw.append(f"=== 文献《{doc}》===\n" + "\n\n".join(chunks))
        except Exception as e:
            print(f"提取 {doc} 失败: {e}")

    if not all_fw:
        return {"error": "未能提取到 Future Work 相关内容"}

    prompt = f"""你是学术洞察专家。请完成：

1. 从以下文献中提取所有明确提出的「Future Work / Future Direction / Limitations」条目。
2. 基于你自身的知识，判断每条 idea 是否已被近年后续研究解决。
3. 只输出「尚未被解决」且有真正探索价值的未来方向；已被解决的旧 idea 直接舍弃。

输出格式：
- **[来源文献] 方向标题** — 说明（若无法判断就标"待考证"）
- 中文输出，术语保留英文。

【文献片段】：
{chr(10).join(all_fw)}"""

    try:
        res = call_llm(prompt)
        return {"future_work": res.choices[0].message.content, "docs": target_docs}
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


@app.post("/generate_framework")
async def generate_framework(req: FrameworkReq):
    try:
        if not req.idea.strip():
            return {"error": "Idea 不能为空"}

        context_parts, candidates = [], []
        try:
            query_kwargs = {"query_texts": [req.idea], "n_results": CONFIG["framework_rag_k"]}
            if req.doc_filter:
                query_kwargs["where"] = {"source": req.doc_filter}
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

        # 🚨 升级 Prompt，强制扩展内容和图表复杂度
        prompt = f"""你是顶会审稿人。请根据用户 Idea 和本地真实文献片段，生成论文框架。
严格要求：
1. 必须输出完整的 Markdown 框架，必须包含以下五个二级标题：## Abstract、## Introduction、## Related Work、## Method、## Conclusion。每个章节写 100-200 字，不能敷衍。
2. References 只能从【候选参考文献】中选择，严禁编造候选列表之外的文献。如果候选为空，References 必须为空数组。
3. 生成 Mermaid 架构图脚本，以 "flowchart TD" 开头。🚨必须包含至少 5 个核心模块节点（如 Input, Embedding, Encoder, Decoder, Output），严禁只画两个节点敷衍了事。
4. 生成 TikZ 架构图脚本（LaTeX），直接输出 \\begin{{tikzpicture}}...\\end{{tikzpicture}}，不要 Markdown 代码围栏。🚨必须包含至少 3 个模块的相对复杂结构。
5. 严格返回 JSON，不要输出 Markdown 代码围栏：
{{"framework_markdown": "完整 Markdown 框架", "references": ["候选文献文件名"], "mermaid": "flowchart TD\\n    A[Input] --> B[Embedding]", "tikz": "\\\\begin{{tikzpicture}}...\\\\end{{tikzpicture}}"}}

用户 Idea：
{req.idea}

【候选参考文献】：
{candidate_text}

【本地真实文献片段】：
{context_text}"""

        try:
            res = call_llm(prompt, is_json=True)
            data = parse_json_loose(res.choices[0].message.content)
        except Exception:
            res = call_llm(prompt)
            data = parse_json_loose(res.choices[0].message.content)

        framework_md = data.get("framework_markdown") or ""
        if not isinstance(framework_md, str):
            framework_md = ""
        framework_md = framework_md.strip()

        # 🚨 增强 References 匹配（去后缀、忽略大小写）
        raw_refs = data.get("references") or []
        if not isinstance(raw_refs, list):
            raw_refs = []
        
        def _norm_ref(s: str) -> str:
            s = os.path.basename(str(s)).strip().lower()
            return re.sub(r"\.pdf$", "", s)
        
        cand_map = {_norm_ref(c): c for c in candidates}
        references = []
        for r in raw_refs:
            key = _norm_ref(r)
            if key in cand_map:
                references.append(cand_map[key])
        
        # 如果大模型瞎写导致全空，且确实有候选文献，兜底给前两个
        if not references and candidates:
            references = candidates[:2]

        # 🚨 清洗 Mermaid 和 TikZ，去掉可能出现的 Markdown 围栏
        mermaid = data.get("mermaid") or ""
        if not isinstance(mermaid, str):
            mermaid = ""
        mermaid = re.sub(r"^```(?:mermaid)?\s*|\s*```$", "", mermaid.strip(), flags=re.S).strip()

        tikz = data.get("tikz") or ""
        if not isinstance(tikz, str):
            tikz = ""
        tikz = re.sub(r"^```(?:latex|tex)?\s*|\s*```$", "", tikz.strip(), flags=re.S).strip()

        if not framework_md:
            framework_md = CONFIG["fallback_framework_template"].format(
                idea=req.idea, refs_note=CONFIG["fallback_no_refs_found"],
            )
        if not re.match(r"^\s*(flowchart|graph)\s+", mermaid):
            mermaid = CONFIG["fallback_mermaid_flowchart"]
        if not tikz.startswith("\\begin{tikzpicture}"):
            tikz = ""

        return {"framework": framework_md, "references": references,
                "mermaid": mermaid, "tikz": tikz, "sources": candidates}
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


def _execute_tool_sync(name: str, args: dict, default_doc: str = "") -> dict:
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
            doc = (args.get("doc_name") or default_doc).strip()
            if not doc:
                return {"error": "缺少 doc_name"}
            G = nx.DiGraph()
            G.add_node(doc)
            refs = _get_doc_refs(doc)
            for r in refs:
                clean = clean_ref_name(r)
                if clean:
                    G.add_edge(doc, clean)
            try:
                pr = nx.pagerank(G)
            except Exception:
                fb = CONFIG["graph_fallback_pr"]
                pr = {n: fb / max(len(G.nodes()), 1) for n in G.nodes()}
            top_n = CONFIG["graph_agent_top_nodes"]
            top = sorted(pr.items(), key=lambda x: x[1], reverse=True)[:top_n]
            scale = CONFIG["pagerank_scale"]
            return {"pillars": [{"name": k, "score": round(v * scale, 2)} for k, v in top], "total_refs": len(refs)}

        if name == "generate_review":
            topic = (args.get("topic") or default_doc).strip()
            if not topic:
                return {"error": "缺少 topic"}
            all_chunks = collection.get(where={"source": topic})
            parts = []
            if all_chunks and all_chunks.get("documents"):
                sorted_chunks = sorted(zip(all_chunks["ids"], all_chunks["documents"]), key=lambda x: x[0])
                prefix = CONFIG["review_macro_label_prefix"]
                parts = [d for _, d in sorted_chunks[:CONFIG["review_macro_chunks"]] if prefix in d]
            prompt = f"针对「{topic}」，用中文写一段简洁学术综述（核心架构/基石贡献/Future Work），禁止英文段落。\n参考：{chr(10).join(parts) if parts else '暂无'}"
            res = call_llm(prompt)
            return {"review": res.choices[0].message.content}

        # 🚨 Agent 中的 generate_framework 也同步升级
        if name == "generate_framework":
            idea = (args.get("idea") or "").strip()
            if not idea:
                return {"error": "缺少 idea"}
            try:
                qk = {"query_texts": [idea], "n_results": CONFIG["framework_rag_k"]}
                if default_doc:
                    qk["where"] = {"source": default_doc}
                r = collection.query(**qk)
                candidates = []
                if r and r.get("metadatas") and r["metadatas"][0]:
                    for m in r["metadatas"][0]:
                        src = m.get("source")
                        if src and src not in candidates:
                            candidates.append(src)
                        if len(candidates) >= CONFIG["framework_max_candidates"]:
                            break
            except Exception:
                candidates = []
            cand_text = ("\n".join(f"- {c}" for c in candidates)
                         if candidates else CONFIG["fallback_no_candidates_short"])
            
            prompt = f"""写论文框架。必须包含完整 Markdown（## Abstract, ## Introduction, ## Related Work, ## Method, ## Conclusion），每个章节 100-200 字。
References 必须从候选列表选择。
同时生成 Mermaid 架构图（至少 5 个节点）和 TikZ 架构图。
严格返回 JSON：{{"framework_markdown": "...", "references": [], "mermaid": "flowchart TD...", "tikz": "..."}}
Idea：{idea}
候选：{cand_text}"""
            
            try:
                res = call_llm(prompt, is_json=True)
                data = parse_json_loose(res.choices[0].message.content)
            except Exception:
                res = call_llm(prompt)
                data = parse_json_loose(res.choices[0].message.content)
                
            return {
                "framework": data.get("framework_markdown", ""),
                "references": data.get("references", candidates),
                "mermaid": data.get("mermaid", ""),
                "tikz": data.get("tikz", "")
            }

        if name == "translate_academic":
            text = (args.get("text") or "").strip()
            if not text:
                return {"error": "缺少 text"}
            prompt = f"请将以下中文翻译为地道学术英文，只输出译文：\n{text}"
            res = call_llm(prompt)
            return {"result": res.choices[0].message.content}

        if name == "future_work":
            doc = (args.get("doc_name") or default_doc).strip()
            if not doc:
                return {"error": "缺少 doc_name"}
            res = collection.query(
                query_texts=[CONFIG["future_work_query"]],
                n_results=CONFIG["future_work_chunks_per_doc"], where={"source": doc},
            )
            chunks = []
            if res and res.get("documents") and res["documents"][0]:
                for d, m in zip(res["documents"][0], res["metadatas"][0]):
                    if is_reference_type(m):
                        continue
                    chunks.append(d)
            if not chunks:
                return {"error": "未找到 Future Work 片段"}
            prompt = f"从以下片段提取 Future Work，剔除已被后续研究解决的旧 idea，只输出有探索价值的新方向，中文输出：\n{chr(10).join(chunks)}"
            res2 = call_llm(prompt)
            return {"future_work": res2.choices[0].message.content}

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
