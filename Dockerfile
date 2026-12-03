# 生产镜像。只安装 requirements.lock 中的精确版本，运行时使用非 root 用户。
# 基础镜像标签固定到 3.11 系列；正式发布时应改用镜像摘要 (digest) 固定。
FROM python:3.11-alpine AS builder

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /build

# 少数依赖没有 musllinux wheel 时需要在构建阶段编译。
RUN apk add --no-cache build-base linux-headers

COPY requirements.lock ./

RUN python -m venv /opt/venv \
    && /opt/venv/bin/pip install -r requirements.lock

FROM python:3.11-alpine AS runtime

ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

RUN apk add --no-cache ca-certificates \
    && addgroup -S appgroup \
    && adduser -S appuser -G appgroup \
    && mkdir -p /var/log/dcbot \
    && chown -R appuser:appgroup /var/log/dcbot

COPY --from=builder /opt/venv /opt/venv
COPY --chown=appuser:appgroup main.py ./
COPY --chown=appuser:appgroup src ./src

USER appuser

STOPSIGNAL SIGTERM

CMD ["python", "-u", "main.py"]
