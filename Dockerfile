# ==================== Stage 1: 构建前端静态资源 ====================
FROM node:22-alpine AS frontend-builder

WORKDIR /build/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci

COPY frontend/ ./
RUN npm run build

# ==================== Stage 2: 后端运行时 + 前端静态产物 ====================
FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    PATH="/app/backend/.venv/bin:$PATH"

WORKDIR /app

# 安装健康检查用 curl 与 IANA 时区数据库（保障 ZoneInfo("Asia/Shanghai") 可用）
RUN apt-get update && apt-get install -y --no-install-recommends curl tzdata \
    && rm -rf /var/lib/apt/lists/*
COPY --from=ghcr.io/astral-sh/uv:0.13.9 /uv /usr/local/bin/uv

# 安装后端依赖（严格锁版本，利用 Docker 层缓存）
COPY backend/pyproject.toml backend/uv.lock /app/backend/
WORKDIR /app/backend
RUN uv sync --frozen --no-dev --no-cache --python 3.12

# 复制后端代码与前端构建产物
COPY backend/app /app/backend/app
COPY --from=frontend-builder /build/frontend/dist /app/frontend/dist

# 创建非特权运行用户：仅数据目录可写，源码/前端静态产物与 .venv 保持只读可执行
RUN groupadd -r app \
    && useradd -r -g app -d /app -s /sbin/nologin app \
    && mkdir -p /app/backend/data \
    && chmod -R a+rX /app/backend/.venv /app/backend/app /app/frontend/dist \
    && chown -R app:app /app/backend/data

USER app

EXPOSE 8000

CMD ["sh", "-c", "exec /app/backend/.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers ${WEB_WORKERS:-2} --no-proxy-headers"]
