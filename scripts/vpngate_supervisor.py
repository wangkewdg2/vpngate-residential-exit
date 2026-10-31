#!/usr/bin/env python3
"""VPNGate residential-exit tunnel supervisor (generic, env-configured).

One instance serves one country. It fetches VPNGate volunteer nodes for the
configured country, keeps an OpenVPN tunnel (route-nopull) to a node whose
exit verifies as that country and residential (ip-api hosting=false), and
exposes a device-bound HTTP/SOCKS5 proxy on localhost for a local consumer
such as Xray. A background tester keeps POOL_SIZE pre-verified standby nodes
warm on a second tun device, so failover is a single connect (measured about
8 s) instead of a fresh trial sequence. Health checks run every
HEALTH_INTERVAL seconds and FAIL_LIMIT consecutive failures trigger failover.
Process death is noticed within 5 s.

Configuration is by environment (see the systemd unit template):
  VPNGATE_BASE          instance dir, e.g. /opt/vpngate-jp
  VPNGATE_COUNTRY       ISO country code, e.g. JP, KR, US
  VPNGATE_DEV           main tun device, e.g. tun1
  VPNGATE_TABLE         policy routing table for the main device, e.g. 101
  VPNGATE_DEV2          test tun device, e.g. tun2
  VPNGATE_TABLE2        policy routing table for the test device, e.g. 102
  VPNGATE_PROXY_PORT    main proxy port, e.g. 7929
  VPNGATE_PROXY2_PORT   test proxy port, e.g. 7931
  VPNGATE_POOL_SIZE     standby pool size, default 2
  VPNGATE_REQUIRE_RESIDENTIAL  1 (default) requires ip-api hosting=false
"""
import base64
import csv
import io
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request


def env(name, default):
    return os.environ.get(name, default)


BASE = env("VPNGATE_BASE", "/opt/vpngate-jp")
COUNTRY = env("VPNGATE_COUNTRY", "JP").upper()
API_URL = "https://www.vpngate.net/api/iphone/"
PROXY_PORT = int(env("VPNGATE_PROXY_PORT", "7929"))
PROXY = f"http://127.0.0.1:{PROXY_PORT}"
PROXY2_PORT = int(env("VPNGATE_PROXY2_PORT", "7931"))
PROXY2 = f"http://127.0.0.1:{PROXY2_PORT}"
AUTH = os.path.join(BASE, "auth.txt")
CONF = os.path.join(BASE, "current.ovpn")
TEST_CONF = os.path.join(BASE, "test.ovpn")
STATE = os.path.join(BASE, "state.json")
STANDBY_FILE = os.path.join(BASE, "standby.json")
KNOWN_GOOD = os.path.join(BASE, "known_good.json")
BLACKLIST = os.path.join(BASE, "blacklist.json")
OVPN_LOG = os.path.join(BASE, "openvpn.log")
DEV, TABLE = env("VPNGATE_DEV", "tun1"), env("VPNGATE_TABLE", "101")
DEV2, TABLE2 = env("VPNGATE_DEV2", "tun2"), env("VPNGATE_TABLE2", "102")
HEALTH_INTERVAL = 20
FAIL_LIMIT = 2
POOL_SIZE = int(env("VPNGATE_POOL_SIZE", "2"))
POOL_MAX_AGE = 600
REQUIRE_RESIDENTIAL = env("VPNGATE_REQUIRE_RESIDENTIAL", "1") != "0"

state_lock = threading.Lock()
runtime = {"status": "down", "node": None, "failover": False}


def log(msg):
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def run(cmd, timeout=10):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def load_json(path, default):
    try:
        return json.load(open(path))
    except Exception:
        return default


def save_json(path, data):
    try:
        json.dump(data, open(path, "w"), ensure_ascii=False, indent=1)
    except Exception:
        pass


def load_blacklist():
    now = time.time()
    return {ip: ts for ip, ts in load_json(BLACKLIST, {}).items() if now - ts < 6 * 3600}


def blacklist_ip(ip):
    if not ip:
        return
    bl = load_blacklist()
    bl[ip] = time.time()
    save_json(BLACKLIST, bl)


