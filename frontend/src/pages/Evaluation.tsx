import { ArrowUpRight, Search } from "lucide-react";
import { type FormEvent, type MouseEvent, type ReactNode, useCallback, useEffect, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { api } from "../api";
import { type Stats, SYSTEM_BODIES, type SystemData } from "../components/dashboard/SystemCards";
import { EvalReport, type Latest } from "../components/EvalReport";
import { cx, Drawer, ErrorNote } from "../components/ui";
import { useSession } from "../session";
import type { RunLite } from "../types";
import ReviewsPage from "./Reviews";

const DrawerTitle = ({ title, sub }: { title: string; sub?: ReactNode }) => (
  <div><div className="text-[15px] font-semibold">{title}</div><div className="mt-0.5 text-[12px] font-normal text-muted">{sub}</div></div>
);

type Size = "s" | "m" | "l" | "xl";
const SIZE_CLASS: Record<Size, string> = {
  s: "col-span-12 md:col-span-6 lg:col-span-4", m: "col-span-12 md:col-span-6",
  l: "col-span-12 lg:col-span-8", xl: "col-span-12",
};

/** Bố cục cố định. `to` là nơi card dẫn tới khi bấm vào: một trang khác hoặc ngăn kéo trên chính trang này. */
const CARDS: { id: string; title: string; size: Size; to: string; toLabel: string }[] = [
  { id: "sys:attention", title: "Cần bạn xử lý", size: "l", to: "/eval?queue=1", toLabel: "Hàng đợi duyệt" },
  { id: "sys:mix", title: "Phán quyết 30 ngày", size: "s", to: "/", toLabel: "Lịch sử câu hỏi" },
  { id: "sys:kpis", title: "Chỉ số vận hành", size: "xl", to: "/eval?report=1", toLabel: "Báo cáo đánh giá" },
  { id: "sys:trend", title: "Xu hướng theo ngày", size: "l", to: "/", toLabel: "Lịch sử câu hỏi" },
  { id: "sys:funnel", title: "Từ câu hỏi tới con số", size: "s", to: "/eval?queue=1", toLabel: "Câu bị giữ lại" },
  { id: "sys:rules", title: "Lỗi agent hay mắc", size: "m", to: "/eval?report=1", toLabel: "Báo cáo theo luật" },
  { id: "sys:heatmap", title: "Chỉ số × phán quyết", size: "m", to: "/metrics", toLabel: "Chỉ số chuẩn" },
  { id: "sys:verifier", title: "Độ tin cậy của bộ kiểm định", size: "xl", to: "/eval?report=1", toLabel: "Báo cáo bộ kiểm định" },
];

/** Bấm vào nút/link bên trong card thì để nút đó tự xử lý, không điều hướng theo card. */
const fromInner = (e: MouseEvent) => !!(e.target as HTMLElement).closest("button, a, input, select, textarea");

/** Đánh giá: dashboard chỉ để xem thống kê. Bố cục cố định; bấm vào card để mở trang liên quan. */
export default function EvaluationPage() {
  const { db } = useSession();
  const navigate = useNavigate();
  const [params, setParams] = useSearchParams();

  const [stats, setStats] = useState<Stats | null>(null);
  const [latest, setLatest] = useState<Latest | null>(null);
  const [queue, setQueue] = useState<RunLite[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [traceId, setTraceId] = useState("");

  const queueParam = params.get("queue");
  const reportOpen = params.has("report");

  const load = useCallback(() => {
    if (!db) return;
    api<Stats>(`/db/${db.id}/stats?days=30`).then(setStats).catch((e) => setError(e.message));
    api<Latest>(`/db/${db.id}/eval`).then(setLatest).catch(() => {});
    api<RunLite[]>(`/db/${db.id}/reviews?status=pending`).then(setQueue).catch(() => {});
  }, [db]);
  useEffect(load, [load]);
  useEffect(() => {
    window.addEventListener("lvda:reviews-changed", load);
    return () => window.removeEventListener("lvda:reviews-changed", load);
  }, [load]);

  const openTrace = async (e: FormEvent) => {
    e.preventDefault();
    if (!db) return;
    setError(null);
    try {
      const r = await api<{ id: number }>(`/db/${db.id}/trace/${encodeURIComponent(traceId.trim())}`);
      navigate(`/runs/${r.id}`);
    } catch (err) { setError(err instanceof Error ? err.message : "Không tìm thấy."); }
  };

  const sys: SystemData = {
    stats, latest, queue,
    openQueue: (runId) => setParams({ queue: runId ?? "1" }),
    openReport: () => setParams({ report: "1" }),
  };
  const go = (to: string) => navigate(to);

  return (
    <div className="flex h-full flex-col">
      <header className="mx-auto flex w-full max-w-[1320px] flex-wrap items-center justify-between gap-3 px-4 pb-1 pt-7 md:px-8">
        <span className="text-[13px] text-muted">Thống kê 30 ngày gần đây. Bấm vào một card để mở trang chi tiết.</span>
        <form onSubmit={openTrace} className="flex h-[34px] w-[220px] items-center gap-1.5 rounded-lg border border-line bg-surface pl-2.5 pr-1 focus-within:border-accent">
          <Search size={14} className="shrink-0 text-faint" />
          <input value={traceId} onChange={(e) => setTraceId(e.target.value)} placeholder="Tra request_id" aria-label="Tra trace theo request_id"
            className="min-w-0 flex-1 bg-transparent font-mono text-[12.5px] outline-none focus-visible:outline-none" />
        </form>
      </header>
      <div className="scroll-thin min-h-0 flex-1 overflow-y-auto overflow-x-hidden">
        <div className="mx-auto flex max-w-[1320px] flex-col gap-4 p-4 md:px-8 md:pb-12 md:pt-4">
          <ErrorNote>{error}</ErrorNote>
          <div className="grid grid-cols-12 gap-4">
            {CARDS.map((c) => {
              const Body = SYSTEM_BODIES[c.id];
              const alert = c.id === "sys:attention" && queue.length > 0;
              return (
                <section key={c.id} aria-label={c.title} data-card-id={c.id} role="link" tabIndex={0}
                  onClick={(e) => { if (!fromInner(e)) go(c.to); }}
                  onKeyDown={(e) => { if ((e.key === "Enter" || e.key === " ") && e.target === e.currentTarget) { e.preventDefault(); go(c.to); } }}
                  className={cx(SIZE_CLASS[c.size], "group relative flex cursor-pointer flex-col rounded-xl border bg-surface transition-colors",
                    "hover:border-accent/60 focus-visible:border-accent", alert ? "border-warn/45" : "border-line")}>
                  <header className="flex min-h-11 items-center gap-2 pl-[18px] pr-3 pt-2.5">
                    <h3 className="min-w-0 flex-1 truncate text-[13.5px] font-semibold">{c.title}</h3>
                    <span className="inline-flex items-center gap-1 whitespace-nowrap text-[11.5px] text-faint group-hover:text-accent">
                      {c.toLabel} <ArrowUpRight size={13} />
                    </span>
                  </header>
                  <div className="flex min-h-0 flex-1 flex-col px-[18px] pb-[18px] pt-2.5">
                    <Body {...sys} />
                  </div>
                </section>
              );
            })}
          </div>
        </div>
      </div>

      <Drawer open={queueParam !== null} onClose={() => setParams({})} width={1160}
        title={<DrawerTitle title="Hàng đợi duyệt" />}>
        <ReviewsPage embedded initialId={queueParam && queueParam !== "1" ? queueParam : undefined} />
      </Drawer>
      <Drawer open={reportOpen} onClose={() => setParams({})} width={1080}
        title={<DrawerTitle title="Báo cáo đánh giá chi tiết" />}>
        <EvalReport onChanged={load} />
      </Drawer>
    </div>
  );
}
