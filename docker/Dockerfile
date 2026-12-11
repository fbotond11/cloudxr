# syntax=docker/dockerfile:1
# SPDX-FileCopyrightText: Copyright (c) 2025-2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: MIT
# Build from the repository root. No host-side build.sh/build.bat is required.
# Default target: runtime. Browser client: --target web.

ARG CXR_SDK_VERSION=6.2.0
ARG CXR_SDK_ARCHIVE=CloudXR-${CXR_SDK_VERSION}-Linux-sdk.tar.gz
ARG LOVR_COMMIT=eb04263fce90170e3f27ae451cba6b9158aa2c67
ARG CXR_JS_VERSION=6.2.0
ARG CXR_JS_SAMPLES_COMMIT=29941936e90234a06847ba1c209d70f60b6b59bd

# .dockerignore includes only source/assets and optional cached Linux/JS inputs.
# The context mount also works in a clean checkout with no build/ directory.
FROM scratch AS local-inputs
COPY . /

FROM ubuntu:24.04 AS build-tools
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential cmake git ninja-build pkg-config ca-certificates curl python3 \
        libvulkan-dev libgl1-mesa-dev libegl1-mesa-dev libcurl4-openssl-dev \
        libx11-dev libx11-xcb-dev libxcb1-dev libxcb-glx0-dev libxext-dev \
        libxrandr-dev libxinerama-dev libxcursor-dev libxi-dev libxrender-dev \
        libxfixes-dev libxxf86vm-dev \
    && rm -rf /var/lib/apt/lists/*

FROM build-tools AS sdk
ARG TARGETARCH
ARG CXR_SDK_VERSION
ARG CXR_SDK_ARCHIVE
ARG CXR_SDK_SHA256=""
COPY docker/prepare-sdk.sh /prepare-sdk.sh
RUN sed -i 's/\r$//' /prepare-sdk.sh \
    && test "${TARGETARCH}" = amd64
RUN --mount=type=bind,from=local-inputs,target=/context \
    sh /prepare-sdk.sh

FROM build-tools AS builder
ARG LOVR_COMMIT
ARG BUILD_JOBS=4
WORKDIR /work
RUN git init src \
    && git -C src remote add origin https://github.com/bjornbytes/lovr.git \
    && git -C src fetch --depth 1 origin "${LOVR_COMMIT}" \
    && git -C src checkout --detach FETCH_HEAD \
    # Steam Audio, Luau and Tracy are disabled; do not fetch their dependency trees.
    && git -C src submodule update --init --recursive --depth 1 \
        deps/glfw deps/glslang deps/joltc deps/lua deps/luajit deps/msdfgen \
        deps/openxr deps/vulkan-headers plugins/lua-enet plugins/lovr-http
COPY --from=sdk /sdk/ /sdk/
COPY plugins/nvidia/CMakeLists.txt /work/plugins/nvidia/CMakeLists.txt
COPY plugins/nvidia/src/ /work/plugins/nvidia/src/
RUN ln -s /work/plugins/nvidia src/plugins/nvidia \
    && cmake -B build -S src -G Ninja \
        -DCMAKE_BUILD_TYPE=Release \
        -DCMAKE_ENABLE_EXPORTS=ON \
        -DLOVR_BUILD_WITH_SYMBOLS=ON \
        -DLOVR_USE_STEAM_AUDIO=OFF \
        -DCLOUDXR_INCLUDE_PATH=/sdk/include \
        -DCLOUDXR_LIB_PATH=/sdk \
    && cmake --build build --parallel "${BUILD_JOBS}" \
    && test -x build/bin/lovr \
    && test -f build/bin/nvidia.so \
    && test -f build/bin/libcloudxr.so \
    && test -f build/bin/libopenxr_cloudxr.so \
    && test -f build/bin/openxr_cloudxr.json

# Separate static web image; Node and npm are used only during the build.
FROM node:24-bookworm-slim AS web-build
ARG CXR_JS_VERSION
ARG CXR_JS_SAMPLES_COMMIT
ARG CXR_JS_SOURCE=auto
ARG CXR_MEASUREMENTS=0
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates curl git \
    && rm -rf /var/lib/apt/lists/*
COPY docker/build-web.sh /build-web.sh
RUN sed -i 's/\r$//' /build-web.sh
RUN --mount=type=bind,from=local-inputs,target=/context \
    sh /build-web.sh

FROM nginx:stable-alpine AS web
COPY docker/data/nginx-http.conf /etc/nginx/conf.d/default.conf
COPY --from=web-build /web-dist/ /usr/share/nginx/html/
COPY --from=web-build /work/cloudxr-web/cloudxr-js-samples/react/LICENSE /usr/share/nginx/html/licenses/cloudxr-js-samples-LICENSE.txt
EXPOSE 8080/tcp 8443/tcp
HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
    CMD wget -q -O /dev/null http://127.0.0.1:8080/healthz || exit 1

# Optional measured browser client. Existing web/runtime targets keep their defaults.
FROM web AS web-measured
RUN test -f /usr/share/nginx/html/measurement-build.json
COPY docker/measurements/nginx.conf.template /etc/nginx/templates/default.conf.template
COPY docker/measurements/nginx-api.conf /etc/nginx/measurement-api.conf
COPY docker/measurements/15-measurements-api.sh /docker-entrypoint.d/15-measurements-api.sh
RUN sed -i 's/\r$//' /docker-entrypoint.d/15-measurements-api.sh \
    && chmod 0755 /docker-entrypoint.d/15-measurements-api.sh
ENV MEASUREMENTS_LISTEN=127.0.0.1:18082 \
    MEASUREMENTS_COLLECTOR=127.0.0.1:18081
HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
    CMD wget -q -O /dev/null http://127.0.0.1:18082/healthz || exit 1

FROM ubuntu:24.04 AS runtime
ENV DEBIAN_FRONTEND=noninteractive \
    NVIDIA_VISIBLE_DEVICES=all \
    NVIDIA_DRIVER_CAPABILITIES=compute,graphics,video,utility \
    XR_RUNTIME_JSON=/app/openxr_cloudxr.json \
    NV_CXR_FILE_LOGGING=false \
    NV_CXR_RUNTIME_DIR=/run/cloudxr \
    XDG_RUNTIME_DIR=/run/cloudxr \
    XRT_NO_STDIN=true \
    HOME=/home/cloudxr \
    LD_LIBRARY_PATH=/app \
    VK_DRIVER_FILES=/etc/vulkan/icd.d/nvidia_icd.json

RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates coreutils tini \
        libatomic1 libbsd0 libegl1 libgl1 libglx0 libvulkan1 libcurl4 \
        libx11-6 libx11-xcb1 libxcb1 libxcb-glx0 libxext6 libxrandr2 \
        libxinerama1 libxcursor1 libxi6 libxrender1 libxfixes3 libxxf86vm1 \
        libasound2t64 libpulse0 \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 cloudxr \
    && useradd --uid 10001 --gid cloudxr --create-home --home-dir /home/cloudxr cloudxr \
    && install -d -m 0700 -o cloudxr -g cloudxr /run/cloudxr \
    && mkdir -p /etc/vulkan/icd.d /usr/share/glvnd/egl_vendor.d
COPY docker/data/10_nvidia.json /usr/share/glvnd/egl_vendor.d/
COPY docker/data/nvidia_icd.json /etc/vulkan/icd.d/

WORKDIR /app
COPY LICENSE /usr/share/doc/cloudxr-lovr/LICENSE
COPY --from=builder /work/src/LICENSE /usr/share/doc/cloudxr-lovr/LOVR-LICENSE
COPY --from=builder /work/build/bin/ ./
# Copy current local scene and models, including uncommitted assets.
COPY plugins/nvidia/examples/cloudxr/ ./examples/cloudxr/
COPY docker/entrypoint.sh /entrypoint.sh
RUN sed -i 's/\r$//' /entrypoint.sh && chmod 0755 /entrypoint.sh

# Driver libraries are injected by the host's NVIDIA Container Toolkit.
# EXPOSE is metadata; Compose uses host networking for direct media connectivity.
EXPOSE 48010/tcp 49100/tcp 47998/udp 47999/udp 48000/udp 48002/udp 48005/udp 48008/udp 48012/udp
USER cloudxr
ENTRYPOINT ["/usr/bin/tini", "--", "/entrypoint.sh"]
CMD ["stdbuf", "-oL", "-eL", "./lovr", "examples/cloudxr", "--headless"]
