"""文档结构化辅助：论文同源判定、页面级结构信号（标题树/图表/公式/参考文献/附录）。

不依赖数据库与 LLM，可被 main.py（入库时解析 PDF）与 ops_extra.py（/doc_pages 实时补充）共用。
"""
import bisect
import re
from typing import Any, Dict, List

# ---------- 论文同源 / 版本判定 ----------
_ARXIV_ID_RE = re.compile(r"(\d{4}\.\d{4,5})", re.I)
_VER_SUFFIX_RE = re.compile(r"[\s_-]*[vV]\d+$")


def paper_key(name: str) -> str:
    """同源标识：优先 arXiv 编号，否则用去掉扩展名与 vN 版本号的文件名主体。"""
    raw = (name or "").strip()
    stem = re.sub(r"\.[A-Za-z0-9]+$", "", raw)
    m = _ARXIV_ID_RE.search(stem)
    if m:
        return "arxiv:" + m.group(1)
    stem = _VER_SUFFIX_RE.sub("", stem)
    return "name:" + stem.strip().lower()


def is_same_paper(a: str, b: str) -> bool:
    ka, kb = paper_key(a), paper_key(b)
    return bool(ka and kb and ka == kb)


# ---------- 结构信号正则 ----------
_REF_HEADING_RE = re.compile(r"^(references|bibliography|参考文献)\s*[:：]?$", re.I)
_APPENDIX_HEADING_RE = re.compile(
    r"^(appendix|appendices|supplementary\s+(?:material|information)|supporting\s+information|附录|补充材料)\b.*$",
    re.I,
)
# 题注：编号后必须接冒号/大写字母/中文，避免把正文里的 "Figure 1.2 depicts ..." 当成题注
_FIG_CAP_RE = re.compile(
    r"^\s*(?i:fig\.?|figure|图)\s*\d{1,3}(?:\.\d{1,3})?\s*(?:[:：]|[A-Z\u4e00-\u9fff])"
)
_TAB_CAP_RE = re.compile(
    r"^\s*(?i:table|tab\.?|表)\s*\d{1,3}(?:\.\d{1,3})?\s*(?:[:：]|[A-Z\u4e00-\u9fff])"
)
_MATH_CMD_RE = re.compile(r"\\[A-Za-z]{2,}")
_MATH_SYMBOL_RE = re.compile(
    r"[=≈≤≥≠±×÷∑∏∫√∞∂∇αβγδεζηθικλμνξπρστυφχψωΓΔΘΛΞΠΣΦΨΩ]"
)
_MATH_HARD_RE = re.compile(r"[=≈≤≥≠±×÷∑∏∫√∞∂∇]")

# 结构抽取上限：长篇书籍也不截断（图表题注按实际数量保留，公式候选保留到上限）
MAX_CAPTIONS = 400      # 单篇文献最多保留的图表题注条数
MAX_FORMULAS = 200      # 单篇文献最多保留的公式片段数
# 公式候选行噪声过滤：一行里夹着两个普通英文单词（散文特征）或私有区乱码 → 不算展示公式
_PROSE_PAIR_RE = re.compile(r"[A-Za-z]{3,}\s+[A-Za-z]{3,}")
_BAD_FX_RE = re.compile(r"[\uf000-\uf8ff\x00-\x08\x0b-\x1f]")
# 代码行（教材里的 PyTorch 示例等）不是数学公式
_CODE_LIKE_RE = re.compile(
    r"(?:\b(?:nn|torch|np|tf|pd)\.|\b(?:import|def|return|print|range|len|str|int)\b"
    r"|\b(?:optimizer|scheduler|criterion|module|self|lambda|DataLoader|TensorDataset)\b"
    r"|\b(?:batch_size|shuffle|epoch_loss|x_batch|y_batch|num_workers|requires_grad)\b"
    r"|\.item\(\)|\.backward\(\)|\.zero_grad\(|__init__|\.py\b|\.to\(device)"
    r"|=\s*(?:model|pred|data|loss)\s*\("
)

