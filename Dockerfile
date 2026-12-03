FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/home/patent
# 可选构建参数，默认使用官方源；官方源过慢时可换成镜像站，例如
#   --build-arg APT_MIRROR=mirrors.aliyun.com --build-arg PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/
ARG APT_MIRROR=
RUN if [ -n "$APT_MIRROR" ]; then \
        sed -i "s|http://deb.debian.org/|http://$APT_MIRROR/|g" /etc/apt/sources.list.d/debian.sources; \
    fi \
    && apt-get update && apt-get install -y --no-install-recommends \
    libreoffice-writer libreoffice-calc libreoffice-impress fonts-wqy-zenhei \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 10001 --create-home patent \
    && mkdir -p /app /data /backups && chown patent:patent /app /data /backups
WORKDIR /app
COPY requirements-lock.txt ./
ARG PIP_INDEX_URL=https://pypi.org/simple
RUN pip install --no-cache-dir -i "$PIP_INDEX_URL" -r requirements-lock.txt
COPY --chown=patent:patent . .
USER patent
EXPOSE 8000
CMD ["gunicorn", "--config", "gunicorn.conf.py", "wsgi:application"]
