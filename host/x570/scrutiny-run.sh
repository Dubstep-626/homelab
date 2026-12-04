#!/bin/bash
# Scrutiny collector on vult -> NAS hub. Runs at every boot (restart unless-stopped + RUN_STARTUP).
docker rm -f scrutiny-collector 2>/dev/null
docker run -d --name scrutiny-collector --restart unless-stopped \
  --cap-add SYS_RAWIO --cap-add SYS_ADMIN --security-opt label=disable \
  --device /dev/sda --device /dev/sdb --device /dev/sdc \
  --device /dev/nvme0 --device /dev/nvme1 \
  -e COLLECTOR_API_ENDPOINT=http://192.168.0.172:8082 \
  -e COLLECTOR_HOST_ID=vult -e COLLECTOR_RUN_STARTUP=true \
  ghcr.io/analogj/scrutiny:master-collector
