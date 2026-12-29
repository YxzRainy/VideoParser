FROM python:3.13-slim@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp
WORKDIR /srv
COPY requirements.txt .
RUN pip install --disable-pip-version-check --no-cache-dir -r requirements.txt && pip check && mkdir /state && chown 10001:10001 /state
COPY rules.py .
USER 10001:10001
FROM base AS browser_base
USER root
RUN apt-get update -qq && apt-get install -y --no-install-recommends chromium-headless-shell \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir playwright==1.66.1
USER 10001:10001
FROM base AS browser_net
COPY gateway.py browser_net.py .
CMD ["python","browser_net.py"]
FROM browser_base AS renderer
COPY renderer.py gateway.py browser_net.py .
CMD ["uvicorn","renderer:app","--host","0.0.0.0","--port","8080","--no-proxy-headers","--no-access-log","--limit-concurrency","5"]
FROM base AS gateway
COPY gateway.py .
CMD ["uvicorn","gateway:app","--host","0.0.0.0","--port","8080","--no-proxy-headers","--no-access-log","--limit-concurrency","12"]
FROM base AS worker
COPY worker.py .
CMD ["uvicorn","worker:app","--host","0.0.0.0","--port","8080","--no-proxy-headers","--no-access-log","--limit-concurrency","8"]
FROM base AS web
COPY server.py accounts.py local_client.py .
COPY static/ static/
CMD ["uvicorn","server:app","--host","0.0.0.0","--port","8080","--no-server-header","--no-proxy-headers","--no-access-log","--limit-concurrency","64"]
