import { X } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { useLocation, useNavigate } from "react-router-dom";
import { num, progressOf, type SourceState, type SyncRun, useSource } from "../sources";
import { CancelSyncButton } from "./CancelSync";
import { Button, cx, ErrorNote } from "./ui";

/* Theo dõi lần đồng bộ đầu của nguồn vừa kết nối, kể cả khi người dùng rời trang Kết nối:
 * lưu id nguồn trong localStorage; `seen` = người dùng đã thấy màn hình hoàn tất. */
const KEY = "lvda.firstSync";
const EVENT = "lvda:first-sync";
type Tracked = { id: number; seen: boolean };

export function readTracked(): Tracked | null {
  try {
    const v = JSON.parse(localStorage.getItem(KEY) ?? "null");
    return v && typeof v.id === "number" ? { id: v.id, seen: !!v.seen } : null;
  } catch { return null; }
}
function writeTracked(t: Tracked | null) {
  if (t) localStorage.setItem(KEY, JSON.stringify(t)); else localStorage.removeItem(KEY);
  window.dispatchEvent(new Event(EVENT));
}
export const trackFirstSync = (id: number) => writeTracked({ id, seen: false });
export const markFirstSyncSeen = (id: number) => { if (readTracked()?.id === id) writeTracked({ id, seen: true }); };
export const firstSyncPath = (id: number) => `/sources/connect?copy=${id}`;

function useTracked() {
  const [t, setT] = useState(readTracked);
  useEffect(() => {
    const on = () => setT(readTracked());
    window.addEventListener(EVENT, on);
    window.addEventListener("storage", on);
    return () => { window.removeEventListener(EVENT, on); window.removeEventListener("storage", on); };
  }, []);
  return t;
}

/** Lần chạy đầu của nguồn: ưu tiên lần đang chạy. */
export function initialRun(state: SourceState | null): SyncRun | null {
  if (!state) return null;
  if (state.running?.trigger === "initial") return state.running;
  return state.runs.find((r) => r.trigger === "initial") ?? state.running ?? state.runs[0] ?? null;
}

const fmtElapsed = (s: number) => (s < 60 ? `${s} giây` : `${Math.floor(s / 60)} phút ${s % 60} giây`);
const fmtEta = (s: number) => (s < 60 ? `${Math.max(1, s)} giây` : s < 3600 ? `${Math.ceil(s / 60)} phút` : `${(s / 3600).toFixed(1).replace(".", ",")} giờ`);
const COLS = 40;

const CheckPath = ({ stroke, width = 1.8 }: { stroke: string; width?: number }) => (
  <path d="M2.5 6.2l2.3 2.3 4.7-4.8" fill="none" stroke={stroke} strokeWidth={width} strokeLinecap="round" strokeLinejoin="round" />
);

