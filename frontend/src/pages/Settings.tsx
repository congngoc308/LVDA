import { CircleHelp } from "lucide-react";
import { useCallback, useEffect, useState, type ReactNode } from "react";
import { api } from "../api";
import { BusinessCalendar } from "../components/BusinessCalendar";
import { JevKeyPanel, LlmKeyPanel } from "../components/LlmKey";
import { SqlView } from "../components/Sql";
import { Button, cx, ErrorNote, fmtDate, Pill } from "../components/ui";
import { useSession } from "../session";

interface RuleRow { rule: string; title: string; default_severity: string; enabled: boolean; severity: string }
interface SettingsData {
  rules: RuleRow[];
  llm: {
    provider: string; model: string; default_model: string; base_url: string | null; supported: string[]; planned: string[];
    models: { id: string; label: string; price_in: number; price_out: number }[];
    limits: { max_steps: number; max_tokens: number; max_fix_rounds: number };
  };
  execution: { timeout_ms: number; max_rows: number };
}
interface VQ { id: number; question: string; sql: string; metric_id: string | null; active: boolean; inactive_reason: string | null; created_at: string; approved_by_name: string }

const SEV = [["high", "Cao"], ["medium", "Trung bình"], ["low", "Thấp"]] as const;
const SEV_ON: Record<string, string> = { high: "bg-[oklch(0.52_0.18_25)] text-white", medium: "bg-[oklch(0.58_0.13_70)] text-white", low: "bg-neutral-solid text-white" };
const nf = (n: number) => n.toLocaleString("vi-VN");

/** Dấu ? cạnh tiêu đề: rê chuột hoặc focus để xem giải thích. */
function Help({ children }: { children: ReactNode }) {
  return (
    <span className="group relative inline-flex">
      <button type="button" aria-label="Giải thích" className="rounded text-faint hover:text-ink focus-visible:text-ink"><CircleHelp size={14} /></button>
      <span role="tooltip" className="pointer-events-none invisible absolute left-0 top-6 z-20 w-[280px] rounded-lg border border-line bg-raised px-3 py-2 text-[12.5px] font-normal leading-relaxed text-ink-2 opacity-0 shadow-[0_8px_24px_rgba(0,0,0,.4)] transition-opacity group-focus-within:visible group-focus-within:opacity-100 group-hover:visible group-hover:opacity-100">
        {children}
      </span>
    </span>
  );
}

/** Một nhóm cài đặt: cột trái là tên (giải thích nằm sau dấu ?), cột phải là nội dung. */
function Group({ id, title, note, children }: { id?: string; title: string; note?: ReactNode; children: ReactNode }) {
  return (
    <section id={id} className="flex flex-wrap gap-x-10 gap-y-4 border-t border-line py-6 first-of-type:border-t-0 first-of-type:pt-1">
      <div className="flex flex-[0_0_200px] flex-col gap-1.5">
        <h4 className="flex items-center gap-1.5 text-[14px] font-medium">{title}{note && <Help>{note}</Help>}</h4>
      </div>
      <div className="flex min-w-0 flex-[1_1_460px] flex-col gap-2.5">{children}</div>
    </section>
  );
}

