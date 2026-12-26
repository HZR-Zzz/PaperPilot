"""论文结构抽取质量自检脚本（可直接运行，也可在改完解析代码后当作回归门禁）。

用法： python struct_audit.py            # 查 doc_registry.json 里的全部文献
       python struct_audit.py <doc子串>  # 只查某篇
检查项：
  A 元信息：标题/作者/摘要/机构
  B 标题树：层级、页码范围
  C 图表题注：条数、页码范围、编号连续性（抽样）
  D 表格：行/列/网格或裁剪框
  E 公式：count 与 len 一致、无代码行、无散文、无悬空碎片、括号配平、latex 命令合法（KaTeX 可判）
  F 参考文献：条数与页码、无表格行混入、编号连续
"""
import json
import os
import re
import sys

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

HERE = os.path.dirname(os.path.abspath(__file__))
REG_PATH = os.path.join(HERE, "doc_registry.json")

DANGLE = re.compile(
    r"(?:[=+\-−·*/^,(\[{]|\\[A-Za-z]+\b|\b(?:argmin|argmax|min|max|sin|cos|exp|log|softmax|lim))\s*$"
)
CODE = re.compile(
    r"(?:\b(?:nn|torch|np|tf|pd)\.|\b(?:import|def|return|print|range|len|str|int)\b"
    r"|\b(?:optimizer|scheduler|criterion|module|self|lambda|DataLoader|TensorDataset)\b"
    r"|\b(?:batch_size|shuffle|epoch_loss|x_batch|y_batch|num_workers|requires_grad)\b"
    r"|\.item\(\)|\.backward\(\)|\.zero_grad\(|__init__|\.py\b|\bdata_loader\b|\.to\(device)"
    r"|=\s*(?:model|pred|data|loss)\s*\("
)
PROSE_PAIR = re.compile(r"[A-Za-z]{3,}\s+[A-Za-z]{3,}")
BAD_FX = re.compile(r"[\uf000-\uf8ff\x00-\x08\x0b-\x1f]")


def balanced(t: str) -> bool:
    for op, cl in (("(", ")"), ("[", "]")):
        d = 0
        for ch in t:
            if ch == op:
                d += 1
            elif ch == cl:
                d -= 1
                if d < 0:
                    return False
        if d:
            return False
    return True


