"use client";

/**
 * ChatPane —— 中间对话区：空状态 Hero + 能力卡、消息流、输入框（拖拽上传）
 * 有消息时呈 DeepSeek 布局：用户气泡右对齐，助手消息带折叠思考链卡片 + Markdown 正文。
 */

import React, { useEffect, useRef, useState } from "react";
import AgentStepsCard from "./AgentStepsCard";
import Markdown from "./Markdown";
import type { AgentEvent } from "./useAgentStream";
import type { MemoryCandidate } from "../lib/api";

export interface Turn {
  q: string;
  a: string;
  events: AgentEvent[];
}

interface Props {
  turns: Turn[];
  liveQ: string | null;
  liveEvents: AgentEvent[];
  liveAnswer: string;
  running: boolean;

  input: string;
  setInput: (v: string) => void;
  onSend: () => void;
  onStop: () => void;
  /** 推荐提问：点击直接发送（不等输入框状态） */
  onQuickAsk?: (q: string) => void;

  selected: string[];
  activeDoc: string;
  docCount: number;
  onRemoveDoc: (name: string) => void;
  onUploadFiles: (files: File[]) => void;
  uploading: boolean;

  onPage: (page: number) => void;
  onOpenGraph: () => void;
  onOpenCanvas: () => void;
  onOpenArxiv: () => void;
  error?: string;

  /* 跨对话记忆 M1：同意开关 + 记忆角标 */
  memoryCandidates?: MemoryCandidate[];
  memorySelected?: string[];
  onMemoryToggle?: (id: string) => void;
  onMemoryAccept?: (ids: string[]) => void;
  onMemoryDecline?: () => void;
  memoryBanner?: { count: number; text: string } | null;
}

const SUGGESTIONS: Array<{ icon: string; title: string; desc: string; prompt?: string; kind?: "graph" }> = [
  { icon: "📖", title: "读懂这篇论文", desc: "这篇论文的核心贡献是什么？请分三点说明", prompt: "这篇论文的核心贡献是什么？请分三点说明，并标注页码。" },
  { icon: "🧮", title: "算一算指标", desc: "用 python_eval 把 BLEU 从 41.0 提到 41.8 算成百分比", prompt: "把 BLEU 从 41.0 提升到 41.8，提升百分比是多少？请用 python_eval 计算，并说明它对不上之前哪项结论。" },
  { icon: "🕸", title: "生成引用图谱", desc: "点一下直接打开右侧「引用图谱」页签，从已选文献挖基石论文", kind: "graph" },
  { icon: "✍️", title: "从 Idea 写框架", desc: "点一下把要求填入输入框；发送后结果在右侧「框架」页签展示", prompt: "帮我生成论文框架，我的 Idea 是：" },
];

// 推荐提问：按选中 1 篇 / 多篇动态给出，点一下直接发送（不用记问法）
const QUICK_SINGLE = [
  "这篇的主要内容是什么，分三点",
  "用到什么方法",
  "这篇的最后一章讲什么",
  "作者是谁",
  "这篇的核心贡献是什么",
];
const QUICK_MULTI = [
  "对比两篇的主要内容",
  "对比两篇的方法",
  "对比两篇对注意力机制的讲法",
];

