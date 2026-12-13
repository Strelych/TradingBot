#!/bin/sh
# Use stdin/stdout only for the archive. Keep Compose messages off stdout.
set -eu
cd "$(dirname "$0")"
case "${1:-}" in
  export)
    running=$(docker compose ps --status running -q bot)
    if [ -n "$running" ]; then
      docker compose stop bot >&2
      trap 'docker compose start bot >&2' EXIT
    fi
    docker compose run --rm --no-deps -T bot tar -C /app/data -czf - .
    ;;
  import)
    docker compose build bot >&2
    docker compose run --rm --no-deps -T bot sh -ec '
      cd /app/data
      if [ -n "$(ls -A)" ]; then
        echo "Destination volume is not empty. Refusing to overwrite." >&2
        exit 1
      fi
      tar --no-same-owner -xzf -
    '
    docker compose up -d --wait bot >&2
    ;;
  *)
    echo "Usage: ./transfer.sh export > account.tar.gz  OR  ./transfer.sh import < account.tar.gz" >&2
    exit 2
    ;;
esac
