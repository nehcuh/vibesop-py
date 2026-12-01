"""Magpie local LLM gateway discovery and provider integration.

Follows ``yetone/magpie``'s integration contract (``docs/integrating.md``):

- Reads ``port`` from ``$XDG_CONFIG_HOME/magpie/settings.json`` or
  ``~/.config/magpie/settings.json`` (defaulting to ``3425``).
- Probes ``GET http://127.0.0.1:<port>/api/hello`` with a short timeout and
  verifies ``{"name": "magpie", ...}``.
- Authenticates locally with ``Authorization: Bearer magpie-vibesop`` so
  Magpie attributes VibeSOP triage calls cleanly under ``vibesop`` in Usage.
- Selects a lightweight/fast chat model from ``GET /v1/models`` unless
  ``VIBE_MAGPIE_MODEL`` is explicitly set.

All network and filesystem probes are strictly fail-open and bounded by short
timeouts so environments without Magpie pay near-zero overhead.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from vibesop.llm.base import LLMProvider
from vibesop.llm.models import OPENAI_DEFAULT_MODEL
from vibesop.llm.openai import OpenAIProvider
from vibesop.llm.span_wrapped import SpanWrappedProvider

logger = logging.getLogger(__name__)

MAGPIE_DEFAULT_PORT = 3425
MAGPIE_APP_API_KEY = "magpie-vibesop"
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_FAST_MODEL_HINTS = (
    "haiku",
    "mini",
    "flash",
    "nano",
    "fast",
    "lite",
    "deepseek-chat",
    "glm-4-flash",
    "qwen-turbo",
)

__all__ = [
    "MAGPIE_APP_API_KEY",
    "MAGPIE_DEFAULT_PORT",
    "create_magpie_provider",
    "discover_magpie_base_url",
    "pick_magpie_triage_model",
    "read_magpie_port",
]


def _is_safe_magpie_url(url: str, *, allow_remote: bool = False) -> bool:
    """Validate that a Magpie URL uses http(s) and points to loopback unless opted in."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False
    if allow_remote:
        return True
    return host in _LOOPBACK_HOSTS


def _magpie_settings_path() -> Path:
    xdg = os.getenv("XDG_CONFIG_HOME", "").strip()
    if xdg:
        return Path(xdg) / "magpie" / "settings.json"
    return Path.home() / ".config" / "magpie" / "settings.json"


def read_magpie_port(settings_path: Path | None = None) -> int:
    """Read Magpie's configured local port from settings.json, defaulting to 3425."""
    path = settings_path or _magpie_settings_path()
    try:
        if not path.is_file():
            return MAGPIE_DEFAULT_PORT
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            port = data.get("port")
            if isinstance(port, int) and not isinstance(port, bool) and 1 <= port <= 65535:
                return port
    except (OSError, ValueError, TypeError) as exc:
        logger.debug("Magpie settings read skipped (%s): %s", path, exc)
    return MAGPIE_DEFAULT_PORT


def discover_magpie_base_url(
    *,
    timeout: float = 0.5,
    settings_path: Path | None = None,
) -> str | None:
    """Discover a live local Magpie OpenAI-compatible base URL (``.../v1``).

    Returns ``None`` if Magpie is not running, unreachable within *timeout*,
    or responds with a non-Magpie payload.
    """
    explicit = os.getenv("VIBE_MAGPIE_URL", "").strip().rstrip("/")
    allow_remote = os.getenv("VIBE_MAGPIE_ALLOW_REMOTE", "").strip() == "1"
    if explicit:
        if not _is_safe_magpie_url(explicit, allow_remote=allow_remote):
            logger.warning("Ignoring unsafe VIBE_MAGPIE_URL=%r (non-loopback)", explicit)
            return None
        origin = explicit[:-3] if explicit.endswith("/v1") else explicit
        base_v1 = f"{origin}/v1"
    else:
        port = read_magpie_port(settings_path=settings_path)
        origin = f"http://127.0.0.1:{port}"
        base_v1 = f"{origin}/v1"

    try:
        import httpx

        resp = httpx.get(f"{origin}/api/hello", timeout=timeout)
        if resp.status_code != 200:
            return None
        payload = resp.json()
        if isinstance(payload, dict) and str(payload.get("name", "")).lower() == "magpie":
            return base_v1
    except Exception as exc:
        logger.debug("Magpie gateway probe failed at %s: %s", origin, exc)
    return None


def pick_magpie_triage_model(
    base_url: str,
    *,
    api_key: str = MAGPIE_APP_API_KEY,
    timeout: float = 1.0,
) -> str | None:
    """Pick a fast, low-cost chat model from Magpie's ``/v1/models`` catalog."""
    explicit_model = os.getenv("VIBE_MAGPIE_MODEL", "").strip()
    if explicit_model:
        return explicit_model

    url = f"{base_url.rstrip('/')}/models"
    try:
        import httpx

        resp = httpx.get(
            url,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=timeout,
        )
        if resp.status_code != 200:
            return None
        payload = resp.json()
        raw_models: list[Any] = payload.get("data", []) if isinstance(payload, dict) else []
        chat_ids: list[str] = []
        for item in raw_models:
            if not isinstance(item, dict):
                continue
            kind = str(item.get("kind", "chat")).lower()
            if kind and kind != "chat":
                continue
            mid = str(item.get("id", "")).strip()
            if mid:
                chat_ids.append(mid)
        if not chat_ids:
            return None
        for hint in _FAST_MODEL_HINTS:
            for mid in chat_ids:
                if hint in mid.lower():
                    return mid
        return chat_ids[0]
    except Exception as exc:
        logger.debug("Magpie /v1/models query failed at %s: %s", url, exc)
        return None


def create_magpie_provider(
    *,
    api_key: str | None = None,
    base_url: str | None = None,
    model: str | None = None,
    probe_timeout: float = 0.5,
) -> LLMProvider:
    """Create a ``SpanWrappedProvider(OpenAIProvider)`` targeting local Magpie."""
    resolved_key = api_key or os.getenv("MAGPIE_API_KEY", "").strip() or MAGPIE_APP_API_KEY
    resolved_base = (base_url or "").strip().rstrip("/")
    if not resolved_base:
        discovered = discover_magpie_base_url(timeout=probe_timeout)
        if discovered:
            resolved_base = discovered
        else:
            port = read_magpie_port()
            resolved_base = f"http://127.0.0.1:{port}/v1"
            logger.info(
                "Magpie gateway probe did not respond; falling back to unprobed %s",
                resolved_base,
            )
    elif not resolved_base.endswith("/v1"):
        resolved_base = f"{resolved_base}/v1"

    resolved_model = (
        model
        or pick_magpie_triage_model(resolved_base, api_key=resolved_key, timeout=probe_timeout)
        or OPENAI_DEFAULT_MODEL
    )
    return SpanWrappedProvider(
        OpenAIProvider(
            api_key=resolved_key,
            base_url=resolved_base,
            model=resolved_model,
        )
    )
