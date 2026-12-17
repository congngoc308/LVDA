import { Check, ChevronRight, Clock, History, Search, X } from "lucide-react";
import { type ReactNode, useCallback, useEffect, useRef, useState } from "react";
import { useLocation, useNavigate, useParams } from "react-router-dom";
import { api, ApiError, apiStream } from "../api";
import { AnswerCard } from "../components/AnswerCard";
import { HistoryItem, HistoryMenu, historyValue, historyVerdict, RenameBox } from "../components/HistoryItem";
import { Composer, type ComposerHandle } from "../components/Composer";
import { cx, ErrorNote, SignalBars, timeAgo, VERDICT_META, VERDICT_TONE } from "../components/ui";
import { LLM_CHANGED, useLlmStatus } from "../llmStatus";
import { useSession } from "../session";
import type { ConversationLite, MetricLite, Run } from "../types";
import MetricsPage from "./Metrics";
import SettingsPage from "./Settings";

// câu mẫu theo nhóm; chấm màu chỉ để mắt dễ phân nhóm
const QUESTIONS: [string, string, string][] = [
  ["Doanh thu tháng 3/2018 là bao nhiêu?", "Doanh thu", "var(--color-accent)"],
  ["Doanh thu theo loại thanh toán năm 2017", "Doanh thu", "var(--color-cyan)"],
  ["Số khách hàng theo bang quý 2/2018", "Khách hàng", "var(--color-warn)"],
  ["Tỉ lệ giao trễ theo tháng năm 2018", "Vận hành", "var(--color-bad)"],
  ["Điểm đánh giá trung bình", "Đánh giá", "var(--color-warn)"],
  ["Doanh thu gộp lấy từ đâu?", "Lineage", "var(--color-pink)"],
];
const SQLS = [
  { label: "Join nhân dòng", tag: "Nhân dòng do join", sql: "SELECT p.payment_type, SUM(i.price + i.freight_value) AS gmv\nFROM mart.fct_order_items i\nJOIN mart.fct_orders o ON o.order_id = i.order_id\nJOIN mart.fct_payments p ON p.order_id = o.order_id\nWHERE o.order_status = 'delivered'\nGROUP BY p.payment_type" },
  { label: "Đếm sai khóa khách", tag: "Sai khóa thực thể", sql: "SELECT o.customer_state, COUNT(DISTINCT o.customer_id) AS customers\nFROM mart.fct_orders o\nGROUP BY o.customer_state" },
  { label: "Join theo mã vùng", tag: "Đường join chưa khai báo", sql: "SELECT g.state, COUNT(*) AS n\nFROM mart.dim_customers c\nJOIN mart.dim_geolocation g ON g.zip_code_prefix = c.zip_code_prefix\nGROUP BY g.state" },
];
const KIND_COLOR: Record<string, string> = {
  "Chỉ số": "var(--color-accent)", "Tổng hợp": "var(--color-cyan)", "Xếp hạng": "var(--color-warn)", "Đếm": "var(--color-teal)", "Lineage": "var(--color-pink)",
};
interface Starters { questions: { q: string; kind: string }[]; sqls: { label: string; tag: string; title: string; sql: string }[] }
const NEED_KEY = "need-llm-key";
// giai đoạn backend báo qua /ask/stream (lvda.obs.STAGES): bước đang sáng là bước đang chạy thật, không chạy theo đồng hồ
const STEPS = ["Hiểu câu hỏi", "Viết SQL", "Kiểm định", "Chạy truy vấn"];

const WAITING = ["Đang hiểu câu hỏi", "Đang viết SQL", "Đang kiểm định", "Đang chạy truy vấn"];
const LONG_S = 30;  // bằng ngân sách một lượt của backend: quá mức này thì báo lâu hơn thường lệ
const secs = (ms: number) => `${(ms / 1000).toLocaleString("vi-VN", { maximumFractionDigits: 1 })} giây`;

export interface PendingState { text: string; step: number; startedAt: number; stageAt: number[]; about: { title: string; sub?: string | null } | null; verdict: string | null }

/** Thẻ trả lời ở dạng khung chờ ngay khi gửi: thanh bốn đoạn trên mép cho biết đang ở bước nào, tên kết quả hiện khi đã hiểu câu,
 *  dấu phán quyết bật ra khi kiểm xong (trước khi có số). Tên bước và thời gian từng bước ẩn sau “Xem các bước”. */
