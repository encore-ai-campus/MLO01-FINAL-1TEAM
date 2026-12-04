FROM python:3.14-slim

ENV APP_IMAGE_DB_CONTRACT=v2.2

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app/apps \
    EMBED_TOKENIZER_PATH=/app/model/tokenizer.json \
    TZ=Asia/Seoul

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY apps/rag_api ./apps/rag_api
COPY apps/rag_shared ./apps/rag_shared
ADD --checksum=sha256:bed0c218bf2a85500014ecadb69d0f83c94b30526235f4bf2cac6d5c40bb5ced https://huggingface.co/nlpai-lab/KURE-v3/resolve/5b0494e801cd5cc21234012df1b83cfdb42b2065/tokenizer.json /app/model/tokenizer.json

RUN chmod 0444 /app/model/tokenizer.json && useradd --create-home --uid 10001 appuser

USER appuser

RUN python -c "import os; from rag_api.main import app; from rag_shared.embed_tokens import KURE_V3_TOKENIZER_SHA256, load_verified_tokenizer; load_verified_tokenizer(os.environ['EMBED_TOKENIZER_PATH'], KURE_V3_TOKENIZER_SHA256); print(app.title)"

EXPOSE 8000

CMD ["uvicorn", "rag_api.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
