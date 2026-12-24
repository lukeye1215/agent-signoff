FROM python:3.13-slim
RUN apt-get update && apt-get install -y --no-install-recommends tzdata && rm -rf /var/lib/apt/lists/* \
 && groupadd -g 10002 taskos && useradd -u 10002 -g 10002 -M -s /usr/sbin/nologin taskos
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY taskos ./taskos
COPY web ./web
ENV TASKOS_DATA_DIR=/data TASKOS_CONFIG=/config/agents.yaml TASKOS_WEB_DIR=/srv/web HOST=0.0.0.0 PORT=8781 \
    PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER taskos
EXPOSE 8781
HEALTHCHECK --interval=30s --timeout=3s --retries=3 CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8781/ready')"
CMD ["python", "-m", "taskos.app"]