function Pending({ p, initial }: { p: PendingState; initial: string }) {
  const [now, setNow] = useState(Date.now());
  const [open, setOpen] = useState(false);
  useEffect(() => { const t = setInterval(() => setNow(Date.now()), 1000); return () => clearInterval(t); }, []);
  const elapsed = now - p.startedAt;
  const sealed = p.verdict && p.step >= 3;
  const meta = VERDICT_META[p.verdict ?? ""] ?? VERDICT_META.unchecked;
  return (
    <div className="flex flex-col gap-4" aria-live="polite">
      <div className="flex items-start justify-end gap-3 pb-2 pt-4">
        <div className="max-w-[70%] rounded-xl bg-raised px-4 py-3 text-[15px] leading-normal">{p.text}</div>
        <div className="grid size-8 shrink-0 place-items-center rounded-full bg-raised text-[13px] font-semibold" aria-hidden>{initial}</div>
      </div>
      <article className="lv-rise overflow-hidden rounded-2xl border border-line bg-surface" aria-busy="true">
        <div className="lv-seg" aria-hidden>
          {STEPS.map((s, i) => <span key={s} className={i < p.step ? "d" : i === p.step ? "n" : ""}>{i === p.step && <i key={p.step} />}</span>)}
        </div>
        <div className="flex items-start gap-3.5 px-5 pt-[18px]">
          {p.about ? (
            <div key="about" className="lv-rise flex min-w-0 flex-1 flex-col gap-[3px]">
              <span className="truncate text-[14.5px] font-semibold" title={p.about.title}>{p.about.title}</span>
              {p.about.sub && <span className="text-[12.5px] text-faint">{p.about.sub}</span>}
            </div>
          ) : (
            <div className="flex flex-1 flex-col gap-1.5" aria-hidden><span className="lv-sk h-[15px] w-[140px]" /><span className="lv-sk h-[11px] w-[210px]" /></div>
          )}
          {sealed ? (
            <span className={cx("lv-seal-pop inline-flex h-7 shrink-0 items-center gap-2 whitespace-nowrap rounded-lg border border-current/35 bg-current/10 pl-2.5 pr-3 text-[12px] font-semibold", VERDICT_TONE[p.verdict!] ?? "text-muted")}>
              <SignalBars verdict={p.verdict} />{meta.label}
            </span>
          ) : (
            <span className="inline-flex h-7 shrink-0 items-center gap-2 whitespace-nowrap rounded-lg border border-dashed border-accent/40 pl-2.5 pr-3 text-[12px] font-semibold text-accent">
              <SignalBars scan />{WAITING[p.step] ?? WAITING[0]}
            </span>
          )}
        </div>
        <div className="flex flex-col gap-3.5 px-5 pb-5 pt-4" aria-hidden>
          <span className="lv-sk h-11 w-[280px] max-w-full rounded-lg" /><span className="lv-sk h-3 w-[78%]" /><span className="lv-sk h-3 w-1/2" />
        </div>
        <div className="flex min-h-[44px] flex-wrap items-center gap-x-3.5 gap-y-2 border-t border-line py-2 pl-5 pr-3 text-[12.5px] text-faint">
          {elapsed / 1000 > LONG_S ? (
            <span className="inline-flex items-center gap-2 text-warn"><Clock size={14} />Lâu hơn thường lệ, {p.step >= 3 ? "truy vấn" : "agent"} vẫn đang chạy</span>
          ) : sealed && (
            <span className="inline-flex items-center gap-2 text-accent"><SignalBars scan />Đang chạy truy vấn</span>
          )}
          <span className="num">{Math.floor(elapsed / 1000)} giây</span>
          <button onClick={() => setOpen(!open)} aria-expanded={open}
            className={cx("ml-auto inline-flex h-7 items-center gap-1.5 rounded-[7px] px-2.5 transition-colors hover:bg-hover hover:text-ink", open ? "text-ink" : "text-muted")}>
            {open ? "Ẩn các bước" : "Xem các bước"}<ChevronRight size={11} strokeWidth={2.5} className={cx("transition-transform", open && "rotate-90")} />
          </button>
        </div>
        {open && (
          <ol className="flex flex-col border-t border-line-soft px-5 pb-3.5 pt-1.5">
            {STEPS.map((s, i) => (
              <li key={s} className={cx("grid grid-cols-[18px_minmax(0,1fr)_auto] items-center gap-2.5 py-[7px] text-[13px]",
                i < p.step ? "text-ink-2" : i === p.step ? "font-medium text-ink" : "text-dim")}>
                {i < p.step ? <Check size={15} strokeWidth={2.4} className="text-accent" /> : i === p.step ? <SignalBars scan className="text-accent" /> : <span className="h-0.5 w-3 rounded-sm bg-line-strong" />}
                {s}
                <span className="num text-[12px] font-normal text-faint">
                  {i < p.step ? secs((p.stageAt[i + 1] ?? now) - (p.stageAt[i] ?? p.startedAt)) : i === p.step ? "đang chạy" : "chờ"}
                </span>
              </li>
            ))}
          </ol>
        )}
      </article>
    </div>
  );
}

