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


def test_help_and_registry_strict_ascii_and_private_secrecy():
    """Redesigned help UI & registry must be pure ASCII and never mention the private/Mother server elsewhere."""
    import asyncio
    from types import SimpleNamespace
    from cogs.help import (
        AdminHelpView,
        HelpView,
        build_admin_overview_embed,
        build_command_detail_embed,
        build_overview_embed,
    )
    from utils.command_registry import (
        ADMIN_CATEGORIES,
        PUBLIC_CATEGORIES,
        private_command_names,
    )
    from utils.logger import PRIVATE_GUILD_ID

    for path in (ROOT / "utils" / "command_registry.py", ROOT / "cogs" / "help.py"):
        text = path.read_text(encoding="utf-8")
        bad = [
            (idx + 1, ch)
            for idx, ch in enumerate(text)
            if ch not in ("\n", "\r", "\t") and not (0x20 <= ord(ch) <= 0x7E)
        ]
        assert not bad, f"Non-ASCII characters found in {path.relative_to(ROOT)}: {bad[:5]}"

    pub_cat_keys = {k for k, _t, _s in PUBLIC_CATEGORIES}
    adm_cat_keys = {k for k, _t, _s in ADMIN_CATEGORIES}
    for entry in COMMAND_HELP.values():
        if entry.private:
            assert entry.category == "private"
        elif entry.admin:
            assert entry.category in adm_cat_keys, f"{entry.name} has invalid admin category {entry.category!r}"
        else:
            assert entry.category in pub_cat_keys, f"{entry.name} has invalid public category {entry.category!r}"

    def _embed_text(embed):
        parts = [embed.title or "", embed.description or "", embed.footer.text or ""]
        for f in embed.fields:
            parts.append(f.name or "")
            parts.append(f.value or "")
        return "\n".join(parts).lower()

    other_guild_id = 987654321
    forbidden_phrases = (
        "mother server",
        "private server",
        "private guild",
        "management guild",
        "private command",
        "private commands",
    )
    priv_names = {n.lower() for n in private_command_names()}

    def _check_no_leak(text: str, label: str):
        for phrase in forbidden_phrases:
            assert phrase not in text, f"Leak of {phrase!r} in {label}"
        for pname in priv_names:
            assert f"`-{pname}`" not in text and f"`{pname}`" not in text, (
                f"Private command {pname!r} leaked in {label}"
            )

    async def _run():
        # Non-private guild: HelpView & AdminHelpView must have zero private category or wording
        pub_view = HelpView(author_id=10, guild_id=other_guild_id)
        assert all(k != "private" for k, _t, _s in pub_view.categories)
        for tab in ["overview"] + [k for k, _t, _s in pub_view.categories]:
            pub_view.active_tab = tab
            pub_view.selected_command = None
            pub_view.sync_components()
            embed = pub_view.create_embed()
            assert len(embed.fields) <= 25
            _check_no_leak(_embed_text(embed), f"HelpView[{tab}]")

        adm_view = AdminHelpView(author_id=10, guild_id=other_guild_id)
        assert all(k != "private" for k, _t, _s in adm_view.categories)
        for idx in range(adm_view.total_pages):
            adm_view.page = idx
            adm_view.selected_command = None
            adm_view.sync_components()
            embed = adm_view.create_embed()
            assert len(embed.fields) <= 25
            _check_no_leak(_embed_text(embed), f"AdminHelpView[{idx}]")

        for entry in COMMAND_HELP.values():
            if entry.private:
                continue
            detail = build_command_detail_embed(entry, guild_id=other_guild_id)
            _check_no_leak(_embed_text(detail), f"detail[{entry.name}]")
            assert len(detail.fields) <= 25

        _check_no_leak(_embed_text(build_overview_embed(other_guild_id)), "overview")
        _check_no_leak(_embed_text(build_admin_overview_embed(other_guild_id)), "admin_overview")

        # Private guild: DOES show Private Commands category and private notes
        priv_pub_view = HelpView(author_id=10, guild_id=PRIVATE_GUILD_ID)
        assert any(k == "private" for k, _t, _s in priv_pub_view.categories)
        priv_adm_view = AdminHelpView(author_id=10, guild_id=PRIVATE_GUILD_ID)
        assert any(k == "private" for k, _t, _s in priv_adm_view.categories)

        nick_detail = build_command_detail_embed(
            COMMAND_HELP["nickname"], guild_id=PRIVATE_GUILD_ID
        )
        assert "/nickname" in _embed_text(nick_detail)
        nick_public = build_command_detail_embed(
            COMMAND_HELP["nickname"], guild_id=other_guild_id
        )
        assert "/nickname" not in _embed_text(nick_public)

        # Wrong user is rejected on interaction_check
        replies = []

        async def _send_msg(*args, **kwargs):
            replies.append((args, kwargs))

        fake_inter = SimpleNamespace(
            user=SimpleNamespace(id=999),
            response=SimpleNamespace(send_message=_send_msg),
        )
        assert await pub_view.interaction_check(fake_inter) is False
        assert replies and replies[0][1].get("ephemeral") is True

        # AdminHelpView select row is 1 on normal servers (5 tabs on row 0) and 2 on private guild
        normal_selects = [c for c in adm_view.children if hasattr(c, "options")]
        assert len(normal_selects) == 1 and normal_selects[0].row == 1
        priv_selects = [c for c in priv_adm_view.children if hasattr(c, "options")]
        assert len(priv_selects) == 1 and priv_selects[0].row == 2

        # /stats view (GroupCog subcommand) and -devmode (formula breakdown + manual -decay)
        pub_view.active_tab = "stats"
        pub_view.selected_command = None
        pub_view.sync_components()
        stats_tab_text = _embed_text(pub_view.create_embed())
        assert "`/stats view`" in stats_tab_text
        assert "`-stats view`" not in stats_tab_text
        assert lookup_command_help("stats view") is COMMAND_HELP["stats"]
        assert lookup_command_help("/stats view") is COMMAND_HELP["stats"]
        stats_detail = build_command_detail_embed(COMMAND_HELP["stats"], guild_id=other_guild_id)
        assert "/stats view" in _embed_text(stats_detail)

        # /set_stats slash parameter names match AdminEloSettersCog.set_stats
        set_stats_slash = COMMAND_HELP["set_stats"].slash_syntax
        assert "games_won:" in set_stats_slash and "games_lost:" in set_stats_slash

        # -history prefix syntax documents optional [player] [season] [month]
        assert "[player]" in COMMAND_HELP["history"].syntax
        assert "[season]" in COMMAND_HELP["history"].syntax
        assert "[month]" in COMMAND_HELP["history"].syntax

        # HelpView on PRIVATE_GUILD_ID: Overview dropdown stays within public commands
        # (no 28->25 silent truncation) and Private tab has all private commands;
        # non-admin callers (include_private=False) do not see the Private tab.
        priv_pub_view.active_tab = "overview"
        priv_pub_view.sync_components()
        priv_overview_select = [c for c in priv_pub_view.children if hasattr(c, "options")][0]
        assert len(priv_overview_select.options) == 15
        priv_pub_view.active_tab = "private"
        priv_pub_view.sync_components()
        priv_tab_select = [c for c in priv_pub_view.children if hasattr(c, "options")][0]
        assert len(priv_tab_select.options) == len(private_command_names())

        non_admin_priv_view = HelpView(
            author_id=10, guild_id=PRIVATE_GUILD_ID, include_private=False
        )
        assert all(k != "private" for k, _t, _s in non_admin_priv_view.categories)
        _check_no_leak(_embed_text(non_admin_priv_view.create_embed()), "non_admin_priv_overview")

        # Exercise inline detail rendering on both HelpView and AdminHelpView
        pub_view.selected_command = "stats"
        assert "/stats view" in _embed_text(pub_view.create_embed())
        adm_view.selected_command = "set_stats"
        assert "games_won:" in _embed_text(adm_view.create_embed())
        priv_adm_view.selected_command = "nickname"
        assert "/nickname" in _embed_text(priv_adm_view.create_embed())

        # -report passes show_formula_comparison via get_dev_mode (matching -rp and /report)
        from cogs.reporting import ReportingCog
        report_src = inspect.getsource(ReportingCog.report.callback)
        assert "show_formula_comparison=get_dev_mode(" in report_src

        devmode_detail = build_command_detail_embed(COMMAND_HELP["devmode"], guild_id=other_guild_id)
        devmode_text = _embed_text(devmode_detail)
        assert "formula breakdown" in devmode_text and "-decay" in devmode_text

        # on_timeout disables all interactive components and edits the tracked message
        edited = []

        async def _edit_msg(**kwargs):
            edited.append(kwargs)

        pub_view.message = SimpleNamespace(edit=_edit_msg)
        await pub_view.on_timeout()
        assert all(getattr(child, "disabled", False) for child in pub_view.children)
        assert len(edited) == 1 and edited[0].get("view") is pub_view

    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(_run())
    finally:
        loop.close()


