"""Cấu hình đọc từ biến môi trường, có giá trị mặc định cho máy dev."""

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def _load_dotenv() -> None:
    """Đọc .env ở gốc repo và ở backend/ (không ghi đè biến đã có trong môi trường)."""
    for path in (BASE_DIR.parent / ".env", BASE_DIR / ".env"):
        if not path.exists():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_dotenv()

OWNER_DSN = os.getenv("LVDA_OWNER_DSN", "postgresql://lvda:lvda@localhost:5460/lvda")
READER_DSN = os.getenv("LVDA_READER_DSN", "postgresql://lvda_reader:lvda_reader@localhost:5460/lvda")
JWT_SECRET = os.getenv("LVDA_JWT_SECRET", "dev-only-change-me")
JWT_TTL_HOURS = int(os.getenv("LVDA_JWT_TTL_HOURS", "72"))
WEB_ORIGIN = os.getenv("LVDA_WEB_ORIGIN", "http://localhost:5179")
# Khóa Fernet mã hóa chuỗi kết nối nguồn; để trống thì suy ra từ JWT_SECRET (chỉ hợp cho máy dev).
SECRET_KEY = os.getenv("LVDA_SECRET_KEY", "")
# Nguồn mẫu cho nút "Dùng nguồn mẫu": "nhãn|kind|dsn" cách nhau bởi ";". Role lvda_ro chỉ có SELECT.
DEMO_SOURCES = os.getenv("LVDA_DEMO_SOURCES",
                         "Postgres mẫu (shop)|postgres|postgresql://lvda_ro:lvda_ro@localhost:5461/shop;"
                         "MySQL mẫu (shop)|mysql|mysql://lvda_ro:lvda_ro@localhost:3307/shop")

# Endpoint OpenAI-compatible tự dựng (Ollama, vLLM…): provider "openai" trong LVDA_LLM_FAST/LVDA_LLM_STRONG
LLM_BASE_URL = os.getenv("LVDA_LLM_BASE_URL", "")
LLM_API_KEY = os.getenv("LVDA_LLM_API_KEY", "")
MAX_AGENT_STEPS = 8
MAX_TOKENS_PER_QUESTION = 12_000

STATEMENT_TIMEOUT_MS = 10_000
MAX_ROWS = 1_000
MAX_FIX_ROUNDS = 2

WAREHOUSE_DIR = BASE_DIR / "warehouse"
MART_DIR = WAREHOUSE_DIR / "mart"
SCHEMA_YML = WAREHOUSE_DIR / "schema.yml"
METRICS_YML = BASE_DIR / "metrics" / "metrics.yml"
EVAL_DIR = BASE_DIR / "eval"


def mart_files() -> list[Path]:
    """File .sql của lớp mart theo thứ tự tạo: staging (stg_*) trước, rồi fct/dim."""
    return sorted(MART_DIR.glob("*.sql"), key=lambda p: (not p.stem.startswith("stg_"), p.stem))


# ---- Pipeline RAG (LangGraph, M0–M14) ----
MODELS_DIR = Path(os.getenv("LVDA_MODELS_DIR", str(BASE_DIR / "models")))
EMBED_ADAPTER = os.getenv("LVDA_EMBED_ADAPTER", "onnx")  # onnx | none (chỉ FTS + trigram + Aho-Corasick)
ONNX_THREADS = int(os.getenv("LVDA_ONNX_THREADS", "4"))
# rerank bảng (M5): quá ngân sách thì dùng điểm truy xuất, không để người dùng chờ cross-encoder trên CPU
RERANK_BUDGET_S = float(os.getenv("LVDA_RERANK_BUDGET_S", "1.5"))
# rerank chỉ khi các bảng đầu sát điểm nhau: khoảng cách điểm truy xuất (tương đối) giữa bảng 1 và bảng 2 dưới ngưỡng này
RERANK_MARGIN = float(os.getenv("LVDA_RERANK_MARGIN", "0.15"))
# thời gian chờ tối đa một lần gọi LLM; quá thì sang model kế tiếp (log 15/12: trung vị 3–4 s, lần thành công chậm nhất 27 s)
LLM_TIMEOUT_S = float(os.getenv("LVDA_LLM_TIMEOUT_S", "12"))
# gửi kép: lần gọi chưa xong sau chừng này giây thì gửi cùng yêu cầu sang model kế tiếp, lấy kết quả về trước (≈ P90 của log)
LLM_HEDGE_S = float(os.getenv("LVDA_LLM_HEDGE_S", "6"))
# trần thời gian của cả một lượt hỏi (Day04: budget cap gồm max_wall_clock): hết thì không sửa SQL thêm, gateway rút timeout
TURN_BUDGET_S = float(os.getenv("LVDA_TURN_BUDGET_S", "30"))
# Chuỗi nhà cung cấp theo vai trò: "provider:model,provider:model" — thử lần lượt, hết hạn mức/lỗi thì sang cái sau
LLM_FAST_CHAIN = os.getenv("LVDA_LLM_FAST", "groq:llama-3.3-70b-versatile,deepseek:deepseek-v4-flash")
LLM_STRONG_CHAIN = os.getenv("LVDA_LLM_STRONG", "deepseek:deepseek-v4-pro,groq:llama-3.3-70b-versatile")
# Ngưỡng ba vùng của DecisionPort
TAU_HIGH = float(os.getenv("LVDA_TAU_HIGH", "0.80"))
TAU_LOW = float(os.getenv("LVDA_TAU_LOW", "0.45"))
# JEV của TypeSafe (bộ phân loại có xác suất hiệu chỉnh): địa chỉ cố định, giao diện chỉ nhận khóa. Ghim phiên bản model
# (jev-latest đổi theo bản phát hành mới nên ngưỡng xác suất có thể lệch mà không đổi code)
JEV_BASE_URL = os.getenv("LVDA_JEV_BASE_URL", "https://api.typesafe.ai").rstrip("/")
JEV_MODEL = os.getenv("LVDA_JEV_MODEL", "jev-1.14.0")
JEV_API_KEY = os.getenv("LVDA_JEV_API_KEY", "")
# Phân loại lượt hội thoại bằng câu mẫu (BGE-M3): độ giống tối thiểu và khoảng cách tối thiểu với nhãn thứ hai
TURN_MIN_SIM = float(os.getenv("LVDA_TURN_MIN_SIM", "0.70"))
TURN_MIN_MARGIN = float(os.getenv("LVDA_TURN_MIN_MARGIN", "0.03"))
# câu mẫu chỉ tự quyết khi gần như trùng (cache); thấp hơn thì hỏi JEV/LLM
TURN_CACHE_SIM = float(os.getenv("LVDA_TURN_CACHE_SIM", "0.90"))
SEMANTIC_CACHE_SIM = float(os.getenv("LVDA_SEMANTIC_CACHE_SIM", "0.94"))
CACHE_TTL_HOURS = int(os.getenv("LVDA_CACHE_TTL_HOURS", "24"))
# M12.1 cổng EXPLAIN
EXPLAIN_MAX_COST = float(os.getenv("LVDA_EXPLAIN_MAX_COST", "5e7"))
EXPLAIN_FACT_ROWS = float(os.getenv("LVDA_EXPLAIN_FACT_ROWS", "1e5"))
EXPLAIN_BLOCK_ROWS = float(os.getenv("LVDA_EXPLAIN_BLOCK_ROWS", "5e6"))
