# vpngate-residential-exit

An agent skill for deploying a **country-pinned VPNGate residential exit** on a small Linux VPS: a self-healing supervisor that keeps an OpenVPN tunnel to a volunteer node whose exit verifies as the target country **and** residential, and exposes it as a localhost HTTP/SOCKS5 proxy for geo-split routing (e.g. Xray geosite rules).

给 AI agent 用的 skill：在一台小 VPS 上搭指定国家的 VPNGate 住宅出口，自动选节点、验国家与住宅属性、坏节点自动切换，实测故障恢复约 12 秒（杀进程型）/ 45 秒（节点静默死亡型）。

## TL;DR

- **What:** a self-healing supervisor that keeps a VPNGate OpenVPN tunnel pinned to one country, with the exit continuously verified as *that country* and *residential* (not a datacenter or relay IP).
- **Failover:** a pre-verified standby pool takes over in **~12 s** when the tunnel process dies, ~45 s when a node dies silently — measured on a 1 vCPU / 512 MB VPS.
- **Footprint:** ~30 MB RAM per country instance, no web panel; one Python supervisor, all per-instance settings via environment variables.
- **Use it for:** giving Xray (or any local proxy consumer) a stable per-country residential egress for geosite-based split routing.

## Why

- VPNGate has free residential exits in many countries, but nodes are volunteers: they die often, and many are relays or datacenter IPs that get rejected.
- Existing managers are heavy for a 512 MB box (the one this replaces used ~90 MB RAM plus a public web panel). This supervisor uses ~30 MB and has no panel.
- Generic VPNGate clients reconnect, but none do "gateway + verify country + verify residential + pre-verified standby pool" — the standby pool is what makes failover take seconds instead of minutes (a timer-based heal script needs 5–10 minutes for the same job).

## Layout

- `SKILL.md` — the full playbook (architecture, deployment, Xray wiring, geosite maintenance, verification checklist, known pitfalls). Start here.
- `skill.yaml` — skill descriptor for agent skill loaders.
- `scripts/vpngate_supervisor.py` — the supervisor. All per-instance settings come from environment variables (country, tun devices, routing tables, proxy ports), so one file serves any number of country instances.
- `scripts/run_proxy.py`, `scripts/run_proxy2.py` — launchers for the device-bound proxy (main and standby-tester).
- `templates/vpngate-instance.service` — systemd unit template.

## Quick start

1. Clone the proxy layer from the AimiliVPN project (GPLv3, not vendored here): `git clone https://github.com/baoweise-bot/aimili-vpngate`, take `proxy_server.py` and `vpn_utils.py`.
2. Generate the device-bound proxy copies into the instance dir (e.g. `/opt/vpngate-jp`) from the cloned upstream files: `sed "s/tun0/<main-tun>/g" proxy_server.py > /opt/vpngate-jp/proxy_server.py` for the main proxy, and the same with the test tun device into `proxy_server2.py` (exact commands in SKILL.md).
3. Copy `scripts/*.py` into the instance dir.
4. Instantiate `templates/vpngate-instance.service` with unique devices/tables/ports per country, then `systemctl enable --now vpngate-<cc>`.
5. Wait for `state.json` to show `status: up` and two `standby ready` log lines, then point your consumer (e.g. an Xray `http` outbound) at `127.0.0.1:<proxy port>`.

## Measured failover (1 vCPU / 512 MB box, 2026-10-31)

- Tunnel process killed: recovered in ~12 s (detection under 3 s, standby connect 8 s).
- Node silently dead (firewall-drop simulation): recovered in ~45 s.
- Same-box comparison, AimiliVPN manager: ~19 s and ~89 s respectively.

## Requirements

Linux host with root, `openvpn`, `python3`, `curl`, `/dev/net/tun`. About 30 MB RAM and a few MB of disk per country instance.

## License

MIT (see `LICENSE`). The supervisor and docs in this repo are original work.
The proxy layer used at deployment time comes from the separate AimiliVPN project (GPLv3) and is **not** included in this repo; the skill fetches it from upstream during installation and credits it there.
