#!/bin/sh
# SPDX-License-Identifier: MIT
# One-at-a-time switcher for the CloudXR variants on hsnxr (single GPU, 15.5 GiB RAM):
#   native   - LÖVR/CloudXR directly on the host (measure.sh)          ports 18082/tcp 47998/udp
#   docker   - container from cloudxr-lovr-hsnxr:6.2.3                 ports 18082/tcp 47998/udp
#   linux    - minikube profile cxr-linux, same image in a pod         ports 28082/tcp 48998/udp
#   windows  - minikube profile kubevirt, Windows 11 VM (KubeVirt)     ports 38082/tcp 49998/udp
#
#   sh k8s/hsnxr/cxr.sh status
#   sh k8s/hsnxr/cxr.sh native|docker [--port N --profile F --device-profile F --model F]  # asks for the model
#   sh k8s/hsnxr/cxr.sh linux [--model F --profile F --device-profile F] [--reload-image]
#   sh k8s/hsnxr/cxr.sh docker-detached | windows [--no-gpu] | sync-vm | off
#   sh k8s/hsnxr/cxr.sh logs                    # follow the cxr-linux pod log
#   sh k8s/hsnxr/cxr.sh windows-gpu on|off      # attach/detach the GPU in the VM spec (VM stopped)
#   sh k8s/hsnxr/cxr.sh cert [IP ...]           # reissue the TLS cert for the host's current IPs
# Nothing depends on a fixed host IP: services bind to 0.0.0.0, the Windows DNAT matches every
# host address, and `cert` adds new addresses to the certificate (old ones are kept).
# Starting one variant stops the others. sudo (password) is asked for GPU and port changes;
# run GPU-switching commands over SSH, the switch restarts the desktop.
set -eu

HERE=$(cd "$(dirname "$0")" && pwd)
REPO=$(cd "$HERE/../.." && pwd)
IMAGE=cloudxr-lovr-hsnxr:6.2.3
DOCKER_CONTAINER=cloudxr-hsnxr
DOCKER_RUN=cloudxr-hsnxr-run
LINUX=cxr-linux
WIN=kubevirt
LINUX_DATA=$REPO/measurements/linux-minikube
TLS_DIR=$HOME/.config/cloudxr-lovr-sample/tls
GUEST_TLS='C:\cloudxr\tls'

say() { printf '\n== %s\n' "$*"; }
die() { echo "ERROR: $*" >&2; exit 1; }

# The host's client-facing IPv4 addresses (skips loopback, Docker/minikube bridges and veths).
# CXR_HOST_IP overrides the detection, e.g. CXR_HOST_IP="10.45.0.1" sh cxr.sh status
host_ips() {
    if [ -n "${CXR_HOST_IP:-}" ]; then echo "$CXR_HOST_IP" | tr ', ' '\n\n' | sed '/^$/d'; return; fi
    ip -4 -o addr show scope global |
        awk '$2 !~ /^(docker|br-|veth|virbr|cni|flannel|tailscale)/ { split($4, a, "/"); print a[1] }'
}

profile_exists() { [ -d "$HOME/.minikube/profiles/$1" ]; }
profile_running() { [ "$(minikube -p "$1" status --format '{{.Host}}' 2>/dev/null || true)" = Running ]; }
docker_running() { [ "$(docker inspect -f '{{.State.Running}}' "$DOCKER_CONTAINER" 2>/dev/null || true)" = true ]; }
docker_run_active() { docker inspect "$DOCKER_RUN" >/dev/null 2>&1; }
gpu_mode() { sh "$HERE/gpu-mode.sh" status | sed -n 's/^GPU mode: //p'; }
kl() { kubectl --context "$LINUX" -n cloudxr "$@"; }
kw() { kubectl --context "$WIN" "$@"; }
vmi_exists() { kw -n winvm get vmi win11 >/dev/null 2>&1; }

set_gpu() {  # nvidia | vfio
    [ "$(gpu_mode)" = "$1" ] && return 0
    # The switch stops gdm, which kills every desktop terminal together with this script.
    if [ -z "${SSH_CONNECTION:-}" ] && [ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ]; then
        die "the GPU switch restarts the desktop; run this over SSH or on a text console (Ctrl+Alt+F3)"
    fi
    say "GPU -> $1 (sudo)"
    sudo sh "$HERE/gpu-mode.sh" "$1"
}

