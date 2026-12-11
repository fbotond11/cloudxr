#!/bin/sh
# SPDX-License-Identifier: MIT
# Interactive start of the Docker CloudXR variant with per-run options, like measure.bat on Windows:
#
#   sh native/linux/docker-measure.sh --port 18082 \
#     --device-profile docker/measurements/profiles/client-headset.json \
#     --profile docker/measurements/profiles/lab-wifi.json
#
# Then it asks for the model by number (or pass --model FILE). Ctrl+C stops the run.
# Every option of native/linux/run_measurements.py is accepted; --bind defaults to 0.0.0.0
# (every host address, so a new host IP needs no change). Profile paths are relative to the
# repository root; the repository's
# docker/measurements/profiles directory is mounted, so edited profiles need no rebuild.
# Uses the image built by native/linux/compose.yaml (cloudxr-lovr-hsnxr:6.2.3).
set -eu

REPO=$(cd "$(dirname "$0")/../.." && pwd)
IMAGE=${CLOUDXR_IMAGE:-cloudxr-lovr-hsnxr:6.2.3}
NAME=cloudxr-hsnxr-run
TLS_DIR=${CLOUDXR_TLS_DIR:-$HOME/.config/cloudxr-lovr-sample/tls}
OUTPUT=${CLOUDXR_MEASUREMENTS_DIR:-$REPO/measurements/linux-docker}

case " $* " in
    *" --bind "*|*" --bind="*) ;;
    *) set -- --bind "${CLOUDXR_BIND:-0.0.0.0}" "$@" ;;
esac

if [ "$(docker inspect -f '{{.State.Running}}' cloudxr-hsnxr 2>/dev/null || true)" = true ]; then
    echo "The compose container cloudxr-hsnxr is running and holds the ports; stop it first:" >&2
    echo "  docker stop cloudxr-hsnxr" >&2
    exit 1
fi
[ -f "$TLS_DIR/server.pem" ] && [ -f "$TLS_DIR/server-key.pem" ] || { echo "Missing $TLS_DIR/server.pem or server-key.pem" >&2; exit 1; }
mkdir -p "$OUTPUT" "$REPO/build/measurements-linux"
docker rm -f "$NAME" >/dev/null 2>&1 || true

TTY=-i
[ -t 0 ] && [ -t 1 ] && TTY=-it

exec docker run $TTY --rm --name "$NAME" --hostname "$(hostname)" \
    --gpus all --network host --init --shm-size 1g --stop-timeout 40 \
    -e VK_ICD_FILENAMES=/etc/vulkan/icd.d/nvidia_icd.json \
    -e CLOUDXR_CERT_PATH=/etc/cloudxr/server.pem -e CLOUDXR_KEY_PATH=/etc/cloudxr/server-key.pem \
    -v "$OUTPUT:/app/measurements/linux-docker" \
    -v "$REPO/build/measurements-linux:/app/build/measurements-linux" \
    -v "$REPO/docker/measurements/profiles:/app/docker/measurements/profiles:ro" \
    -v "$TLS_DIR/server.pem:/etc/cloudxr/server.pem:ro" \
    -v "$TLS_DIR/server-key.pem:/etc/cloudxr/server-key.pem:ro" \
    -v "$REPO/native/linux/nvidia-headless-icd.json:/etc/vulkan/icd.d/nvidia_icd.json:ro" \
    "$IMAGE" "$@"
