FROM python:3.13-slim
RUN apt-get update && apt-get install -y --no-install-recommends git tzdata && rm -rf /var/lib/apt/lists/* \
 && groupadd -g 10001 memory && useradd -u 10001 -g 10001 -m -s /usr/sbin/nologin memory
WORKDIR /srv
COPY requirements*.txt ./
ARG MEANING=""
RUN pip install --no-cache-dir -r requirements.txt ${MEANING:+-r requirements-meaning.txt}
COPY app ./app
ENV MEMORY_DATA_DIR=/data MEMORY_CONFIG=/config/agents.yaml HOST=0.0.0.0 PORT=8780 \
    PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER memory
RUN git config --global safe.directory "*"
EXPOSE 8780
HEALTHCHECK --interval=30s --timeout=3s --retries=3 CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8780/health')"
CMD ["python", "-m", "app.server"]
