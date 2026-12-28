#!/usr/bin/env bash
set -euo pipefail

OPTIONS_FILE="/data/options.json"
OPT_ARGS=()

if [ -f "${OPTIONS_FILE}" ]; then
    OPT_ARGS=(--options "${OPTIONS_FILE}")
    EBUSD_EXTERNAL="${EBUSD_EXTERNAL:-$(jq -r '.ebusd_external // false' "${OPTIONS_FILE}")}"
    EBUS_DEVICE="${EBUS_DEVICE:-$(jq -r '.ebus_device // ""' "${OPTIONS_FILE}")}"
    EBUS_USB_DEVICE="${EBUS_USB_DEVICE:-$(jq -r '.ebus_usb_device // ""' "${OPTIONS_FILE}")}"
    EBUS_USB_PROTOCOL="${EBUS_USB_PROTOCOL:-$(jq -r '.ebus_usb_protocol // "enhanced"' "${OPTIONS_FILE}")}"
    EBUSD_ADDRESS="${EBUSD_ADDRESS:-$(jq -r '.ebusd_address // "31"' "${OPTIONS_FILE}")}"
    LOG_LEVEL="${LOG_LEVEL:-$(jq -r '.log_level // "INFO"' "${OPTIONS_FILE}")}"
    REPORT_RAW_READS="${REPORT_RAW_READS:-$(jq -r '.report_raw_reads // false' "${OPTIONS_FILE}")}"
    EXPERIMENTAL_READS="${EXPERIMENTAL_READS:-$(jq -r '.experimental_reads // false' "${OPTIONS_FILE}")}"
    BOILER_WRITES_ENABLED="${BOILER_WRITES_ENABLED:-$(jq -r '.boiler_writes_enabled // false' "${OPTIONS_FILE}")}"
    DEFINITIONS_PREVIEW="${DEFINITIONS_PREVIEW:-$(jq -r '.definitions_preview // false' "${OPTIONS_FILE}")}"
    SCAN_ADDRESSES="${SCAN_ADDRESSES-$(jq -r 'if has("scan_addresses") then (.scan_addresses // "") else "08" end' "${OPTIONS_FILE}")}"
else
    EBUSD_EXTERNAL="${EBUSD_EXTERNAL:-false}"
    EBUS_DEVICE="${EBUS_DEVICE:-}"
    EBUS_USB_DEVICE="${EBUS_USB_DEVICE:-}"
    EBUS_USB_PROTOCOL="${EBUS_USB_PROTOCOL:-enhanced}"
    EBUSD_ADDRESS="${EBUSD_ADDRESS:-31}"
    LOG_LEVEL="${LOG_LEVEL:-INFO}"
    REPORT_RAW_READS="${REPORT_RAW_READS:-false}"
    EXPERIMENTAL_READS="${EXPERIMENTAL_READS:-false}"
    BOILER_WRITES_ENABLED="${BOILER_WRITES_ENABLED:-false}"
    DEFINITIONS_PREVIEW="${DEFINITIONS_PREVIEW:-false}"
    SCAN_ADDRESSES="${SCAN_ADDRESSES-08}"
fi
# the bridge reads the option from options.json; exported for a start without it, and the version for its report
export EXPERIMENTAL_READS BOILER_WRITES_ENABLED
export WEISHAUPT_ADDON_VERSION="${WEISHAUPT_ADDON_VERSION:-${BUILD_VERSION:-}}"
METADATA_FILE="${WEISHAUPT_METADATA_PATH:-/etc/weishaupt/metadata.json}"
EBUSD_CONFIG_PATH="/etc/weishaupt/config"
PREVIEW_DIR="${PREVIEW_DIR:-/etc/weishaupt/preview}"
DEFINITIONS_SET="stable"

# Whether the version $2 is newer than $1 (`X.Y.Z` or a pre-release `X.Y.Z-rc.N`, which comes before its release:
# 4.0.0-rc.1 < 4.0.0-rc.2 < 4.0.0 < 4.0.1-rc.1). Not `sort -V`, which puts 4.0.0-rc.1 after 4.0.0.
preview_is_newer() {
    python3 - "$1" "$2" <<'PY'
import re, sys
def key(text):
    m = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(?:-rc\.(\d+))?", text.strip())
    return None if m is None else tuple(int(x) for x in m.groups()[:3]) + ((0, int(m[4])) if m[4] else (1, 0))
stable, preview = key(sys.argv[1]), key(sys.argv[2])
sys.exit(0 if stable and preview and preview > stable else 1)
PY
}

