#!/usr/bin/env bash
# Docker HEALTHCHECK of the add-on. run.sh writes /run/weishaupt2mqtt.health once the bridge starts:
# - no file yet: still starting (ebusd's first scan, the scan of scan_addresses), healthy;
# - "external": ebusd runs elsewhere, the bridge reports it on bridge/state; healthy;
# - "internal": the bundled ebusd must answer `info` on its loopback command port within 10 s.
# A bus without signal is still healthy: ebusd answers, and a restart would not bring the signal back.
# When ebusd or the bridge exits, run.sh stops the add-on; this check is for an ebusd that hangs.
set -uo pipefail

mode="$(cat /run/weishaupt2mqtt.health 2>/dev/null || true)"
if [ "${mode}" != "internal" ]; then
    exit 0
fi
exec 3<>/dev/tcp/127.0.0.1/8888 || exit 1
printf 'info\n' >&3
while IFS= read -r -t 10 line <&3; do
    case "${line}" in
        version:*) exit 0 ;;
        "") break ;;
    esac
done
exit 1
