import { CtaBand, PageHero, Section, SectionHead, usePageTitle, VerdictChip } from "../ui";

const STEPS = [
  ["Chặn đầu vào", "Câu xin dữ liệu cá nhân, câu bảo agent đổi cách làm hay ép sửa số bị từ chối ngay, kèm gợi ý câu hỏi làm được."],
  ["Hiểu lượt hội thoại", "Bộ nhớ hội thoại và JEV chạy song song. JEV trả lời một lần các câu hỏi đóng có xác suất: câu thuộc loại nào, nói gì với lượt trước, muốn dạng kết quả gì. Câu hỏi tiếp được viết lại thành câu đủ ý; câu hỏi “vì sao”, “giải thích” được trả lời bằng chữ từ dữ liệu thật."],
  ["Chuẩn hóa và tính kỳ", "Quét chỉ số, chiều và giá trị trên cả bản có dấu và không dấu. Kỳ thời gian tính bằng code, neo theo ngày dữ liệu mới nhất; cụm lạ thì LLM chỉ dịch sang cấu trúc, code tính ngày."],
  ["Khớp chỉ số chuẩn", "Câu khớp chỉ số đã chứng nhận thì dựng SQL thẳng từ định nghĩa YAML, không gọi LLM. Câu đã trả lời trước đó trên cùng phiên bản dữ liệu thì lấy từ cache."],
  ["Tìm ngữ cảnh", "Câu chưa có chỉ số đi qua 5 chỉ mục (bảng, cột, chỉ số, đường join, giá trị), mỗi chỉ mục tìm theo từ khóa và vector BGE-M3. Bảng bị cấm bị lọc ngay trong truy vấn tìm kiếm. Đường join chọn bằng cây Steiner có trọng số, có cảnh báo nhân dòng."],
  ["Viết SQL", "LLM trả JSON có kiểm lược đồ. Giá trị cá nhân chỉ đi dưới dạng tham số :pN, model không thấy giá trị thật."],
  ["Kiểm", "Chỉ nhận một câu SELECT hoặc WITH. sqlglot tách dấu vân tay lineage, áp 12 luật lineage và 7 luật đối chiếu với câu hỏi, khoảng 12 ms."],
  ["Sửa theo nguyên nhân", "Thiếu bảng thì nạp thêm bảng dự phòng, lỗi logic thì nhờ model sửa kèm phát hiện. Dừng khi lần sửa không tiến triển hoặc lượt đã dùng hết 30 giây."],
  ["Chạy và đối chiếu", "EXPLAIN chặn truy vấn quá nặng, rồi chạy bằng role chỉ đọc, tối đa 10 giây. SQL chuẩn của chỉ số chạy song song để đối chiếu."],
  ["Trả lời", "Câu trả lời dựng từ bảng kết quả; số nào không có trong kết quả thì bị loại. Câu vẫn Đỏ sau các vòng sửa có số ẩn sau lý do, người xem phải bấm mới thấy."],
];

const PRINT = [
  ["Phép đo", "SUM(i.price + i.freight_value)"],
  ["Cột đo", "fct_order_items.price, fct_order_items.freight_value"],
  ["Bộ lọc", "fct_orders.order_status = 'delivered'"],
  ["Join", "fct_orders.order_id = fct_order_items.order_id"],
  ["Cột thời gian", "fct_orders.purchased_at"],
  ["Độ chi tiết", "order"],
];

const RULES: [string, string, "high" | "medium" | "low"][] = [
  ["V01", "Định danh không tồn tại", "high"], ["V02", "Sai cột đo", "high"], ["V03", "Thiếu bộ lọc bắt buộc", "high"],
  ["V04", "Bộ lọc khác định nghĩa", "medium"], ["V05", "Nhân dòng do join", "high"], ["V06", "Sai hàm tổng hợp", "high"],
  ["V07", "Sai khóa thực thể", "high"], ["V08", "Sai cột thời gian", "medium"], ["V09", "Đường join chưa khai báo", "high"],
  ["V10", "Lộ cột nhạy cảm", "medium"], ["V11", "Dùng đối tượng ngừng dùng", "low"], ["V12", "Không phân tích được SQL", "medium"],
];
// luật đối chiếu SQL với chính câu hỏi (áp cho SQL do agent tự viết)
const QRULES: [string, string, "high" | "medium" | "low"][] = [
  ["Q01", "Lệch đối tượng câu hỏi", "high"], ["Q02", "Lệch số đo câu hỏi", "high"], ["Q03", "Thiếu hoặc sai kỳ thời gian", "high"],
  ["Q04", "Thiếu ngưỡng của câu hỏi", "high"], ["Q05", "Suy thuộc tính từ dữ liệu cá nhân", "high"],
  ["Q06", "Câu hỏi tiếp đổi bộ lọc của câu trước", "high"], ["Q07", "Cộng trùng bảng ảnh chụp", "high"],
];
const NOTES = [["I01", "Có bộ lọc thêm"], ["I02", "Lọc để còn 1 dòng mỗi đơn"], ["I03", "Chưa có định nghĩa để so"], ["I04", "Đọc thẳng bảng raw"], ["I05", "Chỉ số chưa chứng nhận"], ["I06", "LLM suy ra nguồn"]];
const SEV = { high: ["bg-bad-soft text-bad", "cao"], medium: ["bg-warn-soft text-warn", "vừa"], low: ["bg-raised text-ink-2", "thấp"] };

