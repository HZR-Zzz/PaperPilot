"use client";

/**
 * ArxivPanel —— arXiv 追踪弹层：
 *   ① 关键词 / 分类检索（点赞点踩、下载入库、打开原文）
 *   ② 定期追踪（后台定时刷新 + 新论文标记 + 本地相关性 + GitHub 优先）
 *   ③ 参考文献下钻（引用含金量筛选 → arXiv 标题匹配 → 一键下载入库）
 * 对应后端：/config、/arxiv_search、/arxiv_feedback、/arxiv_download、/arxiv_track、/ref_quality、/ref_drill。
 */

import React, { useEffect, useState } from "react";
import {
  arxivFeedback,
  downloadArxiv,
  getArxivTrack,
  getConfig,
  refDrill,
  refreshArxivTrack,
  searchArxiv,
  type ArxivPaper,
  type ArxivTrackResult,
  type RefDrillItem,
} from "../lib/api";
import { UI } from "../uiConstants";

interface Props {
  open: boolean;
  onClose: () => void;
  /** 下载并入库成功后回调，参数为后端返回的 filename */
  onDownloaded: (filename: string) => void | Promise<void>;
  /** 本地文献库（用于参考文献下钻） */
  docs?: string[];
}

const FALLBACK_CATS = ["cs.CL", "cs.CV", "cs.LG", "cs.AI", "cs.IR"];

type Mode = "search" | "track" | "drill";

