"""EmbeddingPort và Cross-Encoder chạy local bằng ONNX Runtime INT8 trên CPU (mục 4.2, 3.1).

- BGE-M3 (Xenova/bge-m3, model_int8.onnx): vector dense 1024 chiều = token [CLS] đã chuẩn hóa L2.
- bge-reranker-v2-m3 (onnx-community, model_int8.onnx): điểm liên quan (câu hỏi, ứng viên) qua sigmoid(logit).
- Thiếu file model hoặc LVDA_EMBED_ADAPTER=none → adapter D: không embedding, các bước dùng FTS + trigram + từ vựng.
"""

from __future__ import annotations

import hashlib
import logging
import threading
from collections import OrderedDict
from pathlib import Path

import numpy as np

from lvda import config

log = logging.getLogger("lvda.onnx")
EMBED_MODEL_ID = "bge-m3-int8"
DIM = 1024


def _session(path: Path):
    import onnxruntime as ort

    opts = ort.SessionOptions()
    opts.intra_op_num_threads = config.ONNX_THREADS
    opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    return ort.InferenceSession(str(path), opts, providers=["CPUExecutionProvider"])


class _Onnx:
    def __init__(self, folder: str, max_len: int):
        from tokenizers import Tokenizer

        base = config.MODELS_DIR / folder
        self.sess = _session(base / "onnx" / "model_int8.onnx")
        self.tok = Tokenizer.from_file(str(base / "tokenizer.json"))
        self.tok.enable_truncation(max_len)
        self.tok.enable_padding(pad_id=1, pad_token="<pad>")
        self.lock = threading.Lock()

    def _run(self, encs) -> np.ndarray:
        ids = np.array([e.ids for e in encs], dtype=np.int64)
        mask = np.array([e.attention_mask for e in encs], dtype=np.int64)
        with self.lock:
            return self.sess.run(None, {"input_ids": ids, "attention_mask": mask})[0]


class Embedder(_Onnx):
    def __init__(self) -> None:
        super().__init__("bge-m3", 512)
        self.cache: OrderedDict[str, list[float]] = OrderedDict()

    def embed(self, texts: list[str], batch: int = 16) -> list[list[float]]:
        out: list[list[float] | None] = [None] * len(texts)
        todo = []
        for i, t in enumerate(texts):
            k = hashlib.sha1(t.encode()).hexdigest()
            if k in self.cache:
                out[i] = self.cache[k]
                self.cache.move_to_end(k)
            else:
                todo.append((i, k, t))
        for s in range(0, len(todo), batch):
            chunk = todo[s:s + batch]
            hidden = self._run(self.tok.encode_batch([t for _, _, t in chunk]))
            cls = hidden[:, 0, :]
            cls = cls / np.maximum(np.linalg.norm(cls, axis=1, keepdims=True), 1e-9)
            for (i, k, _), v in zip(chunk, cls, strict=True):
                vec = [round(float(x), 6) for x in v]
                out[i] = vec
                self.cache[k] = vec
                if len(self.cache) > 4096:
                    self.cache.popitem(last=False)
        return [v for v in out if v is not None]


class Reranker(_Onnx):
    def __init__(self) -> None:
        super().__init__("bge-reranker-v2-m3-ONNX", 384)

    def score(self, query: str, docs: list[str], batch: int = 16) -> list[float]:
        scores: list[float] = []
        for s in range(0, len(docs), batch):
            encs = self.tok.encode_batch([(query, d) for d in docs[s:s + batch]])
            logits = self._run(encs)[:, 0]
            scores += [float(1 / (1 + np.exp(-x))) for x in logits]
        return scores


_lock = threading.Lock()
_embedder: Embedder | None = None
_reranker: Reranker | None = None
_failed: set[str] = set()


def _available(folder: str) -> bool:
    return config.EMBED_ADAPTER == "onnx" and (config.MODELS_DIR / folder / "onnx" / "model_int8.onnx").exists()


def embedder() -> Embedder | None:
    global _embedder
    if _embedder is None and "embed" not in _failed and _available("bge-m3"):
        with _lock:
            if _embedder is None:
                try:
                    _embedder = Embedder()
                except Exception:  # noqa: BLE001 - thiếu model thì rơi về adapter D
                    log.exception("Không nạp được BGE-M3 ONNX")
                    _failed.add("embed")
    return _embedder


def reranker() -> Reranker | None:
    global _reranker
    if _reranker is None and "rerank" not in _failed and _available("bge-reranker-v2-m3-ONNX"):
        with _lock:
            if _reranker is None:
                try:
                    _reranker = Reranker()
                except Exception:  # noqa: BLE001
                    log.exception("Không nạp được reranker ONNX")
                    _failed.add("rerank")
    return _reranker


def embed_one(text: str) -> list[float] | None:
    e = embedder()
    return e.embed([text])[0] if e else None


def vec_literal(v: list[float]) -> str:
    return "[" + ",".join(f"{x:.6f}" for x in v) + "]"
