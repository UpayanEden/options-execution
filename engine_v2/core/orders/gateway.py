"""Phase 1 gateway. Only the local simulation adapter is available."""
from decimal import Decimal

from engine_v2.core.broker.fake import FakeBroker
from engine_v2.settings import server_settings


class TradingDisabled(PermissionError):
    pass


class OrderGateway:
    def __init__(self, broker: FakeBroker):
        if type(broker) is not FakeBroker:
            raise TypeError("Phase 1 accepts only the in-memory fake broker")
        self._paper = broker

    def _broker_for(self, mode: str) -> FakeBroker:
        if mode == "live":
            if not server_settings().live_trading_enabled:
                raise TradingDisabled("Live trading is disabled on the server")
            raise TradingDisabled("No live adapter is installed")
        if mode != "paper":
            raise ValueError("Unknown execution mode")
        return self._paper

    def submit(self, mode: str, contract: str, units: int, price: Decimal) -> str:
        return self._broker_for(mode).place_order(contract, units, price)

    def amend(self, mode: str, order_id: str, price: Decimal):
        self._broker_for(mode).modify_order(order_id, price)

    def cancel(self, mode: str, order_id: str):
        self._broker_for(mode).cancel_order(order_id)
