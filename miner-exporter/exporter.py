#!/usr/bin/env python3
"""Avalon Nano 3S -> Prometheus (avalon_*). Each scrape asks the miner's cgminer API (TCP 4028) for `summary` and `estats`.

Read commands only: the API has no login, and others can change settings or reboot the miner. `pools` is never asked
for (it holds the wallet), and the serial and MAC in the replies are never exported.
The miner is on Wi-Fi and drops out for seconds at a time, so each query gets a second try; if that fails the scrape
returns only avalon_up 0, never old numbers.

With CKPOOL_ADDRESS set, a background thread also asks solo.ckpool.org for the address's best share ever and
mempool.space for the network difficulty (ckpool_*): a best share at or above the difficulty is a block. That still
works when the miner is unreachable. The address is never exported or logged.
"""
import json, os, re, socket, sys, threading, time, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOST = os.environ.get("MINER_HOST", "192.168.0.235")
PORT = int(os.environ.get("MINER_PORT", "4028"))
LISTEN = int(os.environ.get("LISTEN_PORT", "9402"))
TIMEOUT = float(os.environ.get("MINER_TIMEOUT", "3"))
CK_ADDRESS = os.environ.get("CKPOOL_ADDRESS", "").strip().split(".")[0]      # without any .worker suffix
CK_STATS = os.environ.get("CKPOOL_STATS_URL", "https://raw.stats.ckpool.org/users/")
CK_DIFF = os.environ.get("DIFFICULTY_URL", "https://mempool.space/api/v1/mining/hashrate/3d")
CK_EVERY = int(os.environ.get("CKPOOL_INTERVAL", "300"))
pool = {}                                                                    # name -> (value, time read)


def ask(cmd):
    assert cmd in ("summary", "estats")
    for attempt in (1, 2):
        try:
            with socket.create_connection((HOST, PORT), timeout=TIMEOUT) as s:
                s.sendall(cmd.encode())
                buf, end = b"", time.monotonic() + TIMEOUT
                while time.monotonic() < end and (chunk := s.recv(4096)):
                    buf += chunk
                    if b"\0" in chunk:
                        break
            text = buf.decode("utf-8", "replace")
            if not text.startswith("STATUS=S"):
                raise ValueError(f"unexpected reply to {cmd}: {text[:60]!r}")
            return text
        except (OSError, ValueError):
            if attempt == 2:
                raise


def get_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "homelab-miner-exporter"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.load(resp)


def poll_pool():
    while True:
        for name, url, key in (("ckpool_best_share_ever", CK_STATS + CK_ADDRESS, "bestever"),
                               ("bitcoin_network_difficulty", CK_DIFF, "currentDifficulty")):
            try:
                pool[name] = (float(get_json(url)[key]), time.monotonic())
            except Exception as e:                                           # type only: the text could hold the address
                print(f"{name} read failed: {type(e).__name__} {getattr(e, 'code', '')}", file=sys.stderr, flush=True)
        time.sleep(CK_EVERY)


def pool_metrics():
    if not CK_ADDRESS:
        return []
    fresh = {k: v for k, (v, t) in list(pool.items()) if time.monotonic() - t < 4 * CK_EVERY}
    return [("ckpool_up", "gauge", "", int("ckpool_best_share_ever" in fresh and "bitcoin_network_difficulty" in fresh))] + [
        (k, "gauge", "", v) for k, v in fresh.items()]


def collect():
    fields = dict(p.split("=", 1) for p in re.split(r"[,|]", ask("summary")) if "=" in p)
    mm = dict(re.findall(r"(\w+)\[([^\]]*)\]", ask("estats")))
    m = [("avalon_uptime_seconds", "gauge", "", float(fields["Elapsed"]))]
    for win, key in (("1m", "MHS 1m"), ("15m", "MHS 15m"), ("total", "MHS av")):
        m.append(("avalon_hashrate_ths", "gauge", f'window="{win}"', round(float(fields[key]) / 1e6, 4)))
    for name, key in (("accepted_shares", "Accepted"), ("rejected_shares", "Rejected"), ("hardware_errors", "Hardware Errors")):
        m.append((f"avalon_{name}_total", "counter", "", float(fields[key])))
    if "Found Blocks" in fields:
        m.append(("avalon_found_blocks_total", "counter", "", float(fields["Found Blocks"])))
    if "Best Share" in fields:                                   # since the miner last started
        m.append(("avalon_best_share", "gauge", "", float(fields["Best Share"])))
    for sensor, key in (("outlet", "OTemp"), ("chip_max", "TMax"), ("chip_avg", "TAvg"), ("chip_target", "TarT")):
        if key in mm and float(mm[key]) > -100:                 # -273 = no such sensor
            m.append(("avalon_temp_celsius", "gauge", f'sensor="{sensor}"', float(mm[key])))
    if "Fan1" in mm:
        m.append(("avalon_fan_rpm", "gauge", "", float(mm["Fan1"])))
    if "FanR" in mm:
        m.append(("avalon_fan_percent", "gauge", "", float(mm["FanR"].rstrip("%"))))
    if len(ps := mm.get("PS", "").split()) >= 7:                 # last field: watts, by the miner's own reckoning
        m.append(("avalon_power_watts", "gauge", "", float(ps[6])))
    if "PING" in mm:
        m.append(("avalon_pool_ping_ms", "gauge", "", float(mm["PING"])))
    if "WORKMODE" in mm:
        m.append(("avalon_work_mode", "gauge", "", float(mm["WORKMODE"])))
    return m


def render():
    try:
        m = [("avalon_up", "gauge", "", 1)] + collect()
    except Exception as e:
        print(f"miner read failed: {e}", file=sys.stderr, flush=True)
        m = [("avalon_up", "gauge", "", 0)]
    m += pool_metrics()
    lines, seen = [], set()
    for name, kind, labels, val in m:
        if name not in seen:
            seen.add(name)
            lines.append(f"# TYPE {name} {kind}")
        lines.append(f"{name}{{{labels}}} {val}" if labels else f"{name} {val}")
    return "\n".join(lines) + "\n"


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/metrics":
            self.send_error(404)
            return
        body = render().encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    if CK_ADDRESS:
        threading.Thread(target=poll_pool, daemon=True).start()
    ThreadingHTTPServer(("", LISTEN), Handler).serve_forever()
