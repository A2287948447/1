# 基础镜像支持替换为国内镜像加速拉取，例如：
#   docker build --build-arg NODE_IMAGE=docker.m.daocloud.io/library/node:22-alpine \
#                --build-arg PYTHON_IMAGE=docker.m.daocloud.io/library/python:3.11-slim ...
ARG NODE_IMAGE=node:22-alpine
ARG PYTHON_IMAGE=python:3.11-slim

# 第一阶段：构建前端（Vue + Vite）
FROM ${NODE_IMAGE} AS build

WORKDIR /app/frontend

# 复制前端依赖文件（.npmrc 内已配置国内 npm 镜像源）
COPY frontend/package*.json frontend/.npmrc ./

# 安装依赖
RUN npm install

# 复制前端源代码并构建（限制 Node 堆内存，避免小内存服务器构建时被 OOM）
COPY frontend/ ./
RUN NODE_OPTIONS=--max-old-space-size=512 npm run build

# 第二阶段：运行后端（FastAPI + pi-agent），同时托管前端构建产物
FROM ${PYTHON_IMAGE}

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    FRONTEND_DIR=/app/frontend/dist \
    DATABASE_URL=sqlite:////app/backend/data/app.db

WORKDIR /app

# 可替换为其它 Debian 镜像站，例如 mirrors.tuna.tsinghua.edu.cn、mirrors.ustc.edu.cn
ARG APT_MIRROR=mirrors.aliyun.com

# onnxruntime 运行本地 embedding 模型需要 libgomp
RUN set -eux; \
    for f in /etc/apt/sources.list /etc/apt/sources.list.d/debian.sources; do \
        if [ -f "$f" ]; then \
            sed -i "s|https\?://deb.debian.org|http://${APT_MIRROR}|g; s|https\?://security.debian.org|http://${APT_MIRROR}|g" "$f"; \
        fi; \
    done; \
    apt-get update \
    && apt-get install -y --no-install-recommends libgomp1 \
    && rm -rf /var/lib/apt/lists/*

# 安装后端依赖（requirements.txt 内已配置阿里云 pip 镜像源）
COPY backend/requirements.txt ./backend/requirements.txt
RUN pip install -r backend/requirements.txt

# 复制后端源代码
COPY backend/ ./backend/

# 复制前端构建产物
COPY --from=build /app/frontend/dist ./frontend/dist

# 数据目录（运行时挂载：SQLite 数据库 app.db 与工作区目录 workspaces/）
RUN mkdir -p /app/backend/data/workspaces

# 登录配置 config.json 已被 .gitignore / .dockerignore 忽略，不会进入镜像；
# 运行时把本地 config.json 挂载为单文件（注意：源文件必须存在，否则 Docker 会创建目录导致读不到）：
#   -v $(pwd)/config.json:/app/config.json:ro
#   # 或者放在容器根目录：-v $(pwd)/config.json:/config.json:ro
# 程序会按顺序查找：AUTH_CONFIG_PATH、/app/config.json、/app/backend/config.json、
# CWD/config.json、/app/backend/data/config.json、/config.json。
# 也可以在构建时直接复制：COPY config.json /app/config.json（需先从 .dockerignore 移除）

WORKDIR /app/backend

EXPOSE 7888

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:7888/api/health')" || exit 1

CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "7888"]
