#!/bin/sh
# SPDX-License-Identifier: MIT
# Host-side port forwarding for the Windows VM in the "kubevirt" minikube profile (needs root).
#   sudo sh windows-ports.sh up <node-ip>
#   sudo sh windows-ports.sh down
#   sudo sh windows-ports.sh status
# The profile was created without --ports, so Docker does not publish its node ports.
# These rules do the same DNAT that Docker port publishing would, plus a DOCKER-USER accept.
# They match traffic to ANY address of this host (addrtype LOCAL), so they keep working when
# the host gets a new IP or a second interface (lab Wi-Fi LAN, private 5G network).
set -eu

TAG=cxr-windows
ACTION=${1:-status}
NODE_IP=${2:-}
# host-port proto node-port
MAP="38082 tcp 30382
49998 udp 30398
33389 tcp 30389"

[ "$(id -u)" = 0 ] || { echo "Run with sudo." >&2; exit 1; }

remove_rules() {
    for spec in "nat PREROUTING" "nat OUTPUT" "filter DOCKER-USER"; do
        set -- $spec
        iptables -t "$1" -S "$2" 2>/dev/null | grep -- "--comment $TAG" | sed 's/^-A /-D /' |
            while read -r rule; do eval "iptables -t $1 $rule"; done
    done
}

case $ACTION in
up)
    [ -n "$NODE_IP" ] || { echo "Usage: $0 up <node-ip>" >&2; exit 2; }
    iptables -t filter -S DOCKER-USER >/dev/null 2>&1 || { echo "DOCKER-USER chain missing (is Docker running?)" >&2; exit 1; }
    remove_rules
    echo "$MAP" | while read -r hport proto nport; do
        # From other machines, to any local address of the host (not from the node itself).
        iptables -t nat -A PREROUTING -m addrtype --dst-type LOCAL ! -s "$NODE_IP" -p "$proto" --dport "$hport" \
            -m comment --comment "$TAG" -j DNAT --to-destination "$NODE_IP:$nport"
        # Lets curl/browser on hsnxr itself reach the same ports via its own (non-loopback) address.
        iptables -t nat -A OUTPUT -m addrtype --dst-type LOCAL ! -d 127.0.0.0/8 -p "$proto" --dport "$hport" \
            -m comment --comment "$TAG" -j DNAT --to-destination "$NODE_IP:$nport"
        iptables -t filter -I DOCKER-USER -d "$NODE_IP" -p "$proto" --dport "$nport" \
            -m comment --comment "$TAG" -j ACCEPT
    done
    echo "Windows VM ports on every host address: 38082/tcp, 49998/udp, 33389/tcp (RDP) -> $NODE_IP"
    ;;
down)
    remove_rules
    echo "Windows VM port forwarding removed."
    ;;
status)
    iptables -t nat -S PREROUTING | grep -- "--comment $TAG" || echo "No Windows VM port forwarding."
    ;;
*)
    echo "Usage: $0 up <node-ip> | down | status" >&2; exit 2 ;;
esac
