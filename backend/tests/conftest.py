"""Cấu hình chung cho test."""

import pytest

from lvda import db, llm_keys
from lvda.catalog import get_catalog
from lvda.rag import decision, timeparse


def pytest_configure(config):
    config.addinivalue_line("markers", "real_jev_key: test cần hàm tra khóa JEV thật (vẫn không gọi mạng)")


@pytest.fixture(autouse=True)
def _no_real_jev(request, monkeypatch):
    """Test không gọi JEV thật qua mạng: DB dev có thể đã cắm khóa JEV dùng chung. Test cần JEV tự đặt lại jev_key
    (và JEV giả) trong fixture riêng, chạy sau fixture này nên ghi đè được."""
    if not request.node.get_closest_marker("real_jev_key"):
        monkeypatch.setattr(llm_keys, "jev_key", lambda database_id=None: None)
    # đọc mốc thời gian bằng LLM: DB dev có khóa LLM dùng chung, test không được gọi mạng (test cần thì tự giả lập)
    monkeypatch.setattr(timeparse, "llm_parse", lambda *a, **k: (None, {}))
    decision._cache.clear()
    tok = llm_keys.current_db.set(None)  # the database of a turn (also picks the executor's role): never leaks across tests
    yield
    llm_keys.current_db.reset(tok)
    decision._cache.clear()


@pytest.fixture(scope="module")
def cat():
    """Catalog của warehouse mẫu (dùng chung cho các test bộ kiểm)."""
    return get_catalog()


@pytest.fixture
def runs():
    """Mã các lượt hỏi test tạo ra; xóa sau test."""
    ids: list[str] = []
    yield ids
    if ids:
        db.execute("DELETE FROM app.qa_runs WHERE id = ANY(%s)", (ids,))
