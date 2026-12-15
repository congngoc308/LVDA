import { BookmarkPlus, ChevronRight, CornerDownRight, CornerUpLeft, Download, EyeOff, Scale, ThumbsDown, ThumbsUp, TriangleAlert, X } from "lucide-react";
import { Fragment, useEffect, useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";
import { api } from "../api";
import { decideHint, openMetricDraft } from "../metricDraft";
import { toCsv } from "../format";
import { useSession } from "../session";
import type { ChartSpec, Run, TraceStep } from "../types";
import { AttemptChips, AttemptDetail } from "./Evidence";
import { buildAnswerGraph, GraphLegend, LineageGraph } from "./LineageGraph";
import { ChartPending, Charts } from "./Charts";
import { ResultView } from "./Result";
import { SqlView } from "./Sql";
import { Button, cx, Pill, timeAgo, VerdictStamp } from "./ui";

type Tab = "lineage" | "checks" | "sql" | "trace";

const STEP_LABEL: Record<string, string> = {
  interpret: "Hiểu câu hỏi", generate_sql: "Viết SQL", fix_sql: "Sửa SQL", verify: "Kiểm định", execute: "Chạy truy vấn",
  reconcile: "Đối chiếu SQL chuẩn", compose: "Soạn trả lời", retrieve_verified: "Lấy truy vấn mẫu", detect_metric: "Nhận chỉ số",
};

const VERDICT_VI: Record<string, string> = { green: "Xanh", yellow: "Vàng", red: "Đỏ", blocked: "Chặn", unchecked: "chưa kiểm" };
const RECON_VI: Record<string, string> = { match: "khớp", mismatch: "lệch", same_sql: "trùng SQL chuẩn", error: "lỗi", no_definition: "chưa có định nghĩa" };
// màu con số chính theo phán quyết (Xanh dùng màu nhấn)
const HEADLINE_TONE: Record<string, string> = { green: "text-accent", yellow: "text-warn", red: "text-bad", blocked: "text-bad" };

// mỗi lượt chỉ gọi LLM chọn biểu đồ một lần: StrictMode chạy effect hai lần, cùng lượt có thể hiện ở hai nơi
const refining = new Map<string, Promise<{ charts: ChartSpec[] }>>();
function refineCharts(dbId: number, runId: string) {
  const key = `${dbId}/${runId}`;
  let p = refining.get(key);
  if (!p) {
    p = api<{ charts: ChartSpec[] }>(`/db/${dbId}/runs/${runId}/charts`, { method: "POST" });
    refining.set(key, p);
    p.catch(() => refining.delete(key));
  }
  return p;
}

function stepDetail(s: TraceStep): string {
  const parts: string[] = [];
  if (s.verdict) parts.push(`phán quyết ${VERDICT_VI[s.verdict] ?? s.verdict}${s.rules?.length ? ` (${s.rules.join(", ")})` : ""}`);
  if (s.rows !== undefined) parts.push(`${s.rows} dòng`);
  if (s.status) parts.push(`đối chiếu: ${RECON_VI[s.status] ?? s.status}${typeof s.max_diff_pct === "number" ? `, lệch ${s.max_diff_pct.toLocaleString("vi-VN")}%` : ""}`);
  if (s.tokens !== undefined && (s.kind === "llm" || s.tokens)) parts.push(`~${s.tokens} token${s.input ? ", bấm để xem vào/ra" : ""}`);
  // bước của pipeline LangGraph (M0–M14): tóm tắt vài trường quan trọng
  const x = s as unknown as Record<string, unknown>;
  const short = (v: unknown) => (Array.isArray(v) ? v.slice(0, 3).map((e) => (Array.isArray(e) ? e[0] : String(e))).join(", ") : String(v));
  for (const [k, label] of [["intent", "ý định"], ["route", "đường"], ["metric", "chỉ số"], ["tier", "cache"], ["adapter", "bộ quyết định"],
    ["keep", "bảng"], ["edges", "join"], ["links", "giá trị"], ["provider", "nhà cung cấp"], ["followup", "nối tiếp"], ["time", "kỳ"]] as const) {
    const v = x[k];
    if (v !== undefined && v !== null && v !== "" && !(Array.isArray(v) && !v.length) && v !== "none") parts.push(`${label}: ${short(v)}`);
  }
  return parts.join("; ");
}
const EXTRA_SKIP = new Set(["step", "ms", "kind", "input", "output"]);
const hasExtra = (s: TraceStep) => Object.keys(s).some((k) => !EXTRA_SKIP.has(k));

function TraceView({ run }: { run: Run }) {
  const [open, setOpen] = useState<number | null>(null);
  const steps: TraceStep[] = run.usage?.steps ?? [];
  if (!steps.length) return <p className="py-2 text-[13px] text-muted">Câu này không có trace.</p>;
  return (
    <div className="flex flex-col">
      <div className="flex flex-wrap gap-x-4 gap-y-1 border-b border-line-soft pb-2.5 pt-1 text-[12px] text-faint">
        <span>request_id <span className="font-mono text-ink-2">{run.request_id ?? "—"}</span></span>
        <span>tổng <span className="num text-ink-2">{run.usage?.latency_ms} ms</span></span>
        <span>~<span className="num text-ink-2">{run.usage?.tokens}</span> token</span>
        <span>model <span className="font-mono text-ink-2">{run.usage?.model ?? run.usage?.llm}</span></span>
      </div>
      {steps.map((s, i) => {
        const detail = stepDetail(s);
        return (
          <Fragment key={i}>
            <div onClick={() => (s.input || hasExtra(s)) && setOpen(open === i ? null : i)}
              className={cx("grid grid-cols-[24px_minmax(0,1fr)_70px] gap-3 border-b border-line-soft py-[9px] text-[13px]", (s.input || hasExtra(s)) && "cursor-pointer hover:bg-hover/50")}>
              <span className="font-mono text-[11.5px] text-dim">{i}</span>
              <span className="text-ink-2">
                {STEP_LABEL[s.step] ?? s.step}{s.attempt !== undefined ? ` (lần ${s.attempt})` : ""}
                {s.kind === "llm" && <span className="text-faint"> (LLM)</span>}
                {detail && <span className="text-faint">: {detail}</span>}
              </span>
              <span className="num text-right text-[12px] text-faint">{s.ms.toLocaleString("vi-VN")} ms</span>
            </div>
            {open === i && !s.input && (
              <pre className="scroll-thin max-h-60 overflow-auto whitespace-pre-wrap border-b border-line-soft bg-paper p-2 font-mono text-[11px]">
                {JSON.stringify(Object.fromEntries(Object.entries(s).filter(([k]) => !EXTRA_SKIP.has(k))), null, 2)}
              </pre>
            )}
            {open === i && s.input && (
              <div className="grid gap-2 border-b border-line-soft py-2 md:grid-cols-2">
                <pre className="scroll-thin max-h-48 overflow-auto whitespace-pre-wrap rounded border border-line bg-paper p-2 font-mono text-[11px]">{s.input}</pre>
                <pre className="scroll-thin max-h-48 overflow-auto whitespace-pre-wrap rounded border border-line bg-paper p-2 font-mono text-[11px]">{s.output}</pre>
              </div>
            )}
          </Fragment>
        );
      })}
    </div>
  );
}

/** Nhiều câu hỏi dùng cùng phép tính: mời lưu thành chỉ số (engineer) hoặc đề xuất cho engineer (người khác). */
function MetricHintBar({ run, onChange }: { run: Run; onChange?: (r: Run) => void }) {
  const { db } = useSession();
  const navigate = useNavigate();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const hint = run.metric_hint!;
  const eng = db?.role === "engineer";
  const decide = async (status: "proposed" | "dismissed") => {
    if (!db) return;
    setBusy(true);
    try {
      await decideHint(db.id, hint.shape, status, run.id);
      onChange?.({ ...run, metric_hint: status === "dismissed" ? null : { ...hint, proposed: true } });
    } catch (e) { setError(e instanceof Error ? e.message : "Không lưu được."); } finally { setBusy(false); }
  };
  const save = async () => {
    if (!db) return;
    setBusy(true);
    try { await openMetricDraft(db.id, run.id, hint.shape, navigate); }
    catch (e) { setError(e instanceof Error ? e.message : "Không dựng được chỉ số nháp."); setBusy(false); }
  };
  return (
    <div className="flex flex-wrap items-center gap-x-3 gap-y-2 border-t border-line bg-accent-soft/40 px-[18px] py-2.5 text-[13px]">
      <BookmarkPlus size={15} className="shrink-0 text-accent" />
      <span className="min-w-0 flex-1 text-ink-2">
        {hint.proposed && !eng ? "Đã đề xuất lưu phép tính này thành chỉ số."
          : `Phép tính này đã được hỏi ${hint.count} lần. Lưu thành chỉ số để lần sau trả lời theo định nghĩa chuẩn.`}
        {error && <span className="ml-2 text-bad">{error}</span>}
      </span>
      {eng ? (
        <>
          <Button size="sm" variant="primary" disabled={busy} onClick={save}>Lưu thành chỉ số</Button>
          <Button size="sm" variant="ghost" disabled={busy} onClick={() => decide("dismissed")}>Bỏ qua</Button>
        </>
      ) : !hint.proposed && (
        <>
          <Button size="sm" disabled={busy} onClick={() => decide("proposed")}>Đề xuất lưu</Button>
          <Button size="sm" variant="ghost" disabled={busy} onClick={() => decide("dismissed")}>Bỏ qua</Button>
        </>
      )}
    </div>
  );
}

/** Tách đơn vị chữ ở cuối ("499.240,84 BRL") để in nhỏ hơn con số. */
function splitUnit(h: string): [string, string | null] {
  const m = /^(.*\d)\s+([^\d\s]+)$/.exec(h.trim());
  return m ? [m[1], m[2]] : [h, null];
}

export function AnswerCard({ run, onFollowUp, onChange, onAskWith, onAsk, onChoose, onJump, compact = false, bubble = false }: {
  run: Run; onFollowUp?: (r: Run) => void; onChange?: (r: Run) => void;
  /** hỏi lại câu này với lượt được chọn (run_id của lượt, hoặc "none" = hỏi như câu mới) */
  onChoose?: (question: string, targetRunId: string) => void;
  /** cuộn tới một lượt trước trong cuộc hội thoại */
  onJump?: (runId: string) => void;
  onAskWith?: (question: string, metricId: string) => void;
  /** bấm câu gợi ý trong câu trả lời bằng chữ */
  onAsk?: (question: string) => void; compact?: boolean;
  /** hiện câu hỏi thành bong bóng phía trên thẻ (màn hỏi) thay vì trong đầu thẻ */
  bubble?: boolean;
}) {
  const { db, user } = useSession();
  const last = run.attempts.length - 1;
  const [active, setActive] = useState(Math.max(last, 0));
  const final = run.attempts[last];
  const verdict = run.final_verdict;
  const [tab, setTab] = useState<Tab>(verdict === "green" || run.status === "definition" ? "lineage" : "checks");
  const [busy, setBusy] = useState(false);
  const [showAssume, setShowAssume] = useState(false);
  const [showQueries, setShowQueries] = useState(false);
  // màn hỏi: câu Xanh thu gọn phiếu kiểm cho đỡ dài; câu có vấn đề (và màn duyệt) mở sẵn
  const [checksOpen, setChecksOpen] = useState(!bubble || verdict !== "green");
  const navigate = useNavigate();
  const isSql = run.input_kind === "sql";
  const held = run.status === "held";
  const answer = run.answer;
  const ref = run.interpretation?.reference ?? null;
  // ràng buộc đã áp cho câu này; bấm ✕ thì bỏ cho các câu sau (câu này đã chạy xong nên giữ nguyên kết quả)
  const [dropped, setDropped] = useState<string[]>([]);
  const constraints = (ref?.constraints ?? []).filter((c) => !dropped.includes(c));
  const dropConstraint = async (c: string) => {
    if (!db || !run.conversation_id) return;
    await api(`/db/${db.id}/conversations/${run.conversation_id}`, { method: "PATCH", body: { drop_constraint: c } });
    setDropped((d) => [...d, c]);
  };
  const understood = run.interpretation?.understood_as && run.interpretation.understood_as !== run.question ? run.interpretation.understood_as : null;
  const recon = answer?.reconciliation;
  const shown = run.attempts[active];

  const graph = useMemo(() => {
    const ln = shown?.lineage;
    if (!ln) return null;
    const isFinal = shown.no === run.attempts[run.attempts.length - 1].no;
    const label = run.status === "definition" ? run.metric?.name_vi ?? "Chỉ số"
      : !isFinal ? (shown.verdict === "red" ? "Không chạy" : "Đã thay bằng lần sau")
      : held ? "Giữ lại, không công bố" : answer?.headline ?? (run.result ? `${run.result.rows.length} dòng` : "Kết quả");
    const sub = run.status === "definition" ? "định nghĩa chuẩn" : `lần ${shown.no}, ${VERDICT_VI[shown.verdict] ?? shown.verdict}`;
    return buildAnswerGraph(ln, shown.verification.findings, label, sub);
  }, [shown, run, held, answer]);

  // câu trả lời hiện ngay; biểu đồ hợp nhất với câu hỏi do LLM chọn sau (thường 1–2 giây), lỗi thì giữ biểu đồ mặc định
  useEffect(() => {
    if (!db || !answer?.charts_pending) return;
    let gone = false;
    const done = (charts?: ChartSpec[]) => !gone && onChange?.({ ...run, answer: { ...answer, charts: charts ?? answer.charts, charts_pending: false } });
    refineCharts(db.id, run.id).then((r) => done(r.charts)).catch(() => done());
    return () => { gone = true; };
  }, [db, run.id, answer?.charts_pending]); // eslint-disable-line react-hooks/exhaustive-deps

  const sendFeedback = async (correct: boolean) => {
    if (!db) return;
    setBusy(true);
    try {
      const r = await api<Run>(`/db/${db.id}/runs/${run.id}/feedback`, { body: { correct } });
      onChange?.(r);
    } finally { setBusy(false); }
  };

  const downloadCsv = () => {
    if (!run.result) return;
    const blob = new Blob(["﻿" + toCsv(run.result.columns, run.result.rows)], { type: "text/csv;charset=utf-8" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = `lvda-${run.id}.csv`;
    a.click();
    URL.revokeObjectURL(a.href);
  };

  const findingsCount = shown ? shown.verification.findings.filter((f) => f.severity !== "info").length : 0;
  const notesCount = shown ? shown.verification.findings.length - findingsCount : 0;
  // "Phát hiện (0)" mà vẫn có ghi chú thì dễ hiểu nhầm, nên tách lỗi và ghi chú
  const checksLabel = findingsCount && notesCount ? `Phát hiện (${findingsCount} lỗi, ${notesCount} ghi chú)`
    : notesCount ? `Phát hiện (${notesCount} ghi chú)` : `Phát hiện (${findingsCount} lỗi)`;
  const alts = run.interpretation?.alternatives ?? [];
  const assumptions = answer?.assumptions ?? [];
  const [num, unit] = answer?.headline ? splitUnit(answer.headline) : ["", null];
  const initial = (run.user_name ?? user?.name ?? "?").slice(0, 1);
  // câu Đỏ vẫn có số nhưng ẩn sau lý do, để không ai chụp lại con số mà không đọc cảnh báo
  const redAnswer = run.status === "answered" && verdict === "red";
  const [revealed, setRevealed] = useState(!redAnswer);

  return (
    <div className="flex flex-col gap-4">
      {bubble && (
        <div className="flex items-start justify-end gap-3 pb-2 pt-4">
          <div className={cx("max-w-[70%] rounded-xl bg-raised px-4 py-3 text-pretty text-ink",
            isSql ? "whitespace-pre-wrap break-words font-mono text-[12.5px] leading-[1.6]" : "text-[15px] leading-normal")}>{run.question}</div>
          <div className="grid size-8 shrink-0 place-items-center rounded-full bg-raised text-[13px] font-semibold" aria-hidden>{initial}</div>
        </div>
      )}

      <article className="overflow-hidden rounded-[14px] border border-line bg-surface">
        <header className="flex flex-wrap items-center gap-2.5 border-b border-line px-[18px] py-3.5 text-[13px]">
          <div className="grid size-5 shrink-0 place-items-center rounded-[5px] bg-accent-soft font-mono text-[11px] font-semibold text-accent" aria-hidden>L</div>
          {run.metric ? (
            <>
              <span className="whitespace-nowrap text-faint">{isSql ? "Kiểm SQL theo" : run.status === "definition" ? "Định nghĩa" : "Trả lời theo"}</span>
              <button onClick={() => navigate(`/metrics/${run.metric?.id}`)} title="Mở chỉ số này"
                className="whitespace-nowrap font-semibold text-ink hover:text-accent">{run.metric.name_vi}</button>
              <span className="shrink-0 whitespace-nowrap rounded-[5px] border border-line-strong px-[7px] py-0.5 font-mono text-[11px] font-medium text-muted">{run.metric.id} v{run.metric.version}</span>
              {run.metric.status !== "certified" && <Pill tone="warn">{run.metric.status === "stale" ? "cần chứng nhận lại" : "chỉ số nháp"}</Pill>}
            </>
          ) : (
            <span className="whitespace-nowrap text-faint">
              {isSql ? "Kiểm SQL, không khớp chỉ số nào" : run.interpretation?.kind === "adhoc" ? "Chưa có chỉ số chuẩn"
                : answer?.based_on ? "Về câu trước" : "Trả lời"}
            </span>
          )}
          {run.interpretation?.carried && <span className="text-dim">nối tiếp câu trước</span>}
          {run.interpretation?.detected && <span className="text-dim">tự nhận chỉ số</span>}
          <span className="whitespace-nowrap text-dim">{timeAgo(run.created_at)}</span>
          {verdict && run.status !== "definition" && <span className="ml-auto"><VerdictStamp verdict={verdict} held={held} /></span>}
        </header>

        <div className="flex flex-col gap-3.5 px-5 pb-[18px] pt-[22px]">
          {constraints.length > 0 && (
            <div className="-mt-1 flex flex-wrap items-center gap-x-2 gap-y-1 text-[12.5px] text-faint">
              <span>Đang áp</span>
              {constraints.map((c) => (
                <span key={c} className="inline-flex items-center gap-1 rounded-md bg-sunk py-0.5 pl-2 pr-1 text-ink-2">
                  {c}
                  {run.conversation_id && (
                    <button onClick={() => dropConstraint(c)} title="Bỏ ràng buộc này cho các câu sau" aria-label={`Bỏ ${c}`}
                      className="grid size-4 place-items-center rounded text-dim hover:bg-hover hover:text-ink"><X size={11} /></button>
                  )}
                </span>
              ))}
            </div>
          )}
          {ref?.run_id && (
            <div className="-mt-1 flex flex-wrap items-center gap-x-2 gap-y-1 text-[12.5px] text-faint">
              <CornerDownRight size={13} className="shrink-0 text-dim" />
              <span>Nối với</span>
              <button onClick={() => onJump?.(ref.run_id!)} title="Xem lượt này"
                className="inline-flex min-w-0 max-w-[460px] items-center gap-1.5 rounded-md bg-sunk px-2 py-0.5 text-ink-2 hover:bg-hover hover:text-ink">
                {ref.turn != null && <span className="font-mono text-[11.5px] text-accent">#{ref.turn}</span>}
                <span className="truncate">{ref.question}</span>
              </button>
              {ref.others?.map((o) => (
                <button key={o.run_id} onClick={() => onJump?.(o.run_id)} title="Xem lượt này"
                  className="inline-flex min-w-0 max-w-[260px] items-center gap-1.5 rounded-md bg-sunk px-2 py-0.5 text-ink-2 hover:bg-hover hover:text-ink">
                  <span className="font-mono text-[11.5px] text-accent">#{o.turn}</span><span className="truncate">{o.question}</span>
                </button>
              ))}
              {ref.relation_vi && <span className="text-dim">{ref.relation_vi}</span>}
              {onChoose && ref.source !== "user" && (
                <button onClick={() => onChoose(run.question, "none")} className="ml-auto text-[12px] text-dim hover:text-accent">Hỏi như câu mới</button>
              )}
            </div>
          )}
          {!bubble && (isSql
            ? <p className="truncate font-mono text-[12.5px] text-ink-2" title={run.question}>{run.question.replace(/\s+/g, " ")}</p>
            : <h2 className="text-balance text-[15px] font-medium">{run.question}</h2>)}
          {run.status === "blocked" && <p className="text-bad">{final?.verification.blocked_reason ?? answer?.text}</p>}
          {run.status === "error" && <p className="text-bad">{answer?.text ?? "Lỗi khi chạy SQL."}</p>}
          {(run.status === "refused" || run.status === "definition") && <p className="text-[14px] leading-relaxed text-muted">{answer?.text}</p>}
          {understood && (
            <p className="-mt-1 text-[12.5px] text-faint">Hiểu là: <span className="text-ink-2">{understood}</span></p>
          )}
          {answer?.preface && (
            <p className="rounded-lg border border-line bg-sunk px-3.5 py-2.5 text-[13.5px] leading-[1.55] text-ink-2">{answer.preface}</p>
          )}
          {run.status === "refused" && !!answer?.choices?.length && onChoose && (
            <div className="flex flex-col gap-2">
              {answer.choices.map((c) => (
                <button key={c.run_id} onClick={() => onChoose(c.question, c.run_id)}
                  className={cx("flex items-center gap-2 rounded-lg border px-3 py-2 text-left text-[13.5px] transition-colors",
                    c.run_id === "none" ? "border-dashed border-line-strong text-muted hover:border-edge hover:text-ink" : "border-line-strong bg-sunk text-ink hover:border-accent hover:bg-hover")}>
                  {c.run_id !== "none" && <CornerDownRight size={13} className="shrink-0 text-accent" />}
                  <span className="min-w-0 flex-1 truncate">{c.label}</span>
                </button>
              ))}
            </div>
          )}
          {run.status === "refused" && !!answer?.options?.length && onAsk && (
            <div className="flex flex-wrap gap-2">
              {answer.options.map((o) => (
                <button key={o.label} onClick={() => onAsk(o.question)} title={o.question}
                  className="rounded-[7px] border border-line-strong bg-sunk px-3 py-[6px] text-[13px] text-ink hover:border-accent hover:bg-hover">{o.label}</button>
              ))}
            </div>
          )}
          {run.status === "refused" && !!answer?.suggestions?.length && onAsk && (
            <div className="flex flex-wrap gap-2">
              {answer.suggestions.map((s) => (
                <button key={s} onClick={() => onAsk(s)}
                  className="rounded-[7px] border border-line-strong bg-sunk px-2.5 py-[5px] text-left text-[13px] text-ink hover:border-edge hover:bg-hover">{s}</button>
              ))}
            </div>
          )}
          {run.status === "definition" && !!answer?.points?.length && (
            <ul className="flex list-disc flex-col gap-1.5 pl-5 text-[14px] leading-[1.55] text-ink-2 marker:text-faint">
              {answer.points.map((p) => <li key={p}>{p}</li>)}
            </ul>
          )}
          {held && <p className="rounded-md bg-held-soft px-3 py-2 text-[13px] text-held">{answer?.text}</p>}
          {run.status === "replied" && answer && (
            <div className="flex flex-col gap-3">
              {answer.based_on && <p className="truncate text-[12.5px] text-faint" title={answer.based_on}>“{answer.based_on}”</p>}
              <p className="text-pretty text-[14px] leading-[1.6] text-ink-2">{answer.text}</p>
              {!!answer.quotes?.length && (
                <div className="flex flex-wrap items-center gap-1.5 text-[12px] text-faint">
                  Căn cứ
                  {answer.quotes.map((q) => <code key={q} className="rounded bg-sunk px-1.5 py-0.5 font-mono text-[12px] text-ink-2">{q}</code>)}
                </div>
              )}
              {!!answer.points?.length && (
                <ul className="flex list-disc flex-col gap-1.5 pl-5 text-[14px] leading-[1.55] text-ink-2 marker:text-faint">
                  {answer.points.map((p) => <li key={p}>{p}</li>)}
                </ul>
              )}
              {/* có ý chính thì số liệu thô thu gọn cùng truy vấn; không có thì hiện luôn */}
              {!!answer.evidence?.length && !answer.points?.length && (
                <ul className="flex list-disc flex-col gap-1 rounded-lg bg-paper py-2.5 pl-7 pr-3.5 text-[13px] leading-normal text-ink-2">
                  {answer.evidence.map((e) => <li key={e}>{e}</li>)}
                </ul>
              )}
              {answer.sql && <SqlView sql={answer.sql} maxHeight={220} />}
              {!!answer.queries?.length && (
                <div className="flex flex-col gap-2">
                  <button onClick={() => setShowQueries(!showQueries)} aria-expanded={showQueries}
                    className="flex w-fit items-center gap-1.5 text-[13px] text-muted hover:text-ink">
                    <ChevronRight size={12} strokeWidth={2.4} className={cx("transition-transform", showQueries && "rotate-90")} />
                    {answer.points?.length ? "Số liệu và truy vấn" : "Truy vấn đã chạy"}
                  </button>
                  {showQueries && !!answer.points?.length && !!answer.evidence?.length && (
                    <ul className="flex list-disc flex-col gap-1 rounded-lg bg-paper py-2.5 pl-7 pr-3.5 text-[13px] leading-normal text-ink-2">
                      {answer.evidence.map((e) => <li key={e}>{e}</li>)}
                    </ul>
                  )}
                  {showQueries && answer.queries.map((q) => (
                    <div key={q.label} className="flex flex-col gap-1">
                      <span className="text-[12px] text-faint">{q.label}</span>
                      <SqlView sql={q.sql} maxHeight={180} />
                    </div>
                  ))}
                </div>
              )}
              {!!answer.suggestions?.length && onAsk && (
                <div className="flex flex-wrap gap-2">
                  {answer.suggestions.map((s) => (
                    <button key={s} onClick={() => onAsk(s)}
                      className="rounded-[7px] border border-line-strong bg-sunk px-2.5 py-[5px] text-left text-[13px] text-ink hover:border-edge hover:bg-hover">{s}</button>
                  ))}
                </div>
              )}
            </div>
          )}

          {redAnswer && (
            <div className="flex flex-wrap items-center gap-x-3 gap-y-2 rounded-md border border-bad/30 bg-bad-soft px-3 py-2.5 text-[13px] text-bad">
              <TriangleAlert size={15} className="shrink-0" />
              <span className="min-w-0 flex-1">Câu SQL vẫn vi phạm luật kiểm định sau khi tự sửa nên con số dễ sai. Lý do ở phần Phát hiện bên dưới.</span>
              {!revealed && <Button size="sm" onClick={() => setRevealed(true)}>Vẫn xem kết quả</Button>}
            </div>
          )}
          {run.status === "answered" && answer && revealed && (
            <div className="flex flex-col gap-3.5">
              {answer.headline && (
                <div className="flex flex-wrap items-baseline gap-x-2.5 gap-y-1">
                  <span className={cx("font-mono text-[40px] font-medium leading-[1.1] tracking-[-0.02em]", HEADLINE_TONE[verdict ?? ""] ?? "text-ink")}>{num}</span>
                  {unit && <span className="text-[16px] text-faint">{unit}</span>}
                  {answer.headline_note && <span className="text-[13px] text-dim">{answer.headline_note}</span>}
                </div>
              )}
              {/* con số đã hiện to ở trên: bỏ ": <số>" khỏi câu diễn giải ("Doanh thu gộp tháng 7/2018.") */}
              <p className="text-pretty text-[14px] leading-[1.6] text-ink-2">{answer.headline ? answer.text.replace(`: ${answer.headline}`, "") : answer.text}</p>
              {!!answer.points?.length && (
                <ul className="flex list-disc flex-col gap-1.5 pl-5 text-[14px] leading-[1.55] text-ink-2 marker:text-faint">
                  {answer.points.map((p) => <li key={p}>{p}</li>)}
                </ul>
              )}
            </div>
          )}

          {recon && recon.status === "mismatch" && (
            <div className="flex items-start gap-2 rounded-md border border-warn/30 bg-warn-soft px-3 py-2 text-[13px] text-warn">
              <Scale size={15} className="mt-0.5 shrink-0" />
              <span>Đối chiếu với SQL chuẩn cùng bộ lọc: <b>lệch tới {(recon.max_diff_pct ?? 0).toLocaleString("vi-VN", { maximumFractionDigits: 1 })}%</b>{recon.missing_keys?.length ? `, thiếu/thừa ${recon.missing_keys.length} nhóm` : ""}. Xem SQL chuẩn ở tab SQL.</span>
            </div>
          )}
          {recon && recon.status === "match" && <p className="flex items-center gap-1.5 text-[12.5px] text-good"><Scale size={13} />Đối chiếu với SQL chuẩn cùng bộ lọc: khớp ({recon.rows_compared} nhóm).</p>}

          {isSql && run.status === "checked" && verdict === "red" && run.result && (
            <p className="rounded-md bg-bad-soft px-3 py-2 text-[13px] text-bad">Câu SQL có lỗi cấu trúc. Kết quả bên dưới chỉ để tham khảo, chưa nên dùng.</p>
          )}
          {run.masked_columns && run.masked_columns.length > 0 && (
            <p className="flex items-center gap-1.5 text-[12.5px] text-faint"><EyeOff size={13} />Cột {run.masked_columns.join(", ")} là dữ liệu cá nhân nên được thay bằng {run.result?.alias ?? "Đối tượng"} 1, 2… theo thứ tự trong kết quả.</p>
          )}
          {(run.status === "answered" || run.status === "replied") && !compact && revealed && (
            answer?.charts_pending ? <ChartPending /> : <Charts charts={answer?.charts} />
          )}
          {(run.status === "answered" || run.status === "checked") && !compact && revealed && <ResultView run={run} />}

        </div>

        {(assumptions.length > 0 || (alts.length > 0 && onAskWith)) && (
          <div className="flex flex-col gap-3 border-t border-line px-[18px] py-3.5">
            <div className="flex flex-wrap items-center justify-between gap-3">
              {assumptions.length > 0 && (
                <button onClick={() => setShowAssume(!showAssume)} aria-expanded={showAssume}
                  className="flex items-center gap-1.5 whitespace-nowrap text-[13px] text-ink-2 hover:text-ink">
                  <ChevronRight size={12} strokeWidth={2.4} className={cx("transition-transform", showAssume && "rotate-90")} />
                  Giả định
                </button>
              )}
              {alts.length > 0 && onAskWith && (
                <span className="ml-auto flex flex-wrap items-center gap-2 text-[12px] text-faint">
                  “{run.interpretation?.matched_text}” cũng có thể là
                  {alts.map((a) => (
                    <button key={a.id} onClick={() => onAskWith(run.question, a.id)}
                      className="whitespace-nowrap rounded-[7px] border border-line-strong bg-sunk px-2.5 py-[5px] text-[12px] text-ink hover:border-edge hover:bg-hover">{a.name_vi}</button>
                  ))}
                </span>
              )}
            </div>
            {showAssume && (
              <ol className="flex list-decimal flex-col gap-1.5 rounded-lg bg-paper py-2.5 pl-8 pr-3.5 text-[13px] leading-normal text-ink-2">
                {assumptions.map((a) => <li key={a}>{a}</li>)}
              </ol>
            )}
          </div>
        )}

        {run.metric_hint && <MetricHintBar run={run} onChange={onChange} />}

        <footer className="flex flex-wrap items-center gap-x-3 gap-y-2 border-t border-line px-[18px] py-2.5">
          {run.attempts.length > 0 && (
            <button onClick={() => setChecksOpen(!checksOpen)} aria-expanded={checksOpen}
              className="flex items-center gap-1.5 whitespace-nowrap text-[13px] text-ink-2 hover:text-ink">
              <ChevronRight size={12} strokeWidth={2.4} className={cx("transition-transform", checksOpen && "rotate-90")} />
              Phiếu kiểm
            </button>
          )}
          {run.attempts.length > 0 && <AttemptChips attempts={run.attempts} active={active} onSelect={(i) => { setActive(i); setChecksOpen(true); }} />}
          <div className="ml-auto flex items-center gap-1.5 text-[12px] text-faint">
            {run.usage && <span className="mr-1 flex gap-3 whitespace-nowrap font-mono text-[11.5px] text-dim">
              <span>{run.usage.llm === "none" || !run.usage.llm ? "không gọi LLM" : run.usage.model && run.usage.model !== "-" ? run.usage.model : run.usage.llm}</span>
              <span>{run.usage.latency_ms.toLocaleString("vi-VN")} ms</span></span>}
            {onFollowUp && run.input_kind === "question" && run.metric && (
              <button onClick={() => onFollowUp(run)} title="Hỏi tiếp" aria-label="Hỏi tiếp"
                className="grid size-[30px] place-items-center rounded-md text-muted hover:bg-hover hover:text-ink"><CornerUpLeft size={15} /></button>
            )}
            {run.result && (
              <button onClick={downloadCsv} title="Tải CSV" aria-label="Tải CSV"
                className="grid size-[30px] place-items-center rounded-md text-muted hover:bg-hover hover:text-ink"><Download size={15} /></button>
            )}
            {run.input_kind === "question" && run.status === "answered" && (
              run.feedback ? <span className="pl-1">{run.feedback.correct ? "Bạn đánh dấu: đúng" : "Bạn đánh dấu: sai"}</span> : (
                <>
                  <button disabled={busy} onClick={() => sendFeedback(true)} className="grid size-[30px] place-items-center rounded-md text-faint hover:bg-hover hover:text-good" title="Số này đúng" aria-label="Số này đúng"><ThumbsUp size={14} /></button>
                  <button disabled={busy} onClick={() => sendFeedback(false)} className="grid size-[30px] place-items-center rounded-md text-faint hover:bg-hover hover:text-bad" title="Số này sai" aria-label="Số này sai"><ThumbsDown size={14} /></button>
                </>
              )
            )}
          </div>
        </footer>

        {run.attempts.length > 0 && checksOpen && (
          <section className="border-t border-line bg-panel">
            <div className="flex flex-wrap items-center gap-1 border-b border-line px-2.5" role="tablist">
              {([["lineage", "Lineage"], ["checks", checksLabel], ["sql", "SQL"], ["trace", "Trace"]] as [Tab, string][]).map(([k, label]) => (
                <button key={k} role="tab" aria-selected={tab === k} onClick={() => setTab(k)}
                  className={cx("h-9 whitespace-nowrap px-2 text-[13px]", tab === k ? "text-ink shadow-[inset_0_-2px_0_var(--color-accent)]" : "text-faint hover:text-ink-2")}>
                  {label}
                </button>
              ))}
              <span className="ml-auto whitespace-nowrap pr-1.5 text-[12px] text-dim">kiểm trong {(shown?.verification.elapsed_ms ?? 0).toLocaleString("vi-VN")} ms</span>
            </div>
            <div className={cx(tab === "sql" ? "p-4" : tab === "lineage" ? "p-4" : "px-4 pb-3 pt-1.5")}>
              {tab === "lineage" && (graph ? <div className="flex flex-col gap-4"><LineageGraph graph={graph} /><GraphLegend /></div>
                : <p className="text-[13px] text-muted">Không dựng được lineage cho câu SQL này.</p>)}
              {tab === "checks" && shown && <AttemptDetail attempt={shown} previous={active > 0 ? run.attempts[active - 1] : undefined} />}
              {tab === "sql" && shown && (
                <div className="flex flex-col gap-2">
                  {active > 0 && <p className="text-[12px] text-faint">So với lần {active - 1}: dòng xanh là thêm, dòng đỏ gạch là bỏ.</p>}
                  <SqlView sql={shown.sql} previous={active > 0 ? run.attempts[active - 1].sql : undefined}
                    highlight={shown.verification.findings.map((f) => f.evidence).filter((e) => e && e.length < 80)} />
                  {recon?.reference_sql && active === last && (
                    <details className="text-[12.5px]"><summary className="cursor-pointer text-faint">SQL chuẩn dùng để đối chiếu</summary>
                      <div className="mt-2"><SqlView sql={recon.reference_sql} previous={shown.sql} maxHeight={260} /></div></details>
                  )}
                </div>
              )}
              {tab === "trace" && <TraceView run={run} />}
            </div>
          </section>
        )}
      </article>
    </div>
  );
}
