FROM python:3.12-slim

LABEL org.opencontainers.image.title="NoiseDock" \
      org.opencontainers.image.description="Lokaler Audio-Downloader und -Konverter mit Web-UI"

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_ROOT_USER_ACTION=ignore

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg tini tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

# YouTube ändert sich laufend. Mit einem neuen Wert (z. B. dem Datum) wird nur diese
# Schicht neu gebaut und die neueste yt-dlp-Version geholt. Der eigene Schritt ist Absicht:
# spotdl begrenzt yt-dlp auf Versionen vor 2027, pip meldet das hier nur als Warnung.
ARG YTDLP_REFRESH=initial
RUN echo "yt-dlp-Stand: ${YTDLP_REFRESH}" && pip install --upgrade "yt-dlp[default]" deno

COPY *.py ./
COPY templates ./templates
COPY static ./static
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod 755 /usr/local/bin/docker-entrypoint.sh \
    && mkdir -p /data/music /data/config /app/logs

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import os,urllib.request as u; u.urlopen('http://127.0.0.1:%s/api/health' % (os.environ.get('APP_PORT') or 8080), timeout=4)"]

ENTRYPOINT ["tini", "--", "docker-entrypoint.sh"]
CMD ["python", "launcher.py"]
