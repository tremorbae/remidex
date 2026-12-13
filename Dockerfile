# RemiDex on the web (remidex.xyz): hosted/web.py runs the website, everyone's dashboards and everyone's bots.
FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 REMIDEX_DATA=/data PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
# Chrome is headed on Xvfb: Cloudflare's check lets that through and stops headless Chrome.
# chromium here is Playwright's browser, installed below.
RUN apt-get update \
 && apt-get install -y --no-install-recommends xvfb \
 && pip install --no-cache-dir "psycopg2-binary>=2.9.9,<3.0" "curl_cffi>=0.13,<0.14" "playwright==1.49.1" \
 && playwright install-deps chromium \
 && playwright install chromium \
 && chmod -R a+rX /ms-playwright \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --create-home remidex

WORKDIR /app
COPY . .

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD python3 -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\", 10000)}/healthz', timeout=3)" || exit 1

# (It starts as root only to hand the disk to the remidex user, and runs as that user from then on: see drop_root.)
CMD ["python3", "hosted/web.py"]
