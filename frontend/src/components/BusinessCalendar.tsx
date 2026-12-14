import { X } from "lucide-react";
import { useCallback, useEffect, useState } from "react";
import { api } from "../api";
import { Button, cx, ErrorNote, Segmented } from "./ui";

type Kind = "solar" | "lunar" | "months" | "ranges" | "fiscal_year";
interface Rule { type: Kind; month?: number; day?: number; days?: number; months?: number[]; start_month?: number; ranges?: { start: string; end: string }[] }
interface Ev { key: string; name: string; aliases: string[]; rule: Rule; updated_by: string | null }
interface Cal { events: Ev[]; builtin: { key: string; name: string }[] }

const KINDS: [Kind, string][] = [["solar", "Ngày dương lịch"], ["lunar", "Ngày âm lịch"], ["months", "Các tháng"], ["ranges", "Khoảng ngày"], ["fiscal_year", "Năm tài khóa"]];
const input = "h-9 rounded-md border border-line-strong bg-paper px-2.5 text-[13px] outline-none focus:border-accent";

const slug = (s: string) => s.normalize("NFD").replace(/[̀-ͯ]/g, "").replace(/đ/gi, "d").toLowerCase()
  .replace(/[^a-z0-9]+/g, "_").replace(/^_+|_+$/g, "").slice(0, 40) || "dip";

function describe(r: Rule): string {
  if (r.type === "solar" || r.type === "lunar") {
    const d = `${r.day}/${r.month}${r.type === "lunar" ? " âm lịch" : ""}`;
    return r.days && r.days > 1 ? `${r.days} ngày từ ${d}` : `ngày ${d}`;
  }
  if (r.type === "months") return `tháng ${r.months?.[0]} đến tháng ${r.months?.[r.months.length - 1]} mỗi năm`;
  if (r.type === "fiscal_year") return `năm bắt đầu từ tháng ${r.start_month}`;
  return (r.ranges ?? []).map((x) => `${x.start} đến ${x.end}`).join("; ");
}

