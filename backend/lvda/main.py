"""FastAPI app. Chạy: uvicorn lvda.main:app --port 8020"""

import json
import logging
import time
import uuid

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware

from lvda import config, sources
from lvda.api import access, auth, data_api, eval_api, explore_api, metrics_api, sources_api, workspace

# OBS-02: log JSON, mỗi dòng một sự kiện, có request_id.
logging.basicConfig(level=logging.INFO, format="%(message)s")
log = logging.getLogger("lvda.http")


@asynccontextmanager
async def lifespan(_: FastAPI):
    stop = sources.start_scheduler()  # đồng bộ theo lịch của từng nguồn
    import threading

    from lvda.rag import feedback, index, onnx_models

    try:
        from lvda import conversations

        conversations.ensure_schema()  # bảng cuộc hội thoại; câu hỏi cũ được gom theo chuỗi “Hỏi tiếp”
        index.ensure_schema()
        feedback.start_worker()  # M14: xử lý outbox (ghi cache, đề xuất tri thức) ở nền
        # nạp sẵn model ONNX ở nền để câu hỏi đầu tiên không phải chờ
        def warm() -> None:
            from lvda.rag import turn

            onnx_models.embedder()
            rr = onnx_models.reranker()
            if rr is not None:
                rr.score("khởi động", ["bảng đơn hàng"] * 8)  # lần chạy đầu của ONNX chậm (tối ưu đồ thị): chạy mồi một lần
            # nhúng sẵn các ngân hàng câu mẫu T1 (~330 câu, ~25 s trên CPU), khỏi bắt câu hỏi đầu tiên chờ.
            # Gọi thẳng _bank: câu chào bị luật trả lời trước khi chạm tới câu mẫu nên không làm nóng được
            turn.warm()
            # mốc dữ liệu (ngày mới nhất) của từng database: lần đầu quét bảng mất vài giây, tính sẵn ở nền
            from lvda import db as _db
            from lvda.profile import data_range

            for r in _db.fetch_all("SELECT id FROM app.databases"):
                data_range(r["id"])

        threading.Thread(target=warm, daemon=True).start()
    except Exception:  # noqa: BLE001 - thiếu pgvector thì vẫn chạy được phần còn lại
        logging.getLogger("lvda").exception("Không khởi động được pipeline RAG")
    yield
    if stop:
        stop.set()


app = FastAPI(title="LVDA — Lineage-Verified Data Agent", version="0.2.0", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=[config.WEB_ORIGIN], allow_methods=["*"], allow_headers=["*"])


@app.middleware("http")
async def add_request_id(request: Request, call_next):
    request.state.request_id = uuid.uuid4().hex[:12]
    t0 = time.perf_counter()
    response = await call_next(request)
    response.headers["X-Request-Id"] = request.state.request_id
    if request.url.path.startswith("/api/"):
        log.info(json.dumps({"request_id": request.state.request_id, "method": request.method, "path": request.url.path,
                             "status": response.status_code, "ms": round((time.perf_counter() - t0) * 1000, 1)}))
    return response


for r in (auth.router, workspace.router, data_api.router, explore_api.router, metrics_api.router, access.router,
          eval_api.router, sources_api.router):
    app.include_router(r)


@app.get("/api/health")
def health():
    return {"ok": True}
