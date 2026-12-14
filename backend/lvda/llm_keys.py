"""Khóa API của nhà cung cấp LLM và của JEV, cắm từ giao diện: dùng chung cho mọi database, hoặc riêng một database.

Thứ tự tra khóa khi hỏi: khóa riêng của database → khóa dùng chung → biến môi trường máy chủ.

Bảo mật:
- Khóa mã hóa Fernet khi lưu (cùng khóa với chuỗi kết nối nguồn), không bao giờ trả ra API, log hay nhật ký; giao diện
  chỉ thấy 4 ký tự cuối.
- Chỉ engineer được gán trực tiếp mới lưu/xóa; engineer qua link và viewer không đổi được.
- Chỉ nhận các nhà cung cấp có địa chỉ cố định (không nhận URL tùy ý, tránh dùng LVDA gọi vào mạng nội bộ).
- Khóa được thử với nhà cung cấp trước khi lưu; sai khóa hoặc sai model thì không lưu.
- Khóa của database nào chỉ dùng cho câu hỏi trên database đó (ContextVar đặt ở đầu mỗi lượt hỏi).
"""

from __future__ import annotations

import re
import threading
import time
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

import httpx

from lvda import config, db

# id → (tên hiển thị, base_url, model gợi ý)
PROVIDERS: dict[str, tuple[str, str, list[str]]] = {
    "groq": ("Groq", "https://api.groq.com/openai/v1", ["llama-3.3-70b-versatile", "openai/gpt-oss-120b", "openai/gpt-oss-20b", "llama-3.1-8b-instant"]),
    "deepseek": ("DeepSeek", "https://api.deepseek.com/v1", ["deepseek-chat", "deepseek-reasoner"]),
    "gemini": ("Gemini", "https://generativelanguage.googleapis.com/v1beta/openai", ["gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-2.5-pro"]),
    "openrouter": ("OpenRouter", "https://openrouter.ai/api/v1", ["openai/gpt-4o-mini", "google/gemini-2.5-flash", "anthropic/claude-sonnet-4.5"]),
    "openai_cloud": ("OpenAI", "https://api.openai.com/v1", ["gpt-4o-mini", "gpt-4.1-mini", "gpt-4.1", "gpt-4o"]),
    "mistral": ("Mistral", "https://api.mistral.ai/v1", ["mistral-small-latest", "mistral-large-latest"]),
    "cerebras": ("Cerebras", "https://api.cerebras.ai/v1", ["llama-3.3-70b"]),
}
KEY_RE = re.compile(r"^[\x21-\x7e]{16,300}$")  # ký tự in được, không khoảng trắng
MODEL_RE = re.compile(r"^[\w./:-]{1,100}$")

DDL = """CREATE TABLE IF NOT EXISTS app.llm_keys (
  database_id int PRIMARY KEY REFERENCES app.databases(id) ON DELETE CASCADE, provider text NOT NULL, model text NOT NULL,
  key_enc text NOT NULL, key_hint text NOT NULL, updated_by int REFERENCES app.users(id), updated_at timestamptz NOT NULL DEFAULT now())"""

SHARED_DDL = """CREATE TABLE IF NOT EXISTS app.shared_keys (
  kind text PRIMARY KEY CHECK (kind IN ('llm', 'jev')), provider text, model text, key_enc text NOT NULL, key_hint text NOT NULL,
  updated_by int REFERENCES app.users(id), updated_at timestamptz NOT NULL DEFAULT now())"""

current_db: ContextVar[int | None] = ContextVar("lvda_llm_db", default=None)
TTL = 30.0
_cache: dict[int, tuple[float, LlmKey | None]] = {}
_shared_cache: dict[str, tuple[float, dict | None]] = {}
_lock = threading.Lock()


def _shared_row(kind: str) -> dict | None:
    """Khóa dùng chung đã giải mã ({provider, model, key}) hoặc None. Cache 30 s như khóa riêng."""
    from lvda.sources import decrypt

    now = time.monotonic()
    with _lock:
        hit = _shared_cache.get(kind)
        if hit and now - hit[0] < TTL:
            return hit[1]
    try:
        _ensure_columns()
        row = db.fetch_one("SELECT provider, model, models, key_enc FROM app.shared_keys WHERE kind = %s", (kind,))
        val = ({"provider": row["provider"], "model": row["model"], "models": row.get("models") or [], "key": decrypt(row["key_enc"])}
               if row else None)
    except Exception:  # noqa: BLE001 - chưa có bảng hoặc không giải mã được: coi như chưa có khóa chung
        val = None
    with _lock:
        _shared_cache[kind] = (now, val)
    return val


