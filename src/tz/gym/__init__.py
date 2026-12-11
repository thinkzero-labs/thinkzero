"""CoordGym v2 and multi-arm benchmark ablation exports."""

from .scenarios import SCENARIOS, run_scenario

__all__ = ["ARMS", "SCENARIOS", "run_ablation", "run_arm_trial", "run_scenario"]


def __getattr__(name: str):
    if name not in ("ARMS", "run_ablation", "run_arm_trial"):
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from .ablation import ARMS, run_ablation, run_arm_trial

    globals().update(ARMS=ARMS, run_ablation=run_ablation, run_arm_trial=run_arm_trial)
    return globals()[name]
