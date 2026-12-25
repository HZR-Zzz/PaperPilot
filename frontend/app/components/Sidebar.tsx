"use client";

/**
 * Sidebar —— DeepSeek 式左侧栏：新建对话 + 会话历史 + 文献库（多选 / 阅读 / 删除 / 上传）
 * 支持折叠为 56px 图标栏。
 */

import React, { useRef } from "react";
import type { DocItem } from "../lib/api";

export interface ConvItem {
  id: string;
  title: string;
  ts: number;
}

interface Props {
  collapsed: boolean;
  onToggleCollapse: () => void;

  docs: DocItem[];
  selected: string[];
  activeDoc: string;
  onPickDoc: (name: string) => void;        // 打开该文献（右侧阅读 canvas）
  onToggleSelect: (name: string) => void;   // 勾选 / 取消（多文献对比）
  onDeleteDoc: (name: string) => void;
  onRenameDoc: (oldName: string, newName: string) => void;
  onUploadFiles: (files: File[]) => void;
  uploading: boolean;

  conversations: ConvItem[];
  activeConv: string;
  onNewConv: () => void;
  onPickConv: (id: string) => void;
  onDeleteConv: (id: string) => void;
  onClearConvs: () => void;
}

export default function Sidebar(p: Props) {
  const fileRef = useRef<HTMLInputElement | null>(null);
  const pickFiles = () => fileRef.current?.click();

  if (p.collapsed) {
    return (
      <aside className="pp-side collapsed">
        <div className="pp-logo" title="PaperPilot">P</div>
        <button className="pp-icon-btn" title="新建对话" onClick={p.onNewConv}>＋</button>
        <button className="pp-icon-btn" title="上传 PDF" onClick={pickFiles}>📎</button>
        <button className="pp-icon-btn" title="展开侧栏" onClick={p.onToggleCollapse}>»</button>
        <input
          ref={fileRef}
          type="file"
          accept=".pdf"
          multiple
          style={{ display: "none" }}
          onChange={(e) => {
            const fs = Array.from(e.target.files || []);
            e.target.value = "";
            if (fs.length) p.onUploadFiles(fs);
          }}
        />
      </aside>
    );
  }

  return (
    <aside className="pp-side">
      <div className="pp-brand">
        <div className="pp-logo">P</div>
        <div className="pp-brand-name">PaperPilot</div>
        <button className="pp-icon-btn" title="收起侧栏" onClick={p.onToggleCollapse}>«</button>
      </div>

      <button className="pp-new-btn" onClick={p.onNewConv}>＋ 新建对话</button>

      <div className="pp-side-scroll">
        <div className="pp-section">
          <span>会话</span>
          {p.conversations.length > 0 && (
            <span className="pp-section-act" title="清空全部会话" onClick={p.onClearConvs}>
              清空
            </span>
          )}
        </div>
        {p.conversations.length === 0 && (
          <div style={{ color: "#8a93a3", fontSize: 12, padding: "4px 9px 8px" }}>
            还没有会话，直接在下方输入问题开始
          </div>
        )}
        {p.conversations.map((c) => (
          <div
            key={c.id}
            className={`pp-conv${c.id === p.activeConv ? " active" : ""}`}
            title={c.title}
            onClick={() => p.onPickConv(c.id)}
          >
            <span className="pp-conv-title">{c.title || "新对话"}</span>
            <button
              className="pp-conv-del"
              title="删除该会话（不可恢复）"
              onClick={(e) => {
                e.stopPropagation();
                if (window.confirm(`删除会话「${c.title || "新对话"}」？（不可恢复）`)) p.onDeleteConv(c.id);
              }}
            >
              ×
            </button>
          </div>
        ))}

        <div className="pp-section">
          <span>文献库</span>
          <span style={{ color: "#8a93a3" }}>{p.docs.length} 篇</span>
        </div>
        {p.docs.length === 0 && (
          <div style={{ color: "#8a93a3", fontSize: 12, padding: "4px 9px 8px" }}>
            暂无文献，点下方上传 PDF
          </div>
        )}
        {p.docs.map((d) => (
          <div key={d.name} className={`pp-doc${d.name === p.activeDoc ? " active" : ""}`}>
            <input
              type="checkbox"
              title="勾选用于多文献对比 / 图谱 / 对比问答"
              checked={p.selected.includes(d.name)}
              onChange={() => p.onToggleSelect(d.name)}
            />
            <span className="pp-doc-name" title={`${d.name} · ${d.chunks} 块`} onClick={() => p.onPickDoc(d.name)}>
              {d.name}
            </span>
            <button
              className="pp-doc-edit"
              title="重命名该文献"
              onClick={(e) => {
                e.stopPropagation();
                const nn = window.prompt("重命名文献（可去掉 .pdf 后缀）", d.name);
                if (nn && nn.trim() && nn.trim() !== d.name) p.onRenameDoc(d.name, nn.trim());
              }}
            >
              ✎
            </button>
            <button
              className="pp-doc-del"
              title="从库里删除该文献"
              onClick={(e) => {
                e.stopPropagation();
                p.onDeleteDoc(d.name);
              }}
            >
              ×
            </button>
          </div>
        ))}
      </div>

      <div className="pp-side-foot">
        <label className="pp-upload-label">
          <input
            type="file"
            accept=".pdf"
            multiple
            onChange={(e) => {
              const fs = Array.from(e.target.files || []);
              e.target.value = "";
              if (fs.length) p.onUploadFiles(fs);
            }}
          />
          {p.uploading ? "解析入库中…" : "＋ 上传 PDF 到文献库"}
        </label>
      </div>
    </aside>
  );
}