# ---- 公式块合并：PDF 文本层常把一个多行公式拆成若干行（分式分母/根号/续行掉到下一行），
#      这里把相邻且语义连续的候选行合成一个完整公式块，并丢掉悬空碎片（如 "= argmin"、单独的 "√dk"）。
_FX_REL_RE = re.compile(r"[=≈≤≥∝→←]")
_FX_DANGLE_RE = re.compile(
    r"(?:[=+\-−·*/^,(\[{]|\\[A-Za-z]+|\b(?:argmin|argmax|min|max|sin|cos|exp|log|softmax|lim))\s*$",
    re.I,
)
_FX_START_CONT_RE = re.compile(r"^[=+\-−·*/^,)\]}]")
_EQ_NUM_RE = re.compile(r"(?<=\s)\(\d{1,2}(?:\.\d+)?\)(?=\s|$)")
_WHERE_PREFIX_RE = re.compile(r"(?i)^where\s+")

# 标题树推断（无书签 PDF 的兜底）
# 兼容 OCR 把编号和标题粘在一起的写法（7Conclusion / 5.2Hardware），但避免把 3D Printing 误判为标题
_NUM_HEADING_RE = re.compile(r"^(\d{1,2}(?:\.\d{1,2}){0,2})\.?\s*(?=[A-Z][a-z]{2,})([A-Z][^\n]{2,78})$")
_ROMAN_HEADING_RE = re.compile(r"^([IVX]{1,4})\.\s+([A-Z][^\n]{2,70})$")
_COMMON_HEADING_RE = re.compile(
    r"^(abstract|introduction|related work|background|method|methods|methodology|approach|"
    r"experiment|experiments|evaluation|results|discussion|conclusion|conclusions|"
    r"future work|acknowledg(e)?ments?|references|bibliography)$",
    re.I,
)
_CJK_HEADING_RE = re.compile(
    r"^(摘\s*要|关键词|引\s*言|绪\s*论|相关工作|研究方法|方\s*法|实\s*验|结果与分析|"
    r"结\s*论|参考文献|致\s*谢|附\s*录.*)$"
)
_APPENDIX_TITLE_RE = re.compile(
    r"^(appendix|appendices|supplementary\s+(?:material|information)|supporting\s+information|附录|补充材料)\b.*$",
    re.I,
)


def is_table_caption_line(line: str) -> bool:
    """该行是否为表格题注（Table N / 表 N）。供扫描件原页裁剪定位题注行。"""
    return bool(_TAB_CAP_RE.match((line or "").strip()))


def is_figure_caption_line(line: str) -> bool:
    """该行是否为图表题注（Figure N / 图 N）。"""
    return bool(_FIG_CAP_RE.match((line or "").strip()))


def empty_structure() -> Dict[str, Any]:
    return {
        "tables": [],
        "table_captions": [],
        "figure_captions": [],
        "figure_pages": [],
        "formula_pages": [],
        "formula_count": 0,
        "formulas": [],
        "references_start_page": 0,
        "appendix_start_page": 0,
    }


def is_formula_line(line: str) -> bool:
    """轻量判断一行是否更像公式而非正文（用于页面级信号统计 + 公式片段抽取）。

    旧版只要出现 "=" 就判公式，会把 "The encoder is composed of a stack of N = 6 ..." 这类
    正文叙述也算进去；这里增加停用词/长度约束，过滤掉含 "=" 的普通句子。
    """
    s = (line or "").strip()
    if len(s) < 4 or len(s) > 150:
        return False
    if _FIG_CAP_RE.match(s) or _TAB_CAP_RE.match(s):
        return False
    if "\\" in s and _MATH_CMD_RE.search(s):
        return True
    if not _MATH_HARD_RE.search(s):
        return False
    words = re.findall(r"[A-Za-z]{2,}", s)
    if len(words) >= 14:
        return False
    # 正文叙述里带等号的句子：含较多英文停用词即判非公式（如 "layers, produce outputs of dimension dmodel = 512."）。
    # 注意不能只按“英文单词个数”一刀切：lrate 公式里 model/step/warmup 这类变量名是正常数学内容。
    stop = [w.lower() for w in words if w.lower() in _FORMULA_STOPWORDS]
    if len(stop) >= 2 or (len(stop) == 1 and len(words) >= 5):
        return False
    # 至少含一个数学结构：运算符/括号/上下标/希腊字母/函数
    if not re.search(r"[=≈≤≥≠±×÷∑∏∫√∞∂∇α-ωΑ-Ω]|[\(\)\[\]\{\}\^_/]", s):
        return False
    return True


