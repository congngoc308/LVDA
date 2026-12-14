import { CheckCircle2, Circle, ClipboardPaste, Copy, Eye, EyeOff, Loader2, RotateCw, XCircle } from "lucide-react";
import { useEffect, useMemo, useRef, useState } from "react";
import { Link, useNavigate, useSearchParams } from "react-router-dom";
import { api, apiStream } from "../api";
import { FirstSyncView, firstSyncPath, initialRun, markFirstSyncSeen, readTracked, trackFirstSync } from "../components/FirstSync";
import { ChooseTables, summarize } from "../components/ChooseTables";
import { Button, cx, ErrorNote } from "../components/ui";
import { useSession } from "../session";
import {
  buildDsn, type CheckResult, type CheckStep, cleanConnection, randomPassword, readOnlyRoleSql, type ConnFields, DEFAULT_PORT, defaultPicks, ENV_LABEL, type Environment, guessEnv, KIND_LABEL, num,
  parseConnection, type Picks, progressOf, SCHEDULES, type SourceKind, useSource,
} from "../sources";

const EMPTY: ConnFields = { kind: "postgres", host: "", port: DEFAULT_PORT.postgres, database: "", user: "", password: "", schema: "", params: "" };
type Step = 1 | 2 | 3 | 4;

/** Bỏ khoảng trắng và dấu < > (chỗ cần thay trong hướng dẫn) lỡ dán vào các ô. */
const tidy = (v: string) => v.trim().replace(/^<(.*)>$/, "$1").trim();

/** Ô nhập có nhãn; lỗi nằm ngoài label để không bị đọc gộp vào tên ô. */
function Field({ label, error, children, className }: { label: string; error?: string | null; children: React.ReactNode; className?: string }) {
  return (
    <div className={cx("flex flex-col gap-1 text-[13px]", className)}>
      <label className="flex flex-col gap-1"><span className="font-medium">{label}</span>{children}</label>
      {error && <span role="alert" className="text-[12px] text-bad">{error}</span>}
    </div>
  );
}
const inputCls = (bad: boolean) => cx("h-9 w-full rounded-md border bg-surface px-2.5 text-[13px]", bad ? "border-bad ring-1 ring-bad/30" : "border-line");

/** Cột trái: 4 bước, bước đã xong có tóm tắt và nút Sửa (khóa khi đã bắt đầu sao chép). */
function Rail({ step, reached, summaries, locked, busy, onEdit }: {
  step: Step; reached: Step; summaries: Partial<Record<Step, React.ReactNode>>; locked: boolean; busy: boolean; onEdit: (s: Step) => void;
}) {
  const titles: Record<Step, string> = { 1: "Nguồn", 2: "Kiểm tra", 3: "Chọn bảng", 4: "Đồng bộ lần đầu" };
  return (
    <ol className="flex flex-col">
      {([1, 2, 3, 4] as Step[]).map((s) => {
        const done = s < reached || (s === 4 && !!summaries[4]);
        const active = s === step;
        // bước đã tới được (và chưa bắt đầu sao chép) thì bấm cả dòng để quay lại
        const clickable = !locked && !active && s <= reached && s < 4;
        return (
          <li key={s} className={cx("relative flex gap-3 rounded-md pb-6 last:pb-0", clickable && "cursor-pointer")}
            onClick={clickable ? () => onEdit(s) : undefined} role={clickable ? "button" : undefined} tabIndex={clickable ? 0 : undefined}
            onKeyDown={clickable ? (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); onEdit(s); } } : undefined}
            aria-label={clickable ? `Quay lại bước ${s}` : undefined}>
            {s < 4 && <span className={cx("absolute left-[13px] top-7 h-[calc(100%-24px)] w-px", done ? "bg-good" : "bg-line")} aria-hidden />}
            {s === 4 && busy ? (
              <span className="z-[1] size-[27px] shrink-0 animate-spin rounded-full border-2 border-line-strong border-t-accent" aria-label="Đang đồng bộ" />
            ) : (
              <span className={cx("num z-[1] grid size-[27px] shrink-0 place-items-center rounded-full text-[12px] font-semibold",
                done ? (s === 4 ? "lv-pop bg-teal text-paper" : "bg-good text-paper") : active ? "bg-accent text-on-accent" : "border border-line-strong bg-surface text-muted")}>
                {done ? <CheckCircle2 size={16} /> : s}
              </span>
            )}
            <div className="min-w-0 flex-1 pt-0.5">
              <div className="flex items-center gap-2">
                <span className={cx("text-[13.5px]", active || done ? "font-semibold" : "text-muted", clickable && "hover:text-accent")}>{titles[s]}</span>
                {clickable && <span className="ml-auto text-[12px] text-accent">Quay lại</span>}
              </div>
              {summaries[s] && <div className="mt-0.5 break-words text-[12px] text-muted">{summaries[s]}</div>}
            </div>
          </li>
        );
      })}
    </ol>
  );
}

