# Local-first Desktop Assistant Backend (reproducible container build)
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    ASSISTANT_DATA_DIR=/data \
    ASSISTANT_HOST=127.0.0.1 \
    ASSISTANT_PORT=8000

WORKDIR /app

COPY pyproject.toml README.md alembic.ini ./
COPY src ./src

RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -e .

RUN useradd --create-home assistant && mkdir -p /data && chown -R assistant:assistant /app /data
USER assistant

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health')" || exit 1

CMD ["python", "src/main.py", "--show-paths"]
