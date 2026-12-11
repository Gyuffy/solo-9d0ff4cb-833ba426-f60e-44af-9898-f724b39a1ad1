FROM python:3.11-slim

# 补绣台运行时只使用 Python 标准库，无需 pip 安装任何依赖，构建快速且可离线复用基础镜像。
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOST=0.0.0.0 \
    PORT=8000 \
    GSB_DATA_DIR=/data

WORKDIR /app

# 应用代码、静态网页与随附样例（含截断副本与 manifest.json）
COPY app ./app
COPY web ./web
COPY samples ./samples

# 工单台账数据目录（由 docker-compose 命名卷挂载持久化）
RUN mkdir -p /data
VOLUME ["/data"]

EXPOSE 8000

HEALTHCHECK --interval=10s --timeout=5s --start-period=3s --retries=5 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=4)" || exit 1

# 直接以模块方式启动标准库 HTTP 服务
CMD ["python", "-m", "app.server"]
