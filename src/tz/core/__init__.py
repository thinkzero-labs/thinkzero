"""Thinkzero v2 core exports, loaded on first use so a CLI call imports only the modules it needs."""
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .fleet import Fleet, State
    from .resources import DEFAULT_TTL_MS, RESOURCE_MODES, ResourceStore
    from .seats import Seat
    from .sync import BatchPoolRules, CollisionRules, Rules, StandingRules, TournamentRules, stamp
    from .types import Busy, Caller, Refused

_HOME = {"Fleet": "fleet", "State": "fleet", "DEFAULT_TTL_MS": "resources", "RESOURCE_MODES": "resources", "ResourceStore": "resources", "Seat": "seats", "BatchPoolRules": "sync", "CollisionRules": "sync", "Rules": "sync", "StandingRules": "sync", "TournamentRules": "sync", "stamp": "sync", "Busy": "types", "Caller": "types", "Refused": "types"}
__all__ = sorted(_HOME)


def __getattr__(name: str) -> object:
    if name not in _HOME:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(__import__(f"{__name__}.{_HOME[name]}", fromlist=[name]), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted({*globals(), *__all__})
