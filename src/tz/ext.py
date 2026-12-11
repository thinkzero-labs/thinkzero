"""Universal Thinkzero v2.1 extension protocol (`tz.ext`) and zero-dependency starter packs."""
from __future__ import annotations
from dataclasses import dataclass, field
from typing import Any, Callable


@dataclass(frozen=True, slots=True)
class PolicySpec:
    scope: str
    mode: str = "advisory"
    capacity: int = 1
    default_ttl_ms: int = 120_000


@dataclass(frozen=True, slots=True)
class ExtensionPack:
    name: str
    schemes: tuple[str, ...]
    default_policies: tuple[PolicySpec, ...] = ()
    extract_etag: Callable[[str], str | None] | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def matches(self, scope: str) -> bool:
        return any(scope.startswith(f"{s}://") for s in self.schemes) or ("://" not in scope and "file" in self.schemes)

    def install(self, fleet: Any, *, board: str | None = None) -> list[dict[str, Any]]:
        return [fleet.resource_policy(p.scope, mode=p.mode, capacity=p.capacity, default_ttl_ms=p.default_ttl_ms, board=board) for p in self.default_policies]


CODE_PACK = ExtensionPack(
    name="tz-code",
    schemes=("file", "symbol", "branch"),
    default_policies=(
        PolicySpec("file://", mode="advisory", default_ttl_ms=120_000),
        PolicySpec("branch://main", mode="exclusive", default_ttl_ms=300_000),
    ),
    metadata={"domain": "software-engineering"},
)

RESEARCH_PACK = ExtensionPack(
    name="tz-research",
    schemes=("gpu", "dataset", "experiment", "artifact"),
    default_policies=(
        PolicySpec("gpu://", mode="exclusive", default_ttl_ms=600_000),
        PolicySpec("dataset://", mode="advisory", default_ttl_ms=300_000),
        PolicySpec("experiment://", mode="quota", capacity=2, default_ttl_ms=600_000),
    ),
    metadata={"domain": "ml-research-and-rl"},
)

DATA_PACK = ExtensionPack(
    name="tz-data",
    schemes=("table", "pipeline", "model"),
    default_policies=(
        PolicySpec("table://", mode="advisory", default_ttl_ms=180_000),
        PolicySpec("pipeline://", mode="exclusive", default_ttl_ms=600_000),
    ),
    metadata={"domain": "data-engineering"},
)

OPS_PACK = ExtensionPack(
    name="tz-ops",
    schemes=("deploy", "env", "secret"),
    default_policies=(
        PolicySpec("deploy://", mode="exclusive", default_ttl_ms=300_000),
        PolicySpec("env://prod", mode="exclusive", default_ttl_ms=300_000),
    ),
    metadata={"domain": "operations-and-releases"},
)

BUILTIN_PACKS: dict[str, ExtensionPack] = {p.name: p for p in (CODE_PACK, RESEARCH_PACK, DATA_PACK, OPS_PACK)}


class PackRegistry:
    def __init__(self, packs: tuple[ExtensionPack, ...] = ()) -> None:
        self._packs: dict[str, ExtensionPack] = {p.name: p for p in (packs or tuple(BUILTIN_PACKS.values()))}

    def register(self, pack: ExtensionPack) -> None:
        self._packs[pack.name] = pack

    def resolve(self, scope: str) -> ExtensionPack | None:
        return next((p for p in self._packs.values() if p.matches(scope)), None)

    def install_all(self, fleet: Any, names: tuple[str, ...] | None = None, *, board: str | None = None) -> list[dict[str, Any]]:
        chosen = [self._packs[n] for n in (names if names is not None else tuple(self._packs))]
        return [res for p in chosen for res in p.install(fleet, board=board)]