const CHECK_ICON: Record<CheckStep["status"], React.ReactNode> = {
  ok: <CheckCircle2 size={17} className="text-good" />, fail: <XCircle size={17} className="text-bad" />,
  running: <Loader2 size={17} className="animate-spin text-accent" />,
  pending: <Circle size={17} className="text-line-strong" />, skip: <Circle size={17} className="text-line-strong" />,
};
const PENDING: CheckStep[] = (["network", "auth", "readonly", "schema"] as const).map((id, i) => (
  { id, label: ["Mạng", "Xác thực", "Role chỉ đọc", "Đọc schema"][i], status: "pending", detail: null }));

/** Một bước kiểm tra: chưa chạy thì tối và không mô tả; xong thì một câu ngắn; lỗi thì nguyên nhân + việc cần làm. */
function CheckRow({ c }: { c: CheckStep }) {
  const idle = c.status === "pending" || c.status === "skip";
  return (
    <li className={cx("flex items-start gap-3 border-t border-line px-4 py-3 first:border-t-0 transition-opacity", idle && "opacity-45")}>
      <span className="mt-0.5">{CHECK_ICON[c.status]}</span>
      <span className="min-w-0 flex-1">
        <span className={cx("block text-[13.5px] font-medium", idle && "text-muted")}>{c.label}</span>
        {c.status === "running" && <span className="block text-[12.5px] text-muted">Đang kiểm tra…</span>}
        {c.status === "ok" && <span className="block text-[12.5px] text-muted">{c.detail}</span>}
        {c.status === "fail" && (
          <span className="mt-1 flex flex-col gap-1 text-[12.5px]">
            <span><span className="font-medium text-bad">Nguyên nhân: </span><span className="text-ink-2">{c.detail}</span></span>
            {c.fix && <span><span className="font-medium text-ink">Cần làm: </span><span className="text-ink-2">{c.fix}</span></span>}
            {c.extra && c.extra.length > 0 && (
              <details className="text-muted">
                <summary className="cursor-pointer select-none text-[12px] hover:text-ink">Xem chi tiết kỹ thuật</summary>
                <ul className="mt-1 list-disc pl-5 text-[12px]">{c.extra.map((x) => <li key={x}>{x}</li>)}</ul>
              </details>
            )}
          </span>
        )}
      </span>
    </li>
  );
}

/** Kết nối database theo 4 bước: Nguồn → Kiểm tra (mạng, xác thực, role chỉ đọc, đọc schema) → Chọn bảng → Đồng bộ lần đầu.
 * `?copy=<id>`: mở thẳng bước 4 của nguồn đó (quay lại từ thông báo nổi hoặc tải lại trang). */
