import { useCallback, useEffect, useState } from "react";
import { api } from "../api";
import { LLM_CHANGED } from "../llmStatus";
import { Button, cx, ErrorNote, fmtDate, Segmented } from "./ui";

interface Provider { id: string; label: string; models: string[] }
type Scope = "shared" | "database";
interface Saved { provider: string; model: string; models?: string[] | null; key_hint: string; updated_at: string; updated_by: string | null }
interface ModelState { model: string; state: "ready" | "skipped"; until: number | null; reason: string | null }
interface KeyInfo { current: Saved | null; shared: Saved | null; providers: Provider[]; runtime: { current: string | null; models: ModelState[] } | null }
const SCOPES: [Scope, string][] = [["shared", "Mọi database"], ["database", "Riêng database này"]];
const SCOPE_VI: Record<Scope, string> = { shared: "dùng chung cho mọi database", database: "riêng database này" };
const UNKNOWN = "Không nhận ra";

/** Cắm API key LLM: chỉ cần dán khóa. LVDA nhận nhà cung cấp theo định dạng khóa, lấy danh sách model của khóa, xếp từ yếu tới
    mạnh; đang chat mà model hết hạn mức thì tự chuyển sang model mạnh hơn. Khóa không bao giờ được gửi ngược về trình duyệt. */