_FORMULA_STOPWORDS = {
    "the", "of", "is", "are", "was", "were", "that", "this", "we", "with", "for", "to",
    "and", "or", "in", "on", "as", "by", "from", "an", "a", "it", "be", "has", "have",
    "at", "which", "then", "given", "using", "used", "each", "their", "these", "those",
}


def _new_sets() -> Dict[str, Any]:
    return {"fig_pages": set(), "tab_pages": set(), "formula_pages": set(),
            "formula_keys": set(), "fx": [], "_ln": 0}


def _fx_balanced(t: str) -> bool:
    pairs = {")": "(", "]": "[", "}": "{"}
    stack = []
    for ch in t:
        if ch in "([{":
            stack.append(ch)
        elif ch in ")]}":
            if not stack or stack[-1] != pairs[ch]:
                return False
            stack.pop()
    return not stack


def _fx_complete(t: str) -> bool:
    """公式块是否已经是完整表达式：括号配平，且末尾没有悬空运算符/未完成的函数名。"""
    body = t.rstrip(" .;。；")
    return _fx_balanced(t) and not _FX_DANGLE_RE.search(body)


def _formula_candidate(line: str) -> str:
    """把一行文本规整成公式候选；不是公式/噪声返回空串。"""
    s = re.sub(r"\s+", " ", (line or "").strip())
    if not s:
        return ""
    s = _EQ_NUM_RE.sub(" ", s)
    s = re.sub(r"\s+", " ", s).strip()
    s = _WHERE_PREFIX_RE.sub("", s)
    if not is_formula_line(s):
        return ""
    if not _FX_REL_RE.search(s):
        return ""
    if _CODE_LIKE_RE.search(s) or _BAD_FX_RE.search(s) or _PROSE_PAIR_RE.search(s):
        return ""
    return s


def _merge_formula_cands(cands: List[Any], appendix_pg: int = 0) -> List[Any]:
    """把相邻的公式候选行按连续性合并为完整公式块，再做完整性/去重/上限抽样。

    cands 元素为 (page, line_no, text)，line_no 为页面内的物理行序号（同一页内递增）。
    """
    blocks: List[Dict[str, Any]] = []
    cur: Dict[str, Any] = {}
    for pg, ln, s in (cands or []):
        cont = bool(_FX_START_CONT_RE.match(s))
        if (cur and pg == cur["page"]
                and ((ln == cur["last"] + 1 and (not _fx_complete(cur["text"]) or cont))
                     or (cont and ln <= cur["last"] + 2))):
            # 紧邻的续行（上一块没收尾），或单独以 = / + 等开头的续行公式（如多行推导的下一行）→ 合并
            cur["text"] = cur["text"] + " " + s
            cur["last"] = ln
        else:
            if cur:
                blocks.append(cur)
            cur = {"page": pg, "text": s, "last": ln}
    if cur:
        blocks.append(cur)

    out: List[Any] = []
    seen = set()
    for b in blocks:
        t = re.sub(r"\s+", " ", b["text"]).strip()
        if len(t) < 4 or len(t) > 240:
            continue
        if re.match(r"^[=+−·*/^,)\]]", t) or not _fx_complete(t):
            continue
        if _CODE_LIKE_RE.search(t) or _PROSE_PAIR_RE.search(t) or _BAD_FX_RE.search(t):
            continue
        k = t.lower()
        if k in seen:
            continue
        seen.add(k)
        out.append((int(b["page"]), t))
    if appendix_pg and appendix_pg > 0:
        # 附录是数学准备/推导，正文优先：正文够上限就全用正文，不够再用附录补足
        main_fx = [x for x in out if x[0] < appendix_pg]
        app_fx = [x for x in out if x[0] >= appendix_pg]
        out = main_fx if len(main_fx) >= MAX_FORMULAS else (main_fx + app_fx)[:MAX_FORMULAS]
    if len(out) > MAX_FORMULAS:
        # 超上限时按整篇均匀抽样，避免长篇书籍只展示前几章、后半本一个公式都没有
        step = len(out) / float(MAX_FORMULAS)
        picked, last = [], -1
        for i in range(MAX_FORMULAS):
            j = min(len(out) - 1, int(round(i * step)))
            if j <= last:
                j = min(len(out) - 1, last + 1)
            if j <= last:
                break
            picked.append(j)
            last = j
        out = [out[j] for j in picked]
    return out


