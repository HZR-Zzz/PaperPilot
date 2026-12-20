/* PaperPilot 新版界面：设计变量 + 全局样式（以字符串注入，避免改 tailwind / globals.css） */

export const C = {
  bg: "#0b0f19",
  side: "#0d1322",
  panel: "#101827",
  hover: "#16213a",
  border: "#1f2a3d",
  text: "#e5e7eb",
  sub: "#94a3b8",
  dim: "#64748b",
  accent: "#4f8cff",
  accentSoft: "rgba(79,140,255,0.14)",
  green: "#34d399",
  amber: "#fbbf24",
  red: "#f87171",
};

export const CSS = `
.pp-shell *{box-sizing:border-box}
.pp-shell{display:flex;height:100vh;width:100%;background:${C.bg};color:${C.text};overflow:hidden;
  font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif;font-size:14px}
.pp-shell ::-webkit-scrollbar{width:8px;height:8px}
.pp-shell ::-webkit-scrollbar-thumb{background:#243049;border-radius:8px}
.pp-shell ::-webkit-scrollbar-track{background:transparent}

/* ---------- 左侧栏 ---------- */
.pp-side{width:264px;flex-shrink:0;display:flex;flex-direction:column;background:${C.side};border-right:1px solid ${C.border};transition:width .15s ease}
.pp-side.collapsed{width:56px;align-items:center;padding:10px 0;gap:10px}
.pp-brand{display:flex;align-items:center;gap:8px;padding:14px 14px 10px}
.pp-logo{width:26px;height:26px;border-radius:8px;background:linear-gradient(135deg,#4f8cff,#8b5cf6);display:flex;align-items:center;justify-content:center;font-weight:800;font-size:13px;color:#fff;flex-shrink:0}
.pp-brand-name{font-weight:700;font-size:15px;letter-spacing:.2px;flex:1}
.pp-icon-btn{width:28px;height:28px;border-radius:8px;border:none;background:transparent;color:${C.sub};cursor:pointer;font-size:15px;display:inline-flex;align-items:center;justify-content:center}
.pp-icon-btn:hover{background:${C.hover};color:${C.text}}
.pp-new-btn{margin:4px 12px 10px;padding:9px 12px;border-radius:10px;border:1px solid #2a3a57;background:linear-gradient(180deg,#1b2942,#141d31);color:#dbeafe;font-size:13px;font-weight:600;cursor:pointer;display:flex;align-items:center;gap:6px;justify-content:center}
.pp-new-btn:hover{border-color:${C.accent}}
.pp-side-scroll{flex:1;overflow-y:auto;padding:0 8px 8px}
.pp-section{font-size:11px;color:${C.dim};padding:10px 8px 5px;letter-spacing:.5px;display:flex;justify-content:space-between;align-items:center}
.pp-conv{padding:7px 9px;border-radius:8px;color:${C.sub};font-size:13px;cursor:pointer;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;margin-bottom:2px}
.pp-conv:hover{background:${C.hover};color:${C.text}}
.pp-conv.active{background:${C.accentSoft};color:#cfe0ff}
.pp-doc{display:flex;align-items:center;gap:6px;padding:6px 6px 6px 4px;border-radius:8px;font-size:12.5px}
.pp-doc:hover{background:${C.hover}}
.pp-doc.active{background:${C.accentSoft}}
.pp-doc input[type=checkbox]{accent-color:${C.accent};cursor:pointer;flex-shrink:0;margin:0}
.pp-doc-name{flex:1;min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;color:${C.sub};cursor:pointer}
.pp-doc.active .pp-doc-name{color:#dbeafe}
.pp-doc-del{opacity:0;background:transparent;border:none;color:${C.dim};cursor:pointer;font-size:13px;padding:0 3px}
.pp-doc:hover .pp-doc-del{opacity:1}
.pp-doc-del:hover{color:${C.red}}
.pp-side-foot{padding:8px 10px;border-top:1px solid ${C.border}}
.pp-upload-label{display:flex;align-items:center;justify-content:center;gap:6px;padding:8px 10px;border-radius:10px;border:1px dashed #33456b;color:${C.sub};font-size:12.5px;cursor:pointer}
.pp-upload-label:hover{border-color:${C.accent};color:#dbeafe}
.pp-upload-label input{display:none}

/* ---------- 主区 ---------- */
.pp-main{flex:1;min-width:0;display:flex;flex-direction:column;position:relative;background:radial-gradient(1200px 500px at 50% -10%,rgba(79,140,255,.08),transparent 60%),${C.bg}}
.pp-topbar{height:48px;flex-shrink:0;display:flex;align-items:center;gap:8px;padding:0 14px;border-bottom:1px solid ${C.border};background:rgba(11,15,25,.7);backdrop-filter:blur(6px)}
.pp-topbar-title{flex:1;min-width:0;font-size:13px;color:${C.sub};white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.pp-topbar-btn{padding:5px 10px;border-radius:8px;border:1px solid ${C.border};background:transparent;color:${C.sub};font-size:12px;cursor:pointer;white-space:nowrap}
.pp-topbar-btn:hover{color:${C.text};border-color:#33456b}
.pp-topbar-btn.on{background:${C.accentSoft};color:#cfe0ff;border-color:#2f4f86}

.pp-chat{flex:1;overflow-y:auto;position:relative}
.pp-thread{max-width:780px;margin:0 auto;padding:26px 22px 168px}
.pp-user-bubble{background:#2563eb;color:#fff;border-radius:16px 16px 4px 16px;padding:9px 14px;max-width:80%;margin-left:auto;margin-bottom:18px;white-space:pre-wrap;word-break:break-word;line-height:1.6;width:fit-content}
.pp-assistant{margin-bottom:24px}
.pp-assistant-head{display:flex;align-items:center;gap:8px;margin-bottom:8px;color:${C.sub};font-size:12.5px}
.pp-avatar{width:22px;height:22px;border-radius:7px;background:linear-gradient(135deg,#4f8cff,#8b5cf6);display:inline-flex;align-items:center;justify-content:center;color:#fff;font-size:11px;font-weight:800}

/* ---------- 空状态 ---------- */
.pp-hero{max-width:780px;margin:0 auto;padding:11vh 22px 0;text-align:center}
.pp-hero h1{font-size:30px;margin:0 0 8px;font-weight:700;letter-spacing:.3px;background:linear-gradient(90deg,#dbeafe,#93c5fd 45%,#c4b5fd);-webkit-background-clip:text;background-clip:text;color:transparent}
.pp-hero p{margin:0;color:${C.sub};font-size:14px}
.pp-cards{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px;margin-top:30px;text-align:left}
.pp-card{border:1px solid ${C.border};background:rgba(16,24,39,.75);border-radius:14px;padding:14px 14px 13px;cursor:pointer;transition:border-color .15s,transform .15s}
.pp-card:hover{border-color:#3b5a92;transform:translateY(-1px)}
.pp-card b{display:block;font-size:13.5px;margin-bottom:5px;color:#e2e8f0;font-weight:600}
.pp-card span{font-size:12px;color:${C.dim};line-height:1.55}
.pp-kbd{display:inline-block;margin-top:22px;color:${C.dim};font-size:12px}
.pp-kbd kbd{background:#141d31;border:1px solid ${C.border};border-radius:5px;padding:1px 6px;font-family:inherit;font-size:11px}

/* ---------- 输入区 ---------- */
.pp-composer-wrap{position:absolute;left:0;right:0;bottom:0;padding:34px 18px 18px;background:linear-gradient(180deg,rgba(11,15,25,0),rgba(11,15,25,.92) 38%,${C.bg})}
.pp-composer{max-width:780px;margin:0 auto;border:1px solid #263553;background:#111a2c;border-radius:16px;padding:10px 10px 8px 14px;box-shadow:0 10px 30px rgba(0,0,0,.35)}
.pp-composer:focus-within{border-color:#3b66b0}
.pp-attach-row{display:flex;flex-wrap:wrap;gap:6px;margin-bottom:6px}
.pp-chip{display:inline-flex;align-items:center;gap:5px;max-width:220px;padding:2px 8px;border-radius:999px;background:${C.accentSoft};border:1px solid #2f4f86;color:#bcd5ff;font-size:11.5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.pp-chip button{background:transparent;border:none;color:#8fb4ef;cursor:pointer;padding:0;font-size:12px}
.pp-input-row{display:flex;align-items:flex-end;gap:8px}
.pp-input{flex:1;background:transparent;border:none;outline:none;resize:none;color:${C.text};font-size:15px;line-height:1.55;max-height:150px;font-family:inherit;padding:4px 0}
.pp-input::placeholder{color:${C.dim}}
.pp-send{width:36px;height:36px;border-radius:10px;border:none;flex-shrink:0;cursor:pointer;font-size:15px;display:inline-flex;align-items:center;justify-content:center;background:${C.accent};color:#fff}
.pp-send:disabled{background:#1e2a42;color:${C.dim};cursor:not-allowed}
.pp-send.stop{background:#3a1f2a;color:#fca5a5}
.pp-composer-hint{display:flex;justify-content:space-between;margin-top:4px;color:${C.dim};font-size:11px}
.pp-drop{position:absolute;inset:0;background:rgba(11,17,32,.82);border:2px dashed ${C.accent};display:flex;align-items:center;justify-content:center;font-size:16px;color:#cfe0ff;z-index:9;pointer-events:none}

/* ---------- Markdown 正文 ---------- */
.pp-md{line-height:1.78;font-size:14.5px;color:#e2e8f0;word-break:break-word}
.pp-md p{margin:0 0 10px}
.pp-md h1,.pp-md h2,.pp-md h3,.pp-md h4{margin:18px 0 8px;color:#f1f5f9;line-height:1.4}
.pp-md h1{font-size:20px}.pp-md h2{font-size:18px}.pp-md h3{font-size:16px}.pp-md h4{font-size:14.5px}
.pp-md ul,.pp-md ol{margin:0 0 10px;padding-left:22px}
.pp-md li{margin:3px 0}
.pp-md code{background:#16213a;border:1px solid #24324a;border-radius:5px;padding:1px 5px;font-size:12.5px;font-family:ui-monospace,SFMono-Regular,Consolas,monospace}
.pp-md pre{background:#0a0f1a;border:1px solid ${C.border};border-radius:10px;padding:12px;overflow-x:auto;margin:0 0 12px}
.pp-md pre code{background:transparent;border:none;padding:0;font-size:12.5px;line-height:1.6}
.pp-md table{border-collapse:collapse;width:100%;margin:6px 0 14px;font-size:13px;display:block;overflow-x:auto}
.pp-md th,.pp-md td{border:1px solid #24324a;padding:6px 9px;text-align:left;vertical-align:top}
.pp-md th{background:#16213a;color:#cbd5e1;white-space:nowrap}
.pp-md blockquote{border-left:3px solid ${C.accent};margin:0 0 10px;padding:2px 12px;color:${C.sub}}
.pp-md a{color:#7fb0ff}
.pp-md hr{border:none;border-top:1px solid ${C.border};margin:14px 0}
.pp-cite{display:inline-flex;align-items:center;background:rgba(79,140,255,.16);color:#8ab4ff;border:1px solid rgba(79,140,255,.38);border-radius:6px;padding:0 5px;font-size:12px;line-height:1.55;cursor:pointer;margin:0 2px;font-family:inherit;vertical-align:baseline}
.pp-cite:hover{background:rgba(79,140,255,.3);color:#fff}

/* ---------- 右侧 Canvas ---------- */
.pp-canvas{width:46%;max-width:860px;min-width:380px;flex-shrink:0;display:flex;flex-direction:column;background:${C.side};border-left:1px solid ${C.border};animation:pp-slide .16s ease}
@keyframes pp-slide{from{opacity:.4;transform:translateX(12px)}to{opacity:1;transform:none}}
.pp-canvas-head{height:48px;flex-shrink:0;display:flex;align-items:center;gap:4px;padding:0 10px;border-bottom:1px solid ${C.border}}
.pp-tab{padding:5px 11px;border-radius:8px;border:none;background:transparent;color:${C.sub};font-size:12.5px;cursor:pointer;white-space:nowrap}
.pp-tab:hover{color:${C.text}}
.pp-tab.on{background:${C.accentSoft};color:#cfe0ff}
.pp-canvas-body{flex:1;overflow-y:auto;min-height:0}
.pp-reader-bar{display:flex;align-items:center;gap:8px;padding:10px 14px;border-bottom:1px solid ${C.border};position:sticky;top:0;background:${C.side};z-index:2}
.pp-reader-bar .sp{flex:1}
.pp-mini-btn{padding:4px 10px;border-radius:8px;border:1px solid #2c3d5e;background:#141d31;color:#cbd5e1;font-size:12px;cursor:pointer}
.pp-mini-btn:hover{border-color:${C.accent}}
.pp-mini-btn:disabled{opacity:.45;cursor:not-allowed}
.pp-mini-btn.primary{background:#1d3a6b;border-color:#2f5596;color:#dbeafe}
.pp-reader{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:0;min-height:0}
.pp-col{padding:14px 14px 40px;min-width:0}
.pp-col + .pp-col{border-left:1px solid ${C.border}}
.pp-col-title{font-size:11px;color:${C.dim};letter-spacing:.5px;margin-bottom:8px;display:flex;justify-content:space-between;align-items:center}
.pp-paper{white-space:pre-wrap;word-break:break-word;font-size:12.8px;line-height:1.75;color:#cbd5e1}
.pp-paper.zh{color:#e2e8f0}
.pp-paper.pp-flash{animation:pp-flash 2.8s ease-out;border-radius:8px}
@keyframes pp-flash{0%,22%{background:rgba(250,204,21,.24);box-shadow:inset 3px 0 0 #facc15}60%{background:rgba(250,204,21,.10);box-shadow:inset 3px 0 0 rgba(250,204,21,.5)}100%{background:transparent;box-shadow:inset 3px 0 0 transparent}}
.pp-cite-ref{color:#60a5fa;cursor:pointer;font-weight:700;background:rgba(59,130,246,.12);border-radius:4px;padding:0 2px;transition:background .25s,color .25s,box-shadow .25s,padding .25s}
.pp-cite-ref:hover{background:rgba(59,130,246,.3);color:#dbeafe}
.pp-cite-ref.pp-ref-hl{background:#2563eb;color:#fff;border-left:4px solid #60a5fa;padding-left:4px;box-shadow:0 0 0 4px rgba(96,165,250,.28)}
.pp-selpop{position:fixed;z-index:300;width:360px;max-width:calc(100vw - 24px);max-height:calc(100vh - 16px);overflow-y:auto;background:#101a2e;border:1px solid #3b82f6;border-radius:12px;padding:10px;box-shadow:0 14px 44px rgba(0,0,0,.65);display:flex;flex-direction:column;gap:8px}
.pp-selpop-btns{display:flex;gap:6px;align-items:center;border-bottom:1px solid #23324d;padding-bottom:8px}
.pp-selpop-btn{flex:1;min-width:0;padding:5px 6px;border:none;border-radius:7px;color:#fff;font-size:12px;font-weight:600;cursor:pointer;white-space:nowrap;transition:filter .15s}
.pp-selpop-btn:hover:not(:disabled){filter:brightness(1.15)}
.pp-selpop-btn:disabled{opacity:.5;cursor:not-allowed}
.pp-selpop-btn.translate{background:#2563eb}
.pp-selpop-btn.rewrite{background:#7c3aed}
.pp-selpop-btn.en{background:#d97706}
.pp-selpop-btn.close{flex:0 0 auto;background:#dc2626;padding:5px 9px}
.pp-selpop-src{font-size:12px;color:#94a3b8;font-style:italic;line-height:1.5;max-height:48px;overflow:hidden;text-overflow:ellipsis}
.pp-selpop-out{font-size:12.5px;color:#dbeafe;line-height:1.65;max-height:200px;overflow-y:auto;white-space:pre-wrap;border-top:1px solid #23324d;padding-top:8px}
.pp-selpop-out.err{color:#fca5a5}
.pp-jump-tag{font-size:11.5px;color:#fde68a;background:rgba(250,204,21,.13);border:1px solid rgba(250,204,21,.42);border-radius:999px;padding:1px 9px;white-space:nowrap;animation:pp-tag-fade 3.1s ease forwards}
@keyframes pp-tag-fade{0%,72%{opacity:1}100%{opacity:0}}
.pp-placeholder{color:${C.dim};font-size:12.5px;line-height:1.7;padding:16px 0}
.pp-graph-wrap{height:100%;min-height:380px;display:flex;flex-direction:column}
.pp-graph-box{flex:1;min-height:360px}
.pp-fw{padding:14px 16px 40px}
.pp-fw h4{font-size:12px;color:${C.dim};margin:16px 0 6px;letter-spacing:.4px;font-weight:500}
.pp-ref-list{margin:0;padding-left:18px;color:${C.sub};font-size:12.5px;line-height:1.7}
.pp-mermaid{background:#0a0f1a;border:1px solid ${C.border};border-radius:10px;padding:10px;overflow-x:auto}
.pp-codeblock{background:#0a0f1a;border:1px solid ${C.border};border-radius:10px;padding:10px;font-size:11.5px;color:#94a3b8;overflow-x:auto;white-space:pre;font-family:ui-monospace,Consolas,monospace}
.pp-hint{color:${C.dim};font-size:12.5px;line-height:1.7;padding:22px 18px;text-align:center}
.pp-chart{padding:14px}
.pp-chart-bar{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.pp-chart-label{font-size:12px;color:${C.sub};white-space:nowrap}
.pp-chart-select{background:#141d31;border:1px solid #2c3d5e;border-radius:8px;color:#cbd5e1;font-size:12px;padding:4px 8px;outline:none}
.pp-chart-upload{cursor:pointer}
.pp-chart-upload.disabled{opacity:.5;cursor:not-allowed}
.pp-chart-file{font-size:11.5px;color:${C.dim};margin-top:8px;word-break:break-all}
.pp-chart-err{font-size:12px;color:#fca5a5;background:rgba(248,113,113,.08);border:1px solid rgba(248,113,113,.3);border-radius:8px;padding:8px 10px;margin-top:10px}
.pp-chart-card{margin-top:12px;background:rgba(16,24,39,.75);border:1px solid ${C.border};border-radius:12px;padding:12px}
.pp-chart-meta{font-size:12px;color:#93c5fd;font-weight:600;margin-bottom:8px}
.pp-chart-img{display:block;width:100%;max-width:100%;border-radius:8px;border:1px solid ${C.border};background:#fff;margin-bottom:8px}
.pp-chart-caption{font-size:12.5px;color:#cbd5e1;line-height:1.7;white-space:pre-wrap;padding-top:6px;border-top:1px solid ${C.border}}

/* ---------- arXiv 追踪弹层 ---------- */
.pp-arx-mask{position:fixed;inset:0;z-index:80;background:rgba(3,6,14,.66);backdrop-filter:blur(3px);display:flex;align-items:center;justify-content:center;padding:24px}
.pp-arx-panel{width:min(760px,100%);max-height:86vh;display:flex;flex-direction:column;background:${C.panel};border:1px solid ${C.border};border-radius:16px;box-shadow:0 24px 70px rgba(0,0,0,.5);overflow:hidden}
.pp-arx-head{display:flex;align-items:center;justify-content:space-between;padding:12px 14px;border-bottom:1px solid ${C.border};font-size:14px}
.pp-arx-form{display:flex;gap:8px;padding:12px 14px 8px;flex-wrap:wrap}
.pp-arx-input{flex:2;min-width:180px;padding:8px 10px;border-radius:9px;border:1px solid ${C.border};background:#0b1220;color:${C.text};font-size:12.5px;outline:none}
.pp-arx-input:focus{border-color:${C.accent}}
.pp-arx-select{flex:1;min-width:104px;padding:8px 8px;border-radius:9px;border:1px solid ${C.border};background:#0b1220;color:${C.text};font-size:12px;outline:none;cursor:pointer}
.pp-arx-btn{padding:8px 14px;border-radius:9px;border:1px solid ${C.border};background:#16213a;color:${C.text};font-size:12.5px;font-weight:600;cursor:pointer;white-space:nowrap}
.pp-arx-btn.primary{background:#2563eb;border-color:#2563eb;color:#fff}
.pp-arx-btn:hover{filter:brightness(1.08)}
.pp-arx-btn:disabled{opacity:.55;cursor:not-allowed}
.pp-arx-status{padding:0 16px 8px;font-size:12px;color:${C.green};line-height:1.5;word-break:break-word}
.pp-arx-status.warn{color:${C.amber}}
.pp-arx-list{flex:1;overflow-y:auto;padding:2px 14px 14px}
.pp-arx-item{padding:12px 2px;border-bottom:1px dashed ${C.border}}
.pp-arx-title{font-size:13.5px;font-weight:700;color:#93c5fd;text-decoration:none;line-height:1.45;display:block;word-break:break-word}
.pp-arx-title:hover{text-decoration:underline}
.pp-arx-meta{font-size:11.5px;color:${C.sub};margin-top:4px;line-height:1.5}
.pp-arx-tags{display:flex;gap:6px;flex-wrap:wrap;margin-top:6px}
.pp-arx-tag{font-size:10.5px;padding:1px 7px;border-radius:4px;border:1px solid ${C.border};color:${C.dim}}
.pp-arx-tag.g{background:rgba(52,211,153,.16);color:${C.green};border-color:transparent}
.pp-arx-tag.b{background:rgba(79,140,255,.2);color:#dbeafe;border-color:transparent}
.pp-arx-tag.a{background:rgba(251,191,36,.15);color:${C.amber};border-color:transparent}
.pp-arx-reason{font-size:12px;color:#cbd5e1;margin-top:6px;line-height:1.6;font-style:italic}
.pp-arx-summary{font-size:12px;color:${C.dim};margin-top:5px;line-height:1.6;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.pp-arx-actions{display:flex;gap:6px;flex-wrap:wrap;margin-top:8px}
.pp-arx-mini{font-size:11.5px;padding:3px 9px;border-radius:6px;border:none;cursor:pointer;color:#fff;text-decoration:none;display:inline-flex;align-items:center;gap:3px}
.pp-arx-mini:disabled{opacity:.5;cursor:not-allowed}
.pp-arx-mini.green{background:#059669}
.pp-arx-mini.red{background:#dc2626}
.pp-arx-mini.purple{background:#7c3aed}
.pp-arx-mini.ghost{background:#243049;color:#cbd5e1}

/* ---------- 动效 ---------- */
.pp-typing{display:inline-flex;gap:4px;align-items:center;padding:4px 0}
.pp-typing i{width:6px;height:6px;border-radius:50%;background:#64748b;display:inline-block;animation:pp-bounce 1.2s infinite ease-in-out}
.pp-typing i:nth-child(2){animation-delay:.15s}
.pp-typing i:nth-child(3){animation-delay:.3s}
@keyframes pp-bounce{0%,80%,100%{transform:scale(.6);opacity:.5}40%{transform:scale(1);opacity:1}}
.pp-spin{display:inline-block;width:12px;height:12px;border:2px solid #33456b;border-top-color:${C.accent};border-radius:50%;animation:pp-rot .8s linear infinite;vertical-align:-2px}
@keyframes pp-rot{to{transform:rotate(360deg)}}

@media (max-width:980px){
  .pp-side{position:absolute;z-index:30;height:100%}
  .pp-canvas{position:absolute;right:0;top:0;bottom:0;z-index:25;width:100%;max-width:none;min-width:0}
  .pp-thread{padding:18px 14px 170px}
  .pp-hero{padding-top:7vh}
  .pp-cards{grid-template-columns:1fr}
  .pp-reader{grid-template-columns:1fr}
  .pp-col + .pp-col{border-left:none;border-top:1px solid ${C.border}}
}
`;