# The definitions set the bundled ebusd and the bridge run: the stable one, or with the option definitions_preview
# the pre-release bundled in PREVIEW_DIR (its CSV files and its metadata), when there is one newer than the stable
# set. Sets EBUSD_CONFIG_PATH, METADATA_FILE and DEFINITIONS_SET, and says which set is loaded with its version.
# With ebusd_external the option does nothing: the add-on cannot change that ebusd's definitions, and the bridge
# does not compare them with its metadata.
choose_definitions() {
    local stable preview=""
    stable="$(jq -r '.definitions.version // "?"' "${METADATA_FILE}" 2>/dev/null || echo "?")"
    if [ "${DEFINITIONS_PREVIEW}" = "true" ]; then
        if [ -f "${PREVIEW_DIR}/metadata.json" ] && [ -d "${PREVIEW_DIR}/config" ]; then
            preview="$(jq -r '.definitions.version // ""' "${PREVIEW_DIR}/metadata.json" 2>/dev/null || echo "")"
        fi
        if [ "${EBUSD_EXTERNAL}" = "true" ]; then
            echo "definitions_preview: no effect with ebusd_external (the add-on cannot change that ebusd's definitions); running the stable definitions."
        elif [ -z "${preview}" ]; then
            echo "definitions_preview: this build of the add-on bundles no pre-release of the definitions; running the stable definitions."
        elif ! preview_is_newer "${stable}" "${preview}"; then
            echo "definitions_preview: the bundled pre-release ${preview} is not newer than the stable ${stable}; running the stable definitions."
        else
            EBUSD_CONFIG_PATH="${PREVIEW_DIR}/config"
            METADATA_FILE="${PREVIEW_DIR}/metadata.json"
            DEFINITIONS_SET="preview"
            echo "Definitions: ${preview}, a pre-release (option definitions_preview; the stable ${stable} is not loaded)."
            return 0
        fi
    fi
    echo "Definitions: ${stable} (stable)."
}
choose_definitions
# the bridge reads the metadata of the set chosen, and says which set it is (bridge/info, installation report)
export WEISHAUPT_METADATA_PATH="${METADATA_FILE}"
export WEISHAUPT_DEFINITIONS_SET="${DEFINITIONS_SET}"

# The ebusd access levels the bundled ebusd is granted (--accesslevel, `;`-separated). From definitions 4.0.0 the
# write lines of the installer settings carry the level `install`, and every line of a hypothesis the level
# `NOT_YET_CONFIRMED`; ebusd hides a line with a level from a client not granted it (find, read, write, write -h).
# `install` always, so that the bridge's installer switch decides at run time; `NOT_YET_CONFIRMED` only with the
# option experimental_reads; `boiler`, the write lines of the settings of a boiler, only with the option
# boiler_writes_enabled. No effect on definitions without levels (3.9.0 and before).
ebusd_access_level() {
    local levels="install"
    if [ "${EXPERIMENTAL_READS}" = "true" ]; then
        levels="${levels};NOT_YET_CONFIRMED"
    fi
    if [ "${BOILER_WRITES_ENABLED}" = "true" ]; then
        levels="${levels};boiler"
    fi
    echo "${levels}"
}

# What the option experimental_reads does with the definitions at hand: how many hypotheses they carry.
experimental_reads_note() {
    [ "${EXPERIMENTAL_READS}" = "true" ] || return 0
    local count
    count="$(jq '[.messages[] | select(.status == "hypothesis")] | length' "${METADATA_FILE}" 2>/dev/null || echo "")"
    if [ "${EBUSD_EXTERNAL}" = "true" ]; then
        echo "experimental_reads: the add-on cannot grant the level NOT_YET_CONFIRMED to an external ebusd; start it with --accesslevel=\"install;NOT_YET_CONFIRMED\"."
    fi
    if [ "${count}" = "0" ]; then
        echo "experimental_reads: the bundled definitions carry no hypothesis (4.0.0 and later do): nothing to read."
    elif [ -n "${count}" ]; then
        echo "experimental_reads: on; the definitions carry ${count} hypotheses, read only, published as experimental."
    fi
}