def remember_good(node, info):
    kg = [e for e in load_json(KNOWN_GOOD, []) if e["ip"] != node["ip"]]
    kg.insert(0, {"ip": node["ip"], "host": node["host"], "exit_ip": info["ip"],
                  "isp": info.get("isp"), "ts": int(time.time())})
    save_json(KNOWN_GOOD, kg[:20])


def write_state(**kw):
    kw["updated_at"] = int(time.time())
    pool = load_json(STANDBY_FILE, [])
    kw["standby"] = [{"ip": s["ip"], "isp": s.get("isp"), "age_s": int(time.time()) - s["tested_at"]} for s in pool]
    save_json(STATE, kw)


def fetch_nodes():
    req = urllib.request.Request(API_URL, headers={"User-Agent": "Mozilla/5.0"})
    raw = urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "replace")
    lines = [ln for ln in raw.splitlines() if ln and not ln.startswith("*")]
    if lines and lines[0].startswith("#"):
        lines[0] = lines[0][1:]
    out = []
    for row in csv.DictReader(io.StringIO("\n".join(lines))):
        if (row.get("CountryShort") or "").strip() != COUNTRY:
            continue
        cfg_b64 = row.get("OpenVPN_ConfigData_Base64") or ""
        if not cfg_b64:
            continue
        try:
            cfg = base64.b64decode(cfg_b64).decode("utf-8", "replace")
            score = int(row.get("Score") or 0)
        except Exception:
            continue
        proto = "udp"
        for ln in cfg.splitlines():
            s = ln.strip().lower()
            if s.startswith("proto "):
                proto = s.split()[1]
        out.append({"ip": (row.get("IP") or "").strip(), "score": score,
                    "cfg": cfg, "proto": proto, "host": (row.get("HostName") or "").strip()})
    out.sort(key=lambda n: (1 if n["host"].startswith("public-vpn") else 0,
                            0 if n["proto"].startswith("tcp") else 1, -n["score"]))
    return out


def setup_routing(dev, table):
    run(["ip", "rule", "del", "table", table])
    run(["ip", "route", "flush", "table", table])
    run(["ip", "route", "add", "default", "dev", dev, "table", table])
    run(["ip", "rule", "add", "oif", dev, "table", table])


def clear_routing(table):
    run(["ip", "rule", "del", "table", table])
    run(["ip", "route", "flush", "table", table])


def kill_proc(p):
    if p and p.poll() is None:
        p.terminate()
        try:
            p.wait(timeout=5)
        except Exception:
            p.kill()


def start_openvpn(cfg_text, conf_path, dev, log_path):
    open(conf_path, "w").write(cfg_text)
    before = os.path.getsize(log_path) if os.path.exists(log_path) else 0
    logf = open(log_path, "ab")
    p = subprocess.Popen([
        "openvpn", "--config", conf_path, "--dev", dev, "--dev-type", "tun",
        "--pull-filter", "ignore", "route-ipv6",
        "--pull-filter", "ignore", "ifconfig-ipv6",
        "--route-delay", "2", "--connect-retry-max", "1", "--connect-timeout", "15",
        "--auth-user-pass", AUTH, "--auth-nocache",
        "--data-ciphers", "AES-128-CBC:AES-256-GCM:AES-128-GCM:CHACHA20-POLY1305",
        "--verb", "3", "--capath", "/etc/ssl/certs", "--route-nopull",
    ], stdout=logf, stderr=logf)
    deadline = time.time() + 30
    while time.time() < deadline:
        if p.poll() is not None:
            return None
        if os.path.exists(f"/sys/class/net/{dev}"):
            try:
                tail = open(log_path, "rb").read()[before:].decode("utf-8", "replace")
            except Exception:
                tail = ""
            if "Initialization Sequence Completed" in tail:
                return p
        time.sleep(0.5)
    kill_proc(p)
    return None


