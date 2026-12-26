/* PaperPilot 新版界面：设计变量 + 全局样式（浅色主题，参考 DeepSeek / 豆包：白底 + 蓝色主色） */

export const C = {
  bg: "#ffffff",
  side: "#f9fbff",
  panel: "#ffffff",
  hover: "#eef3fb",
  border: "#e6eaf2",
  text: "#1f2329",
  sub: "#5c6675",
  dim: "#8a93a3",
  accent: "#4d6bfe",
  accentSoft: "rgba(77,107,254,0.10)",
  green: "#12a150",
  amber: "#d97706",
  red: "#e5484d",
};

export const CSS = `
.pp-shell *{box-sizing:border-box}
.pp-shell{display:flex;height:100vh;width:100%;background:${C.bg};color:${C.text};overflow:hidden;
  font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif;font-size:14px}
.pp-shell ::-webkit-scrollbar{width:8px;height:8px}
.pp-shell ::-webkit-scrollbar-thumb{background:#d5dce8;border-radius:8px}
.pp-shell ::-webkit-scrollbar-thumb:hover{background:#c0cadb}
.pp-shell ::-webkit-scrollbar-track{background:transparent}

/* ---------- 左侧栏 ---------- */
.pp-side{width:264px;flex-shrink:0;display:flex;flex-direction:column;background:${C.side};border-right:1px solid ${C.border};transition:width .15s ease}
.pp-side.collapsed{width:56px;align-items:center;padding:10px 0;gap:10px}
.pp-brand{display:flex;align-items:center;gap:8px;padding:14px 14px 10px}
.pp-logo{width:26px;height:26px;border-radius:8px;background:linear-gradient(135deg,#4d6bfe,#8b5cf6);display:flex;align-items:center;justify-content:center;font-weight:800;font-size:13px;color:#fff;flex-shrink:0}
.pp-brand-name{font-weight:700;font-size:15px;letter-spacing:.2px;flex:1;color:${C.text}}
.pp-icon-btn{width:28px;height:28px;border-radius:8px;border:none;background:transparent;color:${C.sub};cursor:pointer;font-size:15px;display:inline-flex;align-items:center;justify-content:center}
.pp-icon-btn:hover{background:${C.hover};color:${C.text}}
.pp-new-btn{margin:4px 12px 10px;padding:9px 12px;border-radius:12px;border:1px solid #dfe6f3;background:#ffffff;color:#2f54eb;font-size:13px;font-weight:600;cursor:pointer;display:flex;align-items:center;gap:6px;justify-content:center;box-shadow:0 1px 2px rgba(15,23,42,.04)}
.pp-new-btn:hover{border-color:${C.accent};background:#f3f6ff}
.pp-side-scroll{flex:1;overflow-y:auto;padding:0 8px 8px}
.pp-section{font-size:11px;color:${C.dim};padding:10px 8px 5px;letter-spacing:.5px;display:flex;justify-content:space-between;align-items:center}
.pp-conv{display:flex;align-items:center;gap:4px;padding:7px 9px;border-radius:8px;color:${C.sub};font-size:13px;cursor:pointer;margin-bottom:2px}
.pp-conv:hover{background:${C.hover};color:${C.text}}
.pp-conv.active{background:#e8efff;color:#2f54eb;font-weight:600}
.pp-conv-title{flex:1;min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.pp-conv-del{opacity:0;background:transparent;border:none;color:${C.dim};cursor:pointer;font-size:14px;line-height:1;padding:0 3px;flex-shrink:0}
.pp-conv:hover .pp-conv-del{opacity:1}
.pp-conv-del:hover{color:${C.red}}
.pp-section-act{color:${C.dim};font-size:11px;cursor:pointer;letter-spacing:0}
.pp-section-act:hover{color:${C.red}}
.pp-doc{display:flex;align-items:center;gap:6px;padding:6px 6px 6px 4px;border-radius:8px;font-size:12.5px}
.pp-doc:hover{background:${C.hover}}
.pp-doc.active{background:#e8efff}
.pp-doc input[type=checkbox]{accent-color:${C.accent};cursor:pointer;flex-shrink:0;margin:0}
.pp-doc-name{flex:1;min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;color:${C.sub};cursor:pointer}
.pp-doc.active .pp-doc-name{color:#2f54eb;font-weight:600}
.pp-doc-del,.pp-doc-edit{opacity:0;background:transparent;border:none;color:${C.dim};cursor:pointer;font-size:13px;padding:0 3px}
.pp-doc:hover .pp-doc-del,.pp-doc:hover .pp-doc-edit{opacity:1}
.pp-doc-del:hover{color:${C.red}}
.pp-doc-edit:hover{color:#2f54eb}
.pp-side-foot{padding:8px 10px;border-top:1px solid ${C.border}}
.pp-upload-label{display:flex;align-items:center;justify-content:center;gap:6px;padding:8px 10px;border-radius:10px;border:1px dashed #c8d3e6;color:${C.sub};font-size:12.5px;cursor:pointer;background:#ffffff}
.pp-upload-label:hover{border-color:${C.accent};color:#2f54eb;background:#f5f8ff}
.pp-upload-label input{display:none}

/* ---------- 主区 ---------- */
.pp-main{flex:1;min-width:0;display:flex;flex-direction:column;position:relative;background:linear-gradient(180deg,#f7faff 0%,#ffffff 220px)}
.pp-topbar{height:48px;flex-shrink:0;display:flex;align-items:center;gap:8px;padding:0 14px;border-bottom:1px solid ${C.border};background:rgba(255,255,255,.85);backdrop-filter:blur(6px)}
.pp-topbar-title{flex:1;min-width:0;font-size:13px;color:${C.sub};white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.pp-topbar-btn{padding:5px 10px;border-radius:8px;border:1px solid ${C.border};background:#ffffff;color:${C.sub};font-size:12px;cursor:pointer;white-space:nowrap}
.pp-topbar-btn:hover{color:${C.text};border-color:#c8d3e6;background:#f7f9fc}
.pp-topbar-btn.on{background:${C.accentSoft};color:#2f54eb;border-color:#bccbff}

.pp-chat{flex:1;overflow-y:auto;position:relative}
.pp-thread{max-width:780px;margin:0 auto;padding:26px 22px 168px}
.pp-user-bubble{background:#e9f0ff;color:#1f2329;border:1px solid #d7e3ff;border-radius:16px 16px 4px 16px;padding:9px 14px;max-width:80%;margin-left:auto;margin-bottom:18px;white-space:pre-wrap;word-break:break-word;line-height:1.6;width:fit-content}
.pp-assistant{margin-bottom:24px}
.pp-assistant-head{display:flex;align-items:center;gap:8px;margin-bottom:8px;color:${C.sub};font-size:12.5px}
.pp-avatar{width:22px;height:22px;border-radius:7px;background:linear-gradient(135deg,#4d6bfe,#8b5cf6);display:inline-flex;align-items:center;justify-content:center;color:#fff;font-size:11px;font-weight:800}

/* ---------- 空状态 ---------- */
.pp-hero{max-width:780px;margin:0 auto;padding:11vh 22px 0;text-align:center}
.pp-hero h1{font-size:30px;margin:0 0 8px;font-weight:700;letter-spacing:.3px;background:linear-gradient(90deg,#1f2329,#2f54eb 55%,#7c5cff);-webkit-background-clip:text;background-clip:text;color:transparent}
.pp-hero p{margin:0;color:${C.sub};font-size:14px}
.pp-cards{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px;margin-top:30px;text-align:left}
.pp-card{border:1px solid ${C.border};background:#ffffff;border-radius:14px;padding:14px 14px 13px;cursor:pointer;transition:border-color .15s,transform .15s,box-shadow .15s;box-shadow:0 1px 3px rgba(15,23,42,.04)}
.pp-card:hover{border-color:#bccbff;transform:translateY(-1px);box-shadow:0 6px 18px rgba(77,107,254,.10)}
.pp-card b{display:block;font-size:13.5px;margin-bottom:5px;color:${C.text};font-weight:600}
.pp-card span{font-size:12px;color:${C.dim};line-height:1.55}
.pp-kbd{display:inline-block;margin-top:22px;color:${C.dim};font-size:12px}
.pp-kbd kbd{background:#f4f6fa;border:1px solid ${C.border};border-radius:5px;padding:1px 6px;font-family:inherit;font-size:11px}

/* ---------- 输入区 ---------- */
.pp-composer-wrap{position:absolute;left:0;right:0;bottom:0;padding:34px 18px 18px;background:linear-gradient(180deg,rgba(255,255,255,0),rgba(255,255,255,.92) 38%,#ffffff)}
.pp-composer{max-width:780px;margin:0 auto;border:1px solid #dfe6f3;background:#ffffff;border-radius:18px;padding:10px 10px 8px 14px;box-shadow:0 8px 28px rgba(15,23,42,.08)}
.pp-composer:focus-within{border-color:#9fb4ff;box-shadow:0 8px 28px rgba(77,107,254,.12)}
.pp-attach-row{display:flex;flex-wrap:wrap;gap:6px;margin-bottom:6px}
.pp-quick-row{display:flex;flex-wrap:wrap;align-items:center;gap:6px;margin:2px 0 6px}
.pp-quick-label{font-size:11px;color:#8a94a6}
.pp-quick{padding:3px 10px;border-radius:999px;border:1px solid #dfe6f3;background:#f7f9fc;color:#334155;font-size:12px;cursor:pointer;white-space:nowrap;line-height:1.5}
.pp-quick:hover:not(:disabled){border-color:#9fb4ff;color:#2f54eb;background:#f0f4ff}
.pp-quick:disabled{opacity:.5;cursor:not-allowed}
.pp-chip{display:inline-flex;align-items:center;gap:5px;max-width:220px;padding:2px 8px;border-radius:999px;background:${C.accentSoft};border:1px solid #cfdcff;color:#2f54eb;font-size:11.5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.pp-chip button{background:transparent;border:none;color:#7f95e8;cursor:pointer;padding:0;font-size:12px}
.pp-input-row{display:flex;align-items:flex-end;gap:8px}
.pp-input{flex:1;background:transparent;border:none;outline:none;resize:none;color:${C.text};font-size:15px;line-height:1.55;max-height:150px;font-family:inherit;padding:4px 0}
.pp-input::placeholder{color:${C.dim}}
.pp-send{width:36px;height:36px;border-radius:10px;border:none;flex-shrink:0;cursor:pointer;font-size:15px;display:inline-flex;align-items:center;justify-content:center;background:${C.accent};color:#fff;box-shadow:0 2px 8px rgba(77,107,254,.28)}
.pp-send:hover:not(:disabled){background:#3f5cf0}
.pp-send:disabled{background:#e8ecf4;color:#a7b0c0;cursor:not-allowed;box-shadow:none}
.pp-send.stop{background:#fee2e2;color:#dc2626;box-shadow:none}
.pp-composer-hint{display:flex;justify-content:space-between;margin-top:4px;color:${C.dim};font-size:11px}
.pp-drop{position:absolute;inset:0;background:rgba(255,255,255,.86);border:2px dashed ${C.accent};display:flex;align-items:center;justify-content:center;font-size:16px;color:#2f54eb;font-weight:600;z-index:9;pointer-events:none}

/* ---------- Markdown 正文 ---------- */
.pp-md{line-height:1.78;font-size:14.5px;color:${C.text};word-break:break-word}
.pp-md p{margin:0 0 10px}
.pp-md h1,.pp-md h2,.pp-md h3,.pp-md h4{margin:18px 0 8px;color:#111827;line-height:1.4}
.pp-md h1{font-size:20px}.pp-md h2{font-size:18px}.pp-md h3{font-size:16px}.pp-md h4{font-size:14.5px}
.pp-md ul,.pp-md ol{margin:0 0 10px;padding-left:22px}
.pp-md li{margin:3px 0}
.pp-md code{background:#f4f6fa;border:1px solid ${C.border};border-radius:5px;padding:1px 5px;font-size:12.5px;font-family:ui-monospace,SFMono-Regular,Consolas,monospace;color:#c7254e}
.pp-md pre{background:#f7f9fc;border:1px solid ${C.border};border-radius:10px;padding:12px;overflow-x:auto;margin:0 0 12px}
.pp-md pre code{background:transparent;border:none;padding:0;font-size:12.5px;line-height:1.6;color:#24292f}
.pp-md table{border-collapse:collapse;width:100%;margin:6px 0 14px;font-size:13px;display:block;overflow-x:auto}
.pp-md th,.pp-md td{border:1px solid ${C.border};padding:6px 9px;text-align:left;vertical-align:top}
.pp-md th{background:#f4f6fa;color:#374151;white-space:nowrap}
.pp-md blockquote{border-left:3px solid ${C.accent};margin:0 0 10px;padding:2px 12px;color:${C.sub};background:#f7f9ff}
.pp-md a{color:#2f54eb}
.pp-md hr{border:none;border-top:1px solid ${C.border};margin:14px 0}
.pp-cite{display:inline-flex;align-items:center;background:rgba(77,107,254,.10);color:#2f54eb;border:1px solid rgba(77,107,254,.32);border-radius:6px;padding:0 5px;font-size:12px;line-height:1.55;cursor:pointer;margin:0 2px;font-family:inherit;vertical-align:baseline}
.pp-cite:hover{background:rgba(77,107,254,.2);color:#1d3fd0}

/* ---------- 右侧 Canvas ---------- */
.pp-canvas{width:46%;max-width:860px;min-width:380px;flex-shrink:0;display:flex;flex-direction:column;background:#ffffff;border-left:1px solid ${C.border};animation:pp-slide .16s ease}
@keyframes pp-slide{from{opacity:.4;transform:translateX(12px)}to{opacity:1;transform:none}}
.pp-canvas-head{height:48px;flex-shrink:0;display:flex;align-items:center;gap:4px;padding:0 10px;border-bottom:1px solid ${C.border};overflow-x:auto;scrollbar-width:none;background:#ffffff}
.pp-canvas-head::-webkit-scrollbar{height:0}
.pp-tab{padding:5px 11px;border-radius:8px;border:none;background:transparent;color:${C.sub};font-size:12.5px;cursor:pointer;white-space:nowrap}
.pp-tab:hover{color:${C.text};background:#f4f7fc}
.pp-tab.on{background:${C.accentSoft};color:#2f54eb;font-weight:600}
.pp-canvas-body{flex:1;overflow-y:auto;min-height:0}
/* 阅读页签：双栏各自滚动，便于原文/译文联动滚动 */
.pp-canvas-body.read-mode{overflow:hidden;display:flex;flex-direction:column}
.pp-canvas-body.read-mode .pp-reader{flex:1;min-height:0;overflow:hidden}
.pp-canvas-body.read-mode .pp-col{overflow-y:auto;min-height:0;min-width:0}
.pp-toc-select{max-width:168px;height:26px;padding:0 6px;border-radius:7px;border:1px solid #dfe6f3;background:#ffffff;color:#3f4a5c;font-size:12px;outline:none;cursor:pointer}
.pp-toc-select:focus{border-color:${C.accent}}
.pp-reader-bar{display:flex;align-items:center;gap:8px;padding:10px 14px;border-bottom:1px solid ${C.border};position:sticky;top:0;background:#ffffff;z-index:2;flex-wrap:wrap}
.pp-reader-bar .sp{flex:1}
.pp-mini-btn{padding:4px 10px;border-radius:8px;border:1px solid #dfe6f3;background:#ffffff;color:#3f4a5c;font-size:12px;cursor:pointer}
.pp-mini-btn:hover{border-color:${C.accent};color:#2f54eb}
.pp-mini-btn:disabled{opacity:.45;cursor:not-allowed}
.pp-mini-btn.primary{background:#edf2ff;border-color:#bccbff;color:#2f54eb;font-weight:600}
.pp-reader{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:0;min-height:0}
.pp-col{padding:14px 14px 40px;min-width:0}
.pp-col + .pp-col{border-left:1px solid ${C.border}}
.pp-col-title{font-size:11px;color:${C.dim};letter-spacing:.5px;margin-bottom:8px;display:flex;justify-content:space-between;align-items:center}
.pp-paper{white-space:pre-wrap;word-break:break-word;font-size:12.8px;line-height:1.75;color:#3f4a5c}
.pp-paper.zh{color:#1f2329}
.pp-paper.pp-flash{animation:pp-flash 2.8s ease-out;border-radius:8px}
@keyframes pp-flash{0%,22%{background:rgba(250,204,21,.45);box-shadow:inset 3px 0 0 #eab308}60%{background:rgba(250,204,21,.22);box-shadow:inset 3px 0 0 rgba(234,179,8,.6)}100%{background:transparent;box-shadow:inset 3px 0 0 transparent}}
.pp-cite-ref{color:#2f54eb;cursor:pointer;font-weight:700;background:rgba(77,107,254,.10);border-radius:4px;padding:0 2px;transition:background .25s,color .25s,box-shadow .25s,padding .25s}
.pp-cite-ref:hover{background:rgba(77,107,254,.22);color:#1d3fd0}
.pp-cite-ref.pp-ref-hl{background:#2f54eb;color:#fff;border-left:4px solid #93a8ff;padding-left:4px;box-shadow:0 0 0 4px rgba(77,107,254,.22)}
.pp-selpop{position:fixed;z-index:300;width:360px;max-width:calc(100vw - 24px);max-height:calc(100vh - 16px);overflow-y:auto;background:#ffffff;border:1px solid #c9d6ff;border-radius:12px;padding:10px;box-shadow:0 14px 40px rgba(15,23,42,.18);display:flex;flex-direction:column;gap:8px}
.pp-selpop-btns{display:flex;gap:6px;align-items:center;border-bottom:1px solid ${C.border};padding-bottom:8px}
.pp-selpop-btn{flex:1;min-width:0;padding:5px 6px;border:none;border-radius:7px;color:#fff;font-size:12px;font-weight:600;cursor:pointer;white-space:nowrap;transition:filter .15s}
.pp-selpop-btn:hover:not(:disabled){filter:brightness(1.08)}
.pp-selpop-btn:disabled{opacity:.5;cursor:not-allowed}
.pp-selpop-btn.translate{background:#2f54eb}
.pp-selpop-btn.rewrite{background:#7c3aed}
.pp-selpop-btn.en{background:#d97706}
.pp-selpop-btn.close{flex:0 0 auto;background:#e5484d;padding:5px 9px}
.pp-selpop-src{font-size:12px;color:#7a8597;font-style:italic;line-height:1.5;max-height:48px;overflow:hidden;text-overflow:ellipsis}
.pp-selpop-out{font-size:12.5px;color:#1f2329;line-height:1.65;max-height:200px;overflow-y:auto;white-space:pre-wrap;border-top:1px solid ${C.border};padding-top:8px}
.pp-selpop-out.err{color:#dc2626}
.pp-jump-tag{font-size:11.5px;color:#92400e;background:#fef3c7;border:1px solid #fcd34d;border-radius:999px;padding:1px 9px;white-space:nowrap;animation:pp-tag-fade 3.1s ease forwards}
@keyframes pp-tag-fade{0%,72%{opacity:1}100%{opacity:0}}
.pp-placeholder{color:${C.dim};font-size:12.5px;line-height:1.7;padding:16px 0}
.pp-graph-wrap{height:100%;min-height:380px;display:flex;flex-direction:column}
.pp-graph-box{flex:1;min-height:360px}
.pp-fw{padding:14px 16px 40px}
.pp-fw h4{font-size:12px;color:${C.dim};margin:16px 0 6px;letter-spacing:.4px;font-weight:500}
.pp-ref-list{margin:0;padding-left:18px;color:${C.sub};font-size:12.5px;line-height:1.7}
.pp-mermaid{background:#f7f9fc;border:1px solid ${C.border};border-radius:10px;padding:10px;overflow-x:auto}
.pp-codeblock{background:#f7f9fc;border:1px solid ${C.border};border-radius:10px;padding:10px;font-size:11.5px;color:#3f4a5c;overflow-x:auto;white-space:pre;font-family:ui-monospace,Consolas,monospace}
.pp-hint{color:${C.dim};font-size:12.5px;line-height:1.7;padding:22px 18px;text-align:center}
.pp-chart{padding:14px}
.pp-chart-bar{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.pp-chart-label{font-size:12px;color:${C.sub};white-space:nowrap}
.pp-chart-select{background:#ffffff;border:1px solid #dfe6f3;border-radius:8px;color:#3f4a5c;font-size:12px;padding:4px 8px;outline:none}
.pp-chart-upload{cursor:pointer}
.pp-chart-upload.disabled{opacity:.5;cursor:not-allowed}
.pp-chart-file{font-size:11.5px;color:${C.dim};margin-top:8px;word-break:break-all}
.pp-chart-err{font-size:12px;color:#dc2626;background:#fef2f2;border:1px solid #fecaca;border-radius:8px;padding:8px 10px;margin-top:10px}
.pp-chart-card{margin-top:12px;background:#fafbfe;border:1px solid ${C.border};border-radius:12px;padding:12px}
.pp-chart-meta{font-size:12px;color:#2f54eb;font-weight:600;margin-bottom:8px}
.pp-chart-img{display:block;width:100%;max-width:100%;border-radius:8px;border:1px solid ${C.border};background:#fff;margin-bottom:8px}
.pp-chart-caption{font-size:12.5px;color:#3f4a5c;line-height:1.7;white-space:pre-wrap;padding-top:6px;border-top:1px solid ${C.border}}

/* ---------- arXiv 追踪弹层 ---------- */
.pp-arx-mask{position:fixed;inset:0;z-index:80;background:rgba(15,23,42,.35);backdrop-filter:blur(3px);display:flex;align-items:center;justify-content:center;padding:24px}
.pp-arx-panel{width:min(760px,100%);max-height:86vh;display:flex;flex-direction:column;background:#ffffff;border:1px solid ${C.border};border-radius:16px;box-shadow:0 24px 70px rgba(15,23,42,.22);overflow:hidden}
.pp-arx-head{display:flex;align-items:center;justify-content:space-between;padding:12px 14px;border-bottom:1px solid ${C.border};font-size:14px;font-weight:600}
.pp-arx-form{display:flex;gap:8px;padding:12px 14px 8px;flex-wrap:wrap}
.pp-arx-input{flex:2;min-width:180px;padding:8px 10px;border-radius:9px;border:1px solid #dfe6f3;background:#ffffff;color:${C.text};font-size:12.5px;outline:none}
.pp-arx-input:focus{border-color:${C.accent}}
.pp-arx-select{flex:1;min-width:104px;padding:8px 8px;border-radius:9px;border:1px solid #dfe6f3;background:#ffffff;color:${C.text};font-size:12px;outline:none;cursor:pointer}
.pp-arx-btn{padding:8px 14px;border-radius:9px;border:1px solid #dfe6f3;background:#f5f7fb;color:${C.text};font-size:12.5px;font-weight:600;cursor:pointer;white-space:nowrap}
.pp-arx-btn.primary{background:${C.accent};border-color:${C.accent};color:#fff}
.pp-arx-btn:hover{filter:brightness(1.03)}
.pp-arx-btn:disabled{opacity:.55;cursor:not-allowed}
.pp-arx-status{padding:0 16px 8px;font-size:12px;color:${C.green};line-height:1.5;word-break:break-word}
.pp-arx-status.warn{color:${C.amber}}
.pp-arx-list{flex:1;overflow-y:auto;padding:2px 14px 14px}
.pp-arx-item{padding:12px 2px;border-bottom:1px dashed ${C.border}}
.pp-arx-title{font-size:13.5px;font-weight:700;color:#2f54eb;text-decoration:none;line-height:1.45;display:block;word-break:break-word}
.pp-arx-title:hover{text-decoration:underline}
.pp-arx-meta{font-size:11.5px;color:${C.sub};margin-top:4px;line-height:1.5}
.pp-arx-tags{display:flex;gap:6px;flex-wrap:wrap;margin-top:6px}
.pp-arx-tag{font-size:10.5px;padding:1px 7px;border-radius:4px;border:1px solid ${C.border};color:${C.dim}}
.pp-arx-tag.g{background:#dcfce7;color:#15803d;border-color:transparent}
.pp-arx-tag.b{background:#e8efff;color:#2f54eb;border-color:transparent}
.pp-arx-tag.a{background:#fef3c7;color:#b45309;border-color:transparent}
.pp-arx-reason{font-size:12px;color:#3f4a5c;margin-top:6px;line-height:1.6;font-style:italic}
.pp-arx-summary{font-size:12px;color:${C.dim};margin-top:5px;line-height:1.6;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.pp-arx-actions{display:flex;gap:6px;flex-wrap:wrap;margin-top:8px}
.pp-arx-mini{font-size:11.5px;padding:3px 9px;border-radius:6px;border:none;cursor:pointer;color:#fff;text-decoration:none;display:inline-flex;align-items:center;gap:3px}
.pp-arx-mini:disabled{opacity:.5;cursor:not-allowed}
.pp-arx-mini.green{background:#16a34a}
.pp-arx-mini.red{background:#e5484d}
.pp-arx-mini.purple{background:#7c3aed}
.pp-arx-mini.ghost{background:#eef2f9;color:#3f4a5c}

/* ---------- 科研工具页签 ---------- */
.pp-tools{padding:12px 14px 36px}
.pp-tools-subtabs{display:flex;gap:6px;flex-wrap:wrap;margin-bottom:12px}
.pp-tools-subtab{padding:5px 10px;border-radius:8px;border:1px solid ${C.border};background:#ffffff;color:${C.sub};font-size:12px;cursor:pointer;white-space:nowrap}
.pp-tools-subtab:hover{color:${C.text};border-color:#c8d3e6}
.pp-tools-subtab.on{background:${C.accentSoft};color:#2f54eb;border-color:#bccbff;font-weight:600}
.pp-tools-sec{display:flex;flex-direction:column;gap:10px}
.pp-tools-desc{font-size:12.5px;color:${C.sub};line-height:1.7}
.pp-tools-docs{color:#2f54eb;margin-left:4px;word-break:break-all}
.pp-tools-dim{color:${C.dim};margin-left:4px}
.pp-tools-row{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.pp-tools-input{flex:1;min-width:170px;padding:7px 10px;border-radius:8px;border:1px solid #dfe6f3;background:#ffffff;color:${C.text};font-size:12.5px;outline:none}
.pp-tools-input:focus{border-color:${C.accent}}
.pp-tools-file{display:flex;flex-direction:column;gap:4px;font-size:12px;color:${C.sub}}
.pp-tools-file input[type=file]{font-size:12px;color:${C.sub};max-width:100%}
.pp-tools-fname{font-size:11.5px;color:${C.dim};word-break:break-all}
.pp-tools-hint{font-size:11.5px;color:${C.amber}}
.pp-tools-err{font-size:12px;color:#dc2626;background:#fef2f2;border:1px solid #fecaca;border-radius:8px;padding:8px 10px;line-height:1.6;word-break:break-word}
.pp-tools-result{background:#fafbfe;border:1px solid ${C.border};border-radius:12px;padding:12px;font-size:13px;line-height:1.75;word-break:break-word}

/* ---------- 动效 ---------- */
.pp-typing{display:inline-flex;gap:4px;align-items:center;padding:4px 0}
.pp-typing i{width:6px;height:6px;border-radius:50%;background:#a7b0c0;display:inline-block;animation:pp-bounce 1.2s infinite ease-in-out}
.pp-typing i:nth-child(2){animation-delay:.15s}
.pp-typing i:nth-child(3){animation-delay:.3s}
@keyframes pp-bounce{0%,80%,100%{transform:scale(.6);opacity:.5}40%{transform:scale(1);opacity:1}}
.pp-spin{display:inline-block;width:12px;height:12px;border:2px solid #d5dce8;border-top-color:${C.accent};border-radius:50%;animation:pp-rot .8s linear infinite;vertical-align:-2px}
@keyframes pp-rot{to{transform:rotate(360deg)}}

/* ---------- 细粒度解析卡片（元信息 + 结构化元素） ---------- */
.pp-parse{flex-shrink:0;margin:6px 14px 0;border:1px solid #e3e9f5;border-radius:10px;background:#fafbff;font-size:12.5px;color:#33415c}
.pp-parse-sum{display:flex;align-items:center;gap:8px;padding:6px 10px;cursor:pointer;list-style:none;white-space:nowrap;overflow:hidden}
.pp-parse-sum::-webkit-details-marker{display:none}
.pp-parse-sum::before{content:"▸";color:#8a93a3;flex-shrink:0}
.pp-parse[open] .pp-parse-sum::before{content:"▾"}
.pp-parse-sum b{color:#1f2a44;flex-shrink:0}
.pp-parse-title{font-weight:600;overflow:hidden;text-overflow:ellipsis;max-width:46%}
.pp-parse-chips{display:inline-flex;gap:5px;margin-left:auto;flex-wrap:nowrap;overflow:hidden}
.pp-parse-chips i{font-style:normal;background:#eef3ff;color:#4d6bfe;border-radius:999px;padding:1px 7px;font-size:11.5px;flex-shrink:0}
.pp-parse-body{padding:8px 12px 10px;border-top:1px dashed #e3e9f5;display:flex;flex-direction:column;gap:3px;line-height:1.6;max-height:460px;overflow-y:auto}
.pp-parse-body b{color:#1f2a44}
.pp-parse-dim{color:#8a93a3;display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.pp-parse-sec{margin-top:3px;padding-top:5px;border-top:1px dashed #e9eef8;color:#44506a}
.pp-parse-tb{margin-top:4px;background:#fff;border:1px solid #e8edf7;border-radius:8px;padding:5px 8px}
.pp-parse-tag{display:inline-block;background:#eef3ff;color:#3558d6;border-radius:6px;padding:1px 6px;margin:2px 4px 2px 0;font-size:11.5px}
.pp-parse-tr{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:11.5px;color:#4a5568;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.pp-parse-caps{margin-top:4px;display:flex;flex-wrap:wrap;gap:4px;max-height:150px;overflow-y:auto}
.pp-parse-toc{margin:4px 0 2px;max-height:180px;overflow-y:auto;border:1px solid #e8edf7;border-radius:8px;background:#fff;padding:3px}
.pp-parse-toc-item{display:flex;align-items:baseline;gap:6px;width:100%;text-align:left;background:transparent;border:none;cursor:pointer;font-size:11.8px;line-height:1.75;color:#33415c;padding:1px 6px;border-radius:4px}
.pp-parse-toc-item:hover{background:#eef3ff;color:#2f54eb}
.pp-parse-toc-lv{flex-shrink:0;font-size:10px;color:#8a93a3;font-family:ui-monospace,Menlo,Consolas,monospace}
.pp-parse-toc-title{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.pp-parse-toc-pg{flex-shrink:0;color:#8a93a3;font-size:10.8px}
.pp-parse-tag-btn{border:none;cursor:pointer;font-family:inherit}
.pp-parse-tag-btn:hover{background:#dbe6ff;text-decoration:underline}
.pp-parse-tbwrap{overflow-x:auto;margin-top:4px}
.pp-parse-table{border-collapse:collapse;font-size:11.2px;color:#3f4a5c;min-width:60%}
.pp-parse-table td{border:1px solid #e3e9f5;padding:2px 6px;vertical-align:top;max-width:220px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;background:#fff}
.pp-parse-table th{border:1px solid #e3e9f5;padding:2px 6px;text-align:left;background:#f3f6fc;color:#2b3a55;font-weight:600;white-space:nowrap}
.pp-parse-err{color:#dc2626}
.pp-parse-sub{margin-top:3px}
.pp-parse-sub>summary{cursor:pointer;color:#3558d6;font-weight:600}
.pp-parse-refs{margin:4px 0 0;padding-left:20px;max-height:110px;overflow-y:auto;font-size:11.8px;color:#4a5568;line-height:1.65}
.pp-parse-refs li{margin-bottom:2px}
.pp-parse-refs-full{max-height:260px;overflow-y:auto}
.pp-parse-refs-full li{padding:2px 0;border-bottom:1px dashed #eef2fa}
.pp-parse-ref-n{color:#3558d6;font-weight:600}
.pp-parse-ref-pg{color:#8a93a3;font-size:11px;margin-left:4px}
.pp-parse-figs{display:flex;gap:8px;overflow-x:auto;padding:4px 0 2px}
.pp-parse-fig{flex:0 0 150px;margin:0;background:#fff;border:1px solid #e8edf7;border-radius:8px;padding:4px;display:flex;flex-direction:column;gap:3px}
.pp-parse-fig img{width:100%;max-height:150px;object-fit:contain;background:#f7f9fc;border-radius:5px;cursor:zoom-in}
.pp-parse-fig figcaption{font-size:10.8px;color:#5b667a;line-height:1.35;max-height:44px;overflow:hidden}
.pp-parse-cropfig{flex:0 0 230px;width:230px}
.pp-parse-cropfig img{max-height:230px}
.pp-parse-fmimg{max-width:280px;max-height:92px;object-fit:contain;background:#f7f9fc;border:1px solid #e8edf7;border-radius:5px;cursor:zoom-in}
.pp-lightbox{position:fixed;inset:0;z-index:2000;background:rgba(15,23,42,.62);display:flex;align-items:center;justify-content:center;padding:20px}
.pp-lightbox-in{background:#fff;border-radius:12px;padding:10px;display:flex;flex-direction:column;gap:8px;max-width:94vw;max-height:94vh;box-shadow:0 20px 60px rgba(15,23,42,.35)}
.pp-lightbox-img{display:block;max-width:calc(94vw - 20px);max-height:calc(94vh - 66px);object-fit:contain;border-radius:6px;background:#f7f9fc}
.pp-lightbox-bar{display:flex;align-items:center;gap:8px;font-size:12px;color:#3a4356}
.pp-lightbox-label{flex:1;min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.pp-parse-fm{display:flex;align-items:center;gap:6px;padding:3px 0;border-bottom:1px dashed #eef2fa;overflow-x:auto}
.pp-parse-fm:last-child{border-bottom:none}
.pp-tex{font-size:12.5px}
.pp-tex-raw{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:11.5px;color:#3f4a5c;white-space:pre-wrap}
.pp-link-btn{background:transparent;border:none;padding:0;margin-right:3px;color:#2f54eb;font-size:10.8px;font-weight:600;cursor:pointer;text-decoration:underline}

/* ---------- 跨对话记忆 M1：同意卡 + 记忆角标 ---------- */
.pp-memcard{margin:2px 0 14px;padding:12px 14px;border:1px solid #dbe4fb;background:#f6f9ff;border-radius:12px;display:flex;flex-direction:column;gap:8px}
.pp-memcard-head{font-weight:600;color:#1f2a44;font-size:13.5px}
.pp-memcard-sub{font-size:12px;color:${C.sub};line-height:1.5}
.pp-memcard-item{display:flex;align-items:center;gap:8px;padding:6px 8px;background:#fff;border:1px solid ${C.border};border-radius:8px;font-size:12.5px;cursor:pointer}
.pp-memcard-item input{accent-color:${C.accent};flex-shrink:0}
.pp-memcard-title{font-weight:600;color:#1f2a44;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:42%}
.pp-memcard-dim{color:${C.sub};overflow:hidden;text-overflow:ellipsis;white-space:nowrap;flex:1;min-width:0}
.pp-memcard-actions{display:flex;gap:8px;flex-wrap:wrap}
.pp-membtn{padding:6px 12px;border-radius:8px;border:1px solid #dfe6f3;background:#fff;color:#33415c;font-size:12.5px;cursor:pointer}
.pp-membtn:hover{border-color:${C.accent};color:#2f54eb}
.pp-membtn.primary{background:${C.accent};border-color:${C.accent};color:#fff}
.pp-membtn.primary:hover{background:#3b5bf0;color:#fff}
.pp-membtn.primary:disabled{opacity:.5;cursor:not-allowed}
.pp-membar{margin:0 0 10px;padding:6px 10px;border:1px solid #dbe4fb;background:#f6f9ff;border-radius:8px;font-size:12px;color:#3558d6}
.pp-membar summary{cursor:pointer;font-size:11.5px;color:#2f54eb;outline:none}
.pp-membar pre{margin:4px 0 0;white-space:pre-wrap;word-break:break-word;font-size:11.5px;color:#44506a;font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}

@media (max-width:980px){
  .pp-side{position:absolute;z-index:30;height:100%}
  .pp-canvas{position:absolute;right:0;top:0;bottom:0;z-index:25;width:100%;max-width:none;min-width:0}
  .pp-thread{padding:18px 14px 170px}
  .pp-hero{padding-top:7vh}
  .pp-cards{grid-template-columns:1fr}
  .pp-reader{grid-template-columns:1fr}
  .pp-col + .pp-col{border-left:none;border-top:1px solid ${C.border}}
  /* 窄屏恢复整页共享滚动，避免双栏固定高度挤压 */
  .pp-canvas-body.read-mode{overflow-y:auto;display:block}
  .pp-canvas-body.read-mode .pp-reader{overflow:visible}
  .pp-canvas-body.read-mode .pp-col{overflow:visible}
}
`;
