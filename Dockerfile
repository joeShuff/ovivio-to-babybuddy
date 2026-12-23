FROM python:3.12-slim

LABEL org.opencontainers.image.title="ovivio-to-babybuddy"
LABEL org.opencontainers.image.description="Syncs Ovivio nursery diary to Baby Buddy"

WORKDIR /app

# Golden moments: emoji for the cards, and exiftool to set photo and video dates
RUN apt-get update && apt-get install -y --no-install-recommends \
        fonts-noto-color-emoji libimage-exiftool-perl \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY sync.py golden_moments.py golden_card.py golden_notes.py nursery_notes.py ./
COPY fonts ./fonts

# Volumes
# /config  – mount your config.yaml here
# /data    – diary JSON cache files and golden moments are written here

VOLUME ["/config", "/data"]

ENV CONFIG_PATH=/config/config.yaml
ENV DATA_DIR=/data

CMD ["python", "-u", "sync.py"]
