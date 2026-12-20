"use client";

/**
 * ArxivPanel —— arXiv 追踪弹层：按关键词 / 分类检索最新论文，支持点赞点踩、下载入库、打开原文。
 * 对应后端：/config、/arxiv_search、/arxiv_feedback、/arxiv_download。
 */

import React, { useEffect, useState } from "react";
import {
  arxivFeedback,
  downloadArxiv,
  getConfig,
  searchArxiv,
  type ArxivPaper,
} from "../lib/api";
import { UI } from "../uiConstants";

interface Props {
  open: boolean;
  onClose: () => void;
  /** 下载并入库成功后回调，参数为后端返回的 filename */
  onDownloaded: (filename: string) => void | Promise<void>;
}

const FALLBACK_CATS = ["cs.CL", "cs.CV", "cs.LG", "cs.AI", "cs.IR"];

export default function ArxivPanel({ open, onClose, onDownloaded }: Props) {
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

  /* 打开时拉一次配置（分类列表 + 默认分类） */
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
    return () => {
      alive = false;
    };
  }, [open]);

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
            papers.map((p, i) => {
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
                    {p.source === "mock_offline" && <span className="pp-arx-tag a" style={{ marginLeft: 6 }}>离线兜底</span>}
                  </div>
                  <div className="pp-arx-tags">
                    {p.github_url ? (
                      <a className="pp-arx-tag g" href={p.github_url} target="_blank" rel="noreferrer" style={{ textDecoration: "none" }}>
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
            })
          )}
        </div>
      </div>
    </div>
  );
}