def _shared_public(kind: str) -> dict | None:
    """Thông tin hiển thị của khóa dùng chung: không bao giờ có khóa, chỉ 4 ký tự cuối."""
    _ensure_columns()
    row = db.fetch_one("""SELECT k.provider, k.model, k.models, k.key_hint, k.updated_at, u.name AS updated_by FROM app.shared_keys k
                          LEFT JOIN app.users u ON u.id = k.updated_by WHERE k.kind = %s""", (kind,))
    return dict(row) if row else None


def _clear_all() -> None:
    with _lock:
        _cache.clear()
        _jev_cache.clear()
        _shared_cache.clear()


class LlmKeyError(ValueError):
    """Khóa hoặc model không hợp lệ: thông báo đã viết sẵn cho người dùng."""


@dataclass(frozen=True)
class LlmKey:
    provider: str
    model: str
    key: str
    # model khóa dùng, theo order_models (yếu trước, Gemini chỉ các model cho phép): gateway dùng model đầu, lỗi thì chuyển kế tiếp
    models: tuple[str, ...] = ()


_cols_ready = False


def _ensure_columns() -> None:
    """Cột danh sách model (thêm sau): chạy một lần mỗi tiến trình."""
    global _cols_ready
    if _cols_ready:
        return
    try:
        db.execute("ALTER TABLE app.llm_keys ADD COLUMN IF NOT EXISTS models jsonb")
        db.execute("ALTER TABLE app.shared_keys ADD COLUMN IF NOT EXISTS models jsonb")
        _cols_ready = True
    except Exception:  # noqa: BLE001 - chưa có bảng (database mới): lần sau thử lại
        pass


# ------------------------------------------------------------------ nhận nhà cung cấp từ khóa, xếp model mạnh → yếu
# Chỉ gửi khóa tới đúng nhà cung cấp khớp định dạng: thử khóa với mọi nhà cung cấp là để lộ khóa cho bên thứ ba.
KEY_FORMATS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"^AIza[0-9A-Za-z_-]{30,}$"), "gemini"),
    (re.compile(r"^gsk_[0-9A-Za-z]{20,}$"), "groq"),
    (re.compile(r"^sk-or-[0-9A-Za-z-]{20,}$"), "openrouter"),
    (re.compile(r"^csk-[0-9A-Za-z]{20,}$"), "cerebras"),
    (re.compile(r"^sk-[0-9a-f]{32}$"), "deepseek"),
    (re.compile(r"^sk-(proj|svcacct|admin)-[0-9A-Za-z_-]{20,}$|^sk-[0-9A-Za-z]{40,}$"), "openai_cloud"),
    (re.compile(r"^[0-9A-Za-z]{32}$"), "mistral"),
]


def detect_provider(key: str) -> str | None:
    """Nhà cung cấp của khóa theo định dạng; None khi không nhận ra (giao diện cho chọn tay)."""
    key = key.strip()
    return next((prov for rx, prov in KEY_FORMATS if rx.match(key)), None)


# hạng model theo tên: (mẫu, điểm). Mẫu đầu khớp được dùng; trong cùng hạng, phiên bản mới hơn và nhiều tham số hơn đứng trước.
# Thứ hạng chỉ cần đúng tương đối: model không gọi được hay hết hạn mức thì gateway tự bỏ qua, sang model kế tiếp.
TIERS: list[tuple[re.Pattern[str], int]] = [
    # bản nhỏ xét trước: “gemini-2.5-flash-lite” không rơi vào hạng flash, “gpt-4.1-nano” không vào hạng gpt-4.1. Ranh giới từ để
    # “gemini” không bị hiểu là “mini”
    (re.compile(r"[-_/](lite|nano|tiny|instant)\b|(^|/)gemma|[-_]small\b|[-_](1|2|3|4|7|8|9)b\b", re.I), 30),
    (re.compile(r"opus|ultra|gpt-5(?![-_](mini|nano))|(^|[-/])pro($|[-/])|-pro-|large|405b|grok-4|deepseek-reasoner|\br1\b", re.I), 90),
    (re.compile(r"(^|/)o[134]($|-(?!mini))|thinking", re.I), 85),
    (re.compile(r"sonnet|gpt-4\.1$|gpt-4o$|gpt-oss-120b|235b|120b|70b|72b|medium|deepseek-chat|[-_]v3\b", re.I), 70),
    (re.compile(r"flash|[-_]mini\b|32b|27b|30b|haiku|scout|maverick|gpt-oss-20b", re.I), 55),
]