stop_docker() {
    if systemctl is-active --quiet cloudxr-measurements 2>/dev/null; then
        say "Stopping systemd cloudxr-measurements (sudo)"
        sudo systemctl stop cloudxr-measurements
    fi
    if docker_running; then say "Stopping Docker variant"; docker stop -t 40 "$DOCKER_CONTAINER" >/dev/null; fi
    if docker_run_active; then say "Stopping interactive Docker run"; docker stop -t 40 "$DOCKER_RUN" >/dev/null || true; fi
}

stop_linux() {
    if profile_running "$LINUX"; then say "Stopping minikube $LINUX"; minikube -p "$LINUX" stop; fi
}

stop_windows() {
    profile_running "$WIN" || return 0
    if vmi_exists; then
        say "Shutting down Windows VM (ACPI, up to 4 min)"
        virtctl --context "$WIN" -n winvm stop win11 || true
        kw -n winvm wait --for=delete vmi/win11 --timeout=240s ||
            die "VM did not shut down; check it over VNC (virtctl --context $WIN -n winvm vnc win11)"
    fi
    if sudo -n true 2>/dev/null || [ -t 0 ]; then sudo sh "$HERE/windows/windows-ports.sh" down || true; fi
    say "Stopping minikube $WIN"
    minikube -p "$WIN" stop
}

sync_image() {  # $1 = force
    host_id=$(docker image inspect -f '{{.Id}}' "$IMAGE" 2>/dev/null) ||
        die "$IMAGE missing on the host; build it: docker compose -f native/linux/compose.yaml build"
    node_id=$(minikube -p "$LINUX" ssh -- docker image inspect -f '{{.Id}}' "$IMAGE" </dev/null 2>/dev/null | tr -d '\r' || true)
    if [ "$1" = 1 ] || [ "$host_id" != "$node_id" ]; then
        say "Loading $IMAGE into $LINUX (1.2 GB, a few minutes)"
        minikube -p "$LINUX" image load --overwrite=true "$IMAGE"
        IMAGE_CHANGED=1
    fi
}

has_bind() { for a in "$@"; do case $a in --bind|--bind=*) return 0 ;; esac; done; return 1; }

start_native() {  # options go to measure.sh; --bind defaults to 0.0.0.0 (every host address)
    stop_docker; stop_linux; stop_windows; set_gpu nvidia
    endpoints native
    say "Starting native Linux variant interactively (model prompt follows, Ctrl+C stops)"
    cd "$REPO"
    if has_bind "$@"; then exec bash measure.sh "$@"; else exec bash measure.sh --bind 0.0.0.0 "$@"; fi
}

start_docker() {  # options go to native/linux/docker-measure.sh (--port, --profile, ...; --bind defaults to 0.0.0.0)
    stop_linux; stop_windows; set_gpu nvidia
    if docker_running; then say "Stopping detached compose container"; docker stop -t 40 "$DOCKER_CONTAINER" >/dev/null; fi
    endpoints docker
    say "Starting Docker variant interactively (model prompt follows, Ctrl+C stops)"
    exec sh "$REPO/native/linux/docker-measure.sh" "$@"
}

start_docker_detached() {  # unattended: compose container with the model fixed in native/linux/compose.yaml
    stop_linux; stop_windows; set_gpu nvidia
    if docker_run_active; then docker stop -t 40 "$DOCKER_RUN" >/dev/null || true; fi
    say "Starting Docker variant (detached compose container)"
    docker start "$DOCKER_CONTAINER" >/dev/null
    endpoints docker
}

profile_name() {  # accepts docker/measurements/profiles/x.json or x.json; prints x.json if it exists
    name=$(basename "$1")
    [ -f "$REPO/docker/measurements/profiles/$name" ] || die "no such profile: docker/measurements/profiles/$name"
    echo "$name"
}

