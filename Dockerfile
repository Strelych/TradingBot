FROM python:3.12-slim
ENV OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=2 MPLCONFIGDIR=/tmp/mpl PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 BOT_DATA_DIR=/app/data
WORKDIR /app
COPY requirements.txt .
RUN --mount=type=secret,id=proxy_ca,target=/etc/ssl/certs/ca-certificates.crt pip install --no-cache-dir -r requirements.txt && pip check \
    && mkdir data && chown 10001:10001 data
COPY --chmod=644 *.py web_ui.html ./
ARG BOT_REVISION=unknown
ARG BOT_BRANCH=unknown
ENV BOT_REVISION=$BOT_REVISION BOT_BRANCH=$BOT_BRANCH
USER 10001:10001
EXPOSE 8765
HEALTHCHECK --interval=15s --timeout=4s --start-period=10s --retries=3 CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/healthz',timeout=3)"]
CMD ["python", "-m", "uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8765"]
