#!/usr/bin/env python3
"""xnor: Wi-Fi roaming for long trips - while PARKED and without a working link home, try open networks that match a user allow-list,
test each one against home over Tailscale, keep the good ones and blacklist the bad ones (location aware).

Safety: acts only offroad (step() checks IsOffroad; the process runs always so it can save the last GPS fix
while driving), does nothing while the existing link home
works, never touches Wi-Fi profiles it did not create (ours are named 'roam-*'), and every failure just means "do nothing".
Config: /data/wifi_roam/config.json, state: /data/wifi_roam/state.json, log: /data/wifi_roam/roam.log. Toggle: param WifiRoamEnabled."""
import fnmatch
import json
import math
import os
import re
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime

from openpilot.cereal import messaging
from openpilot.common.params import Params
from openpilot.common.swaglog import cloudlog

ROAM_DIR = "/data/wifi_roam"
PROFILE_PREFIX = "roam-"
IFACE = "wlan0"
# open access points of devices (Chromecast/printer/camera setup modes), never an internet hotspot
IGNORE_SSID_PREFIXES = ("chromecast", "direct-", "hp-print", "dji-", "gopro")

DEFAULT_CONFIG = {
  "home_ip": "",              # Tailscale address of the machine at home that answers ping (required)
  "allow": [],                # SSID glob patterns that may be tried; EMPTY = try nothing
  "iperf_server": "",         # optional: iperf3 server at home for a short throughput test
  "max_loss_pct": 10.0,
  "min_mbps": 5.0,
  "ping_count": 15,
  "grace_s": 180,             # link must be down this long before scanning
  "retry_s": 600,             # wait between failed scan rounds
  "bad_ttl_days": 7,          # a blacklist entry expires after this long
  "max_tries_per_round": 4,
  "same_place_km": 1.5,
}


@dataclass
class Candidate:
  ssid: str
  bssid: str
  signal: int
  secure: bool


def split_terse(line: str) -> list[str]:
  """Split an `nmcli -t` line on unescaped ':' and unescape '\\:' and '\\\\'."""
  out, cur, i = [], "", 0
  while i < len(line):
    ch = line[i]
    if ch == "\\" and i + 1 < len(line):
      cur += line[i + 1]
      i += 2
    elif ch == ":":
      out.append(cur)
      cur = ""
      i += 1
    else:
      cur += ch
      i += 1
  out.append(cur)
  return out


def parse_scan(text: str) -> list[Candidate]:
  cands = []
  for line in text.splitlines():
    f = split_terse(line)
    if len(f) < 4 or not f[1]:
      continue   # hidden network or junk
    try:
      sig = int(f[3])
    except ValueError:
      sig = 0
    cands.append(Candidate(ssid=f[1], bssid=f[0].upper(), signal=sig, secure=bool(f[2].strip()) and f[2].strip() != "--"))
  return cands


def parse_ping(text: str) -> tuple[float, float]:
  """-> (loss_pct, avg_ms) from `ping` output; loss 100 if unparsable."""
  m = re.search(r"([\d.]+)% packet loss", text)
  loss = float(m.group(1)) if m else 100.0
  m = re.search(r"= [\d.]+/([\d.]+)/", text)
  return loss, float(m.group(1)) if m else 0.0


def km_between(a: tuple[float, float], b: tuple[float, float]) -> float:
  (la1, lo1), (la2, lo2) = a, b
  dla, dlo = math.radians(la2 - la1), math.radians(lo2 - lo1)
  h = math.sin(dla / 2) ** 2 + math.cos(math.radians(la1)) * math.cos(math.radians(la2)) * math.sin(dlo / 2) ** 2
  return 2 * 6371 * math.asin(min(1.0, math.sqrt(h)))


class Store:
  def __init__(self, path: str):
    self.path = path
    self.nets: dict[str, dict] = {}
    try:
      with open(path) as f:
        self.nets = json.load(f).get("nets", {})
    except (OSError, ValueError):
      pass

  def save(self) -> None:
    try:
      os.makedirs(os.path.dirname(self.path), exist_ok=True)
      with open(self.path + ".tmp", "w") as f:
        json.dump({"nets": self.nets}, f, indent=1)
      os.replace(self.path + ".tmp", self.path)
    except OSError:
      pass

  def record(self, c: Candidate, status: str, reason: str, loc, now: float, **extra) -> None:
    prev = self.nets.get(c.bssid, {})
    self.nets[c.bssid] = {"ssid": c.ssid, "status": status, "reason": reason, "ts": now,
                          "lat": loc[0] if loc else None, "lon": loc[1] if loc else None,
                          "fails": prev.get("fails", 0) + (1 if status == "bad" else 0), **extra}
    self.save()

  def is_blocked(self, c: Candidate, loc, now: float, ttl_days: float, same_place_km: float) -> bool:
    """Bad by BSSID, or bad under the same SSID within same_place_km (mesh / changing BSSIDs); expires after ttl."""
    for bssid, e in self.nets.items():
      if e.get("status") != "bad" or now - e.get("ts", 0) > ttl_days * 86400:
        continue
      if bssid == c.bssid:
        return True
      if e.get("ssid") == c.ssid and loc and e.get("lat") is not None and km_between(loc, (e["lat"], e["lon"])) <= same_place_km:
        return True
    return False

  def is_good(self, c: Candidate) -> bool:
    return self.nets.get(c.bssid, {}).get("status") == "good"