export function LlmKeyPanel({ dbId, canEdit }: { dbId: number; canEdit: boolean }) {
  const [info, setInfo] = useState<KeyInfo | null>(null);
  const [editing, setEditing] = useState(false);
  const [key, setKey] = useState("");
  const [provider, setProvider] = useState<string | null>(null);  // chỉ khi khóa không rõ nhà cung cấp
  const [askProvider, setAskProvider] = useState(false);
  const [busy, setBusy] = useState(false);
  const [confirmRemove, setConfirmRemove] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [scope, setScope] = useState<Scope>("shared");

  const apply = useCallback((d: KeyInfo) => {
    setInfo(d); setScope(d.current ? "database" : "shared"); setKey(""); setProvider(null); setAskProvider(false);
  }, []);
  const load = useCallback(() => api<KeyInfo>(`/db/${dbId}/settings/llm-key`).then(apply).catch((e) => setError(e.message)), [dbId, apply]);
  useEffect(() => { load(); }, [load]);

  if (!info) return <ErrorNote>{error}</ErrorNote>;
  const cur = info.current ?? info.shared;
  const curScope: Scope = info.current ? "database" : "shared";
  const label = (id: string) => info.providers.find((p) => p.id === id)?.label ?? id;

  const save = async () => {
    setBusy(true); setError(null);
    try {
      apply(await api<KeyInfo>(`/db/${dbId}/settings/llm-key`, { method: "PUT", body: { api_key: key.trim(), provider, scope } }));
      setEditing(false);
      window.dispatchEvent(new Event(LLM_CHANGED));
    } catch (e) {
      const msg = e instanceof Error ? e.message : "Không lưu được.";
      if (msg.startsWith(UNKNOWN)) setAskProvider(true);  // khóa không theo định dạng quen thuộc: cho chọn nhà cung cấp
      setError(msg);
    } finally { setBusy(false); }
  };
  const remove = async () => {
    setBusy(true); setError(null);
    try { apply(await api<KeyInfo>(`/db/${dbId}/settings/llm-key?scope=${curScope}`, { method: "DELETE" })); setConfirmRemove(false); window.dispatchEvent(new Event(LLM_CHANGED)); }
    catch (e) { setError(e instanceof Error ? e.message : "Không xóa được."); } finally { setBusy(false); }
  };

  const showForm = canEdit && (editing || !cur);
  const states = info.runtime?.models ?? (cur?.models ?? (cur ? [cur.model] : [])).map((m) => ({ model: m, state: "ready", until: null, reason: null } as ModelState));
  const using = info.runtime?.current ?? cur?.model;
  const at = (t: number) => new Date(t * 1000).toLocaleTimeString("vi-VN", { hour: "2-digit", minute: "2-digit" });

  return (
    <div className="flex flex-col gap-3">
      {cur && !editing && (
        <div className="flex flex-col gap-3 rounded-lg border border-line-strong px-3.5 py-3">
          <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
            <span className="flex min-w-0 flex-1 flex-col gap-0.5">
              <span className="text-[13px] text-ink">{label(cur.provider)}{using && <> đang dùng <span className="font-mono">{using}</span></>}</span>
              <span className="text-[12px] text-faint">Khóa <span className="font-mono">{cur.key_hint}</span>, {SCOPE_VI[curScope]}. Lưu bởi {cur.updated_by ?? "—"} ngày {fmtDate(cur.updated_at)}</span>
            </span>
            {canEdit && !confirmRemove && (
              <>
                <Button size="sm" onClick={() => { setScope(curScope); setEditing(true); }}>Đổi khóa</Button>
                <Button size="sm" variant="ghost" onClick={() => setConfirmRemove(true)}>Xóa khóa</Button>
              </>
            )}
            {confirmRemove && (
              <>
                <span className="text-[12.5px] text-muted">{curScope === "shared" ? "Xóa khóa dùng chung? Database nào không có khóa riêng sẽ không hỏi được." : "Xóa khóa riêng?"}</span>
                <Button size="sm" variant="danger" disabled={busy} onClick={remove}>Xóa</Button>
                <Button size="sm" variant="ghost" onClick={() => setConfirmRemove(false)}>Hủy</Button>
              </>
            )}
          </div>
          {states.length > 1 && (
            <div className="flex flex-col gap-1.5">
              <span className="text-[12px] text-dim">Thứ tự dùng, yếu trước; model hết hạn mức thì tự chuyển sang model mạnh hơn</span>
              <ol className="flex flex-wrap gap-1.5">
                {states.map((m, i) => (
                  <li key={m.model} title={m.state === "skipped" ? `${m.reason ?? "tạm bỏ qua"}${m.until ? `, thử lại lúc ${at(m.until)}` : ""}` : undefined}
                    className={cx("inline-flex items-center gap-1.5 rounded-md border px-2 py-0.5 font-mono text-[11.5px]",
                      m.model === using ? "border-accent bg-selected text-ink" : m.state === "skipped" ? "border-line text-dim line-through" : "border-line text-muted")}>
                    <span className="text-dim">{i + 1}</span>{m.model}
                  </li>
                ))}
              </ol>
              {states.some((m) => m.state === "skipped") && (
                <span className="text-[12px] text-faint">
                  {states.filter((m) => m.state === "skipped").map((m) => `${m.model}: ${m.reason ?? "tạm bỏ qua"}${m.until ? `, thử lại lúc ${at(m.until)}` : ""}`).join("; ")}
                </span>
              )}
            </div>
          )}
        </div>
      )}
      {!cur && !canEdit && <p className="text-[13px] text-muted">Chưa cắm API key.</p>}

      {showForm && (
        <form className="flex flex-col gap-3" autoComplete="off" onSubmit={(e) => { e.preventDefault(); save(); }}>
          <Segmented size="sm" label="Áp dụng cho" value={scope} onChange={(v) => { setScope(v); setKey(""); }} options={SCOPES} />
          <label className="flex flex-col gap-1.5 text-[12px] text-muted">
            API key
            <input className="h-9 rounded-md border border-line-strong bg-paper px-2.5 font-mono text-[13px] outline-none focus:border-accent"
              type="password" value={key} onChange={(e) => { setKey(e.target.value); setAskProvider(false); setProvider(null); }}
              autoComplete="new-password" spellCheck={false} name="lvda-llm-key" placeholder="Dán API key của Gemini, OpenAI, Groq, DeepSeek, Mistral…" />
          </label>
          {askProvider && (
            <div className="flex flex-wrap gap-1.5" role="radiogroup" aria-label="Nhà cung cấp">
              {info.providers.map((p) => (
                <button key={p.id} type="button" role="radio" aria-checked={provider === p.id} onClick={() => setProvider(p.id)}
                  className={cx("h-8 rounded-md border px-3 text-[13px]", provider === p.id ? "border-accent bg-selected text-ink" : "border-line-strong text-muted hover:bg-hover hover:text-ink")}>
                  {p.label}
                </button>
              ))}
            </div>
          )}
          <ErrorNote>{error}</ErrorNote>
          <div className="flex gap-2">
            <Button type="submit" variant="primary" size="sm" disabled={busy || key.trim().length < 16 || (askProvider && !provider)}>
              {busy ? "Đang kiểm tra khóa và lấy danh sách model…" : "Kiểm tra và lưu"}
            </Button>
            {cur && <Button type="button" size="sm" variant="ghost" onClick={() => { setEditing(false); setError(null); load(); }}>Hủy</Button>}
          </div>
        </form>
      )}
      {!showForm && <ErrorNote>{error}</ErrorNote>}
    </div>
  );
}

