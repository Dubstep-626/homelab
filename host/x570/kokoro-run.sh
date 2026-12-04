#!/bin/sh
# Kokoro TTS on vult, pinned to the RTX 4070 Super (its PyTorch has no sm_120, so it can't use the 5060 Ti).
docker rm -f kokoro 2>/dev/null
docker run -d --name kokoro --restart unless-stopped \
  --gpus device=GPU-cb5b7ad4-267c-2cca-57e4-291d0415c2a8 \
  -p 192.168.0.24:8880:8880 ghcr.io/remsky/kokoro-fastapi-gpu:latest