def start_proxy(script, port):
    p = subprocess.Popen([sys.executable, os.path.join(BASE, script)],
                         stdout=open(os.path.join(BASE, f"proxy{port}.log"), "ab"),
                         stderr=subprocess.STDOUT)
    for _ in range(24):
        time.sleep(0.5)
        r = run(["bash", "-c", f"ss -tln | grep -q '127.0.0.1:{port}'"])
        if r.returncode == 0:
            return p
        if p.poll() is not None:
            return None
    return p


def curl_json(url, proxy, timeout=15):
    try:
        r = run(["curl", "-s", "--max-time", str(timeout), "-x", proxy, url], timeout=timeout + 5)
        return json.loads(r.stdout)
    except Exception:
        return None


def verify_exit(proxy, timeout=15):
    t0 = time.time()
    info = curl_json("http://ip-api.com/json/?fields=status,countryCode,query,hosting,proxy,isp", proxy, timeout)
    if not info or info.get("status") != "success" or info.get("countryCode") != COUNTRY or (REQUIRE_RESIDENTIAL and info.get("hosting")):
        return None
    return {"ip": info.get("query"), "isp": info.get("isp"), "hosting": info.get("hosting"),
            "latency_s": round(time.time() - t0, 2)}


# ---------- standby pool (background tester on the test device) ----------

def load_pool():
    pool = load_json(STANDBY_FILE, [])
    return [s for s in pool if time.time() - s["tested_at"] < POOL_MAX_AGE * 3]


def save_pool(pool):
    save_json(STANDBY_FILE, pool)


def test_candidate(node):
    """Connect node on the test device, verify exit, return info dict or None. Always tears down."""
    ovpn = start_openvpn(node["cfg"], TEST_CONF, DEV2, os.path.join(BASE, "openvpn-test.log"))
    if not ovpn:
        return None
    proxy = None
    try:
        setup_routing(DEV2, TABLE2)
        proxy = start_proxy("run_proxy2.py", PROXY2_PORT)
        if not proxy:
            return None
        time.sleep(1)
        return verify_exit(PROXY2, timeout=12)
    finally:
        kill_proc(proxy)
        kill_proc(ovpn)
        clear_routing(TABLE2)


def refresh_pool():
    with state_lock:
        active_ip = runtime["node"]["ip"] if runtime.get("node") else None
    pool = [s for s in load_pool() if s["ip"] != active_ip and s["ip"] not in load_blacklist()]
    fresh = [s for s in pool if time.time() - s["tested_at"] < POOL_MAX_AGE]
    if len(fresh) >= POOL_SIZE:
        return
    try:
        nodes = fetch_nodes()
    except Exception as e:
        log(f"pool refresh fetch failed: {e}")
        return
    kg_ips = [e["ip"] for e in load_json(KNOWN_GOOD, [])]
    nodes.sort(key=lambda n: 0 if n["ip"] in kg_ips else 1)
    tried = 0
    for node in nodes:
        if len(fresh) >= POOL_SIZE or tried >= 4:
            break
        if node["ip"] == active_ip or node["ip"] in load_blacklist():
            continue
        if any(s["ip"] == node["ip"] for s in fresh):
            continue
        if runtime.get("failover"):
            break
        tried += 1
        info = test_candidate(node)
        if info:
            os.makedirs(os.path.join(BASE, "standby"), exist_ok=True)
            cfg_path = os.path.join(BASE, "standby", node["ip"] + ".ovpn")
            open(cfg_path, "w").write(node["cfg"])
            fresh.append({"ip": node["ip"], "host": node["host"], "cfg": cfg_path,
                          "exit_ip": info["ip"], "isp": info.get("isp"),
                          "latency_s": info.get("latency_s"), "tested_at": int(time.time())})
            remember_good(node, info)
            log(f"standby ready: {node['ip']} exit={info['ip']} isp={info.get('isp')} lat={info.get('latency_s')}s")
        else:
            blacklist_ip(node["ip"])
    save_pool(fresh)


def tester_thread():
    while True:
        try:
            if runtime.get("status") == "up" and not runtime.get("failover"):
                refresh_pool()
        except Exception as e:
            log(f"tester error: {e}")
        time.sleep(30)


# ---------- main tunnel ----------

