"""CLI subcommand registration.

Groups related commands into Typer sub-apps for better organization.
"""

from __future__ import annotations

import typer

from vibesop.cli.commands import (
    algorithms as algorithms_mod,
)
from vibesop.cli.commands import (
    analyze as analyze_mod,
)
from vibesop.cli.commands import (
    build as build_mod,
)
from vibesop.cli.commands import (
    cleanup_cmd as cleanup_mod,
)
from vibesop.cli.commands import (
    config as config_mod,
)
from vibesop.cli.commands import (
    feedback_cmd as feedback_mod,
)
from vibesop.cli.commands import (
    import_rules as import_rules_mod,
)
from vibesop.cli.commands import (
    init as init_mod,
)
from vibesop.cli.commands import (
    inspect as inspect_mod,
)
from vibesop.cli.commands import (
    install as install_mod,
)
from vibesop.cli.commands import (
    onboard as onboard_mod,
)
from vibesop.cli.commands import (
    quickstart as quickstart_mod,
)
from vibesop.cli.commands import (
    serve as serve_mod,
)
from vibesop.cli.commands import (
    session_cmd as session_mod,
)
from vibesop.cli.commands import (
    skill_commands as skill_commands_mod,
)
from vibesop.cli.commands import (
    skill_craft as skill_craft_mod,
)
from vibesop.cli.commands import (
    skills_commands as skills_mod,
)
from vibesop.cli.commands import (
    spec_cmd as spec_mod,
)
from vibesop.cli.commands import (
    switch as switch_mod,
)
from vibesop.cli.commands import (
    targets as targets_mod,
)
from vibesop.cli.commands import (
    tools_cmd as tools_mod,
)
from vibesop.cli.commands import (
    verify as verify_mod,
)

config_app = typer.Typer(help="Configuration management")
skills_app = typer.Typer(help="Skill storage management")
session_app = typer.Typer(help="Session context and intelligent re-routing")
feedback_app = typer.Typer(help="Routing feedback collection and analysis")


def register(app: typer.Typer) -> None:
    """Register all subcommands with the main app."""
    app.add_typer(config_app, name="config")
    app.add_typer(skills_app, name="skills")
    app.add_typer(
        skill_commands_mod.app, name="skill"
    )  # singular alias (GOALS.md / docs convention)
    app.add_typer(session_app, name="session")
    app.add_typer(feedback_app, name="feedback")

    config_app.callback(invoke_without_command=True)(config_mod.config)
    config_app.command("platforms")(config_mod.platforms)

    # Core commands
    app.command()(init_mod.init)
    app.command()(build_mod.build)
    app.command()(switch_mod.switch)
    app.command("inspect")(inspect_mod.inspect_cmd)
    app.command()(targets_mod.targets)
    app.command()(install_mod.install)
    app.command()(serve_mod.serve)

    # Algorithm library
    app.command("algorithms")(algorithms_mod.algorithms_list)

    # Unified analyze command
    app.command()(analyze_mod.analyze)

    # Skills management subcommands
    skills_app.command("add")(skill_commands_mod.add)
    skills_app.command("list")(skills_mod.list_skills)
    skills_app.command("available")(skills_mod.available)
    skills_app.command("info")(skills_mod.info)
    skills_app.command("install")(skills_mod.install)
    skills_app.command("link")(skills_mod.link)
    skills_app.command("unlink")(skills_mod.unlink)
    skills_app.command("remove")(skills_mod.remove)
    skills_app.command("sync")(skills_mod.sync)
    skills_app.command("status")(skills_mod.status)
    skills_app.command("health")(skills_mod.health)
    skills_app.command("outdated")(skills_mod.outdated)
    skills_app.command("index")(skills_mod.index)
    skills_app.command("enable")(skills_mod.enable)
    skills_app.command("disable")(skills_mod.disable)
    skills_app.command("report")(skills_mod.report)
    skills_app.command("scope")(skills_mod.scope)
    skills_app.command("feedback")(skills_mod.feedback)
    skills_app.command("create")(skills_mod.create)
    skills_app.command("lifecycle")(skills_mod.lifecycle)
    skills_app.command("suggestions")(skills_mod.suggestions)
    skills_app.command("distill")(skills_mod.distill)
    skills_app.command("rate")(skills_mod.rate)
    skills_app.command("ratings")(skills_mod.ratings)
    skills_app.command("recommended")(skills_mod.recommended)
    skills_app.command("featured")(skills_mod.featured)
    skills_app.command("stale")(skill_commands_mod.stale)
    skills_app.command("end-check")(skill_commands_mod.end_check)
    skills_app.command("cleanup")(cleanup_mod.cleanup)

    # Platform verification
    app.command()(verify_mod.verify)
    app.command("spec")(spec_mod.spec)

    # Experimental commands
    app.command("skill-craft")(skill_craft_mod.skill_craft)
    app.command()(tools_mod.tools)
    app.command("import-rules")(import_rules_mod.import_rules)

    # Project setup
    app.command()(quickstart_mod.quickstart)
    app.command()(onboard_mod.onboard)

    # Session management subcommands
    session_app.command("record-tool")(session_mod.record_tool)
    session_app.command("check-reroute")(session_mod.check_reroute)
    session_app.command("summary")(session_mod.summary)
    session_app.command("set-skill")(session_mod.set_skill)
    session_app.command("enable-tracking")(session_mod.enable_tracking)
    session_app.command("disable-tracking")(session_mod.disable_tracking)

    # Feedback subcommands
    feedback_app.command("record")(feedback_mod.record)
    feedback_app.command("report")(feedback_mod.report)
    feedback_app.command("export")(feedback_mod.export)
    feedback_app.command("clear")(feedback_mod.clear)
    feedback_app.command("list")(feedback_mod.list_cmd)
