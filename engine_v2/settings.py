"""Process configuration. Read only on the server."""
import os
from dataclasses import dataclass


@dataclass(frozen=True)
class ServerSettings:
    live_trading_enabled: bool = False
    order_type: str = "LIMIT"


def server_settings() -> ServerSettings:
    return ServerSettings(
        live_trading_enabled=os.environ.get("LIVE_TRADING_ENABLED", "false").lower() == "true",
        order_type=os.environ.get("DESK_ORDER_TYPE", "LIMIT").upper(),
    )
