FROM python:3.14-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/app/apps TZ=Asia/Seoul
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY apps/rag_pipeline ./apps/rag_pipeline
COPY apps/rag_shared ./apps/rag_shared
ARG DB_FEATURES=""
ENV PIPE_IMAGE_DB_CONTRACT=v2.4 PIPE_IMAGE_DB_FEATURES="${DB_FEATURES}"
RUN python -m rag_shared.image_db PIPE --check

RUN useradd --create-home --uid 10001 pipeuser
USER pipeuser
EXPOSE 8021
CMD ["uvicorn", "rag_pipeline.main:app", "--host", "0.0.0.0", "--port", "8021", "--no-proxy-headers", "--no-access-log"]
