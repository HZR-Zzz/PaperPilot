"use client";

/**
 * CanvasPane —— 右侧工作区（DeepSeek「主从面板」的从面板）
 * 三个页签：
 *   read      原文 / 译文双栏对照（按页懒加载 + 整页一键翻译 + 译文缓存）
 *   graph     ECharts 力导向引用图谱（PageRank 节点大小，role 着色）
 *   framework Agent 生成论文框架后的 Markdown + References + Mermaid 实时渲染
 */

import React, { useCallback, useEffect, useRef, useState } from "react";
import katex from "katex";
import {
  API_BASE,
  fetchDocPages,
  analyzeDoc,
  fetchGraph,
  textAction,
  translateStream,
  csvToChart,
  type GraphResult,
  type TextActionKind,
  type CsvChartResult,
  type TocItem,
  type DocMeta,
  type DocStructure,
} from "../lib/api";
import { UI } from "../uiConstants";
import type { FrameworkPayload } from "./useAgentStream";
import Markdown from "./Markdown";
import ToolsPane from "./ToolsPane";

export type CanvasTab = "read" | "graph" | "framework" | "chart" | "tools";

/** References / Bibliography 标题识别（适配按页返回的文本：标题可能位于页首） */
const REF_HEAD_RE = /(?:^|\n)\s*(?:References|Bibliography|参考文献)\s*(?:\r?\n|$)/i;

function findRefStart(text: string): number {
  const m = REF_HEAD_RE.exec(text || "");
  return m ? m.index : -1;
}

function findAllCites(text: string, refId: number): number[] {
  const out: number[] = [];
  const re = new RegExp(`\\[${refId}\\]`, "g");
  let m: RegExpExecArray | null;
  while ((m = re.exec(text))) out.push(m.index);
  return out;
}

/** KaTeX 渲染公式；解析失败/无 latex 时由调用方退回原文 */
function Tex({ tex }: { tex: string }) {
  const src = React.useMemo(() => String(tex || "").replace(/\\+\s*$/, "").trim(), [tex]);
  const html = React.useMemo(() => {
    try {
      return katex.renderToString(src, {
        displayMode: false,
        throwOnError: true,
        strict: "ignore",
        output: "html",
      });
    } catch {
      return "";
    }
  }, [src]);
  if (!html) return <code className="pp-tex-raw">{tex.replace(/\\+\s*$/, "")}</code>;
  return <span className="pp-tex" dangerouslySetInnerHTML={{ __html: html }} />;
}

interface Props {
  open: boolean;
  tab: CanvasTab;
  onTab: (t: CanvasTab) => void;
  onClose: () => void;
  doc: string;
  docs: string[];
  focusPage: number | null;
  /** 每次点击引用 chip 递增：同一页重复点击也能重新触发高光/滚动 */
  focusNonce?: number;
  framework: FrameworkPayload | null;
}

