FROM python:3.11-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 RUFF_CACHE_DIR=/tmp/ruff-cache
WORKDIR /app
COPY services/drama-api/requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY services/drama-api/ ./
COPY db/schema.sql /app/db/schema.sql
COPY db/migrations /app/db/migrations
COPY scripts/ /app/scripts/
RUN useradd --create-home app && chown -R app:app /app
USER app
CMD ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
