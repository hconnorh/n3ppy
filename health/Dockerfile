FROM python:3.13-slim

WORKDIR /srv

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py .

RUN useradd --uid 1000 --user-group --no-create-home health
USER health

EXPOSE 18790

# Liveness only — gateway reachability is what GET /health reports; the
# sidecar container's own health must not flap when the gateway is down.
HEALTHCHECK --interval=60s --timeout=10s --retries=3 --start-period=10s \
  CMD ["python", "-c", "import os,sys,urllib.request;req=urllib.request.Request('http://127.0.0.1:18790/livez',headers={'Authorization':'Bearer '+os.environ.get('HEALTH_TOKEN','')});sys.exit(0 if urllib.request.urlopen(req,timeout=5).status==200 else 1)"]

CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "18790"]
