FROM python:3.11-slim-bookworm

# CLI audio ringan + libopus0 untuk decode TTS Opus dari server Xiaozhi
RUN apt-get update && apt-get install -y --no-install-recommends \
    pulseaudio-utils \
    alsa-utils \
    libopus0 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app/ /app/
CMD ["python", "-u", "audio_bridge.py"]