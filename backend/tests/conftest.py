"""Cấu hình chung cho test."""

import pytest

from lvda import llm_keys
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
    yield
    decision._cache.clear()
