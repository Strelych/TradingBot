#!/bin/sh
set -eu
cd "$(dirname "$0")"
docker compose exec -T bot sh -ec 'cat "/app/data/$BOT_FEED/.panel-password"'