def _strength(model: str) -> float:
    tier = next((sc for rx, sc in TIERS if rx.search(model)), 50)
    ver = re.search(r"(?<![\d.])(\d+(?:\.\d+)?)(?=[-.]|$)", model.split("/")[-1].replace("gpt-", "").replace("gemini-", "")
                    .replace("llama-", "").replace("claude-", ""))
    size = re.search(r"(\d+)b\b", model, re.I)
    score = tier * 10 + (float(ver.group(1)) if ver and float(ver.group(1)) < 20 else 0)
    score += (len(size.group(1)) * 0.3) if size else 0
    if re.search(r"preview|exp(erimental)?\b|beta", model, re.I):
        score -= 0.3  # bản thử: vẫn dùng (thường là bản mạnh nhất) nhưng đứng sau bản ổn định cùng hạng và cùng đời
    if re.search(r"-\d{4}-\d{2}-\d{2}|-\d{2}-\d{4}|-\d{3,4}$|latest", model, re.I):
        score -= 0.2  # bản chụp theo ngày, bí danh “latest”: trùng với bản chính
    return score


# Model được phép dùng theo nhà cung cấp, theo thứ tự dùng (yếu trước). Gemini gói miễn phí: chỉ ba model này trả lời ổn định
# trong vài giây (gọi thử 14/12/2026); các bản mạnh hơn (3.8-flash, 4-hydrogen) còn hạn mức nhưng mất 45–60 s cho một câu “hi”
ALLOWED: dict[str, tuple[str, ...]] = {
    "gemini": ("gemini-3.1-flash-lite", "gemini-3.5-flash-lite", "gemini-3-flash-preview"),
}


def order_models(provider: str, ids: set[str] | list[str] | tuple[str, ...]) -> list[str]:
    """Thứ tự gateway dùng model: YẾU TRƯỚC (rẻ, nhanh, hạn mức lớn), hết hạn mức hay lỗi thì chuyển sang model mạnh hơn.
    Nhà cung cấp có danh sách ALLOWED thì chỉ dùng các model trong đó (khóa có model nào thì dùng model đó)."""
    allowed = ALLOWED.get(provider)
    if allowed:
        have = set(ids)
        return [m for m in allowed if m in have] or list(allowed)
    return list(reversed(rank_models(provider, ids)))


def rank_models(provider: str, ids: set[str] | list[str]) -> list[str]:
    """Model chat của nhà cung cấp xếp từ mạnh tới yếu (bỏ model nhúng, âm thanh, ảnh…)."""
    chat = [m for m in ids if not NOT_CHAT.search(m)]
    if not chat:
        chat = list(PROVIDERS[provider][2])
    return sorted(dict.fromkeys(chat), key=lambda m: (-_strength(m), m))


def _invalidate(database_id: int) -> None:
    with _lock:
        _cache.pop(database_id, None)


