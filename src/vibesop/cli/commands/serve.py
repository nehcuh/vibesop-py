"""CLI command: `vibe serve` — start the local VibeSOP companion HTTP server."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

# Keep module-level constants lightweight so importing CLI subcommands never
# eagerly loads FastAPI/Uvicorn on normal `vibe route` invocations.
_DEFAULT_HOST = "127.0.0.1"
_DEFAULT_PORT = 3489


def serve(
    host: Annotated[
        str,
        typer.Option("--host", help="Bind address (loopback only unless --allow-remote + --token)"),
    ] = _DEFAULT_HOST,
    port: Annotated[
        int,
        typer.Option("--port", min=1, max=65535, help="Port to listen on (default: 3489)"),
    ] = _DEFAULT_PORT,
    project_root: Annotated[
        Path,
        typer.Option("--project-root", help="Default project root directory"),
    ] = Path(),
    allow_ai_triage: Annotated[
        bool,
        typer.Option(
            "--allow-ai-triage/--no-ai-triage",
            help="Enable LLM triage fallback (auto-uses local Magpie when no cloud API key is set)",
        ),
    ] = False,
    magpie_auto: Annotated[
        bool,
        typer.Option(
            "--magpie-auto/--no-magpie-auto",
            help="Auto-discover local Magpie gateway for zero-key AI triage",
        ),
    ] = True,
    token: Annotated[
        str | None,
        typer.Option("--token", envvar="VIBE_SERVE_TOKEN", help="Optional Bearer auth token"),
    ] = None,
    allowed_root: Annotated[
        list[Path] | None,
        typer.Option(
            "--allowed-root",
            help="Restrict accepted cwd roots to these directories (repeatable)",
        ),
    ] = None,
    allow_remote: Annotated[
        bool,
        typer.Option("--allow-remote", help="Allow binding non-loopback host (requires --token)"),
    ] = False,
    allow_install: Annotated[
        bool,
        typer.Option(
            "--allow-install/--no-allow-install",
            help="Allow audited skill pack installation via POST /v1/skills/install",
        ),
    ] = True,
    allow_untrusted_install: Annotated[
        bool,
        typer.Option(
            "--allow-untrusted-install",
            help="Also allow arbitrary https://github.com/<owner>/<repo> URLs (still audited)",
        ),
    ] = False,
) -> None:
    """Start the local VibeSOP companion server for Magpie gateway plugins."""
    from vibesop.gateway.server import create_app, validate_bind_host

    try:
        validated_host = validate_bind_host(host, allow_remote=allow_remote, auth_token=token)
    except ValueError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=2) from exc

    import uvicorn

    app = create_app(
        default_project_root=project_root,
        allow_ai_triage=allow_ai_triage,
        magpie_auto=magpie_auto,
        auth_token=token,
        allowed_roots=tuple(allowed_root) if allowed_root else None,
        allowed_http_hosts=None if allow_remote else ("127.0.0.1", "localhost", "::1"),
        allow_install=allow_install,
        allow_untrusted_install=allow_untrusted_install,
    )
    typer.echo(
        f"VibeSOP companion gateway listening on http://{validated_host}:{port}",
        err=True,
    )
    uvicorn.run(app, host=validated_host, port=port, log_level="warning")