export default function CanvasPane(p: Props) {
  const { open, tab, doc, docs, focusPage, focusNonce, framework } = p;

  /* ---------------- 原文对照 ---------------- */
  const [pageNums, setPageNums] = useState<number[]>([]);
  const [cur, setCur] = useState(0);
  const [textByPage, setTextByPage] = useState<Record<number, string>>({});
  // 译文按「段号槽位」存：后端并发逐段推送可能乱序到达，这里按 i 落位、渲染时按段号排序
  const [trByPage, setTrByPage] = useState<Record<number, Record<number, string>>>({});
  const [trBusy, setTrBusy] = useState<number | null>(null);
  const [trAllBusy, setTrAllBusy] = useState(false);
  const [trAllDone, setTrAllDone] = useState(0);
  const [msg, setMsg] = useState("");
  const trAbort = useRef<AbortController | null>(null);
  const bodyRef = useRef<HTMLDivElement | null>(null);
  // 标题树（PDF 书签目录 / 无书签时的启发式推断）与双栏联动滚动
  const [toc, setToc] = useState<TocItem[]>([]);
  const [syncScroll, setSyncScroll] = useState(true);
  // 细粒度解析结果：文献元信息（标题/作者/机构/摘要）+ 结构化信号（表格/图表/公式/参考文献/附录）
  const [meta, setMeta] = useState<DocMeta>({});
  const [structure, setStructure] = useState<DocStructure>({});
  const [metaBusy, setMetaBusy] = useState(false);
  const [metaMsg, setMetaMsg] = useState("");
  const origColRef = useRef<HTMLDivElement | null>(null);
  const trColRef = useRef<HTMLDivElement | null>(null);
  const syncLock = useRef<{ src: "L" | "R" | null; until: number }>({ src: null, until: 0 });
  const focusRef = useRef<number | null>(focusPage);
  focusRef.current = focusPage;
  // 引用 chip 跳转高光：{ page, seq }；seq 变化强制重播动画（同页重复点击也能看到）
  const [flash, setFlash] = useState<{ page: number; seq: number } | null>(null);
  const flashTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const paperRef = useRef<HTMLDivElement | null>(null);
  // References 起始页（用于判断当前 [N] 是正文引用还是文末条目）
  const refStartPageRef = useRef<number | null>(null);
  const textByPageRef = useRef(textByPage);
  textByPageRef.current = textByPage;
  // [N] 双向跳转后的高亮目标
  const [refHl, setRefHl] = useState<{ page: number; offset: number; id: number; seq: number } | null>(null);
  const [locating, setLocating] = useState(false);
  const refTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  // 划词三连击悬浮窗
  const [selText, setSelText] = useState("");
  const [popup, setPopup] = useState({ x: 0, y: 0, visible: false });
  const [popupResult, setPopupResult] = useState("");
  const [popupErr, setPopupErr] = useState(false);
  const [popupLoading, setPopupLoading] = useState(false);
  const popupRef = useRef<HTMLDivElement | null>(null);
  const popupAbort = useRef<AbortController | null>(null);

  /* ---------------- CSV 图表 ---------------- */
  const [chartType, setChartType] = useState("auto");
  const [chartBusy, setChartBusy] = useState(false);
  const [chartErr, setChartErr] = useState("");
  const [chartName, setChartName] = useState("");
  const [chartRes, setChartRes] = useState<CsvChartResult | null>(null);
  const [tikzCopied, setTikzCopied] = useState(false);
  const [zoomImg, setZoomImg] = useState<{ src: string; label: string; page: number } | null>(null);

  /* 大图弹层：Esc 关闭 */
  useEffect(() => {
    if (!zoomImg) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setZoomImg(null);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [zoomImg]);
  const curText = textByPage[cur];

  const noteRefStart = useCallback((list: { page: number; text: string }[]) => {
    let found = refStartPageRef.current;
    for (const it of list) {
      if (found != null && it.page >= found) continue;
      if (findRefStart(it.text) >= 0) found = it.page;
    }
    refStartPageRef.current = found;
  }, []);

  const mergePages = useCallback(
    (list: { page: number; text: string }[]) => {
      if (!list.length) return;
      noteRefStart(list);
      setTextByPage((prev) => {
        const m = { ...prev };
        for (const it of list) m[it.page] = it.text;
        return m;
      });
    },
    [noteRefStart],
  );

  // 切换文献：重置并加载页清单 + 前两页
  useEffect(() => {
    if (!open) return;
    if (!doc) {
      setPageNums([]);
      setToc([]);
      setMeta({});
      setStructure({});
      setTextByPage({});
      setTrByPage({});
      setCur(0);
      setMsg("");
      return;
    }
    let alive = true;
    setMsg("");
    setToc([]);
    setMeta({});
    setStructure({});
    setMetaMsg("");
    setTextByPage({});
    setTrByPage({});
    setRefHl(null);
    refStartPageRef.current = null;
    // 从引用 chip 直接打开 Canvas 时：直接把目标页一起拉回，避免「首两页」响应覆盖目标页
    const applyInfo = (r: Awaited<ReturnType<typeof fetchDocPages>>) => {
      if (r.toc && r.toc.length) setToc(r.toc);
      if (r.meta && Object.keys(r.meta).length) setMeta(r.meta);
      if (r.structure) setStructure(r.structure);
    };
    fetchDocPages(doc, focusRef.current != null ? [focusRef.current] : [], 2)
      .then((r) => {
        if (!alive) return;
        setPageNums(r.page_numbers);
        applyInfo(r);
        noteRefStart(r.pages);
        const m: Record<number, string> = {};
        r.pages.forEach((x) => (m[x.page] = x.text));
        setTextByPage(m);
        setCur(focusRef.current ?? r.pages[0]?.page ?? r.page_numbers[0] ?? 0);
      })
      .catch((e) => alive && setMsg(String(e?.message || e)));
    // 新上传文献的元信息由后台任务提取，约 3 秒后再补拉一次（拿不到则保留空，可点卡片内「重新解析」）
    const infoTimer = setTimeout(() => {
      fetchDocPages(doc, [], 1)
        .then((r) => {
          if (alive) applyInfo(r);
        })
        .catch(() => undefined);
    }, 3500);
    return () => {
      alive = false;
      clearTimeout(infoTimer);
    };
  }, [open, doc, noteRefStart]);

  // 从引用 chip 跳转：切页 + 拉取该页 + 滚动到页首 + 约 3 秒高光闪烁
  useEffect(() => {
    if (!open || focusPage == null || !doc) return;
    setCur(focusPage);
    setFlash({ page: focusPage, seq: Date.now() });
    if (flashTimer.current) clearTimeout(flashTimer.current);
    flashTimer.current = setTimeout(() => setFlash(null), 3200);
    let alive = true;
    fetchDocPages(doc, [focusPage])
      .then((r) => alive && mergePages(r.pages))
      .catch(() => undefined);
    // 等本帧渲染出目标页后再回到顶部
    const raf = requestAnimationFrame(() =>
      requestAnimationFrame(() => {
        bodyRef.current?.scrollTo({ top: 0, behavior: "smooth" });
        origColRef.current?.scrollTo({ top: 0, behavior: "smooth" });
        trColRef.current?.scrollTo({ top: 0, behavior: "smooth" });
      }),
    );
    return () => {
      alive = false;
      cancelAnimationFrame(raf);
    };
  }, [open, doc, focusPage, focusNonce, mergePages]);

  // [N] 跳转定位：等目标页渲染完成后滚动到该引用并保持约 3 秒高亮
  const refHlLoaded = refHl ? textByPage[refHl.page] !== undefined : false;
  useEffect(() => {
    if (!refHl || refHl.page !== cur || !refHlLoaded) return;
    const raf = requestAnimationFrame(() => {
      const root = paperRef.current;
      if (!root) return;
      const el = root.querySelector(`span[data-offset="${refHl.offset}"]`) as HTMLElement | null;
      if (el) el.scrollIntoView({ behavior: "smooth", block: "center" });
    });
    if (refTimer.current) clearTimeout(refTimer.current);
    refTimer.current = setTimeout(() => setRefHl(null), 3000);
    return () => cancelAnimationFrame(raf);
  }, [refHl, cur, refHlLoaded]);

  // 点悬浮窗外部关闭划词弹窗（点窗内不关）
  useEffect(() => {
    const onDown = (e: MouseEvent) => {
      if (popupRef.current?.contains(e.target as Node)) return;
      setPopup((prev) => (prev.visible ? { ...prev, visible: false } : prev));
    };
    window.addEventListener("mousedown", onDown);
    return () => window.removeEventListener("mousedown", onDown);
  }, []);

  // 切页 / 换文献 / 离开 read 时收起划词弹窗并中止未完成的划词请求
  useEffect(() => {
    setPopup((prev) => (prev.visible ? { ...prev, visible: false } : prev));
    popupAbort.current?.abort();
    popupAbort.current = null;
    setPopupLoading(false);
  }, [doc, cur, tab]);

  useEffect(
    () => () => {
      if (flashTimer.current) clearTimeout(flashTimer.current);
      if (refTimer.current) clearTimeout(refTimer.current);
      popupAbort.current?.abort();
    },
    [],
  );

  // 离开 read 页签 / 卸载时中止正在进行的翻译
  useEffect(() => {
    if (tab !== "read") {
      trAbort.current?.abort();
      trAbort.current = null;
      setTrBusy(null);
      setTrAllBusy(false);
    }
  }, [tab]);
  useEffect(() => () => trAbort.current?.abort(), []);

  // 切页 / 换文献后：双栏各自回到顶部（双栏是独立滚动容器）
  useEffect(() => {
    if (tab !== "read") return;
    origColRef.current?.scrollTo({ top: 0 });
    trColRef.current?.scrollTo({ top: 0 });
    syncLock.current = { src: null, until: 0 };
  }, [cur, doc, tab]);

  // 双栏联动滚动：按可滚动进度比例同步；短时间锁防止两侧互相触发抖动
  const handleColScroll = (src: "L" | "R") => {
    if (!syncScroll) return;
    const now = Date.now();
    if (syncLock.current.src && syncLock.current.src !== src && now < syncLock.current.until) return;
    syncLock.current = { src, until: now + 140 };
    const from = src === "L" ? origColRef.current : trColRef.current;
    const to = src === "L" ? trColRef.current : origColRef.current;
    if (!from || !to) return;
    const mf = from.scrollHeight - from.clientHeight;
    const mt = to.scrollHeight - to.clientHeight;
    if (mf <= 0 || mt <= 0) return;
    const ratio = Math.max(0, Math.min(1, from.scrollTop / mf));
    to.scrollTop = ratio * mt;
  };

  // 标题树跳转：定位到章节所在页（未加载则懒加载）
  const jumpToToc = (pg: number) => {
    if (!pg || !doc) return;
    setCur(pg);
    setPageNums((prev) => (prev.includes(pg) ? prev : [...prev, pg].sort((a, b) => a - b)));
    if (textByPage[pg] === undefined) {
      fetchDocPages(doc, [pg])
        .then((r) => mergePages(r.pages))
        .catch((e) => setMsg(String(e?.message || e)));
    }
  };

  const goPage = (delta: number) => {
    if (!pageNums.length) return;
    const idx = Math.max(0, pageNums.indexOf(cur));
    const ni = Math.min(pageNums.length - 1, Math.max(0, idx + delta));
    const np = pageNums[ni];
    if (np === undefined || np === cur) return;
    setCur(np);
    if (textByPage[np] === undefined) {
      fetchDocPages(doc, [np])
        .then((r) => mergePages(r.pages))
        .catch((e) => setMsg(String(e?.message || e)));
    }
  };

  const translateCurrent = async () => {
    if (!doc || !cur) return;
    trAbort.current?.abort();
    const ctrl = new AbortController();
    trAbort.current = ctrl;
    setMsg("");
    setTrBusy(cur);
    setTrByPage((prev) => ({ ...prev, [cur]: {} }));
    try {
      await translateStream({ doc, pages: [cur] }, ctrl.signal, (ev: any) => {
        if (ev.type === "paras") {
          const items = (ev.items || [])
            .map((it: any) => ({ i: Number(it.i) || 0, dst: String(it.dst || "").trim() }))
            .filter((x: any) => x.dst);
          if (!items.length) return;
          setTrByPage((prev) => {
            const slots = { ...(prev[ev.page] || {}) };
            for (const it of items) slots[it.i] = it.dst;
            return { ...prev, [ev.page]: slots };
          });
        } else if (ev.type === "page_error" || ev.type === "error") {
          setMsg(String(ev.message || "翻译失败"));
        }
      });
    } catch (e: any) {
      if (e?.name !== "AbortError") setMsg(String(e?.message || e));
    } finally {
      if (trAbort.current === ctrl) {
        trAbort.current = null;
        setTrBusy(null);
      }
    }
  };

  // 整篇翻译：后端按页推进（已有译文的页直接命中缓存），前端逐页落槽位并显示进度
  const translateAll = async () => {
    if (!doc) return;
    trAbort.current?.abort();
    const ctrl = new AbortController();
    trAbort.current = ctrl;
    setMsg("");
    setTrAllBusy(true);
    setTrAllDone(0);
    try {
      await translateStream({ doc, all: true }, ctrl.signal, (ev: any) => {
        if (ev.type === "page_start") {
          const pg = Number(ev.page) || 0;
          setTrByPage((prev) => (prev[pg] ? prev : { ...prev, [pg]: {} }));
        } else if (ev.type === "paras") {
          const items = (ev.items || [])
            .map((it: any) => ({ i: Number(it.i) || 0, dst: String(it.dst || "").trim() }))
            .filter((x: any) => x.dst);
          if (!items.length) return;
          setTrByPage((prev) => {
            const slots = { ...(prev[ev.page] || {}) };
            for (const it of items) slots[it.i] = it.dst;
            return { ...prev, [ev.page]: slots };
          });
        } else if (ev.type === "page_done") {
          setTrAllDone((d) => d + 1);
        } else if (ev.type === "page_error" || ev.type === "error") {
          setMsg(String(ev.message || "整篇翻译失败"));
        }
      });
    } catch (e: any) {
      if (e?.name !== "AbortError") setMsg(String(e?.message || e));
    } finally {
      if (trAbort.current === ctrl) {
        trAbort.current = null;
        setTrAllBusy(false);
      }
    }
  };

  // 导出中英对照：Markdown / HTML（原文 + 译文按页对照，公式与代码保持英文原文）
  const exportTranslation = (kind: "md" | "html") => {
    const pages = Object.keys(trByPage)
      .map(Number)
      .filter((pg) => Object.keys(trByPage[pg] || {}).length > 0)
      .sort((a, b) => a - b);
    if (!pages.length) {
      setMsg("还没有译文可导出：请先点「翻译本页」或「整篇翻译」");
      return;
    }
    const title = String(meta.title || doc || "文献");
    const pageText = (pg: number) => {
      const slots = trByPage[pg] || {};
      return Object.keys(slots)
        .map(Number)
        .sort((a, b) => a - b)
        .map((i) => slots[i])
        .join("\n\n");
    };
    let content = "";
    let mime = "";
    let ext = "";
    if (kind === "md") {
      content = `# ${title}\n\n> 中英对照译文（原文 + 机器翻译；公式、引用编号与代码保留英文）\n\n`;
      for (const pg of pages) {
        content += `## Page ${pg}\n\n### 原文\n\n${String(textByPage[pg] || "").trim()}\n\n### 译文\n\n${pageText(pg).trim()}\n\n`;
      }
      mime = "text/markdown;charset=utf-8";
      ext = "md";
    } else {
      const esc = (s: string) =>
        s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
      const body = pages
        .map(
          (pg) =>
            `<section><h2>Page ${pg}</h2><div class="cols"><div><h3>原文</h3><pre>${esc(
              String(textByPage[pg] || "").trim()
            )}</pre></div><div><h3>译文</h3><pre>${esc(pageText(pg).trim())}</pre></div></div></section>`
        )
        .join("\n");
      content = `<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8"><title>${esc(
        title
      )} · 中英对照</title><style>body{font-family:-apple-system,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;margin:32px;line-height:1.7;color:#1f2937}h1{font-size:22px}h2{margin-top:28px;border-bottom:1px solid #e5e7eb;padding-bottom:6px}.cols{display:grid;grid-template-columns:1fr 1fr;gap:20px}pre{white-space:pre-wrap;word-break:break-word;font-family:inherit;background:#f8fafc;border:1px solid #e5e7eb;border-radius:8px;padding:12px;margin:0}h3{font-size:13px;color:#6b7280;margin:0 0 6px}</style></head><body><h1>${esc(
        title
      )} · 中英对照</h1>${body}</body></html>`;
      mime = "text/html;charset=utf-8";
      ext = "html";
    }
    const blob = new Blob([content], { type: mime });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `${String(doc || "paper").replace(/\.pdf$/i, "")}_中英对照.${ext}`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
  };

  /* ---------------- 引用图谱 ---------------- */
  const [graph, setGraph] = useState<GraphResult | null>(null);
  const [graphBusy, setGraphBusy] = useState(false);
  const [graphMsg, setGraphMsg] = useState("");
  const chartRef = useRef<HTMLDivElement | null>(null);
  const docsKey = docs.join("|");

  useEffect(() => {
    if (!open || tab !== "graph") return;
    let alive = true;
    setGraphBusy(true);
    setGraphMsg("");
    fetchGraph(doc, docs)
      .then((r) => {
        if (!alive) return;
        setGraph(r);
        if (r.message && r.message !== "ok") setGraphMsg(r.message);
      })
      .catch((e) => alive && setGraphMsg(String(e?.message || e)))
      .finally(() => alive && setGraphBusy(false));
    return () => {
      alive = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, tab, doc, docsKey]);

  useEffect(() => {
    if (tab !== "graph" || !graph || !chartRef.current) return;
    let disposed = false;
    let ins: any = null;

    (async () => {
      try {
        const echarts = await import("echarts");
        if (disposed || !chartRef.current) return;
        ins = echarts.init(chartRef.current);
        const nodes = (graph.nodes || []).map((n: any) => ({
          name: String(n.name),
          fullName: String(n.name),
          display: String(n.display_name || n.name),
          rawRole: String(n.role || "edge"),
          inDeg: Number(n.in_degree) || 0,
          citedBy: Number(n.cited_by_local) || 0,
          pr: Number(n.pagerank) || 0,
          value: Number(n.value) || 0,
          symbolSize: Math.max(10, Math.min(46, Number(n.symbolSize) || 12)),
          itemStyle: {
            color: n.role === "pillar" ? "#f59e0b" : n.role === "user_paper" ? "#4d6bfe" : "#94a3b8",
          },
          label: {
            show: n.role === "pillar" || n.role === "user_paper",
            position: "right",
            color: "#3f4a5c",
            fontSize: 10,
            formatter: (x: any) => {
              const s = String(x.data?.display || x.name);
              return s.length > 24 ? s.slice(0, 24) + "…" : s;
            },
          },
        }));
        const links = (graph.links || []).map((l: any) => ({
          source: l.source,
          target: l.target,
          kind: l.kind || "ref",
        }));
        ins.setOption({
          backgroundColor: "transparent",
          tooltip: {
            trigger: "item",
            backgroundColor: "#ffffff",
            borderColor: "#e6eaf2",
            textStyle: { color: "#1f2329", fontSize: 12 },
            formatter: (p: any) => {
              if (p.dataType === "edge") {
                const k = p.data?.kind === "local" ? "已选文献互引" : "参考文献关系";
                return `${String(p.data.source)} → ${String(p.data.target)}（${k}）`;
              }
              const d = p.data || {};
              const role =
                d.rawRole === "pillar" ? "基石论文（高被引/高 PageRank）" : d.rawRole === "user_paper" ? "当前文献" : "被引节点";
              return `<b>${d.fullName || p.name}</b><br/>类型：${role}<br/>PageRank：${d.pr ?? 0} · 入度 ${d.inDeg ?? 0} · 被库内引用 ${d.citedBy ?? 0} 次`;
            },
          },
          series: [
            {
              type: "graph",
              layout: "force",
              roam: true,
              draggable: true,
              force: { repulsion: 190, edgeLength: [50, 120], gravity: 0.08 },
              lineStyle: { color: "#c3cde0", opacity: 0.55, curveness: 0.12, width: 1 },
              emphasis: { focus: "adjacency", label: { show: true }, lineStyle: { width: 2, color: "#4d6bfe" } },
              data: nodes,
              links,
            },
          ],
        });
        const onResize = () => ins && ins.resize();
        window.addEventListener("resize", onResize);
        return () => window.removeEventListener("resize", onResize);
      } catch {
        /* 图表库加载失败时保留 graphMsg 提示 */
      }
    })();

    return () => {
      disposed = true;
      if (ins) {
        try {
          ins.dispose();
        } catch {
          /* noop */
        }
        ins = null;
      }
    };
  }, [tab, graph]);

  /* ---------------- 框架 Mermaid ---------------- */
  const [mermaidSvg, setMermaidSvg] = useState("");
  useEffect(() => {
    if (tab !== "framework" || !framework?.mermaid) {
      setMermaidSvg("");
      return;
    }
    let alive = true;
    (async () => {
      try {
        const mermaid = (await import("mermaid")).default;
        mermaid.initialize({ startOnLoad: false, theme: "dark", securityLevel: "loose" });
        const id = "pp-mm-" + Date.now().toString(36);
        const out = await mermaid.render(id, String(framework.mermaid));
        if (alive) setMermaidSvg(out.svg || "");
      } catch {
        if (alive) setMermaidSvg("");
      }
    })();
    return () => {
      alive = false;
    };
  }, [tab, framework?.mermaid]);

  if (!open) return null;

  const curIdx = pageNums.indexOf(cur);
  const curTrSlots = trByPage[cur];
  const curTr =
    curTrSlots === undefined
      ? undefined
      : Object.keys(curTrSlots)
          .map(Number)
          .sort((a, b) => a - b)
          .map((k) => curTrSlots[k])
          .filter(Boolean)
          .join("\n\n");
  const trBusyHere = trBusy === cur;

  /* ---------------- [N] 引用 ↔ References 双向跳转 ---------------- */
  const isRefSectionAt = (page: number, start: number, text: string): boolean => {
    const refPage = refStartPageRef.current;
    const local = findRefStart(text);
    if (refPage != null) {
      if (page > refPage) return true;
      if (page < refPage) return false;
      return local >= 0 ? start >= local : true;
    }
    return local >= 0 && start >= local;
  };

  const jumpToRef = async (refId: number, start: number, inRef: boolean) => {
    if (!doc || curText === undefined || locating) return;
    setMsg("");
    const have: Record<number, string> = { ...textByPageRef.current };
    const nums = pageNums.slice();

    const pick = (): { page: number; offset: number } | null => {
      const asc = [...nums].sort((a, b) => a - b);
      if (inRef) {
        // 从参考文献条目 → 正文中的引用位置：取正文段落里最早出现的 [N]
        if (refStartPageRef.current != null) {
          for (const page of asc) {
            if (page > cur) break;
            for (const off of findAllCites(have[page] || "", refId)) {
              if (!isRefSectionAt(page, off, have[page] || "")) return { page, offset: off };
            }
          }
          return null;
        }
        for (const page of asc) {
          if (page > cur) break;
          for (const off of findAllCites(have[page] || "", refId)) {
            if (!(page === cur && off === start)) return { page, offset: off };
          }
        }
        return null;
      }
      // 正文引用 → 文末 References 条目：从文末往前找 References 区域里的 [N]
      const desc = [...asc].reverse();
      if (refStartPageRef.current != null) {
        for (const page of desc) {
          if (page < cur) break;
          const text = have[page] || "";
          const occ = findAllCites(text, refId);
          for (let k = occ.length - 1; k >= 0; k--) {
            const off = occ[k];
            if (page === cur && off === start) continue;
            if (isRefSectionAt(page, off, text)) return { page, offset: off };
          }
        }
        return null;
      }
      // 尚未识别到 References 标题：先返回空，触发继续加载页面后再判断；
      // 仅当全文页都已加载仍无参考文献标题时，才兜底取最后一个 [N]（通常在文末）
      if (nums.length && nums.every((n) => have[n] !== undefined)) {
        for (const page of desc) {
          if (page < cur) break;
          const occ = findAllCites(have[page] || "", refId);
          for (let k = occ.length - 1; k >= 0; k--) {
            const off = occ[k];
            if (page === cur && off === start) continue;
            return { page, offset: off };
          }
        }
      }
      return null;
    };

    let target = pick();
    if (!target) {
      setLocating(true);
      try {
        const fetched: { page: number; text: string }[] = [];
        const loadNums = async (list: number[]) => {
          const want = Array.from(new Set(list)).filter((n) => have[n] === undefined);
          for (let i = 0; i < want.length; i += 16) {
            const r = await fetchDocPages(doc, want.slice(i, i + 16));
            const got = r.pages || [];
            got.forEach((pp) => (have[pp.page] = pp.text));
            fetched.push(...got);
            noteRefStart(got);
          }
        };
        if (nums.length <= 60) {
          // 常规论文（如 15 页）：按需一次补齐，之后跳转全部走本地缓存
          await loadNums(nums);
        } else if (inRef) {
          // 长文档：正文定位最多往前扫 64 页
          await loadNums(nums.filter((n) => n <= cur).slice(-64));
        } else {
          // 长文档：References 通常在文末，同时看当前向后 64 页与末尾 24 页
          const after = nums.filter((n) => n >= cur).slice(0, 64);
          const tail = nums.slice(-24);
          await loadNums([...after, ...tail]);
        }
        if (fetched.length) mergePages(fetched);
        target = pick();
      } catch (e: any) {
        setMsg(String(e?.message || e));
      } finally {
        setLocating(false);
      }
    }

    if (!target) {
      setMsg(
        inRef
          ? `正文中未找到 [${refId}] 的引用位置。`
          : `References 中未找到 [${refId}]，请确认该文献包含参考文献列表。`,
      );
      return;
    }
    const hit = target;
    setRefHl({ page: hit.page, offset: hit.offset, id: refId, seq: Date.now() });
    if (hit.page !== cur) setCur(hit.page);
  };

  /* ---------------- CSV 图表 ---------------- */
  const onCsvFile = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const inputEl = e.target;
    const file = inputEl.files?.[0];
    inputEl.value = "";
    if (!file || chartBusy) return;
    setChartBusy(true);
    setChartErr("");
    setChartName(file.name);
    setChartRes(null);
    try {
      const text = await file.text();
      const data = await csvToChart(text, chartType);
      if (data.error) {
        setChartErr(data.error);
      } else {
        setChartRes(data);
      }
    } catch (err: any) {
      setChartErr(String(err?.message || err));
    } finally {
      setChartBusy(false);
    }
  };

  /* ---------------- 导出论文框架 Markdown ---------------- */
  const exportFramework = () => {
    if (!framework?.framework) return;
    const refs = Array.isArray(framework.references) ? framework.references : [];
    const refsText = refs.length
      ? refs.map((r, i) => `[${i + 1}] ${r}`).join("\n")
      : "本地知识库暂无相关文献，未生成引用。";
    let md = String(framework.framework);
    md += `\n\n## References\n${refsText}`;
    if (framework.mermaid) md += `\n\n## Mermaid\n\`\`\`mermaid\n${framework.mermaid}\n\`\`\``;
    if (framework.tikz) md += `\n\n## TikZ\n\`\`\`latex\n${framework.tikz}\n\`\`\``;
    if (framework.graphviz) md += `\n\n## Graphviz\n\`\`\`dot\n${framework.graphviz}\n\`\`\``;
    if (framework.matplotlib) md += `\n\n## Matplotlib\n\`\`\`python\n${framework.matplotlib}\n\`\`\``;
    const blob = new Blob([md], { type: "text/markdown;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = "paper_framework.md";
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
  };

  /* ---------------- 划词三连击 ---------------- */
  const handleMouseUp = (e: React.MouseEvent) => {
    const selection = window.getSelection();
    const text = (selection?.toString() || "").trim();
    if (text.length > UI.MIN_SELECTION_LEN) {
      const pw = UI.POPUP_WIDTH;
      const ph = UI.POPUP_HEIGHT;
      const edge = UI.POPUP_EDGE_MARGIN;
      let x = e.clientX;
      let y = e.clientY + 15;
      if (x + pw > window.innerWidth - edge) x = window.innerWidth - pw - edge;
      if (y + ph > window.innerHeight - edge) y = e.clientY - ph - 15;
      x = Math.max(8, Math.min(x, Math.max(8, window.innerWidth - pw - 8)));
      y = Math.max(8, Math.min(y, Math.max(8, window.innerHeight - ph - 8)));
      popupAbort.current?.abort();
      popupAbort.current = null;
      setSelText(text);
      setPopupResult("");
      setPopupErr(false);
      setPopupLoading(false);
      setPopup({ x, y, visible: true });
    } else if (popup.visible && !popupRef.current?.contains(e.target as Node)) {
      setPopup((prev) => ({ ...prev, visible: false }));
    }
  };

  const runTextAction = async (action: TextActionKind) => {
    if (!selText) return;
    popupAbort.current?.abort();
    const ctrl = new AbortController();
    popupAbort.current = ctrl;
    setPopupLoading(true);
    setPopupErr(false);
    setPopupResult("");
    try {
      const out = await textAction(selText, action, ctrl.signal);
      if (!ctrl.signal.aborted) setPopupResult(out || "（模型未返回内容）");
    } catch (e: any) {
      if (e?.name !== "AbortError") {
        setPopupErr(true);
        setPopupResult("失败：" + String(e?.message || e));
      }
    } finally {
      if (popupAbort.current === ctrl) {
        popupAbort.current = null;
        setPopupLoading(false);
      }
    }
  };

  // 手动补跑文献元信息解析（老文献 / 后台任务失败时用）
  const runAnalyzeDoc = async () => {
    if (!doc || metaBusy) return;
    setMetaBusy(true);
    setMetaMsg("");
    try {
      const r = await analyzeDoc(doc);
      if (r.status === "success" && r.meta) setMeta(r.meta);
      else setMetaMsg(r.message || "解析未返回内容");
      fetchDocPages(doc, [], 1)
        .then((x) => {
          if (x.structure) setStructure(x.structure);
          if (x.toc && x.toc.length) setToc(x.toc);
        })
        .catch(() => undefined);
    } catch (e: any) {
      setMetaMsg(String(e?.message || e));
    } finally {
      setMetaBusy(false);
    }
  };

  // 原文 token 化：普通文本原样输出，[N] 渲染为可点击引用；空白交给 pre-wrap 保留
  const tokens: Array<{ part: string; start: number; cite: number | null }> = [];
  if (curText !== undefined) {
    const re = /\[(\d+)\]/g;
    let last = 0;
    let m: RegExpExecArray | null;
    while ((m = re.exec(curText))) {
      if (m.index > last) tokens.push({ part: curText.slice(last, m.index), start: last, cite: null });
      tokens.push({ part: m[0], start: m.index, cite: Number(m[1]) });
      last = m.index + m[0].length;
    }
    if (last < curText.length) tokens.push({ part: curText.slice(last), start: last, cite: null });
  }

  return (
    <aside className="pp-canvas">
      <div className="pp-canvas-head">
        <button className={`pp-tab${tab === "read" ? " on" : ""}`} onClick={() => p.onTab("read")}>
          📄 原文对照
        </button>
        <button className={`pp-tab${tab === "graph" ? " on" : ""}`} onClick={() => p.onTab("graph")}>
          🕸 引用图谱
        </button>
        <button className={`pp-tab${tab === "framework" ? " on" : ""}`} onClick={() => p.onTab("framework")}>
          ✍️ 框架
        </button>
        <button className={`pp-tab${tab === "chart" ? " on" : ""}`} onClick={() => p.onTab("chart")}>
          📊 图表
        </button>
        <button className={`pp-tab${tab === "tools" ? " on" : ""}`} onClick={() => p.onTab("tools")}>
          🧰 工具
        </button>
        <span style={{ flex: 1 }} />
        <button className="pp-icon-btn" title="收起面板" onClick={p.onClose}>
          ✕
        </button>
      </div>

      <div className={`pp-canvas-body${tab === "read" && doc ? " read-mode" : ""}`} ref={bodyRef}>
        {/* ---------------- 原文 / 译文 ---------------- */}
        {tab === "read" &&
          (!doc ? (
            <div className="pp-hint">
              在左侧「文献库」点选一篇文献，或把 PDF 拖进对话区上传后查看原文。
            </div>
          ) : (
            <>
              <div className="pp-reader-bar">
                <button className="pp-mini-btn" disabled={curIdx <= 0} onClick={() => goPage(-1)}>
                  ‹
                </button>
                <span style={{ fontSize: 12.5, color: "#3f4a5c" }}>
                  第 {cur} 页{pageNums.length ? ` / 共 ${pageNums.length} 页` : ""}
                </span>
                <button
                  className="pp-mini-btn"
                  disabled={curIdx < 0 || curIdx >= pageNums.length - 1}
                  onClick={() => goPage(1)}
                >
                  ›
                </button>
                {toc.length > 0 && (
                  <select
                    className="pp-toc-select"
                    title="标题树导航（PDF 书签目录）"
                    value=""
                    onChange={(e) => jumpToToc(Number(e.target.value))}
                  >
                    <option value="">📑 目录（{toc.length}）</option>
                    {toc
                      .filter((t) => t.level >= 1 && t.level <= 3)
                      .map((t, i) => (
                        <option key={`${t.page}-${i}`} value={t.page}>
                          {"　".repeat(Math.max(0, t.level - 1)) + (t.level > 1 ? "└ " : "") + t.title}
                        </option>
                      ))}
                  </select>
                )}
                <span className="sp" />
                {flash && flash.page === cur && (
                  <span className="pp-jump-tag">已定位到第 {cur} 页</span>
                )}
                {locating && <span className="pp-spin" title="正在定位引用…" />}
                {trBusyHere && <span className="pp-spin" title="翻译中" />}
                <button
                  className={`pp-mini-btn${syncScroll ? " primary" : ""}`}
                  title="开启/关闭原文与译文的联动滚动"
                  onClick={() => setSyncScroll((v) => !v)}
                >
                  ⇅ 同步滚动{syncScroll ? "：开" : "：关"}
                </button>
                <button
                  className="pp-mini-btn primary"
                  disabled={trBusy !== null || !cur}
                  onClick={translateCurrent}
                >
                  {trBusyHere ? "翻译中…" : curTr !== undefined && curTr !== "" ? "重新翻译" : "翻译本页"}
                </button>
                <button
                  className="pp-mini-btn"
                  disabled={trAllBusy || trBusy !== null}
                  onClick={translateAll}
                  title="整篇翻译：逐页翻译全文（已译页直接命中缓存），完成后可导出中英对照 Markdown / HTML"
                >
                  {trAllBusy ? `整篇翻译中… 已完成 ${trAllDone} 页` : "整篇翻译"}
                </button>
                <button
                  className="pp-mini-btn"
                  disabled={trAllBusy}
                  onClick={() => exportTranslation("md")}
                  title="导出中英对照 Markdown（原文 + 译文，按页对照）"
                >
                  ⬇ 导出 MD
                </button>
                <button
                  className="pp-mini-btn"
                  disabled={trAllBusy}
                  onClick={() => exportTranslation("html")}
                  title="导出中英对照 HTML（左右双栏）"
                >
                  ⬇ 导出 HTML
                </button>
              </div>

              {msg && (
                <div style={{ color: "#dc2626", fontSize: 12, padding: "8px 14px 0" }}>⚠ {msg}</div>
              )}

              {/* 细粒度解析：文献元信息 + 结构化元素（表格 / 图表 / 公式 / 参考文献 / 附录） */}
              {(() => {
                const hasMeta = !!(meta.title || meta.authors?.length || meta.abstract);
                const tables = structure.tables || [];
                const figCaps = structure.figure_captions || [];
                const tabCaps = structure.table_captions || [];
                const figPages = new Set<number>([
                  ...(structure.figure_pages || []),
                  ...figCaps.map((x) => x.page),
                  ...tabCaps.map((x) => x.page),
                ]);
                const formulas = structure.formulas || [];
                const formulaCount = formulas.length || structure.formula_count || 0;
                const refs = meta.refs || [];
                const refEntries = structure.reference_entries || [];
                const figPagesArr = Array.from(figPages).sort((a, b) => a - b);
                // 原页图/裁剪图地址：crop=[x0,y0,x1,y1]（0~1 归一化）时由后端按框裁剪
                const cropSrc = (pg: number, crop?: number[]) => {
                  const base = `${API_BASE}/doc_asset?doc=${encodeURIComponent(doc)}&page=${pg}`;
                  return crop && crop.length === 4
                    ? `${base}&x0=${crop[0]}&y0=${crop[1]}&x1=${crop[2]}&y1=${crop[3]}`
                    : base;
                };
                const structuredTables = tables.filter((t) => !t.scanned).slice(0, 6);
                const scannedTables = tables.filter((t) => t.scanned).slice(0, 6);
                const hasCropFormulas = formulas.some((f) => !!(f.crop && f.crop.length === 4));
                return (
                  <details className="pp-parse">
                    <summary className="pp-parse-sum">
                      <b>📋 文献解析</b>
                      {meta.title && <span className="pp-parse-title">{meta.title}</span>}
                      <span className="pp-parse-chips">
                        {toc.length > 0 && <i>标题 {toc.length}</i>}
                        {tables.length > 0 && <i>表格 {tables.length}</i>}
                        {figPages.size > 0 && <i>图表 {figPages.size} 页</i>}
                        {formulaCount > 0 && <i>公式 {formulaCount}</i>}
                        {(structure.references_start_page || 0) > 0 && (
                          <i>参考文献 {structure.references_count ? `${structure.references_count} 条` : `P${structure.references_start_page}`}</i>
                        )}
                        {(structure.appendix_start_page || 0) > 0 && <i>附录 P{structure.appendix_start_page}</i>}
                      </span>
                    </summary>
                    <div className="pp-parse-body">
                      {hasMeta ? (
                        <>
                          {meta.title && <div><b>标题：</b>{meta.title}</div>}
                          {!!(meta.authors && meta.authors.length) && (
                            <div><b>作者：</b>{meta.authors.join("；")}</div>
                          )}
                          {!!(meta.affiliations && meta.affiliations.length) && (
                            <div><b>机构：</b>{meta.affiliations.join("；")}</div>
                          )}
                          {meta.abstract && <div><b>摘要：</b>{meta.abstract}</div>}
                        </>
                      ) : (
                        <div className="pp-parse-dim">
                          {metaBusy ? "正在解析标题 / 作者 / 机构 / 摘要…" : "尚未提取文献元信息。"}
                          {!metaBusy && (
                            <button className="pp-mini-btn primary" onClick={runAnalyzeDoc}>
                              解析文献信息
                            </button>
                          )}
                        </div>
                      )}
                      {(refEntries.length > 0 || refs.length > 0) && (
                        <details className="pp-parse-sub">
                          <summary>
                            {refEntries.length > 0
                              ? `参考文献列表（完整 ${refEntries.length} 条 · 逐条可跳页`
                              : `参考文献列表（${refs.length} 条核心条目`}
                            {(structure.references_start_page || 0) > 0
                              ? ` · 起始 P${structure.references_start_page}`
                              : ""}
                            ）
                          </summary>
                          {(structure.references_start_page || 0) > 0 && (
                            <button
                              type="button"
                              className="pp-parse-tag pp-parse-tag-btn"
                              title="跳到参考文献起始页"
                              onClick={() => jumpToToc(Number(structure.references_start_page) || 1)}
                            >
                              跳到参考文献页 P{structure.references_start_page} ↗
                            </button>
                          )}
                          {refEntries.length > 0 ? (
                            <ol className="pp-parse-refs pp-parse-refs-full">
                              {refEntries.map((r, i) => (
                                <li
                                  key={`rfe-${r.n || i}-${i}`}
                                  onClick={() => jumpToToc(Number(r.page) || 1)}
                                  style={{ cursor: "pointer" }}
                                  title={`跳到第 ${r.page} 页`}
                                >
                                  <span className="pp-parse-ref-n">[{r.n || i + 1}]</span> {r.text}{" "}
                                  <span className="pp-parse-ref-pg">P{r.page}</span>
                                </li>
                              ))}
                            </ol>
                          ) : (
                            <ol className="pp-parse-refs">
                              {refs.map((r, i) => (
                                <li
                                  key={`rf-${i}`}
                                  onClick={() => jumpToToc(Number(structure.references_start_page) || 1)}
                                  style={{ cursor: "pointer" }}
                                  title={`跳到参考文献页 P${structure.references_start_page || 1}`}
                                >
                                  {r}
                                </li>
                              ))}
                            </ol>
                          )}
                        </details>
                      )}
                      <div className="pp-parse-sec">
                        <b>结构化元素：</b>标题树 {toc.length} 条 · 表格 {tables.length} 个 · 图表题注{" "}
                        {figCaps.length + tabCaps.length} 条 · 公式 {formulaCount} 处
                      </div>
                      {((structure.references_start_page || 0) > 0 || (structure.appendix_start_page || 0) > 0) && (
                        <div style={{ display: "flex", flexWrap: "wrap", gap: 4, marginTop: 2 }}>
                          {(structure.references_start_page || 0) > 0 && (
                            <button
                              type="button"
                              className="pp-parse-tag pp-parse-tag-btn"
                              onClick={() => jumpToToc(Number(structure.references_start_page) || 1)}
                            >
                              参考文献 P{structure.references_start_page} ↗
                            </button>
                          )}
                          {(structure.appendix_start_page || 0) > 0 && (
                            <button
                              type="button"
                              className="pp-parse-tag pp-parse-tag-btn"
                              onClick={() => jumpToToc(Number(structure.appendix_start_page) || 1)}
                            >
                              附录 P{structure.appendix_start_page} ↗
                            </button>
                          )}
                        </div>
                      )}
                      {toc.length > 0 && (
                        <details className="pp-parse-sub">
                          <summary>标题树（{toc.length} 条 · 一/二/三级，点击跳页）</summary>
                          <div className="pp-parse-toc">
                            {toc
                              .filter((t) => t.level >= 1 && t.level <= 3)
                              .map((t, i) => (
                                <button
                                  key={`tt-${t.page}-${i}`}
                                  type="button"
                                  className="pp-parse-toc-item"
                                  style={{ paddingLeft: 6 + Math.max(0, (Number(t.level) || 1) - 1) * 16 }}
                                  onClick={() => jumpToToc(Number(t.page) || 1)}
                                >
                                  <span className="pp-parse-toc-lv">L{Number(t.level) || 1}</span>
                                  <span className="pp-parse-toc-title">{t.title}</span>
                                  <span className="pp-parse-toc-pg">P{t.page}</span>
                                </button>
                              ))}
                          </div>
                        </details>
                      )}
                      {structuredTables.map((tb, i) => {
                        const pg = Number(tb.page) || 1;
                        const gHead = (tb.grid?.header || []).filter((h) => String(h || "").trim() !== "");
                        const gRows = tb.grid?.rows || [];
                        if (gHead.length > 0 && gRows.length > 0) {
                          const ncol = Math.max(gHead.length, ...gRows.map((r) => (r || []).length));
                          return (
                            <div key={`tb-${tb.page}-${i}`} className="pp-parse-tb">
                              <button
                                type="button"
                                className="pp-parse-tag pp-parse-tag-btn"
                                title={`跳到第 ${pg} 页`}
                                onClick={() => jumpToToc(pg)}
                              >
                                表 P{pg} · {gRows.length + 1}×{ncol}（按列重建 · 点击跳页）
                              </button>
                              <div className="pp-parse-tbwrap">
                                <table className="pp-parse-table">
                                  <thead>
                                    <tr>
                                      {Array.from({ length: ncol }).map((_, ci) => (
                                        <th key={ci}>{gHead[ci] || ""}</th>
                                      ))}
                                    </tr>
                                  </thead>
                                  <tbody>
                                    {gRows.map((row, ri) => (
                                      <tr key={ri}>
                                        {Array.from({ length: ncol }).map((_, ci) => (
                                          <td key={ci}>{(row || [])[ci] || ""}</td>
                                        ))}
                                      </tr>
                                    ))}
                                  </tbody>
                                </table>
                              </div>
                            </div>
                          );
                        }
                        if (Array.isArray(tb.crop) && tb.crop.length === 4) {
                          const src = cropSrc(pg, tb.crop);
                          const cap = [...tabCaps, ...figCaps].find((c) => Number(c.page) === pg);
                          return (
                            <div key={`tb-${tb.page}-${i}`} className="pp-parse-tb">
                              <button
                                type="button"
                                className="pp-parse-tag pp-parse-tag-btn"
                                title={`跳到第 ${pg} 页`}
                                onClick={() => jumpToToc(pg)}
                              >
                                表 P{pg} · 原页表格（合并表头，点图看大图 · 点击跳页）
                              </button>
                              <figure className="pp-parse-fig pp-parse-cropfig">
                                <img
                                  src={src}
                                  alt={`第 ${pg} 页表格`}
                                  loading="lazy"
                                  title="点击看大图"
                                  onClick={() =>
                                    setZoomImg({ src, label: `P${pg} ${cap?.label || "表格"}`.trim(), page: pg })
                                  }
                                  onError={(e) => {
                                    e.currentTarget.style.display = "none";
                                  }}
                                />
                                <figcaption>
                                  <button className="pp-link-btn" onClick={() => jumpToToc(pg)}>
                                    P{pg}
                                  </button>
                                  {cap?.label || "表格"}
                                </figcaption>
                              </figure>
                            </div>
                          );
                        }
                        const rows = (tb.preview || []).slice(0, 3);
                        const ncol = Math.max(1, ...rows.map((r) => (r || []).length));
                        return (
                          <div key={`tb-${tb.page}-${i}`} className="pp-parse-tb">
                            <button
                              type="button"
                              className="pp-parse-tag pp-parse-tag-btn"
                              title="跳到第 {tb.page} 页"
                              onClick={() => jumpToToc(pg)}
                            >
                              表 P{pg} · {tb.rows}×{tb.cols}（预览前 3 行 · 点击跳页）
                            </button>
                            <div className="pp-parse-tbwrap">
                              <table className="pp-parse-table">
                                <tbody>
                                  {rows.map((row, ri) => (
                                    <tr key={ri}>
                                      {Array.from({ length: ncol }).map((_, ci) => (
                                        <td key={ci}>{(row || [])[ci] || ""}</td>
                                      ))}
                                    </tr>
                                  ))}
                                </tbody>
                              </table>
                            </div>
                          </div>
                        );
                      })}
                      {scannedTables.map((tb, i) => {
                        const pg = Number(tb.page) || 1;
                        const src = cropSrc(pg, tb.crop);
                        return (
                          <div key={`tbs-${tb.page}-${i}`} className="pp-parse-tb">
                            <button
                              type="button"
                              className="pp-parse-tag pp-parse-tag-btn"
                              title={`跳到第 ${pg} 页`}
                              onClick={() => jumpToToc(pg)}
                            >
                              表 P{pg} · 扫描件原页裁剪（点图看大图 · 点击跳页）
                            </button>
                            <figure className="pp-parse-fig pp-parse-cropfig">
                              <img
                                src={src}
                                alt={`第 ${pg} 页表格原页裁剪`}
                                loading="lazy"
                                title="点击看大图"
                                onClick={() =>
                                  setZoomImg({ src, label: `P${pg} ${tb.label || ""}`.trim(), page: pg })
                                }
                                onError={(e) => {
                                  e.currentTarget.style.display = "none";
                                }}
                              />
                              <figcaption>
                                <button className="pp-link-btn" onClick={() => jumpToToc(pg)}>
                                  P{pg}
                                </button>
                                {tb.label || "扫描件表格"}
                              </figcaption>
                            </figure>
                          </div>
                        );
                      })}
                      {figCaps.length + tabCaps.length > 0 && (
                        <div className="pp-parse-sec">
                          <b>图表题注（{figCaps.length + tabCaps.length} 条，点击跳页）：</b>
                          <div className="pp-parse-caps">
                            {[...tabCaps, ...figCaps].map((c, i) => (
                              <button
                                key={`cap-${i}`}
                                type="button"
                                className="pp-parse-tag pp-parse-tag-btn"
                                title={`跳到第 ${c.page} 页`}
                                onClick={() => jumpToToc(Number(c.page) || 1)}
                              >
                                P{c.page} {c.label}
                              </button>
                            ))}
                          </div>
                        </div>
                      )}
                      {figPagesArr.length > 0 && (
                        <div className="pp-parse-sec">
                          <b>图表原页：</b>
                          <span style={{ color: "#8a93a3" }}>
                            （重传/新上传的文献会生成页面预览图；点图看大图，点页码跳转）
                          </span>
                          <div className="pp-parse-figs">
                            {figPagesArr.slice(0, 6).map((pg) => {
                              const cap = [...figCaps, ...tabCaps].find((c) => c.page === pg);
                              const src = `${API_BASE}/doc_asset?doc=${encodeURIComponent(doc)}&page=${pg}`;
                              const capLabel = cap ? cap.label : "";
                              return (
                                <figure key={`fg-${pg}`} className="pp-parse-fig">
                                  <img
                                    src={src}
                                    alt={`第 ${pg} 页图表`}
                                    loading="lazy"
                                    title="点击看大图"
                                    onClick={() => setZoomImg({ src, label: `P${pg} ${capLabel}`.trim(), page: pg })}
                                    onError={(e) => {
                                      e.currentTarget.style.display = "none";
                                    }}
                                  />
                                  <figcaption>
                                    <button className="pp-link-btn" onClick={() => jumpToToc(pg)}>
                                      P{pg}
                                    </button>
                                    {cap ? cap.label : ""}
                                  </figcaption>
                                </figure>
                              );
                            })}
                          </div>
                        </div>
                      )}
                      {formulas.length > 0 && (
                        <div className="pp-parse-sec">
                          <b>公式（{hasCropFormulas ? "扫描件原页裁剪" : "LaTeX"}）：</b>
                          <span style={{ color: "#8a93a3" }}>
                            {hasCropFormulas
                              ? "扫描件公式 OCR 文本不可靠，直接展示原页裁剪图（点图看大图）"
                              : formulas.some((f) => f.latex)
                              ? "已由模型转写为 LaTeX 并渲染"
                              : "未转写时显示原文提取行，点「解析文献信息」可补跑 LaTeX 转写"}
                          </span>
                          <div className="pp-parse-formulas">
                            {formulas.map((f, i) => {
                              const pg = Number(f.page) || 1;
                              const hasCrop = !!(f.crop && f.crop.length === 4);
                              const src = hasCrop ? cropSrc(pg, f.crop) : "";
                              return (
                                <div key={`fm-${f.page}-${i}`} className="pp-parse-fm">
                                  <button
                                    type="button"
                                    className="pp-parse-tag pp-parse-tag-btn"
                                    title={`跳到第 ${pg} 页`}
                                    onClick={() => jumpToToc(pg)}
                                  >
                                    P{pg} ↗
                                  </button>
                                  {hasCrop ? (
                                    <img
                                      className="pp-parse-fmimg"
                                      src={src}
                                      alt={`第 ${pg} 页公式原页裁剪`}
                                      loading="lazy"
                                      title="点击看大图"
                                      onClick={() =>
                                        setZoomImg({ src, label: `P${pg} 公式原页裁剪`, page: pg })
                                      }
                                      onError={(e) => {
                                        e.currentTarget.style.display = "none";
                                      }}
                                    />
                                  ) : f.latex ? (
                                    <Tex tex={f.latex} />
                                  ) : (
                                    <code className="pp-tex-raw">{f.raw}</code>
                                  )}
                                </div>
                              );
                            })}
                          </div>
                        </div>
                      )}
                      {metaMsg && <div className="pp-parse-err">⚠ {metaMsg}</div>}
                    </div>
                  </details>
                );
              })()}

              <div className="pp-reader" onMouseUp={handleMouseUp}>
                <div
                  className="pp-col"
                  ref={origColRef}
                  onScroll={() => handleColScroll("L")}
                >
                  <div className="pp-col-title">
                    <span>原文 · ORIGINAL</span>
                    <span>{doc}</span>
                  </div>
                  <div
                    key={`hl-${cur}-${flash && flash.page === cur ? flash.seq : 0}`}
                    ref={paperRef}
                    className={`pp-paper${flash && flash.page === cur ? " pp-flash" : ""}`}
                  >
                    {curText === undefined ? (
                      <span style={{ color: "#8a93a3" }}>加载中…</span>
                    ) : (
                      tokens.map((tk, i) => {
                        if (tk.cite === null) {
                          return <React.Fragment key={`t-${i}`}>{tk.part}</React.Fragment>;
                        }
                        const inRef = isRefSectionAt(cur, tk.start, curText);
                        const hit =
                          refHl && refHl.page === cur && refHl.offset === tk.start ? refHl : null;
                        return (
                          <span
                            key={`ref-${i}-${hit ? hit.seq : 0}`}
                            data-offset={tk.start}
                            className={`pp-cite-ref${hit ? " pp-ref-hl" : ""}`}
                            title={
                              inRef
                                ? `跳转到正文引用 [${tk.cite}]`
                                : `跳转到 References 中的 [${tk.cite}]`
                            }
                            onClick={(e) => {
                              e.stopPropagation();
                              void jumpToRef(tk.cite as number, tk.start, inRef);
                            }}
                          >
                            {tk.part}
                          </span>
                        );
                      })
                    )}
                  </div>
                </div>
                <div
                  className="pp-col"
                  ref={trColRef}
                  onScroll={() => handleColScroll("R")}
                >
                  <div className="pp-col-title">
                    <span>译文 · 中文</span>
                    <span>{curTr ? "已缓存" : ""}</span>
                  </div>
                  {curTr === undefined ? (
                    <div className="pp-placeholder">
                      点上方「翻译本页」：后端按段批量翻译并流式返回，结果按页缓存，翻回不重复请求。
                    </div>
                  ) : curTr === "" ? (
                    <div className="pp-placeholder">
                      {trBusyHere ? "正在翻译本页，译文会一段一段出现…" : "暂无译文"}
                    </div>
                  ) : (
                    <div className="pp-paper zh">{curTr}</div>
                  )}
                </div>
              </div>
            </>
          ))}

        {/* ---------------- 引用图谱 ---------------- */}
        {tab === "graph" && (
          <>
            <div className="pp-reader-bar">
              <span style={{ fontSize: 12.5, color: "#3f4a5c" }}>
                🕸 引用图谱 {docs.length ? `· ${docs.length} 篇文献` : doc ? `· ${doc}` : ""}
              </span>
              <span className="sp" />
              {graphBusy && <span className="pp-spin" />}
            </div>
            {graphMsg && (
              <div style={{ color: "#b45309", fontSize: 12, padding: "8px 14px 0" }}>{graphMsg}</div>
            )}
            {graph && (graph.nodes || []).length > 0 ? (
              <div className="pp-graph-wrap">
                <div className="pp-graph-box" ref={chartRef} style={{ width: "100%", height: 420 }} />
                <div style={{ padding: "4px 14px 12px", color: "#8a93a3", fontSize: 11.5 }}>
                  节点大小 = PageRank 分数 · 🟡 基石论文（被多篇引用/高 PageRank）· 🔵 当前文献 · ⚪ 被引节点 ·
                  实线互引 = 已选文献之间真实引用 · 悬停节点可看入度/被引次数 · 可拖拽 / 滚轮缩放
                  {graph.summary && (
                    <div style={{ marginTop: 4 }}>
                      共 {Number(graph.summary.node_count ?? graph.nodes.length)} 个节点 ·
                      参考文献 {Number(graph.summary.total_refs ?? 0)} 条 ·
                      基石 {Number(graph.summary.pillar_count ?? 0)} 篇 ·
                      边缘 {Number(graph.summary.edge_count ?? 0)} 篇 ·
                      已选文献互引 {Number(graph.summary.local_edges ?? 0)} 条
                      {Array.isArray(graph.summary.local_pairs) && graph.summary.local_pairs.length > 0 && (
                        <span>
                          （{graph.summary.local_pairs
                            .slice(0, 3)
                            .map((e: any) => `${String(e.source).slice(0, 18)} → ${String(e.target).slice(0, 18)}`)
                            .join("；")}）
                        </span>
                      )}
                    </div>
                  )}
                </div>
              </div>
            ) : (
              !graphBusy && (
                <div className="pp-hint">
                  {graphMsg || "暂无可展示的引用关系：请先在左侧勾选一篇或多篇已入库文献。"}
                </div>
              )
            )}
          </>
        )}

        {/* ---------------- 论文框架 ---------------- */}
        {tab === "framework" &&
          (!framework || !framework.framework ? (
            <div className="pp-hint">
              让 Agent 生成框架后在此查看：在对话里说「帮我生成论文框架，我的 Idea 是……」，
              产出会自动出现在这里（含规范 References、Mermaid、TikZ、Graphviz、Matplotlib）。
            </div>
          ) : (
            <div className="pp-fw">
              <div style={{ display: "flex", justifyContent: "flex-end", marginBottom: 8 }}>
                <button className="pp-mini-btn primary" onClick={exportFramework}>
                  导出 Markdown 文件
                </button>
              </div>
              <Markdown text={String(framework.framework || "")} />

              {Array.isArray(framework.references) && framework.references.length > 0 && (
                <>
                  <h4>REFERENCES · 仅来自本地已入库文献</h4>
                  <ol className="pp-ref-list">
                    {framework.references.map((r: any, i: number) => (
                      <li key={i}>{String(r)}</li>
                    ))}
                  </ol>
                </>
              )}

              {framework.mermaid && (
                <>
                  <h4>MERMAID 架构图</h4>
                  <div className="pp-mermaid">
                    {mermaidSvg ? (
                      <div dangerouslySetInnerHTML={{ __html: mermaidSvg }} />
                    ) : (
                      <pre className="pp-codeblock" style={{ border: "none", padding: 0, margin: 0 }}>
                        {String(framework.mermaid)}
                      </pre>
                    )}
                  </div>
                </>
              )}

              {framework.tikz && (
                <>
                  <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", margin: "16px 0 6px" }}>
                    <h4 style={{ margin: 0 }}>TIKZ 源码（可复制到 LaTeX）</h4>
                    <button
                      className="pp-mini-btn"
                      onClick={() => {
                        const text = String(framework.tikz || "");
                        const done = () => {
                          setTikzCopied(true);
                          setTimeout(() => setTikzCopied(false), 1500);
                        };
                        if (navigator.clipboard?.writeText) {
                          navigator.clipboard.writeText(text).then(done).catch(() => {});
                        }
                      }}
                    >
                      {tikzCopied ? "已复制" : "复制"}
                    </button>
                  </div>
                  <pre className="pp-codeblock">{String(framework.tikz)}</pre>
                </>
              )}

              {framework.graphviz && (
                <>
                  <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", margin: "16px 0 6px" }}>
                    <h4 style={{ margin: 0 }}>GRAPHVIZ DOT 源码（可复制到 Graphviz / 命令行 dot）</h4>
                    <button
                      className="pp-mini-btn"
                      onClick={() => {
                        const text = String(framework.graphviz || "");
                        if (navigator.clipboard?.writeText) {
                          navigator.clipboard.writeText(text).catch(() => {});
                        }
                      }}
                    >
                      复制
                    </button>
                  </div>
                  <pre className="pp-codeblock">{String(framework.graphviz)}</pre>
                </>
              )}

              {framework.matplotlib && (
                <>
                  <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", margin: "16px 0 6px" }}>
                    <h4 style={{ margin: 0 }}>MATPLOTLIB 绘图脚本（Python）</h4>
                    <button
                      className="pp-mini-btn"
                      onClick={() => {
                        const text = String(framework.matplotlib || "");
                        if (navigator.clipboard?.writeText) {
                          navigator.clipboard.writeText(text).catch(() => {});
                        }
                      }}
                    >
                      复制
                    </button>
                  </div>
                  <pre className="pp-codeblock">{String(framework.matplotlib)}</pre>
                </>
              )}
            </div>
          ))}

        {/* ---------------- CSV 图表 ---------------- */}
        {tab === "chart" && (
          <div className="pp-chart">
            <div className="pp-chart-bar">
              <span className="pp-chart-label">图表类型</span>
              <select
                className="pp-chart-select"
                value={chartType}
                onChange={(e) => setChartType(e.target.value)}
                disabled={chartBusy}
              >
                <option value="auto">自动推荐</option>
                <option value="table">表格</option>
                <option value="line">折线图</option>
                <option value="bar">柱状图</option>
                <option value="radar">雷达图</option>
                <option value="radar3d">3D 雷达图</option>
              </select>
              <span style={{ flex: 1 }} />
              <label className={`pp-mini-btn primary pp-chart-upload${chartBusy ? " disabled" : ""}`}>
                {chartBusy ? "生成中…" : "上传 CSV 生成图表"}
                <input
                  type="file"
                  accept=".csv,text/csv"
                  onChange={onCsvFile}
                  disabled={chartBusy}
                  style={{ display: "none" }}
                />
              </label>
            </div>
            {chartName && <div className="pp-chart-file">文件：{chartName}</div>}
            {chartErr && <div className="pp-chart-err">⚠ {chartErr}</div>}
            {!chartRes && !chartBusy && !chartErr && (
              <div className="pp-hint">
                先选择图表类型，再上传 CSV 文件：第一列作为类别/横轴，其余数值列用于生成图表；
                支持柱状图、折线图、雷达图、3D 雷达图或表格，并自动生成 Figure Caption。
              </div>
            )}
            {chartRes && (
              <div className="pp-chart-card">
                <div className="pp-chart-meta">
                  图表类型：{chartRes.chart_type || chartType}
                  {typeof chartRes.rows === "number" ? ` · ${chartRes.rows} 行` : ""}
                </div>
                {chartRes.image_base64 && (
                  <img
                    className="pp-chart-img"
                    src={`data:image/png;base64,${chartRes.image_base64}`}
                    alt="CSV 图表"
                  />
                )}
                {chartRes.caption && <div className="pp-chart-caption">{chartRes.caption}</div>}
                {chartRes.table_markdown && (
                  <>
                    <h4>数据预览</h4>
                    <pre className="pp-codeblock">{chartRes.table_markdown}</pre>
                  </>
                )}
              </div>
            )}
          </div>
        )}

        {/* ---------------- 科研工具：对比 / 综述 / 未来方向 / 去重与差异 ---------------- */}
        {tab === "tools" && <ToolsPane doc={doc} docs={docs} />}
      </div>

      {popup.visible && (
        <div
          ref={popupRef}
          className="pp-selpop"
          style={{ left: popup.x, top: popup.y }}
          onMouseDown={(e) => e.stopPropagation()}
        >
          <div className="pp-selpop-btns">
            <button
              className="pp-selpop-btn translate"
              disabled={popupLoading}
              onClick={() => void runTextAction("translate")}
            >
              划词翻译
            </button>
            <button
              className="pp-selpop-btn rewrite"
              disabled={popupLoading}
              onClick={() => void runTextAction("rewrite")}
            >
              学术重写
            </button>
            <button
              className="pp-selpop-btn en"
              disabled={popupLoading}
              onClick={() => void runTextAction("academic_en")}
            >
              中译英
            </button>
            <button
              className="pp-selpop-btn close"
              title="关闭"
              onClick={() => setPopup((prev) => ({ ...prev, visible: false }))}
            >
              ✕
            </button>
          </div>
          <div className="pp-selpop-src">
            “{selText.slice(0, UI.SELECTION_PREVIEW_LEN)}
            {selText.length > UI.SELECTION_PREVIEW_LEN ? "…" : ""}”
          </div>
          {(popupResult || popupLoading) && (
            <div className={`pp-selpop-out${popupErr ? " err" : ""}`}>
              {popupLoading ? "正在处理…" : popupResult}
            </div>
          )}
        </div>
      )}

      {zoomImg && (
        <div className="pp-lightbox" title="点击空白处关闭" onClick={() => setZoomImg(null)}>
          <div className="pp-lightbox-in" onClick={(e) => e.stopPropagation()}>
            <img className="pp-lightbox-img" src={zoomImg.src} alt={zoomImg.label} />
            <div className="pp-lightbox-bar">
              <span className="pp-lightbox-label">{zoomImg.label}</span>
              <button
                type="button"
                className="pp-link-btn"
                onClick={() => {
                  const pg = zoomImg.page;
                  setZoomImg(null);
                  jumpToToc(pg);
                }}
              >
                跳到 P{zoomImg.page} ↗
              </button>
              <button type="button" className="pp-parse-tag pp-parse-tag-btn" onClick={() => setZoomImg(null)}>
                关闭
              </button>
            </div>
          </div>
        </div>
      )}
    </aside>
  );
}