def get(database_id: int) -> LlmKey | None:
    """Khóa đã giải mã của database (chỉ dùng trong tiến trình, không trả ra ngoài)."""
    from lvda.sources import decrypt

    now = time.monotonic()
    with _lock:
        hit = _cache.get(database_id)
        if hit and now - hit[0] < TTL:
            return hit[1]
    _ensure_columns()
    try:
        row = db.fetch_one("SELECT provider, model, models, key_enc FROM app.llm_keys WHERE database_id = %s", (database_id,))
        val = (LlmKey(row["provider"], row["model"], decrypt(row["key_enc"]), tuple(row.get("models") or ()))
               if row and row["provider"] in PROVIDERS else None)
        if val and (not val.models or _stale(val)):
            val = _upgrade(val, "UPDATE app.llm_keys SET models = %s WHERE database_id = %s", database_id)
    except Exception:  # noqa: BLE001 - chưa có bảng hoặc không giải mã được: coi như chưa cắm khóa
        val = None
    if val is None:  # không có khóa riêng: dùng khóa chung
        s = _shared_row("llm")
        val = LlmKey(s["provider"], s["model"], s["key"], tuple(s.get("models") or ())) if s and s["provider"] in PROVIDERS else None
        if val and (not val.models or _stale(val)):
            val = _upgrade(val, "UPDATE app.shared_keys SET models = %s WHERE kind = %s", "llm")
    val = _ordered(val)
    with _lock:
        _cache[database_id] = (now, val)
    return val


# giữ đủ model chat của khóa: model bị loại được bỏ qua ngay, không tốn gì; cắt ở 12 từng làm mất các bản flash-lite (xếp cuối
# vì yếu nhất) trong khi với gói miễn phí chúng thường là model duy nhất còn hạn mức và trả lời nhanh
MAX_MODELS = 40
_refreshed: set[str] = set()


def _stale(k: LlmKey) -> bool:
    """Danh sách model đọc lại từ nhà cung cấp mỗi lần khởi động (một lần cho mỗi khóa): nhà cung cấp thêm, bỏ model theo thời
    gian, và danh sách lưu từ bản cũ bị cắt ở 12."""
    import hashlib

    h = hashlib.sha256(k.key.encode()).hexdigest()[:16]
    if h in _refreshed:
        return False
    _refreshed.add(h)
    return True


def _upgrade(k: LlmKey, sql: str, ident: Any) -> LlmKey:
    """Hỏi nhà cung cấp danh sách model của khóa (một lần mỗi lần khởi động) và xếp theo order_models."""
    try:
        ranked = order_models(k.provider, rank_models(k.provider, _fetch_models(k.provider, k.key))[:MAX_MODELS])
    except Exception:  # noqa: BLE001 - mạng lỗi: dùng model đã lưu như trước, lần sau thử lại
        return k
    models = ranked or [k.model]
    import contextlib

    with contextlib.suppress(Exception):  # không ghi được thì lần sau hỏi lại
        db.execute(sql, (db.jsonb(models), ident))
    return LlmKey(k.provider, models[0], k.key, tuple(models))


def _ordered(k: LlmKey | None) -> LlmKey | None:
    """Danh sách đã lưu (kể cả bản cũ xếp mạnh trước, hay còn model ngoài danh sách cho phép) luôn dùng theo order_models."""
    if k is None or not k.models:
        return k
    ms = tuple(order_models(k.provider, k.models))
    return LlmKey(k.provider, ms[0], k.key, ms)


def active() -> LlmKey | None:
    dbid = current_db.get()
    return get(dbid) if dbid is not None else None


def describe(database_id: int) -> dict[str, Any]:
    _ensure_columns()
    row = db.fetch_one("""SELECT k.provider, k.model, k.models, k.key_hint, k.updated_at, u.name AS updated_by
                          FROM app.llm_keys k LEFT JOIN app.users u ON u.id = k.updated_by WHERE k.database_id = %s""",
                       (database_id,))
    return {
        "current": dict(row) if row else None,
        "shared": _shared_public("llm"),
        "providers": [{"id": k, "label": v[0], "models": v[2]} for k, v in PROVIDERS.items()],
        "env_fallback": bool(config.LLM_FAST_CHAIN),
        "runtime": runtime(database_id),
    }


def runtime(database_id: int) -> dict[str, Any] | None:
    """Model đang dùng thật lúc này và các model tạm bỏ qua (hết hạn mức, không gọi được), để giao diện hiện."""
    from lvda.rag.gateway import get_gateway

    k = get(database_id)
    if not k:
        return None
    return get_gateway().model_states(k.provider, k.key, list(k.models or (k.model,)))


