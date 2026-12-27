#!/usr/bin/env python3
"""Avalon Nano 3S -> Prometheus (avalon_*). Each scrape asks the miner's cgminer API (TCP 4028) for `summary` and `estats`.

Read commands only: the API has no login, and others can change settings or reboot the miner. `pools` is never asked
for (it holds the wallet), and the serial and MAC in the replies are never exported.
The miner is on Wi-Fi and drops out for seconds at a time, so each query gets a second try; if that fails the scrape
returns only avalon_up 0, never old numbers.
"""
import os, re, socket, sys, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOST = os.environ.get("MINER_HOST", "192.168.0.235")
PORT = int(os.environ.get("MINER_PORT", "4028"))
LISTEN = int(os.environ.get("LISTEN_PORT", "9402"))
TIMEOUT = float(os.environ.get("MINER_TIMEOUT", "3"))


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


def collect():
    fields = dict(p.split("=", 1) for p in re.split(r"[,|]", ask("summary")) if "=" in p)
    mm = dict(re.findall(r"(\w+)\[([^\]]*)\]", ask("estats")))
    m = [("avalon_uptime_seconds", "gauge", "", float(fields["Elapsed"]))]
    for win, key in (("1m", "MHS 1m"), ("15m", "MHS 15m"), ("total", "MHS av")):
        m.append(("avalon_hashrate_ths", "gauge", f'window="{win}"', round(float(fields[key]) / 1e6, 4)))
    for name, key in (("accepted_shares", "Accepted"), ("rejected_shares", "Rejected"), ("hardware_errors", "Hardware Errors")):
        m.append((f"avalon_{name}_total", "counter", "", float(fields[key])))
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
    ThreadingHTTPServer(("", LISTEN), Handler).serve_forever()
