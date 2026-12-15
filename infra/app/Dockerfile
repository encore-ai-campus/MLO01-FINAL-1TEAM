FROM python:3.14-slim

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
# 외부 팩 설치 확인(python -m rag_pipeline.install_pack)이 이미지 안에서 돎
COPY apps/rag_pipeline ./apps/rag_pipeline
ADD --checksum=sha256:bed0c218bf2a85500014ecadb69d0f83c94b30526235f4bf2cac6d5c40bb5ced https://huggingface.co/nlpai-lab/KURE-v3/resolve/5b0494e801cd5cc21234012df1b83cfdb42b2065/tokenizer.json /app/model/tokenizer.json
ADD --checksum=sha256:cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30 https://huggingface.co/nlpai-lab/KURE-v3/resolve/5b0494e801cd5cc21234012df1b83cfdb42b2065/LICENSE /app/model/LICENSE
ADD --checksum=sha256:5ae76a0d16eef67e28c81bfdb0b3c8687d14e9b57094090151e7541aac457ae9 https://huggingface.co/nlpai-lab/KURE-v3/resolve/5b0494e801cd5cc21234012df1b83cfdb42b2065/LICENSE-OpenMDW-1.1 /app/model/LICENSE-OpenMDW-1.1
ADD --checksum=sha256:95a30beb40874a37b4b4ca76fb55a9ae5ce58c83f81be027899f6cf72e078925 https://huggingface.co/nlpai-lab/KURE-v3/resolve/5b0494e801cd5cc21234012df1b83cfdb42b2065/NOTICE /app/model/NOTICE
ADD --checksum=sha256:31aa40574e995ae5741c61970e35bc2104dde1a6fc2b29bf2fb645511667ee81 https://huggingface.co/nlpai-lab/KURE-v3/resolve/5b0494e801cd5cc21234012df1b83cfdb42b2065/THIRD_PARTY_NOTICES.md /app/model/THIRD_PARTY_NOTICES.md

ARG DB_FEATURES=""
ENV APP_IMAGE_DB_CONTRACT=v2.4 APP_IMAGE_DB_FEATURES="${DB_FEATURES}"
RUN python -m rag_shared.image_db APP --check

RUN chmod 0444 /app/model/* && useradd --create-home --uid 10001 appuser

USER appuser

RUN python -c "import os; from rag_api.main import app; from rag_shared.embed_tokens import KURE_V3_TOKENIZER_SHA256, load_verified_tokenizer; load_verified_tokenizer(os.environ['EMBED_TOKENIZER_PATH'], KURE_V3_TOKENIZER_SHA256); print(app.title)" \
    && python -m rag_pipeline.install_pack --help >/dev/null

EXPOSE 8000

CMD ["uvicorn", "rag_api.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
