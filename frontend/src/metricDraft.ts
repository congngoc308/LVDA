import { api } from "./api";

/** Chỉ số nháp dựng từ SQL của một câu trả lời, chuyển sang trình sửa YAML của trang Chỉ số. */
const KEY = "lvda:metric-draft";
type Draft = { yaml: string; shape: string; runId: string };

export async function openMetricDraft(dbId: number, runId: string, shape: string, go: (to: string) => void) {
  const { yaml } = await api<{ yaml: string }>(`/db/${dbId}/runs/${runId}/metric-draft`);
  sessionStorage.setItem(KEY, JSON.stringify({ yaml, shape, runId } satisfies Draft));
  go("/metrics?draft=1");
}

export function takeMetricDraft(): Draft | null {
  const raw = sessionStorage.getItem(KEY);
  if (!raw) return null;
  try { return JSON.parse(raw) as Draft; } catch { return null; }
}

export function clearMetricDraft() { sessionStorage.removeItem(KEY); }

export const decideHint = (dbId: number, shape: string, status: "proposed" | "dismissed" | "saved", runId?: string) =>
  api(`/db/${dbId}/metric-hints/${shape}`, { body: { status, run_id: runId ?? null } });
