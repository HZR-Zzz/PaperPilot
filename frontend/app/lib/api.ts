/* PaperPilot 前端 API 层：所有 fetch 集中在这里，统一做 res.ok 检查与错误信息提取 */

export const API_BASE = (
  process.env.NEXT_PUBLIC_API_BASE_URL || "http://127.0.0.1:8000"
).replace(/\/+$/, "");

export interface DocItem {
  name: string;
  chunks: number;
  upload_time?: string;
  toc?: any[];
}

async function errText(res: Response): Promise<string> {
  let msg = `HTTP ${res.status}`;
  try {
    const j = await res.json();
    if (j?.error) msg = String(j.error);
    else if (j?.message) msg = String(j.message);
  } catch {
    /* 非 JSON 响应 */
  }
  return msg;
}

async function postJson<T = any>(path: string, body?: any, signal?: AbortSignal): Promise<T> {
  const res = await fetch(`${API_BASE}${path}`, {
    method: "POST",
    headers: body === undefined ? undefined : { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
    signal,
    cache: "no-store",
  });
  if (!res.ok) throw new Error(`${path} 失败：${await errText(res)}`);
  return (await res.json()) as T;
}

export async function listDocs(): Promise<DocItem[]> {
  const data = await postJson<{ docs?: DocItem[] }>("/list_docs");
  return data.docs || [];
}

export async function getConfig(): Promise<any> {
  const res = await fetch(`${API_BASE}/config`, { cache: "no-store" });
  if (!res.ok) throw new Error(`/config 失败：${await errText(res)}`);
  return res.json();
}

export interface UploadResult {
  status?: string;
  success_count?: number;
  duplicate_count?: number;
  error_count?: number;
  results?: Array<any>;
}

export async function uploadBatch(files: File[], force = false): Promise<UploadResult> {
  const fd = new FormData();
  files.forEach((f) => fd.append("files", f));
  if (force) fd.append("force", "true");
  const res = await fetch(`${API_BASE}/upload_batch`, { method: "POST", body: fd });
  if (!res.ok) throw new Error(`上传失败：${await errText(res)}`);
  const data = (await res.json()) as UploadResult;
  // 全是重复文件时后端可能返回 all_failed，但需要交给页面弹窗确认，不能在这里抛错
  if (data.status === "all_failed" && !(data.results || []).some((r) => r?.status === "duplicate")) {
    const m = (data.results || []).map((r) => r?.message).filter(Boolean).join("；");
    throw new Error(m || "全部上传失败");
  }
  return data;
}

export async function deleteDoc(name: string): Promise<void> {
  const fd = new FormData();
  fd.append("filename", name);
  const res = await fetch(`${API_BASE}/delete_doc`, { method: "POST", body: fd });
  if (!res.ok) throw new Error(`删除失败：${await errText(res)}`);
}

export async function renameDoc(
  oldName: string,
  newName: string
): Promise<{ status?: string; message?: string; old?: string; new?: string }> {
  const fd = new FormData();
  fd.append("old", oldName);
  fd.append("new", newName);
  const res = await fetch(`${API_BASE}/rename_doc`, { method: "POST", body: fd });
  if (!res.ok) throw new Error(`重命名失败：${await errText(res)}`);
  const data = await res.json();
  if (data?.status === "error") throw new Error(String(data.message || "重命名失败"));
  return data;
}

export interface DocPage {
  page: number;
  text: string;
}

export interface TocItem {
  level: number;
  title: string;
  page: number;
}

export interface DocMeta {
  title?: string;
  authors?: string[];
  affiliations?: string[];
  abstract?: string;
  refs_count?: number;
  refs?: string[];
}

export interface DocTable {
  page: number;
  rows: number;
  cols: number;
  preview?: string[][];
  grid?: { header?: string[]; rows?: string[][]; markdown?: string };
  scanned?: boolean;
  label?: string;
  crop?: number[];
}

export interface FormulaItem {
  page: number;
  raw: string;
  latex?: string;
  scanned?: boolean;
  crop?: number[];
}

export interface RefEntry {
  n?: string;
  text: string;
  page: number;
}

export interface DocStructure {
  tables?: DocTable[];
  table_captions?: { page: number; label: string }[];
  figure_captions?: { page: number; label: string }[];
  figure_pages?: number[];
  formula_pages?: number[];
  formula_count?: number;
  formulas?: FormulaItem[];
  references_start_page?: number;
  references_count?: number;
  reference_entries?: RefEntry[];
  appendix_start_page?: number;
}

export async function fetchDocPages(
  doc: string,
  pages: number[] = [],
  firstN = 2
): Promise<{
  page_numbers: number[];
  pages: DocPage[];
  toc: TocItem[];
  meta: DocMeta;
  structure: DocStructure;
}> {
  const data = await postJson<{
    page_numbers?: number[];
    pages?: DocPage[];
    toc?: TocItem[];
    meta?: DocMeta;
    structure?: DocStructure;
    error?: string;
  }>("/doc_pages", { doc, pages, first_n: firstN });
  if (data.error) throw new Error(data.error);
  return {
    page_numbers: data.page_numbers || [],
    pages: data.pages || [],
    toc: data.toc || [],
    meta: data.meta || {},
    structure: data.structure || {},
  };
}

export async function analyzeDoc(doc: string): Promise<{ status?: string; meta?: DocMeta; message?: string }> {
  const fd = new FormData();
  fd.append("doc", doc);
  const res = await fetch(`${API_BASE}/doc_analyze`, { method: "POST", body: fd });
  if (!res.ok) throw new Error(`解析失败：${await errText(res)}`);
  return (await res.json()) as { status?: string; meta?: DocMeta; message?: string };
}

export interface CsvChartResult {
  image_base64?: string;
  table_markdown?: string;
  caption?: string;
  chart_type?: string;
  columns?: string[];
  rows?: number;
  error?: string;
}

export async function csvToChart(csvText: string, chartType = "auto"): Promise<CsvChartResult> {
  return postJson<CsvChartResult>("/csv_to_chart", { csv_text: csvText, chart_type: chartType });
}

export interface GraphResult {
  nodes: any[];
  links: any[];
  message?: string;
  summary?: any;
}

export async function fetchGraph(doc: string, docs: string[]): Promise<GraphResult> {
  const target = docs.length ? docs : doc ? [doc] : [];
  return postJson<GraphResult>("/graph", {
    doc_filter: target[0] || "",
    doc_filters: target,
  });
}

/* ------------------------------------------------------------------ */
/* 翻译流：POST /translate_stream（SSE），事件 page_start / paras / page_done / page_error / error */
/* ------------------------------------------------------------------ */
export interface TranslateStreamBody {
  doc?: string;
  pages?: number[];
  text?: string;
  all?: boolean;
}

export async function translateStream(
  body: TranslateStreamBody,
  signal: AbortSignal | undefined,
  onEvent: (ev: any) => void
): Promise<void> {
  const res = await fetch(`${API_BASE}/translate_stream`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
    signal,
  });
  if (!res.ok || !res.body) throw new Error(`翻译失败：${await errText(res)}`);

  const reader = res.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";

  const dispatch = (block: string) => {
    for (const line of block.split(/\r?\n/)) {
      const s = line.trim();
      if (!s.startsWith("data:")) continue;
      const payload = s.slice(5).trim();
      if (!payload) continue;
      try {
        onEvent(JSON.parse(payload));
      } catch {
        /* 忽略坏帧 */
      }
    }
  };

  // eslint-disable-next-line no-constant-condition
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const blocks = buffer.split(/\r?\n\r?\n/);
    buffer = blocks.pop() || "";
    for (const b of blocks) dispatch(b);
  }
  if (buffer.trim()) dispatch(buffer);
}

