"use client";

/**
 * useAgentStream —— 对接后端 Agent 2.0 的 SSE `/agent`
 *
 * 事件协议（后端 agent2.py 发出，一行一个 JSON）：
 *   meta / stage / plan / step_start / step_end / critic / delta / revision / framework / done / error
 *
 * 用法（替换 page.tsx 里原来的 agentMode 分支，见 README 施工手册 §5）：
 *   const stream = useAgentStream({
 *     apiBase: API_BASE,
 *     onDelta: (t) => setOutput(prev => prev + t),
 *     onRevision: (full) => setOutput(full),
 *     onFramework: (p) => { setPaperFramework(p.framework || ""); ... },
 *   });
 *   await stream.ask(input, selectedDocs.length ? selectedDocs : [activeDoc], conversationId);
 */

import { useCallback, useRef, useState } from "react";

export type AgentEvent =
  | { type: "meta"; conversation_id: string; mode: string }
  | { type: "stage"; stage: string; text: string }
  | {
      type: "plan";
      steps: { id: string; tool: string; args: Record<string, any>; depends_on?: string[]; why?: string }[];
    }
  | { type: "step_start"; id: string; tool: string; args: Record<string, any> }
  | { type: "step_end"; id: string; tool: string; ok: boolean; ms: number; preview: string }
  | { type: "critic"; pass: boolean; issues: string[] }
  | { type: "delta"; text: string }
  | { type: "revision"; text: string }
  | { type: "framework"; payload: any }
  | { type: "done"; answer: string; conversation_id: string; framework_payload: any; pages: string[] }
  | { type: "error"; message: string };

export interface FrameworkPayload {
  framework?: string;
  references?: string[];
  mermaid?: string;
  tikz?: string;
  [k: string]: any;
}

export interface AgentAskResult {
  answer: string;
  events: AgentEvent[];
  conversationId: string;
  framework: FrameworkPayload | null;
}

export interface UseAgentStreamOptions {
  apiBase: string;
  /** 收到流式增量文本（首轮草稿） */
  onDelta?: (delta: string) => void;
  /** Critic 修订完成后，整段替换回答 */
  onRevision?: (fullAnswer: string) => void;
  /** generate_framework 工具产出 */
  onFramework?: (payload: FrameworkPayload) => void;
  /** 一轮结束 */
  onDone?: (ev: Extract<AgentEvent, { type: "done" }>) => void;
  onError?: (message: string) => void;
}

export function useAgentStream(opts: UseAgentStreamOptions) {
  const { apiBase } = opts;
  const optsRef = useRef(opts);
  optsRef.current = opts;

  const [events, setEvents] = useState<AgentEvent[]>([]);
  const [answer, setAnswer] = useState("");
  const [running, setRunning] = useState(false);
  const [conversationId, setConversationId] = useState("");
  const abortRef = useRef<AbortController | null>(null);
  const convRef = useRef("");
  const eventsRef = useRef<AgentEvent[]>([]);
  const frameworkRef = useRef<FrameworkPayload | null>(null);

  const push = useCallback((ev: AgentEvent) => {
    eventsRef.current = [...eventsRef.current, ev];
    setEvents(eventsRef.current);
  }, []);

  const stop = useCallback(() => {
    abortRef.current?.abort();
    abortRef.current = null;
    setRunning(false);
  }, []);

  const ask = useCallback(
    async (message: string, docFilters: string[] = [], convId?: string, bucket: string = ""): Promise<AgentAskResult | null> => {
      const text = (message || "").trim();
      if (!text || running) return null;

      abortRef.current?.abort();
      const ctrl = new AbortController();
      abortRef.current = ctrl;

      eventsRef.current = [];
      frameworkRef.current = null;
      setEvents([]);
      setAnswer("");
      setRunning(true);

      const conv = convId || convRef.current || "";
      const docs = (docFilters || []).filter(Boolean).map(String);

      let acc = "";
      try {
        const res = await fetch(`${apiBase}/agent`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            message: text,
            doc_filter: docs[0] || "",
            doc_filters: docs,
            conversation_id: conv,
            bucket,
          }),
          signal: ctrl.signal,
        });
        if (!res.ok || !res.body) throw new Error(`Agent 请求失败：HTTP ${res.status}`);

        const reader = res.body.getReader();
        const decoder = new TextDecoder("utf-8");
        let buffer = "";

        const dispatch = (raw: string) => {
          const line = raw.trim();
          if (!line.startsWith("data:")) return;
          const payload = line.slice(5).trim();
          if (!payload) return;
          let ev: AgentEvent;
          try {
            ev = JSON.parse(payload);
          } catch {
            return;
          }

          switch (ev.type) {
            case "delta":
              acc += ev.text;
              setAnswer(acc);
              optsRef.current.onDelta?.(ev.text);
              return; // delta 不入 events，避免列表过长
            case "revision":
              acc = ev.text;
              setAnswer(acc);
              optsRef.current.onRevision?.(ev.text);
              return; // 修订结果整段替换，不进思考链列表（前面的 critic 事件已记录问题）
            case "framework":
              frameworkRef.current = ev.payload;
              optsRef.current.onFramework?.(ev.payload);
              push(ev);
              return;
            case "meta":
              if (ev.conversation_id) {
                convRef.current = ev.conversation_id;
                setConversationId(ev.conversation_id);
              }
              push(ev);
              return;
            case "done":
              if (ev.answer) {
                acc = ev.answer;
                setAnswer(acc);
              }
              if (ev.framework_payload) {
                frameworkRef.current = ev.framework_payload;
                optsRef.current.onFramework?.(ev.framework_payload);
              }
              if (ev.conversation_id) {
                convRef.current = ev.conversation_id;
                setConversationId(ev.conversation_id);
              }
              push(ev);
              optsRef.current.onDone?.(ev);
              return;
            case "error":
              push(ev);
              optsRef.current.onError?.(ev.message);
              return;
            default:
              push(ev);
          }
        };

        // SSE 以空行分隔事件块；兼容 \r\n
        // eslint-disable-next-line no-constant-condition
        while (true) {
          const { done, value } = await reader.read();
          if (done) break;
          buffer += decoder.decode(value, { stream: true });
          const blocks = buffer.split(/\r?\n\r?\n/);
          buffer = blocks.pop() || "";
          for (const b of blocks) dispatch(b);
        }
        if (buffer.trim()) dispatch(buffer);
      } catch (e: any) {
        if (e?.name !== "AbortError") {
          const msg = e?.message || String(e);
          eventsRef.current = [...eventsRef.current, { type: "error", message: msg }];
          setEvents(eventsRef.current);
          optsRef.current.onError?.(msg);
        }
      } finally {
        setRunning(false);
        if (abortRef.current === ctrl) abortRef.current = null;
      }
      return {
        answer: acc,
        events: eventsRef.current,
        conversationId: convRef.current,
        framework: frameworkRef.current,
      };
    },
    [apiBase, running, push]
  );

  const reset = useCallback(() => {
    eventsRef.current = [];
    frameworkRef.current = null;
    setEvents([]);
    setAnswer("");
  }, []);

  return { events, answer, running, conversationId, ask, stop, reset };
}
