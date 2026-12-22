"use client";

/**
 * ToolsPane —— 右侧「工具」页签：
 *   对比（/compare）· 综述（/generate_review）· 未来方向（/future_work）· 去重与差异（/parse_only + /dedup + /diff）
 */

import React, { useState } from "react";
import {
  checkDedup,
  compareDocs,
  diffDocs,
  extractFutureWork,
  generateReview,
  parseOnly,
} from "../lib/api";
import Markdown from "./Markdown";

interface Props {
  doc: string;
  docs: string[];
}

type SubTab = "compare" | "review" | "future" | "dedup";

const SUBS: Array<{ id: SubTab; label: string }> = [
  { id: "compare", label: "⚖️ 多文献对比" },
  { id: "review", label: "📚 生成综述" },
  { id: "future", label: "🌱 未来方向" },
  { id: "dedup", label: "🧬 去重与差异" },
];

export default function ToolsPane({ doc, docs }: Props) {
  const [sub, setSub] = useState<SubTab>("compare");

  const targetDocs = docs.length ? docs : doc ? [doc] : [];
  const reviewDoc = doc || targetDocs[0] || "";

  /* ---------------- 对比 ---------------- */
  const [aspect, setAspect] = useState("");
  const [compareBusy, setCompareBusy] = useState(false);
  const [compareText, setCompareText] = useState("");
  const [compareErr, setCompareErr] = useState("");

  const runCompare = async () => {
    if (compareBusy) return;
    if (targetDocs.length < 2) {
      setCompareErr("请先在左侧勾选至少 2 篇文献（按住复选框多选）");
      return;
    }
    setCompareBusy(true);
    setCompareErr("");
    setCompareText("");
    try {
      const out = await compareDocs(targetDocs, aspect.trim());
      setCompareText(out || "无结果");
    } catch (e: any) {
      setCompareErr(String(e?.message || e));
    } finally {
      setCompareBusy(false);
    }
  };

  /* ---------------- 综述 ---------------- */
  const [reviewBusy, setReviewBusy] = useState(false);
  const [reviewText, setReviewText] = useState("");
  const [reviewErr, setReviewErr] = useState("");

  const runReview = async () => {
    if (reviewBusy) return;
    if (!reviewDoc) {
      setReviewErr("请先在左侧点选一篇文献");
      return;
    }
    setReviewBusy(true);
    setReviewErr("");
    setReviewText("");
    try {
      const out = await generateReview(reviewDoc);
      setReviewText(out || "无结果");
    } catch (e: any) {
      setReviewErr(String(e?.message || e));
    } finally {
      setReviewBusy(false);
    }
  };

  /* ---------------- 未来方向 ---------------- */
  const [futureBusy, setFutureBusy] = useState(false);
  const [futureText, setFutureText] = useState("");
  const [futureErr, setFutureErr] = useState("");

  const runFuture = async () => {
    if (futureBusy) return;
    if (!targetDocs.length) {
      setFutureErr("请先选择文献");
      return;
    }
    setFutureBusy(true);
    setFutureErr("");
    setFutureText("");
    try {
      const out = await extractFutureWork(doc, targetDocs);
      setFutureText(out || "无结果");
    } catch (e: any) {
      setFutureErr(String(e?.message || e));
    } finally {
      setFutureBusy(false);
    }
  };

  /* ---------------- 去重与差异 ---------------- */
  const [file1, setFile1] = useState<File | null>(null);
  const [file2, setFile2] = useState<File | null>(null);
  const [dedupBusy, setDedupBusy] = useState<"dedup" | "diff" | "">("");
  const [dedupText, setDedupText] = useState("");
  const [dedupErr, setDedupErr] = useState("");

  /* 文件名主体相同、仅版本号不同（如 xxxv1 与 xxxv7）时给出同源提示 */
  const versionHint = (() => {
    if (!file1 || !file2 || file1.name === file2.name) return "";
    const base = (n: string) =>
      n
        .replace(/\.[^.]+$/, "")
        .replace(/[\s_-]*v\d+$/i, "")
        .toLowerCase()
        .trim();
    const a = base(file1.name);
    return a && a === base(file2.name) ? "疑似同一论文的不同版本" : "";
  })();

  const runDedup = async (action: "dedup" | "diff") => {
    if (dedupBusy) return;
    if (!file1 || !file2) {
      setDedupErr("请先选择两个 PDF 文件");
      return;
    }
    setDedupBusy(action);
    setDedupErr("");
    setDedupText(action === "dedup" ? "解析比对中..." : "解析并分析差异中...");
    try {
      const t1 = await parseOnly(file1);
      const t2 = await parseOnly(file2);
      if (action === "dedup") {
        const r = await checkDedup(t1, t2);
        const sim = r.similarity ?? "?";
        const verdict = r.is_duplicate ? "达到重复阈值" : "未达重复阈值";
        const source = versionHint ? `，${versionHint}` : "";
        setDedupText(`相似度 ${sim}%（${verdict}${source}）\n\n${r.message || ""}`);
      } else {
        const r = await diffDocs(t1, t2);
        if (r.error) throw new Error(r.error);
        setDedupText(`【差异总结】\n${r.diff_summary || "无结果"}`);
      }
    } catch (e: any) {
      setDedupText("");
      setDedupErr(String(e?.message || e));
    } finally {
      setDedupBusy("");
    }
  };

  return (
    <div className="pp-tools">
      <div className="pp-tools-subtabs">
        {SUBS.map((s) => (
          <button
            key={s.id}
            className={`pp-tools-subtab${sub === s.id ? " on" : ""}`}
            onClick={() => setSub(s.id)}
          >
            {s.label}
          </button>
        ))}
      </div>

      {sub === "compare" && (
        <div className="pp-tools-sec">
          <div className="pp-tools-desc">
            对已选文献做结构化对比（方法、数据集、创新点、局限等）。当前已选：
            {targetDocs.length ? (
              <span className="pp-tools-docs">{targetDocs.join("、")}</span>
            ) : (
              <span className="pp-tools-dim">未选择文献</span>
            )}
          </div>
          <div className="pp-tools-row">
            <input
              className="pp-tools-input"
              value={aspect}
              onChange={(e) => setAspect(e.target.value)}
              placeholder="对比维度（可选，如：方法、数据集、实验结论）"
            />
            <button className="pp-mini-btn primary" disabled={compareBusy} onClick={() => void runCompare()}>
              {compareBusy ? "对比中…" : "多文献对比"}
            </button>
          </div>
          {pureCountHint(targetDocs.length)}
          {compareErr && <div className="pp-tools-err">{compareErr}</div>}
          {compareText && (
            <div className="pp-tools-result">
              <Markdown text={compareText} />
            </div>
          )}
        </div>
      )}

      {sub === "review" && (
        <div className="pp-tools-sec">
          <div className="pp-tools-desc">
            基于本地文献生成精炼学术综述。当前文献：
            {reviewDoc ? <span className="pp-tools-docs">{reviewDoc}</span> : <span className="pp-tools-dim">未选择</span>}
          </div>
          <div className="pp-tools-row">
            <button className="pp-mini-btn primary" disabled={reviewBusy} onClick={() => void runReview()}>
              {reviewBusy ? "生成中…" : "生成综述"}
            </button>
          </div>
          {reviewErr && <div className="pp-tools-err">{reviewErr}</div>}
          {reviewText && (
            <div className="pp-tools-result">
              <Markdown text={reviewText} />
            </div>
          )}
        </div>
      )}

      {sub === "future" && (
        <div className="pp-tools-sec">
          <div className="pp-tools-desc">
            从已选文献中提取 Future Work，并过滤已解决方向。当前范围：
            {targetDocs.length ? (
              <span className="pp-tools-docs">{targetDocs.join("、")}</span>
            ) : (
              <span className="pp-tools-dim">未选择文献</span>
            )}
          </div>
          <div className="pp-tools-row">
            <button className="pp-mini-btn primary" disabled={futureBusy} onClick={() => void runFuture()}>
              {futureBusy ? "提取中…" : "提取未来方向"}
            </button>
          </div>
          {futureErr && <div className="pp-tools-err">{futureErr}</div>}
          {futureText && (
            <div className="pp-tools-result">
              <Markdown text={futureText} />
            </div>
          )}
        </div>
      )}

      {sub === "dedup" && (
        <div className="pp-tools-sec">
          <div className="pp-tools-desc">
            选择两个 PDF：本地查重看相似度与建议，或比较旧版/新版差异并总结改动。
          </div>
          <div className="pp-tools-file">
            <label>文件 1（旧版 / 待检测）：</label>
            <input
              type="file"
              accept=".pdf"
              onChange={(e) => {
                setFile1(e.target.files?.[0] || null);
                setDedupText("");
                setDedupErr("");
              }}
            />
            {file1 && <span className="pp-tools-fname">{file1.name}</span>}
          </div>
          <div className="pp-tools-file">
            <label>文件 2（新版 / 对照）：</label>
            <input
              type="file"
              accept=".pdf"
              onChange={(e) => {
                setFile2(e.target.files?.[0] || null);
                setDedupText("");
                setDedupErr("");
              }}
            />
            {file2 && <span className="pp-tools-fname">{file2.name}</span>}
          </div>
          <div className="pp-tools-row">
            <button
              className="pp-mini-btn primary"
              disabled={!!dedupBusy}
              onClick={() => void runDedup("dedup")}
            >
              {dedupBusy === "dedup" ? "检测中…" : "开始检测"}
            </button>
            <button
              className="pp-mini-btn"
              disabled={!!dedupBusy}
              onClick={() => void runDedup("diff")}
            >
              {dedupBusy === "diff" ? "分析中…" : "查看差异"}
            </button>
          </div>
          {dedupErr && <div className="pp-tools-err">{dedupErr}</div>}
          {dedupText && <div className="pp-tools-result"><Markdown text={dedupText} /></div>}
        </div>
      )}
    </div>
  );
}

function pureCountHint(n: number) {
  if (n >= 2) return null;
  return <div className="pp-tools-hint">至少勾选 2 篇文献才能对比（当前 {n} 篇）</div>;
}