/* ------------------------------------------------------------------ */
/* 划词三连击：POST /text_action（translate / rewrite / academic_en） */
/* ------------------------------------------------------------------ */
export type TextActionKind = "translate" | "rewrite" | "academic_en";

export async function textAction(
  text: string,
  action: TextActionKind,
  signal?: AbortSignal
): Promise<string> {
  const data = await postJson<{ result?: string; error?: string }>(
    "/text_action",
    { text, action },
    signal
  );
  if (data.error) throw new Error(String(data.error));
  return String(data.result || "")
    .replace(/<\/?text>/g, "")
    .trim();
}

/* ------------------------------------------------------------------ */
/* arXiv 追踪：/arxiv_search、/arxiv_feedback、/arxiv_download         */
/* ------------------------------------------------------------------ */
export interface ArxivPaper {
  title: string;
  authors?: string;
  published?: string;
  summary?: string;
  arxiv_url?: string;
  github_url?: string;
  local_relevance?: number;
  recommend_reason?: string;
  source?: string;
}

export interface ArxivSearchResult {
  status?: string;
  offline?: boolean;
  count?: number;
  data?: ArxivPaper[];
  message?: string;
  error?: string;
}

export async function searchArxiv(
  query: string,
  category: string,
  maxResults: number
): Promise<ArxivSearchResult> {
  return postJson<ArxivSearchResult>("/arxiv_search", {
    query,
    category,
    max_results: maxResults,
  });
}

