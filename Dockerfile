FROM denoland/deno:bin-2.9.8 AS deno
FROM python:3.11-slim-trixie

# ffmpeg is required for merging/remuxing video+audio
RUN apt-get update && \
    apt-get install -y --no-install-recommends ffmpeg nodejs && \
    rm -rf /var/lib/apt/lists/*

COPY --from=deno /deno /usr/local/bin/deno
RUN deno --version
WORKDIR /app

COPY requirements.txt .
RUN pip install --upgrade --no-cache-dir -r requirements.txt

COPY downloader.py start-server.sh .
RUN mkdir -p /downloads

ENV SERVER_MODE=1
ENV PORT=7891

EXPOSE ${PORT}

# gunicorn: 1 threaded worker, 10 min timeout (for long downloads)
CMD ["sh", "start-server.sh"]
