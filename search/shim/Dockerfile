FROM python:3.13-slim

WORKDIR /srv

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY main.py .

# /data holds the persisted Perplexity daily counter (mounted volume in compose)
RUN useradd --uid 1000 --user-group --no-create-home shim \
    && mkdir -p /data && chown shim:shim /data
USER shim

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --retries=3 --start-period=5s \
  CMD ["python", "-c", "import sys,urllib.request;sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/healthz',timeout=4).status==200 else 1)"]

CMD ["python", "main.py"]
