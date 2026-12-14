import { Check, ChevronRight, Minus, Search } from "lucide-react";
import { useEffect, useMemo, useRef, useState } from "react";
import { type Picks, type SourceTableInfo } from "../sources";
import { cx } from "./ui";

/** Bảng không có khóa chính mà quá ngưỡng này thì không chép được: không đưa vào số bảng sẽ sao chép. */
export const BLOCK_ROWS = 200_000;
export const isBlocked = (t: SourceTableInfo) => !t.primary_key.length && (t.rows_estimate ?? 0) > BLOCK_ROWS;

/** Nhóm theo tiền tố tên bảng (crm_, sales_…); nhãn tiếng Việt cho các miền đã biết. */
const GROUP_LABEL: Record<string, string> = {
  core: "Lõi", crm: "Khách hàng", cs: "Chăm sóc KH", ecom: "Thương mại điện tử", fin: "Tài chính", hr: "Nhân sự",
  inv: "Tồn kho", merch: "Ngành hàng", mkt: "Marketing", proc: "Mua hàng", sales: "Bán hàng", ship: "Giao vận", store: "Cửa hàng",
};
const groupOf = (name: string) => (name.includes("_") ? name.split("_")[0] : "khac");
const labelOf = (name: string) => { const g = groupOf(name); return GROUP_LABEL[g] ?? (g === "khac" ? "Khác" : g); };
const order = (g: string) => { const i = Object.keys(GROUP_LABEL).indexOf(g); return i < 0 ? 99 : i; };

function short(n: number | null) {
  if (n == null) return "—";
  if (n >= 1e6) return (n / 1e6).toFixed(1).replace(".", ",") + "M";
  if (n >= 1e3) return (n / 1e3).toFixed(n >= 1e4 ? 0 : 1).replace(".", ",") + "k";
  return String(n);
}
const fmt = (n: number) => n.toLocaleString("vi-VN");

/** Số liệu tóm tắt dùng cho chân trang và thanh tiến trình. */
export function summarize(tables: SourceTableInfo[], picks: Picks) {
  const on = tables.filter((t) => t.readable && picks[t.name]?.on);
  const toSync = on.filter((t) => !isBlocked(t));
  const inc = toSync.filter((t) => picks[t.name]?.cursor);
  return {
    total: tables.length, selected: on.length, blocked: on.length - toSync.length, toSync,
    inc: inc.length, full: toSync.length - inc.length,
    rows: toSync.reduce((a, t) => a + (t.rows_estimate ?? 0), 0),
    noKey: tables.filter((t) => !t.primary_key.length).length,
  };
}

function Box({ state, disabled, onClick, label }: { state: "all" | "some" | "none"; disabled?: boolean; onClick: () => void; label: string }) {
  const on = state !== "none";
  return (
    <button type="button" role="checkbox" aria-checked={state === "all" ? true : state === "some" ? "mixed" : false} aria-label={label}
      disabled={disabled} onClick={(e) => { e.stopPropagation(); onClick(); }}
      className={cx("grid size-4 shrink-0 place-items-center rounded border-[1.5px] text-[11px] font-bold text-paper disabled:opacity-40",
        on ? "border-accent bg-accent" : "border-edge bg-transparent")}>
      {state === "all" ? <Check size={11} strokeWidth={3} /> : state === "some" ? <Minus size={11} strokeWidth={3} /> : null}
    </button>
  );
}

