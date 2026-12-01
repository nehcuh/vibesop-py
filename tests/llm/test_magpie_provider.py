"""Unit tests for Magpie local gateway LLM discovery and provider factory integration."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

from vibesop.llm.factory import create_provider, detect_provider_from_env
from vibesop.llm.magpie import (
    MAGPIE_APP_API_KEY,
    MAGPIE_DEFAULT_PORT,
    create_magpie_provider,
    discover_magpie_base_url,
    pick_magpie_triage_model,
    read_magpie_port,
)

if TYPE_CHECKING:
    import pytest


def _mock_response(status_code: int, payload: Any) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = payload
    return resp


class TestReadMagpiePort:
    def test_defaults_when_settings_missing(self, tmp_path: Path) -> None:
        assert read_magpie_port(tmp_path / "missing.json") == MAGPIE_DEFAULT_PORT

    def test_reads_valid_port(self, tmp_path: Path) -> None:
        settings = tmp_path / "settings.json"
        settings.write_text(json.dumps({"port": 4425}), encoding="utf-8")
        assert read_magpie_port(settings) == 4425

    def test_rejects_invalid_port_values(self, tmp_path: Path) -> None:
        settings = tmp_path / "settings.json"
        settings.write_text(json.dumps({"port": True}), encoding="utf-8")
        assert read_magpie_port(settings) == MAGPIE_DEFAULT_PORT
        settings.write_text(json.dumps({"port": 99999}), encoding="utf-8")
        assert read_magpie_port(settings) == MAGPIE_DEFAULT_PORT


class TestDiscoverMagpieBaseUrl:
    def test_discovers_running_local_magpie(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("VIBE_MAGPIE_URL", raising=False)
        settings = tmp_path / "settings.json"
        settings.write_text(json.dumps({"port": 3555}), encoding="utf-8")

        with patch(
            "httpx.get", return_value=_mock_response(200, {"name": "magpie", "version": "0.1"})
        ) as mock_get:
            url = discover_magpie_base_url(settings_path=settings)

        assert url == "http://127.0.0.1:3555/v1"
        mock_get.assert_called_once_with("http://127.0.0.1:3555/api/hello", timeout=0.5)

    def test_rejects_non_magpie_service_and_network_errors(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("VIBE_MAGPIE_URL", raising=False)
        with patch("httpx.get", return_value=_mock_response(200, {"name": "other"})):
            assert discover_magpie_base_url(settings_path=tmp_path / "none.json") is None
        with patch("httpx.get", side_effect=OSError("connection refused")):
            assert discover_magpie_base_url(settings_path=tmp_path / "none.json") is None

    def test_blocks_non_loopback_env_url_unless_opted_in(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("VIBE_MAGPIE_URL", "http://169.254.169.254:3425")
        monkeypatch.delenv("VIBE_MAGPIE_ALLOW_REMOTE", raising=False)
        with patch("httpx.get") as mock_get:
            assert discover_magpie_base_url() is None
            mock_get.assert_not_called()

        monkeypatch.setenv("VIBE_MAGPIE_ALLOW_REMOTE", "1")
        with patch("httpx.get", return_value=_mock_response(200, {"name": "magpie"})):
            assert discover_magpie_base_url() == "http://169.254.169.254:3425/v1"


class TestPickMagpieTriageModel:
    def test_prefers_fast_chat_model_and_skips_non_chat(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("VIBE_MAGPIE_MODEL", raising=False)
        payload = {
            "data": [
                {"id": "openai/text-embedding-3-small", "kind": "embedding"},
                {"id": "anthropic/claude-opus-4-8", "kind": "chat"},
                {"id": "anthropic/claude-haiku-4-5", "kind": "chat"},
            ]
        }
        with patch("httpx.get", return_value=_mock_response(200, payload)):
            model = pick_magpie_triage_model("http://127.0.0.1:3425/v1")
        assert model == "anthropic/claude-haiku-4-5"

    def test_explicit_env_model_wins(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("VIBE_MAGPIE_MODEL", "custom/triage-model")
        with patch("httpx.get") as mock_get:
            assert pick_magpie_triage_model("http://127.0.0.1:3425/v1") == "custom/triage-model"
            mock_get.assert_not_called()


class TestFactoryMagpieIntegration:
    def test_detect_provider_from_env_uses_magpie_when_env_set(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for k in (
            "VIBE_LLM_PROVIDER",
            "ANTHROPIC_API_KEY",
            "OPENAI_API_KEY",
            "DEEPSEEK_API_KEY",
            "KIMI_API_KEY",
            "ZHIPU_API_KEY",
            "VIBE_MAGPIE_URL",
            "MAGPIE_API_KEY",
        ):
            monkeypatch.delenv(k, raising=False)
        assert detect_provider_from_env() == "ollama"

        monkeypatch.setenv("VIBE_MAGPIE_URL", "http://127.0.0.1:3425")
        assert detect_provider_from_env() == "magpie"

    def test_create_provider_magpie_sets_app_key_and_base_url(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("MAGPIE_API_KEY", raising=False)
        monkeypatch.setenv("VIBE_MAGPIE_MODEL", "anthropic/claude-haiku-4-5")
        provider = create_provider("magpie", base_url="http://127.0.0.1:3425")
        inner = getattr(provider, "_inner", provider)
        assert inner.api_key == MAGPIE_APP_API_KEY
        assert inner.base_url == "http://127.0.0.1:3425/v1"
        assert inner._default_model == "anthropic/claude-haiku-4-5"

    def test_create_magpie_provider_fallback_when_probe_fails(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("VIBE_MAGPIE_URL", raising=False)
        monkeypatch.delenv("VIBE_MAGPIE_MODEL", raising=False)
        with patch("httpx.get", side_effect=OSError("down")):
            provider = create_magpie_provider()
        inner = getattr(provider, "_inner", provider)
        assert inner.base_url.endswith("/v1")
        assert inner.api_key == MAGPIE_APP_API_KEY
