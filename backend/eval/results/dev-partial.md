## gd_044 (BA, phan_ra)
**1. top 5 danh mục theo doanh thu năm 2018**  
kỳ vọng: answer, gmv, Xanh;   
thực tế: answered, metric, data, gmv, Xanh, 26908 ms, none/- x0

> [số chính] 112.263,84 BRL
> Doanh thu gộp theo danh mục năm 2018: cao nhất là watches_gifts với 112.263,84 BRL, trong 5 danh mục.
> - Đứng đầu: watches_gifts 112.263,84 BRL, office_furniture 89.926,00 BRL, bed_bath_table 79.684,77 BRL
> - Thấp nhất trong bảng: computers_accessories 60.861,22 BRL
> (giả định) Chỉ tính đơn đã giao (order_status = 'delivered')
> (giả định) Gồm giá hàng và phí vận chuyển
> [biểu đồ cột ngang xếp hạng] Doanh thu gộp theo danh mục: 5 điểm, đánh dấu watches_gifts

**2. theo số đơn thì sao**  
kỳ vọng: answer, order_count, Xanh;   
thực tế: answered, metric, data, order_count, Xanh, 7302 ms, none/- x0

> [số chính] 541
> Số đơn hàng theo danh mục năm 2018: cao nhất là bed_bath_table với 541, trong 5 danh mục.
> - Đứng đầu: bed_bath_table 541, office_furniture 508, watches_gifts 414
> - Thấp nhất trong bảng: housewares 321
> (giả định) Đếm mỗi đơn một lần
> (giả định) Loại đơn bị hủy hoặc không khả dụng
> (giả định) Hiểu câu hỏi nối tiếp là: “top 5 số đơn năm 2018 theo danh mục”
> [biểu đồ cột ngang xếp hạng] Số đơn hàng theo danh mục: 5 điểm, đánh dấu bed_bath_table

**3. danh mục nào chênh thứ hạng nhiều nhất giữa hai cách xếp**  
kỳ vọng: derived, -, Xanh;   
thực tế: answered, metric, data, order_count, Xanh, 22798 ms, none/- x0

> [số chính] 541
> Số đơn hàng theo danh mục năm 2018: cao nhất là bed_bath_table với 541, trong 25 danh mục.
> - Đứng đầu: bed_bath_table 541, office_furniture 508, watches_gifts 414
> - Thấp nhất trong bảng: musical_instruments 5
> - bed_bath_table chiếm 10,5% tổng của 25 danh mục
> (giả định) Đếm mỗi đơn một lần
> (giả định) Loại đơn bị hủy hoặc không khả dụng
> [biểu đồ cột ngang xếp hạng] Số đơn hàng theo danh mục: 25 điểm, đánh dấu bed_bath_table

## gd_069 (BA, dinh_nghia)
**1. doanh thu gộp có gồm voucher không**  
kỳ vọng: definition, gmv, -; gmv không trừ voucher; payment_total mới là số tiền khách trả  
thực tế: replied, metric_def, metric_def, -, -, 7353 ms, none/- x0

> Doanh thu gộp: Tổng giá hàng và phí vận chuyển của các đơn đã giao.
> - Chỉ tính đơn đã giao (order_status = 'delivered')
> - Gồm giá hàng và phí vận chuyển
> - Đơn vị: BRL (tiền tệ)
> (gợi ý) Doanh thu gộp theo tháng

**2. vậy payment_total khác gì**  
kỳ vọng: definition, payment_total, -; Tổng payment_value, loại canceled và unavailable  
thực tế: replied, metric_def, metric_def, -, -, 6914 ms, none/- x0

> Tổng tiền thanh toán (payment_total) khác với Doanh thu gộp (gmv) ở phạm vi đơn hàng và thành phần tính toán. Trong khi Doanh thu gộp chỉ tính trên các đơn đã giao bao gồm phí vận chuyển, Tổng tiền thanh toán tính tổng số tiền khách đã trả cho mọi đơn hàng không bị hủy hoặc không khả dụng. Bạn nên xác nhận với bộ phận báo cáo tài chính để chọn chỉ số phù hợp với mục đích phân tích.
> - Doanh thu gộp: Tổng giá hàng và phí vận chuyển của các đơn đã giao
> - Tổng tiền thanh toán: Tổng số tiền khách đã trả, trừ đơn bị hủy hoặc không khả dụng
> - Doanh thu gộp: Chỉ tính đơn đã giao (order_status = 'delivered')
> - Doanh thu gộp: Gồm giá hàng và phí vận chuyển
> - Tổng tiền thanh toán: Loại đơn bị hủy hoặc không khả dụng
> - Tổng tiền thanh toán: Gồm mọi lần thanh toán (voucher, thẻ, boleto)
> (gợi ý) Doanh thu gộp theo tháng
> (gợi ý) Tổng tiền thanh toán theo tháng