export default function HowPage() {
  usePageTitle("Cách hoạt động");
  return (
    <>
      <PageHero eyebrow="Cách hoạt động" title="Mười bước LVDA đi qua trước khi trả về một con số"
        lead="Bước kiểm không gọi LLM. Bộ kiểm tách câu SQL thành từng phần, so với định nghĩa chỉ số đã chứng nhận và với chính câu hỏi." />
      <Section sunk>
        <SectionHead eyebrow="Quy trình" title="Các bước từ câu hỏi tới câu trả lời" />
        <ol className="relative space-y-0 border-l border-line-strong pl-8 sm:ml-4">
          {STEPS.map(([t, b], i) => (
            <li key={t} className="relative pb-8 last:pb-0">
              <span className={`absolute top-0 -left-[45px] grid size-[26px] place-items-center rounded-full border font-mono text-[12px] ${i === 6 ? "border-accent bg-accent text-on-accent" : "border-line-strong bg-surface text-ink-2"}`}>{i + 1}</span>
              <div className="text-[17px] font-semibold">{t}</div>
              <p className="mt-1.5 max-w-[720px] text-[14.5px] leading-[1.65] text-muted">{b}</p>
            </li>
          ))}
        </ol>
      </Section>
      <Section>
        <div className="grid gap-10 lg:grid-cols-[minmax(0,5fr)_minmax(0,7fr)]">
          <SectionHead className="!mb-0" eyebrow="Dấu vân tay lineage" title="Bộ kiểm so từng phần của câu SQL với định nghĩa"
            lead="sqlglot tìm bảng gốc của từng cột, kể cả cột trong CTE, rồi ghi lại sáu phần dưới đây. Ví dụ là chỉ số gmv v1." />
          <div className="overflow-hidden rounded-2xl border border-line bg-panel">
            <div className="border-b border-line px-5 py-3 text-[13px] text-faint">Doanh thu gộp (gmv v1)</div>
            <dl className="divide-y divide-line">
              {PRINT.map(([k, v]) => (
                <div key={k} className="grid gap-1 px-5 py-3 sm:grid-cols-[130px_1fr] sm:gap-4">
                  <dt className="text-[14px] text-muted">{k}</dt><dd className="font-mono text-[13px] break-words text-ink-2">{v}</dd>
                </div>
              ))}
            </dl>
          </div>
        </div>
      </Section>
      <Section sunk>
        <SectionHead eyebrow="Luật kiểm" title="19 luật và 6 ghi chú"
          lead="12 luật V so SQL với lineage và định nghĩa chỉ số. 7 luật Q so SQL với chính câu hỏi: đúng đối tượng, đúng kỳ, giữ bộ lọc của câu trước. Vi phạm một luật làm SQL thành Đỏ hoặc Vàng tùy mức; ghi chú chỉ hiện trên phiếu kiểm." />
        <div className="grid gap-4 lg:grid-cols-[minmax(0,7fr)_minmax(0,5fr)]">
          <div className="overflow-hidden rounded-2xl border border-line bg-panel">
            <table className="w-full text-[14px]">
              <thead className="border-b border-line text-left text-[12.5px] text-faint"><tr><th className="px-5 py-3 font-medium">Luật</th><th className="px-5 py-3 font-medium">Tên</th><th className="px-5 py-3 font-medium">Mức mặc định</th></tr></thead>
              <tbody className="divide-y divide-line">
                {[...RULES, ...QRULES].map(([id, n, s]) => (
                  <tr key={id}><td className="px-5 py-2.5 font-mono text-[13px] text-ink-2">{id}</td><td className="px-5 py-2.5">{n}</td>
                    <td className="px-5 py-2.5"><span className={`rounded px-1.5 py-px text-[12px] font-medium ${SEV[s][0]}`}>{SEV[s][1]}</span></td></tr>
                ))}
              </tbody>
            </table>
          </div>
          <div className="space-y-4">
            <div className="overflow-hidden rounded-2xl border border-line bg-panel">
              <div className="border-b border-line px-5 py-3 text-[13px] text-faint">Ghi chú</div>
              <ul className="divide-y divide-line">
                {NOTES.map(([id, n]) => <li key={id} className="flex gap-4 px-5 py-2.5 text-[14px]"><span className="font-mono text-[13px] text-accent">{id}</span>{n}</li>)}
              </ul>
            </div>
            <div className="rounded-2xl border border-line bg-panel p-5">
              <div className="text-[13px] text-faint">Kết luận</div>
              <ul className="mt-3 space-y-3 text-[14px] leading-[1.55] text-ink-2">
                <li className="flex gap-3"><VerdictChip v="green" /><span>Khớp định nghĩa, con số được trả về.</span></li>
                <li className="flex gap-3"><VerdictChip v="yellow" /><span>Lệch nhẹ hoặc chưa có định nghĩa để so.</span></li>
                <li className="flex gap-3"><VerdictChip v="red" /><span>Sai luật: đưa đi sửa. Hết vòng sửa vẫn Đỏ thì vẫn chạy, nhưng số bị ẩn sau lý do.</span></li>
                <li className="flex gap-3"><VerdictChip v="held" /><span>Đụng dữ liệu cá nhân hoặc không kiểm được: không chạy, không có số.</span></li>
              </ul>
            </div>
          </div>
        </div>
      </Section>
      <CtaBand />
    </>
  );
}