class NmcliNet:
  """Real network backend (nmcli). Only ever creates / deletes profiles named roam-*."""
  def _run(self, args: list[str], timeout: float) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout)

  def scan(self) -> list[Candidate]:
    r = self._run(["nmcli", "-t", "-f", "BSSID,SSID,SECURITY,SIGNAL", "dev", "wifi", "list", "ifname", IFACE, "--rescan", "yes"], 40)
    return parse_scan(r.stdout) if r.returncode == 0 else []

  def profile_name(self, c: Candidate) -> str:
    return f"{PROFILE_PREFIX}{c.ssid}-{c.bssid[-5:].replace(':', '')}"

  def connect(self, c: Candidate) -> bool:
    r = self._run(["nmcli", "--wait", "25", "dev", "wifi", "connect", c.ssid, "bssid", c.bssid, "ifname", IFACE, "name", self.profile_name(c)], 40)
    return r.returncode == 0

  def forget(self, c: Candidate) -> None:
    name = self.profile_name(c)
    if name.startswith(PROFILE_PREFIX):   # never delete anything we did not create
      self._run(["nmcli", "connection", "delete", "id", name], 15)


class SysProbe:
  def __init__(self, cfg: dict):
    self.cfg = cfg

  def link_ok(self) -> bool:
    r = subprocess.run(["ping", "-c", "2", "-W", "2", self.cfg["home_ip"]], capture_output=True, text=True, timeout=15)
    return r.returncode == 0

  def portal(self) -> str:
    """'ok' (204), 'portal' (redirect / login page), 'no_internet'."""
    r = subprocess.run(["curl", "-s", "-m", "8", "-o", "/dev/null", "-w", "%{http_code}", "http://connectivitycheck.gstatic.com/generate_204"],
                       capture_output=True, text=True, timeout=15)
    code = r.stdout.strip()
    if code == "204":
      return "ok"
    return "no_internet" if code in ("", "000") else "portal"

  def ping(self) -> tuple[float, float]:
    n = int(self.cfg["ping_count"])
    r = subprocess.run(["ping", "-c", str(n), "-i", "1", "-W", "2", self.cfg["home_ip"]], capture_output=True, text=True, timeout=n * 3 + 10)
    return parse_ping(r.stdout)

  def throughput(self) -> float | None:
    if not self.cfg.get("iperf_server"):
      return None
    try:
      r = subprocess.run(["iperf3", "-c", self.cfg["iperf_server"], "-t", "5", "-J"], capture_output=True, text=True, timeout=40)
      return json.loads(r.stdout)["end"]["sum_received"]["bits_per_second"] / 1e6
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired):
      return 0.0


def load_config(path: str = os.path.join(ROAM_DIR, "config.json")) -> dict:
  cfg = dict(DEFAULT_CONFIG)
  try:
    with open(path) as f:
      cfg.update(json.load(f))
  except (OSError, ValueError):
    pass
  return cfg


def wall_clock() -> float:
  """Epoch seconds for timestamps that are saved to disk (monotonic time resets at every boot)."""
  return datetime.now().timestamp()


def read_location(params: Params, sm=None):
  """Position as (lat, lon) or None. Live GPS fix first (nothing in this fork writes LastGPSPosition), saved param as fallback."""
  if sm is not None:
    try:
      sm.update(0)
      for svc in ("gpsLocationExternal", "gpsLocation"):
        g = sm[svc]
        if sm.seen[svc] and g.hasFix and (g.latitude or g.longitude):
          return (float(g.latitude), float(g.longitude))
    except Exception:
      pass
  try:
    j = json.loads(params.get("LastGPSPosition") or "{}")
    return (float(j["latitude"]), float(j["longitude"]))
  except (ValueError, KeyError, TypeError):
    return None


