"""Risk policy: the code, not the model, decides what needs permission."""

from __future__ import annotations

from ares.agentloop.models import AutonomyMode, PolicyDecision, Risk


class RiskPolicy:
    """Classify tool invocations by risk tier and autonomy mode.

    - observe:    only R0 reads run; everything else is denied.
    - assisted:   R0 automatic; R1 confirmed once per run; R2/R3 per action.
    - autonomous: R0+R1 automatic; R2/R3 still confirmed per action.
    R3 is never automatic in any mode.
    """

    def __init__(self, mode: AutonomyMode = AutonomyMode.ASSISTED) -> None:
        self.mode = mode
        self._r1_approved_for_run = False

    def decide(self, risk: Risk) -> PolicyDecision:
        if risk is Risk.R0_READ:
            return PolicyDecision.ALLOW
        if self.mode is AutonomyMode.OBSERVE:
            return PolicyDecision.DENY
        if risk is Risk.R1_REVERSIBLE:
            if self.mode is AutonomyMode.AUTONOMOUS or self._r1_approved_for_run:
                return PolicyDecision.ALLOW
            return PolicyDecision.CONFIRM
        # R2 and R3 always confirm, in every mode that allows mutation.
        return PolicyDecision.CONFIRM

    def note_confirmation(self, risk: Risk, approved: bool) -> None:
        """Remember a run-scoped R1 approval (assisted mode)."""

        if approved and risk is Risk.R1_REVERSIBLE:
            self._r1_approved_for_run = True
