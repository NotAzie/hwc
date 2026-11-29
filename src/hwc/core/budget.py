from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field

from ..errors import BudgetExhausted
from ..llm.base import Usage


@dataclass
class Budget:
    max_iterations: int
    token_cap: int
    wall_clock_s: float
    clock: Callable[[], float] = time.monotonic
    tokens_used: int = 0
    llm_calls: int = 0
    _t0: float = field(init=False, default=0.0)

    def __post_init__(self) -> None:
        self._t0 = self.clock()

    @property
    def elapsed(self) -> float:
        return self.clock() - self._t0

    def charge(self, usage: Usage) -> None:
        self.tokens_used += usage.total
        self.llm_calls += 1

    def check(self) -> None:
        if self.tokens_used >= self.token_cap:
            raise BudgetExhausted("token_cap")
        if self.elapsed >= self.wall_clock_s:
            raise BudgetExhausted("wall_clock")