PY ?= python
BACKEND := backend

.PHONY: up db seed models rag-index api web test lint typecheck cov eval eval-verifier eval-agent mcp check

up:            ## whole stack in Docker: http://localhost:5179
	docker compose up -d --build

db:
	docker compose up -d --wait db

seed: db       ## create schemas, synthetic Olist data, metrics, demo users
	cd $(BACKEND) && $(PY) -m lvda.seed.bootstrap

models:        ## tải BGE-M3 + bge-reranker-v2-m3 (ONNX INT8, ~1,1 GB) vào backend/models
	cd $(BACKEND) && $(PY) -c "from huggingface_hub import hf_hub_download as d; [d(r, f, local_dir='models/'+r.split('/')[1]) for r in ('Xenova/bge-m3','onnx-community/bge-reranker-v2-m3-ONNX') for f in ('onnx/model_int8.onnx','tokenizer.json')]"

rag-index:     ## dựng 6 chỉ mục RAG (M4) cho database 1
	cd $(BACKEND) && $(PY) -m lvda.rag.index 1

api:          ## engine V1 mặc định; LVDA_ASK_ENGINE= (để trống) chạy pipeline LangGraph cũ
	cd $(BACKEND) && LVDA_ASK_ENGINE=$${LVDA_ASK_ENGINE-v1} $(PY) -m uvicorn lvda.main:app --port 8020

web:
	cd frontend && npm run dev

test:
	cd $(BACKEND) && $(PY) -m pytest -q

lint:
	cd $(BACKEND) && ruff check .

typecheck:
	cd $(BACKEND) && mypy --follow-imports=silent lvda/verifier lvda/sqlscope.py lvda/catalog.py lvda/db.py

cov:           ## NFR-04: verifier coverage gate
	cd $(BACKEND) && $(PY) -m pytest -q --cov=lvda/verifier --cov-report=term --cov-fail-under=80

eval: seed     ## NFR-03: one command reproduces every number in EVAL.md
	cd $(BACKEND) && $(PY) -m lvda.evaluation all

eval-verifier:
	cd $(BACKEND) && $(PY) -m lvda.evaluation verifier

eval-agent:
	cd $(BACKEND) && $(PY) -m lvda.evaluation agent

mcp:
	cd $(BACKEND) && $(PY) mcp_server.py --http

check: lint typecheck cov
