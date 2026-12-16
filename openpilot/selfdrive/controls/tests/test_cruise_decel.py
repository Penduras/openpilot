import numpy as np

from openpilot.selfdrive.controls.lib.longitudinal_planner import A_CRUISE_MIN


def test_set_speed_drop_brakes():
  # xnor: a merge from comma upstream must not silently bring back the -0.5 limit
  assert np.isclose(A_CRUISE_MIN, -1.2)