class Roamer:
  def __init__(self, net, probe, store: Store, cfg: dict, offroad_fn, location_fn, now_fn=time.monotonic, wall_fn=wall_clock, log_fn=print):
    self.net, self.probe, self.store, self.cfg = net, probe, store, cfg
    self.offroad, self.location, self.now, self.wall, self.log = offroad_fn, location_fn, now_fn, wall_fn, log_fn
    self.down_since: float | None = None
    self.next_scan = 0.0

  def allowed(self, c: Candidate) -> bool:
    if c.ssid.lower().startswith(IGNORE_SSID_PREFIXES):
      return False
    return any(fnmatch.fnmatchcase(c.ssid, p) for p in self.cfg["allow"])

  def evaluate(self, c: Candidate) -> tuple[bool, str, dict]:
    """Test the network we are now connected to. -> (good, reason, details)"""
    p = self.probe.portal()
    if p != "ok":
      return False, p, {}
    loss, avg = self.probe.ping()
    if loss > self.cfg["max_loss_pct"]:
      return False, "ping_loss", {"loss": loss, "avg_ms": avg}
    mbps = self.probe.throughput()
    if mbps is not None and mbps < self.cfg["min_mbps"]:
      return False, "slow", {"loss": loss, "avg_ms": avg, "mbps": mbps}
    return True, "ok", {"loss": loss, "avg_ms": avg, **({"mbps": mbps} if mbps is not None else {})}

  def step(self) -> str:
    if not self.offroad() or not self.cfg["home_ip"] or not self.cfg["allow"]:
      self.down_since = None
      return "idle"
    now = self.now()
    if self.probe.link_ok():
      self.down_since = None
      return "link_ok"
    if self.down_since is None:
      self.down_since = now
    if now - self.down_since < self.cfg["grace_s"]:
      return "waiting"
    if now < self.next_scan:
      return "backoff"

    loc = self.location()
    wall = self.wall()
    cands = [c for c in self.net.scan() if not c.secure and self.allowed(c)
             and not self.store.is_blocked(c, loc, wall, self.cfg["bad_ttl_days"], self.cfg["same_place_km"])]
    cands.sort(key=lambda c: (not self.store.is_good(c), -c.signal))
    for c in cands[: self.cfg["max_tries_per_round"]]:
      self.log(f"trying {c.ssid} ({c.bssid}, signal {c.signal})")
      if not self.net.connect(c):
        self.store.record(c, "bad", "connect_failed", loc, wall)
        self.net.forget(c)
        self.log(f"BAD {c.ssid} ({c.bssid}): connect_failed")
        continue
      good, reason, det = self.evaluate(c)
      if good:
        self.store.record(c, "good", "ok", loc, wall, **det)
        self.log(f"GOOD {c.ssid} ({c.bssid}): {det}")
        self.down_since = None
        return f"good:{c.ssid}"
      self.store.record(c, "bad", reason, loc, wall, **det)
      self.net.forget(c)   # deleting the profile stops NetworkManager from auto-connecting to it again
      self.log(f"BAD {c.ssid} ({c.bssid}): {reason} {det}")
    self.next_scan = now + self.cfg["retry_s"]
    return "none"


def main() -> None:
  params = Params()
  os.makedirs(ROAM_DIR, exist_ok=True)

  def log(msg: str) -> None:
    cloudlog.info(f"wifi_roam: {msg}")
    try:
      with open(os.path.join(ROAM_DIR, "roam.log"), "a") as f:
        f.write(f"{time.strftime('%F %T')} {msg}\n")
    except OSError:
      pass

  sm = messaging.SubMaster(["gpsLocationExternal", "gpsLocation"])
  cfg = load_config()
  store = Store(os.path.join(ROAM_DIR, "state.json"))
  roamer = Roamer(NmcliNet(), SysProbe(cfg), store, cfg,
                  offroad_fn=lambda: params.get_bool("IsOffroad") and params.get_bool("WifiRoamEnabled"),
                  location_fn=lambda: read_location(params, sm), log_fn=log)
  last_save = -1e9
  while True:
    try:
      # GPS only runs while driving, so remember the last fix then (read back when parked, see read_location)
      if not params.get_bool("IsOffroad") and time.monotonic() - last_save >= 120:
        loc = read_location(params, sm)
        if loc is not None:
          params.put("LastGPSPosition", json.dumps({"latitude": loc[0], "longitude": loc[1]}))
          last_save = time.monotonic()
      roamer.step()
    except Exception as e:   # never crash-loop: log and carry on
      log(f"error: {e!r}")
    time.sleep(10)


if __name__ == "__main__":
  main()
