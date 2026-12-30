FROM denoland/deno:bin AS deno
FROM python:3.13-slim-bookworm AS base
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HOME=/tmp/ytmad DENO_DIR=/tmp/deno \
    NUMBA_CACHE_DIR=/tmp/ytmad-numba
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates tzdata \
    && rm -rf /var/lib/apt/lists/*
COPY --from=deno /deno /usr/local/bin/deno
WORKDIR /app
COPY pyproject.toml README.md ./
COPY ytmusic_artist_downloader/ ytmusic_artist_downloader/
RUN python -m pip install --no-cache-dir '.[sync,bpm]' && python -m pip check

FROM base AS test
RUN python -m pip install --no-cache-dir pytest
COPY tests/ tests/
USER 1001:100
RUN python -m pytest -p no:cacheprovider

FROM base AS runtime
USER 1001:100
WORKDIR /data
ENTRYPOINT ["ytmad"]
CMD ["library", "plan"]
