/* Bản đóng gói riêng của bộ vẽ biểu đồ cho trang báo cáo đánh giá (backend/eval/dev_report.py nhúng vào HTML tĩnh).
   Dựng: npm run build:charts */
import { attachTips, CHART_CSS, renderChart } from "./render";

(window as unknown as { LVDACharts: unknown }).LVDACharts = { renderChart, attachTips, CHART_CSS };
