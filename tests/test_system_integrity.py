"""System-wide module, command registry, and documentation smoke tests."""
from __future__ import annotations

import ast
import importlib
import inspect
from pathlib import Path

import pytest

from utils.command_registry import (
    COMMAND_HELP, admin_command_names, all_command_names, lookup_command_help,
    private_command_names, public_command_names,
)

ROOT = Path(__file__).resolve().parents[1]
CODE_ROOTS = ("cogs", "db", "utils")


def source_paths():
    return [
        p for folder in CODE_ROOTS
        for p in sorted((ROOT / folder).rglob("*.py"))
    ] + [ROOT / "config.py", ROOT / "elobot.py"]


def module_name(path):
    return ".".join(path.relative_to(ROOT).with_suffix("").parts).removesuffix(".__init__")


@pytest.mark.parametrize("source", source_paths(), ids=lambda p: str(p.relative_to(ROOT)))
def test_every_python_module_imports_without_live_discord(source):
    importlib.import_module(module_name(source))


@pytest.mark.parametrize("source", source_paths(), ids=lambda p: str(p.relative_to(ROOT)))
def test_all_source_files_have_valid_ast(source):
    ast.parse(source.read_text(encoding="utf-8"), filename=str(source))


@pytest.mark.parametrize(
    "source", sorted((ROOT / "cogs").rglob("*.py")),
    ids=lambda p: str(p.relative_to(ROOT)),
)
def test_every_extension_setup_is_async_if_present(source):
    module = importlib.import_module(module_name(source))
    setup = getattr(module, "setup", None)
    if setup is not None:
        assert inspect.iscoroutinefunction(setup)


@pytest.mark.parametrize("name,entry", list(COMMAND_HELP.items()))
def test_command_help_entries_are_complete(name, entry):
    assert name == entry.name
    assert entry.description.strip() and entry.syntax.strip() and entry.examples
    assert lookup_command_help(name) is entry
    assert lookup_command_help("-" + name) is entry
    assert lookup_command_help("/" + name) is entry


@pytest.mark.parametrize("entry", list(COMMAND_HELP.values()), ids=lambda e: e.name)
def test_command_help_aliases_resolve(entry):
    for alias in entry.aliases:
        assert lookup_command_help(alias) is entry


def test_command_name_indexes():
    everything = set(all_command_names())
    assert everything == set(COMMAND_HELP) | {
        alias for entry in COMMAND_HELP.values() for alias in entry.aliases
    }
    assert set(public_command_names()).issubset(everything)
    assert set(admin_command_names()).issubset(everything)
    assert set(private_command_names()).issubset(everything)


@pytest.mark.parametrize("name", [
    "register", "rename", "report", "history", "leaderboard", "lbs",
    "stats", "compare", "get_lb", "decay", "c_reg", "months",
    "season", "set_e", "counting", "msg", "ad_rp",
    "start", "shutdown", "botstate",
    "group_create", "group_disband", "group_channel", "group_join",
    "group_approve", "group_deny", "group_block", "group_unblock",
    "group_blocks", "group_leave", "group_kick", "group_info",
])
def test_main_commands_have_registry_entries(name):
    assert lookup_command_help(name) is not None


@pytest.mark.parametrize("legacy", ["c_registration", "d_registration", "qna"])
def test_old_readme_commands_are_not_advertised(legacy):
    assert lookup_command_help(legacy) is None


def test_private_commands_hidden_outside_management_guild():
    from cogs.help import _lookup_command_help_scoped
    from utils.logger import PRIVATE_GUILD_ID

    private = [name for name, entry in COMMAND_HELP.items() if entry.private]
    assert private
    for name in private:
        assert _lookup_command_help_scoped(name, 987654321) is None
        assert _lookup_command_help_scoped(name, PRIVATE_GUILD_ID) is not None


def test_readme_languages_and_plain_style():
    docs = [
        ROOT / "README.md",
        ROOT / "docs" / "README.vi.md",
        ROOT / "docs" / "README.ja.md",
    ]
    for path in docs:
        contents = path.read_text(encoding="utf-8")
        assert contents.startswith("# ") and len(contents) > 300
        assert "\u2013" not in contents and "\u2014" not in contents
        assert not any(
            0x1F000 <= ord(char) <= 0x1FAFF or 0x2600 <= ord(char) <= 0x27BF
            for char in contents
        ), str(path)
        assert "README.md" in contents
        assert "README.vi.md" in contents
        assert "README.ja.md" in contents


def test_help_embeds_stay_within_discord_25_field_limit():
    import asyncio
    from types import SimpleNamespace
    from cogs.help import HelpCog, build_overview_embed
    from utils.logger import PRIVATE_GUILD_ID

    assert len(build_overview_embed(999999).fields) <= 25
    assert len(build_overview_embed(PRIVATE_GUILD_ID).fields) <= 25

    cog = HelpCog(bot=SimpleNamespace())
    captured = []

    async def _send(*args, **kwargs):
        captured.append(kwargs)

    ctx = SimpleNamespace(
        guild=SimpleNamespace(id=PRIVATE_GUILD_ID),
        author=SimpleNamespace(id=1, roles=[SimpleNamespace(name="Elo Bot Manager")]),
        send=_send,
    )
    try:
        loop = asyncio.get_event_loop()
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
    loop.run_until_complete(cog.adhelp.callback(cog, ctx))
    assert captured
    view = captured[0]["view"]
    for idx in range(view.total_pages):
        view.page = idx
        embed = view.create_embed()
        assert len(embed.fields) <= 25, f"AdminHelp page {idx} exceeded 25 fields"


def test_pr6_new_python_files_strict_ascii_style():
    """All new PR #6 Python modules must contain only printable 7-bit ASCII (no emojis or en/em dashes)."""
    pr6_new_files = [
        ROOT / "db" / "server_control_db.py",
        ROOT / "cogs" / "server_control.py",
        ROOT / "cogs" / "server_groups.py",
        ROOT / "tests" / "test_server_control_db.py",
        ROOT / "tests" / "test_server_activation_and_botstate.py",
        ROOT / "tests" / "test_canonical_routing.py",
        ROOT / "tests" / "test_group_permissions.py",
        ROOT / "tests" / "test_server_group_workflow.py",
        ROOT / "tests" / "test_group_league_sync.py",
    ]
    for path in pr6_new_files:
        text = path.read_text(encoding="utf-8")
        bad = [
            (idx + 1, ch)
            for idx, ch in enumerate(text)
            if ch not in ("\n", "\r", "\t") and not (0x20 <= ord(ch) <= 0x7E)
        ]
        assert not bad, f"Non-ASCII characters found in {path.relative_to(ROOT)}: {bad[:5]}"
