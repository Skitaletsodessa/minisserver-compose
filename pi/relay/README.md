# Relay on the Pi (Task 41 Option R, moved 2026-12-29)

Same code, allow-list, HMAC and limits as `/srv/compose/relay` (kept for history); runs on `piserver` in `/opt/relay`
(compose, `.env` mode 600, state `/var/lib/relay-state`, owner uid 10001). Tunnel: the SAME Cloudflare tunnel, host binary
`/usr/local/bin/cloudflared` 2026.12.2 armhf (sha256 b27d4805..., the official image has no 32-bit ARM build), unit
`cloudflared-relay.service`, token `/etc/relay/tunnel.env` (mode 600). Locks: `relay-firewall.service` (nft `relay_guard`, prio -10).
Watch: `relay-watch.timer` (every minute, Telegram through the Pi bot). Kill switch: `/opt/relay/relay-off|on|status|reset|report`.
Memory limits need `cgroup_enable=memory cgroup_memory=1` in `/boot/firmware/cmdline.txt` (done; backup `cmdline.txt.bak-task41`).
Update by hand (rebuild: `cd /opt/relay && sudo docker compose build && sudo docker compose up -d --force-recreate`);
cloudflared: new armhf release, verify sha256 from the release notes, replace the binary, restart the unit.
Remove when Reality Search ends (mid-January 2027): stop the unit and the container, delete the tunnel, Access app, DNS record.