def connect_with(node):
    """Connect main tunnel to node, verify, return (ovpn, proxy, info) or (None,None,None)."""
    ovpn = start_openvpn(node["cfg"], CONF, DEV, OVPN_LOG)
    if not ovpn:
        return None, None, None
    setup_routing(DEV, TABLE)
    proxy = start_proxy("run_proxy.py", PROXY_PORT)
    if not proxy:
        kill_proc(ovpn)
        clear_routing(TABLE)
        return None, None, None
    time.sleep(1)
    info = verify_exit(PROXY, timeout=12)
    if not info:
        kill_proc(proxy)
        kill_proc(ovpn)
        clear_routing(TABLE)
        return None, None, None
    return ovpn, proxy, info


def connect_phase(dead_ip=None):
    # 1) pre-verified standbys first
    pool = load_pool()
    remaining = []
    for s in pool:
        if s["ip"] == dead_ip:
            continue
        try:
            cfg = open(s["cfg"]).read()
        except Exception:
            continue
        node = {"ip": s["ip"], "host": s["host"], "cfg": cfg}
        t0 = time.time()
        ovpn, proxy, info = connect_with(node)
        if ovpn:
            log(f"failover via standby {s['ip']} took {time.time()-t0:.1f}s")
            save_pool([x for x in pool if x["ip"] != s["ip"]])
            return ovpn, proxy, node, info
        blacklist_ip(s["ip"])
    save_pool(remaining)
    # 2) fresh sequential trials (known-good first)
    try:
        nodes = fetch_nodes()
    except Exception as e:
        log(f"fetch failed: {e}")
        return None, None, None, None
    kg_ips = [e["ip"] for e in load_json(KNOWN_GOOD, [])]
    nodes.sort(key=lambda n: 0 if n["ip"] in kg_ips else 1)
    bl = load_blacklist()
    tried = 0
    for node in nodes:
        if tried >= 10:
            break
        if node["ip"] in bl or node["ip"] == dead_ip:
            continue
        tried += 1
        ovpn, proxy, info = connect_with(node)
        if ovpn:
            return ovpn, proxy, node, info
        blacklist_ip(node["ip"])
    return None, None, None, None


def main():
    open(AUTH, "w").write("vpn\nvpn\n")
    os.chmod(AUTH, 0o600)
    threading.Thread(target=tester_thread, daemon=True).start()
    dead_ip = None
    while True:
        runtime["failover"] = True
        ovpn, proxy, node, info = connect_phase(dead_ip)
        if not ovpn:
            runtime["status"] = "down"
            write_state(status="down", error=f"no {COUNTRY} residential node verified")
            log("no node verified, retry in 120s")
            time.sleep(120)
            dead_ip = None
            continue
        runtime["status"] = "up"
        runtime["node"] = node
        runtime["failover"] = False
        remember_good(node, info)
        log(f"CONNECTED node={node['ip']} exit={info['ip']} isp={info.get('isp')}")
        write_state(status="up", node_ip=node["ip"], node_host=node["host"],
                    exit_ip=info["ip"], isp=info.get("isp"), hosting=info.get("hosting"))
        fails = 0
        while True:
            time.sleep(5)
            if ovpn.poll() is not None or (proxy and proxy.poll() is not None):
                log("tunnel process died, failing over")
                fails = FAIL_LIMIT
                break
            if int(time.time()) % HEALTH_INTERVAL < 5:
                v = verify_exit(PROXY, timeout=8)
                if v:
                    fails = 0
                    write_state(status="up", node_ip=node["ip"], node_host=node["host"],
                                exit_ip=v["ip"], isp=v.get("isp"), hosting=v.get("hosting"))
                else:
                    fails += 1
                    log(f"health check failed {fails}/{FAIL_LIMIT}")
                    if fails >= FAIL_LIMIT:
                        break
        dead_ip = node["ip"]
        blacklist_ip(dead_ip)
        runtime["status"] = "down"
        runtime["failover"] = True
        kill_proc(proxy)
        kill_proc(ovpn)
        clear_routing(TABLE)
        time.sleep(1)


if __name__ == "__main__":
    main()
