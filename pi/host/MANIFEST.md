# piserver host mirror (Task 22)

Copies for the record - editing them changes nothing until `bootstrap-pi.sh` installs them.
Same convention as `/srv/compose/host/` on the server.

| File | Why |
|---|---|
| `etc/ssh/sshd_config.d/10-piserver.conf` | key-only SSH, no root login, `AllowUsers skit`. `10-` is read before the distro's `50-*`. |
| `etc/nftables.conf` | default-deny inbound; SSH from LAN and tailnet, ICMP, DHCP reply, **DNS 53 from the LAN (Task 21)**. Own table only, Docker's untouched. |
| `etc/NetworkManager/conf.d/10-piserver-dns.conf` | global DNS 1.1.1.1/8.8.8.8: the Pi's own resolver must not depend on the server (Task 21 rule 1). |
| `etc/systemd/journald.conf.d/10-sdwear.conf` | persistent but capped journal, 5-minute sync (SD wear). |
| `etc/apt/apt.conf.d/20auto-upgrades` | periodic apt off: no automatic update or restart (rule 5). |
| `usr/local/bin/pi-report` | read-only health report (throttle, temperature, SD writes, pending updates); run by the server's forced-command key `server-report-key.pub` (authorized in `~skit/.ssh/authorized_keys` with `restrict,command=`). |
| (not mirrored) `/etc/sudoers.d/skit-nopasswd` | `skit NOPASSWD:ALL`, as on the server: the SSH key is the security boundary. Created by `cleanup-pi.sh` / `bootstrap-pi.sh`. |
| (edited in place) `/boot/firmware/config.txt` | `dtparam=audio=off`, `camera_auto_detect=0`; I2C/SPI/1-wire left off (DC-UPS work is parked). |
| `usr/local/bin/adguard-watch-origin` + `etc/systemd/system/adguard-watch-origin.{service,timer}` | Task 21 mutual watchdog: every minute the Pi checks that the server's AdGuard really answers; 3 failures -> one Telegram message, recovery -> one. Needs `/etc/piserver/telegram.env` (mode 600, **not in git**, installed by `deploy-pi.sh` from the server's existing bot credentials). |

## 2026-12-29 (Task 41 R): the relay lives here now
Files under `/srv/compose/pi/relay/` (deployed to `/opt/relay`, units in `/etc/systemd/system/`: `relay-firewall.service`, `relay-watch.service/.timer`, `cloudflared-relay.service`; see `pi/relay/README.md`). Also `/boot/firmware/cmdline.txt` got `cgroup_enable=memory cgroup_memory=1` (container memory limits; the Pi kernel disables the memory cgroup by default), `/usr/local/bin/cloudflared` (official armhf release, hash in the README), `/etc/relay/tunnel.env` (token, not in git).

## 2026-12-29 (Task 41 C): the Pi is standalone
- AdGuard on the Pi has NO clients, NO user rules (the child policy is gone from it); lists: AdGuard DNS, AdAway, Peter Lowe, URLHaus, Phishing Army; DoH upstreams Quad9 + Cloudflare; rewrite only `piserver.home...`; ratelimit whitelist only the router. Pre-change backup on the Pi: `/home/skit/adguard/conf/AdGuardHome.yaml.bak-task41` (root, 600). Redacted copy for Ivan: `docs/pi-adguard-standalone.yaml` in the docs repo.
- `adguard-watch-origin` replaced by `adguard-watch-self` (checks the Pi's own AdGuard, 3 failures -> Telegram). `minis-auto-reboot` has `PEER_DNS=` empty (no other AdGuard to wait for; `reboot-if-needed.sh` accepts that). `pi-post-update-check` checks the relay + tunnel instead of the server. Admin password file: `/home/skit/adguard-admin-password.txt` (mode 600, on the Pi).
- Still on the Pi, to remove in Phase D: the server's report key in `~skit/.ssh/authorized_keys` (forced command `pi-report`).

## 2026-12-29 (Task 41 D): the server is gone
- The server's forced-command key `minisserver-pi-report` is removed from `~skit/.ssh/authorized_keys` (backup `authorized_keys.bak-task41`). The remaining key `skit@minisserver` is Ivan's DESKTOP key (same fingerprint as `~/.ssh/minisserver.pub` in WSL), not a server key: do not remove it. `pi-report` stays on the Pi for manual use; `server-report-key.pub` in this repo is history.
- Nothing on the Pi depends on the server any more (checked 21:59: `adguard-watch-self`, `relay-watch`, `cloudflared-relay`, `relay-firewall` active, relay healthy, `get_throttled` 0x0, no reboot since 16:19).
