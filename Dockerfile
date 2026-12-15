FROM python:3.12-slim-bookworm

ARG VLLM_ROUTER_VERSION=0.1.17

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_ROOT_USER_ACTION=ignore \
    TZ=Asia/Shanghai

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 1501 vllm-router \
    && useradd --uid 1501 --gid 1501 --no-create-home --home-dir /app --shell /usr/sbin/nologin vllm-router

RUN python -m pip install --no-cache-dir --only-binary=:all: "vllm-router==${VLLM_ROUTER_VERSION}"

WORKDIR /app
COPY packaging/run-vllm-router.sh /app/run-vllm-router.sh
RUN chmod 0755 /app/run-vllm-router.sh

USER 1501:1501
EXPOSE 30120
ENTRYPOINT ["/app/run-vllm-router.sh"]
