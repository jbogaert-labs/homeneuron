# HomeNeuron container image. For GPU data, run with the NVIDIA container runtime (--gpus all)
# so nvidia-smi is available. Without it the GPU plugin shows "no GPU data".
FROM python:3.13-slim
# LAI_MANAGED_BY=docker: no self-update in a container (update by pulling a new image).
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 LAI_DATA_DIR=/data LAI_PORT=8095 LAI_MANAGED_BY=docker LAI_BACKUP_DIR=/data/backups
WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY lokaleai ./lokaleai
COPY deploy/requirements-bundle.txt ./
RUN pip install --no-cache-dir --require-hashes -r requirements-bundle.txt && pip install --no-cache-dir --no-deps . && useradd --system --home-dir /data lokaleai && mkdir -p /data && chown lokaleai /data
USER lokaleai
VOLUME ["/data"]
EXPOSE 8095 11435
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import os,urllib.request;urllib.request.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('LAI_PORT','8095'))"
CMD ["lokale-ai"]