export default function ChatPane(p: Props) {
  const scrollerRef = useRef<HTMLDivElement | null>(null);
  const taRef = useRef<HTMLTextAreaElement | null>(null);
  const [dragOver, setDragOver] = useState(false);

  // 自动滚动到底部
  useEffect(() => {
    const el = scrollerRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [p.turns.length, p.liveAnswer, p.liveEvents.length, p.liveQ]);

  // 输入框随内容自适应高度
  useEffect(() => {
    const ta = taRef.current;
    if (!ta) return;
    ta.style.height = "auto";
    ta.style.height = Math.min(150, ta.scrollHeight) + "px";
  }, [p.input]);

  const send = () => {
    if (p.running || !p.input.trim()) return;
    p.onSend();
  };

  const empty = p.turns.length === 0 && !p.liveQ;

  return (
    <div
      className="pp-main"
      onDragOver={(e) => {
        if (e.dataTransfer?.types?.includes("Files")) {
          e.preventDefault();
          setDragOver(true);
        }
      }}
      onDragLeave={() => setDragOver(false)}
      onDrop={(e) => {
        e.preventDefault();
        setDragOver(false);
        const fs = Array.from(e.dataTransfer?.files || []).filter(
          (f) => f.type === "application/pdf" || f.name.toLowerCase().endsWith(".pdf")
        );
        if (fs.length) p.onUploadFiles(fs);
      }}
    >
      {/* 顶部条 */}
      <div className="pp-topbar">
        <div className="pp-topbar-title">
          {p.activeDoc
            ? `当前文献：${p.activeDoc}${p.selected.length > 1 ? ` · 已选 ${p.selected.length} 篇` : ""}`
            : "PaperPilot · 科研 Agent"}
        </div>
        <button className="pp-topbar-btn" onClick={p.onOpenCanvas} title="打开右侧 原文/图谱/框架 面板">
          📄 阅读面板
        </button>
        <button className="pp-topbar-btn" onClick={p.onOpenArxiv} title="按关键词追踪 arXiv 最新论文，可下载入库">
          🔍 arXiv
        </button>
      </div>

      {/* 消息滚动区 */}
      <div className="pp-chat" ref={scrollerRef}>
        {p.memoryCandidates && p.memoryCandidates.length > 0 && (
          <div className="pp-memcard">
            <div className="pp-memcard-head">🧠 要带上上次聊的记忆吗？</div>
            <div className="pp-memcard-sub">
              来自同一文献的上一个对话（仅作背景参考，与当前说法冲突以当前为准）；不同意则本对话空白开始。
            </div>
            {p.memoryCandidates.map((c) => (
              <label key={c.id} className="pp-memcard-item">
                <input
                  type="checkbox"
                  checked={(p.memorySelected || []).includes(c.id)}
                  onChange={() => p.onMemoryToggle?.(c.id)}
                />
                <span className="pp-memcard-title">{c.title}</span>
                <span className="pp-memcard-dim">{c.summary_head || "（无摘要）"}</span>
              </label>
            ))}
            <div className="pp-memcard-actions">
              <button
                className="pp-membtn primary"
                disabled={!(p.memorySelected || []).length}
                onClick={() => p.onMemoryAccept?.(p.memorySelected || [])}
              >
                带入记忆继续（{(p.memorySelected || []).length}）
              </button>
              <button className="pp-membtn" onClick={p.onMemoryDecline}>
                空白开始
              </button>
            </div>
          </div>
        )}

        {p.memoryBanner && p.memoryBanner.count > 0 && (
          <details className="pp-membar">
            <summary>🧠 本次回答参考了 {p.memoryBanner.count} 条历史记忆 ▸ 查看</summary>
            <pre>{p.memoryBanner.text}</pre>
          </details>
        )}

        {empty ? (
          <div className="pp-hero">
            <h1>把一篇论文，读成一场对话</h1>
            <p>上传 PDF 或选择文献库里的论文，问它任何问题；每个结论都带可点击的原文页码。</p>

            <div className="pp-cards">
              {SUGGESTIONS.map((s) => (
                <div
                  key={s.title}
                  className="pp-card"
                  onClick={() => {
                    if (s.kind === "graph") p.onOpenGraph();
                    else if (s.prompt) p.setInput(s.prompt);
                  }}
                >
                  <b>
                    {s.icon} {s.title}
                  </b>
                  <span>{s.desc}</span>
                </div>
              ))}
            </div>

            <div className="pp-kbd">
              {p.docCount === 0 ? (
                <>还没有文献 · 直接拖入 PDF，或 <kbd>点左侧「上传 PDF 到文献库」</kbd></>
              ) : (
                <>已入库 {p.docCount} 篇 · 在左侧勾选文献可做多篇对比 · <kbd>Enter</kbd> 发送 / <kbd>Shift+Enter</kbd> 换行</>
              )}
            </div>
          </div>
        ) : (
          <div className="pp-thread">
            {p.turns.map((t, i) => (
              <div key={i}>
                <div className="pp-user-bubble">{t.q}</div>
                <div className="pp-assistant">
                  <div className="pp-assistant-head">
                    <span className="pp-avatar">P</span>
                    <span>PaperPilot</span>
                  </div>
                  <AgentStepsCard events={t.events} />
                  <Markdown text={t.a} onPage={p.onPage} />
                </div>
              </div>
            ))}

            {p.liveQ && (
              <div>
                <div className="pp-user-bubble">{p.liveQ}</div>
                <div className="pp-assistant">
                  <div className="pp-assistant-head">
                    <span className="pp-avatar">P</span>
                    <span>{p.running ? "Agent 正在思考…" : "PaperPilot"}</span>
                  </div>
                  <AgentStepsCard events={p.liveEvents} />
                  {p.liveAnswer ? (
                    <Markdown text={p.liveAnswer} onPage={p.onPage} />
                  ) : p.running ? (
                    <span className="pp-typing">
                      <i />
                      <i />
                      <i />
                    </span>
                  ) : null}
                </div>
              </div>
            )}

            {p.error && (
              <div style={{ color: "#dc2626", fontSize: 13, marginBottom: 14 }}>⚠ {p.error}</div>
            )}
          </div>
        )}
      </div>

      {/* 输入区 */}
      <div className="pp-composer-wrap">
        <div className="pp-composer">
          {p.selected.length > 0 && (
            <div className="pp-attach-row">
              {p.selected.map((d) => (
                <span key={d} className="pp-chip" title={d}>
                  📄 {d}
                  <button title="取消选择" onClick={() => p.onRemoveDoc(d)}>
                    ×
                  </button>
                </span>
              ))}
            </div>
          )}

          {p.selected.length > 0 && (
            <div className="pp-quick-row">
              <span className="pp-quick-label">试试这样问</span>
              {(p.selected.length > 1 ? QUICK_MULTI : QUICK_SINGLE).map((q) => (
                <button
                  key={q}
                  className="pp-quick"
                  disabled={p.running}
                  title="点击直接发送"
                  onClick={() => p.onQuickAsk?.(q)}
                >
                  {q}
                </button>
              ))}
            </div>
          )}

          <div className="pp-input-row">
            <textarea
              ref={taRef}
              className="pp-input"
              rows={1}
              value={p.input}
              placeholder={
                p.selected.length > 1
                  ? `向已选 ${p.selected.length} 篇文献对比提问…（Enter 发送）`
                  : p.selected.length === 1
                  ? `向《${p.selected[0]}》提问…（Enter 发送）`
                  : "问点什么… 例如：这篇论文的核心贡献是什么？（Enter 发送）"
              }
              onChange={(e) => p.setInput(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
                  e.preventDefault();
                  send();
                }
              }}
            />
            {p.running ? (
              <button className="pp-send stop" title="停止生成" onClick={p.onStop}>
                ■
              </button>
            ) : (
              <button className="pp-send" title="发送" disabled={!p.input.trim()} onClick={send}>
                ↑
              </button>
            )}
          </div>

          <div className="pp-composer-hint">
            <span>内容由 AI 生成，仅供参考；页码引用经自动校验，重要结论请点 [Page N] 回原文核对</span>
            <span>{p.input.length}/4000</span>
          </div>
        </div>
      </div>

      {dragOver && <div className="pp-drop">松开鼠标，上传 PDF 到文献库</div>}
    </div>
  );
}
