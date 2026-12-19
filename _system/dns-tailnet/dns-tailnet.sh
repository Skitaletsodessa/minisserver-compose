#!/bin/bash
# Task 39 pilot (Ivan 2026-12-19): let tailnet members use the house AdGuard as their DNS (children away from home keep the same filtering).
# The server answers plain DNS on its tailnet address by DNAT to AdGuard (192.168.31.2:53) - AdGuard itself keeps listening ONLY on the LAN address, so it
# cannot fail to start because tailscale0 is late. The source address is preserved, so AdGuard identifies a device by its tailnet IP (child-policy client).
#   prerouting : tailscale0 -> <tailnet IP>:53   (members asking us)
#   output     : this host -> <tailnet IP>:53     (the host itself, in case the tailnet nameserver is this node: queries are DNATed back to AdGuard, no loop)
# Idempotent. Inert until some node actually sends DNS to the tailnet address. Rollback: `nft delete table ip dns_tailnet` (+ disable the unit).
set -euo pipefail
TS_IP=$(tailscale ip -4 | head -1)
LAN_AGH=192.168.31.2
[ -n "$TS_IP" ] || { echo "no tailnet address, nothing to do" >&2; exit 1; }
nft delete table ip dns_tailnet 2>/dev/null || true
nft -f - <<NFT
table ip dns_tailnet {
  chain pre {
    type nat hook prerouting priority dstnat; policy accept;
    iifname "tailscale0" ip daddr $TS_IP udp dport 53 counter dnat to $LAN_AGH:53
    iifname "tailscale0" ip daddr $TS_IP tcp dport 53 counter dnat to $LAN_AGH:53
  }
  chain out {
    type nat hook output priority -100; policy accept;
    ip daddr $TS_IP udp dport 53 counter dnat to $LAN_AGH:53
    ip daddr $TS_IP tcp dport 53 counter dnat to $LAN_AGH:53
  }
}
NFT
echo "dns_tailnet: $TS_IP:53 -> $LAN_AGH:53"