def _fetch_models(provider: str, key: str) -> set[str]:
    """Id các model khóa này gọi được (GET /models của nhà cung cấp). Rỗng khi nhà cung cấp không trả danh sách."""
    url = PROVIDERS[provider][1]
    try:
        r = httpx.get(f"{url}/models", headers={"Authorization": f"Bearer {key}"}, timeout=10, follow_redirects=False)
    except httpx.HTTPError as e:
        raise LlmKeyError(f"Không kết nối được tới {PROVIDERS[provider][0]}: {type(e).__name__}.") from None
    if r.status_code in (401, 403):
        raise LlmKeyError(f"{PROVIDERS[provider][0]} từ chối khóa này. Kiểm tra lại API key.")
    if r.status_code >= 400:
        raise LlmKeyError(f"{PROVIDERS[provider][0]} trả lỗi {r.status_code} khi thử khóa.")
    try:
        # Gemini trả id dạng "models/<tên>", gọi thì dùng <tên>
        return {str(m.get("id")).removeprefix("models/") for m in (r.json().get("data") or []) if isinstance(m, dict) and m.get("id")}
    except ValueError:
        return set()


def _verify(provider: str, model: str, key: str) -> None:
    ids = _fetch_models(provider, key)
    if ids and model not in ids:
        raise LlmKeyError(f"Khóa hợp lệ nhưng {PROVIDERS[provider][0]} không có model “{model}”.")


# model không dùng để chat/viết SQL: nhúng vector, âm thanh/nhạc, ảnh, video, mô phỏng, kiểm duyệt
NOT_CHAT = re.compile(r"embed|tts|whisper|audio|speech|transcri|realtime|image|imagen|veo|dall-e|sora|moderation|guard|"
                      r"aqa|search|computer-use|robotics|native-audio|live|davinci|babbage|lyria|banana|genie|antigravity|"
                      r"customtools|decision", re.I)
_models_cache: dict[str, tuple[float, list[str]]] = {}


def available_models(database_id: int, provider: str, key: str | None, shared: bool) -> dict[str, Any]:
    """Model chat mà khóa (vừa dán, hoặc khóa đã lưu cùng nhà cung cấp) gọi được. Model gợi ý lên đầu, còn lại theo tên.
    Không có khóa để hỏi thì trả danh sách gợi ý. Khóa không bao giờ được trả ra."""
    import hashlib

    if provider not in PROVIDERS:
        raise LlmKeyError("Nhà cung cấp không được hỗ trợ.")
    suggested = PROVIDERS[provider][2]
    if not key or not key.strip():
        if shared:
            s = _shared_row("llm")
            cur = LlmKey(s["provider"], s["model"], s["key"]) if s else None
        else:
            cur = _own(database_id) or (lambda s: LlmKey(s["provider"], s["model"], s["key"]) if s else None)(_shared_row("llm"))
        key = cur.key if cur and cur.provider == provider else None
    if not key:
        return {"models": suggested, "source": "suggested"}
    key = key.strip()
    if not KEY_RE.match(key):
        raise LlmKeyError("API key không hợp lệ (16–300 ký tự, không có khoảng trắng).")
    ck = hashlib.sha256(f"{provider}:{key}".encode()).hexdigest()
    hit = _models_cache.get(ck)
    if hit and time.monotonic() - hit[0] < 600:
        return {"models": hit[1], "source": "provider"}
    ids = {m for m in _fetch_models(provider, key) if not NOT_CHAT.search(m)}
    if not ids:
        return {"models": suggested, "source": "suggested"}
    out = [m for m in suggested if m in ids] + sorted(ids - set(suggested))
    _models_cache[ck] = (time.monotonic(), out)
    return {"models": out, "source": "provider"}


def _own(database_id: int) -> LlmKey | None:
    from lvda.sources import decrypt

    row = db.fetch_one("SELECT provider, model, key_enc FROM app.llm_keys WHERE database_id = %s", (database_id,))
    return LlmKey(row["provider"], row["model"], decrypt(row["key_enc"])) if row else None


