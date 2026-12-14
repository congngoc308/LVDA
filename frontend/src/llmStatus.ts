import { useEffect, useState } from "react";
import { api } from "./api";

/** LLM đang dùng cho database: khóa cắm từ giao diện hoặc khóa của máy chủ. Không có khóa thì không hỏi được. */
export interface LlmStatus { ready: boolean; source: "database" | "shared" | "server" | null; provider: string | null; model: string | null }

export const LLM_CHANGED = "lvda:llm-changed";

export function useLlmStatus(dbId: number | undefined): LlmStatus | null {
  const [s, setS] = useState<LlmStatus | null>(null);
  useEffect(() => {
    if (!dbId) { setS(null); return; }
    let alive = true;
    const load = () => api<LlmStatus>(`/db/${dbId}/llm-status`).then((r) => alive && setS(r)).catch(() => {});
    load();
    window.addEventListener(LLM_CHANGED, load);
    return () => { alive = false; window.removeEventListener(LLM_CHANGED, load); };
  }, [dbId]);
  return s;
}
