import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from reachy_wake_app.state_machine import WakeSleepStateMachine as SM


def test_wake_from_asleep():
    sm = SM("asleep", cooldown_s=3)
    d = sm.handle("wake", 0.0)
    assert (d.action, sm.state) == ("wake", "awake")


def test_sleep_while_asleep_ignored():
    sm = SM("asleep")
    d = sm.handle("sleep", 0.0)
    assert d.action == "ignore" and d.reason == "ignored_already_asleep" and sm.state == "asleep"


def test_wake_while_awake_ignored():
    sm = SM("awake")
    d = sm.handle("wake", 10.0)
    assert d.action == "ignore" and d.reason == "ignored_already_awake"


def test_full_cycle_and_cooldown():
    sm = SM("asleep", cooldown_s=3)
    assert sm.handle("wake", 0).action == "wake"
    assert sm.handle("sleep", 1.0).reason == "ignored_cooldown"
    assert sm.handle("wake", 2.0).reason == "ignored_cooldown"
    assert sm.handle("sleep", 3.5).action == "sleep" and sm.state == "asleep"
    assert sm.handle("sleep", 4.0).reason == "ignored_cooldown"
    assert sm.handle("wake", 7.0).action == "wake" and sm.state == "awake"


def test_external_sync():
    sm = SM("asleep")
    sm.set_state("awake")  # antenna touch woke the robot
    assert sm.handle("wake", 0).reason == "ignored_already_awake"
    assert sm.handle("sleep", 0).action == "sleep"
