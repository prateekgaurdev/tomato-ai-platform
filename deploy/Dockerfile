# One image for every service. compose.yaml picks the command.
FROM python:3.12-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.12 /uv /bin/uv
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=0
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev
# The embedding model is part of the image, so a restart never depends on another website.
RUN .venv/bin/python -c "from fastembed import TextEmbedding; list(TextEmbedding('sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2', cache_dir='/models').embed(['warm']))"

FROM python:3.12-slim
RUN useradd --system --uid 10001 --no-create-home tomato
WORKDIR /app
COPY --from=build /app/.venv /app/.venv
COPY --from=build --chown=tomato /models /models
COPY migrations ./migrations
COPY scripts ./scripts
COPY tomato ./tomato
ENV PATH=/app/.venv/bin:$PATH PYTHONPATH=/app PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 EMBED_CACHE=/models HF_HUB_OFFLINE=1
USER tomato