def save(database_id: int, provider: str | None, model: str | None, key: str | None, user_id: int, shared: bool = False) -> dict:
    """Lưu khóa riêng của database, hoặc khóa dùng chung (shared) cho mọi database chưa có khóa riêng.

    Chỉ cần khóa: nhà cung cấp nhận theo định dạng khóa (không nhận ra thì cần provider), danh sách model lấy thẳng từ nhà cung
    cấp và xếp theo order_models (yếu trước). model (tùy chọn) là model người dùng muốn dùng trước, đứng đầu danh sách."""
    from lvda.sources import encrypt

    _ensure_columns()
    if key and key.strip() and not provider:
        provider = detect_provider(key)
        if not provider:
            raise LlmKeyError("Không nhận ra khóa này của nhà cung cấp nào. Chọn nhà cung cấp rồi lưu lại.")
    if provider not in PROVIDERS:
        raise LlmKeyError("Nhà cung cấp không được hỗ trợ.")
    model = (model or "").strip()
    if model and not MODEL_RE.match(model):
        raise LlmKeyError("Tên model không hợp lệ.")
    if key is None or not key.strip():
        if shared:
            s = _shared_row("llm")
            cur = LlmKey(s["provider"], s["model"], s["key"]) if s else None
        else:
            cur = _own(database_id)
        if not cur or cur.provider != provider:
            raise LlmKeyError("Cần dán API key của nhà cung cấp này.")
        key = cur.key  # chỉ đổi model, giữ khóa cũ
    key = key.strip()
    if not KEY_RE.match(key):
        raise LlmKeyError("API key không hợp lệ (16–300 ký tự, không có khoảng trắng).")
    ids = _fetch_models(provider, key)  # thử khóa: sai khóa thì báo ngay, không lưu
    if model and ids and model not in ids:
        raise LlmKeyError(f"Khóa hợp lệ nhưng {PROVIDERS[provider][0]} không có model “{model}”.")
    ranked = order_models(provider, rank_models(provider, ids or PROVIDERS[provider][2])[:MAX_MODELS])
    if model:
        ranked = [model, *[m for m in ranked if m != model]][:MAX_MODELS]
    top = ranked[0]
    if shared:
        db.execute("""INSERT INTO app.shared_keys (kind, provider, model, models, key_enc, key_hint, updated_by) VALUES ('llm',%s,%s,%s,%s,%s,%s)
                      ON CONFLICT (kind) DO UPDATE SET provider = EXCLUDED.provider, model = EXCLUDED.model, models = EXCLUDED.models,
                        key_enc = EXCLUDED.key_enc, key_hint = EXCLUDED.key_hint, updated_by = EXCLUDED.updated_by, updated_at = now()""",
                   (provider, top, db.jsonb(ranked), encrypt(key), "…" + key[-4:], user_id))
        _clear_all()
        return {"provider": provider, "models": ranked}
    db.execute("""INSERT INTO app.llm_keys (database_id, provider, model, models, key_enc, key_hint, updated_by) VALUES (%s,%s,%s,%s,%s,%s,%s)
                  ON CONFLICT (database_id) DO UPDATE SET provider = EXCLUDED.provider, model = EXCLUDED.model, models = EXCLUDED.models,
                    key_enc = EXCLUDED.key_enc, key_hint = EXCLUDED.key_hint, updated_by = EXCLUDED.updated_by, updated_at = now()""",
               (database_id, provider, top, db.jsonb(ranked), encrypt(key), "…" + key[-4:], user_id))
    _invalidate(database_id)
    return {"provider": provider, "models": ranked}


def remove(database_id: int, shared: bool = False) -> None:
    if shared:
        db.execute("DELETE FROM app.shared_keys WHERE kind = 'llm'")
        _clear_all()
        return
    db.execute("DELETE FROM app.llm_keys WHERE database_id = %s", (database_id,))
    _invalidate(database_id)


# ------------------------------------------------------------------ JEV (TypeSafe, bộ phân loại, tách riêng khóa LLM)
# Địa chỉ cố định (config.JEV_BASE_URL = https://api.typesafe.ai), giao diện chỉ nhận khóa: không có URL tùy ý nên không có SSRF.
JEV_DDL = """CREATE TABLE IF NOT EXISTS app.jev_keys (
  database_id int PRIMARY KEY REFERENCES app.databases(id) ON DELETE CASCADE, key_enc text NOT NULL, key_hint text NOT NULL,
  updated_by int REFERENCES app.users(id), updated_at timestamptz NOT NULL DEFAULT now())"""
_jev_cache: dict[int, tuple[float, str | None]] = {}