def _scan_line(st: Dict[str, Any], sets: Dict[str, Any], pg: int, line: str) -> None:
    s = (line or "").strip()
    sets["_ln"] = int(sets.get("_ln", 0)) + 1
    if not s:
        return
    if not st.get("references_start_page") and _REF_HEADING_RE.match(s):
        st["references_start_page"] = pg
    if not st.get("appendix_start_page") and _APPENDIX_HEADING_RE.match(s):
        st["appendix_start_page"] = pg
    if _FIG_CAP_RE.match(s):
        st["figure_captions"].append({"page": pg, "label": s[:90]})
        sets["fig_pages"].add(pg)
        return
    if _TAB_CAP_RE.match(s):
        st["table_captions"].append({"page": pg, "label": s[:90]})
        sets["tab_pages"].add(pg)
        return
    fx = _formula_candidate(s)
    if fx:
        sets["fx"].append((int(pg), int(sets.get("_ln", 0)), fx))


def _finalize(st: Dict[str, Any], sets: Dict[str, set], max_caps: int = MAX_CAPTIONS) -> Dict[str, Any]:
    st["figure_pages"] = sorted(sets["fig_pages"])
    # 公式：相邻候选行先合并成完整公式块，再校验完整性/去重/封顶；展示条数 = 实际条数
    merged = _merge_formula_cands(sets.get("fx") or [], int(st.get("appendix_start_page", 0) or 0))
    out_f = [{"page": pg, "raw": raw} for pg, raw in merged]
    st["formulas"] = out_f
    st["formula_count"] = len(out_f)
    st["formula_pages"] = sorted({int(x["page"]) for x in out_f})
    # 去重并限制条数
    for key in ("figure_captions", "table_captions"):
        seen = set()
        out = []
        for it in st.get(key) or []:
            k = (it.get("page"), str(it.get("label", "")).strip().lower()[:60])
            if k in seen:
                continue
            seen.add(k)
            out.append(it)
            if len(out) >= max_caps:
                break
        st[key] = out
    return st


class StructureScanner:
    """PDF 入库时逐页喂入文本行 / 图片标记，最后产出 structure。"""

    def __init__(self):
        self.st = empty_structure()
        self._sets = _new_sets()
        self._heading_ref = None
        self._heading_appx = None

    def add_line(self, page: int, line: str) -> None:
        _scan_line(self.st, self._sets, int(page), line)

    def add_heading_line(self, page: int, line: str) -> None:
        """大字号标题行：比正文里的 "Appendix A" 提及更可靠，用来确定参考文献/附录起始页。"""
        s = (line or "").strip()
        if not s:
            return
        if self._heading_ref is None and _REF_HEADING_RE.match(s):
            self._heading_ref = int(page)
        if self._heading_appx is None and _APPENDIX_HEADING_RE.match(s):
            self._heading_appx = int(page)

    def add_figure_page(self, page: int) -> None:
        self._sets["fig_pages"].add(int(page))

    def table_pages(self) -> set:
        """出现表格题注的页码集合（用于只在这些页跑 find_tables，避免全书逐页耗时）。"""
        return set(self._sets.get("tab_pages") or set())

    def result(self) -> Dict[str, Any]:
        res = _finalize(self.st, self._sets)
        if self._heading_ref:
            res["references_start_page"] = self._heading_ref
        if self._heading_appx:
            res["appendix_start_page"] = self._heading_appx
        return res


def _looks_like_toc_page(text: str) -> bool:
    """目录页特征：大量点引导符（`....` 或 `. . . .`），避免把目录里的 References 当成正文标题。"""
    t = str(text or "")
    leaders = len(re.findall(r"\.{4,}|(?:\.\s){4,}", t))
    return leaders >= 8


def text_structure_from_pages(all_pages: Dict[int, List[str]]) -> Dict[str, Any]:
    """从已入库的分页文本块统计结构信号（无 PDF 字节时也可用）。"""
    st = empty_structure()
    sets = _new_sets()
    for pg in sorted(all_pages or {}):
        chunks = all_pages.get(pg) or []
        if _looks_like_toc_page("\n".join(str(c) for c in chunks)):
            continue
        for chunk in chunks:
            for ln in str(chunk).splitlines():
                _scan_line(st, sets, int(pg), ln)
    return _finalize(st, sets)