start_linux() {
    model=""; reload=0; netprof=""; devprof=""
    while [ $# -gt 0 ]; do
        case $1 in
            --model) model=${2:?--model needs a file name}; shift 2 ;;
            --profile) netprof=$(profile_name "${2:?--profile needs a file}"); shift 2 ;;
            --device-profile) devprof=$(profile_name "${2:?--device-profile needs a file}"); shift 2 ;;
            --reload-image) reload=1; shift ;;
            *) die "unknown option $1 (linux accepts --model, --profile, --device-profile, --reload-image)" ;;
        esac
    done
    if [ -n "$model" ] && [ ! -f "$REPO/plugins/nvidia/examples/cloudxr/models/$model" ]; then
        die "no such model: plugins/nvidia/examples/cloudxr/models/$model"
    fi
    [ -f "$TLS_DIR/server.pem" ] && [ -f "$TLS_DIR/server-key.pem" ] || die "TLS files missing in $TLS_DIR"
    stop_docker; stop_windows; set_gpu nvidia
    mkdir -p "$LINUX_DATA/measurements" "$LINUX_DATA/runtime"
    if profile_exists "$LINUX"; then
        say "Starting minikube $LINUX"
        minikube -p "$LINUX" start
    else
        say "Creating minikube $LINUX (first run)"
        # --ports publishes on every host address (0.0.0.0), so a new host IP needs no change.
        minikube start -p "$LINUX" --driver=docker --container-runtime=docker --gpus=all \
            --cpus=4 --memory=4g --ports=28082:30082,48998:30998/udp \
            --mount --mount-string="$LINUX_DATA:/cxr-data"
    fi
    IMAGE_CHANGED=0
    sync_image "$reload"
    say "Applying k8s/hsnxr/linux"
    kubectl --context "$LINUX" apply -f "$HERE/linux/namespace.yaml" >/dev/null
    update_linux_secret
    kl create configmap cloudxr-profiles --from-file="$REPO/docker/measurements/profiles" \
        --dry-run=client -o yaml | kl apply -f - >/dev/null
    existed=0; kl get deployment cloudxr >/dev/null 2>&1 && existed=1
    # Keep the model/profiles of the previous run unless new ones are given (apply would reset them).
    prev() { kl get deployment cloudxr -o jsonpath="{.spec.template.spec.containers[0].env[?(@.name==\"$1\")].value}" 2>/dev/null || true; }
    [ "$existed" = 1 ] && { model=${model:-$(prev CLOUDXR_MODEL)}; netprof=${netprof:-$(prev CLOUDXR_PROFILE)}; devprof=${devprof:-$(prev CLOUDXR_DEVICE_PROFILE)}; }
    kubectl --context "$LINUX" apply -k "$HERE/linux" >/dev/null
    set --
    [ -n "$model" ] && set -- "$@" CLOUDXR_MODEL="$model"
    [ -n "$netprof" ] && set -- "$@" CLOUDXR_PROFILE="$netprof"
    [ -n "$devprof" ] && set -- "$@" CLOUDXR_DEVICE_PROFILE="$devprof"
    [ $# -gt 0 ] && kl set env deployment/cloudxr "$@" >/dev/null
    # Every `cxr.sh linux` is a new run: restart so the pod reads the current profiles and options.
    [ "$existed" = 1 ] && kl rollout restart deployment/cloudxr >/dev/null
    kl rollout status deployment/cloudxr --timeout=240s || {
        kl logs deployment/cloudxr --tail=40 || true; die "pod not ready"; }
    printf '\nRun settings: model %s, network profile %s, device profile %s\n' \
        "$(prev CLOUDXR_MODEL)" "$(prev CLOUDXR_PROFILE)" "$(prev CLOUDXR_DEVICE_PROFILE)"
    endpoints linux
}

update_linux_secret() {
    kl create secret tls cloudxr-tls --cert "$TLS_DIR/server.pem" --key "$TLS_DIR/server-key.pem" \
        --dry-run=client -o yaml | kl apply -f - >/dev/null
}