type ConfigSection = "metrics" | "settings";

/** Cấu hình agent nằm trong tab Hỏi & kiểm: chỉ số (định nghĩa chuẩn để kiểm) và, với engineer, luật, mô hình, giới hạn, truy vấn mẫu. */
function AgentConfig({ open, section, engineer, onSection, onClose }: {
  open: boolean; section: ConfigSection; engineer: boolean; onSection: (s: ConfigSection) => void; onClose: () => void;
}) {
  useEffect(() => {
    if (!open) return;
    // đang mở một hộp thoại (sửa YAML, chi tiết chỉ số) thì Esc để hộp thoại đó tự đóng
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && !document.querySelector("[role=dialog], [data-drawer]") && onClose();
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open, onClose]);
  if (!open) return null;
  const tabs: [ConfigSection, string][] = [["metrics", "Chỉ số"], ...(engineer ? [["settings", "Luật, mô hình & giới hạn"] as [ConfigSection, string]] : [])];
  return (
    <div className="fixed inset-0 z-30 flex justify-end">
      <div className="absolute inset-0 bg-[rgba(5,6,8,0.6)]" onClick={onClose} />
      <div role="region" aria-label="Cấu hình agent" className="relative grid h-full w-[min(1000px,94vw)] grid-rows-[auto_minmax(0,1fr)] border-l border-line-strong bg-surface">
        <div className="flex items-end gap-6 border-b border-line pl-7 pr-4">
          <span className="whitespace-nowrap pb-4 pt-[18px] text-[14px] font-semibold">Cấu hình agent</span>
          <div className="flex min-w-0 flex-1 gap-1" role="tablist">
            {tabs.map(([k, label]) => (
              <button key={k} role="tab" aria-selected={section === k} onClick={() => onSection(k)}
                className={cx("h-11 whitespace-nowrap px-2.5 text-[13px]", section === k ? "text-ink shadow-[inset_0_-2px_0_var(--color-accent)]" : "text-faint hover:text-ink-2")}>{label}</button>
            ))}
          </div>
          <button onClick={onClose} title="Đóng" aria-label="Đóng" className="mb-3 grid size-[30px] shrink-0 place-items-center rounded-md text-muted hover:bg-line hover:text-ink"><X size={15} /></button>
        </div>
        <div className="flex min-h-0 min-w-0 flex-col overflow-hidden">
          {!engineer && <p className="border-b border-line bg-sunk px-7 py-2 text-[12.5px] text-faint">Bạn có quyền xem. Sửa định nghĩa chỉ số cần engineer.</p>}
          <div className="min-h-0 flex-1">{section === "settings" && engineer ? <SettingsPage /> : <MetricsPage />}</div>
        </div>
      </div>
    </div>
  );
}