export default function ConnectPage() {
  const { canConnect, refresh, selectDb } = useSession();
  const nav = useNavigate();
  const [params] = useSearchParams();
  const copyId = Number(params.get("copy")) || null;
  const [step, setStep] = useState<Step>(copyId ? 4 : 1);
  const [reached, setReached] = useState<Step>(copyId ? 4 : 1);
  const [f, setF] = useState<ConnFields>(EMPTY);
  const [paste, setPaste] = useState("");
  const [pasted, setPasted] = useState<{ text: string; bad: boolean } | null>(null);
  const [rolePw, setRolePw] = useState(randomPassword);
  const [showPw, setShowPw] = useState(false);
  const [demos, setDemos] = useState<{ label: string; kind: SourceKind; dsn: string }[]>([]);
  const [result, setResult] = useState<CheckResult | null>(null);
  const [checking, setChecking] = useState(false);
  /** các bước đang chạy, cập nhật dần theo luồng từ server */
  const [live, setLive] = useState<CheckStep[] | null>(null);
  const [picks, setPicks] = useState<Picks>({});
  const [name, setName] = useState("");
  const [env, setEnv] = useState<Environment>("prod");
  const [schedule, setSchedule] = useState(60);
  const [creating, setCreating] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);
  const [created, setCreated] = useState<number | null>(copyId);
  const [celebrate, setCelebrate] = useState(false);
  const seq = useRef(0);
  const { state: synced } = useSource(created, created !== null);
  const run = initialRun(synced);
  const runDone = !!run && run.status !== "running";

  // mở bằng ?copy=<id> khi trang đang mở sẵn (bấm thông báo nổi): chuyển thẳng sang bước 4 của nguồn đó
  useEffect(() => {
    if (copyId && copyId !== created) { setCreated(copyId); setStep(4); setReached(4); }
  }, [copyId]); // eslint-disable-line react-hooks/exhaustive-deps

  // xong mà người dùng chưa thấy màn hoàn tất: chạy hoạt cảnh (đợi tab trình duyệt hiện lại nếu đang ẩn), rồi đánh dấu đã xem
  useEffect(() => {
    if (!runDone || created === null) return;
    const t = readTracked();
    if (t?.id !== created || t.seen) return;
    const show = () => { if (document.hidden) return false; setCelebrate(true); markFirstSyncSeen(created); return true; };
    if (show()) return;
    const onVis = () => { if (show()) document.removeEventListener("visibilitychange", onVis); };
    document.addEventListener("visibilitychange", onVis);
    return () => document.removeEventListener("visibilitychange", onVis);
  }, [runDone, created]);

  useEffect(() => { if (canConnect) api<typeof demos>("/sources/demo").then(setDemos).catch(() => {}); }, [canConnect]);

  const go = (s: Step) => { setStep(s); setReached((r) => (s > r ? s : r)); };
  const set = (patch: Partial<ConnFields>) => {
    setF((cur) => {
      const next = { ...cur, ...patch };
      if (patch.kind && patch.kind !== cur.kind && cur.port === DEFAULT_PORT[cur.kind]) next.port = DEFAULT_PORT[patch.kind];
      return next;
    });
    if (reached > 1) setReached(1); // đổi nguồn thì kết quả kiểm tra và bảng đã chọn không còn đúng
  };
  const ready = !!(f.host.trim() && f.database.trim() && f.user.trim());

  const runCheck = async (raw: ConnFields) => {
    const fields = { ...raw, host: tidy(raw.host), user: tidy(raw.user), password: tidy(raw.password), database: tidy(raw.database), schema: tidy(raw.schema) };
    if (JSON.stringify(fields) !== JSON.stringify(raw)) setF(fields);
    const my = ++seq.current;
    go(2);
    setChecking(true); setResult(null); setLive(PENDING);
    try {
      let r: CheckResult | null = null;
      await apiStream("/sources/test/stream", { kind: fields.kind, dsn: buildDsn(fields), schema_name: fields.kind === "postgres" ? fields.schema.trim() || null : null },
        (ev) => {
          if (my !== seq.current) return;
          if (ev.type === "step") { const st = ev.step as CheckStep; setLive((cur) => (cur ?? PENDING).map((c) => (c.id === st.id ? st : c))); }
          else if (ev.type === "result") r = ev.result as CheckResult;
          else if (ev.type === "error") throw new Error(String(ev.message));
        });
      if (my !== seq.current) return;
      if (!r) throw new Error("Máy chủ LVDA không trả kết quả kiểm tra.");
      const r2: CheckResult = r;
      setResult(r2); setLive(null);
      // để trống ô Schema thì LVDA tự chọn: ghi lại schema đã chọn để bước tạo nguồn dùng đúng schema đó
      if (r2.schema && !fields.schema && fields.kind === "postgres") setF((cur) => ({ ...cur, schema: r2.schema! }));
      if (r2.checks.some((c) => c.id === "readonly" && c.status === "fail")) setRolePw(randomPassword());
      if (r2.ok && r2.tables) {
        const tables = r2.tables;
        // kiểm tra lại (đổi user, mật khẩu...) thì giữ những gì đã tuỳ chỉnh cho bảng còn tồn tại
        setPicks((cur) => {
          const next = defaultPicks(tables);
          for (const k of Object.keys(next)) if (cur[k] && tables.find((t) => t.name === k)?.readable) next[k] = cur[k];
          return next;
        });
        setName((n) => n || fields.database.trim());
        setEnv(guessEnv(fields.host));
        // đạt cả 4 bước: để người dùng thấy 4 dấu xanh một nhịp rồi tự sang Chọn bảng
        setTimeout(() => { if (my === seq.current) go(3); }, 600);
      }
    } catch (e) {
      if (my === seq.current) setLive(null);
      if (my === seq.current) setResult({ ok: false, checks: [], error: { message: e instanceof Error ? e.message : "Không kiểm tra được.", field: null } });
    } finally { if (my === seq.current) setChecking(false); }
  };
  const fill = (text: string) => {
    const c = cleanConnection(text);
    if (c.error) { setPasted({ text: c.error, bad: true }); return; }
    const p = parseConnection(c.text);
    if (!p) { setPasted({ text: "Không nhận ra chuỗi này. Dạng hợp lệ: postgresql://…, mysql://… hoặc jdbc:…", bad: true }); return; }
    const next = { ...EMPTY, ...p, port: p.port || DEFAULT_PORT[p.kind ?? "postgres"] } as ConnFields;
    setF(next); setPaste(""); setReached(1);
    setPasted({ text: `Đã điền từ chuỗi kết nối ${KIND_LABEL[next.kind]}${p.params ? ` (giữ tham số ${p.params})` : ""}`
      + (c.notes.length ? `; ${c.notes.join("; ")}` : "") + ".", bad: false });
    if (next.host && next.database && next.user) void runCheck(next); // dán đủ thông tin thì kiểm tra luôn
  };

  const sum = useMemo(() => (result?.tables ? summarize(result.tables, picks) : null), [result, picks]);
  const fieldError = (k: keyof ConnFields) => (step === 1 && result?.error?.field === k ? result.error.message : null);
  const schemaName = result?.schema ?? (f.schema.trim() || (f.kind === "postgres" ? "public" : f.database));
  const readonlyFailed = result?.checks.some((c) => c.id === "readonly" && c.status === "fail");

  const create = async () => {
    if (!sum) return;
    setCreating(true); setError(null);
    try {
      const r = await api<{ database_id: number }>("/sources", {
        body: {
          kind: f.kind, dsn: buildDsn(f), schema_name: f.kind === "postgres" ? f.schema.trim() || null : null, name: name.trim(),
          environment: env, schedule_minutes: schedule, lookback_minutes: 5,
          tables: sum.toSync.map((t) => ({ name: t.name, cursor: picks[t.name].cursor })),
        },
      });
      setCreated(r.database_id);
      trackFirstSync(r.database_id);
      go(4);
      nav(firstSyncPath(r.database_id), { replace: true }); // tải lại trang vẫn thấy tiến độ
      await refresh();
    } catch (e) { setError(e instanceof Error ? e.message : "Không kết nối được."); }
    finally { setCreating(false); }
  };

  if (!canConnect) return <p className="p-8 text-muted">Chỉ engineer mới kết nối được nguồn dữ liệu mới.</p>;

  // mở lại từ ?copy=<id> thì form đã trống: tóm tắt 3 bước đầu lấy từ trạng thái nguồn
  const fromForm = !!f.host;
  const summaries: Partial<Record<Step, React.ReactNode>> = {
    1: reached > 1 && (fromForm
      ? <span className="font-mono">{f.kind === "postgres" ? "postgresql" : "mysql"}://{f.user}@{f.host}:{f.port}/{f.database}</span>
      : synced && <span className="font-mono">{synced.dsn_masked}</span>),
    2: reached > 2 && "Mạng, xác thực, role chỉ đọc, đọc schema: đạt cả 4",
    3: reached > 3 && (fromForm
      ? sum && `${sum.toSync.length}/${sum.total} bảng trong ${schemaName}, khoảng ${num(sum.rows)} dòng`
      : synced && `${synced.tables.length} bảng trong ${synced.source_schema}`),
    4: created !== null && run && (!runDone ? `${progressOf(run).pct}%`
      : run.status === "ok" ? "Hoàn tất." : run.status === "failed" ? "Thất bại: xem chi tiết." : run.status === "cancelled" ? "Đã hủy." : "Xong, có bảng lỗi."),
  };
  const from = fromForm ? `${f.database}.${schemaName}` : synced ? `${synced.name}.${synced.source_schema}` : "";

  return (
    <div className="flex h-full flex-col">
      <div className="flex items-center gap-2 border-b border-line bg-paper px-6 py-3 text-[13px]">
        <Link to="/sources" className="text-muted hover:text-ink">Nguồn dữ liệu</Link>
        <span className="text-faint">/</span>
        <span className="font-medium">Kết nối database</span>
        <Button size="sm" className="ml-auto" onClick={() => nav(created ? `/sources?id=${created}` : "/sources")}>Đóng</Button>
      </div>
      <div className="grid min-h-0 flex-1 md:grid-cols-[300px_minmax(0,1fr)]">
        <aside className="border-b border-line bg-surface p-6 md:border-b-0 md:border-r">
          <Rail step={step} reached={reached} summaries={summaries} locked={created !== null} busy={created !== null && !!run && !runDone}
            onEdit={(s) => setStep(s)} />
        </aside>

        <section aria-label="Bước hiện tại" className="scroll-thin min-h-0 overflow-y-auto bg-paper">
          <div className="mx-auto flex max-w-[900px] flex-col gap-4 p-6">
            {step === 1 && (
              <>
                <div>
                  <h2 className="text-[17px] font-semibold">Nguồn</h2>
                  <p className="text-[13px] text-muted">Dán chuỗi kết nối để tự điền, hoặc điền từng ô. Dùng một user chỉ có quyền SELECT.</p>
                </div>
                <div className="flex flex-col gap-1.5">
                  <div className="relative">
                    <ClipboardPaste size={15} className="pointer-events-none absolute left-2.5 top-1/2 -translate-y-1/2 text-faint" />
                    <input value={paste} aria-label="Dán chuỗi kết nối" spellCheck={false} autoComplete="off"
                      placeholder="postgresql://…, mysql://… hoặc jdbc:…"
                      onChange={(e) => { setPaste(e.target.value); if (/:\/\//.test(e.target.value)) fill(e.target.value); }}
                      className="h-10 w-full rounded-md border border-dashed border-line-strong bg-surface pl-8 pr-2.5 font-mono text-[13px] focus:border-solid" />
                  </div>
                  <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-[12px] text-muted">
                    {pasted ? <span role={pasted.bad ? "alert" : undefined} className={cx(pasted.bad && "text-bad")}>{pasted.text}</span>
                      : <span>Dán nguyên chuỗi lấy từ trang quản trị database, kể cả chuỗi của user quản trị: LVDA sẽ hướng dẫn tạo user chỉ đọc.</span>}
                    {demos.length > 0 && <>
                      <span className="ml-auto">Thử nhanh:</span>
                      {demos.map((d) => (
                        <button key={d.label} type="button" onClick={() => fill(d.dsn)}
                          className="rounded-full border border-line bg-surface px-2.5 py-0.5 text-ink-2 hover:border-accent hover:text-accent">{d.label}</button>
                      ))}
                    </>}
                  </div>
                </div>
                <div className="flex flex-col gap-3 rounded-lg border border-line bg-surface p-4">
                  <div role="radiogroup" aria-label="Loại database" className="flex gap-1.5">
                    {(["postgres", "mysql"] as SourceKind[]).map((k) => (
                      <button key={k} type="button" role="radio" aria-checked={f.kind === k} onClick={() => set({ kind: k })}
                        className={cx("rounded-md border px-3 py-1.5 text-[13px]", f.kind === k ? "border-accent bg-accent-soft font-medium text-accent" : "border-line hover:bg-sunk")}>
                        {KIND_LABEL[k]}
                      </button>
                    ))}
                  </div>
                  <div className="grid gap-3 sm:grid-cols-[1fr_110px]">
                    <Field label="Host" error={fieldError("host")}>
                      <input className={cx(inputCls(!!fieldError("host")), "font-mono")} value={f.host} onChange={(e) => set({ host: e.target.value })} placeholder="db.congty.vn" spellCheck={false} autoComplete="off" />
                    </Field>
                    <Field label="Cổng" error={fieldError("port")}>
                      <input className={cx(inputCls(!!fieldError("port")), "num")} value={f.port} inputMode="numeric" onChange={(e) => set({ port: e.target.value.replace(/\D/g, "") })} />
                    </Field>
                  </div>
                  <div className={cx("grid gap-3", f.kind === "postgres" && "sm:grid-cols-[1fr_200px]")}>
                    <Field label="Database" error={fieldError("database")}>
                      <input className={cx(inputCls(!!fieldError("database")), "font-mono")} value={f.database} onChange={(e) => set({ database: e.target.value })} spellCheck={false} />
                    </Field>
                    {f.kind === "postgres" && (
                      <Field label="Schema" error={fieldError("schema")}>
                        <input className={cx(inputCls(!!fieldError("schema")), "font-mono")} value={f.schema} onChange={(e) => set({ schema: e.target.value })} placeholder="tự chọn" spellCheck={false} />
                      </Field>
                    )}
                  </div>
                  <div className="grid gap-3 sm:grid-cols-2">
                    <Field label="User" error={fieldError("user")}>
                      <input className={cx(inputCls(!!fieldError("user")), "font-mono")} value={f.user} onChange={(e) => set({ user: e.target.value })} placeholder="lvda_ro" spellCheck={false} autoComplete="off" />
                    </Field>
                    <div className="flex flex-col gap-1 text-[13px]">
                      <label htmlFor="source-pw" className="font-medium">Mật khẩu</label>
                      <span className="flex gap-1.5">
                        <input id="source-pw" className={cx(inputCls(!!fieldError("password")), "font-mono")} type={showPw ? "text" : "password"} value={f.password}
                          onChange={(e) => set({ password: e.target.value })} autoComplete="new-password" onKeyDown={(e) => e.key === "Enter" && ready && runCheck(f)} />
                        <Button type="button" onClick={() => setShowPw(!showPw)} aria-label={showPw ? "Ẩn mật khẩu" : "Hiện mật khẩu"}>{showPw ? <EyeOff size={15} /> : <Eye size={15} />}</Button>
                      </span>
                      {fieldError("password") && <span role="alert" className="text-[12px] text-bad">{fieldError("password")}</span>}
                    </div>
                  </div>
                </div>
                <div className="flex justify-end"><Button variant="primary" disabled={!ready} onClick={() => runCheck(f)}>Tiếp: kiểm tra kết nối</Button></div>
              </>
            )}

            {step === 2 && (
              <>
                <h2 className="text-[17px] font-semibold">Kiểm tra</h2>
                <ul className="flex flex-col rounded-lg border border-line bg-surface" aria-live="polite">
                  {(live ?? (result?.checks.length ? result.checks : PENDING)).map((c) => <CheckRow key={c.id} c={c} />)}
                </ul>
                {!checking && result && !result.ok && result.schemas && result.schemas.some((x) => x.tables) && (
                  <label className="flex flex-wrap items-center gap-2 text-[13px]">
                    <span className="font-medium">Schema</span>
                    <select className="h-8 rounded-md border border-line bg-surface px-2 font-mono text-[13px]" value={result.schema ?? ""}
                      onChange={(e) => { const next = { ...f, schema: e.target.value }; setF(next); void runCheck(next); }}>
                      {result.schemas.filter((x) => x.tables || x.name === result.schema).map((x) => (
                        <option key={x.name} value={x.name}>{x.name} ({x.tables} bảng)</option>
                      ))}
                    </select>
                    <span className="text-[12px] text-muted">LVDA tự chọn schema có bảng đọc được; đổi ở đây nếu cần.</span>
                  </label>
                )}
                {!checking && result && !result.ok && (
                  readonlyFailed ? (
                    <div className="flex flex-col gap-2.5 rounded-lg border border-warn/40 bg-surface px-4 py-3 text-[13px]">
                      <span className="font-medium">User <b className="font-mono">{f.user}</b> có quyền ghi, nên LVDA sẽ không dùng nó để đồng bộ.</span>
                      <ol className="flex list-decimal flex-col gap-1 pl-5 text-ink-2">
                        <li>Chép đoạn SQL dưới đây. Nó tạo user chỉ đọc <span className="font-mono">lvda_ro</span> với mật khẩu ngẫu nhiên đã điền sẵn.</li>
                        <li>Chạy nó trên database bằng chính user <span className="font-mono">{f.user}</span>: SQL Editor trên web (Neon, Supabase…) hoặc psql.</li>
                        <li>Bấm <b>Kiểm tra lại</b>: LVDA tự chuyển sang <span className="font-mono">lvda_ro</span> và kiểm tra lại, không cần sửa chuỗi kết nối.</li>
                      </ol>
                      <pre className="scroll-thin max-h-56 overflow-auto rounded border border-line bg-paper px-3 py-2 font-mono text-[12px] text-ink">{readOnlyRoleSql(f.kind, result.database ?? f.database, schemaName, rolePw)}</pre>
                      <span className="flex flex-wrap gap-1.5">
                        <Button size="sm" onClick={() => { void navigator.clipboard?.writeText(readOnlyRoleSql(f.kind, result.database ?? f.database, schemaName, rolePw)); setCopied(true); setTimeout(() => setCopied(false), 1500); }}>
                          <Copy size={13} /> {copied ? "Đã chép" : "Chép SQL"}
                        </Button>
                        <Button size="sm" variant="primary" onClick={() => { const next = { ...f, user: "lvda_ro", password: rolePw }; setF(next); void runCheck(next); }}>
                          Kiểm tra lại
                        </Button>
                        <Button size="sm" variant="ghost" onClick={() => setStep(1)}>Tự nhập user khác</Button>
                      </span>
                    </div>
                  ) : (
                    <div className="flex flex-wrap items-center gap-2">
                      {/* câu lỗi đã nằm ở bước hỏng phía trên; chỉ nhắc lại khi lỗi không thuộc bước nào */}
                      {!result.checks.some((c) => c.status === "fail") && <ErrorNote>{result.error?.message}</ErrorNote>}
                      <Button onClick={() => setStep(1)}>Sửa nguồn</Button>
                      <Button variant="ghost" onClick={() => runCheck(f)}><RotateCw size={14} /> Kiểm tra lại</Button>
                    </div>
                  )
                )}

              </>
            )}

            {step === 3 && sum && result?.tables && (
              <>
                <h2 className="text-[22px] font-semibold tracking-[-0.01em]">Chọn bảng</h2>

                <div className="grid items-end gap-2.5 sm:grid-cols-[minmax(0,1fr)_120px_140px]">
                  <Field label="Tên trong LVDA"><input className={inputCls(false)} value={name} maxLength={80} onChange={(e) => setName(e.target.value)} /></Field>
                  <Field label="Môi trường">
                    <select className={inputCls(false)} value={env} onChange={(e) => setEnv(e.target.value as Environment)}>
                      {(["prod", "staging", "dev"] as Environment[]).map((v) => <option key={v} value={v}>{ENV_LABEL[v]}</option>)}
                    </select>
                  </Field>
                  <Field label="Đồng bộ">
                    <select className={inputCls(false)} value={schedule} onChange={(e) => setSchedule(Number(e.target.value))}>
                      {SCHEDULES.map(([v, l]) => <option key={v} value={v}>{l}</option>)}
                    </select>
                  </Field>
                </div>

                {(result.schemas?.filter((x) => x.tables).length ?? 0) > 1 && (
                  <label className="flex flex-wrap items-center gap-2 text-[13px]">
                    <span className="font-medium">Schema</span>
                    <select className="h-8 rounded-md border border-line bg-surface px-2 font-mono text-[13px]" value={result.schema ?? ""}
                      onChange={(e) => { const next = { ...f, schema: e.target.value }; setF(next); void runCheck(next); }}>
                      {result.schemas!.filter((x) => x.tables).map((x) => <option key={x.name} value={x.name}>{x.name} ({x.tables} bảng)</option>)}
                    </select>
                  </label>
                )}

                <ChooseTables tables={result.tables} picks={picks} onChange={setPicks} disabled={creating} />

                <ErrorNote>{error}</ErrorNote>

                {/* chân trang dính đáy khung cuộn: số bảng, thanh tỉ lệ, nút kết nối */}
                <div className="sticky bottom-0 -mx-6 -mb-6 mt-auto border-t border-line bg-paper/95 px-6 py-3.5 backdrop-blur">
                  <div className="flex items-center gap-5">
                    <div className="flex min-w-0 flex-1 flex-col gap-1.5">
                      <span className="text-[13.5px]"><b className="num font-semibold">{sum.selected}</b><span className="text-muted"> / {sum.total} bảng</span></span>
                      <div className="flex h-1 max-w-[360px] overflow-hidden rounded bg-raised">
                        <span className="bg-accent transition-[width] duration-200" style={{ width: `${sum.total ? (sum.inc / sum.total) * 100 : 0}%` }} />
                        <span className="bg-dim transition-[width] duration-200" style={{ width: `${sum.total ? (sum.full / sum.total) * 100 : 0}%` }} />
                      </div>
                      <span className="flex flex-wrap gap-3 text-[11.5px] text-muted">
                        <span className="flex items-center gap-1.5"><span className="size-1.5 rounded-full bg-accent" />{sum.inc} tăng dần</span>
                        <span className="flex items-center gap-1.5"><span className="size-1.5 rounded-full bg-dim" />{sum.full} làm mới toàn bộ</span>
                        {sum.blocked > 0 && <span className="text-bad">{sum.blocked} bảng vượt 200.000 dòng, sẽ bỏ qua</span>}
                      </span>
                    </div>
                    <Button variant="primary" disabled={!sum.toSync.length || !name.trim() || creating} onClick={create}>
                      {creating ? "Đang kết nối…" : `Kết nối và đồng bộ ${sum.toSync.length} bảng`}
                    </Button>
                  </div>
                </div>
              </>
            )}

            {step === 4 && (
              run && created !== null ? (
                <FirstSyncView dbId={created} run={run} from={from} celebrate={celebrate}
                  onAsk={() => { selectDb(created); nav("/"); }} onMetrics={() => { selectDb(created); nav("/metrics?new=1"); }}
                  onSource={() => nav(`/sources?id=${created}`)} />
              ) : <p className="inline-flex items-center gap-1.5 pt-8 text-[13px] text-muted"><Loader2 size={14} className="animate-spin" /> Đang bắt đầu…</p>
            )}
          </div>
        </section>
      </div>
    </div>
  );
}
