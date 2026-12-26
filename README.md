# PaperPilot - 基于大模型与 Agent 架构的全流程科研助手

> 2026 第九届传智杯全国大学生数智创新与AI应用大赛（国赛）
> 赛道：AI 大模型创新应用挑战赛
> 赛题：智领科研·意图驱动：基于大模型与 Agent 架构的全流程科研助手构建挑战赛

## 📖 项目简介

PaperPilot 是一款面向科研人员打造的全栈式智能科研助手 Agent。项目突破传统文献管理工具与简单对话 Chatbot 的局限，深度融合大语言模型（LLM）的推理能力、Agent 智能路由架构与多文献检索增强生成（RAG）技术，覆盖从多模态文献解析、抗幻觉问答、跨语言溯源，到引用图谱挖掘与学术写作辅助的全流程科研闭环。

### 🔗 在线体验

👉 **演示地址**：[http://134.175.39.94:3000](http://134.175.39.94:3000)

> ⚠️ **公网体验建议**：线上演示服务器为 2 核 4G 轻量配置（2GB Swap）。建议优先使用 `1706.03762v7.pdf`（15 页标准论文）体验 RAG 问答、表格数值、图谱、翻译与论文框架；541 页长文档与扫描件 OCR 的完整能力已在本地完成压测（见下方报告）。如服务器地址变更，以答辩现场公布的地址为准。

![PaperPilot 系统主界面](docs/images/main_ui_1.png)
![PaperPilot 图谱与综述](docs/images/main_ui_2.png)
![PaperPilot Agent 思考链与未来工作问答](docs/images/main_ui_3.png)

## ✨ 核心特性与赛项对应

### 🧠 Agent 架构与智能编排（Agent Core）

- **双轨制 Intent Router（意图路由）**：针对大模型 Function Calling 的随机性，设计“确定性单步路由 + 后端 Tool 动态调度”双轨机制。图表题号、章节概览、文献元信息、中译英、未来工作、多篇综述等题型在 Planner 之前直接短路到专属工具/确定性通道，避免模型自由发挥导致格式崩坏与误拒答。
- **确定性兜底通道**：表格重点行逐格转录、指标题（复杂度/BLEU/参数量/训练成本）先题注定位再重建表格、元信息逐篇档案、数据集列举等均走确定性通道，LLM 只负责组织语言。
- **CoT 思考链可视化**：前端实时渲染 Agent 调用工具的思考过程（Thought → Tool Call → Tool Result），推理过程透明可查。
- **Critic 自检与修订闭环**：回答生成后经确定性 Critic 校验（页码合法性、数值遗漏、表格重点行数值、实体归属、多篇覆盖、主题缺席、重复罗列等），不通过自动打回修订（最多 N 轮），轮次用尽做确定性收尾，保证可交付。

### 模块一：多模态细粒度解析与去重

- **异步分批双引擎 PDF 解析**：基于 PyMuPDF 提取原生文本；扫描件集成 RapidOCR 本地识别，云端 Vision 作为可选兜底。BackgroundTasks + Batching 架构降低 500+ 页长文档解析时的内存峰值与前端阻塞。
- **结构抽取与自检门禁**：抽取标题树、表格网格（含跨页/无网格表裁剪）、公式、图表题注、参考文献条目；`backend/struct_audit.py` 作为结构抽取自检门禁（章节数、附录起始页、参考文献条数、表格/公式/题注数量），未通过即拦截。
- **双栏参考文献修复**：针对双栏排版按文本块中心 x 分栏读取（先左栏后右栏），解决按 y 排序导致左右栏文字交错、参考文献条数塌缩的问题（541 页书籍稳定抽取 1384 条参考文献）。
- **确定性算分与智能归因去重**：`difflib` 计算可复现的物理相似度，再由大模型做语义归因（如 BLEU 从 41.0 提升至 41.8 的微观差异），生成修订版预警。
- **智能目录过滤**：基于排版特征（点号密度等）自动识别并过滤目录页，避免目录高频词干扰向量检索。

### 模块二：抗幻觉 RAG 与精准溯源

- **Hybrid RAG（混合检索）**：Dense 向量语义检索 + Sparse 动态正则实体硬匹配，覆盖长文档中微观参数（如 β1、0.98）的召回盲区。
- **物理级溯源与流式护栏**：切块强制注入物理页码，Prompt 最高指令约束回答附 `[Page X]`；后端做页码归一化、归页对齐、非法/孤立引用清理（`[7]` 等），拒答时自动阻断页码生成。
- **表格数值确定性校验**：按问题定位被点名的模型行（未点名取最后 2 行），逐格转录为权威数值；复杂度表达式按原表比对（如 `O(n²·d)`）；Critic 检测漏值，必要时自动附原文重建表。
- **低相关拒答**：问题主题在参考内容与所引页原文均不出现时，只回答“未在文献中找到相关数据。”，不带页码、不引入常识。

### 模块三：双向联动阅读与翻译

- **双栏帧级联动**：`requestAnimationFrame` + 防抖锁实现中英双栏按进度比例同步滚动，可一键开关。
- **整篇翻译与导出**：`/translate_stream` 支持整篇翻译（`all=true`，15 页论文约 86 秒、0 错误），前端显示逐页进度；支持一键导出**中英对照 MD / HTML**（HTML 左右双栏）。
- **物理级防幻觉翻译**：翻译前清洗机制保留英文标题/公式/代码，斩断参考文献、图注被误翻；按 `(doc, page)` 落盘缓存，重复查看不再耗 token。
- **精准溯源跳转**：正文 `[12]` 等引用与文末 References 双向跳转，平滑滚动至屏幕中心并 3 秒高亮，模拟 IDE “跳转到定义”。
- **划词三连击**：选中文字弹出悬浮窗（边缘自动翻转防遮挡），支持划词翻译、学术重写、中译英。

### 模块四：arXiv 智能追踪、引用含金量与推荐

- **关键词检索与推荐**：接入 arXiv API 检索最新论文，结合本地库计算相关性，优先推荐附带 GitHub 开源代码的论文并生成推荐理由；内置离线 mock 兜底库保障断网可用；支持一键下载入库。
- **引用含金量评分（`/ref_quality`）**：扫描正文引用上下文，按“实质引用 / 弱引用 / 应付式引用 / 正文未引用”分类评分，兼容 `[n]` 数字制与作者-年份制；输出每条参考文献的分数、等级、正文引用次数、上下文与剔除理由（v7 保留 34/40，541 页书籍保留 766/1384）。
- **参考文献下钻（`/ref_drill`）**：按含金量取前 K 条，自动推测标题并回查 arXiv，展示本地相关性与推荐理由。
- **定期追踪（`/arxiv_track`）**：后台按可配置间隔自动刷新 cs.CL 最新论文，标记 NEW、按 GitHub 优先 + 相关性排序，前端展示上次刷新时间与本次新增。
- **点赞 / 点踩互动**：arXiv 结果支持点赞、点踩并本地持久化，为个性化推荐提供反馈信号。

### 模块五：引用图谱挖掘与综述生成

- **跨文献引用图谱**：基于 `structure.reference_entries` 原文与规范化标题跨文献合并建图（NetworkX），计算 PageRank、入度、被库内引用次数；共同引用必保留，其余均匀抽样控规模。两篇文献实测：**95 节点 / 101 边 / 7 篇基石论文 / 1 条已选文献互引 / 1424 条参考文献**。
- **基石论文识别**：入度 ≥ 2、被库内多篇引用或 PageRank 显著高于均值者判定为基石（Layer normalization、GRU 评估、ResNet、LSTM、NMT rare words、Dropout、Inception）。单篇文献时按定义不产生基石（设计如此）。
- **全局唯一结论**：图谱工具输出统一 `report`（概览行、已选文献互引、基石列表），避免模型按文献重复罗列；前端 ECharts 展示节点大小=PageRank、黄色=基石、蓝色=当前文献、灰色=被引节点，悬停查看入度/PageRank/被库内引用次数。
- **多篇综述（`/generate_review`）**：联合各篇档案、正文片段与图谱信息，生成 450~650 字四段结构综述，引用带文献归属与页码（实测 937 字）。
- **Future Work（`/future_work`）**：多篇聚合、带时间线，输出 ≤14 行精简清单，每条标注来源文献与页码，并列出已被后续工作解决的方向。

### 模块六：数据可视化与学术写作 Copilot

- **智能 CSV 图表与 Caption**：自动识别数值列与递增序号，渲染折线图、分组柱状图、3D 雷达图等，由大模型基于真实统计量生成 Figure Caption。
- **论文框架生成（`/generate_framework`）**：输入 Idea 自动生成五节 Markdown 框架（Abstract / Introduction / Related Work / Methodology / Conclusion），并附 **Mermaid 架构图、TikZ、Graphviz DOT、Matplotlib 绘图脚本**四种图源码，前端可展示、复制、一键导出。
- **References 白名单约束**：References 只允许从本地 ChromaDB 真实文献中选取并按规范格式输出，杜绝伪造引用。
- **学术翻译（`translate_academic`）**：中译英走确定性路由，提示词约束术语规范（retrieval-augmented / structure-aware / multi-channel / deterministic verification / on-device）与“不得残留中文”，直出译文不带页码。

### 扩展模块：多文献管理与上下文隔离

- 前端 DocumentList 支持多文献动态渲染、高亮切换与删除；后端 `doc_filter` 实现多文献问答上下文物理隔离，杜绝“串台”。
- 会话记忆按 conversation 维度保存与隔离，支持追问指代解析与文献聚焦。

## 🛠️ 技术栈选型

- **前端**：Next.js 16 (App Router), React 19, TypeScript, ECharts 6（图谱）, Mermaid 12（拓扑）, KaTeX（公式）, react-markdown, 现代学术风 UI
- **后端**：FastAPI, Uvicorn, Tenacity（重试）, SSE 流式输出, `difflib`
- **大模型与检索**：OpenAI 兼容 API（默认智谱 GLM-4-Flash，可通过 `BASE_URL` 切换）, LangChain Text Splitters
- **向量数据库**：ChromaDB（本地持久化，集合 `papers`）
- **文档与图计算**：PyMuPDF (fitz), RapidOCR (本地离线 OCR), NetworkX (PageRank/图分析), Pandas & Matplotlib
- **部署**：腾讯云轻量应用服务器（2 核 4G，Ubuntu 22.04）+ 2GB Swap + nohup 后台常驻（前端 3000 / 后端 8000）

## 🏆 架构亮点

- **配置驱动 + 启发式规则**：分块大小、去重阈值、目录过滤阈值、RAG Top-K、图谱 PageRank 参数、追踪刷新间隔、CSV 图表类型等集中在 `CONFIG` 管理；目录过滤基于“点号密度 + 行数”、CSV X 轴基于“首列单调性检测”、微观实体采用“正则稀疏召回 + LLM 结构化抽取”，均以真实 PDF/CSV 为输入、参数固定，可复现。
- **确定性优先**：能算的不用模型猜——表格数值、页码合法性、参考文献条数、引用含金量、PageRank 均由代码确定性计算，LLM 只做组织与表达，Critic 负责最后把关。
- **面向长文档的工程优化**：逐页解析 + 分块批写入 + 后台元数据提取 + 可配置批大小；541 页书籍实测 1780 块、200 OK、无 OOM。

## 📊 本地压测与验收

> 说明：本节数据于本地开发机（Windows）实测；线上演示环境为 2 核 4G。

### 测试环境

- **操作系统**：Windows
- **核心组件**：Python 3.11.9, Node.js, FastAPI, ChromaDB 1.5.9, PyMuPDF, RapidOCR
- **LLM**：OpenAI 兼容 API（GLM-4-Flash，纯文本模型）

### 541 页长篇书籍完整入库压测（`UnderstandingDeepLearning_02_09_26_C.pdf`）

| 指标 | 值 |
|---|---|
| 页数 / 字符数 | 541 页 / 1,313,319 字符 |
| 纯文本解析耗时 | 3.5 s（峰值内存 5.0 MB） |
| 完整入库分块数 | 1780 块 |
| HTTP 状态 | 200 OK（无 OOM，无前端超时） |
| 目录页过滤 | 第 371、372 页被成功识别并跳过 |
| 结构抽取 | 21 章、附录 P451、参考文献 **1384 条**（P477 起）、公式 200、图注 269 |
| 参考文献抽取自检 | `struct_audit.py` TOTAL PASS |

### 扫描件 OCR 验收

| 测试项 | 结果 | 说明 |
|---|---|---|
| RapidOCR 本地识别 | **通过** | `v1_img.pdf` 15/15 页识别成功，45 块，参考文献 20 条 |
| Vision OCR 兜底 | **失败（已知限制）** | 当前 LLM 不支持 `image_url`，返回 400；RapidOCR 已覆盖主链路 |
| 失败降级 | 写入 `fallback_ocr_failed` 占位符 | 不阻塞入库 |

### 功能验收清单

| 模块 | 测试项 | 结果 |
|---|---|---|
| 模块一 | v7 → v1 重复预警、版本提示、`/diff` 差异总结；结构抽取自检 | **通过** |
| 模块二 | RAG 问答 + `[Page X]` 溯源；Table 2 BLEU（27.3/38.1/28.4/41.8 [Page 8]）；复杂度 `O(n²·d)` [Page 6]；GPU 题 8 块 P100 [Page 7]；多篇元信息含机构；量子计算拒答无页码 | **通过** |
| 模块三 | 公式渲染、References 双向跳转、同步滚动、划词三连击、整篇翻译（15 页 86s 0 错）、中英对照导出 MD/HTML | **通过** |
| 模块四 | arXiv 检索 / mock 兜底 / 下载入库 / 点赞点踩；`/ref_quality`（v7 34/40，书籍 766/1384）；`/ref_drill`；`/arxiv_track` 定时追踪 | **通过** |
| 模块五 | 图谱 95 节点 / 101 边 / 7 基石 / 1 互引；`/generate_review`（937 字带页码）；`/future_work`（592 字带时间线） | **通过** |
| 模块六 | CSV 折线/柱状/雷达/3D 雷达 + Caption；`/generate_framework`（References + Mermaid/TikZ/Graphviz/Matplotlib）；学术翻译中译英 | **通过** |
| Agent | 确定性路由、工具调用、思考链展示、Critic 自检修订、`framework_payload` 回传 | **通过** |

### 已知限制

| 编号 | 问题 | 影响 | 处理 |
|---|---|---|---|
| B-01 | Vision OCR 不可用（当前模型不支持 `image_url`） | 影响低，RapidOCR 已覆盖扫描件主链路 | 技术文档说明，可切换多模态模型 |
| B-02 | 541 页全文翻译耗时长、token 消耗高 | 影响演示节奏 | 演示用 v7 或前几页 |
| B-03 | 单篇文献图谱无“基石论文” | 设计使然（基石=被多篇共同引用） | 演示同时选 2 篇（书籍 + v7） |
| B-04 | 未实现悬停自动翻译、多用户推荐算法、PDF 原位导出 | 均为加分拓展项 | 划词翻译/单用户个性化推荐已覆盖主链路 |
| B-05 | arXiv 实网能力依赖服务器外网连通性 | 断网时自动走 mock 兜底 | 演示前确认服务器可访问 arXiv |
| B-06 | 线上 4G 环境对超长文档在线解析余量有限 | 影响低，有前置拦截与优雅降级 | 长文档解析在本地演示或提前入库 |

### 压测结论

1. 541 页纯文本解析峰值 5 MB、3.5 秒，不是瓶颈；完整入库 1780 块、200 OK。
2. 结构抽取稳定：21 章 / 附录 P451 / 1384 条参考文献 / 200 公式 / 269 图注，自检门禁通过。
3. 表格与数值题确定性通道有效：BLEU、复杂度、GPU 数量等均逐格准确并带正确页码。
4. 图谱跨文献合并后基石识别稳定（7 篇），全局报告去重生效。
5. 引用含金量区分实质/弱/应付式引用，兼容数字制与作者-年份制。
6. 整篇翻译 15 页 86 秒 0 错误，支持中英对照导出。
7. 学术翻译确定性路由，译文无页码、无中文残留。
8. 去重、版本差异、arXiv、CSV、框架、综述、Future Work、Agent 全流程通过。

## 🚀 快速开始

### 1. 后端启动

```bash
cd backend
python -m venv .venv
# Windows: .venv\Scripts\activate    Linux/macOS: source .venv/bin/activate
pip install -r ../requirements.txt
uvicorn main:app --port 8000
```

### 2. 环境变量配置

在 `backend/` 下创建 `.env`（勿上传公开仓库）：

```env
API_KEY=您的_API_KEY
BASE_URL=https://open.bigmodel.cn/api/paas/v4/
```

（根目录与 `backend/` 均提供 `.env.example`，真实 `.env` 已加入 `.gitignore`）

### 3. 前端启动

```bash
cd frontend
npm install
npm run dev
```

访问 http://localhost:3000 即可体验（前端默认请求 `http://127.0.0.1:8000`，可用 `NEXT_PUBLIC_API_BASE_URL` 覆盖）。

### 4. 线上部署架构

- **服务器**：腾讯云轻量应用服务器（2 核 4G，Ubuntu 22.04，2GB Swap 防 OOM）。
- **后端**：`nohup python -m uvicorn main:app --host 0.0.0.0 --port 8000` 常驻，CORS 由 `CORS_ORIGINS` 环境变量控制。
- **前端**：`NEXT_PUBLIC_API_BASE_URL=http://<公网IP>:8000 npm run build` 后 `nohup npm run start -- -p 3000` 常驻。
- **防火墙**：放行 TCP 8000 / 3000；后续可加 Nginx 统一 80 入口。
- **降级保护**：针对大文件上传与超长文档解析设置前置拦截与优雅降级，保障演示期间服务可用。

## 📁 目录结构（节选）

```
PaperPilot-main/
├─ backend/
│  ├─ main.py            # FastAPI 路由、解析/检索/图谱/综述/翻译/追踪等核心实现
│  ├─ agent2.py          # Agent 编排、确定性路由、Critic、引用后处理
│  ├─ ops_extra.py       # 翻译流式接口、附加运维接口
│  ├─ doc_struct.py      # 文档结构抽取（标题/表格/公式/题注/参考文献）
│  ├─ tablegrid.py       # 表格网格重建与裁剪
│  ├─ struct_audit.py    # 结构抽取自检门禁
│  ├─ config.py          # 集中配置（CONFIG）
├─ frontend/app/         # Next.js 页面、组件（CanvasPane/ToolsPane/ArxivPanel…）与 API 封装
├─ docs/images/          # README 配图
└─ requirements.txt
```

## 👥 团队信息

- **参赛者**：黄泽柔
- **赛区/组别**：南部赛区 / C 组

---

## 🤝 AI 协同贡献声明

本项目在开发过程中，深度使用了 AI 编程助手（ChatGPT / DeepSeek / Cursor / WorkBuddy）进行协同开发。

- **系统设计**：全栈架构（Next.js + FastAPI）、RAG 检索管道、Agent 路由与 Critic 校验方案、前后端 SSE 流式交互由本人主导设计。
- **AI 辅助编码**：通过 Prompt 调优，利用 AI 助手生成部分 React 组件、PDF 正则清洗、System Prompt 约束、确定性校验函数等代码。
- **工程集成与验证**：本人对 AI 生成代码进行审查、本地调试与接口连通性测试，针对幻觉问题完成多轮 Prompt 迭代与回归验证，确保系统满足赛事的鲁棒性与功能闭环要求。