start_windows() {
    gpu=1
    [ "${1:-}" = --no-gpu ] && gpu=0
    stop_docker; stop_linux
    if [ "$gpu" = 1 ] && [ "$(gpu_mode)" != vfio ]; then
        # The node container only sees /dev/vfio/1 if the GPU is on vfio-pci before it starts.
        stop_windows
        set_gpu vfio
    fi
    say "Starting minikube $WIN"
    minikube -p "$WIN" start
    kw -n kubevirt wait kv/kubevirt --for=condition=Available --timeout=300s
    # Right after a node restart the KubeVirt CR can still report Available while the operator's
    # validating webhook is not listening yet, so retry the patch for a while.
    tries=0
    until kw -n kubevirt patch kubevirt kubevirt --type merge \
            --patch-file "$HERE/windows/kubevirt-gpu-patch.yaml" >/dev/null 2>&1; do
        tries=$((tries + 1))
        [ "$tries" -ge 30 ] && die "KubeVirt GPU patch failed (operator webhook not ready after 5 min)"
        sleep 10
    done
    kw apply -f "$HERE/windows/service.yaml" >/dev/null
    sudo sh "$HERE/windows/windows-ports.sh" up "$(minikube -p "$WIN" ip)"
    if ! vmi_exists; then
        say "Starting Windows VM"
        virtctl --context "$WIN" -n winvm start win11
    fi
    kw -n winvm wait vmi/win11 --for=condition=Ready --timeout=300s || true
    sync_guest_files || echo "WARNING: could not sync profiles into the VM yet; later: sh k8s/hsnxr/cxr.sh sync-vm"
    endpoints windows
}

# Keeps the guest's measurement profiles and server profile identical to the host repository.
GUEST_REPO='C:\cloudxr\cloudxr-lovr-sample'
sync_guest_files() {
    kw -n winvm wait vmi/win11 --for=condition=AgentConnected --timeout=240s >/dev/null || return 1
    say "Syncing measurement profiles into the VM"
    guest="python3 $HERE/windows/guest.py"
    for f in "$REPO"/docker/measurements/profiles/*.json; do
        $guest push "$f" "$GUEST_REPO\\docker\\measurements\\profiles\\$(basename "$f")" >/dev/null || return 1
    done
    keep=$(cd "$REPO/docker/measurements/profiles" && ls *.json | sed "s/.*/'&'/" | paste -sd, -)
    $guest ps "Get-ChildItem '$GUEST_REPO\\docker\\measurements\\profiles\\*.json' | Where-Object { @($keep) -notcontains \$_.Name } | Remove-Item -Verbose" || true
    $guest push "$HERE/windows/server-kubevirt.json" "$GUEST_REPO\\k8s\\hsnxr\\windows\\server-kubevirt.json" >/dev/null
    echo "Profiles in the VM: $(cd "$REPO/docker/measurements/profiles" && ls *.json | tr '\n' ' ')"
}

windows_gpu() {
    profile_running "$WIN" || die "start the $WIN profile first (cxr.sh windows --no-gpu)"
    vmi_exists && die "stop the VM first: virtctl --context $WIN -n winvm stop win11"
    case ${1:-} in
        on) kw -n winvm patch vm win11 --type merge --patch-file "$HERE/windows/vm-gpu-patch.yaml" ;;
        off) kw -n winvm patch vm win11 --type json -p \
                '[{"op":"remove","path":"/spec/template/spec/domain/devices/gpus"},{"op":"remove","path":"/spec/template/spec/domain/devices/hostDevices"}]' ;;
        *) die "usage: cxr.sh windows-gpu on|off" ;;
    esac
}

cert_ips() { openssl x509 -in "$1" -noout -ext subjectAltName 2>/dev/null | grep -o 'IP Address:[0-9.]*' | cut -d: -f2; }

