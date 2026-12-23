from opendbc.car.structs import RadarData
from openpilot.selfdrive.car.card import radar_data_valid


def data(**errors):
  rr = RadarData()
  for k, v in errors.items():
    setattr(rr.errors, k, v)
  return rr


def test_blocked_radar_stays_valid():
  assert radar_data_valid(data())
  assert radar_data_valid(data(radarBlocked=True))


def test_real_errors_are_invalid():
  for k in ('canError', 'radarFault', 'wrongConfig', 'radarUnavailableTemporary'):
    assert not radar_data_valid(data(**{k: True}))
    assert not radar_data_valid(data(radarBlocked=True, **{k: True}))
