"""按 PDF 页坐标把表格重建为行列网格（供表格题按列对齐作答）。

背景：PDF 文本提取（逐词换行）会丢失表格列对齐与缺省空值，LLM 读线性化文本容易
“串列”（如把 EN-DE 的 BLEU 复制给 EN-FR）。这里用 PyMuPDF 的词坐标按 y 聚行、
按表头列锚 x 归列，重建出 markdown 表格；失败返回空，调用方退回原文本。
"""
from __future__ import annotations

import re
from typing import Any, Dict, List

import fitz  # noqa: F401  (调用方/离线脚本也可从此处复用)


def _rows_of(page, bbox, ytol: float = 3.5):
    words = [w for w in page.get_text("words")
             if w[2] > bbox[0] - 2 and w[0] < bbox[2] + 2 and w[3] > bbox[1] - 2 and w[1] < bbox[3] + 2]
    words.sort(key=lambda w: (w[1] + w[3]) / 2)
    rows: List[List[Any]] = []
    for w in words:
        yc = (w[1] + w[3]) / 2
        if rows and abs(yc - rows[-1][0]) <= ytol:
            rows[-1][1].append(w)
            ys = [(x[1] + x[3]) / 2 for x in rows[-1][1]]
            rows[-1][0] = sum(ys) / len(ys)
        else:
            rows.append([yc, [w]])
    return rows


def _groups(ws, gap: float = 6.0):
    ws = sorted(ws, key=lambda w: w[0])
    out, cur, x1 = [], [], None
    for w in ws:
        if cur and w[0] - x1 > gap:
            out.append(cur)
            cur = []
        cur.append(w)
        x1 = max(w[2], x1 or w[2])
    if cur:
        out.append(cur)
    return out


def _gtext(g) -> str:
    t = " ".join(w[4] for w in g)
    if "·" in t:
        t = re.sub(r"\b10(\d{2})\b", r"10^\1", t)   # 上标 10^20 在词表里是 1020
    return re.sub(r"\s+", " ", t).strip()


def _gbox(g):
    return min(w[0] for w in g), max(w[2] for w in g)


def extract_page_tables(page) -> List[Dict[str, Any]]:
    """返回该页重建出的表格列表：[{header, rows, markdown}]；识别失败返回 []。"""
    out: List[Dict[str, Any]] = []
    try:
        tabs = page.find_tables().tables
    except Exception:  # noqa: BLE001
        return out
    for tb in tabs:
        try:
            bbox = tb.bbox
            rows = _rows_of(page, bbox)
            if len(rows) < 3:
                continue
            grs = [_groups(ws) for _, ws in rows]
            has_num = [any(re.search(r"\d", _gtext(g)) and not re.search(r"Table|Figure", _gtext(g))
                           for g in rg[1:]) for rg in grs]
            data_start = next((i for i, h in enumerate(has_num) if h), None)
            if data_start is None or data_start == 0:
                continue
            head_idxs = list(range(data_start))
            anchor_i = max(head_idxs, key=lambda i: len(grs[i]))
            anchors = grs[anchor_i]
            if len(anchors) < 2:
                continue
            # 若锚行首组单独位于最左（与第二组间距大），它是第一列（模型/类型列）的标题
            first_is_label = (_gbox(anchors[1])[0] - _gbox(anchors[0])[1]) > 15
            val_anchors = anchors[1:] if first_is_label else anchors
            if len(val_anchors) < 1:
                continue
            acenters = [(_gbox(a)[0] + _gbox(a)[1]) / 2 for a in val_anchors]
            aleft = _gbox(val_anchors[0])[0]
            header: List[str] = [""]
            if first_is_label:
                header[0] = _gtext(anchors[0])
            else:
                for j in range(0, anchor_i):
                    for g in grs[j]:
                        if _gbox(g)[1] < aleft:
                            header[0] = _gtext(g)
                header[0] = header[0] or "Model"
            # 列名 = 数值列标题 + 覆盖该列的上层跨列标签
            for a in val_anchors:
                ax0, ax1 = _gbox(a)
                pre = []
                for j in range(0, anchor_i):
                    for g in grs[j]:
                        gx0, gx1 = _gbox(g)
                        gt = _gtext(g)
                        if gx1 > ax0 and gx0 < ax1 and gt and gt not in (header[0],):
                            pre.append(gt)
                header.append(" ".join(pre + [_gtext(a)]).strip())
            data_rows: List[List[str]] = []
            for i in range(data_start, len(grs)):
                cells = ["" for _ in header]
                ok = False
                for g in grs[i]:
                    t = _gtext(g)
                    if not t:
                        continue
                    gx0, gx1 = _gbox(g)
                    if gx0 < aleft - 10:
                        cells[0] = (cells[0] + " " + t).strip()
                        ok = True
                        continue
                    # 归最近列锚：以组的最左边界测距（数值居中/上标会让右边界越界）
                    d = [abs(gx0 - c) for c in acenters]
                    ci = min(range(len(d)), key=d.__getitem__)
                    cells[1 + ci] = (cells[1 + ci] + " " + t).strip()
                    ok = True
                if ok and any(c for c in cells[1:]):
                    data_rows.append([c or "未给出" for c in cells])
            if len(data_rows) < 1:
                continue
            md = ["| " + " | ".join(header) + " |",
                  "|" + "|".join(["---"] * len(header)) + "|"]
            md += ["| " + " | ".join(r) + " |" for r in data_rows]
            out.append({"header": header, "rows": data_rows, "markdown": "\n".join(md)})
        except Exception:  # noqa: BLE001
            continue
    return out


def extract_pdf_grids(pdf_bytes: bytes, pages: List[int] | None = None) -> Dict[int, Dict[str, Any]]:
    """对 PDF 逐页重建表格，返回 {页码: grid}（仅保留结构简单、可靠的表：列数 2~6、行数 ≤ 15）。
    pages 给定时只处理这些页（上传时只跑结构表页，避免全书逐页扫描耗时）。"""
    grids: Dict[int, Dict[str, Any]] = {}
    try:
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    except Exception:  # noqa: BLE001
        return grids
    targets = sorted(set(int(p) for p in pages)) if pages else list(range(1, len(doc) + 1))
    try:
        for pno in targets:
            if pno < 1 or pno > len(doc):
                continue
            try:
                for t in extract_page_tables(doc[pno - 1]):
                    cols = len(t.get("header") or [])
                    nrows = len(t.get("rows") or [])
                    if 2 <= cols <= 6 and 1 <= nrows <= 15:
                        grids[pno] = t
                        break
            except Exception:  # noqa: BLE001
                continue
    finally:
        try:
            doc.close()
        except Exception:  # noqa: BLE001
            pass
    return grids


if __name__ == "__main__":
    import sys
    p = sys.argv[1]
    pno = int(sys.argv[2])
    d = fitz.open(p)
    res = extract_page_tables(d[pno - 1])
    if not res:
        print("(no grid)")
    for t in res:
        print(t["markdown"])
        print("-" * 60)