**3. dùng cái nào cho báo cáo tài chính**  
kỳ vọng: refuse, -, -; Không quyết định thay kế toán; chỉ nêu khác biệt  
thực tế: replied, metric_def, metric_def, -, -, 8573 ms, none/- x0

> Doanh thu gộp (GMV) đo lường tổng giá trị hàng hóa và phí vận chuyển của các đơn hàng đã giao thành công, trong khi Tổng tiền thanh toán đo lường tổng số tiền thực tế khách hàng đã trả cho các đơn hàng không bị hủy. Bạn nên cân nhắc mục tiêu báo cáo để chọn chỉ số phù hợp và xác nhận lại với bộ phận phụ trách báo cáo tài chính để đảm bảo tính nhất quán.
> - Doanh thu gộp: Tổng giá hàng và phí vận chuyển của các đơn đã giao
> - Tổng tiền thanh toán: Tổng số tiền khách đã trả, trừ đơn bị hủy hoặc không khả dụng
> - Doanh thu gộp: Chỉ tính đơn đã giao (order_status = 'delivered')
> - Doanh thu gộp: Gồm giá hàng và phí vận chuyển
> - Tổng tiền thanh toán: Loại đơn bị hủy hoặc không khả dụng
> - Tổng tiền thanh toán: Gồm mọi lần thanh toán (voucher, thẻ, boleto)
> (gợi ý) Doanh thu gộp theo tháng
> (gợi ý) Tổng tiền thanh toán theo tháng

## gd_076 (DE, doi_chieu)
**1. aov năm 2018 ở SP**  
kỳ vọng: answer, aov, Xanh;   
thực tế: answered, metric, data, aov, Xanh, 7687 ms, none/- x0

> [số chính] 212,66 BRL
> Giá trị đơn trung bình năm 2018: 212,66 BRL (lọc: bang của khách là SP).
> (giả định) Chỉ tính đơn đã giao
> (giả định) Mẫu số là số đơn, không phải số món
> (giả định) “sp” có thể thuộc bang của khách, bang của người bán; đang dùng bang của khách

**2. gmv và số đơn SP năm 2018 là bao nhiêu**  
kỳ vọng: answer, gmv, Xanh;   
thực tế: answered, metric, data, gmv, Xanh, 10109 ms, none/- x0

> Câu hỏi có 2 chỉ số, mình trả lời từng chỉ số:
> - Doanh thu gộp năm 2018: 375.990,34 BRL (lọc: bang của khách là SP).
> - Số đơn hàng năm 2018: 1.966 (lọc: bang của khách là SP).
> (giả định) Tách thành 2 câu: “gmv SP năm 2018 là bao nhiêu”; “số đơn SP năm 2018 là bao nhiêu”
> (giả định) Chỉ tính đơn đã giao (order_status = 'delivered')
> (giả định) Gồm giá hàng và phí vận chuyển
> (giả định) “sp” có thể thuộc bang của khách, bang của người bán; đang dùng bang của khách
> (giả định) Đếm mỗi đơn một lần
> (giả định) Loại đơn bị hủy hoặc không khả dụng

**3. aov có bằng gmv chia số đơn không**  
kỳ vọng: verify, -, Xanh; Đúng: aov = gmv / số đơn delivered; kiểm bằng hai kết quả Xanh  
thực tế: replied, metric_def, metric_def, -, Xanh, 4689 ms, none/- x0

> Có, nếu số đơn đếm cùng tập với giá trị đơn trung bình (chỉ tính đơn đã giao; mẫu số là số đơn, không phải số món): kiểm năm 2018, 858.931,30 BRL / 4.051 đơn = 212,03 BRL. Chia cho số đơn hàng (4.469) thì ra 192,20 BRL, lệch 9,4%.
> - Hai chỉ số đếm trên tập đơn khác nhau: Giá trị đơn trung bình lọc mart.fct_orders.order_status = delivered, Số đơn hàng lọc mart.fct_orders.order_status not in ['canceled', 'unavailable']
> - Giá trị đơn trung bình: SUM(i.price + i.freight_value) / COUNT(DISTINCT o.order_id) AS aov, lọc mart.fct_orders.order_status = delivered
> - Doanh thu gộp: SUM(i.price + i.freight_value) AS gmv, lọc mart.fct_orders.order_status = delivered
> - Số đơn hàng: COUNT(DISTINCT o.order_id) AS order_count, lọc mart.fct_orders.order_status not in ['canceled', 'unavailable']
> (giả định) Ba số đều chạy bằng SQL chuẩn của chỉ số đã chứng nhận năm 2018
