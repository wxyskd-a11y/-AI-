FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY services/drama-api/requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY services/drama-api/ ./
COPY db/schema.sql /app/db/schema.sql
RUN useradd --create-home app
USER app
CMD ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
