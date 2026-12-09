#!/bin/sh
# Whisper speech-to-text on vult, pinned to the RTX 4070 Super (shares it with Kokoro; ~2 GB VRAM).
# jarvis-voice tries this first (STT_URLS) and falls back to the M920q's CPU jarvis-speech when vult is off
# or in Windows. Builds straight from GitHub (the M920q pushes on every commit), so commit there first after changing jarvis-speech/.
set -e
docker build -t jarvis-stt-gpu -f Dockerfile.gpu "https://github.com/Dubstep-626/homelab.git#main:jarvis-speech"
docker rm -f jarvis-stt 2>/dev/null || true
docker run -d --name jarvis-stt --restart unless-stopped \
  --gpus device=GPU-cb5b7ad4-267c-2cca-57e4-291d0415c2a8 \
  -e WHISPER_MODEL="${WHISPER_MODEL:-large-v3-turbo}" \
  -v jarvis-stt-models:/models \
  -p 192.168.0.24:8010:8000 jarvis-stt-gpu
echo "started; first start downloads the model (~1.6 GB). Watch: docker logs -f jarvis-stt"
