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
  let src = (text || "").replace(/\u0000/g, "");
  // 1) 模型有时把引用包在反引号里（`[Page 1]`），会整段变成行内代码、无法点击：先剥掉反引号
  src = src.replace(/`\s*(\[\s*Page\s*[^\]]+\])\s*`/gi, "$1");
  // 2) 已带站内锚点的写法 [Page 1](#pp-page-1) 先归一成 [Page 1]，避免重复替换成坏链接
  src = src.replace(
    /\[\s*Page\s*([0-9]+(?:\s*[,，、]\s*[0-9]+)*)\s*\]\(\s*#[^)]*\)/gi,
    "[Page $1]"
  );
  // 3) 统一转成站内链接：支持 [Page 7] 与 [Page 1, 2] 多页码
  src = src.replace(/\[\s*Page\s*([0-9]+(?:\s*[,，、]\s*[0-9]+)*)\s*\]/gi, (_m, nums) => {
    const ps = String(nums).match(/\d+/g) || [];
    return ps.length ? ps.map((p) => `[Page ${p}](${PAGE_HREF_PREFIX}${p})`).join(" ") : _m;
  });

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
                  title={Number.isFinite(p) ? `查看原文第 ${p} 页` : "页码无效"}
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
