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
  // 把 [Page 7] 规范成站内链接 page://7，由 a 渲染器接管成 chip
  const src = (text || "")
    .replace(/\[\s*Page\s*(\d+)\s*\]/gi, (_m, p) => `[Page ${p}](page://${p})`)
    .replace(/\u0000/g, "");

  return (
    <div className="pp-md">
      <ReactMarkdown
        remarkPlugins={[remarkGfm, remarkMath]}
        rehypePlugins={[rehypeKatex]}
        components={{
          a: ({ href, children }) => {
            if (href && href.startsWith("page://")) {
              const p = Number(href.slice("page://".length));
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
              <a href={href || "#"} target="_blank" rel="noreferrer noopener">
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