/** Chọn bảng để đồng bộ: nhóm theo miền, tìm kiếm, lọc, chọn cột mốc từng bảng. Bố cục theo bản thiết kế “Chọn bảng”. */
export function ChooseTables({ tables, picks, onChange, disabled = false }: {
  tables: SourceTableInfo[]; picks: Picks; onChange: (p: Picks) => void; disabled?: boolean;
}) {
  const [q, setQ] = useState("");
  const [filter, setFilter] = useState<"all" | "attention" | "selected">("all");
  const [open, setOpen] = useState<Record<string, boolean>>({});
  const searchRef = useRef<HTMLInputElement>(null);

  const groups = useMemo(() => {
    const m = new Map<string, SourceTableInfo[]>();
    for (const t of tables) m.set(groupOf(t.name), [...(m.get(groupOf(t.name)) ?? []), t]);
    return [...m.entries()]
      .sort((a, b) => order(a[0]) - order(b[0]) || a[0].localeCompare(b[0]))
      .map(([key, ts]) => ({ key, label: labelOf(ts[0].name), all: [...ts].sort((x, y) => x.name.localeCompare(y.name)) }));
  }, [tables]);
  const maxRows = Math.max(1, ...tables.map((t) => t.rows_estimate ?? 0));
  const firstKey = groups[0]?.key;

  // "/" nhảy vào ô tìm, Esc xóa tìm kiếm
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const el = searchRef.current;
      if (e.key === "/" && document.activeElement !== el && !(e.target instanceof HTMLInputElement || e.target instanceof HTMLTextAreaElement)) {
        e.preventDefault(); el?.focus();
      }
      if (e.key === "Escape" && document.activeElement === el) { setQ(""); el?.blur(); }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  const s = q.trim().toLowerCase();
  const auto = !!s || filter !== "all"; // đang tìm hoặc lọc thì mở hết nhóm để thấy kết quả
  const passes = (t: SourceTableInfo) =>
    (!s || t.name.toLowerCase().includes(s) || labelOf(t.name).toLowerCase().includes(s))
    && (filter === "all" || (filter === "attention" ? !t.primary_key.length : !!picks[t.name]?.on));

  const counts = {
    all: tables.length,
    attention: tables.filter((t) => !t.primary_key.length).length,
    selected: tables.filter((t) => picks[t.name]?.on).length,
  };
  const setOn = (names: string[], on: boolean) => {
    const next = { ...picks };
    for (const n of names) next[n] = { ...(picks[n] ?? { cursor: null }), on };
    onChange(next);
  };
  const setCursor = (name: string, cursor: string | null) => onChange({ ...picks, [name]: { ...(picks[name] ?? { on: false }), cursor } });

  return (
    <div className="flex flex-col gap-3">
      {counts.attention > 0 && (
        <div className="flex items-center gap-3 rounded-md border border-warn/30 bg-warn-soft px-3.5 py-2.5 text-[13px]">
          <span className="flex-1 text-warn"><b className="font-semibold">{counts.attention} bảng không có khóa chính</b></span>
          <button type="button" onClick={() => setFilter("attention")} className="whitespace-nowrap font-medium text-accent hover:underline">Xem</button>
        </div>
      )}

      <div className="overflow-hidden rounded-lg border border-line bg-surface">
        <div className="flex flex-wrap items-center gap-2.5 border-b border-line p-2.5">
          <label className="flex min-w-[200px] flex-1 items-center gap-2 rounded-md border border-line bg-paper px-2.5">
            <Search size={14} className="text-faint" aria-hidden />
            <input ref={searchRef} value={q} onChange={(e) => setQ(e.target.value)} placeholder="Tìm bảng hoặc nhóm…" aria-label="Tìm bảng hoặc nhóm"
              spellCheck={false} className="h-9 flex-1 bg-transparent font-mono text-[13px] outline-none placeholder:text-faint" />
            <kbd className="rounded border border-line px-1.5 font-mono text-[11px] text-faint">/</kbd>
          </label>
          <div role="tablist" aria-label="Lọc bảng" className="flex gap-0.5 rounded-md border border-line bg-paper p-0.5">
            {([["all", "Tất cả"], ["attention", "Cần chú ý"], ["selected", "Đã chọn"]] as const).map(([k, label]) => (
              <button key={k} role="tab" aria-selected={filter === k} type="button" onClick={() => setFilter(k)}
                className={cx("whitespace-nowrap rounded px-2.5 py-1 text-[12.5px]", filter === k ? "bg-raised text-ink" : "text-muted hover:text-ink")}>
                {label} <span className="num opacity-70">{counts[k]}</span>
              </button>
            ))}
          </div>
          <div className="flex gap-3 whitespace-nowrap text-[12.5px]">
            <button type="button" disabled={disabled} onClick={() => setOn(tables.filter((t) => t.readable && passes(t)).map((t) => t.name), true)} className="text-accent hover:underline disabled:opacity-40">Chọn hết</button>
            <button type="button" disabled={disabled} onClick={() => setOn(tables.filter(passes).map((t) => t.name), false)} className="text-muted hover:text-ink disabled:opacity-40">Bỏ chọn</button>
          </div>
        </div>

        {groups.map((g) => {
          const vis = g.all.filter(passes);
          if (!vis.length) return null;
          const isOpen = auto || (g.key in open ? open[g.key] : g.key === firstKey);
          const readableVis = vis.filter((t) => t.readable);
          const visSel = readableVis.filter((t) => picks[t.name]?.on).length;
          const state: "all" | "some" | "none" = readableVis.length && visSel === readableVis.length ? "all" : visSel ? "some" : "none";
          const selAll = g.all.filter((t) => picks[t.name]?.on);
          const inc = selAll.filter((t) => picks[t.name]?.cursor).length;
          const warn = g.all.filter((t) => !t.primary_key.length).length;
          return (
            <div key={g.key} className="border-b border-line-soft last:border-b-0">
              <div role="button" tabIndex={0} aria-expanded={isOpen} onClick={() => setOpen({ ...open, [g.key]: !isOpen })}
                onKeyDown={(e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); setOpen({ ...open, [g.key]: !isOpen }); } }}
                className={cx("grid cursor-pointer select-none grid-cols-[12px_16px_minmax(0,1fr)_auto_56px] items-center gap-3 px-3.5 py-3 hover:bg-hover-soft", isOpen && "bg-sunk")}>
                <ChevronRight size={12} className={cx("text-faint transition-transform", isOpen && "rotate-90")} aria-hidden />
                <Box state={state} disabled={disabled || !readableVis.length} label={`Chọn mọi bảng của nhóm ${g.label}`}
                  onClick={() => setOn(readableVis.map((t) => t.name), state !== "all")} />
                <span className="flex min-w-0 items-baseline gap-2.5 whitespace-nowrap">
                  <span className="font-mono font-medium text-ink">{g.key === "khac" ? "" : `${g.key}_`}</span>
                  <span className="truncate text-muted">{g.label}</span>
                  <span className="text-[12px] text-faint">{selAll.length}/{g.all.length} bảng</span>
                  {warn > 0 && <span className="text-[12px] text-warn">{warn} cần chú ý</span>}
                </span>
                <span className="flex gap-1.5 whitespace-nowrap text-[11.5px]">
                  <span className="rounded-full bg-accent-soft px-2 py-0.5 text-accent">{inc} tăng dần</span>
                  <span className="rounded-full bg-raised px-2 py-0.5 text-muted">{selAll.length - inc} toàn bộ</span>
                </span>
                <span className="num text-right font-mono text-[11.5px] text-faint">{short(selAll.reduce((a, t) => a + (t.rows_estimate ?? 0), 0))}</span>
              </div>

              {isOpen && (
                <div className="overflow-x-auto border-t border-line-soft bg-paper">
                  <div className="min-w-[700px]">
                    {vis.map((t) => {
                      const p = picks[t.name] ?? { on: false, cursor: null };
                      const blocked = isBlocked(t);
                      const cands = t.primary_key.length ? t.cursor_candidates : [];
                      const mode = blocked ? "Vượt 200k" : !p.on ? "" : p.cursor ? "Tăng dần" : "Toàn bộ";
                      const pct = t.rows_estimate ? Math.max(4, (Math.log10(t.rows_estimate) / Math.log10(maxRows)) * 100) : 0;
                      return (
                        <div key={t.name} className={cx("grid grid-cols-[16px_minmax(0,1fr)_110px_200px_120px_72px] items-center gap-3 border-b border-line-soft px-3.5 py-2.5 hover:bg-hover-soft",
                          !p.on && "opacity-50")}>
                          <Box state={p.on && t.readable ? "all" : "none"} disabled={!t.readable || disabled} label={`Đồng bộ ${t.name}`}
                            onClick={() => setOn([t.name], !p.on)} />
                          <div role="button" tabIndex={-1} onClick={() => t.readable && !disabled && setOn([t.name], !p.on)} className={cx("min-w-0", t.readable ? "cursor-pointer" : "cursor-not-allowed")}>
                            <div className="truncate font-mono text-[13px]">{t.name}</div>
                            <div className="text-[11.5px] text-faint">
                              {!t.readable ? "user không có quyền đọc bảng này" : `${t.rows_estimate == null ? "chưa ước lượng" : "~" + fmt(t.rows_estimate) + " dòng"}, ${t.columns.length} cột`}
                            </div>
                          </div>
                          <span className={cx("font-mono text-[12px]", t.primary_key.length ? "text-muted" : "text-warn")}>
                            {t.primary_key.length ? t.primary_key.join(", ") : "không có khóa chính"}
                          </span>
                          {cands.length ? (
                            <select aria-label={`Cột mốc của ${t.name}`} value={p.cursor ?? ""} disabled={!p.on || disabled}
                              onChange={(e) => setCursor(t.name, e.target.value || null)}
                              className="h-8 min-w-0 rounded-md border border-line bg-surface px-2 font-mono text-[12px] disabled:opacity-60">
                              <option value="">không dùng</option>
                              {cands.map((c) => <option key={c} value={c}>{c}{c === t.suggested_cursor ? " (gợi ý)" : ""}</option>)}
                            </select>
                          ) : <span className="text-[12px] text-faint">không có cột mốc</span>}
                          <span className={cx("justify-self-start whitespace-nowrap rounded-full px-2 py-0.5 text-[11.5px]",
                            blocked ? "bg-bad-soft text-bad" : p.on && p.cursor ? "bg-accent-soft text-accent" : "bg-raised text-muted", !mode && "invisible")}>
                            {mode || "—"}
                          </span>
                          <div className="flex flex-col items-end gap-1">
                            <span className={cx("font-mono text-[11.5px]", blocked ? "text-bad" : "text-faint")}>{short(t.rows_estimate)}</span>
                            <span className="block h-[3px] w-12 overflow-hidden rounded bg-raised">
                              <span className={cx("block h-full", blocked ? "bg-bad" : p.cursor && p.on ? "bg-accent" : "bg-dim")} style={{ width: `${pct}%` }} />
                            </span>
                          </div>
                        </div>
                      );
                    })}
                  </div>
                </div>
              )}
            </div>
          );
        })}
        {!tables.some(passes) && (
          <div className="p-10 text-center text-[13px] text-faint">Không có bảng nào khớp “{q}”</div>
        )}
      </div>
    </div>
  );
}
