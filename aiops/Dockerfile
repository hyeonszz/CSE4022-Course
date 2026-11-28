FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1

RUN useradd --create-home --uid 10001 aiops && mkdir /app /data && chown aiops:aiops /app /data
WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY --chown=aiops:aiops config.py redact.py docker_api.py diagnose.py remediate.py webhook.py gate.py ./

USER aiops
EXPOSE 8088
CMD ["uvicorn", "webhook:app", "--host", "0.0.0.0", "--port", "8088"]
