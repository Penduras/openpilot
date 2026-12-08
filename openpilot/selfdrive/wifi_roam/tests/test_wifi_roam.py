import json

from openpilot.selfdrive.wifi_roam.wifi_roam import Candidate, Roamer, Store, DEFAULT_CONFIG, parse_scan, parse_ping, split_terse, km_between

HOME = (58.85, 5.73)
FAR = (59.91, 10.75)


class FakeNet:
  def __init__(self, cands):
    self.cands, self.connected, self.forgotten, self.scans = cands, [], [], 0

  def scan(self):
    self.scans += 1
    return list(self.cands)

  def connect(self, c):
    self.connected.append(c.bssid)
    return c.ssid != "NOCONNECT"

  def forget(self, c):
    self.forgotten.append(c.bssid)


class FakeProbe:
  """results keyed by the bssid we are currently 'connected' to (set by the test via net.connected[-1])"""
  def __init__(self, net, results, link=False):
    self.net, self.results, self.link = net, results, link

  def cur(self):
    return self.results[self.net.connected[-1]]

  def link_ok(self):
    return self.link

  def portal(self):
    return self.cur().get("portal", "ok")

  def ping(self):
    return self.cur().get("loss", 0.0), self.cur().get("avg", 30.0)

  def throughput(self):
    return self.cur().get("mbps")


class Clock:
  def __init__(self):
    self.t = 1_000_000.0

  def __call__(self):
    return self.t


def make(cands, results, tmp_path, allow=("TEST-*",), loc=HOME, offroad=True, cfg_over=None, link=False):
  cfg = {**DEFAULT_CONFIG, "home_ip": "100.1.1.1", "allow": list(allow), **(cfg_over or {})}
  net = FakeNet(cands)
  clock = Clock()
  r = Roamer(net, FakeProbe(net, results, link), Store(str(tmp_path / "state.json")), cfg,
             offroad_fn=lambda: offroad, location_fn=lambda: loc, now_fn=clock, wall_fn=clock, log_fn=lambda m: None)
  return r, net, clock


def down_and_wait(r, clock):
  assert r.step() == "waiting"          # link just went down
  clock.t += r.cfg["grace_s"] + 1       # grace period passes


def test_parsing():
  assert split_terse(r"AA\:BB\:CC:My\:Net:WPA2:55") == ["AA:BB:CC", "My:Net", "WPA2", "55"]
  c = parse_scan("AA\\:BB\\:CC\\:DD\\:EE\\:FF:TEST-open::71\n11\\:22\\:33\\:44\\:55\\:66:TEST-sec:WPA2:80\n::WPA2:10\n")
  assert [(x.ssid, x.secure, x.signal) for x in c] == [("TEST-open", False, 71), ("TEST-sec", True, 80)]
  assert parse_ping("15 packets transmitted, 14 received, 6.66667% packet loss\nrtt min/avg/max/mdev = 20.1/31.5/50.0/4.2 ms") == (6.66667, 31.5)
  assert parse_ping("garbage") == (100.0, 0.0)
  assert 290 < km_between(HOME, FAR) < 330


def test_good_network_is_kept(tmp_path):
  c = Candidate("TEST-good", "AA:00:00:00:00:01", 70, False)
  r, net, clock = make([c], {c.bssid: {"loss": 0.0}}, tmp_path)
  down_and_wait(r, clock)
  assert r.step() == "good:TEST-good"
  assert net.forgotten == []                       # profile stays, NM may reuse it
  assert r.store.nets[c.bssid]["status"] == "good"


def test_no_internet_network_is_blacklisted_and_not_retried(tmp_path):
  bad = Candidate("TEST-nonet", "AA:00:00:00:00:02", 80, False)
  r, net, clock = make([bad], {bad.bssid: {"portal": "no_internet"}}, tmp_path)
  down_and_wait(r, clock)
  assert r.step() == "none"
  assert net.forgotten == [bad.bssid]              # profile deleted so NM cannot auto-connect again
  assert r.store.nets[bad.bssid]["reason"] == "no_internet"
  clock.t += r.cfg["retry_s"] + 1
  assert r.step() == "none" and net.connected == [bad.bssid]   # scanned again, but did not try it again


def test_captive_portal_and_packet_loss_and_slow(tmp_path):
  p = Candidate("TEST-portal", "AA:00:00:00:00:03", 90, False)
  l = Candidate("TEST-lossy", "AA:00:00:00:00:04", 80, False)
  s = Candidate("TEST-slow", "AA:00:00:00:00:05", 70, False)
  res = {p.bssid: {"portal": "portal"}, l.bssid: {"loss": 40.0}, s.bssid: {"loss": 0.0, "mbps": 1.2}}
  r, net, clock = make([p, l, s], res, tmp_path)
  down_and_wait(r, clock)
  assert r.step() == "none"
  assert [r.store.nets[x.bssid]["reason"] for x in (p, l, s)] == ["portal", "ping_loss", "slow"]