export async function arxivFeedback(
  arxivUrl: string,
  title: string,
  action: "like" | "dislike"
): Promise<{ status?: string; record?: { like: number; dislike: number }; error?: string }> {
  return postJson("/arxiv_feedback", { arxiv_url: arxivUrl, title, action });
}

export async function downloadArxiv(
  arxivUrl: string
): Promise<{ status?: string; filename?: string; message?: string; error?: string }> {
  const fd = new FormData();
  fd.append("arxiv_url", arxivUrl);
  const res = await fetch(`${API_BASE}/arxiv_download`, { method: "POST", body: fd });
  if (!res.ok) throw new Error(`下载失败：${await errText(res)}`);
  return (await res.json()) as { status?: string; filename?: string; message?: string; error?: string };
}

/* ------------------------------------------------------------------ */
/* 模块四增强：引用含金量 / 参考文献下钻 / 定期追踪                     */
/* ------------------------------------------------------------------ */
export interface RefQualityItem {
  n: string;
  text: string;
  page?: number | string;
  in_text: number;
  substantive: number;
  perfunctory: number;
  score: number;
  grade: string;
  keep: boolean;
  reason: string;
  contexts?: string[];
}

export interface RefQualityResult {
  doc?: string;
  total?: number;
  kept?: number;
  dropped?: number;
  items?: RefQualityItem[];
  message?: string;
  error?: string;
}

export async function fetchRefQuality(doc: string): Promise<RefQualityResult> {
  return postJson<RefQualityResult>("/ref_quality", { doc_filter: doc, doc_filters: [doc] });
}

export interface RefDrillItem {
  ref: RefQualityItem;
  query_title: string;
  matches: ArxivPaper[];
  error?: string;
}

export interface RefDrillResult {
  doc?: string;
  total?: number;
  kept?: number;
  items?: RefDrillItem[];
  error?: string;
}

export async function refDrill(doc: string, topK = 4): Promise<RefDrillResult> {
  return postJson<RefDrillResult>("/ref_drill", { doc, top_k: topK });
}

export interface ArxivTrackResult {
  last_refresh?: number;
  last_refresh_text?: string;
  interval_hours?: number;
  category?: string;
  items?: ArxivPaper[];
  new_count?: number;
  error?: string;
}

export async function getArxivTrack(): Promise<ArxivTrackResult> {
  const res = await fetch(`${API_BASE}/arxiv_track`);
  if (!res.ok) throw new Error(`读取追踪失败：${await errText(res)}`);
  return (await res.json()) as ArxivTrackResult;
}

export async function refreshArxivTrack(): Promise<ArxivTrackResult> {
  const res = await fetch(`${API_BASE}/arxiv_track`, { method: "POST" });
  if (!res.ok) throw new Error(`刷新追踪失败：${await errText(res)}`);
  return (await res.json()) as ArxivTrackResult;
}

/* ------------------------------------------------------------------ */
/* 科研工具：对比 / 综述 / 未来方向 / 去重与差异                        */
/* ------------------------------------------------------------------ */
export async function compareDocs(docNames: string[], aspect = ""): Promise<string> {
  const data = await postJson<{ compare?: string; docs?: string[]; error?: string }>("/compare", {
    doc_names: docNames,
    aspect,
  });
  if (data.error) throw new Error(data.error);
  return String(data.compare || "");
}

export async function generateReview(topic: string, docs: string[] = []): Promise<string> {
  const data = await postJson<{ review?: string; error?: string }>("/generate_review", { topic, docs });
  if (data.error) throw new Error(data.error);
  return String(data.review || "");
}

export async function extractFutureWork(docFilter: string, docFilters: string[]): Promise<string> {
  const data = await postJson<{ future_work?: string; error?: string }>("/future_work", {
    doc_filter: docFilter,
    doc_filters: docFilters,
  });
  if (data.error) throw new Error(data.error);
  return String(data.future_work || "");
}

