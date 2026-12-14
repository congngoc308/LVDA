"""Lịch sử câu hỏi: sửa tên, ghim, xóa; chỉ người hỏi mới làm được."""

from fastapi.testclient import TestClient

from lvda import db
from lvda.main import app

client = TestClient(app)


def login(email: str) -> dict:
    tok = client.post("/api/auth/login", json={"email": email, "password": "lvda1234"}).json()["token"]
    return {"Authorization": f"Bearer {tok}"}


def _run(user_id: int, q: str) -> str:
    rid = f"qa_test_{q}"
    db.execute("DELETE FROM app.qa_runs WHERE id = %s", (rid,))
    db.execute("""INSERT INTO app.qa_runs (id, database_id, user_id, input_kind, question, status)
                  VALUES (%s, 1, %s, 'question', %s, 'answered')""", (rid, user_id, q))
    return rid


def test_rename_pin_delete_own_run():
    eng = login("engineer@lvda.dev")
    me = db.fetch_one("SELECT id FROM app.users WHERE email = 'engineer@lvda.dev'")["id"]
    a, b = _run(me, "cu"), _run(me, "moi")
    try:
        assert client.patch(f"/api/db/1/runs/{a}", headers=eng, json={"title": "  Doanh thu quý  "}).status_code == 200
        assert client.patch(f"/api/db/1/runs/{a}", headers=eng, json={"pinned": True}).status_code == 200
        runs = client.get("/api/db/1/runs?limit=100", headers=eng).json()
        assert runs[0]["id"] == a and runs[0]["pinned"] and runs[0]["title"] == "Doanh thu quý"
        client.patch(f"/api/db/1/runs/{a}", headers=eng, json={"title": "", "pinned": False})
        row = db.fetch_one("SELECT title, pinned_at FROM app.qa_runs WHERE id = %s", (a,))
        assert row["title"] is None and row["pinned_at"] is None
        assert client.delete(f"/api/db/1/runs/{b}", headers=eng).status_code == 200
        assert client.get(f"/api/db/1/runs/{b}", headers=eng).status_code == 404
    finally:
        db.execute("DELETE FROM app.qa_runs WHERE id IN (%s, %s)", (a, b))


def test_cannot_change_someone_elses_run():
    eng = login("engineer@lvda.dev")
    other = db.fetch_one("SELECT id FROM app.users WHERE email <> 'engineer@lvda.dev' ORDER BY id LIMIT 1")["id"]
    rid = _run(other, "khac")
    try:
        assert client.patch(f"/api/db/1/runs/{rid}", headers=eng, json={"pinned": True}).status_code == 403
        assert client.delete(f"/api/db/1/runs/{rid}", headers=eng).status_code == 403
    finally:
        db.execute("DELETE FROM app.qa_runs WHERE id = %s", (rid,))
