FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_ROOT_USER_ACTION=ignore \
    TZ=Asia/Shanghai

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 1501 vllm-proxy \
    && useradd --uid 1501 --gid 1501 --no-create-home --home-dir /app --shell /usr/sbin/nologin vllm-proxy

RUN python -m pip install --no-cache-dir --only-binary=:all: \
    "fastapi==0.168.0" \
    "uvicorn==0.57.0" \
    "httpx==0.29.0"

WORKDIR /app
COPY proxy/app.py /app/app.py

USER 1501:1501
EXPOSE 30120
CMD ["python", "/app/app.py"]