export default function ArxivPanel({ open, onClose, onDownloaded, docs = [] }: Props) {
  const [mode, setMode] = useState<Mode>("search");
  const [query, setQuery] = useState("transformer");
  const [cats, setCats] = useState<string[]>(FALLBACK_CATS);
  const [cat, setCat] = useState("");
  const [maxResults, setMaxResults] = useState<number>(UI.ARXIV_MAX_OPTIONS[1] ?? 10);

  const [papers, setPapers] = useState<ArxivPaper[]>([]);
  const [status, setStatus] = useState("");
  const [offline, setOffline] = useState(false);
  const [searching, setSearching] = useState(false);
  const [downloading, setDownloading] = useState("");
  const [feedback, setFeedback] = useState<Record<string, { like: number; dislike: number }>>({});

  /* 定期追踪 */
  const [track, setTrack] = useState<ArxivTrackResult>({});
  const [trackBusy, setTrackBusy] = useState(false);
  const [trackErr, setTrackErr] = useState("");

  /* 参考文献下钻 */
  const [drillDoc, setDrillDoc] = useState("");
  const [drillBusy, setDrillBusy] = useState(false);
  const [drillErr, setDrillErr] = useState("");
  const [drillItems, setDrillItems] = useState<RefDrillItem[]>([]);
  const [drillMeta, setDrillMeta] = useState<{ total?: number; kept?: number }>({});

  /* 打开时拉一次配置（分类列表 + 默认分类）与追踪状态 */
  useEffect(() => {
    if (!open) return;
    let alive = true;
    getConfig()
      .then((cfg) => {
        if (!alive) return;
        const list: string[] =
          Array.isArray(cfg?.arxiv_categories) && cfg.arxiv_categories.length
            ? cfg.arxiv_categories.map(String)
            : FALLBACK_CATS;
        setCats(list);
        setCat((cur) => cur || String(cfg?.arxiv_default_category || list[0] || ""));
      })
      .catch(() => {
        if (alive) setCats((prev) => (prev.length ? prev : FALLBACK_CATS));
      });
    getArxivTrack()
      .then((t) => {
        if (alive) setTrack(t || {});
      })
      .catch(() => {
        /* 追踪状态失败不阻塞 */
      });
    setDrillDoc((cur) => cur || docs[0] || "");
    return () => {
      alive = false;
    };
  }, [open, docs]);

  /* Esc 关闭 */
  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open, onClose]);

  if (!open) return null;

  const activeCat = cat || cats[0] || "";

  const onSearch = async () => {
    if (searching) return;
    setSearching(true);
    setStatus("正在获取...");
    setOffline(false);
    try {
      const data = await searchArxiv(query.trim(), activeCat, maxResults);
      if (data.status === "success") {
        const list = Array.isArray(data.data) ? data.data : [];
        setPapers(list);
        setOffline(!!data.offline);
        setStatus(`已获取 ${data.count ?? list.length} 篇${data.offline ? "（离线兜底）" : ""}`);
      } else {
        setPapers([]);
        setStatus("获取失败：" + (data.message || data.error || "未知错误"));
      }
    } catch (e: any) {
      setPapers([]);
      setStatus("请求异常：" + String(e?.message || e));
    } finally {
      setSearching(false);
    }
  };

  const onFb = async (p: ArxivPaper, action: "like" | "dislike") => {
    const key = p.arxiv_url || p.title;
    try {
      const data = await arxivFeedback(p.arxiv_url || "", p.title || "", action);
      if (data.status === "success" && data.record) {
        setFeedback((prev) => ({
          ...prev,
          [key]: {
            like: Number(data.record?.like) || 0,
            dislike: Number(data.record?.dislike) || 0,
          },
        }));
      }
    } catch {
      /* 反馈失败不阻塞 */
    }
  };

  const onDownload = async (p: ArxivPaper) => {
    if (!p.arxiv_url) {
      setStatus("该论文无 arXiv 链接");
      return;
    }
    const key = p.arxiv_url || p.title;
    setDownloading(key);
    setStatus(`正在下载并入库：${(p.title || "").slice(0, 42)}…`);
    try {
      const data = await downloadArxiv(p.arxiv_url);
      if (data.status === "success" && data.filename) {
        await onDownloaded(data.filename);
        onClose();
      } else {
        setStatus("下载失败：" + (data.error || "未知错误"));
      }
    } catch (e: any) {
      setStatus("下载异常：" + String(e?.message || e));
    } finally {
      setDownloading("");
    }
  };

  const onRefreshTrack = async () => {
    if (trackBusy) return;
    setTrackBusy(true);
    setTrackErr("");
    try {
      const t = await refreshArxivTrack();
      setTrack(t || {});
      if (t?.error) setTrackErr(t.error);
    } catch (e: any) {
      setTrackErr(String(e?.message || e));
    } finally {
      setTrackBusy(false);
    }
  };

  const onDrill = async () => {
    if (drillBusy) return;
    if (!drillDoc) {
      setDrillErr("请先选择一篇已入库文献");
      return;
    }
    setDrillBusy(true);
    setDrillErr("");
    setDrillItems([]);
    setDrillMeta({});
    try {
      const r = await refDrill(drillDoc, 4);
      if (r.error) {
        setDrillErr(r.error);
        return;
      }
      setDrillItems(r.items || []);
      setDrillMeta({ total: r.total, kept: r.kept });
    } catch (e: any) {
      setDrillErr(String(e?.message || e));
    } finally {
      setDrillBusy(false);
    }
  };

  const renderPaper = (p: ArxivPaper, i: number) => {
    const key = p.arxiv_url || p.title || String(i);
    const fb = feedback[key] || { like: 0, dislike: 0 };
    return (
      <div className="pp-arx-item" key={`${key}-${i}`}>
        {p.arxiv_url ? (
          <a className="pp-arx-title" href={p.arxiv_url} target="_blank" rel="noreferrer">
            {p.title}
          </a>
        ) : (
          <div className="pp-arx-title">{p.title}</div>
        )}
        <div className="pp-arx-meta">
          {[p.authors, p.published].filter(Boolean).join(" · ")}
          {p.source === "mock_offline" && (
            <span className="pp-arx-tag a" style={{ marginLeft: 6 }}>
              离线兜底
            </span>
          )}
          {(p as any).is_new && (
            <span className="pp-arx-tag b" style={{ marginLeft: 6 }}>
              NEW
            </span>
          )}
        </div>
        <div className="pp-arx-tags">
          {p.github_url ? (
            <a
              className="pp-arx-tag g"
              href={p.github_url}
              target="_blank"
              rel="noreferrer"
              style={{ textDecoration: "none" }}
            >
              ✓ GitHub
            </a>
          ) : (
            <span className="pp-arx-tag">无代码</span>
          )}
          {Number(p.local_relevance) > 0 && (
            <span className="pp-arx-tag b">本地相关 {p.local_relevance} 分</span>
          )}
        </div>
        {p.recommend_reason && <div className="pp-arx-reason">💡 {p.recommend_reason}</div>}
        {p.summary && <div className="pp-arx-summary">{p.summary}</div>}
        <div className="pp-arx-actions">
          <button className="pp-arx-mini green" onClick={() => void onFb(p, "like")}>
            👍 {fb.like}
          </button>
          <button className="pp-arx-mini red" onClick={() => void onFb(p, "dislike")}>
            👎 {fb.dislike}
          </button>
          <button
            className="pp-arx-mini purple"
            disabled={downloading === key}
            onClick={() => void onDownload(p)}
          >
            {downloading === key ? "下载中…" : "⬇ 下载入库"}
          </button>
          {p.arxiv_url && (
            <a className="pp-arx-mini ghost" href={p.arxiv_url} target="_blank" rel="noreferrer">
              arXiv 原文
            </a>
          )}
        </div>
      </div>
    );
  };

  const trackItems = Array.isArray(track.items) ? track.items : [];

  return (
    <div
      className="pp-arx-mask"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div className="pp-arx-panel" role="dialog" aria-modal="true" aria-label="arXiv 追踪">
        <div className="pp-arx-head">
          <b>🔍 arXiv 追踪</b>
          <button className="pp-icon-btn" onClick={onClose} title="关闭（Esc）">
            ✕
          </button>
        </div>

        <div className="pp-arx-form" style={{ gap: 6 }}>
          <button
            className={`pp-arx-btn${mode === "search" ? " primary" : ""}`}
            onClick={() => setMode("search")}
          >
            关键词检索
          </button>
          <button
            className={`pp-arx-btn${mode === "track" ? " primary" : ""}`}
            onClick={() => setMode("track")}
          >
            定期追踪
          </button>
          <button
            className={`pp-arx-btn${mode === "drill" ? " primary" : ""}`}
            onClick={() => setMode("drill")}
          >
            参考文献下钻
          </button>
        </div>

        {mode === "search" && (
          <>
            <div className="pp-arx-form">
              <input
                className="pp-arx-input"
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter" && !e.nativeEvent.isComposing) void onSearch();
                }}
                placeholder="关键词，例如 transformer"
              />
              <select
                className="pp-arx-select"
                value={activeCat}
                onChange={(e) => setCat(e.target.value)}
                title="arXiv 分类"
              >
                <option value="all">全部分类（不限）</option>
                {cats.map((c) => (
                  <option key={c} value={c}>
                    {c}
                  </option>
                ))}
              </select>
              <select
                className="pp-arx-select"
                value={maxResults}
                onChange={(e) => setMaxResults(Number(e.target.value))}
                title="获取数量"
              >
                {UI.ARXIV_MAX_OPTIONS.map((n) => (
                  <option key={n} value={n}>
                    {n} 篇
                  </option>
                ))}
              </select>
              <button className="pp-arx-btn primary" onClick={() => void onSearch()} disabled={searching}>
                {searching ? "获取中…" : "获取最新论文"}
              </button>
            </div>

            {status && <div className={`pp-arx-status${offline ? " warn" : ""}`}>{status}</div>}

            <div className="pp-arx-list">
              {papers.length === 0 ? (
                <div className="pp-hint">
                  输入关键词与分类，点击「获取最新论文」。结果可点赞点踩、下载入库，或打开 arXiv 原文。
                </div>
              ) : (
                papers.map((p, i) => renderPaper(p, i))
              )}
            </div>
          </>
        )}

        {mode === "track" && (
          <>
            <div className="pp-arx-status" style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
              <span>
                📡 后台每 {track.interval_hours ?? 6} 小时自动刷新（分类 {track.category || "cs.CL"}）
                {track.last_refresh_text ? ` · 上次刷新 ${track.last_refresh_text}` : " · 尚未刷新"}
                {Number(track.new_count) > 0 ? ` · 本次新增 ${track.new_count} 篇` : ""}
              </span>
              <span style={{ flex: 1 }} />
              <button className="pp-arx-mini purple" onClick={() => void onRefreshTrack()} disabled={trackBusy}>
                {trackBusy ? "刷新中…" : "立即刷新"}
              </button>
            </div>
            {trackErr && <div className="pp-arx-status warn">{trackErr}</div>}
            <div className="pp-arx-list">
              {trackItems.length === 0 ? (
                <div className="pp-hint">
                  还没有追踪结果：后台会在服务启动后自动刷新一次（约 8 秒），也可以点右上角「立即刷新」。
                  结果按「有 GitHub 代码 &gt; 本地相关性」排序，NEW 表示本次新出现的论文。
                </div>
              ) : (
                trackItems.map((p, i) => renderPaper(p, i))
              )}
            </div>
          </>
        )}

        {mode === "drill" && (
          <>
            <div className="pp-arx-form">
              <select
                className="pp-arx-select"
                value={drillDoc}
                onChange={(e) => setDrillDoc(e.target.value)}
                title="选择要下钻的本地文献"
                style={{ flex: 1, minWidth: 180 }}
              >
                {docs.length === 0 && <option value="">（本地暂无文献）</option>}
                {docs.map((d) => (
                  <option key={d} value={d}>
                    {d}
                  </option>
                ))}
              </select>
              <button className="pp-arx-btn primary" onClick={() => void onDrill()} disabled={drillBusy || !drillDoc}>
                {drillBusy ? "下钻中…" : "按引用含金量下钻"}
              </button>
            </div>
            {drillErr && <div className="pp-arx-status warn">{drillErr}</div>}
            {drillItems.length > 0 && (
              <div className="pp-arx-status">
                共 {drillMeta.total ?? "?"} 条参考文献，筛选出 {drillMeta.kept ?? "?"} 条高含金量条目，取前 {drillItems.length} 条去 arXiv 匹配
              </div>
            )}
            <div className="pp-arx-list">
              {drillItems.length === 0 ? (
                <div className="pp-hint">
                  选择一篇已入库文献后点击「按引用含金量下钻」：系统会扫描正文 [N] 引用上下文，
                  把只在客套/列举语境出现的“应付式引用”剔掉，再用高价值条目的标题去 arXiv 匹配并下载入库。
                </div>
              ) : (
                drillItems.map((it, i) => (
                  <div className="pp-arx-item" key={`drill-${i}`}>
                    <div className="pp-arx-title">
                      [{it.ref.n}] {it.ref.text}
                    </div>
                    <div className="pp-arx-tags">
                      <span className="pp-arx-tag b">含金量 {it.ref.score} 分</span>
                      <span className="pp-arx-tag">{it.ref.grade}</span>
                      <span className="pp-arx-tag">正文引用 {it.ref.in_text} 处</span>
                    </div>
                    <div className="pp-arx-reason">🧮 {it.ref.reason}</div>
                    {it.error && <div className="pp-arx-status warn">{it.error}</div>}
                    {it.matches.length === 0 && !it.error && (
                      <div className="pp-arx-meta">arXiv 未匹配到（可能不是预印本或标题抽取偏差），检索词：{it.query_title}</div>
                    )}
                    {it.matches.map((m, j) => (
                      <div key={`m-${i}-${j}`} style={{ marginTop: 8, paddingTop: 8, borderTop: "1px dashed #e6eaf2" }}>
                        {m.arxiv_url ? (
                          <a className="pp-arx-title" href={m.arxiv_url} target="_blank" rel="noreferrer">
                            {m.title}
                          </a>
                        ) : (
                          <div className="pp-arx-title">{m.title}</div>
                        )}
                        <div className="pp-arx-meta">
                          {[m.authors, m.published].filter(Boolean).join(" · ")}
                        </div>
                        <div className="pp-arx-tags">
                          {m.github_url ? (
                            <a className="pp-arx-tag g" href={m.github_url} target="_blank" rel="noreferrer" style={{ textDecoration: "none" }}>
                              ✓ GitHub
                            </a>
                          ) : (
                            <span className="pp-arx-tag">无代码</span>
                          )}
                          {Number(m.local_relevance) > 0 && (
                            <span className="pp-arx-tag b">本地相关 {m.local_relevance} 分</span>
                          )}
                        </div>
                        {m.recommend_reason && <div className="pp-arx-reason">💡 {m.recommend_reason}</div>}
                        <div className="pp-arx-actions">
                          <button
                            className="pp-arx-mini purple"
                            disabled={downloading === (m.arxiv_url || m.title)}
                            onClick={() => void onDownload(m)}
                          >
                            {downloading === (m.arxiv_url || m.title) ? "下载中…" : "⬇ 下载入库"}
                          </button>
                          {m.arxiv_url && (
                            <a className="pp-arx-mini ghost" href={m.arxiv_url} target="_blank" rel="noreferrer">
                              arXiv 原文
                            </a>
                          )}
                        </div>
                      </div>
                    ))}
                  </div>
                ))
              )}
            </div>
          </>
        )}
      </div>
    </div>
  );
}
