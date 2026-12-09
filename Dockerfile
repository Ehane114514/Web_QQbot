FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    QQBOT_PLATFORM_MODE=1 QQBOT_DATA_DIR=/data QQBOT_UI_BIND=0.0.0.0
WORKDIR /app
RUN groupadd --gid 10001 qqbot \
    && useradd --uid 10001 --gid 10001 --create-home qqbot \
    && install -d -o qqbot -g qqbot -m 0700 /data
COPY . /app
USER 10001:10001
EXPOSE 39765
HEALTHCHECK --interval=15s --timeout=3s --start-period=30s CMD ["python", "-c", "from urllib.request import urlopen; urlopen('http://127.0.0.1:39765/health/ready', timeout=2).close()"]
CMD ["python", "container_entrypoint.py"]