export default function SettingsPage() {
  const { db } = useSession();
  const canEdit = db?.role === "engineer" && db.granted_via === "direct";
  const [data, setData] = useState<SettingsData | null>(null);
  const [rules, setRules] = useState<RuleRow[]>([]);
  const [vq, setVq] = useState<VQ[]>([]);
  const [open, setOpen] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);

  const load = useCallback(() => {
    if (!db) return;
    api<SettingsData>(`/db/${db.id}/settings`).then((d) => { setData(d); setRules(d.rules); }).catch((e) => setError(e.message));
    api<VQ[]>(`/db/${db.id}/verified-queries`).then(setVq).catch(() => {});
  }, [db]);
  useEffect(load, [load]);
  // /settings#llm (từ thông báo "chưa cắm API key"): cuộn thẳng tới phần cắm khóa
  useEffect(() => {
    if (window.location.hash !== "#llm") return;
    const t = setTimeout(() => document.getElementById("llm")?.scrollIntoView({ behavior: "smooth", block: "start" }), 300);
    return () => clearTimeout(t);
  }, [data]);

  const dirty = !!data && JSON.stringify(rules) !== JSON.stringify(data.rules);
  const save = async () => {
    if (!db) return;
    setError(null);
    try {
      const d = await api<SettingsData>(`/db/${db.id}/settings/rules`, { method: "PUT", body: { rules } });
      setData(d); setRules(d.rules); setSaved(true); setTimeout(() => setSaved(false), 2000);
    } catch (e) { setError(e instanceof Error ? e.message : "Không lưu được."); }
  };
  const update = (rule: string, patch: Partial<RuleRow>) => setRules((rs) => rs.map((r) => (r.rule === rule ? { ...r, ...patch } : r)));
  const sevLabel = (v: string) => SEV.find((s) => s[0] === v)?.[1] ?? v;

  const limits: [string, number, string][] = data ? [
    ["Bước tối đa mỗi câu", data.llm.limits.max_steps, "bước"],
    ["Token tối đa mỗi câu", data.llm.limits.max_tokens, "token"],
    ["Số vòng tự sửa", data.llm.limits.max_fix_rounds, "vòng"],
    ["Timeout truy vấn", data.execution.timeout_ms / 1000, "giây"],
    ["Số dòng trả về tối đa", data.execution.max_rows, "dòng"],
  ] : [];

  return (
    <div className="flex h-full flex-col">
      <div className="scroll-thin min-h-0 flex-1 overflow-y-auto px-7 pb-6">
        <div className="h-5" />
        {(!canEdit || saved) && (
          <p className="pb-4 text-[13px] text-muted">
            {!canEdit && "Chỉ engineer được gán trực tiếp mới đổi được."}
            {saved && <span className="text-good">Đã lưu.</span>}
          </p>
        )}
        <ErrorNote>{error}</ErrorNote>

        <Group title="Luật kiểm định" note="Cao làm câu trả lời Đỏ và kích hoạt tự sửa. Trung bình cho Vàng. Thấp chỉ ghi chú. Trang Đánh giá luôn dùng cấu hình mặc định.">
          <div className="flex flex-col">
            {rules.map((r) => (
              <div key={r.rule} className="grid grid-cols-[40px_minmax(0,1fr)_auto_30px] items-center gap-3 border-b border-line-soft py-[7px]">
                <span className={cx("font-mono text-[12px] text-faint", !r.enabled && "opacity-45")}>{r.rule}</span>
                <span className={cx("flex min-w-0 flex-col gap-px", !r.enabled && "opacity-45")}>
                  <span className="text-[13px] text-ink">{r.title}</span>
                  {r.severity !== r.default_severity && <span className="text-[11.5px] text-warn">đã đổi, mặc định {sevLabel(r.default_severity)}</span>}
                </span>
                <div className={cx("flex gap-0.5 rounded-md border border-raised p-0.5", !r.enabled && "opacity-45")} role="radiogroup" aria-label={`Mức độ ${r.rule}`}>
                  {SEV.map(([v, l]) => (
                    <button key={v} role="radio" aria-checked={r.severity === v} disabled={!canEdit || !r.enabled} onClick={() => update(r.rule, { severity: v })}
                      className={cx("h-6 whitespace-nowrap rounded px-[9px] text-[12px] disabled:cursor-not-allowed", r.severity === v ? SEV_ON[v] : "text-dim enabled:hover:text-ink-2")}>{l}</button>
                  ))}
                </div>
                <button role="switch" aria-checked={r.enabled} aria-label={`Bật ${r.rule}`} title="Bật/tắt" disabled={!canEdit}
                  onClick={() => update(r.rule, { enabled: !r.enabled })} data-on={r.enabled}
                  className="lv-switch cursor-pointer data-[on=true]:bg-accent disabled:cursor-not-allowed" />
              </div>
            ))}
          </div>
        </Group>

        {db && (
          <Group id="llm" title="Mô hình ngôn ngữ" note="Khóa được mã hóa khi lưu và không hiển thị lại, chỉ thấy 4 ký tự cuối. LVDA thử khóa với nhà cung cấp trước khi lưu. Khóa dùng chung cho mọi database hoặc riêng database này, chọn khi lưu. Chưa có khóa nào thì dùng khóa trong biến môi trường của máy chủ, nếu có.">
            <LlmKeyPanel dbId={db.id} canEdit={canEdit} />
          </Group>
        )}
        {db && (
          <Group id="jev" title="Bộ phân loại JEV" note="Không bắt buộc. Câu hỏi được phân loại bằng câu mẫu trên máy trước; câu nào chưa chắc mới hỏi JEV, JEV cũng chưa chắc thì mới hỏi LLM. JEV trả xác suất đã hiệu chỉnh nên nhanh và rẻ hơn hỏi LLM. Lấy khóa ở trang API Keys của TypeSafe. LVDA thử khóa trước khi lưu; khóa được mã hóa như khóa LLM.">
            <JevKeyPanel dbId={db.id} canEdit={canEdit} />
          </Group>
        )}

        {db && (
          <Group title="Lịch nghiệp vụ" note="Câu hỏi nhắc tới tên dịp (ví dụ “doanh thu mùa cao điểm 2025”) thì được hiểu thành khoảng ngày đã khai báo. Đã có sẵn Tết Nguyên đán, Trung thu, Giỗ Tổ, Valentine, 8/3, 30/4–1/5, 2/9, 20/10, 20/11, Black Friday, Cyber Monday, 11/11, 12/12, Giáng sinh; ngày âm lịch được tính theo từng năm.">
            <BusinessCalendar dbId={db.id} canEdit={db.role === "engineer"} />
          </Group>
        )}

        {data && (
          <Group title="Giới hạn" note="Áp cho mỗi câu hỏi. Đặt ở cấu hình máy chủ, chung cho mọi database.">
            <div className="flex flex-col">
              {limits.map(([k, v, unit]) => (
                <div key={k} className="flex items-center gap-4 border-b border-line-soft py-[9px]">
                  <span className="flex-1 text-[13px] text-ink">{k}</span>
                  <span className="num grid h-[30px] w-[76px] place-items-center rounded-md border border-line-strong bg-paper text-[13px] text-accent">{nf(v)}</span>
                  <span className="w-11 shrink-0 text-[12px] text-faint">{unit}</span>
                </div>
              ))}
            </div>
          </Group>
        )}

        {vq.length > 0 && (
        <Group title="Truy vấn mẫu đã duyệt">
          {(
            <ul className="flex flex-col">
              {vq.map((v) => (
                <li key={v.id} className="border-b border-line-soft last:border-b-0">
                  <button onClick={() => setOpen(open === v.id ? null : v.id)} className="flex w-full items-center gap-3 py-2.5 text-left hover:text-ink">
                    <span className="flex-1 text-[13px] text-ink-2">{v.question}</span>
                    {v.active ? <Pill tone="good">đang dùng</Pill> : <Pill tone="warn">tạm ẩn</Pill>}
                    <span className="whitespace-nowrap text-[12px] text-faint">{v.approved_by_name}, {fmtDate(v.created_at)}</span>
                  </button>
                  {open === v.id && (
                    <div className="pb-3">
                      {v.inactive_reason && <p className="mb-2 text-[12.5px] text-warn">{v.inactive_reason}</p>}
                      <SqlView sql={v.sql} maxHeight={220} />
                    </div>
                  )}
                </li>
              ))}
            </ul>
          )}
        </Group>
        )}
      </div>
      {dirty && canEdit && (
        <div className="flex shrink-0 items-center gap-2 border-t border-line-strong bg-selected px-7 py-3">
          <span className="flex-1 text-[13px] text-ink-2">Có thay đổi chưa lưu</span>
          <Button onClick={() => data && setRules(data.rules)}>Hủy</Button>
          <Button variant="primary" onClick={save}>Lưu thay đổi</Button>
        </div>
      )}
    </div>
  );
}
