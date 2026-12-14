import { MoreHorizontal } from "lucide-react";
import { useEffect, useRef, useState, type ReactNode } from "react";
import { api } from "../api";
import { useSession } from "../session";
import type { ConversationLite } from "../types";
import { cx } from "./ui";

/** Một cuộc hội thoại trong lịch sử. Rê chuột hiện nút ⋯: sửa tên, ghim, xóa (chỉ của chính mình). */
export function HistoryItem({ h, active, meta, onOpen, onChanged, onDeleted }: {
  h: ConversationLite; active: boolean; meta: ReactNode; onOpen: () => void; onChanged: () => void; onDeleted?: () => void;
}) {
  const { db } = useSession();
  const [menu, setMenu] = useState(false);
  const [confirm, setConfirm] = useState(false);
  const [editing, setEditing] = useState(false);
  const [name, setName] = useState("");
  const [error, setError] = useState<string | null>(null);
  const box = useRef<HTMLDivElement>(null);
  const label = h.title || h.question;

  useEffect(() => {
    if (!menu) return;
    const onDown = (e: MouseEvent) => { if (!box.current?.contains(e.target as Node)) { setMenu(false); setConfirm(false); } };
    const onKey = (e: KeyboardEvent) => { if (e.key === "Escape") { e.stopPropagation(); setMenu(false); setConfirm(false); } };
    window.addEventListener("mousedown", onDown);
    window.addEventListener("keydown", onKey, true);
    return () => { window.removeEventListener("mousedown", onDown); window.removeEventListener("keydown", onKey, true); };
  }, [menu]);

  const call = async (fn: () => Promise<unknown>) => {
    setError(null);
    try { await fn(); onChanged(); } catch (e) { setError(e instanceof Error ? e.message : "Không thực hiện được."); }
  };
  const patch = (body: Record<string, unknown>) => call(() => api(`/db/${db!.id}/conversations/${h.id}`, { method: "PATCH", body }));
  const save = () => {
    setEditing(false);
    const t = name.trim();
    if (t !== label) patch({ title: t && t !== h.question ? t : null });
  };

  if (editing) {
    return (
      <div className="rounded-lg bg-hover p-2">
        <input autoFocus value={name} onChange={(e) => setName(e.target.value)} onBlur={save} aria-label="Tên cuộc hội thoại"
          onKeyDown={(e) => { if (e.key === "Enter") save(); if (e.key === "Escape") { e.stopPropagation(); setEditing(false); } }}
          className="w-full rounded-md border border-accent bg-surface px-2 py-1.5 text-[13px] outline-none" />
      </div>
    );
  }

  const item = "w-full rounded-md px-2.5 py-1.5 text-left text-[13px] hover:bg-hover";
  return (
    <div ref={box} className={cx("group relative rounded-lg hover:bg-hover", (active || menu) && "bg-hover")}>
      <button onClick={onOpen} className="flex w-full flex-col gap-1 p-2.5 pr-9 text-left">
        <span className={cx("line-clamp-2 text-pretty text-[13px] leading-[1.4] text-ink", h.input_kind === "sql" && !h.title && "font-mono text-[12px]")}>{label}</span>
        {meta}
      </button>
      <button onClick={() => { setMenu(!menu); setConfirm(false); }} aria-label="Tùy chọn" aria-expanded={menu}
        className={cx("absolute right-1.5 top-2 grid size-7 place-items-center rounded-md text-muted hover:bg-line hover:text-ink",
          menu ? "visible" : "invisible group-hover:visible group-focus-within:visible")}>
        <MoreHorizontal size={15} />
      </button>
      {menu && (
        <div role="menu" className="absolute right-1.5 top-10 z-30 flex w-[168px] flex-col rounded-lg border border-line bg-raised p-1 shadow-[0_10px_28px_rgba(0,0,0,.45)]">
          {confirm ? (
            <>
              <span className="px-2.5 py-1.5 text-[12.5px] text-muted">Xóa cả cuộc hội thoại này?</span>
              <button role="menuitem" onClick={() => { setMenu(false); call(() => api(`/db/${db!.id}/conversations/${h.id}`, { method: "DELETE" }).then(() => onDeleted?.())); }}
                className={cx(item, "text-bad")}>Xóa</button>
              <button role="menuitem" onClick={() => setConfirm(false)} className={item}>Hủy</button>
            </>
          ) : (
            <>
              <button role="menuitem" onClick={() => { setMenu(false); setName(label); setEditing(true); }} className={item}>Sửa tên</button>
              <button role="menuitem" onClick={() => { setMenu(false); patch({ pinned: !h.pinned }); }} className={item}>{h.pinned ? "Bỏ ghim" : "Ghim"}</button>
              <button role="menuitem" onClick={() => setConfirm(true)} className={cx(item, "text-bad")}>Xóa</button>
            </>
          )}
        </div>
      )}
      {error && <p className="px-2.5 pb-2 text-[12px] text-bad">{error}</p>}
    </div>
  );
}
