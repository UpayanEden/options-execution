"""Deterministic in-memory broker for isolated gateway development."""
from dataclasses import dataclass, replace
from decimal import Decimal
from types import MappingProxyType


@dataclass(frozen=True)
class FakeOrder:
    contract: str
    units: int
    price: Decimal
    status: str = "working"


def check_price(price):
    if not isinstance(price, Decimal) or not price.is_finite() or price <= 0:
        raise ValueError("Expected a positive decimal limit price")


class FakeBroker:
    def __init__(self):
        self._orders = {}

    @property
    def orders(self):
        return MappingProxyType(self._orders)

    def place_order(self, contract: str, units: int, price: Decimal) -> str:
        check_price(price)
        if not contract or type(units) is not int or units == 0:
            raise ValueError("Expected a contract and signed nonzero integer quantity")
        oid = f"SIM-{len(self._orders) + 1}"
        self._orders[oid] = FakeOrder(contract, units, price)
        return oid

    def _working(self, oid):
        order = self._orders.get(oid)
        if order is None or order.status != "working":
            raise ValueError("Unknown or terminal simulated order")
        return order

    def modify_order(self, oid: str, price: Decimal):
        check_price(price)
        self._orders[oid] = replace(self._working(oid), price=price)

    def cancel_order(self, oid: str):
        self._orders[oid] = replace(self._working(oid), status="cancelled")