export async function parseOnly(file: File): Promise<string> {
  const fd = new FormData();
  fd.append("file", file);
  const res = await fetch(`${API_BASE}/parse_only`, { method: "POST", body: fd });
  if (!res.ok) throw new Error(`解析失败：${await errText(res)}`);
  const data = (await res.json()) as { status?: string; text?: string; message?: string };
  if (data.status !== "success" || !data.text) throw new Error(data.message || "解析失败");
  return String(data.text);
}

export interface DedupResult {
  similarity?: number;
  is_duplicate?: boolean;
  same_source?: boolean;
  message?: string;
  error?: string;
}

export async function checkDedup(
  text1: string,
  text2: string,
  name1 = "",
  name2 = ""
): Promise<DedupResult> {
  const fd = new FormData();
  fd.append("text1", text1);
  fd.append("text2", text2);
  fd.append("name1", name1);
  fd.append("name2", name2);
  const res = await fetch(`${API_BASE}/dedup`, { method: "POST", body: fd });
  if (!res.ok) throw new Error(`查重失败：${await errText(res)}`);
  const data = (await res.json()) as DedupResult;
  if (data.error) throw new Error(data.error);
  return data;
}

/* ------------------------------------------------------------------ */
/* 跨对话记忆 M1：/memory/candidates、/memory/consent、/memory/attached */
/* ------------------------------------------------------------------ */
export interface MemoryCandidate {
  id: string;
  conv_id: string;
  title: string;
  bucket?: string;
  updated_at?: number;
  summary: string;
  summary_head: string;
  facts?: string[];
  decisions?: string[];
  todos?: string[];
  preferences?: string[];
  turn_count?: number;
}

export interface MemoryAttachState {
  ok?: boolean;
  asked?: boolean;
  attached?: boolean;
  accepted?: boolean;
  count: number;
  text: string;
  source_ids?: string[];
  message?: string;
}

export async function getMemoryCandidates(bucket: string, excludeConv = ""): Promise<MemoryCandidate[]> {
  const qs = new URLSearchParams({ bucket, exclude_conv: excludeConv });
  const res = await fetch(`${API_BASE}/memory/candidates?${qs.toString()}`, { cache: "no-store" });
  if (!res.ok) throw new Error(`/memory/candidates 失败：${await errText(res)}`);
  const data = (await res.json()) as { pending?: MemoryCandidate[] };
  return Array.isArray(data.pending) ? data.pending : [];
}

export async function postMemoryConsent(body: {
  conversation_id: string;
  bucket: string;
  source_ids: string[];
  accept: boolean;
}): Promise<MemoryAttachState> {
  const res = await fetch(`${API_BASE}/memory/consent`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
    cache: "no-store",
  });
  if (!res.ok) throw new Error(`/memory/consent 失败：${await errText(res)}`);
  return (await res.json()) as MemoryAttachState;
}

export async function getMemoryAttached(conversationId: string): Promise<MemoryAttachState> {
  const qs = new URLSearchParams({ conversation_id: conversationId });
  const res = await fetch(`${API_BASE}/memory/attached?${qs.toString()}`, { cache: "no-store" });
  if (!res.ok) throw new Error(`/memory/attached 失败：${await errText(res)}`);
  return (await res.json()) as MemoryAttachState;
}

export async function deleteMemorySummary(conversationId: string): Promise<{ ok?: boolean; removed?: boolean }> {
  const res = await fetch(`${API_BASE}/memory/summary/${encodeURIComponent(conversationId)}`, {
    method: "DELETE",
    cache: "no-store",
  });
  if (!res.ok) throw new Error(`删除记忆失败：${await errText(res)}`);
  return res.json();
}

export async function deleteMemoryConversation(conversationId: string): Promise<{ ok?: boolean; removed?: string[] }> {
  const res = await fetch(`${API_BASE}/memory/conversation/${encodeURIComponent(conversationId)}`, {
    method: "DELETE",
    cache: "no-store",
  });
  if (!res.ok) throw new Error(`删除会话记忆失败：${await errText(res)}`);
  return res.json();
}

export async function diffDocs(
  textOld: string,
  textNew: string
): Promise<{ diff_summary?: string; error?: string }> {
  const fd = new FormData();
  fd.append("text_old", textOld);
  fd.append("text_new", textNew);
  const res = await fetch(`${API_BASE}/diff`, { method: "POST", body: fd });
  if (!res.ok) throw new Error(`差异分析失败：${await errText(res)}`);
  return (await res.json()) as { diff_summary?: string; error?: string };
}
