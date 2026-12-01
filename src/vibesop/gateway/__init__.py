"""VibeSOP local companion gateway server for Magpie and external agent harnesses."""

from vibesop.gateway.server import (
    DEFAULT_HOST,
    DEFAULT_PORT,
    GatewayState,
    create_app,
    validate_bind_host,
)

__all__ = [
    "DEFAULT_HOST",
    "DEFAULT_PORT",
    "GatewayState",
    "create_app",
    "validate_bind_host",
]
