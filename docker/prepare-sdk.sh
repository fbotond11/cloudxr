#!/bin/sh
# SPDX-License-Identifier: MIT
set -eu

archive_name=${CXR_SDK_ARCHIVE:?CXR_SDK_ARCHIVE is required}
version=${CXR_SDK_VERSION:?CXR_SDK_VERSION is required}
case "$archive_name" in
    CloudXR-*-Linux*-sdk.tar.gz) ;;
    *) echo "Expected a Linux CloudXR SDK tar.gz filename, got: $archive_name" >&2; exit 1 ;;
esac

archive="/context/build/cloudxr/$archive_name"
if [ ! -f "$archive" ]; then
    archive="/tmp/$archive_name"
    echo "Downloading CloudXR Linux SDK $version from NVIDIA NGC..."
    curl --fail --location --retry 3 --connect-timeout 30 \
        "https://api.ngc.nvidia.com/v2/resources/org/nvidia/cloudxr-runtime/$version/files?redirect=true&path=$archive_name" \
        --output "$archive"
else
    echo "Using local Linux SDK: $archive_name"
fi

if [ -n "${CXR_SDK_SHA256:-}" ]; then
    printf '%s  %s\n' "$CXR_SDK_SHA256" "$archive" | sha256sum --check --strict -
fi

mkdir -p /tmp/cloudxr-sdk /sdk
tar --extract --gzip --file "$archive" --directory /tmp/cloudxr-sdk --no-same-owner
# Accept both flat SDK archives and archives wrapped in a top-level directory.
find /tmp/cloudxr-sdk -type f -path '*/include/cxrServiceAPI.h' > /tmp/sdk-headers
if [ "$(wc -l < /tmp/sdk-headers)" -ne 1 ]; then
    echo "Expected exactly one include/cxrServiceAPI.h in the Linux SDK." >&2
    exit 1
fi
header=$(cat /tmp/sdk-headers)
sdk_root=$(dirname "$(dirname "$header")")
for required in libcloudxr.so libopenxr_cloudxr.so openxr_cloudxr.json; do
    if [ ! -f "$sdk_root/$required" ]; then
        echo "Missing CloudXR SDK runtime file: $required" >&2
        exit 1
    fi
done
cp -a "$sdk_root/." /sdk/