interface JevSaved { key_hint: string; updated_at: string; updated_by: string | null }
interface JevInfo { current: JevSaved | null; shared: JevSaved | null; model: string }

/** Khóa JEV của TypeSafe (bộ phân loại có xác suất). Địa chỉ API cố định nên chỉ cần dán khóa. */
export function JevKeyPanel({ dbId, canEdit }: { dbId: number; canEdit: boolean }) {
  const [info, setInfo] = useState<JevInfo | null>(null);
  const [editing, setEditing] = useState(false);
  const [key, setKey] = useState("");
  const [busy, setBusy] = useState(false);
  const [confirmRemove, setConfirmRemove] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [scope, setScope] = useState<Scope>("shared");
  const url = `/db/${dbId}/settings/jev-key`;
  useEffect(() => { api<JevInfo>(url).then(setInfo).catch((e) => setError(e.message)); }, [url]);

  if (!info) return <ErrorNote>{error}</ErrorNote>;
  const cur = info.current ?? info.shared;
  const curScope: Scope = info.current ? "database" : "shared";
  const save = async () => {
    setBusy(true); setError(null);
    try { setInfo(await api<JevInfo>(url, { method: "PUT", body: { api_key: key, scope } })); setKey(""); setEditing(false); }
    catch (e) { setError(e instanceof Error ? e.message : "Không lưu được."); } finally { setBusy(false); }
  };
  const remove = async () => {
    setBusy(true); setError(null);
    try { setInfo(await api<JevInfo>(`${url}?scope=${curScope}`, { method: "DELETE" })); setConfirmRemove(false); }
    catch (e) { setError(e instanceof Error ? e.message : "Không xóa được."); } finally { setBusy(false); }
  };
  const showForm = canEdit && (editing || !cur);

  return (
    <div className="flex flex-col gap-3">
      {cur && !editing && (
        <div className="flex flex-wrap items-center gap-x-4 gap-y-2 rounded-lg border border-line-strong px-3.5 py-3">
          <span className="flex min-w-0 flex-1 flex-col gap-0.5">
            <span className="text-[13px] text-ink">TypeSafe <span className="font-mono">{info.model}</span></span>
            <span className="text-[12px] text-faint">Khóa <span className="font-mono">{cur.key_hint}</span>, {SCOPE_VI[curScope]}. Lưu bởi {cur.updated_by ?? "—"} ngày {fmtDate(cur.updated_at)}</span>
          </span>
          {canEdit && !confirmRemove && (
            <>
              <Button size="sm" onClick={() => { setScope(curScope); setEditing(true); }}>Đổi</Button>
              <Button size="sm" variant="ghost" onClick={() => setConfirmRemove(true)}>Xóa khóa</Button>
            </>
          )}
          {confirmRemove && (
            <>
              <span className="text-[12.5px] text-muted">{curScope === "shared" ? "Xóa khóa dùng chung?" : "Xóa khóa riêng?"}</span>
              <Button size="sm" variant="danger" disabled={busy} onClick={remove}>Xóa</Button>
              <Button size="sm" variant="ghost" onClick={() => setConfirmRemove(false)}>Hủy</Button>
            </>
          )}
        </div>
      )}
      {!cur && !canEdit && <p className="text-[13px] text-muted">Chưa cắm khóa JEV.</p>}
      {showForm && (
        <form className="flex flex-wrap items-end gap-2" autoComplete="off" onSubmit={(e) => { e.preventDefault(); save(); }}>
          <div className="basis-full"><Segmented size="sm" label="Áp dụng cho" value={scope} onChange={setScope} options={SCOPES} /></div>
          <label className="flex min-w-[240px] flex-1 flex-col gap-1.5 text-[12px] text-muted">
            API key TypeSafe
            <input className="h-9 rounded-md border border-line-strong bg-paper px-2.5 font-mono text-[13px] outline-none focus:border-accent"
              type="password" value={key} onChange={(e) => setKey(e.target.value)} autoComplete="new-password" spellCheck={false}
              name="lvda-jev-key" placeholder="apikey_…" />
          </label>
          <Button type="submit" variant="primary" size="sm" disabled={busy || !key.trim()}>{busy ? "Đang kiểm tra khóa…" : "Kiểm tra và lưu"}</Button>
          {cur && <Button type="button" size="sm" variant="ghost" onClick={() => { setEditing(false); setKey(""); setError(null); }}>Hủy</Button>}
        </form>
      )}
      <ErrorNote>{error}</ErrorNote>
    </div>
  );
}
