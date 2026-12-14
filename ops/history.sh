#!/bin/sh
# Run from the deployed checkout. Never give the research worker the account volume.
set -eu
name=tradingbot-history-v15
cid=$(docker compose ps -q bot)
img=$(docker inspect "$cid" --format '{{.Image}}')
data=$(docker volume inspect tradingbot_bot-data --format '{{.Mountpoint}}')
case "${1:-}" in
    --cached)
        set -- --network none -e HISTORY_CACHED_ONLY=1
        ;;
    "")
        test -f "$data/bybit/research/live.json"
        set -- --mount "type=bind,src=$data/bybit/research,dst=/live,readonly"
        ;;
    *) echo "Usage: sh ops/history.sh [--cached]" >&2; exit 2 ;;
esac
if docker inspect "$name" >/dev/null 2>&1; then
    echo "Worker already exists. Inspect it before replacing it." >&2
    exit 1
fi
install -d -o 10001 -g 10001 -m 750 /opt/tradingbot-history-v15
docker run -d --name "$name" --restart on-failure:5 --read-only --no-healthcheck \
    --cap-drop ALL --security-opt no-new-privileges --pids-limit 120 --cpus=2 \
    --cpu-shares=128 --memory=2g --memory-swap=2g --log-opt max-size=5m --log-opt max-file=2 \
    --tmpfs /tmp:rw,mode=1777,size=768m \
    "$@" \
    --mount type=bind,src=/opt/tradingbot-history-v15,dst=/history \
    "$img" python history_worker.py