def merge_structure(base: Dict[str, Any], extra: Dict[str, Any]) -> Dict[str, Any]:
    """合并 PDF 解析得到的结构与文本块统计到的结构（base 优先保留 PDF 表格）。"""
    b = base or {}
    e = extra or {}
    out = empty_structure()
    out["tables"] = list(b.get("tables") or [])
    # 公式：base（PDF 解析/登记表）里的结果为准；只有 base 完全没有公式时才用文本块统计兜底。
    # 之前把两路结果直接拼接，导致 /doc_pages 每次请求都把 Chroma 文本块里重扫出的行级碎片
    # 追加进已清洗的公式列表（条数变多、代码行混回、与前端展示不一致）。
    seen_f = set()
    formulas = []
    src_formulas = list(b.get("formulas") or []) or list(e.get("formulas") or [])
    for it in src_formulas:
        if not isinstance(it, dict):
            continue
        raw = str(it.get("raw", "")).strip()
        k = raw.lower()
        if not raw or k in seen_f:
            continue
        seen_f.add(k)
        item = {"page": int(it.get("page", 0) or 0), "raw": raw}
        if it.get("latex"):
            item["latex"] = str(it.get("latex"))
        # 扫描件公式：保留原页裁剪框与标记（前端用原页裁剪图呈现，不依赖不可靠的 OCR 文本）
        if it.get("crop"):
            item["crop"] = [round(float(x), 4) for x in it["crop"]]
        if it.get("scanned"):
            item["scanned"] = True
        formulas.append(item)
        if len(formulas) >= MAX_FORMULAS:
            break
    out["formulas"] = formulas
    for key in ("table_captions", "figure_captions"):
        seen = set()
        merged = []
        for it in list(b.get(key) or []) + list(e.get(key) or []):
            k = (it.get("page"), str(it.get("label", "")).strip().lower()[:60])
            if k in seen:
                continue
            seen.add(k)
            merged.append(it)
        out[key] = merged[:MAX_CAPTIONS]
    for key in ("figure_pages", "formula_pages"):
        out[key] = sorted(set(int(x) for x in list(b.get(key) or []) + list(e.get(key) or []) if x))
    out["formula_count"] = (
        len(out["formulas"]) if out.get("formulas")
        else max(int(b.get("formula_count", 0) or 0), int(e.get("formula_count", 0) or 0))
    )
    refs = [int(x) for x in (b.get("references_start_page"), e.get("references_start_page")) if x]
    app = [int(x) for x in (b.get("appendix_start_page"), e.get("appendix_start_page")) if x]
    # base 来自 PDF 解析（已跳过目录页），优先采用；缺失时才用文本块统计兜底
    out["references_start_page"] = int(b.get("references_start_page") or (min(refs) if refs else 0) or 0)
    out["appendix_start_page"] = int(b.get("appendix_start_page") or (min(app) if app else 0) or 0)
    if b.get("reference_entries"):
        out["reference_entries"] = b["reference_entries"]
        out["references_count"] = int(b.get("references_count") or len(b["reference_entries"]))
    elif e.get("reference_entries"):
        out["reference_entries"] = e["reference_entries"]
        out["references_count"] = int(e.get("references_count") or len(e["reference_entries"]))
    return out


def infer_toc_from_pages(all_pages: Dict[int, List[str]], max_items: int = 80) -> List[Dict[str, Any]]:
    """PDF 无书签时，按常见编号/章节名启发式推断一~三级标题树。"""
    items: List[Dict[str, Any]] = []
    seen = set()
    in_refs = False
    for pg in sorted(all_pages or {}):
        text = "\n".join(str(c) for c in (all_pages.get(pg) or []))
        for raw in text.splitlines():
            s = raw.strip()
            if not s or len(s) < 3 or len(s) > 90 or s.isdigit():
                continue
            title = ""
            lvl = 0
            if _REF_HEADING_RE.match(s):
                title, lvl = s.rstrip(":："), 1
                in_refs = True
            elif in_refs:
                # 参考文献区内只接受附录作为后续标题，避免把条目当标题
                if _APPENDIX_TITLE_RE.match(s):
                    title, lvl = s[:80], 1
                else:
                    continue
            elif _NUM_HEADING_RE.match(s):
                m = _NUM_HEADING_RE.match(s)
                num, ttl = m.group(1), m.group(2).strip()
                if ttl.endswith((".", ",", ";", ":")) or ttl.count(" ") > 14:
                    continue
                title, lvl = s, min(3, num.count(".") + 1)
            elif _COMMON_HEADING_RE.match(s.rstrip(":.")):
                title, lvl = s.rstrip(":."), 1
            elif _CJK_HEADING_RE.match(s):
                title, lvl = s, 1
            elif _ROMAN_HEADING_RE.match(s):
                m = _ROMAN_HEADING_RE.match(s)
                ttl = m.group(2).strip()
                if ttl.endswith((".", ",", ";", ":")) or ttl.count(" ") > 10:
                    continue
                title, lvl = s, 1
            if not title or not lvl:
                continue
            key = title.lower()
            if key in seen:
                continue
            seen.add(key)
            items.append({"level": lvl, "title": title[:90], "page": int(pg)})
            if len(items) >= max_items:
                return items
    return items


