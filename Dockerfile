FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --create-home --uid 10001 conv

WORKDIR /app
COPY server.py /app/server.py

ENV PORT=8080 CACHE_DIR=/data/cache TRUST_PROXY=1
RUN mkdir -p /data/cache && chown -R conv /data
USER conv
VOLUME ["/data"]
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request,os;urllib.request.urlopen('http://127.0.0.1:'+os.environ.get('PORT','8080')+'/health',timeout=4)"

CMD ["python", "-u", "/app/server.py"]
