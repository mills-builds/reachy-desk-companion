"""Wake/sleep state machine (pure logic, no I/O; unit-tested).

asleep --"Hey Reachy"--> awake --"go to sleep reachy" / "reachy, go to sleep"--> asleep
- wake detections while awake are ignored; sleep detections while asleep are ignored.
- after any action, all detections are ignored for cooldown_s (covers the motion and its sounds).
"""
from dataclasses import dataclass

ASLEEP = "asleep"
AWAKE = "awake"


@dataclass
class Decision:
    detection: str      # "wake" or "sleep"
    action: str         # "wake", "sleep" or "ignore"
    reason: str         # acted | ignored_already_awake | ignored_already_asleep | ignored_cooldown


class WakeSleepStateMachine:
    def __init__(self, initial_state: str = ASLEEP, cooldown_s: float = 3.0):
        if initial_state not in (ASLEEP, AWAKE):
            raise ValueError(initial_state)
        self.state = initial_state
        self.cooldown_s = cooldown_s
        self.cooldown_until = float("-inf")

    def set_state(self, state: str) -> None:
        """Sync with the robot (e.g. someone woke it by antenna touch)."""
        if state in (ASLEEP, AWAKE):
            self.state = state

    def handle(self, detection: str, now: float) -> Decision:
        if detection not in ("wake", "sleep"):
            raise ValueError(detection)
        if now < self.cooldown_until:
            return Decision(detection, "ignore", "ignored_cooldown")
        if detection == "wake":
            if self.state == AWAKE:
                return Decision(detection, "ignore", "ignored_already_awake")
            self.state = AWAKE
            self.cooldown_until = now + self.cooldown_s
            return Decision(detection, "wake", "acted")
        if self.state == ASLEEP:
            return Decision(detection, "ignore", "ignored_already_asleep")
        self.state = ASLEEP
        self.cooldown_until = now + self.cooldown_s
        return Decision(detection, "sleep", "acted")
