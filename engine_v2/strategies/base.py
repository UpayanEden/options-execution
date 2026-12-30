"""Strategy output contains instructions for the gateway, without any I/O capability."""
from dataclasses import dataclass
from typing import Protocol

from engine_v2.core.orders.plan import Leg


@dataclass(frozen=True)
class Decision:
    operation: str
    legs: tuple[Leg, ...]
    reason: str


class Strategy(Protocol):
    meta: dict
    settings_schema: dict

    def data_requirements(self) -> tuple[str, ...]: ...
    def evaluate(self, ctx) -> tuple[Decision, ...]: ...
