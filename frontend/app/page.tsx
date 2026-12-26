"use client";

/**
 * PaperPilot —— DeepSeek / 豆包 风格主页面（Chat-first + Canvas 主从面板）
 *
 *  ├─ Sidebar (264px，可折叠 56px)：新建对话 / 会话历史 / 文献库（勾选、阅读、删除、上传）
 *  ├─ ChatPane：空状态 Hero + 4 张能力卡 → 对话流（折叠思考链 + Markdown 正文 + 可点击页码）
 *  └─ CanvasPane（按需滑出）：原文/译文双栏对照 · 引用图谱 · 论文框架
 *
 * 依赖：npm i react-markdown remark-gfm remark-math rehype-katex katex echarts mermaid
 * 后端：需已接入 agent2.py（/agent SSE）与 ops_extra.py（/doc_pages、/translate_stream）
 */

import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import "katex/dist/katex.min.css";
import Sidebar, { type ConvItem } from "./components/Sidebar";
import ChatPane, { type Turn } from "./components/ChatPane";
import CanvasPane, { type CanvasTab } from "./components/CanvasPane";
import ArxivPanel from "./components/ArxivPanel";
import { useAgentStream, type FrameworkPayload } from "./components/useAgentStream";
import { CSS } from "./lib/theme";
import {
  API_BASE,
  listDocs,
  uploadBatch,
  deleteDoc,
  renameDoc,
  getMemoryAttached,
  getMemoryCandidates,
  postMemoryConsent,
  deleteMemoryConversation,
  type DocItem,
  type MemoryCandidate,
} from "./lib/api";

const LS_CONVS = "pp_convs_v1";
const LS_MSGS = (id: string) => `pp_msgs_v1_${id}`;
/* 分桶键：已选文献集合（排序后 join）——同桶才允许带入历史记忆 */
const bucketOfDocs = (docs: string[]) => (docs.length ? [...docs].sort().join("|") : "default");