issue_cert() {  # [IP ...]: new server cert from the lab CA, SAN = old IPs + given (default: current) IPs
    cd "$TLS_DIR" 2>/dev/null || die "TLS directory $TLS_DIR missing"
    [ -f ca.pem ] && [ -f ca-key.pem ] && [ -f server-key.pem ] || die "ca.pem, ca-key.pem or server-key.pem missing in $TLS_DIR"
    [ $# -gt 0 ] || set -- $(host_ips)
    for ip in "$@"; do
        echo "$ip" | grep -Eq '^([0-9]{1,3}\.){3}[0-9]{1,3}$' || die "not an IPv4 address: $ip"
    done
    ips=$( { [ -f server.pem ] && cert_ips server.pem; printf '%s\n' 127.0.0.1 "$@"; } | awk '!seen[$0]++')
    san="DNS:hsnxr"
    [ "$(hostname)" = hsnxr ] || san="$san,DNS:$(hostname)"
    for ip in $ips; do san="$san,IP:$ip"; done
    printf 'basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\nsubjectAltName=%s\n' \
        "$san" > server.ext
    [ -f server.pem ] && cp -p server.pem "server.pem.$(date +%Y%m%d-%H%M%S).bak"
    # Same private key as before, so clients and copies of the key stay valid; only the SAN changes.
    openssl req -new -key server-key.pem -subj "/CN=hsnxr" -out server.csr
    openssl x509 -req -in server.csr -CA ca.pem -CAkey ca-key.pem -set_serial "0x$(openssl rand -hex 16)" \
        -days 365 -sha256 -extfile server.ext -out server.pem.new
    chmod 600 server.pem.new && mv server.pem.new server.pem
    say "New certificate (clients that trust the lab CA need no change)"
    openssl x509 -in server.pem -noout -ext subjectAltName -enddate

    if profile_running "$LINUX" && kl get secret cloudxr-tls >/dev/null 2>&1; then
        say "Updating the cxr-linux TLS secret and restarting the pod"
        update_linux_secret
        kl rollout restart deployment/cloudxr
    fi
    if profile_running "$WIN" && vmi_exists; then
        say "Copying the certificate into the Windows VM ($GUEST_TLS)"
        python3 "$HERE/windows/guest.py" push "$TLS_DIR/server.pem" "$GUEST_TLS\\server.pem"
        echo "Restart measure.bat in the guest to load it."
    else
        echo "Windows VM not running: after its next start run  sh k8s/hsnxr/cxr.sh cert-vm"
    fi
    if docker_running || docker_run_active || pgrep -f 'run_measurements.py' >/dev/null 2>&1; then
        echo "A native/Docker run is active: restart it to load the new certificate."
    fi
}

cert_vm() {
    profile_running "$WIN" && vmi_exists || die "the Windows VM is not running"
    python3 "$HERE/windows/guest.py" push "$TLS_DIR/server.pem" "$GUEST_TLS\\server.pem"
}

endpoints() {
    case $1 in
        native|docker) port=18082; media=47998 ;;
        linux)   port=28082; media=48998 ;;
        windows) port=38082; media=49998 ;;
    esac
    printf '\n%s variant, client settings (WSS port %s, Media Port %s, Proxy URL empty):\n' "$1" "$port" "$media"
    for ip in $(host_ips); do
        printf '  https://%s:%s/   Server IP / Media Address %s\n' "$ip" "$port" "$ip"
        [ "$1" = windows ] && printf '  RDP %s:33389\n' "$ip"
    done
    certified=$(cert_ips "$TLS_DIR/server.pem" | tr '\n' ' ')
    for ip in $(host_ips); do
        case " $certified " in *" $ip "*) ;; *) echo "  WARNING: $ip is not in the TLS certificate; run: sh k8s/hsnxr/cxr.sh cert" ;; esac
    done
    return 0
}

status() {
    echo "Host addresses  : $(host_ips | tr '\n' ' ')"
    echo "TLS cert IPs    : $(cert_ips "$TLS_DIR/server.pem" | tr '\n' ' ')"
    echo "GPU mode        : $(gpu_mode)"
    if docker_running; then d='running (compose)'; elif docker_run_active; then d='running (interactive)'; else d=stopped; fi
    echo "Docker variant  : $d"
    for p in "$LINUX" "$WIN"; do
        if profile_exists "$p"; then
            state=$(minikube -p "$p" status --format '{{.Host}}' 2>/dev/null || true)
            printf 'minikube %-9s: %s\n' "$p" "${state:-Stopped}"
        else
            printf 'minikube %-9s: not created\n' "$p"
        fi
    done
    profile_running "$LINUX" && kl get pods -o wide 2>/dev/null || true
    profile_running "$WIN" && kw -n winvm get vm,vmi 2>/dev/null || true
    free -h | sed -n '1,2p'
}

ACTION=${1:-status}
[ $# -gt 0 ] && shift
case $ACTION in
    status) status ;;
    native) start_native "$@" ;;
    docker) start_docker "$@" ;;
    docker-detached) start_docker_detached ;;
    linux) start_linux "$@" ;;
    windows) start_windows "$@" ;;
    windows-gpu) windows_gpu "$@" ;;
    logs) kl logs -f deployment/cloudxr ;;
    cert) issue_cert "$@" ;;
    cert-vm) cert_vm ;;
    sync-vm) profile_running "$WIN" && vmi_exists || die "the Windows VM is not running"; sync_guest_files ;;
    off) stop_docker; stop_linux; stop_windows; set_gpu nvidia; echo "All variants stopped, GPU back on the host." ;;
    *) sed -n '2,20p' "$0"; exit 2 ;;
esac
