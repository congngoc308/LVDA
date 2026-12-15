export type Verdict = "green" | "yellow" | "red" | "blocked" | "unchecked";
export type Role = "viewer" | "engineer";

export interface User { id: number; email: string; name: string }
export interface DatabaseRef {
  id: number; name: string; description: string; role: Role; can_certify: boolean;
  granted_via: "direct" | "link"; expires_at: string | null; expired: boolean;
  sample: boolean; // bộ Olist mẫu: có câu hỏi và SQL ví dụ soạn sẵn
  has_source: boolean; // dữ liệu được đồng bộ từ một Postgres/MySQL bên ngoài
  granted_by_name: string | null; // người cấp quyền (chia sẻ trực tiếp hoặc tạo link)
}

export interface Finding {
  rule: string; title: string; severity: "high" | "medium" | "low" | "info";
  message_vi: string; evidence: string; fix: Record<string, unknown> | null;
}

export interface FilterFp { column: string; op: string; value: unknown; sql: string; clause: string; raw?: string[] }
export interface Fingerprint {
  tables: string[]; measures: { agg: string; distinct: boolean; columns: string[]; sql: string }[];
  filters: FilterFp[]; joins: { left: string; right: string; sql: string }[];
  group_by: { columns: string[]; sql: string }[]; time_columns: string[];
  measure_columns: string[]; raw_sources: string[]; column_raw?: Record<string, string[]>;
  outputs?: { name: string; aggregated: boolean; columns: string[] }[];
}
export interface RunLineage {
  measures: { column: string; raw: string[] }[]; measure_sql: string[]; filters: FilterFp[];
  joins: { left: string; right: string; sql: string }[]; group_by: { columns: string[]; sql: string; raw?: string[] }[];
  tables: string[]; time_columns: string[];
}
export interface TraceStep { step: string; ms: number; kind?: string; tokens?: number; input?: string; output?: string; verdict?: string; rules?: string[]; attempt?: number; rows?: number; status?: string; max_diff_pct?: number }
export interface Reconciliation { status: "match" | "mismatch" | "same_sql" | "error" | "no_definition"; max_diff_pct?: number; reference_sql?: string; rows_compared?: number; missing_keys?: unknown[][] }
export interface Verification {
  verdict: Verdict; blocked_reason: string | null; findings: Finding[]; fingerprint: Fingerprint | null;
  executable: boolean; elapsed_ms: number; metric_id: string | null; metric_status: string | null;
}
export interface Attempt {
  no: number; sql: string; source: "llm" | "fix" | "verified" | "user" | "metric"; verdict: Verdict;
  verification: Verification; notes: string[]; fix_notes: string[]; latency_ms: number; lineage: RunLineage | null;
}
export interface ResultColumn { key: string; label: string; kind: "dimension" | "measure"; format: string | null; unit: string | null }
export interface Answer {
  text: string; headline: string | null; headline_note?: string; columns?: ResultColumn[]; assumptions?: string[];
  reconciliation?: Reconciliation | null;
  /** trả lời bằng chữ: câu hỏi gợi ý bấm để hỏi, SQL và câu hỏi của lượt được giải thích */
  suggestions?: string[]; sql?: string | null; based_on?: string | null;
  /** hỏi nguyên nhân: dữ kiện đã tính và các truy vấn đã chạy; giải thích: đoạn trích căn cứ */
  evidence?: string[]; queries?: { label: string; sql: string }[]; quotes?: string[];
  /** ý chính (insight) dưới câu kết luận */
  points?: string[];
  /** biểu đồ: backend chọn mẫu theo câu hỏi (LLM đề xuất, code kiểm); highlight = các điểm câu trả lời nói tới */
  charts?: ChartSpec[];
  /** còn mẫu biểu đồ khác hợp hơn: giao diện gọi /runs/{id}/charts để LLM chọn theo câu hỏi */
  charts_pending?: boolean;
  /** người dùng chất vấn lượt trước: lời giải thích đứng trước câu trả lời lại */
  preface?: string;
  /** bộ nhớ hội thoại không chắc câu này nói về lượt nào: các lượt để chọn ("none" = hỏi như câu mới) */
  choices?: { label: string; run_id: string; question: string }[];
  /** hỏi lại cách hiểu: nút nhãn ngắn, bấm thì gửi câu đầy đủ */
  options?: { label: string; question: string }[];
}
export type { ChartSpec } from "./charts/render";
import type { ChartSpec } from "./charts/render";
export interface Reference {
  relation: string; relation_vi?: string; run_id: string | null; turn: number | null; confidence?: number; source?: string; question?: string;
  others?: { turn: number; run_id: string; question: string }[];
  /** ràng buộc người dùng đã chốt cho các câu sau, đã áp vào câu này */
  constraints?: string[];
}
export interface MetricAlt { id: string; name_vi: string; status: string }
export interface Interpretation {
  kind: "metric" | "definition" | "sql" | "out_of_scope" | "adhoc" | "empty" | "explain" | "why" | "chat" | "other" | "metric_def" | "schema" | "lineage" | "quality"; metric_id?: string; metric_name?: string;
  metric_status?: string; chips: string[]; carried?: boolean; suggestions?: string[]; detected?: boolean;
  time?: { label: string } | null; dimension?: string | null; matched_text?: string | null;
  alternatives?: MetricAlt[]; overridden?: boolean;
  /** lượt trong quá khứ mà câu này nói tới (bộ nhớ hội thoại) */
  reference?: Reference | null;
  /** câu đã chạy khi câu người dùng gõ là câu nối tiếp (bộ nhớ hội thoại viết lại cho đầy đủ ý) */
  understood_as?: string | null;
}
export interface MetricLite {
  id: string; name_vi: string; description: string; status: string; version: number; format: string;
  unit: string; time_column: string; canonical_sql: string; required_filters: { column: string; op: string; value: unknown }[];
}
export interface Run {
  id: string; question: string; title?: string | null; input_kind: "question" | "sql"; intent: string; interpretation: Interpretation | null;
  status: "answered" | "checked" | "held" | "refused" | "blocked" | "definition" | "error" | "replied";
  final_verdict: Verdict | null; final_sql: string | null; answer: Answer | null;
  result: { columns: string[]; rows: unknown[][]; truncated: boolean; alias?: string } | null; masked_columns?: string[];
  usage: { llm: string; model?: string; tokens: number; latency_ms: number; steps?: TraceStep[] } | null; review_status: string;
  feedback: { correct: boolean; note?: string; by?: string } | null; created_at: string; user_name: string | null;
  request_id?: string | null; metric: MetricLite | null; attempts: Attempt[];
  lineage: RunLineage | null;
  reviews: { decision: string; reason: string | null; edited_sql: string | null; decided_at: string; reviewer: string }[];
  /** nhiều câu hỏi dùng cùng phép tính này: gợi ý lưu thành chỉ số */
  metric_hint?: MetricHint | null;
  conversation_id?: string | null; turn_no?: number | null;
}
export interface ConversationLite {
  id: string; title: string | null; question: string; input_kind: string; pinned: boolean; created_at: string; updated_at: string;
  final_verdict: Verdict | null; status: string; headline: string | null; turns: number;
}
export interface MetricHint { shape: string; count: number; users: number; proposed: boolean }
export interface RunLite {
  id: string; question: string; title?: string | null; pinned?: boolean; input_kind: string; status: string; final_verdict: Verdict | null;
  metric_id: string | null; review_status: string; created_at: string; headline: string | null; user_name?: string;
  feedback?: { correct: boolean } | null; recon_status?: string | null;
}
