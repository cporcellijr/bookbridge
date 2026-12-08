# [START FILE: abs-kosync-enhanced/Dockerfile]
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    FLASK_APP=web_server.py \
    PYTHONPATH="/app" \
    LD_LIBRARY_PATH="$LD_LIBRARY_PATH:/usr/local/lib/python3.11/site-packages/nvidia/cublas/lib:/usr/local/lib/python3.11/site-packages/nvidia/cudnn/lib"

WORKDIR /app

ARG APP_VERSION=dev
ENV APP_VERSION=${APP_VERSION}

# 1. Install System Dependencies
# FFmpeg with full codec support for audio conversion
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
    ffmpeg \
    libavcodec-extra \
    curl \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /app/requirements.txt
COPY requirements-ctc.txt /app/requirements-ctc.txt

# 2. Install Python Dependencies
ARG INSTALL_GPU=false
# CTC forced alignment (issue #426) is opt-in: torch/torchaudio are large and stay
# out of the standard image. Build with --build-arg INSTALL_CTC=true (the -ctc tag).
ARG INSTALL_CTC=false
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r /app/requirements.txt && \
    if [ "$INSTALL_GPU" = "true" ]; then \
    pip install --no-cache-dir nvidia-cublas-cu12 nvidia-cudnn-cu12; \
    fi && \
    if [ "$INSTALL_CTC" = "true" ]; then \
    pip install --no-cache-dir -r /app/requirements-ctc.txt; \
    fi

# 3. Create directories
RUN mkdir -p /app/src /app/templates /app/static /app/scripts /data/audio_cache /data/logs /data/transcripts

# 4. Copy Application Code
COPY src/ /app/src/
COPY templates/ /app/templates/
# UI translations: only the .po sources are in git; compile them to .mo here.
# A language without a compiled catalog is simply not offered (English fallback).
COPY translations/ /app/translations/
RUN pybabel compile -d /app/translations --statistics
COPY static/ /app/static/
COPY alembic/ /app/alembic/
COPY alembic.ini /app/alembic.ini
COPY plugins/ /app/plugins/
COPY RELEASE_NOTES.md /app/RELEASE_NOTES.md
COPY scripts/backup_db.sh scripts/repair_bookfusion_user_api_ids.py /app/scripts/

COPY start.sh /app/start.sh
RUN sed -i 's/\r$//' /app/start.sh /app/scripts/backup_db.sh /app/scripts/repair_bookfusion_user_api_ids.py && \
    chmod +x /app/start.sh /app/scripts/backup_db.sh /app/scripts/repair_bookfusion_user_api_ids.py

EXPOSE 5757

# Worker mode serves no HTTP port: it is healthy while its loop and heartbeats keep
# touching /tmp/bookbridge-worker.alive (at most WORKER_LEASE_SECONDS/3 apart, <= 20 min).
# A first start after an update can spend minutes in migrations (compressing maps,
# VACUUM); a restart mid-way would start them over, so the start period is long.
HEALTHCHECK --interval=30s --timeout=10s --start-period=30m --retries=3 \
    CMD if [ "$BOOKBRIDGE_MODE" = "worker" ]; then \
          [ -n "$(find /tmp/bookbridge-worker.alive -mmin -30 2>/dev/null)" ]; \
        else curl -f http://localhost:5757/; fi || exit 1

CMD ["/app/start.sh"]
# [END FILE]
