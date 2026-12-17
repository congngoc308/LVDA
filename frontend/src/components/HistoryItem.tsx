import { MoreHorizontal } from "lucide-react";
import { useEffect, useRef, useState, type ReactNode } from "react";
import { api } from "../api";
import { useSession } from "../session";
import type { ConversationLite } from "../types";
import { cx, SignalBars, VERDICT_TONE } from "./ui";

/** Phán quyết hiển thị của một cuộc hội thoại: câu giữ lại dùng màu Giữ lại. */
export const historyVerdict = (h: ConversationLite) => (h.status === "held" ? "held" : h.final_verdict);

/** Con số của lượt cuối, hoặc chữ thay thế khi lượt cuối không có số. */
export function historyValue(h: ConversationLite): string {
  if (h.headline) return h.headline;
  if (h.status === "held") return "giữ lại";
  if (h.status === "replied") return "trả lời bằng chữ";
  return "";
}

/** Nút ⋯ hiện khi rê chuột: sửa tên, ghim, xóa (xóa ngay, không hỏi lại). Đặt trong phần tử cha có class "group relative". */
export function HistoryMenu({ h, onChanged, onDeleted, onRename, className }: {
  h: ConversationLite; onChanged: () => void; onDeleted?: () => void; onRename: () => void; className?: string;
}) {
  const { db } = useSession();
  const [open, setOpen] = useState(false);
  const box = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!open) return;
    const onDown = (e: MouseEvent) => { if (!box.current?.contains(e.target as Node)) setOpen(false); };
    const onKey = (e: KeyboardEvent) => { if (e.key === "Escape") { e.stopPropagation(); setOpen(false); } };
    window.addEventListener("mousedown", onDown);
    window.addEventListener("keydown", onKey, true);
    return () => { window.removeEventListener("mousedown", onDown); window.removeEventListener("keydown", onKey, true); };
  }, [open]);

  const patch = (body: Record<string, unknown>) => api(`/db/${db!.id}/conversations/${h.id}`, { method: "PATCH", body }).then(onChanged);
  const remove = () => api(`/db/${db!.id}/conversations/${h.id}`, { method: "DELETE" }).then(() => { onDeleted?.(); onChanged(); });
  const item = "w-full rounded-[7px] px-2.5 py-1.5 text-left text-[13px] transition-colors hover:bg-hover";
  return (
    <div ref={box} className={cx("absolute z-30", className)}>
      <button onClick={(e) => { e.stopPropagation(); setOpen(!open); }} aria-label="Tùy chọn" aria-expanded={open}
        className={cx("grid size-[26px] place-items-center rounded-md text-muted hover:bg-line-strong hover:text-ink",
          open ? "visible bg-line-strong text-ink" : "invisible group-hover:visible group-focus-within:visible")}>
        <MoreHorizontal size={15} />
      </button>
      {open && (
        <div role="menu" className="lv-menu absolute right-0 top-8 flex text-ink w-[170px] flex-col rounded-[10px] border border-line-strong bg-raised p-[5px] shadow-[0_14px_34px_rgba(0,0,0,.45)]">
          <button role="menuitem" onClick={() => { setOpen(false); onRename(); }} className={item}>Sửa tên</button>
          <button role="menuitem" onClick={() => { setOpen(false); patch({ pinned: !h.pinned }); }} className={item}>{h.pinned ? "Bỏ ghim" : "Ghim"}</button>
          <button role="menuitem" onClick={() => { setOpen(false); remove(); }} className={cx(item, "text-bad")}>Xóa</button>
        </div>
      )}
    </div>
  );
}

/** Ô sửa tên cuộc hội thoại tại chỗ; Enter hoặc rời ô thì lưu, Esc thì bỏ. */
export function RenameBox({ h, onDone, onChanged }: { h: ConversationLite; onDone: () => void; onChanged: () => void }) {
  const { db } = useSession();
  const label = h.title || h.question;
  const [name, setName] = useState(label);
  const save = () => {
    onDone();
    const t = name.trim();
    if (t !== label) api(`/db/${db!.id}/conversations/${h.id}`, { method: "PATCH", body: { title: t && t !== h.question ? t : null } }).then(onChanged);
  };
  return (
    <input autoFocus value={name} onChange={(e) => setName(e.target.value)} onBlur={save} aria-label="Tên cuộc hội thoại"
      onKeyDown={(e) => { if (e.key === "Enter") save(); if (e.key === "Escape") { e.stopPropagation(); onDone(); } }}
      className="w-full rounded-[7px] border border-accent bg-surface px-2.5 py-1.5 text-[13px] text-ink outline-none shadow-[0_0_0_3px_color-mix(in_oklch,var(--color-accent)_14%,transparent)]" />
  );
}

/** Một cuộc hội thoại trong lịch sử thả xuống: tên và con số mang màu phán quyết, rê chuột hiện nút ⋯. */
export function HistoryItem({ h, active, time, onOpen, onChanged, onDeleted }: {
  h: ConversationLite; active: boolean; time: ReactNode; onOpen: () => void; onChanged: () => void; onDeleted?: () => void;
}) {
  const [editing, setEditing] = useState(false);
  const v = historyVerdict(h);
  if (editing) {
    return <div className="rounded-[9px] bg-hover p-2"><RenameBox h={h} onDone={() => setEditing(false)} onChanged={onChanged} /></div>;
  }
  const value = historyValue(h);
  return (
    <div className={cx("group relative rounded-[9px] transition-colors hover:bg-hover", active && "bg-hover", VERDICT_TONE[v ?? ""] ?? "text-ink")}>
      <button onClick={onOpen} className="flex w-full flex-col gap-[5px] py-[9px] pl-2.5 pr-[34px] text-left">
        <span className={cx("line-clamp-2 text-pretty text-[13px] leading-[1.4]", h.input_kind === "sql" && !h.title && "font-mono text-[12px]")}>{h.title || h.question}</span>
        <span className="flex w-full items-center gap-2 text-[11px]">
          {value && <SignalBars verdict={v} small />}
          <span className="num truncate">{value}</span>
          {h.turns > 1 && <span className="shrink-0 text-dim">{h.turns} lượt</span>}
          <span className="flex-1" />
          <span className="shrink-0 text-dim">{time}</span>
        </span>
      </button>
      <HistoryMenu h={h} onChanged={onChanged} onDeleted={onDeleted} onRename={() => setEditing(true)} className="right-1.5 top-[7px]" />
    </div>
  );
}
