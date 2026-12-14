import { useEffect, useMemo, useRef } from "react";
import { attachTips, CHART_CSS, renderChart, type ChartSpec } from "../charts/render";
import { cx } from "./ui";

/* Biểu đồ của câu trả lời. Backend chọn mẫu (LLM đề xuất, code kiểm) và đưa số từ bảng kết quả; ở đây chỉ vẽ bằng bộ vẽ dùng
   chung với trang báo cáo đánh giá. CSS của biểu đồ chèn một lần vào trang. */

/** Spec dạng cũ (type, x là mảng nhãn) của các câu đã lưu trước khi có thư viện mẫu: chuyển sang dạng mới để vẫn vẽ được. */
function upgrade(c: ChartSpec): ChartSpec {
  const old = c as unknown as { type?: string; x?: unknown; format?: string | null; unit?: string | null };
  if (c.kind || !old.type || !Array.isArray(old.x)) return c;
  return { ...c, kind: old.type, x: { label: "", kind: old.type === "line" ? "time" : "category", values: old.x as string[] },
    y: { label: "", format: old.format ?? null, unit: old.unit ?? null } };
}

let styled = false;
function useChartCss() {
  useEffect(() => {
    if (styled || typeof document === "undefined") return;
    const el = document.createElement("style");
    el.dataset.lvChart = "1";
    el.textContent = CHART_CSS;
    document.head.appendChild(el);
    styled = true;
  }, []);
}

export function Charts({ charts }: { charts?: ChartSpec[] }) {
  useChartCss();
  const box = useRef<HTMLDivElement>(null);
  const html = useMemo(() => (charts ?? []).map((c) => renderChart(upgrade(c))).filter(Boolean), [charts]);
  useEffect(() => (box.current ? attachTips(box.current) : undefined), [html]);
  if (!html.length) return null;
  return (
    <div ref={box} className={cx("grid gap-4", html.length > 1 && "lg:grid-cols-2")}
      dangerouslySetInnerHTML={{ __html: html.join("") }} />
  );
}

/** Khung chờ trong lúc chọn biểu đồ hợp với câu hỏi: giữ chỗ để câu trả lời không nhảy khi biểu đồ hiện ra. */
export function ChartPending() {
  return (
    <div className="flex h-[236px] flex-col gap-3 rounded-xl border border-line bg-panel px-[18px] py-4" aria-busy="true" aria-label="Đang chọn biểu đồ">
      <span className="h-2.5 w-24 animate-pulse rounded bg-line" />
      <span className="h-3.5 w-56 animate-pulse rounded bg-line" />
      <div className="mt-2 flex flex-1 items-end gap-2.5">
        {[42, 64, 52, 78, 60, 88, 70].map((h, i) => (
          <span key={i} className="flex-1 animate-pulse rounded-t bg-line" style={{ height: `${h}%`, animationDelay: `${i * 90}ms` }} />
        ))}
      </div>
    </div>
  );
}