/** Dịp riêng của database (mùa cao điểm, năm tài khóa, chiến dịch): câu hỏi nhắc tới tên dịp thì hiểu thành khoảng ngày. */
export function BusinessCalendar({ dbId, canEdit }: { dbId: number; canEdit: boolean }) {
  const [cal, setCal] = useState<Cal | null>(null);
  const [adding, setAdding] = useState(false);
  const [name, setName] = useState("");
  const [aliases, setAliases] = useState("");
  const [kind, setKind] = useState<Kind>("months");
  const [month, setMonth] = useState(11);
  const [day, setDay] = useState(1);
  const [days, setDays] = useState(1);
  const [toMonth, setToMonth] = useState(12);
  const [ranges, setRanges] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(() => { api<Cal>(`/db/${dbId}/calendar`).then(setCal).catch((e) => setError(e.message)); }, [dbId]);
  useEffect(load, [load]);

  const save = async () => {
    setBusy(true); setError(null);
    const body = {
      name, kind, aliases: aliases.split(",").map((a) => a.trim()).filter(Boolean), month, day, days,
      months: Array.from({ length: Math.max(toMonth - month + 1, 1) }, (_, i) => month + i),
      ranges: ranges.split(/\n|;/).map((l) => l.trim()).filter(Boolean).map((l) => {
        const [start, end] = l.split(/\s*(?:đến|->|→|\s)\s*/).filter(Boolean);
        return { start, end: end ?? start };
      }),
    };
    try {
      setCal(await api<Cal>(`/db/${dbId}/calendar/${slug(name)}`, { method: "PUT", body }));
      setAdding(false); setName(""); setAliases(""); setRanges("");
    } catch (e) { setError(e instanceof Error ? e.message : "Không lưu được."); } finally { setBusy(false); }
  };
  const remove = async (key: string) => {
    setError(null);
    try { setCal(await api<Cal>(`/db/${dbId}/calendar/${key}`, { method: "DELETE" })); }
    catch (e) { setError(e instanceof Error ? e.message : "Không xóa được."); }
  };

  if (!cal) return <ErrorNote>{error}</ErrorNote>;
  const num = (v: number, set: (n: number) => void, min: number, max: number, label: string) => (
    <label className="flex flex-col gap-1.5 text-[12px] text-muted">
      {label}
      <input type="number" min={min} max={max} value={v} onChange={(e) => set(Number(e.target.value))} className={cx(input, "w-[88px]")} />
    </label>
  );

  return (
    <div className="flex flex-col gap-3">
      {cal.events.length > 0 && (
        <ul className="flex flex-col">
          {cal.events.map((e) => (
            <li key={e.key} className="flex items-center gap-3 border-b border-line-soft py-2 last:border-b-0">
              <span className="flex min-w-0 flex-1 flex-col gap-px">
                <span className="text-[13px] text-ink">{e.name}</span>
                <span className="text-[12px] text-faint">{describe(e.rule)}{e.aliases.length ? `. Còn gọi là ${e.aliases.join(", ")}` : ""}</span>
              </span>
              {canEdit && <button onClick={() => remove(e.key)} aria-label={`Xóa ${e.name}`} className="rounded p-1 text-faint hover:bg-hover hover:text-ink"><X size={14} /></button>}
            </li>
          ))}
        </ul>
      )}
      {!cal.events.length && !adding && <p className="text-[13px] text-muted">Chưa khai báo dịp riêng nào.</p>}
      {canEdit && !adding && <Button size="sm" className="w-fit" onClick={() => setAdding(true)}>Thêm dịp</Button>}
      {adding && (
        <form className="flex flex-col gap-3" onSubmit={(e) => { e.preventDefault(); save(); }}>
          <div className="grid gap-3 [grid-template-columns:repeat(auto-fit,minmax(min(220px,100%),1fr))]">
            <label className="flex flex-col gap-1.5 text-[12px] text-muted">
              Tên dịp
              <input className={input} value={name} onChange={(e) => setName(e.target.value)} placeholder="Mùa cao điểm" autoFocus />
            </label>
            <label className="flex flex-col gap-1.5 text-[12px] text-muted">
              Cách gọi khác, cách nhau bằng dấu phẩy
              <input className={input} value={aliases} onChange={(e) => setAliases(e.target.value)} placeholder="mùa sale cuối năm, peak season" />
            </label>
          </div>
          <Segmented size="sm" label="Kiểu dịp" value={kind} onChange={setKind} options={KINDS} />
          <div className="flex flex-wrap gap-3">
            {(kind === "solar" || kind === "lunar") && <>{num(day, setDay, 1, 31, "Ngày")}{num(month, setMonth, 1, 12, "Tháng")}{num(days, setDays, 1, 120, "Số ngày")}</>}
            {kind === "months" && <>{num(month, setMonth, 1, 12, "Từ tháng")}{num(toMonth, setToMonth, 1, 12, "Đến tháng")}</>}
            {kind === "fiscal_year" && num(month, setMonth, 1, 12, "Tháng bắt đầu")}
            {kind === "ranges" && (
              <label className="flex flex-1 flex-col gap-1.5 text-[12px] text-muted">
                Mỗi dòng một khoảng, dạng 2025-11-01 đến 2025-11-15
                <textarea rows={3} value={ranges} onChange={(e) => setRanges(e.target.value)} className={cx(input, "h-auto py-2 font-mono")} />
              </label>
            )}
          </div>
          <ErrorNote>{error}</ErrorNote>
          <div className="flex gap-2">
            <Button type="submit" variant="primary" size="sm" disabled={busy || !name.trim()}>Lưu</Button>
            <Button type="button" size="sm" variant="ghost" onClick={() => { setAdding(false); setError(null); }}>Hủy</Button>
          </div>
        </form>
      )}
      {!adding && <ErrorNote>{error}</ErrorNote>}
    </div>
  );
}