def jev_key(database_id: int | None = None) -> str | None:
    """Khóa JEV của database đang hỏi; không có thì khóa dùng chung; không có nữa thì khóa trong biến môi trường máy chủ."""
    from lvda.sources import decrypt

    dbid = current_db.get() if database_id is None else database_id
    if dbid is not None:
        now = time.monotonic()
        with _lock:
            hit = _jev_cache.get(dbid)
        if hit and now - hit[0] < TTL:
            val = hit[1]
        else:
            try:
                row = db.fetch_one("SELECT key_enc FROM app.jev_keys WHERE database_id = %s", (dbid,))
                val = decrypt(row["key_enc"]) if row else None
            except Exception:  # noqa: BLE001 - chưa có bảng hoặc không giải mã được
                val = None
            with _lock:
                _jev_cache[dbid] = (now, val)
        if val:
            return val
    s = _shared_row("jev")
    if s:
        return s["key"]
    return config.JEV_API_KEY or None


def jev_describe(database_id: int) -> dict[str, Any]:
    row = db.fetch_one("""SELECT k.key_hint, k.updated_at, u.name AS updated_by FROM app.jev_keys k
                          LEFT JOIN app.users u ON u.id = k.updated_by WHERE k.database_id = %s""", (database_id,))
    return {"current": dict(row) if row else None, "shared": _shared_public("jev"), "model": config.JEV_MODEL,
            "env_fallback": bool(config.JEV_API_KEY)}


def jev_save(database_id: int, key: str, user_id: int, shared: bool = False) -> None:
    from lvda.rag.decision import jev_probe
    from lvda.sources import encrypt

    key = (key or "").strip()
    if not KEY_RE.match(key):
        raise LlmKeyError("API key không hợp lệ (16–300 ký tự, không có khoảng trắng).")
    jev_probe(key)
    if shared:
        db.execute("""INSERT INTO app.shared_keys (kind, key_enc, key_hint, updated_by) VALUES ('jev',%s,%s,%s)
                      ON CONFLICT (kind) DO UPDATE SET key_enc = EXCLUDED.key_enc, key_hint = EXCLUDED.key_hint,
                        updated_by = EXCLUDED.updated_by, updated_at = now()""", (encrypt(key), "…" + key[-4:], user_id))
        _clear_all()
        return
    db.execute("""INSERT INTO app.jev_keys (database_id, key_enc, key_hint, updated_by) VALUES (%s,%s,%s,%s)
                  ON CONFLICT (database_id) DO UPDATE SET key_enc = EXCLUDED.key_enc, key_hint = EXCLUDED.key_hint,
                    updated_by = EXCLUDED.updated_by, updated_at = now()""", (database_id, encrypt(key), "…" + key[-4:], user_id))
    with _lock:
        _jev_cache.pop(database_id, None)


def jev_remove(database_id: int, shared: bool = False) -> None:
    if shared:
        db.execute("DELETE FROM app.shared_keys WHERE kind = 'jev'")
        _clear_all()
        return
    db.execute("DELETE FROM app.jev_keys WHERE database_id = %s", (database_id,))
    with _lock:
        _jev_cache.pop(database_id, None)


def status(database_id: int) -> dict[str, Any]:
    """Database này có LLM dùng được không (khóa cắm từ giao diện, hoặc khóa trong biến môi trường máy chủ)."""
    from lvda.rag.gateway import get_gateway

    tok = current_db.set(database_id)
    try:
        gw = get_gateway()
        ready = gw.available("fast")
        cfg = active()
        chain = next(((p["provider"], p["model"]) for p in gw.providers() if p["role"] == "fast" and p["has_key"]), None)
    finally:
        current_db.reset(tok)
    rt = runtime(database_id) if cfg else None
    using = (rt or {}).get("current")
    src = (cfg.provider, using or cfg.model) if cfg else chain
    own = cfg is not None and db.fetch_one("SELECT 1 FROM app.llm_keys WHERE database_id = %s", (database_id,)) is not None
    return {"ready": ready, "source": ("database" if own else "shared") if cfg else ("server" if ready else None),
            "provider": PROVIDERS[src[0]][0] if src and src[0] in PROVIDERS else (src[0] if src else None),
            "model": src[1] if src else None}