export default function Workbench() {
  const { db, user } = useSession();
  const { runId, metricId, convId } = useParams();
  const { pathname, state } = useLocation();
  const nav = useNavigate();
  const eng = db?.role === "engineer";
  // /metrics… và /settings mở panel cấu hình ngay trên màn hình hỏi, phiên hỏi vẫn giữ nguyên bên dưới
  const configOpen = pathname.startsWith("/metrics") || pathname.startsWith("/settings");
  const configSection: ConfigSection = pathname.startsWith("/settings") && eng ? "settings" : "metrics";
  const [feed, setFeed] = useState<Run[]>([]);
  // "Phiên mới": mở một cuộc hội thoại trống (không quay về trang đầu)
  const [fresh, setFresh] = useState(false);
  const [pend, setPend] = useState<PendingState | null>(null);
  const pending = pend?.text ?? null;
  const [error, setError] = useState<string | null>(null);
  const [history, setHistory] = useState<ConversationLite[]>([]);
  // cuộc hội thoại đang mở: mọi câu gửi kèm id này để bộ nhớ hội thoại biết câu mới nói về lượt nào
  const [conversationId, setConversationId] = useState<string | null>(null);
  const convRef = useRef<string | null>(null);
  const [focusRun, setFocusRun] = useState<string | null>(null);
  const [context, setContext] = useState<Run | null>(null);
  const [metrics, setMetrics] = useState<MetricLite[]>([]);
  const llm = useLlmStatus(db?.id);
  // warehouse không phải Olist mẫu: câu hỏi và SQL gợi ý dựng từ schema và chỉ số của chính database
  const [starters, setStarters] = useState<Starters | null>(null);
  const composer = useRef<ComposerHandle>(null);
  const bottom = useRef<HTMLDivElement>(null);

  const loadHistory = useCallback(() => {
    if (db) api<ConversationLite[]>(`/db/${db.id}/conversations?limit=40`).then(setHistory).catch(() => {});
  }, [db]);

  useEffect(() => { loadHistory(); }, [loadHistory]);
  useEffect(() => { if (db) api<MetricLite[]>(`/db/${db.id}/metrics`).then(setMetrics).catch(() => {}); }, [db, configOpen]);
  useEffect(() => {
    setStarters(null);
    if (db && !db.sample) api<Starters>(`/db/${db.id}/starters`).then(setStarters).catch(() => {});
  }, [db, metrics.length]);
  const openConversation = useCallback((cid: string, focus?: string) => {
    if (!db) return;
    api<{ id: string; runs: Run[] }>(`/db/${db.id}/conversations/${cid}`).then((c) => {
      convRef.current = c.id; setConversationId(c.id); setFeed(c.runs); setFresh(false);
      setFocusRun(focus ?? c.runs.at(-1)?.id ?? null);
    }).catch((e) => setError(e.message));
  }, [db]);
  useEffect(() => {
    // /c/:convId mở cả cuộc hội thoại; đang ở đúng cuộc đó (vừa hỏi xong) thì không tải lại
    if (convId && convId !== convRef.current) openConversation(convId);
  }, [convId, openConversation]);
  useEffect(() => {
    // link cũ /runs/:id: mở cuộc hội thoại chứa câu đó và cuộn tới đúng câu
    if (!db || !runId) return;
    api<Run>(`/db/${db.id}/runs/${runId}`).then((r) => {
      if (r.conversation_id) nav(`/c/${r.conversation_id}`, { replace: true, state: { focus: r.id } });
      else setFeed([r]);
    }).catch((e) => setError(e.message));
  }, [db, runId, nav]);
  useEffect(() => {
    const f = (state as { focus?: string } | null)?.focus;
    if (f && convId) { convRef.current = null; openConversation(convId, f); }
  }, [state, convId, openConversation]);
  useEffect(() => {
    if (focusRun) setTimeout(() => document.getElementById(`run-${focusRun}`)?.scrollIntoView({ behavior: "smooth", block: "start" }), 60);
  }, [focusRun]);
  const jump = (id: string) => {
    const el = document.getElementById(`run-${id}`);
    el?.scrollIntoView({ behavior: "smooth", block: "start" });
    el?.classList.add("lv-flash");
    setTimeout(() => el?.classList.remove("lv-flash"), 1400);
  };

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const tag = (e.target as HTMLElement).tagName;
      if (e.key === "/" && tag !== "TEXTAREA" && tag !== "INPUT" && tag !== "SELECT") { e.preventDefault(); composer.current?.focus(); }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  // đang chờ thì cuộn xuống ô chờ; có câu trả lời mới thì cuộn tới ĐẦU câu hỏi để thấy ngay con dấu và con số
  const lastId = feed.at(-1)?.id;
  useEffect(() => { if (pending) bottom.current?.scrollIntoView({ behavior: "smooth", block: "end" }); }, [pending]);
  useEffect(() => { if (lastId) document.getElementById(`run-${lastId}`)?.scrollIntoView({ behavior: "smooth", block: "start" }); }, [lastId]);
  const [historyOpen, setHistoryOpen] = useState(false);
  const [showAll, setShowAll] = useState(false);
  const histBox = useRef<HTMLDivElement>(null);
  // ô lịch sử thả xuống: bấm ra ngoài hoặc Esc thì đóng
  useEffect(() => {
    if (!historyOpen) return;
    const onDown = (e: MouseEvent) => !histBox.current?.contains(e.target as Node) && setHistoryOpen(false);
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && setHistoryOpen(false);
    window.addEventListener("mousedown", onDown);
    window.addEventListener("keydown", onKey);
    return () => { window.removeEventListener("mousedown", onDown); window.removeEventListener("keydown", onKey); };
  }, [historyOpen]);

  const ask = async (text: string, opts: { metricId: string | null; targetRunId?: string }) => {
    if (!db) return;
    setError(null);
    const started = Date.now();
    setPend({ text: text.length > 140 ? text.slice(0, 140) + "…" : text, step: 0, startedAt: started, stageAt: [started], about: null, verdict: null });

    try {
      const got: { run: Run | null } = { run: null };
      // cả cuộc hội thoại đi kèm: backend tự xác định câu này nói về lượt nào (bộ nhớ hội thoại). Nút “Hỏi tiếp” hay lượt
      // người dùng chọn thì gửi thẳng lượt đó (target_run_id). Luồng NDJSON báo giai đoạn đang chạy rồi trả câu trả lời
      await apiStream(`/db/${db.id}/ask/stream`, {
        question: text, conversation_id: conversationId, target_run_id: opts.targetRunId ?? context?.id ?? null,
        metric_id: opts.metricId,
      }, (ev) => {
        if (ev.type === "stage" && typeof ev.stage === "number") {
          const st = ev.stage, at = Date.now();
          // bước bị bỏ qua (đường chỉ số đi thẳng tới kiểm định) lấy cùng mốc, nên thời gian của nó là 0
          setPend((p) => p && { ...p, step: st, stageAt: [...p.stageAt, ...Array(Math.max(st + 1 - p.stageAt.length, 0)).fill(at)] });
        } else if (ev.type === "about" && typeof ev.title === "string" && ev.title) {
          const about = { title: ev.title, sub: typeof ev.sub === "string" ? ev.sub : null };
          setPend((p) => p && { ...p, about });
        } else if (ev.type === "verdict" && typeof ev.verdict === "string") {
          const verdict = ev.verdict;
          setPend((p) => p && { ...p, verdict });
        }
        else if (ev.type === "run") got.run = ev.run as Run;
        else if (ev.type === "error") throw new ApiError(Number(ev.status) || 500, String(ev.message ?? "Có lỗi xảy ra. Thử lại sau."), null);
      });
      const run = got.run;
      if (!run) throw new ApiError(500, "Không nhận được câu trả lời.", null);
      setFeed((f) => [...f, run]);
      setContext(null);
      if (run.conversation_id) {
        convRef.current = run.conversation_id;
        setConversationId(run.conversation_id);
        if (convId !== run.conversation_id) nav(`/c/${run.conversation_id}`, { replace: !!convId });
      }
      loadHistory();
      window.dispatchEvent(new Event("lvda:reviews-changed"));
    } catch (e) {
      if (e instanceof ApiError && e.status === 409 && e.message.includes("API key")) {
        setError(NEED_KEY);
        window.dispatchEvent(new Event(LLM_CHANGED));  // trạng thái LLM trên trang có thể đã cũ
      } else setError(e instanceof ApiError ? e.message : "Không gửi được câu hỏi.");
    } finally {
      setPend(null);
    }
  };

  // lỗi chưa cắm khóa: kèm nút mở thẳng phần cắm khóa
  const errorEl = error === NEED_KEY ? <>Chưa cắm API key LLM cho database này.{" "}
    <button type="button" onClick={() => nav("/settings#llm")} className="font-medium text-accent underline-offset-2 hover:underline">Cắm khóa ngay →</button></> : error;
  const replace = (r: Run) => setFeed((f) => f.map((x) => (x.id === r.id ? r : x)));
  const empty = feed.length === 0 && !pending && !fresh;

  const [histQuery, setHistQuery] = useState("");
  const [renaming, setRenaming] = useState<string | null>(null);
  const today = new Date().toDateString();
  const groups: { label: string; items: ConversationLite[] }[] = [];
  for (const h of history) {
    if (histQuery && !`${h.title ?? ""} ${h.question}`.toLowerCase().includes(histQuery.trim().toLowerCase())) continue;
    const d = new Date(h.updated_at);
    const label = h.pinned ? "Đã ghim"
      : d.toDateString() === today ? "Hôm nay" : d.toLocaleDateString("vi-VN", { day: "2-digit", month: "2-digit", year: "numeric" });
    const g = groups.find((x) => x.label === label) ?? (groups.push({ label, items: [] }), groups[groups.length - 1]);
    g.items.push(h);
  }
  // trang đầu: mỗi cuộc hội thoại một thẻ, 8 thẻ, "xem tất cả" mở hết ngay tại chỗ
  const distinct = history;
  const recent = showAll ? distinct : distinct.slice(0, 8);
  const historyList = (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className="shrink-0 px-1 pb-1 pt-1">
        <label className="flex h-8 items-center gap-2 rounded-md border border-line px-2.5 focus-within:border-accent">
          <Search size={13} className="text-dim" />
          <input value={histQuery} onChange={(e) => setHistQuery(e.target.value)} placeholder="Tìm câu hỏi" aria-label="Tìm câu hỏi đã hỏi"
            className="min-w-0 flex-1 bg-transparent text-[13px] outline-none focus-visible:outline-none" />
        </label>
      </div>
      <div className="scroll-thin min-h-0 flex-1 overflow-y-auto pb-1 pt-1">
        {groups.length === 0 && <p className="px-3 py-6 text-center text-[12.5px] text-dim">{histQuery ? "Không có câu nào khớp." : "Chưa có câu hỏi nào."}</p>}
        {groups.map((g) => (
          <div key={g.label} className="mt-2.5 flex flex-col">
            <span className="px-2.5 pb-1.5 pt-0.5 font-mono text-[11px] font-medium uppercase tracking-[0.07em] text-dim">{g.label}</span>
            {g.items.map((h) => (
              <HistoryItem key={h.id} h={h} active={conversationId === h.id} onChanged={loadHistory}
                onDeleted={() => { if (conversationId === h.id) newSession(); }}
                onOpen={() => { setHistoryOpen(false); nav(`/c/${h.id}`); }}
                time={g.label === "Hôm nay" ? timeAgo(h.updated_at) : new Date(h.updated_at).toLocaleTimeString("vi-VN", { hour: "2-digit", minute: "2-digit" })} />
            ))}
          </div>
        ))}
      </div>
    </div>
  );
  function newSession() {
    setHistoryOpen(false); setFeed([]); setContext(null); setError(null); setFresh(true);
    convRef.current = null; setConversationId(null);
    if (runId || convId) nav("/");
    setTimeout(() => composer.current?.focus(), 0);
  }
  // logo và tab Hỏi & kiểm gửi kèm state.home: luôn về trang đầu, kể cả khi đang ở "/"
  const homeTick = (state as { home?: number } | null)?.home;
  useEffect(() => {
    if (!homeTick) return;
    setFeed([]); setContext(null); setError(null); setFresh(false); setShowAll(false); setHistoryOpen(false);
    convRef.current = null; setConversationId(null);
  }, [homeTick]);
  const closeConfig = useCallback(() => nav(metricId ? "/metrics" : "/"), [nav, metricId]);
  // câu ví dụ soạn sẵn chỉ đúng với bộ Olist mẫu; warehouse khác lấy từ /starters
  const examples: [string, string, string][] = db?.sample ? QUESTIONS
    : (starters?.questions ?? []).map((x) => [x.q, x.kind, KIND_COLOR[x.kind] ?? "var(--color-accent)"]);
  const sqls = db?.sample ? SQLS : (starters?.sqls ?? []).map((x) => ({ label: x.label, tag: x.title, sql: x.sql }));
  const certified = metrics.filter((m) => m.status === "certified").length;
  const nothingBelow = examples.length === 0 && sqls.length === 0 && recent.length === 0;
  const composerEl = (
    <Composer ref={composer} onSubmit={ask} busy={!!pending} context={context} clearContext={() => setContext(null)}
      metrics={metrics.filter((m) => m.status === "certified")} followUp={feed.length > 0} example={examples[0]?.[0]}
      blocked={llm && !llm.ready ? <>Chưa cắm API key LLM nên chưa hỏi được, chỉ dán SQL để kiểm.{eng && <> <button type="button" onClick={() => nav("/settings#llm")} className="text-accent hover:text-accent-2">Cắm khóa</button></>}</> : null} />
  );
  // thanh trên cùng của phiên: tên phiên lấy theo câu hỏi đầu tiên (hoặc tên đã đặt), không đổi theo câu mới nhất;
  // chấm màu theo phán quyết của câu trả lời mới nhất
  const latest = feed.at(-1);
  const first = feed[0];
  const current = (first && (first.title || first.question.split("\n")[0])) || pending || "Phiên mới";
  const dot = pending ? "animate-pulse bg-accent ring-accent/15"
    : latest?.status === "held" || latest?.final_verdict === "red" || latest?.final_verdict === "blocked" ? "bg-bad ring-bad/15"
    : latest?.final_verdict === "yellow" ? "bg-warn ring-warn/15" : "bg-accent ring-accent/15";
  const card = "lv-rise rounded-xl border border-line bg-surface text-left transition-[border-color,background-color,transform] duration-150 hover:-translate-y-0.5 hover:border-edge hover:bg-sunk";
  // phiên mới chưa có câu nào: ô hỏi nằm giữa màn hình, không nằm dưới đáy
  const blank = feed.length === 0 && !pend;
  const glow = <div aria-hidden className="pointer-events-none absolute -left-[90px] -top-[90px] h-[280px] w-[460px] rounded-full"
    style={{ background: "radial-gradient(closest-side, color-mix(in oklch, var(--color-accent) 20%, transparent), transparent)" }} />;
  const SectionHead = ({ title, aside }: { title: ReactNode; aside?: ReactNode }) => (
    <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
      <h2 className="whitespace-nowrap text-[15px] font-semibold tracking-[-0.01em]">{title}</h2>
      {aside && <span className="text-[12px] text-faint">{aside}</span>}
    </div>
  );

  return (
    <div className="flex h-full flex-col">
      <div className="scroll-thin min-h-0 flex-1 overflow-y-auto overflow-x-hidden">
        {empty && (
          <div className={cx("mx-auto flex max-w-[1320px] flex-col gap-[34px] px-4 pb-14 pt-10 md:px-8", nothingBelow && "min-h-full justify-center")}>
            <section className="relative grid items-end gap-8 [grid-template-columns:repeat(auto-fit,minmax(min(100%,430px),1fr))]">
              {glow}
              <div className="relative flex flex-col">
                <p className="font-mono text-[11px] font-medium uppercase tracking-[0.09em] text-faint">Lineage-verified data agent</p>
                <h1 className="mt-2.5 text-pretty text-[34px] font-bold leading-[1.18] tracking-[-0.02em]">
                  Hỏi một con số.<br /><span className="text-accent">Mỗi câu trả lời đi kèm phiếu kiểm.</span>
                </h1>
                <p className="mt-3 max-w-[430px] text-[14px] text-muted">Agent viết SQL trên {db?.name}, tự kiểm rồi mới chạy.</p>
                <ul className="mt-[18px] flex flex-wrap gap-x-[22px] gap-y-2.5 text-[13px]">
                  {([["green", "Xanh", "theo chỉ số chuẩn"], ["yellow", "Vàng", "agent tự viết"], ["red", "Đỏ", "sai luật, số bị ẩn"]] as const).map(([v, name, what]) => (
                    <li key={v} className={cx("inline-flex items-center gap-2", VERDICT_TONE[v])}><SignalBars verdict={v} /><b className="font-semibold">{name}</b><span className="text-ink-2">{what}</span></li>
                  ))}
                </ul>
                {!db?.sample && certified === 0 && (
                  <p className="mt-3 text-[13px] text-faint">
                    Chưa có chỉ số chuẩn nên cao nhất là Vàng.
                    {eng && <> <button onClick={() => nav("/metrics?new=1")} className="text-accent hover:text-accent-2">Thêm chỉ số</button></>}
                  </p>
                )}
              </div>
              <div className="relative flex flex-col gap-2">{composerEl}<ErrorNote>{errorEl}</ErrorNote></div>
            </section>

            {examples.length > 0 && <section className="flex flex-col gap-3.5">
              <SectionHead title="Hỏi số liệu" />
              <div className="lv-stag grid gap-3 [grid-template-columns:repeat(auto-fill,minmax(276px,1fr))]">
                {examples.map(([q, kind, c]) => (
                  <button key={q} onClick={() => composer.current?.fill(q)} className={cx(card, "group flex min-h-[104px] flex-col gap-3.5 p-4")}>
                    <span className="flex items-center gap-2 whitespace-nowrap font-mono text-[11px] font-medium uppercase tracking-[0.05em] text-faint">
                      <span className="size-[7px] rounded-[2px]" style={{ background: c }} aria-hidden />{kind}
                    </span>
                    <span className="flex-1 text-pretty text-[14.5px] font-medium leading-[1.45]">{q}</span>
                    <span className="text-[12px] text-accent opacity-80 group-hover:opacity-100">Điền câu hỏi →</span>
                  </button>
                ))}
              </div>
            </section>}

            {sqls.length > 0 && <section className="flex flex-col gap-3.5">
              <SectionHead title="Dán SQL để kiểm" aside="lỗi thường gặp" />
              <div className="lv-stag grid gap-3 [grid-template-columns:repeat(auto-fill,minmax(296px,1fr))]">
                {sqls.map((x) => (
                  <button key={x.label} onClick={() => composer.current?.fill(x.sql)} className={cx(card, "flex min-w-0 flex-col gap-[11px] p-4")}>
                    <span className="flex items-center gap-2 text-[12px] font-medium text-bad">
                      <SignalBars verdict="red" />{x.tag}
                    </span>
                    <span className="break-words text-pretty text-[14.5px] font-medium leading-[1.45]">{x.label}</span>
                    <code className="mt-auto flex w-full flex-col rounded-lg border border-line-soft bg-paper px-[11px] py-[9px] font-mono text-[11.5px] leading-[1.6] text-muted">
                      {x.sql.split("\n").slice(0, 3).map((l, i) => <span key={i} className="truncate">{l}</span>)}
                    </code>
                  </button>
                ))}
              </div>
            </section>}

            {recent.length > 0 && (
              <section className="flex flex-col gap-3.5">
                <SectionHead title="Lịch sử" aside={distinct.length > 8 && <button onClick={() => setShowAll(!showAll)} className="text-accent hover:text-accent-2">{showAll ? "thu gọn" : "xem tất cả"}</button>} />
                <div className="lv-stag grid gap-2.5 [grid-template-columns:repeat(auto-fill,minmax(256px,1fr))]">
                  {recent.map((h) => {
                    const v = historyVerdict(h), value = historyValue(h);
                    return renaming === h.id ? (
                      <div key={h.id} className={cx(card, "p-2.5")}><RenameBox h={h} onDone={() => setRenaming(null)} onChanged={loadHistory} /></div>
                    ) : (
                      <div key={h.id} className={cx(card, "group relative z-0 min-w-0 focus-within:z-20 hover:z-20")}>
                        <button onClick={() => nav(`/c/${h.id}`)} className="flex h-full w-full flex-col gap-3 py-3.5 pl-[15px] pr-10 text-left">
                          <span className={cx("line-clamp-2 text-pretty text-[13.5px] leading-[1.45] text-ink", h.input_kind === "sql" && !h.title && "font-mono text-[12.5px]")}>{h.title || h.question}</span>
                          <span className={cx("mt-auto flex w-full items-center gap-2 text-[12px]", VERDICT_TONE[v ?? ""] ?? "text-faint")}>
                            {value && <SignalBars verdict={v} />}
                            <span className="num truncate font-medium">{value}</span>
                            <span className="flex-1" />
                            <span className="shrink-0 whitespace-nowrap text-dim">{timeAgo(h.updated_at)}</span>
                          </span>
                        </button>
                        <HistoryMenu h={h} onChanged={loadHistory} onRename={() => setRenaming(h.id)} className="right-2 top-2.5" />
                      </div>
                    );
                  })}
                </div>
              </section>
            )}
          </div>
        )}

        {!empty && (
          <div className="mx-auto flex min-h-full max-w-[1020px] flex-col px-4 md:px-8">
            <div className="sticky top-0 z-10 -mx-4 flex items-center justify-between gap-4 border-b border-line bg-paper/95 px-4 py-3 backdrop-blur md:-mx-8 md:px-8">
              <div className="flex min-w-0 items-center gap-3">
                <span className={cx("size-2 shrink-0 rounded-full ring-4", dot)} aria-hidden />
                <span className="min-w-0 truncate text-[14px] font-medium" title={current}>{current}</span>
              </div>
              <div ref={histBox} className="relative flex shrink-0 items-center gap-2">
                <button onClick={() => setHistoryOpen(!historyOpen)} aria-expanded={historyOpen} aria-haspopup="dialog" aria-label="Lịch sử" title="Lịch sử"
                  className={cx("grid size-8 place-items-center rounded-md", historyOpen ? "bg-hover text-ink" : "text-muted hover:bg-hover hover:text-ink")}>
                  <History size={16} />
                </button>
                <button onClick={newSession} className="h-8 rounded-md border border-line-strong bg-surface px-3 text-[13px] font-medium text-ink hover:bg-hover">Phiên mới</button>
                {historyOpen && (
                  <div role="dialog" aria-label="Lịch sử câu hỏi"
                    className="absolute right-0 top-[calc(100%+10px)] z-20 flex max-h-[min(560px,70vh)] w-[360px] max-w-[calc(100vw-32px)] flex-col rounded-xl border border-line-strong bg-surface p-2 shadow-[0_12px_32px_rgba(0,0,0,0.4)]">
                    {historyList}
                  </div>
                )}
              </div>
            </div>
            {blank ? (
              <div className="flex flex-1 flex-col items-center justify-center pb-[12vh] pt-10">
                <div className="relative flex w-full max-w-[760px] flex-col gap-5">
                  {glow}
                  <h1 className="relative text-center text-[28px] font-bold leading-[1.2] tracking-[-0.02em]">
                    Hỏi một con số<span className="text-accent">.</span>
                  </h1>
                  <div className="relative flex flex-col gap-2">{composerEl}<ErrorNote>{errorEl}</ErrorNote></div>
                </div>
              </div>
            ) : <div className="flex flex-col gap-8 pb-10">
              {feed.map((r) => (
                <div key={r.id} id={`run-${r.id}`} className="scroll-mt-16">
                  <AnswerCard run={r} bubble onChange={replace} onJump={jump}
                    onChoose={(q, target) => ask(q, { metricId: null, targetRunId: target })}
                    onAskWith={(q, metricId) => ask(q, { metricId })} onAsk={(q) => ask(q, { metricId: null })}
                    onFollowUp={(run) => { setContext(run); composer.current?.focus(); }} />
                </div>
              ))}
              {pend && <Pending p={pend} initial={(user?.name ?? "?").slice(0, 1)} />}
              <ErrorNote>{errorEl}</ErrorNote>
              <div ref={bottom} />
            </div>}
          </div>
        )}
      </div>
      {!empty && !blank && (
        <div className="shrink-0 pb-5 pt-3">
          <div className="mx-auto max-w-[1020px] px-4 md:px-8">{composerEl}</div>
        </div>
      )}

      <AgentConfig open={configOpen} section={configSection} engineer={!!eng} onClose={closeConfig}
        onSection={(sec) => nav(sec === "settings" ? "/settings" : "/metrics")} />
    </div>
  );
}
