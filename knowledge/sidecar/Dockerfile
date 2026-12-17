# Build context is knowledge/ (not knowledge/sidecar/) so the OpenSearch
# index/pipeline definitions travel with the code — the sidecar creates them
# on startup and before every job.
FROM python:3.13-slim

WORKDIR /srv

COPY sidecar/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY sidecar/*.py ./
COPY opensearch/ ./opensearch/

# /data holds the job journal (mounted volume in compose)
RUN useradd --uid 1000 --user-group --no-create-home knowledge \
    && mkdir -p /data && chown knowledge:knowledge /data
USER knowledge

EXPOSE 8080

# Liveness only: /healthz returns 503 when OpenSearch or Ollama is down, which
# is a real signal to report but NOT a reason to mark this container unhealthy
# and restart it. Same rationale as health/Dockerfile.
HEALTHCHECK --interval=30s --timeout=10s --retries=3 --start-period=20s \
  CMD ["python", "-c", "import sys,urllib.request;sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/livez',timeout=5).status==200 else 1)"]

# 0.0.0.0 is container-internal: the only host exposure is the loopback port
# mapping in compose. Same posture as health/Dockerfile.
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8080"]