export default function Home() {
  /* ---------------- 数据 ---------------- */
  const [docs, setDocs] = useState<DocItem[]>([]);
  const [selected, setSelected] = useState<string[]>([]);
  const [activeDoc, setActiveDoc] = useState("");

  const [convs, setConvs] = useState<ConvItem[]>([]);
  const [activeConv, setActiveConv] = useState("");
  const activeConvRef = useRef("");
  activeConvRef.current = activeConv;

  const [turns, setTurns] = useState<Turn[]>([]);
  const [input, setInput] = useState("");
  const [liveQ, setLiveQ] = useState<string | null>(null);
  const [err, setErr] = useState("");

  const [sideCollapsed, setSideCollapsed] = useState(false);
  const [canvasOpen, setCanvasOpen] = useState(false);
  const [canvasTab, setCanvasTab] = useState<CanvasTab>("read");
  const [focusPage, setFocusPage] = useState<number | null>(null);
  const [focusNonce, setFocusNonce] = useState(0);
  const [framework, setFramework] = useState<FrameworkPayload | null>(null);
  const [uploading, setUploading] = useState(false);
  const [arxivOpen, setArxivOpen] = useState(false);

  /* ---------------- 跨对话记忆 M1（摘要 + 同意开关 + 分桶） ---------------- */
  const [memCands, setMemCands] = useState<MemoryCandidate[]>([]);
  const [memSel, setMemSel] = useState<string[]>([]);
  const [memAsked, setMemAsked] = useState(false);
  const [memNonce, setMemNonce] = useState(0);
  const [memBanner, setMemBanner] = useState<{ count: number; text: string } | null>(null);

  const currentBucket = useMemo(
    () => bucketOfDocs(selected.length ? selected : activeDoc ? [activeDoc] : []),
    [selected, activeDoc]
  );

  /* ---------------- Agent 流 ---------------- */
  const stream = useAgentStream({
    apiBase: API_BASE,
    onFramework: (p) => {
      setFramework(p);
      setCanvasTab("framework");
      setCanvasOpen(true);
    },
  });

  /* 新对话首次提问前：拉同桶候选摘要（有才弹「是否带入记忆」卡片） */
  const loadMemCands = useCallback(async (bucket: string) => {
    try {
      const list = await getMemoryCandidates(bucket, "");
      setMemCands(list);
      setMemSel(list.map((c) => c.id));
    } catch {
      setMemCands([]);
      setMemSel([]);
    }
  }, []);

  useEffect(() => {
    if (activeConv) {
      setMemCands([]);
      return;
    }
    if (!memAsked) void loadMemCands(currentBucket);
  }, [activeConv, currentBucket, memAsked, memNonce, loadMemCands]);

  /* ---------------- 启动：读本地会话 + 拉文献库 ---------------- */
  const refreshDocs = useCallback(async (): Promise<DocItem[]> => {
    try {
      const list = await listDocs();
      setDocs(list);
      setActiveDoc((cur) => {
        const ok = cur && list.some((d) => d.name === cur);
        if (ok) return cur;
        const first = list[0]?.name || "";
        if (first) setSelected((sel) => (sel.length ? sel : [first]));
        return first;
      });
      return list;
    } catch (e: any) {
      setErr(String(e?.message || e));
      return [];
    }
  }, []);

  useEffect(() => {
    try {
      const raw = JSON.parse(localStorage.getItem(LS_CONVS) || "[]");
      if (Array.isArray(raw)) setConvs(raw);
    } catch {
      /* ignore */
    }
    void refreshDocs();
  }, [refreshDocs]);

  /* ---------------- 会话 ---------------- */
  const upsertConv = useCallback((cid: string, title: string) => {
    setConvs((prev) => {
      if (prev.some((c) => c.id === cid)) return prev;
      const next: ConvItem[] = [{ id: cid, title: title.slice(0, 26) || "新对话", ts: Date.now() }, ...prev].slice(0, 40);
      try {
        localStorage.setItem(LS_CONVS, JSON.stringify(next));
      } catch {
        /* ignore */
      }
      return next;
    });
  }, []);

  const saveMsgs = (cid: string, ts: Turn[]) => {
    try {
      localStorage.setItem(LS_MSGS(cid), JSON.stringify(ts.map((t) => ({ q: t.q, a: t.a }))));
    } catch {
      /* 超出配额时忽略 */
    }
  };

  const ensureCid = (): string => {
    let cid = activeConvRef.current;
    if (!cid) {
      cid = (globalThis.crypto?.randomUUID?.() || `c${Date.now().toString(36)}`).replace(/-/g, "").slice(0, 12);
      setActiveConv(cid);
      activeConvRef.current = cid;
    }
    return cid;
  };

  const newConv = () => {
    setActiveConv("");
    activeConvRef.current = "";
    setTurns([]);
    setLiveQ(null);
    setFramework(null);
    setErr("");
    setMemBanner(null);
    setMemCands([]);
    setMemSel([]);
    setMemAsked(false);
    setMemNonce((n) => n + 1);
    stream.reset();
  };

  const pickConv = (id: string) => {
    if (stream.running) stream.stop();
    setActiveConv(id);
    activeConvRef.current = id;
    setLiveQ(null);
    setFramework(null);
    setErr("");
    setMemCands([]);
    setMemAsked(true);
    setMemBanner(null);
    stream.reset(); // 注意：绝对不能在 load 之后调用 stream.reset，否则会清掉数据
    // 注：reset 是 React 异步更新，不会动本地 turns
    try {
      const raw = JSON.parse(localStorage.getItem(LS_MSGS(id)) || "[]");
      setTurns(
        Array.isArray(raw)
          ? raw.map((x: any) => ({ q: String(x.q || ""), a: String(x.a || ""), events: [] as Turn["events"] }))
          : []
      );
    } catch {
      setTurns([]);
    }
    // 恢复该对话是否已带入历史记忆（角标）
    void getMemoryAttached(id)
      .then((st) => {
        if (activeConvRef.current !== id) return;
        setMemBanner(st.accepted && st.count ? { count: st.count, text: st.text || "" } : null);
      })
      .catch(() => {
        /* ignore */
      });
  };

  /* 删除单个会话：本地记录 + 后端记忆（轮次/摘要/带入记录）；若删的是当前会话则回到新对话 */
  const deleteConvItem = (id: string) => {
    const isActive = activeConvRef.current === id;
    if (isActive && stream.running) stream.stop();
    setConvs((prev) => {
      const next = prev.filter((c) => c.id !== id);
      try {
        localStorage.setItem(LS_CONVS, JSON.stringify(next));
      } catch {
        /* ignore */
      }
      return next;
    });
    try {
      localStorage.removeItem(LS_MSGS(id));
    } catch {
      /* ignore */
    }
    void deleteMemoryConversation(id).catch(() => {
      /* 记忆文件清理失败不影响本地删除 */
    });
    if (isActive) newConv();
  };

  /* 清空全部会话 */
  const clearConvs = () => {
    if (!convs.length) return;
    if (!window.confirm(`清空全部 ${convs.length} 个会话？（不可恢复）`)) return;
    if (stream.running) stream.stop();
    const ids = convs.map((c) => c.id);
    setConvs([]);
    try {
      localStorage.setItem(LS_CONVS, "[]");
      ids.forEach((id) => localStorage.removeItem(LS_MSGS(id)));
    } catch {
      /* ignore */
    }
    ids.forEach((id) => {
      void deleteMemoryConversation(id).catch(() => {
        /* ignore */
      });
    });
    newConv();
  };

  /* ---------------- 跨对话记忆：同意 / 拒绝 ---------------- */
  const onMemoryToggle = (id: string) => {
    setMemSel((prev) => (prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id]));
  };

  const onMemoryAccept = async (ids: string[]) => {
    const cid = ensureCid();
    const bucket = bucketOfDocs(selected.length ? selected : activeDoc ? [activeDoc] : []);
    setMemAsked(true);
    setMemCands([]);
    try {
      const r = await postMemoryConsent({ conversation_id: cid, bucket, source_ids: ids, accept: true });
      if (!r.ok) {
        setErr(r.message || "所选记忆已失效或不属于当前文献");
        return;
      }
      setMemBanner(r.count ? { count: r.count, text: r.text || "" } : null);
    } catch (e: any) {
      setErr(String(e?.message || e));
    }
  };

  const onMemoryDecline = async () => {
    const cid = ensureCid();
    const bucket = bucketOfDocs(selected.length ? selected : activeDoc ? [activeDoc] : []);
    setMemAsked(true);
    setMemCands([]);
    setMemBanner(null);
    try {
      await postMemoryConsent({ conversation_id: cid, bucket, source_ids: [], accept: false });
    } catch {
      /* 拒绝不阻塞开聊；记录失败只影响审计 */
    }
  };

  /* ---------------- 发送 ---------------- */
  const doSend = async (textOverride?: string) => {
    const q = (textOverride ?? input).trim();
    if (!q || stream.running) return;

    setErr("");
    setInput("");

    const cid = ensureCid();
    upsertConv(cid, q);

    const target = selected.length ? selected : activeDoc ? [activeDoc] : [];
    const bucket = bucketOfDocs(target);
    setLiveQ(q);
    setMemCands([]);
    const res = await stream.ask(q, target, cid, bucket);
    setLiveQ(null);

    if (res) {
      const turn: Turn = { q, a: res.answer, events: res.events };
      // 用户中途切换了会话：结果只写回它自己的会话，不污染当前视图
      if (activeConvRef.current === cid) {
        setTurns((prev) => {
          const next = [...prev, turn];
          saveMsgs(cid, next);
          return next;
        });
      } else {
        try {
          const prevRaw = JSON.parse(localStorage.getItem(LS_MSGS(cid)) || "[]");
          const arr = Array.isArray(prevRaw) ? prevRaw : [];
          arr.push({ q, a: res.answer });
          localStorage.setItem(LS_MSGS(cid), JSON.stringify(arr));
        } catch {
          /* ignore */
        }
      }
      if (res.framework && activeConvRef.current === cid) {
        setFramework(res.framework);
        setCanvasTab("framework");
        setCanvasOpen(true);
      }
    } else {
      setErr("请求未完成，请稍后重试");
    }
  };

  const onStop = () => stream.stop();

  /* ---------------- 文献库操作 ---------------- */
  const pickDoc = (name: string) => {
    setActiveDoc(name);
    // 点文献名 = 打开阅读，同时把该文献「加入」已选而不是覆盖已选，避免多选被清成 1 篇
    setSelected((prev) => (prev.includes(name) ? prev : [...prev, name]));
    setCanvasTab("read");
    setCanvasOpen(true);
    setFocusPage(null);
  };

  const toggleSelect = (name: string) => {
    setSelected((prev) => (prev.includes(name) ? prev.filter((x) => x !== name) : [...prev, name]));
  };

  const removeDocFromSelection = (name: string) => {
    setSelected((prev) => prev.filter((x) => x !== name));
  };

  const deleteDocItem = async (name: string) => {
    if (!window.confirm(`从文献库删除《${name}》？（不可恢复）`)) return;
    try {
      await deleteDoc(name);
      setSelected((prev) => prev.filter((x) => x !== name));
      if (activeDoc === name) {
        setActiveDoc("");
        setFocusPage(null);
      }
      await refreshDocs();
    } catch (e: any) {
      setErr(String(e?.message || e));
    }
  };

  const renameDocItem = async (oldName: string, newName: string) => {
    try {
      const r = await renameDoc(oldName, newName);
      const finalName = String(r?.new || newName);
      setSelected((prev) => prev.map((x) => (x === oldName ? finalName : x)));
      setActiveDoc((cur) => (cur === oldName ? finalName : cur));
      await refreshDocs();
    } catch (e: any) {
      setErr(String(e?.message || e));
    }
  };

  const handleUpload = async (files: File[], force = false): Promise<void> => {
    if (!files.length) return;
    setUploading(true);
    setErr("");
    try {
      const data = await uploadBatch(files, force);
      const results = data.results || [];
      const okItems = results.filter((r: any) => r.status === "success");
      const dups = results.filter((r: any) => r.status === "duplicate");
      const bad = results.filter((r: any) => r.status && r.status !== "success" && r.status !== "duplicate");

      await refreshDocs();

      if (okItems.length) {
        const last = okItems[okItems.length - 1];
        setActiveDoc(last.filename);
        // 本次上传成功的全部加入已选（保留原有已选），批量上传后可直接多篇对比
        setSelected((prev) =>
          Array.from(new Set([...prev, ...okItems.map((r: any) => String(r.filename))]))
        );
        setCanvasTab("read");
        setCanvasOpen(true);
        setFocusPage(null);
      }

      if (dups.length) {
        const msg = dups
          .map((d: any) =>
            d.same_source
              ? `· ${d.filename} 与《${d.existing}》为同一论文的不同版本（同源直接判重）${d.version_hint ? "\n   " + d.version_hint : ""}`
              : `· ${d.filename} 与《${d.existing}》高度相似（${d.similarity}%）${d.version_hint ? "\n   " + d.version_hint : ""}`
          )
          .join("\n");
        const keepNewer = dups.some((d: any) => /建议保留/.test(String(d.version_hint || "")));
        const ask = keepNewer
          ? `检测到疑似重复/同源文献：\n${msg}\n\n点「取消」保留库中较新版本（推荐）；点「确定」仍用新文件覆盖旧版。`
          : `检测到疑似重复文献：\n${msg}\n\n点「确定」用新文件覆盖并重新入库，点「取消」保留现有版本。`;
        if (window.confirm(ask)) {
          const names = dups.map((d: any) => d.filename);
          const again = files.filter((f) => names.includes(f.name));
          if (again.length) {
            setUploading(false);
            return handleUpload(again, true);
          }
        } else {
          // 保留旧版本：把重复的那几篇从选中中移除并提示
          setErr(dups.map((d: any) => `${d.filename} 未入库（保留《${d.existing}》）`).join("；"));
        }
      }

      if (bad.length) {
        setErr(bad.map((b: any) => `${b.filename || "文件"}：${b.message || "解析失败"}`).join("；"));
      }
    } catch (e: any) {
      setErr(String(e?.message || e));
    } finally {
      setUploading(false);
    }
  };

  /* ---------------- Canvas 联动 ---------------- */
  const onPage = (page: number) => {
    if (!activeDoc && selected.length) setActiveDoc(selected[0]);
    setFocusPage(page);
    setFocusNonce((n) => n + 1);
    setCanvasTab("read");
    setCanvasOpen(true);
  };

  const openGraph = () => {
    setCanvasTab("graph");
    setCanvasOpen(true);
  };

  /* arXiv 下载入库成功后：刷新文献库、选中并打开阅读面板 */
  const onArxivDownloaded = async (filename: string) => {
    await refreshDocs();
    setActiveDoc(filename);
    setSelected((prev) => (prev.includes(filename) ? prev : [...prev, filename]));
    setCanvasTab("read");
    setCanvasOpen(true);
    setFocusPage(null);
  };

  /* ---------------- 渲染 ---------------- */
  return (
    <div className="pp-shell">
      <style>{CSS}</style>

      <Sidebar
        collapsed={sideCollapsed}
        onToggleCollapse={() => setSideCollapsed((v) => !v)}
        docs={docs}
        selected={selected}
        activeDoc={activeDoc}
        onPickDoc={pickDoc}
        onToggleSelect={toggleSelect}
        onDeleteDoc={deleteDocItem}
        onRenameDoc={(o, n) => void renameDocItem(o, n)}
        onUploadFiles={(fs) => void handleUpload(fs)}
        uploading={uploading}
        conversations={convs}
        activeConv={activeConv}
        onNewConv={newConv}
        onPickConv={pickConv}
        onDeleteConv={deleteConvItem}
        onClearConvs={clearConvs}
      />

      <ChatPane
        turns={turns}
        liveQ={liveQ}
        liveEvents={stream.events}
        liveAnswer={stream.answer}
        running={stream.running}
        input={input}
        setInput={setInput}
        onSend={() => void doSend()}
        onStop={onStop}
        onQuickAsk={(q) => void doSend(q)}
        selected={selected}
        activeDoc={activeDoc}
        docCount={docs.length}
        onRemoveDoc={removeDocFromSelection}
        onUploadFiles={(fs) => void handleUpload(fs)}
        uploading={uploading}
        onPage={onPage}
        onOpenGraph={openGraph}
        onOpenArxiv={() => setArxivOpen(true)}
        onOpenCanvas={() => {
          if (!activeDoc && selected.length) setActiveDoc(selected[0]);
          setCanvasOpen(true);
        }}
        error={err}
        memoryCandidates={memCands}
        memorySelected={memSel}
        onMemoryToggle={onMemoryToggle}
        onMemoryAccept={(ids) => void onMemoryAccept(ids)}
        onMemoryDecline={() => void onMemoryDecline()}
        memoryBanner={memBanner}
      />

      <CanvasPane
        open={canvasOpen}
        tab={canvasTab}
        onTab={(t) => {
          if (t === "graph" && !activeDoc && selected.length) setActiveDoc(selected[0]);
          setCanvasTab(t);
        }}
        onClose={() => setCanvasOpen(false)}
        doc={activeDoc}
        docs={selected.length ? selected : activeDoc ? [activeDoc] : []}
        focusPage={focusPage}
        focusNonce={focusNonce}
        framework={framework}
      />

      <ArxivPanel
        open={arxivOpen}
        onClose={() => setArxivOpen(false)}
        onDownloaded={onArxivDownloaded}
        docs={docs.map((d) => d.name)}
      />
    </div>
  );
}
