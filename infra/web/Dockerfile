FROM python:3.14-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/app/apps
WORKDIR /app
COPY infra/web/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY apps/ui ./apps/ui
RUN useradd --create-home --uid 10001 webuser
USER webuser
EXPOSE 8010
CMD ["uvicorn", "ui.main:app", "--host", "0.0.0.0", "--port", "8010", "--no-access-log", "--no-proxy-headers"]
