import { useState } from "react";
import { api } from "../api";
import { Button, ErrorNote } from "./ui";

/** Hủy lần đồng bộ đang chạy. Bấm lần đầu mới hỏi lại, để khỏi hủy nhầm. Hủy xong, trạng thái lần chạy đổi sang "Đã hủy" ở vòng cập nhật sau. */
export function CancelSyncButton({ dbId, onDone }: { dbId: number; onDone?: () => void }) {
  const [asking, setAsking] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const cancel = async () => {
    setBusy(true); setError(null);
    try {
      await api(`/db/${dbId}/source/cancel`, { method: "POST" });
      setAsking(false);
      onDone?.();
    } catch (e) {
      setError(e instanceof Error ? e.message : "Không hủy được.");
    } finally { setBusy(false); }
  };

  if (!asking) {
    return <Button size="sm" variant="danger" onClick={() => setAsking(true)}>Hủy đồng bộ</Button>;
  }
  return (
    <span className="flex flex-wrap items-center gap-1.5 text-[12.5px]" role="group" aria-label="Xác nhận hủy đồng bộ">
      <span className="text-muted">Hủy lần này? Bảng đang chép sẽ được hoàn tác.</span>
      <Button size="sm" variant="danger" disabled={busy} onClick={cancel}>{busy ? "Đang hủy…" : "Hủy đồng bộ"}</Button>
      <Button size="sm" variant="ghost" disabled={busy} onClick={() => setAsking(false)}>Tiếp tục chạy</Button>
      {error && <span className="basis-full"><ErrorNote>{error}</ErrorNote></span>}
    </span>
  );
}