# ---------- 参考文献逐条抽取（结构化：序号 / 文本 / 页码） ----------
_REF_NUM_MARK_RE = re.compile(r"\[(\d{1,3})\]")
# 作者-年份式条目边界：上一条末尾是引用页码数字，新条目以 "Surname, X." 开头
_REF_AY_START_RE = re.compile(r"(?<=[\d])\s+(?=[A-Z][A-Za-z\u00C0-\u024F\u2019'\-]+,\s+[A-Z]\.)")
_REF_YEAR_RE = re.compile(r"\((?:19|20)\d{2}[a-z]?\)")
_REF_PAGE_TAIL_RE = re.compile(r"\s+\d{1,3}(?:,\s*\d{1,3})*\s*$")
_REF_LICENSE_RE = re.compile(r"\s*(?:This work is subject to|\(C\)\s*MIT Press).*$", re.I)
_REF_FIG_TAIL_RE = re.compile(r"\s+(?:Figure|Fig\.|Table)\s*\d+\s*[:.].*$")


def _clean_ref_entry(s: str) -> str:
    t = re.sub(r"\s+", " ", str(s or "")).strip()
    # 去 PDF 断行连字符（Image2StyleGAN / ex- ploration）
    t = re.sub(r"(?<=[a-z])-\s+(?=[a-z])", "", t)
    t = _REF_LICENSE_RE.sub("", t)
    t = _REF_FIG_TAIL_RE.sub("", t)
    t = _REF_PAGE_TAIL_RE.sub("", t)
    return t.strip(" .;,")


_REF_HEAD_ANY_RE = re.compile(r"(?i)(?:^|\s)(?:references|bibliography)\b")
_REF_HEAD_NEXT_RE = re.compile(r"^\s*(?:[:：]\s*)?(?:\[\d{1,3}\]|\d{1,3}\.\s+[A-Z]|[A-Z][A-Za-z\u00C0-\u024F'’\-]+,\s+[A-Z]\.)")


def _cut_from_ref_heading(text: str) -> str:
    """起始页页首可能是正文/表格（如 Table 4 在 References 标题上方）：从最后一个像参考文献
    标题（其后紧跟 [1] / 作者姓+首字母）的 References/Bibliography 处截断，避免把标题上方
    的表格行当成参考文献条目。找不到则原样返回。"""
    cut = -1
    for m in _REF_HEAD_ANY_RE.finditer(text or ""):
        tail = (text or "")[m.end():m.end() + 60]
        if _REF_HEAD_NEXT_RE.match(tail):
            cut = m.end()
    return text[cut:].lstrip() if cut >= 0 else text


_REF_END_LINE_RE = re.compile(r"^\s*(?:\d{1,2}(?:\.\d+)*\s+[A-Z][A-Za-z]|(?:Appendix|Appendices|Supplementary)\b)")


def _cut_before_next_heading(text: str) -> str:
    """参考文献与下一节同页时（如 References 结束后紧接 "12 Attention Visualizations"），
    在下一节标题行处截断，避免最后一条参考文献吞入后文。"""
    lines = (text or "").splitlines()
    for i, ln in enumerate(lines):
        s = ln.strip()
        if not s or s.startswith("["):
            continue
        if len(s) <= 90 and _REF_END_LINE_RE.match(s):
            return "\n".join(lines[:i])
    return text


