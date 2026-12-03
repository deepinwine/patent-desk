FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/home/patent
RUN apt-get update && apt-get install -y --no-install-recommends \
    libreoffice-writer libreoffice-calc libreoffice-impress fonts-wqy-zenhei \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 10001 --create-home patent \
    && mkdir -p /app /data /backups && chown patent:patent /app /data /backups
WORKDIR /app
COPY requirements-lock.txt ./
RUN pip install --no-cache-dir -r requirements-lock.txt
COPY --chown=patent:patent . .
USER patent
EXPOSE 8000
CMD ["gunicorn", "--config", "gunicorn.conf.py", "wsgi:application"]
