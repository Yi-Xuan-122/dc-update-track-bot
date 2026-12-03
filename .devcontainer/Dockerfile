# 开发镜像。依赖集合与生产共用 requirements.lock，并在此基础上安装开发工具。
FROM python:3.11-alpine AS builder

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /opt/pysetup

RUN apk add --no-cache build-base linux-headers

COPY requirements.lock requirements-dev.txt ./

RUN python -m venv /opt/venv \
    && /opt/venv/bin/pip install -r requirements-dev.txt

FROM python:3.11-alpine

ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /workspace

COPY --from=builder /opt/venv /opt/venv

COPY . .
# --- DVE --- 仅在开发环境中注释以下代码
RUN addgroup -S appgroup && adduser -S appuser -G appgroup
USER appuser
CMD ["python","-u","main.py"]