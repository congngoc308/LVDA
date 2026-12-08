# Postgres 16 (alpine, giữ tương thích volume cũ) + pgvector cho chỉ mục vector HNSW của pipeline RAG.
FROM postgres:16-alpine
ARG PGVECTOR_VERSION=v0.8.0
RUN apk add --no-cache --virtual .build-deps git build-base \
 && git clone --depth 1 --branch ${PGVECTOR_VERSION} https://github.com/pgvector/pgvector.git /tmp/pgvector \
 && cd /tmp/pgvector && make with_llvm=no OPTFLAGS="" && make with_llvm=no install \
 && rm -rf /tmp/pgvector && apk del .build-deps
