"use client";

/**
 * AgentStepsCard —— Agent 2.0 思考链卡片（折叠式）
 * 数据源：useAgentStream().events
 * 样式为内联，配色对齐原 page.tsx 的暗色 slate 主题，可直接放进任意容器。
 */

import React, { useMemo, useState } from "react";
import type { AgentEvent } from "./useAgentStream";

const TOOL_LABEL: Record<string, string> = {
  search_local: "本地文献检索",
  read_pages: "按页精读",
  python_eval: "代码沙箱计算",
  cite_check: "引用白名单校验",
  search_arxiv: "arXiv 检索",
  citation_graph: "引用图谱",
  generate_review: "生成综述",
  generate_framework: "生成论文框架",
  translate_academic: "学术翻译",
  future_work: "未来方向挖掘",
};

interface Props {
  events: AgentEvent[];
  /** 默认展开工具调用参数/结果，false = 折叠为单行 */
  defaultOpen?: boolean;
}

export default function AgentStepsCard({ events, defaultOpen = false }: Props) {
  const [openId, setOpenId] = useState<string | null>(null);

  const view = useMemo(() => {
    const stages: Extract<AgentEvent, { type: "stage" }>[] = [];
    const plan: Extract<AgentEvent, { type: "plan" }> = { type: "plan", steps: [] };
    const steps = new Map<string, { id: string; tool: string; args: any; status: "running" | "ok" | "fail"; ms?: number; preview?: string }>();
    const order: string[] = [];
    const critics: Extract<AgentEvent, { type: "critic" }>[] = [];
    const errors: string[] = [];

    for (const ev of events) {
      if (ev.type === "stage") stages.push(ev);
      else if (ev.type === "plan") plan.steps = ev.steps;
      else if (ev.type === "step_start") {
        if (!steps.has(ev.id)) order.push(ev.id);
        steps.set(ev.id, { id: ev.id, tool: ev.tool, args: ev.args, status: "running" });
      } else if (ev.type === "step_end") {
        const cur = steps.get(ev.id) || { id: ev.id, tool: ev.tool, args: {}, status: "running" as const };
        steps.set(ev.id, { ...cur, status: ev.ok ? "ok" : "fail", ms: ev.ms, preview: ev.preview });
      } else if (ev.type === "critic") critics.push(ev);
      else if (ev.type === "error") errors.push(ev.message);
    }
    return { stages, plan, steps, order, critics, errors };
  }, [events]);

  if (events.length === 0) return null;

  const hasFailCritic = view.critics.some((c) => !c.pass);
  const finished = view.steps.size > 0 && view.order.every((id) => view.steps.get(id)?.status !== "running");
  const summary = finished
    ? `已调用 ${view.order.length} 个工具${view.critics.length ? " · 自检完成" : ""}`
    : "Agent 正在思考…";

  return (
    <div
      style={{
        marginBottom: "0.5rem",
        borderRadius: "0.6rem",
        border: "1px solid #24324a",
        background: "linear-gradient(180deg, rgba(15,23,42,0.95), rgba(2,6,23,0.9))",
        fontSize: "0.78rem",
        color: "#94a3b8",
        overflow: "hidden",
      }}
    >
      {/* 头部 */}
      <div
        style={{
          display: "flex", alignItems: "center", gap: "0.45rem",
          padding: "0.5rem 0.7rem", borderBottom: "1px solid #1e293b",
          color: "#fbbf24", fontWeight: 700,
        }}
      >
        <span
          style={{
            display: "inline-block", width: 8, height: 8, borderRadius: "50%",
            background: finished ? (hasFailCritic ? "#f59e0b" : "#22c55e") : "#38bdf8",
            boxShadow: finished ? "none" : "0 0 6px #38bdf8",
          }}
        />
        <span>Agent 思考链</span>
        <span style={{ color: "#64748b", fontWeight: 400, marginLeft: "0.2rem" }}>{summary}</span>
      </div>

      <div style={{ padding: "0.55rem 0.7rem", maxHeight: 260, overflowY: "auto" }}>
        {/* 计划 */}
        {view.plan.steps.length > 0 && (
          <div style={{ marginBottom: "0.45rem", color: "#7dd3fc" }}>
            <div style={{ fontWeight: 600, marginBottom: 2 }}>Planner · 任务拆解</div>
            {view.plan.steps.map((s, i) => (
              <div key={s.id + i} style={{ lineHeight: 1.55 }}>
                {i + 1}. <b style={{ color: "#bae6fd" }}>{TOOL_LABEL[s.tool] || s.tool}</b>
                {s.why ? <span style={{ color: "#64748b" }}> —— {s.why}</span> : null}
              </div>
            ))}
          </div>
        )}

        {/* 工具执行 */}
        {view.order.length > 0 && (
          <div style={{ marginBottom: "0.45rem" }}>
            <div style={{ color: "#a5b4fc", fontWeight: 600, marginBottom: 2 }}>Executor · 工具调用</div>
            {view.order.map((id) => {
              const s = view.steps.get(id)!;
              const open = openId === id || (defaultOpen && openId === null);
              const icon = s.status === "running" ? "◌" : s.status === "ok" ? "✓" : "✗";
              const color = s.status === "running" ? "#38bdf8" : s.status === "ok" ? "#4ade80" : "#f87171";
              return (
                <div key={id} style={{ marginBottom: 3 }}>
                  <div
                    onClick={() => setOpenId(open ? null : id)}
                    style={{ cursor: "pointer", display: "flex", alignItems: "center", gap: "0.35rem", lineHeight: 1.6 }}
                    title="点击展开/收起参数与结果"
                  >
                    <span style={{ color, width: 12 }}>{icon}</span>
                    <span style={{ color: "#cbd5e1" }}>{TOOL_LABEL[s.tool] || s.tool}</span>
                    <span style={{ color: "#475569" }}>({s.tool})</span>
                    {typeof s.ms === "number" && <span style={{ color: "#475569" }}>{s.ms}ms</span>}
                    <span style={{ color: "#334155" }}>{open ? "▾" : "▸"}</span>
                  </div>
                  {open && (
                    <div
                      style={{
                        margin: "2px 0 4px 1.05rem", padding: "0.35rem 0.5rem", borderRadius: 6,
                        background: "rgba(15,23,42,0.9)", border: "1px solid #1e293b",
                        whiteSpace: "pre-wrap", wordBreak: "break-all", fontSize: "0.72rem", color: "#94a3b8",
                      }}
                    >
                      <div>参数：{JSON.stringify(s.args)}</div>
                      {s.preview && <div style={{ marginTop: 3 }}>结果：{s.preview}</div>}
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        )}

        {/* Critic */}
        {view.critics.map((c, i) => (
          <div
            key={i}
            style={{
              marginBottom: "0.35rem", padding: "0.3rem 0.5rem", borderRadius: 6,
              background: c.pass ? "rgba(34,197,94,0.08)" : "rgba(245,158,11,0.1)",
              border: `1px solid ${c.pass ? "rgba(34,197,94,0.35)" : "rgba(245,158,11,0.35)"}`,
              color: c.pass ? "#86efac" : "#fcd34d", lineHeight: 1.55,
            }}
          >
            <b>Critic · {c.pass ? "自检通过：引用页码均可在原文定位" : `发现问题 ${c.issues.length} 处，触发自动修订`}</b>
            {!c.pass && c.issues.map((it, k) => <div key={k}>· {it}</div>)}
          </div>
        ))}

        {/* 错误 */}
        {view.errors.map((m, i) => (
          <div key={i} style={{ color: "#fca5a5", marginBottom: "0.25rem" }}>⚠ {m}</div>
        ))}

        {/* 阶段提示（仅保留最后一个仍在运行的 stage，避免刷屏） */}
        {view.stages.length > 0 && !finished && (
          <div style={{ color: "#475569", marginTop: 2 }}>{view.stages[view.stages.length - 1].text}</div>
        )}
      </div>
    </div>
  );
}
