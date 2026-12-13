#!/bin/bash
# Called over SSH by 03-update.cmd with both files extracted into a private
# directory in /run. The system service survives the SSH client disconnecting.
set -euo pipefail
umask 077
pin=$1
job=$(dirname "$0")
[[ $pin =~ ^[0-9a-f]{40}$ && $job == /run/tradingbot-update.* ]]
[[ -d /run/systemd/system ]] || { echo "Debian with systemd required."; exit 1; }
if [[ ! -x /usr/bin/python3 ]]; then
    export DEBIAN_FRONTEND=noninteractive
    apt-get update
    apt-get install -y --no-install-recommends python3
fi
echo "Update log: $job/update.log"
touch "$job/update.log"
systemd-run --quiet --collect --wait --unit=tradingbot-update \
    --working-directory=/opt/TradingBot \
    --property="StandardOutput=append:$job/update.log" --property=StandardError=inherit \
    /usr/bin/python3 -u "$job/update.py" --minimum "$pin" --branch fix/paper-panel-diagnostics &
pid=$!
tail -n +1 --pid="$pid" -f "$job/update.log"
rc=0
wait "$pid" || rc=$?
if [[ $rc == 0 ]]; then
    unlink "$job/update.py"
    unlink "$job/launch.sh"
    unlink "$job/update.log"
    rmdir "$job"
fi
exit "$rc"
