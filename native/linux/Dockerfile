FROM ubuntu:22.04

ENV NVIDIA_DRIVER_CAPABILITIES=compute,graphics,video,utility \
    VK_DRIVER_FILES=/etc/vulkan/icd.d/nvidia_icd.json \
    HOME=/home/cloudxr

RUN apt-get update && apt-get install -y --no-install-recommends \
        python3 libatomic1 libbsd0 libegl1 libgl1 libvulkan1 libcurl4 \
        libx11-xcb1 libxcb-glx0 libxext6 libxrandr2 libxinerama1 \
        libxcursor1 libxi6 libxrender1 libxfixes3 libxxf86vm1 libasound2 libpulse0 libopus0 \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 1000 cloudxr \
    && useradd --uid 1000 --gid 1000 --create-home cloudxr \
    && install -d -m 0750 -o cloudxr -g cloudxr /app/build/measurements-linux /app/measurements/linux-docker \
    && mkdir -p /etc/vulkan/icd.d /etc/cloudxr

WORKDIR /app
COPY LICENSE measure.sh ./
COPY native/measurement_common.py native/measurement_common.py
COPY native/linux/run_measurements.py native/linux/server-docker.json native/linux/
COPY docker/measurements/ docker/measurements/
COPY plugins/nvidia/examples/cloudxr/ plugins/nvidia/examples/cloudxr/
COPY build/CMakeCache.txt build/CMakeCache.txt
COPY build/bin/ build/bin/
COPY build/measurements-linux/web/ web/

USER cloudxr
ENTRYPOINT ["/bin/sh", "-c", "umask 027; exec /bin/sh /app/measure.sh --web-root /app/web --output /app/measurements/linux-docker --server-profile /app/native/linux/server-docker.json \"$@\"", "cloudxr"]