/** Màn hình Đồng bộ lần đầu: số bảng xong, lưới ô (mỗi ô một bảng), bảng đang chép, danh sách từng bảng; xong thì hoạt cảnh hoàn tất. */
export function FirstSyncView({ dbId, run, from, celebrate, onAsk, onMetrics, onSource }: {
  dbId: number; run: SyncRun; from: string; celebrate: boolean; onAsk: () => void; onMetrics: () => void; onSource: () => void;
}) {
  const p = progressOf(run);
  const done = run.status !== "running";
  const failed = p.rows.filter((r) => r.state === "failed");
  const copied = p.rows.filter((r) => r.state === "done").length; // bảng đã chép xong, không tính bảng chờ hay bảng lỗi
  const cur = p.rows.find((r) => r.state === "running");
  const [list, setList] = useState(false);
  const showList = list || (done && failed.length > 0);
  const elapsed = Math.max(0, Math.round(((run.finished_at ? new Date(run.finished_at).getTime() : Date.now()) - new Date(run.started_at).getTime()) / 1000));
  const stopped = run.status === "failed" || run.status === "cancelled";
  const tone = stopped ? (run.status === "failed" ? "var(--color-bad)" : "var(--color-warn)") : failed.length ? "var(--color-warn)" : "var(--color-teal)";
  const anim = (a: string) => (celebrate ? a : "none");

  return (
    <div className="mx-auto w-full max-w-[640px] pb-12 pt-8">
      <div className="flex items-baseline justify-between gap-4 text-[13px] text-muted">
        <span className="whitespace-nowrap uppercase tracking-[.06em]">Đồng bộ lần đầu</span>
        <span className="truncate font-mono text-[12px]">{from} → kho LVDA</span>
      </div>

      {!done ? (
        <>
          <div className="mt-5 flex items-baseline gap-3 font-mono">
            <span className="num text-[56px] font-medium leading-none tracking-[-.03em]">{p.done}</span>
            <span className="text-[20px] text-dim">/ {p.rows.length || "…"} bảng</span>
          </div>
          <div className="mt-3 text-[14px] text-muted">
            <span className="num font-mono text-ink-2">{num(p.read)}</span> dòng, {p.eta != null ? `còn khoảng ${fmtEta(p.eta)}` : "đang ước tính thời gian"}
          </div>
        </>
      ) : (
        <div className="mt-5 flex items-center gap-[18px]">
          <svg width="56" height="56" viewBox="0 0 56 56" className="lv-anim shrink-0" aria-hidden>
            <circle cx="28" cy="28" r="26" fill="none" stroke={tone} strokeWidth="2"
              style={{ ["--len" as string]: 164, strokeDasharray: 164, animation: anim("lv-draw .7s ease both") }} />
            {stopped
              ? <path d="M20 20l16 16M36 20L20 36" fill="none" stroke={tone} strokeWidth="2.5" strokeLinecap="round"
                  style={{ ["--len" as string]: 46, strokeDasharray: 46, animation: anim("lv-draw .4s .55s ease both") }} />
              : <path d="M17 29l7.5 7.5L40 21" fill="none" stroke={tone} strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round"
                  style={{ ["--len" as string]: 40, strokeDasharray: 40, animation: anim("lv-draw .4s .55s ease both") }} />}
          </svg>
          <div className="lv-anim min-w-0" style={{ animation: anim("lv-fade-up .5s .3s ease both") }}>
            <div className="text-[30px] font-semibold tracking-[-.01em]">
              {run.status === "failed" ? "Đồng bộ thất bại" : run.status === "cancelled" ? "Đã hủy đồng bộ"
                : failed.length ? `Xong, ${failed.length} bảng lỗi` : "Đã đồng bộ xong"}
            </div>
            <div className="mt-1.5 text-[14px] text-muted">
              <span className="num font-mono text-ink-2">{copied}</span> bảng,{" "}
              <span className="num font-mono text-ink-2">{num(p.read)}</span> dòng trong {fmtElapsed(elapsed)}
            </div>
          </div>
        </div>
      )}

      {run.error && <div className="mt-4"><ErrorNote>{run.error}</ErrorNote></div>}

      {p.rows.length > 0 ? (
        <div className="mt-9 grid gap-1" style={{ gridTemplateColumns: `repeat(${COLS}, minmax(0, 1fr))` }} aria-hidden>
          {p.rows.map((r, i) => {
            const delay = ((i % COLS) + Math.floor(i / COLS)) * 16;
            const ok = r.state === "done";
            return (
              <div key={r.table} title={r.table}
                className={cx("lv-anim aspect-square rounded-[2px]",
                  r.state === "failed" ? "bg-bad" : r.state === "running" ? "lv-pulse bg-accent" : ok ? (done ? "bg-teal" : "bg-accent") : "bg-raised")}
                style={done && ok && celebrate ? { animation: `lv-wave .9s ${delay}ms ease both` } : undefined} />
            );
          })}
        </div>
      ) : !done && <p className="mt-9 text-[13px] text-muted">Đang chuẩn bị danh sách bảng…</p>}

      {!done && cur && (
        <>
          <div className="mt-7 flex items-center gap-3 font-mono text-[13px]">
            <span className="size-3 shrink-0 animate-spin rounded-full border-[1.5px] border-line-strong border-t-accent" aria-hidden />
            <span className="min-w-0 flex-1 truncate">{cur.table}</span>
            <span className="num shrink-0 text-muted">{num(cur.read)} / ~{num(cur.total)}</span>
          </div>
          <div className="mt-2.5 h-0.5 overflow-hidden rounded bg-line">
            <div className="h-full bg-accent transition-[width] duration-500" style={{ width: `${cur.total ? Math.min(100, (cur.read / cur.total) * 100) : 0}%` }} />
          </div>
        </>
      )}

      {done && (
        <div className="lv-anim mt-8 flex flex-col gap-3" style={{ animation: anim("lv-fade-up .5s .9s ease both") }}>
          {!stopped && <p className="max-w-[560px] text-[13.5px] leading-[1.6] text-muted">
            Bạn có muốn nhập chỉ số chuẩn không? Câu trả lời theo chỉ số được gắn Xanh. Chưa có chỉ số vẫn hỏi được, câu trả lời cao nhất là Vàng.
          </p>}
          <div className="flex flex-wrap gap-2.5">
            {!stopped && <Button variant="primary" onClick={onAsk}>Tiếp tục với chatbot →</Button>}
            {!stopped && <Button onClick={onMetrics}>Thêm chỉ số</Button>}
            <Button variant="ghost" onClick={onSource}>Xem nguồn</Button>
          </div>
        </div>
      )}

      {(!done || failed.length > 0) && (
        <div className="mt-9 flex flex-wrap items-center justify-between gap-4 border-t border-line pt-4 text-[13px] text-muted">
          <span>{done ? "Bảng lỗi có thể chép lại ở trang nguồn." : "Có thể chuyển trang. Khi xong sẽ có thông báo."}</span>
          <span className="flex items-center gap-4">
            {!done && <CancelSyncButton dbId={dbId} />}
            {!(done && failed.length) && (
              <button type="button" onClick={() => setList(!list)} aria-expanded={showList} className="whitespace-nowrap font-medium text-ink-2 hover:text-ink">
                {list ? "Ẩn danh sách" : "Xem từng bảng"}
              </button>
            )}
          </span>
        </div>
      )}

      {showList && (
        <ul className="lv-fade-up scroll-thin mt-2 max-h-[360px] overflow-auto">
          {p.rows.map((r) => (
            <li key={r.table} className="grid grid-cols-[14px_minmax(0,1fr)_auto_64px] items-center gap-3 border-b border-line-soft py-[7px] font-mono text-[12px]">
              <span className={cx("size-1.5 rounded-full",
                r.state === "failed" ? "bg-bad" : r.state === "waiting" ? "bg-raised" : r.state === "done" && done ? "bg-teal" : "bg-accent")} />
              <span className="min-w-0">
                <span className={cx("block truncate", r.state === "waiting" ? "text-dim" : "text-ink-2")}>{r.table}</span>
                {r.error && <span className="block truncate font-sans text-[11.5px] text-bad" title={r.error}>{r.error}</span>}
              </span>
              <span className="num text-muted">
                {r.state === "done" ? num(r.read) : r.state === "running" ? `${num(r.read)} / ~${num(r.total)}` : `~${num(r.total)}`}
              </span>
              <span className={cx("text-right font-sans",
                r.state === "failed" ? "text-bad" : r.state === "running" ? "text-accent" : r.state === "done" ? "text-muted" : "text-dim")}>
                {r.state === "failed" ? "Lỗi" : r.state === "running" ? "Đang chép" : r.state === "done" ? "Xong" : "Chờ"}
              </span>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

/** Thông báo nổi góc dưới phải khi người dùng ở trang khác: vòng tiến độ lúc đang chạy, thẻ hoàn tất khi xong. Bấm để quay lại. */
export function FirstSyncToast() {
  const t = useTracked();
  const loc = useLocation();
  const nav = useNavigate();
  const { state, error } = useSource(t?.id ?? null, !!t);
  const run = initialRun(state);
  const running = run?.status === "running";
  const p = run ? progressOf(run) : null;
  const failed = p ? p.rows.filter((r) => r.state === "failed").length : 0;

  // nguồn đã bị xóa, hoặc đã xem màn hình hoàn tất: thôi theo dõi
  useEffect(() => {
    if (!t) return;
    if (error) writeTracked(null);
    else if (t.seen && run && !running) writeTracked(null);
  }, [t, error, run, running]);

  // tiêu đề tab báo tiến độ, để thấy được cả khi đang ở tab trình duyệt khác
  const baseTitle = useRef(document.title);
  useEffect(() => {
    if (!t || !run) return;
    if (running) document.title = `(${p?.pct ?? 0}%) Đồng bộ | LVDA`;
    else if (!t.seen) document.title = "✓ Đồng bộ xong | LVDA";
    else document.title = baseTitle.current;
  }, [t, run, running, p?.pct]);
  useEffect(() => () => { document.title = baseTitle.current; }, []);

  const onPage = !!t && loc.pathname === "/sources/connect" && new URLSearchParams(loc.search).get("copy") === String(t.id);
  if (!t || !run || !p || onPage) return null;
  const open = () => nav(firstSyncPath(t.id));

  if (running) {
    const C = 56.55;
    return (
      <button type="button" onClick={open} aria-label={`Đang đồng bộ ${state?.name ?? ""} ${p.pct}%, bấm để xem`}
        className="lv-fade-up fixed bottom-6 right-6 z-50 flex items-center gap-3 rounded-full border border-line-strong bg-surface py-2.5 pl-3 pr-4 text-[13px] font-medium text-ink shadow-[0_8px_24px_rgba(0,0,0,.4)] hover:border-edge-hover">
        <svg width="22" height="22" viewBox="0 0 22 22" className="-rotate-90" aria-hidden>
          <circle cx="11" cy="11" r="9" fill="none" stroke="var(--color-line-strong)" strokeWidth="2.5" />
          <circle cx="11" cy="11" r="9" fill="none" stroke="var(--color-accent)" strokeWidth="2.5" strokeLinecap="round"
            strokeDasharray={C} strokeDashoffset={C * (1 - p.pct / 100)} className="transition-[stroke-dashoffset] duration-500" />
        </svg>
        <span>Đang đồng bộ</span>
        <span className="num font-mono text-muted">{p.pct}%</span>
      </button>
    );
  }
  if (t.seen) return null;

  const bad = run.status === "failed";
  const cancelled = run.status === "cancelled";
  const color = bad ? "var(--color-bad)" : cancelled || failed ? "var(--color-warn)" : "var(--color-teal)";
  const copied = p.rows.filter((r) => r.state === "done").length;
  return (
    <div role="status" style={{ borderColor: `color-mix(in oklab, ${color} 45%, transparent)` }}
      className="lv-toast-in fixed bottom-6 right-6 z-50 flex w-[360px] items-center rounded-xl border bg-surface shadow-[0_12px_32px_rgba(0,0,0,.5)]">
      <button type="button" onClick={open} className="flex min-w-0 flex-1 items-center gap-3.5 p-4 text-left">
        <span className="lv-pop grid size-8 shrink-0 place-items-center rounded-full [animation-delay:.2s]" style={{ background: color }} aria-hidden>
          {bad || cancelled
            ? <X size={15} strokeWidth={2.6} className="text-paper" />
            : <svg width="14" height="14" viewBox="0 0 12 12"><CheckPath stroke="var(--color-paper)" /></svg>}
        </span>
        <span className="min-w-0 flex-1">
          <span className="block text-[14px] font-semibold">
            {bad ? "Đồng bộ lần đầu thất bại" : cancelled ? "Đã hủy đồng bộ lần đầu"
              : failed ? `Đồng bộ lần đầu xong, ${failed} bảng lỗi` : "Đồng bộ lần đầu đã xong"}
          </span>
          <span className="mt-0.5 block truncate text-[12px] text-muted">
            {state?.name ? `${state.name}: ` : ""}{copied} bảng, {num(p.read)} dòng
          </span>
        </span>
        <span className="text-[13px] font-medium" style={{ color }}>Xem →</span>
      </button>
      <button type="button" onClick={() => markFirstSyncSeen(t.id)} aria-label="Đóng thông báo" className="mr-2 rounded p-1.5 text-faint hover:bg-hover hover:text-ink">
        <X size={14} />
      </button>
    </div>
  );
}
