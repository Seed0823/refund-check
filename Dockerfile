FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    TZ=Asia/Shanghai

WORKDIR /app

# 国内构建走阿里云 PyPI 镜像；需要时可 --build-arg 覆盖
ARG PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/

COPY requirements.txt ./
RUN pip install -r requirements.txt -i "$PIP_INDEX_URL"

COPY app ./app
COPY tools ./tools
COPY tests ./tests

# 挂载点占位：容器首次启动前宿主机目录可能还不存在
RUN mkdir -p /app/data /app/output

EXPOSE 8000

# 单 worker 启动网页端
CMD ["uvicorn", "app.web.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
