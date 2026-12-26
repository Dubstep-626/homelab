#!/bin/sh
# bge-reranker-v2-m3 (fp16) on vult, pinned to the RTX 4070 Super next to Kokoro and Whisper (~1.2 GB VRAM).
# jarvis-rag on the M920q sends it its top 10 search hits (RERANK_URL) and keeps the best 5; when this is
# down, slow, or vult is off/in Windows, jarvis-rag returns its old ranking. Builds straight from GitHub
# (the M920q pushes on every commit), so commit there first after changing jarvis-rerank/.
set -e
docker build -t jarvis-rerank-gpu -f Dockerfile.gpu "https://github.com/Dubstep-626/homelab.git#main:jarvis-rerank"
docker rm -f jarvis-rerank 2>/dev/null || true
docker run -d --name jarvis-rerank --restart unless-stopped \
  --gpus device=GPU-cb5b7ad4-267c-2cca-57e4-291d0415c2a8 \
  -v jarvis-rerank-models:/models \
  -p 192.168.0.24:8011:8000 jarvis-rerank-gpu
echo "started; first start downloads the model (~2.3 GB). Watch: docker logs -f jarvis-rerank"
