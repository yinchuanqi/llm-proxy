FROM python:3.12-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1
RUN pip install --no-cache-dir "fastapi==0.115.6" "uvicorn[standard]==0.34.0" "httpx==0.28.1" "pyyaml==6.0.2"
COPY app.py store.py ./
COPY web ./web
EXPOSE 8910
# 默认只监听回环，交给 nginx/caddy 反代；裸跑可设 LLM_PROXY_BIND=0.0.0.0
CMD ["sh", "-c", "uvicorn app:app --host ${LLM_PROXY_BIND:-127.0.0.1} --port ${LLM_PROXY_PORT:-8910} --workers 1 --log-level info"]
