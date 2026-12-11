#!/bin/sh
# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: MIT
set -eu

EULA=$(printf '%s' "${ACCEPT_EULA:-}" | tr '[:upper:]' '[:lower:]')
case "$EULA" in
  y|yes|1) ;;
  *)
    echo "Set ACCEPT_EULA=Y to accept the NVIDIA CloudXR EULA:" >&2
    echo "  https://developer.download.nvidia.com/cloudxr/EULA/NVIDIA_CloudXR_GA_License_without_Data_Collection_25Feb2025.pdf" >&2
    exit 1 ;;
esac

# The Lua sample otherwise warns and continues with unencrypted signaling.
# An explicitly requested TLS setup must be complete and readable.
if [ -n "${CLOUDXR_CERT_PATH:-}${CLOUDXR_KEY_PATH:-}" ]; then
    if [ -z "${CLOUDXR_CERT_PATH:-}" ] || [ -z "${CLOUDXR_KEY_PATH:-}" ]; then
        echo "Set both CLOUDXR_CERT_PATH and CLOUDXR_KEY_PATH for TLS." >&2
        exit 1
    fi
    if [ ! -s "$CLOUDXR_CERT_PATH" ] || [ ! -r "$CLOUDXR_CERT_PATH" ] \
        || [ ! -s "$CLOUDXR_KEY_PATH" ] || [ ! -r "$CLOUDXR_KEY_PATH" ]; then
        echo "CloudXR TLS certificate/key must be nonempty and readable by uid $(id -u)." >&2
        exit 1
    fi
fi

if [ "$#" -eq 0 ]; then
    set -- stdbuf -oL -eL ./lovr examples/cloudxr --headless
elif [ "${1#-}" != "$1" ]; then
    # docker run IMAGE --device-profile=auto-webrtc keeps the default app.
    set -- stdbuf -oL -eL ./lovr examples/cloudxr --headless "$@"
fi

# Device profile (native vs WebRTC) via env, so the default CMD (incl. --headless)
# stays intact. e.g. NV_DEVICE_PROFILE=auto-webrtc or auto-native. The sample reads
# --device-profile only from argv, so append it; a later flag wins over any in CMD.
case " $* " in
    *" ./lovr "*)
        if [ -n "${NV_DEVICE_PROFILE:-}" ]; then
            set -- "$@" "--device-profile=${NV_DEVICE_PROFILE}"
        fi
        mkdir -p "$NV_CXR_RUNTIME_DIR"
        if [ ! -w "$NV_CXR_RUNTIME_DIR" ]; then
            echo "CloudXR runtime directory is not writable: $NV_CXR_RUNTIME_DIR" >&2
            exit 1
        fi
        ;;
esac

exec "$@"
