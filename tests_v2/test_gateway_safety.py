import ast
from decimal import Decimal
from pathlib import Path

import pytest

from engine_v2.core.broker.fake import FakeBroker
from engine_v2.core.orders.gateway import OrderGateway, TradingDisabled
from engine_v2.settings import server_settings


@pytest.mark.parametrize("raw", [None, "", "false", "yes", "1", "invalid"])
def test_server_default_denies_every_live_operation(monkeypatch, raw):
    if raw is None:
        monkeypatch.delenv("LIVE_TRADING_ENABLED", raising=False)
    else:
        monkeypatch.setenv("LIVE_TRADING_ENABLED", raw)
    broker = FakeBroker()
    gateway = OrderGateway(broker)
    assert not server_settings().live_trading_enabled
    for operation, args in [(gateway.submit, ("DEMO01", 3, Decimal("10.00"))),
                            (gateway.amend, ("unknown", Decimal("11.00"))),
                            (gateway.cancel, ("unknown",))]:
        with pytest.raises(TradingDisabled):
            operation("live", *args)
    assert broker.orders == {}


def test_paper_operations_and_invalid_mode():
    fake = FakeBroker()
    gateway = OrderGateway(fake)
    with pytest.raises(ValueError):
        gateway.submit("other", "DEMO01", 2, Decimal("15"))
    oid = gateway.submit("paper", "DEMO01", 2, Decimal("15"))
    gateway.amend("paper", oid, Decimal("16"))
    assert fake.orders[oid].price == Decimal("16")
    gateway.cancel("paper", oid)
    assert fake.orders[oid].status == "cancelled"
    with pytest.raises(ValueError):
        gateway.amend("paper", oid, Decimal("17"))
    with pytest.raises(TypeError):
        OrderGateway(object())


def test_no_engine_broker_order_calls_outside_gateway():
    root = Path(__file__).resolve().parents[1] / "engine_v2"
    violations = []
    for path in root.rglob("*.py"):
        if path.relative_to(root).as_posix() == "core/orders/gateway.py":
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Attribute) and node.attr in {
                "place_order", "place_order_from_model", "modify_order", "cancel_order"
            }:
                violations.append((path.name, node.lineno))
        assert "kiteconnect" not in path.read_text()
    assert violations == []