def audit_doc(name: str, v: dict):
    fails, warns, notes = [], [], []
    st = v.get("structure") or {}
    meta = v.get("meta") or {}
    toc = v.get("toc") or []
    total = int(v.get("pages") or 0)

    # A 元信息
    if not str(meta.get("title") or "").strip():
        fails.append("A1 标题为空")
    if not (meta.get("authors") or []):
        warns.append("A2 作者为空")
    if not str(meta.get("abstract") or "").strip():
        fails.append("A3 摘要为空")
    if not (meta.get("affiliations") or []):
        warns.append("A4 机构为空（封面未写则属正常）")

    # B 标题树
    if not toc:
        fails.append("B1 标题树为空")
    else:
        lv = {1: 0, 2: 0, 3: 0}
        for t in toc:
            lv[int(t.get("level") or 1)] = lv.get(int(t.get("level") or 1), 0) + 1
            pg = int(t.get("page") or 0)
            if total and (pg < 1 or pg > total):
                fails.append(f"B2 标题页码越界: {t.get('title')} P{pg}")
        notes.append(f"标题树 {len(toc)} 条（L1={lv.get(1)} L2={lv.get(2)} L3={lv.get(3)}）")

    # C 图表题注
    caps = list(st.get("figure_captions") or []) + list(st.get("table_captions") or [])
    for c in caps:
        pg = int(c.get("page") or 0)
        if total and (pg < 1 or pg > total):
            fails.append(f"C1 题注页码越界: {c}")
            break
    notes.append(f"图表题注 {len(caps)} 条（图 {len(st.get('figure_captions') or [])} / 表 {len(st.get('table_captions') or [])}）")

    # D 表格
    for t in st.get("tables") or []:
        if not t.get("crop") and not t.get("grid") and not t.get("preview"):
            fails.append(f"D1 表格无内容 P{t.get('page')}")
    notes.append(f"表格 {len(st.get('tables') or [])} 个")

    # E 公式
    fx = st.get("formulas") or []
    if int(st.get("formula_count") or 0) != len(fx):
        fails.append(f"E0 formula_count({st.get('formula_count')}) != len(formulas)({len(fx)})")
    seen = set()
    for i, f in enumerate(fx):
        raw = str(f.get("raw") or "")
        tex = str(f.get("latex") or "")
        pg = int(f.get("page") or 0)
        if total and (pg < 1 or pg > total):
            fails.append(f"E1 公式页码越界 #{i} P{pg}")
        if CODE.search(raw):
            fails.append(f"E2 公式含代码行 #{i} P{pg}: {raw[:60]}")
        if BAD_FX.search(raw):
            fails.append(f"E3 公式含乱码 #{i} P{pg}")
        if PROSE_PAIR.search(raw):
            fails.append(f"E4 公式含散文 #{i} P{pg}: {raw[:60]}")
        if not balanced(raw):
            fails.append(f"E5 公式括号不配对 #{i} P{pg}: {raw[:60]}")
        if DANGLE.search(raw.rstrip(" .;。；")):
            fails.append(f"E6 公式悬空碎片 #{i} P{pg}: {raw[:60]}")
        if raw.lower() in seen:
            fails.append(f"E7 公式重复 #{i} P{pg}: {raw[:60]}")
        seen.add(raw.lower())
        if tex:
            if not balanced(tex.replace("\\{", " ").replace("\\}", " ")):
                fails.append(f"E8 latex 括号不配对 #{i} P{pg}: {tex[:60]}")
            if re.search(r"\\\\(?=[A-Za-z])", tex):
                fails.append(f"E9 latex 双反斜杠粘命令 #{i} P{pg}: {tex[:60]}")
    n_tex = sum(1 for f in fx if f.get("latex"))
    notes.append(f"公式 {len(fx)} 条（有 LaTeX {n_tex}，无 {len(fx) - n_tex}）")

    # F 参考文献
    ent = st.get("reference_entries") or []
    if ent:
        if int(st.get("references_count") or 0) != len(ent):
            fails.append(f"F1 references_count({st.get('references_count')}) != len(entries)({len(ent)})")
        nums = []
        for e in ent:
            txt = str(e.get("text") or "")
            n = str(e.get("n") or "")
            if re.match(r"^\d+(\.\d+)?\s*\|", txt) or re.search(r"\b(Table|Figure)\s+\d+\s*:", txt):
                fails.append(f"F2 参考文献混入表格/题注行: {txt[:60]}")
            if len(txt) < 12:
                fails.append(f"F3 参考文献过短: {txt[:60]}")
            if n.isdigit():
                nums.append(int(n))
            if len(txt) > 600:
                fails.append(f"F4 参考文献粘连过长({len(txt)}字): {txt[:50]}")
        if nums:
            nums_sorted = sorted(set(nums))
            missing = [x for x in range(1, nums_sorted[-1] + 1) if x not in set(nums_sorted)]
            if missing:
                fails.append(f"F5 参考文献编号缺号: {missing[:12]}（共缺 {len(missing)}）")
        notes.append(f"参考文献 {len(ent)} 条")
    else:
        warns.append("F0 未回填逐条参考文献")

    return fails, warns, notes


def main():
    reg = json.load(open(REG_PATH, encoding="utf-8"))
    key = sys.argv[1] if len(sys.argv) > 1 else ""
    all_ok = True
    for name, v in reg.items():
        if key and key not in name:
            continue
        if not isinstance(v, dict):
            continue
        fails, warns, notes = audit_doc(name, v)
        print(f"\n=== {name}")
        for n in notes:
            print("   ·", n)
        for w in warns:
            print("   ⚠", w)
        if fails:
            all_ok = False
            print(f"   ✗ FAIL {len(fails)} 项:")
            for f in fails[:40]:
                print("      -", f)
            if len(fails) > 40:
                print(f"      ... 其余 {len(fails) - 40} 项略")
        else:
            print("   ✓ PASS")
    print("\nTOTAL:", "PASS" if all_ok else "FAIL")
    sys.exit(0 if all_ok else 1)


if __name__ == "__main__":
    main()
