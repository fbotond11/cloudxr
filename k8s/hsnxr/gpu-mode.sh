#!/bin/sh
# SPDX-License-Identifier: MIT
# Moves the single GTX 1660 SUPER of hsnxr between the host NVIDIA driver (Docker and the
# cxr-linux minikube profile) and vfio-pci (Windows VM passthrough in the kubevirt profile).
#   sudo sh gpu-mode.sh status
#   sudo sh gpu-mode.sh nvidia|vfio            # switch now, without reboot
#   sudo sh gpu-mode.sh boot-vfio|boot-nvidia  # fallback: choose the driver at boot, then reboot
# IOMMU group 1 holds 00:01.0 (root port, stays on the host) and all four GPU functions,
# so all four functions must move together.
set -eu

DEVICES="0000:01:00.0 0000:01:00.1 0000:01:00.2 0000:01:00.3"
IDS="10de:21c4,10de:1aeb,10de:1aec,10de:1aed"
BOOT_CONF=/etc/default/grub.d/cxr-vfio.cfg
ACTION=${1:-status}

driver_of() {
    if [ -e "/sys/bus/pci/devices/$1/driver" ]; then basename "$(readlink "/sys/bus/pci/devices/$1/driver")"; else echo none; fi
}

current_mode() {
    modes=$(for d in $DEVICES; do driver_of "$d"; done | sort -u | tr '\n' ' ')
    case $modes in
        "vfio-pci ") echo vfio ;;
        *nvidia*) echo nvidia ;;
        *) echo "mixed ($modes)" ;;
    esac
}

status() {
    echo "GPU mode: $(current_mode)"
    for d in $DEVICES; do echo "  $d -> $(driver_of "$d")"; done
    [ -f "$BOOT_CONF" ] && echo "Boot override: $BOOT_CONF (vfio at boot)" || true
}

need_root() { [ "$(id -u)" = 0 ] || { echo "Run with sudo." >&2; exit 1; }; }

rebind() {  # $1 = driver_override value ("" clears it)
    for d in $DEVICES; do
        printf '%s\n' "$1" > "/sys/bus/pci/devices/$d/driver_override"
        if [ -e "/sys/bus/pci/devices/$d/driver" ]; then
            printf '%s\n' "$d" > "/sys/bus/pci/devices/$d/driver/unbind"
        fi
    done
    for d in $DEVICES; do printf '%s\n' "$d" > /sys/bus/pci/drivers_probe; done
}

case $ACTION in
status)
    status ;;
vfio)
    need_root
    [ "$(current_mode)" = vfio ] && { status; exit 0; }
    # The desktop (gdm/Xorg) and the persistence daemon hold /dev/nvidia*. gdm comes back on the Intel iGPU.
    systemctl stop gdm nvidia-persistenced 2>/dev/null || true
    sleep 2
    if users=$(fuser /dev/nvidia* 2>/dev/null) && [ -n "$users" ]; then
        echo "GPU still in use by PIDs:$users" >&2
        ps -o pid,comm,args -p "$(echo $users | tr ' ' ',')" >&2 || true
        echo "Stop them (Docker/cxr-linux CloudXR?) and retry. Restarting gdm." >&2
        systemctl start nvidia-persistenced gdm || true
        exit 1
    fi
    modprobe vfio-pci
    rebind vfio-pci
    systemctl start gdm || true
    status
    [ "$(current_mode)" = vfio ] || { echo "Switch incomplete; try: sudo sh $0 boot-vfio && sudo reboot" >&2; exit 1; }
    ;;
nvidia)
    need_root
    [ "$(current_mode)" = nvidia ] && { status; exit 0; }
    rebind ""
    systemctl start nvidia-persistenced || true
    systemctl restart gdm || true
    status
    nvidia-smi --query-gpu=name,driver_version --format=csv,noheader
    ;;
boot-vfio)
    need_root
    # vfio-pci is built into the Ubuntu 5.15 kernel (CONFIG_VFIO_PCI=y), so modprobe.d options are
    # ignored: the device IDs go on the kernel command line instead.
    printf 'GRUB_CMDLINE_LINUX_DEFAULT="$GRUB_CMDLINE_LINUX_DEFAULT vfio-pci.ids=%s"\n' "$IDS" > "$BOOT_CONF"
    update-grub
    echo "Wrote $BOOT_CONF. Reboot to start with the GPU on vfio-pci." ;;
boot-nvidia)
    need_root
    rm -f "$BOOT_CONF"
    update-grub
    echo "Removed $BOOT_CONF. Reboot to start with the GPU on the NVIDIA driver." ;;
*)
    echo "Usage: $0 status | nvidia | vfio | boot-vfio | boot-nvidia" >&2; exit 2 ;;
esac
