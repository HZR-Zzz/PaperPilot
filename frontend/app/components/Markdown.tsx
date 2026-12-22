"use client";

/**
 * Markdown 渲染器（替代原 page.tsx 里手写的 renderOutput / KaTeX 正则）
 * 依赖： npm i react-markdown remark-gfm remark-math rehype-katex katex
 * 特性：GFM 表格/列表、$...$ 与 $$...$$ 公式（KaTeX）、[Page X] 渲染成可点击引用 chip
 */

import React from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import remarkMath from "remark-math";
import rehypeKatex from "rehype-katex";

interface Props {
  text: string;
  /** 点击引用 chip：定位到原文第 N 页 */
  onPage?: (page: number) => void;
}

export default function Markdown({ text, onPage }: Props) {
  // 把 [Page 7] 规范成站内锚点链接，由 a 渲染器接管成可点击 chip。
  // 注意：不能用自定义协议（如 page://7）——react-markdown 默认 urlTransform 会把未知协议清空，
  // 导致 href 变成空字符串、退化成普通 <a target="_blank" href="#">，点击只会新开空白页而不是跳页。
  const PAGE_HREF_PREFIX = "#pp-page-";
  const src = (text || "")
    .replace(/\[\s*Page\s*(\d+)\s*\]/gi, (_m, p) => `[Page ${p}](${PAGE_HREF_PREFIX}${p})`)
    .replace(/\u0000/g, "");

  return (
    <div className="pp-md">
      <ReactMarkdown
        remarkPlugins={[remarkGfm, remarkMath]}
        rehypePlugins={[rehypeKatex]}
        components={{
          a: ({ href, children }) => {
            const h = href || "";
            const pageStr = h.startsWith(PAGE_HREF_PREFIX)
              ? h.slice(PAGE_HREF_PREFIX.length)
              : h.startsWith("page://")
              ? h.slice("page://".length)
              : null;
            if (pageStr !== null) {
              const p = Number(pageStr);
              return (
                <button
                  type="button"
                  className="pp-cite"
                  title={`查看原文第 ${p} 页`}
                  onClick={(e) => {
                    e.preventDefault();
                    if (Number.isFinite(p)) onPage?.(p);
                  }}
                >
                  {children}
                </button>
              );
            }
            return (
              <a href={h || "#"} target="_blank" rel="noreferrer noopener">
                {children}
              </a>
            );
          },
        }}
      >
        {src}
      </ReactMarkdown>
    </div>
  );
}