HEALTH_FILE="/run/weishaupt2mqtt.health"
EBUSD_PID=""
BRIDGE_PID=""
# Stop whichever of ebusd and the bridge still runs, and wait for it: on `docker stop` (the Supervisor stopping or
# restarting the add-on) and when one of the two has died.
stop_children() {
    local pid
    for pid in "${BRIDGE_PID}" "${EBUSD_PID}"; do
        if [ -n "${pid}" ]; then
            kill "${pid}" 2>/dev/null || true
        fi
    done
    for pid in "${BRIDGE_PID}" "${EBUSD_PID}"; do
        if [ -n "${pid}" ]; then
            wait "${pid}" 2>/dev/null || true
        fi
    done
    BRIDGE_PID=""
    EBUSD_PID=""
}
trap stop_children EXIT
trap 'stop_children; exit 0' INT TERM

SERIAL_BY_ID="${SERIAL_BY_ID:-/dev/serial/by-id}"
USB_WAIT_SECONDS="${USB_WAIT_SECONDS:-60}"

# The serial device node the adapter options name, if any: ebus_device when set (its path after an enh:/ens:
# prefix, when that path is under /dev), else ebus_usb_device. Network adapters name none.
serial_device_path() {
    local device="${EBUS_DEVICE:-${EBUS_USB_DEVICE}}"
    device="${device#enh:}"
    device="${device#ens:}"
    if [[ "${device}" == /dev/* ]]; then
        printf '%s\n' "${device}"
    fi
}

# A USB adapter can appear some seconds after the add-on starts (after a boot, a replug). Wait for its node, at
# most USB_WAIT_SECONDS; then start ebusd anyway, which keeps trying to open it.
wait_for_serial_device() {
    local path="$1" waited=0
    if [ -e "${path}" ]; then
        return 0
    fi
    echo "Waiting for the USB adapter ${path} (up to ${USB_WAIT_SECONDS} s)..."
    while [ ! -e "${path}" ] && [ "${waited}" -lt "${USB_WAIT_SECONDS}" ]; do
        sleep 1 & wait $!
        waited=$((waited + 1))
    done
    if [ -e "${path}" ]; then
        echo "USB adapter ${path} present after ${waited} s."
    else
        echo "WARNING: USB adapter ${path} still missing after ${USB_WAIT_SECONDS} s; starting ebusd, which keeps trying to open it." >&2
    fi
}

# The stable name of a serial device: its link under /dev/serial/by-id when one points to it (a ttyUSB number can
# change from one boot to the next), else the path as given.
stable_serial_path() {
    local path="$1" link target
    if [[ "${path}" != "${SERIAL_BY_ID}"/* ]] && [ -d "${SERIAL_BY_ID}" ]; then
        target="$(readlink -f "${path}" 2>/dev/null || true)"
        for link in "${SERIAL_BY_ID}"/*; do
            if [ -n "${target}" ] && [ "$(readlink -f "${link}" 2>/dev/null || true)" = "${target}" ]; then
                printf '%s\n' "${link}"
                return 0
            fi
        done
    fi
    printf '%s\n' "${path}"
}

# The --device argument of ebusd, if any, on stdout; the choice on stderr.
# ebus_device is ebusd's own device string: a network adapter (ens:/enh:/tcp:<address>:<port>), or a serial one
# with its protocol (enh:/dev/serial/by-id/...). ebus_usb_device is a serial device picked in the add-on's options;
# ebus_usb_protocol says how ebusd talks to it: enhanced (enh:<path>, most current adapters) or standard (the bare
# path, ebusd's plain protocol). When both device options are set, ebus_device wins. When neither is, no --device
# is passed and ebusd looks for an adapter by mDNS.
ebusd_device_argument() {
    local path
    if [ -n "${EBUS_DEVICE}" ]; then
        if [ -n "${EBUS_USB_DEVICE}" ]; then
            echo "WARNING: ebus_device and ebus_usb_device are both set; using ebus_device (${EBUS_DEVICE})." >&2
        fi
        printf '%s\n' "--device=${EBUS_DEVICE}"
    elif [ -n "${EBUS_USB_DEVICE}" ]; then
        path="$(stable_serial_path "${EBUS_USB_DEVICE}")"
        if [ "${path}" != "${EBUS_USB_DEVICE}" ]; then
            echo "USB adapter ${EBUS_USB_DEVICE} is ${path}; using that stable name." >&2
        fi
        case "${EBUS_USB_PROTOCOL}" in
            standard)
                echo "Using the USB adapter ${path} with the standard protocol." >&2
                printf '%s\n' "--device=${path}"
                ;;
            *)
                echo "Using the USB adapter ${path} with the enhanced protocol (enh:)." >&2
                printf '%s\n' "--device=enh:${path}"
                ;;
        esac
    else
        echo "WARNING: no adapter set (ebus_device, ebus_usb_device): ebusd looks for one by mDNS, which needs multicast to reach the add-on." >&2
    fi
}

# One command on the internal ebusd's command port; prints its answer (up to the empty line that ends it).
ebusd_command() {
    local line answer=""
    { exec 3<>/dev/tcp/127.0.0.1/8888; } 2>/dev/null || return 1
    printf '%s\n' "$1" >&3
    while IFS= read -r -t 30 line <&3; do
        [ -z "${line}" ] && break
        answer+="${line}"$'\n'
    done
    exec 3<&- 3>&-
    printf '%s' "${answer}"
}

# Started with plain --scanconfig, ebusd asks the bus which participants exist (the broadcast inquiry) and then
# scans every slave it has seen, or whose master it has seen, for some minutes after the start. A boiler that
# nothing addresses (a lone WTC-OB at 08, whose automat only broadcasts its status from f1) is never seen, so no
# file is loaded for it. --scanconfig=08 would scan 08 but replace the broadcast inquiry, and lose the devices
# found only by it (room units, heating modules). So ebusd keeps the inquiry, and each address of scan_addresses
# that has no file yet is scanned once by hand: the answer makes the address seen, and ebusd's own scan, still
# running then, loads its file. A scan is a read of the identification; nothing is written.
scan_missing_addresses() {
    local address info line answer try
    for address in ${SCAN_ADDRESSES//,/ }; do
        address="$(printf '%s' "${address}" | tr 'A-F' 'a-f')"
        if ! [[ "${address}" =~ ^[0-9a-f]{2}$ ]]; then
            echo "WARNING: scan_addresses: '${address}' is not a two-digit hex address, skipped" >&2
            continue
        fi
        for try in 1 2 3 4 5 6; do
            info="$(ebusd_command info || true)"
            line="$(printf '%s\n' "${info}" | grep "^address ${address}:" || true)"
            if [[ "${line}" == *'loaded "'* ]]; then
                echo "Address ${address}: definitions loaded, no scan needed."
                break
            fi
            answer="$(ebusd_command "scan ${address}" || true)"
            answer="${answer%%$'\n'*}"
            if [[ -n "${answer}" && "${answer}" != ERR* ]]; then
                echo "Address ${address}: no definitions loaded yet, scanned: ${answer}"
                break
            fi
            # Only a missing bus signal is worth waiting for; any other error means nothing answers there.
            if [[ -n "${answer}" && "${answer}" != *"no signal"* ]] || [ "${try}" = 6 ]; then
                echo "Address ${address}: no answer to the scan (${answer:-ebusd did not reply}), nothing loaded there."
                break
            fi
            sleep 10 & wait $!
        done
    done
}

if [ -n "${SUPERVISOR_TOKEN:-}" ]; then
    echo "Supervisor token detected, checking for MQTT service..."
    MQTT_SERVICE_JSON=$(curl -sSL -H "Authorization: Bearer ${SUPERVISOR_TOKEN}" http://supervisor/services/mqtt 2>/dev/null || true)
    if [ "$(echo "${MQTT_SERVICE_JSON}" | jq -r '.result // empty' 2>/dev/null)" = "ok" ]; then
        echo "Supervisor MQTT service available."
    fi
fi

rm -f "${HEALTH_FILE}"
if [ "${EBUSD_EXTERNAL}" != "true" ]; then
    DEVICE_ARGS=()
    serial_path="$(serial_device_path)"
    if [ -n "${serial_path}" ]; then
        wait_for_serial_device "${serial_path}"
    fi
    device_argument="$(ebusd_device_argument)"
    if [ -n "${device_argument}" ]; then
        DEVICE_ARGS=("${device_argument}")
    fi
    # The installation report's reads without a definition go out as `hex`, which ebusd answers only with
    # --enablehex. Off by default: the port is bound to loopback, and the bridge sends only the reads of its fixed
    # list (report_core.py), but any other local client could then send raw telegrams too.
    EBUSD_EXTRA=()
    if [ "${REPORT_RAW_READS}" = "true" ]; then
        EBUSD_EXTRA+=(--enablehex)
    fi
    # --accesslevel: see ebusd_access_level.
    # Start internal ebusd bound to loopback only, with native ebusd MQTT disabled. Without a device, ebusd tries
    # mDNS three times (about 15 s) and exits when it finds no adapter: start it again every minute rather than
    # stop the add-on, so that an empty configuration leaves the add-on waiting, not restarting.
    while true; do
        /usr/bin/ebusd \
            --foreground \
            ${DEVICE_ARGS[@]+"${DEVICE_ARGS[@]}"} \
            --address="${EBUSD_ADDRESS}" \
            --scanconfig \
            --configpath="${EBUSD_CONFIG_PATH}" \
            --accesslevel="$(ebusd_access_level)" \
            --localhost \
            --port=8888 \
            --loglevel=notice \
            ${EBUSD_EXTRA[@]+"${EBUSD_EXTRA[@]}"} &
        EBUSD_PID=$!

        echo "Waiting for internal ebusd on 127.0.0.1:8888..."
        for _ in $(seq 1 30); do
            if nc -z 127.0.0.1 8888 2>/dev/null; then
                break
            fi
            if ! kill -0 "${EBUSD_PID}" 2>/dev/null; then
                break
            fi
            sleep 1
        done
        if kill -0 "${EBUSD_PID}" 2>/dev/null; then
            break
        fi
        wait "${EBUSD_PID}" && status=0 || status=$?
        EBUSD_PID=""
        if [ ${#DEVICE_ARGS[@]} -gt 0 ]; then
            echo "ERROR: internal ebusd exited unexpectedly (status ${status})" >&2
            exit 1
        fi
        echo "No eBUS adapter found by mDNS; trying again in 60 s. Set ebus_device or ebus_usb_device to name one." >&2
        sleep 60 & wait $!
    done
    # Give ebusd time to complete initial broadcast scan of all slave devices
    sleep 25 & wait $!
    if [ -n "${SCAN_ADDRESSES// /}" ]; then
        scan_missing_addresses
    fi
    if ! kill -0 "${EBUSD_PID}" 2>/dev/null; then
        wait "${EBUSD_PID}" && status=0 || status=$?
        echo "ERROR: internal ebusd exited (status ${status}) before the bridge started" >&2
        exit 1
    fi
    echo internal > "${HEALTH_FILE}"
else
    echo external > "${HEALTH_FILE}"
fi

experimental_reads_note
python3 -m weishaupt2mqtt --log-level "${LOG_LEVEL}" ${OPT_ARGS[@]+"${OPT_ARGS[@]}"} &
BRIDGE_PID=$!

# Neither ebusd nor the bridge ends by itself. When one does, stop the other and leave with an error: the
# Supervisor's watchdog then restarts the add-on, ebusd and bridge together.
WATCHED=("${BRIDGE_PID}")
if [ -n "${EBUSD_PID}" ]; then
    WATCHED+=("${EBUSD_PID}")
fi
ended=""
wait -n -p ended "${WATCHED[@]}" && status=0 || status=$?
if [ "${ended}" = "${EBUSD_PID}" ]; then
    EBUSD_PID=""
    echo "ERROR: internal ebusd exited (status ${status}); stopping the add-on" >&2
else
    BRIDGE_PID=""
    echo "ERROR: the bridge exited (status ${status}); stopping the add-on" >&2
fi
stop_children
exit 1
