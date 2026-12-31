"""Who is calling: the one dataclass every core call takes. `types` hands it out on first use."""
from dataclasses import dataclass

from .types import RIGHTS, SYSTEM

@dataclass(frozen=True, slots=True)
class Caller:
    agent: str; seat: str | None = None; role: str | None = None; program: bool = False; rights: frozenset[str] = frozenset()
    def may(self, right: str) -> bool: return self.program or right in self.rights

PROGRAM_CALLER = Caller(SYSTEM, program=True, rights=frozenset(RIGHTS))