def parse_reference_entries(
    pages_map: Dict[int, List[str]],
    start_page: int,
    end_page: int = 0,
    max_entries: int = 1500,
    max_chars: int = 420,
) -> List[Dict[str, Any]]:
    """从参考文献起始页起逐条抽取参考文献，返回 [{n, text, page}]。

    兼容两种常见排版：
    - 编号式（[1] Author...，论文）：按 [N] 切条并去重（OCR 可能重复/漏号）；
    - 作者-年份式（Bibliography / 书籍）：按“上条页码数字 + Surname, X.”边界切条。
    """
    if not pages_map or not start_page:
        return []
    pages = sorted(p for p in pages_map if p >= int(start_page) and (not end_page or p <= int(end_page)))
    if not pages:
        return []
    segs: List[tuple] = []
    for k, pg in enumerate(pages):
        raw = "\n".join(str(c) for c in (pages_map.get(pg) or []))
        if segs:
            # 后续页若以“标题式短语”开头（如 "Attention Visualizations"），说明已进入正文/附录，停止收集
            for _ln in raw.splitlines():
                _s = _ln.strip()
                if _s:
                    if len(_s) <= 60 and re.match(r"^[A-Z][A-Za-z]+(?:\s+[A-Z][A-Za-z]+){0,5}$", _s) \
                            and not re.match(r"^(?:Table|Figure|Fig\.|References|Bibliography)\b", _s):
                        raw = ""
                    break
            if not raw.strip():
                break
        raw = re.sub(r"《第 \d+ 页》[：:]?", " ", raw)
        if k == 0:
            raw = _cut_from_ref_heading(raw)
        raw = _cut_before_next_heading(raw)
        raw = re.sub(r"(?m)^\s*\d{1,3}\s*\|\s*(?:Bibliography|References)\s*$", " ", raw)
        raw = re.sub(r"(?i)\b(?:Bibliography|References)\b", " ", raw)
        t = re.sub(r"\s+", " ", raw).strip()
        if t and segs:
            # 参考文献区结束后的正文/图表页（如 "12 Attention Visualizations ..."）不纳入抽取，
            # 避免最后一条参考文献把下一页开头吞进来
            head = t[:160]
            if re.match(r"^\s*(?:\d{1,2}(?:\.\d+)*\s+[A-Z][A-Za-z]|(?:Appendix|Appendices|Acknowledge?ments?)\b)", head) \
                    and len(_REF_NUM_MARK_RE.findall(t[:500])) < 3 \
                    and not _REF_AY_START_RE.search(t[:40]):
                break
        if t:
            segs.append((pg, t))
    if not segs:
        return []
    numbered = len(_REF_NUM_MARK_RE.findall(segs[0][1])) >= 3
    parts: List[str] = []
    spans: List[tuple] = []
    off = 0
    for pg, t in segs:
        parts.append(t)
        spans.append((off, off + len(t), pg))
        off += len(t) + 1
    g = " ".join(parts)
    starts = [s[0] for s in spans]

    def page_at(i: int) -> int:
        idx = bisect.bisect_right(starts, i) - 1
        return int(spans[max(0, idx)][2]) if spans else int(start_page)

    out: List[Dict[str, Any]] = []
    if numbered:
        ms = list(_REF_NUM_MARK_RE.finditer(g))
        seen = set()
        for j, m in enumerate(ms):
            n = m.group(1)
            if n in seen:
                continue
            seen.add(n)
            end = ms[j + 1].start() if j + 1 < len(ms) else len(g)
            txt = _clean_ref_entry(g[m.end():end])
            if len(txt) < 12:
                continue
            out.append({"n": n, "text": txt[:max_chars], "page": page_at(m.start())})
            if len(out) >= max_entries:
                break
    else:
        bounds: List[int] = [0]
        for m in _REF_AY_START_RE.finditer(g):
            if m.start() - bounds[-1] >= 20:
                bounds.append(m.start())
        for j, s in enumerate(bounds):
            e = bounds[j + 1] if j + 1 < len(bounds) else len(g)
            chunk = g[s:e]
            if not _REF_YEAR_RE.search(chunk):
                continue
            txt = _clean_ref_entry(chunk)
            if len(txt) < 20:
                continue
            out.append({"n": str(len(out) + 1), "text": txt[:max_chars], "page": page_at(s)})
            if len(out) >= max_entries:
                break
    return out