def test_bot_messages_sync_and_british_english_invariants():
    """Verify shared message helpers, ASCII cleanliness, no private-server leaks, and fixed copy regressions."""
    from cogs.help import HelpCog
    from utils.messages import (
        cancelled_embed,
        not_registered_embed,
        permission_denied_embed,
        plural,
        timeout_embed,
        unexpected_error_embed,
    )

    msg_path = ROOT / "utils" / "messages.py"
    text = msg_path.read_text(encoding="utf-8")
    bad = [
        (idx + 1, ch)
        for idx, ch in enumerate(text)
        if ch not in ("\n", "\r", "\t") and not (0x20 <= ord(ch) <= 0x7E)
    ]
    assert not bad, f"Non-ASCII characters found in utils/messages.py: {bad[:5]}"

    assert plural(1, "game") == "1 game"
    assert plural(2, "game") == "2 games"
    assert permission_denied_embed().title == "Permission Denied"
    assert not_registered_embed(is_self=True).title == "Player Not Registered"
    assert timeout_embed("Rename").title == "Rename Timed Out"
    assert cancelled_embed("Rename").title == "Rename Cancelled"
    assert unexpected_error_embed().title == "Something Went Wrong"

    # Multi-word prefix help lookups (e.g. -help export history, -help stats expanded)
    help_sig = inspect.signature(HelpCog.help_command.callback)
    adhelp_sig = inspect.signature(HelpCog.adhelp.callback)
    assert help_sig.parameters["command"].kind is inspect.Parameter.KEYWORD_ONLY
    assert adhelp_sig.parameters["command"].kind is inspect.Parameter.KEYWORD_ONLY

    # Guard against regressions of fixed copy bugs and private-server leaks across cogs/
    banned_snippets = (
        "see your dream person",
        "-register <n>",
        "only available in the private server",
        "LeaderboardCog is not loaded",
    )
    for py_file in (ROOT / "cogs").rglob("*.py"):
        src = py_file.read_text(encoding="utf-8")
        for snippet in banned_snippets:
            assert snippet not in src, f"Forbidden snippet {snippet!r} found in {py_file.relative_to(ROOT)}"