def test_secured_and_non_allowed_networks_are_never_tried(tmp_path):
  sec = Candidate("TEST-secure", "AA:00:00:00:00:06", 95, True)
  other = Candidate("Someones-Open-Wifi", "AA:00:00:00:00:07", 90, False)
  r, net, clock = make([sec, other], {}, tmp_path)
  down_and_wait(r, clock)
  assert r.step() == "none" and net.connected == []


def test_empty_allow_list_does_nothing(tmp_path):
  c = Candidate("TEST-good", "AA:00:00:00:00:01", 70, False)
  r, net, clock = make([c], {c.bssid: {}}, tmp_path, allow=())
  assert r.step() == "idle" and net.scans == 0


def test_never_acts_while_driving_or_when_link_ok(tmp_path):
  c = Candidate("TEST-good", "AA:00:00:00:00:01", 70, False)
  r, net, clock = make([c], {c.bssid: {}}, tmp_path, offroad=False)
  clock.t += 10_000
  assert r.step() == "idle" and net.scans == 0     # driving: no scan, no connect
  r2, net2, clock2 = make([c], {c.bssid: {}}, tmp_path, link=True)
  clock2.t += 10_000
  assert r2.step() == "link_ok" and net2.scans == 0  # working link home: leave it alone


def test_grace_period_and_backoff(tmp_path):
  c = Candidate("TEST-nonet", "AA:00:00:00:00:02", 80, False)
  r, net, clock = make([c], {c.bssid: {"portal": "no_internet"}}, tmp_path)
  assert r.step() == "waiting"
  clock.t += 60
  assert r.step() == "waiting" and net.scans == 0  # still inside the grace period
  clock.t += 200
  assert r.step() == "none" and net.scans == 1
  clock.t += 5
  assert r.step() == "backoff" and net.scans == 1  # retry_s not over yet


def test_connect_failure_counts_as_bad(tmp_path):
  c = Candidate("NOCONNECT", "AA:00:00:00:00:08", 80, False)
  r, net, clock = make([c], {}, tmp_path, allow=("NOCONNECT",))
  down_and_wait(r, clock)
  assert r.step() == "none" and r.store.nets[c.bssid]["reason"] == "connect_failed"


def test_known_good_is_tried_first_then_strongest(tmp_path):
  a = Candidate("TEST-a", "AA:00:00:00:00:0A", 90, False)
  b = Candidate("TEST-b", "AA:00:00:00:00:0B", 40, False)
  r, net, clock = make([a, b], {a.bssid: {"loss": 0.0}, b.bssid: {"loss": 0.0}}, tmp_path)
  r.store.record(b, "good", "ok", HOME, clock())   # b worked here before
  down_and_wait(r, clock)
  assert r.step() == "good:TEST-b" and net.connected == [b.bssid]


def test_same_ssid_elsewhere_is_not_blacklisted(tmp_path):
  here = Candidate("TEST-chain", "AA:00:00:00:01:01", 80, False)
  there = Candidate("TEST-chain", "AA:00:00:00:02:02", 80, False)   # same SSID, other access point, other city
  r, net, clock = make([here], {here.bssid: {"portal": "portal"}}, tmp_path)
  down_and_wait(r, clock)
  r.step()                                                          # blacklists 'here'
  st = r.store
  assert st.is_blocked(here, HOME, clock(), 7, 1.5)                 # same AP
  assert st.is_blocked(Candidate("TEST-chain", "AA:00:00:00:03:03", 80, False), HOME, clock(), 7, 1.5)   # same SSID, same place (AP changed)
  assert not st.is_blocked(there, FAR, clock(), 7, 1.5)             # same SSID in another city: allowed


def test_blacklist_expires(tmp_path):
  c = Candidate("TEST-x", "AA:00:00:00:00:09", 80, False)
  st = Store(str(tmp_path / "s.json"))
  st.record(c, "bad", "ping_loss", HOME, 1000.0)
  assert st.is_blocked(c, HOME, 1000.0 + 3600, 7, 1.5)
  assert not st.is_blocked(c, HOME, 1000.0 + 8 * 86400, 7, 1.5)


def test_state_is_persisted(tmp_path):
  c = Candidate("TEST-good", "AA:00:00:00:00:01", 70, False)
  st = Store(str(tmp_path / "s.json"))
  st.record(c, "good", "ok", HOME, 5.0, loss=0.0)
  assert json.load(open(tmp_path / "s.json"))["nets"][c.bssid]["status"] == "good"
  assert Store(str(tmp_path / "s.json")).is_good(c)


def test_device_ssids_are_ignored(tmp_path):
  r, net, clock = make([], {}, tmp_path, allow=("*",))
  assert not r.allowed(Candidate("Chromecast8846.b,", "AA:AA:AA:AA:AA:AA", 30, False))
  assert r.allowed(Candidate("WiFi4EU", "AA:AA:AA:AA:AA:AB", 30, False))
