FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    AUTODL_MONITOR_LOG_DIR=/data/logs

RUN apt-get update \
    && apt-get install -y --no-install-recommends openssh-client autossh \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY pyproject.toml README.md ./
COPY proxy ./proxy
COPY main.py autodl_gpu_agent.py ./

RUN pip install --no-cache-dir . \
    && mkdir -p /data/logs

EXPOSE 8000

CMD ["autodl-monitor", "--host", "0.0.0.0", "--port", "8000", "-c", "/data/servers.json", "--log-dir", "/data/logs"]
