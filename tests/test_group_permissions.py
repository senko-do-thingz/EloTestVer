"""Tests for Task 04: Primary-only permission guards vs Linked-server allowed commands."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from config import PRIVATE_GUILD_ID
import db.elo_db as elo_db
import db.server_control_db as scdb
import elobot
from cogs.admin_elo.decay import AdminEloDecayCog
from cogs.admin_elo.nickname import AdminEloNicknameCog
from cogs.admin_elo.registration import AdminEloRegistrationCog
from cogs.admin_import import AdminImportCog
from cogs.devmode import UtilsCog
from cogs.roles.edit import RolesEditCog
from cogs.roles.manage import RolesManageCog
from cogs.roles.view import RolesViewCog
from cogs.season import SeasonCog
from cogs.server_control import ServerControlCog
from cogs.server_groups import ServerGroupsCog
from utils.guards import (
    PrimaryServerOnlyAppError,
    PrimaryServerOnlyError,
    has_mother_manager_role,
    has_primary_manager_role,
    is_admin,
    is_admin_interaction,
    is_local_admin,
    is_local_admin_interaction,
    is_primary_admin,
    is_primary_admin_interaction,
)


def run(coro):
    try:
        loop = asyncio.get_event_loop()
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
    return loop.run_until_complete(coro)


@pytest.fixture
def group_perm_env(tmp_path, monkeypatch):
    monkeypatch.setattr(elo_db, "DB_FOLDER", str(tmp_path))
    monkeypatch.setattr(elo_db, "_migrated_dbs", set())
    monkeypatch.setattr(scdb, "_migrated_control_dbs", set())
    scdb.create_group(100, "Alpha", 9000)
    scdb.link_guild_to_group(200, 100)
    return 100, 200, 300


def _ctx(
    guild_id: int,
    *,
    is_manager: bool = True,
    primary_manager: bool = False,
    mother_manager: bool = False,
    user_id: int = 1,
    primary_name: str = "Primary HQ",
):
    roles = [SimpleNamespace(name="Elo Bot Manager")] if is_manager else []
    primary_roles = [SimpleNamespace(name="Elo Bot Manager")] if primary_manager else []
    mother_roles = [SimpleNamespace(name="Elo Bot Manager")] if mother_manager else []
    primary_members = {user_id: SimpleNamespace(id=user_id, roles=primary_roles)}
    mother_members = {user_id: SimpleNamespace(id=user_id, roles=mother_roles)}
    primary_guild = SimpleNamespace(
        id=100,
        name=primary_name,
        get_member=lambda uid: primary_members.get(uid),
    )
    mother_guild = SimpleNamespace(
        id=PRIVATE_GUILD_ID,
        name="Mother Server",
        get_member=lambda uid: mother_members.get(uid),
    )
    guilds = {100: primary_guild, PRIVATE_GUILD_ID: mother_guild}
    bot = SimpleNamespace(get_guild=lambda gid: guilds.get(gid))
    sent = []

    async def _send(*args, **kwargs):
        sent.append((args, kwargs))

    return SimpleNamespace(
        guild=SimpleNamespace(id=guild_id, name=f"Guild {guild_id}"),
        author=SimpleNamespace(id=user_id, roles=roles),
        bot=bot,
        send=_send,
        sent=sent,
    )


def _interaction(
    guild_id: int,
    *,
    is_manager: bool = True,
    primary_manager: bool = False,
    mother_manager: bool = False,
    user_id: int = 1,
    primary_name: str = "Primary HQ",
):
    roles = [SimpleNamespace(name="Elo Bot Manager")] if is_manager else []
    primary_roles = [SimpleNamespace(name="Elo Bot Manager")] if primary_manager else []
    mother_roles = [SimpleNamespace(name="Elo Bot Manager")] if mother_manager else []
    primary_members = {user_id: SimpleNamespace(id=user_id, roles=primary_roles)}
    mother_members = {user_id: SimpleNamespace(id=user_id, roles=mother_roles)}
    primary_guild = SimpleNamespace(
        id=100,
        name=primary_name,
        get_member=lambda uid: primary_members.get(uid),
    )
    mother_guild = SimpleNamespace(
        id=PRIVATE_GUILD_ID,
        name="Mother Server",
        get_member=lambda uid: mother_members.get(uid),
    )
    guilds = {100: primary_guild, PRIVATE_GUILD_ID: mother_guild}

    class _MemberStub(discord.Member):
        def __init__(self, uid, r):
            self._uid = uid
            self._r = r

        @property
        def id(self):
            return self._uid

        @property
        def roles(self):
            return self._r

    member = _MemberStub(user_id, roles)
    sent = []

    async def _send_msg(*args, **kwargs):
        sent.append((args, kwargs))

    resp = SimpleNamespace(is_done=lambda: False, send_message=_send_msg)
    client = SimpleNamespace(get_guild=lambda gid: guilds.get(gid))
    return SimpleNamespace(
        guild=SimpleNamespace(id=guild_id),
        guild_id=guild_id,
        user=member,
        client=client,
        response=resp,
        followup=SimpleNamespace(send=_send_msg),
        sent=sent,
    )


def test_is_primary_admin_checks(group_perm_env):
    primary_id, linked_id, standalone_id = group_perm_env

    # Standalone & Primary & Private pass
    assert is_primary_admin(_ctx(standalone_id)) is True
    assert is_primary_admin(_ctx(primary_id)) is True
    assert is_primary_admin(_ctx(PRIVATE_GUILD_ID)) is True

    # Non-admin returns False (standard Permission Denied, NOT PrimaryServerOnlyError)
    assert is_primary_admin(_ctx(linked_id, is_manager=False, primary_manager=False)) is False

    # Secondary-only admin (no role on Primary) passes is_admin, but raises PrimaryServerOnlyError on is_primary_admin
    sec_only_ctx = _ctx(linked_id, is_manager=True, primary_manager=False, primary_name="Main Server")
    assert is_admin(sec_only_ctx) is True
    with pytest.raises(PrimaryServerOnlyError) as exc_info:
        is_primary_admin(sec_only_ctx)
    assert exc_info.value.primary_guild_id == primary_id
    assert exc_info.value.primary_name == "Main Server"

    # Secondary-only admin has NO admin rights on Primary server
    assert is_admin(_ctx(primary_id, is_manager=False)) is False
    assert is_primary_admin(_ctx(primary_id, is_manager=False)) is False

    # Primary manager has FULL admin rights on linked secondary even WITHOUT local role
    prim_on_sec_ctx = _ctx(linked_id, is_manager=False, primary_manager=True, primary_name="Main Server")
    assert is_admin(prim_on_sec_ctx) is True
    assert is_primary_admin(prim_on_sec_ctx) is True

    # Primary manager WITH local role on secondary also passes both
    both_ctx = _ctx(linked_id, is_manager=True, primary_manager=True, primary_name="Main Server")
    assert is_admin(both_ctx) is True
    assert is_primary_admin(both_ctx) is True

    # Standalone server never inherits Primary manager role from unrelated group
    standalone_ctx = _ctx(standalone_id, is_manager=False, primary_manager=True)
    assert is_admin(standalone_ctx) is False
    assert is_primary_admin(standalone_ctx) is False

    # Defense-in-depth: PRIVATE_GUILD_ID never inherits cross-server manager role
    priv_ctx = _ctx(PRIVATE_GUILD_ID, is_manager=False, primary_manager=True)
    assert has_primary_manager_role(priv_ctx.bot, PRIVATE_GUILD_ID, 1) is False
    assert is_admin(priv_ctx) is False


def test_is_primary_admin_interaction_checks(group_perm_env):
    primary_id, linked_id, standalone_id = group_perm_env

    assert is_primary_admin_interaction(_interaction(standalone_id)) is True
    assert is_primary_admin_interaction(_interaction(primary_id)) is True
    assert is_primary_admin_interaction(_interaction(linked_id, is_manager=False, primary_manager=False)) is False

    # Secondary-only admin passes is_admin_interaction, blocked on is_primary_admin_interaction
    sec_only_inter = _interaction(linked_id, is_manager=True, primary_manager=False, primary_name="Main Server")
    assert is_admin_interaction(sec_only_inter) is True
    with pytest.raises(PrimaryServerOnlyAppError) as exc_info:
        is_primary_admin_interaction(sec_only_inter)
    assert exc_info.value.primary_guild_id == primary_id
    assert "Main Server" in str(exc_info.value)

    # Primary manager (no local role on secondary) passes BOTH interaction checks on secondary
    prim_on_sec_inter = _interaction(linked_id, is_manager=False, primary_manager=True, primary_name="Main Server")
    assert is_admin_interaction(prim_on_sec_inter) is True
    assert is_primary_admin_interaction(prim_on_sec_inter) is True


def test_bot_prefix_commands_are_case_insensitive():
    """Prefix commands and aliases must match regardless of casing (-REPORT, -rEpOrt, etc.)."""
    assert elobot.bot.case_insensitive is True

    async def _verify():
        from discord.ext import commands as _cmds

        test_bot = _cmds.Bot(
            command_prefix="-",
            intents=elobot.intents,
            case_insensitive=elobot.bot.case_insensitive,
        )
        test_bot.remove_command("help")
        async with test_bot:
            await test_bot.load_extension("cogs.reporting")
            await test_bot.load_extension("cogs.registration")
            await test_bot.load_extension("cogs.server_control")
            await test_bot.load_extension("cogs.server_groups")
            for variant, expected in (
                ("report", "report"),
                ("REPORT", "report"),
                ("rEpOrt", "report"),
                ("RP", "rp"),
                ("rP", "rp"),
                ("AD_RP", "ad_rp"),
                ("REGISTER_O", "register_o"),
                ("rEnAmE_o", "rename_o"),
                ("START", "start"),
                ("BotState", "botstate"),
                ("GrOuP_JoIn", "group_join"),
            ):
                cmd = test_bot.get_command(variant)
                assert cmd is not None, f"Command variant {variant!r} failed to resolve"
                assert cmd.name == expected

    run(_verify())


def test_primary_manager_roles_cog_resolves_primary_guild_on_secondary(group_perm_env):
    """When a Primary manager runs league commands from a linked secondary, RolesBaseCog targets Primary."""
    primary_id, linked_id, _ = group_perm_env
    primary_role = SimpleNamespace(id=5001, name="Gold")
    secondary_role = SimpleNamespace(id=6001, name="Gold")
    primary_guild = SimpleNamespace(id=primary_id, name="Primary HQ", roles=[primary_role])
    secondary_guild = SimpleNamespace(id=linked_id, name="Secondary", roles=[secondary_role])
    bot = SimpleNamespace(
        get_guild=lambda gid: {primary_id: primary_guild, linked_id: secondary_guild}.get(gid)
    )
    cog = RolesManageCog(bot)
    ctx = SimpleNamespace(guild=secondary_guild, bot=bot)

    resolved = cog._resolve_primary_guild(ctx)
    assert resolved.id == primary_id

    parsed, bad, missing = cog._parse_league_lines(ctx, ["Gold 500 h 1"], target_guild=resolved)
    assert not bad
    assert not missing
    assert len(parsed) == 1
    assert parsed[0][5] == primary_role.id  # Stored Primary's role_id, NOT Secondary's!

    # If Primary guild is unreachable from bot cache, _resolve_primary_guild MUST return None
    bot_missing = SimpleNamespace(get_guild=lambda _gid: None)
    cog_missing = RolesManageCog(bot_missing)
    assert cog_missing._resolve_primary_guild(SimpleNamespace(guild=secondary_guild, bot=bot_missing)) is None


def test_round6_mother_primary_foreign_three_tier_hierarchy(group_perm_env):
    """Verify strict 3-tier hierarchy: Mother > Primary > Foreign."""
    primary_id, linked_id, standalone_id = group_perm_env

    # 1. Primary manager on Foreign server: ALLOWED on shared/Primary commands, DENIED on local controls
    prim_on_sec = _ctx(linked_id, is_manager=False, primary_manager=True, mother_manager=False)
    assert is_admin(prim_on_sec) is True
    assert is_primary_admin(prim_on_sec) is True
    assert is_local_admin(prim_on_sec) is False

    prim_on_sec_inter = _interaction(linked_id, is_manager=False, primary_manager=True, mother_manager=False)
    assert is_admin_interaction(prim_on_sec_inter) is True
    assert is_primary_admin_interaction(prim_on_sec_inter) is True
    assert is_local_admin_interaction(prim_on_sec_inter) is False

    # 2. Mother manager (PRIVATE_GUILD_ID): ALLOWED everywhere (local + shared + Primary-only)
    for target_gid in (primary_id, linked_id, standalone_id):
        mother_ctx = _ctx(target_gid, is_manager=False, primary_manager=False, mother_manager=True)
        assert has_mother_manager_role(mother_ctx.bot, 1) is True
        assert is_local_admin(mother_ctx) is True
        assert is_admin(mother_ctx) is True
        assert is_primary_admin(mother_ctx) is True

        mother_inter = _interaction(target_gid, is_manager=False, primary_manager=False, mother_manager=True)
        assert is_local_admin_interaction(mother_inter) is True
        assert is_admin_interaction(mother_inter) is True
        assert is_primary_admin_interaction(mother_inter) is True

    # 3. Primary manager is DENIED on Mother server (never inherits upward)
    prim_on_mother = _ctx(PRIVATE_GUILD_ID, is_manager=False, primary_manager=True, mother_manager=False)
    assert is_local_admin(prim_on_mother) is False
    assert is_admin(prim_on_mother) is False
    assert is_primary_admin(prim_on_mother) is False

    # 4. Verify local server-configuration commands require is_local_admin
    bot = SimpleNamespace()
    sc_cog = ServerControlCog(bot)
    assert is_local_admin in sc_cog.start.checks
    assert is_local_admin in sc_cog.shutdown.checks
    assert is_admin in sc_cog.botstate.checks

    roles_cog = RolesManageCog(bot)
    assert is_local_admin in roles_cog.lannounce.checks
    assert is_local_admin in roles_cog.lrannounce.checks

    grp_cog = ServerGroupsCog(bot)
    for cmd in (
        grp_cog.group_create,
        grp_cog.group_channel,
        grp_cog.group_disband,
        grp_cog.group_join,
        grp_cog.group_approve,
        grp_cog.group_deny,
        grp_cog.group_block,
        grp_cog.group_unblock,
        grp_cog.group_blocks,
        grp_cog.group_leave,
        grp_cog.group_kick,
    ):
        assert is_local_admin in cmd.checks, f"{cmd.name} must require is_local_admin"
    assert is_admin in grp_cog.group_info.checks


def test_decay_setup_sets_local_channel_and_rejects_cross_server_channel(group_perm_env):
    """-decay_setup configures the local server's own decay log channel without
    touching Primary's channel, and rejects channels from a different server."""
    primary_id, linked_id, _ = group_perm_env
    cog = AdminEloDecayCog(SimpleNamespace())

    # Secondary sets its own channel -> stored locally, Primary untouched.
    ctx = _ctx(linked_id, is_manager=True, primary_manager=False)
    ctx.author.mention = "<@1>"
    ctx.message = SimpleNamespace(content="-decay_setup #sec-decay")
    sec_channel = SimpleNamespace(id=9999, guild=SimpleNamespace(id=linked_id), mention="<#9999>")
    run(cog.decay_setup.callback(cog, ctx, channel=sec_channel))
    assert len(ctx.sent) == 1
    assert ctx.sent[0][1]["embed"].title == "Decay Log Channel Set"
    assert scdb.get_local_decay_log_channel_id(linked_id) == 9999
    assert elo_db.get_decay_log_channel_id(primary_id) is None

    # Cross-server channel (Primary channel passed from Secondary) -> rejected.
    ctx_bad = _ctx(linked_id, is_manager=True, primary_manager=False)
    ctx_bad.message = SimpleNamespace(content="-decay_setup #pri-decay")
    pri_channel = SimpleNamespace(id=8888, guild=SimpleNamespace(id=primary_id), mention="<#8888>")
    run(cog.decay_setup.callback(cog, ctx_bad, channel=pri_channel))
    assert len(ctx_bad.sent) == 1
    assert ctx_bad.sent[0][1]["embed"].title == "Invalid Channel"
    assert scdb.get_local_decay_log_channel_id(linked_id) == 9999


def test_round6_apply_leagues_skips_shutdown_primary_and_avoids_deleted_role(group_perm_env):
    """High #2.3 regression: _apply_leagues skips shut-down Primary and maps labels for Secondary display."""
    primary_id, linked_id, _ = group_perm_env
    scdb.set_server_active(primary_id, False)
    scdb.set_server_active(linked_id, True)
    scdb.upsert_server_league_role(linked_id, "Gold", 6001, created_by_bot=True)

    p_gold = SimpleNamespace(id=5001, name="Gold")
    s_gold = SimpleNamespace(id=6001, name="Gold")
    primary_guild = SimpleNamespace(id=primary_id, roles=[p_gold], members=[], me=None)
    sec_guild = SimpleNamespace(id=linked_id, roles=[s_gold])
    with elo_db.db_connection(primary_id) as (conn, cursor):
        cursor.execute(
            "INSERT INTO leagues (name, min_elo, max_elo, min_kind, max_kind, role_id, discovered) "
            "VALUES ('Gold', 500, NULL, 'l', 'h', 5001, 1)"
        )
        conn.commit()

    cog = RolesManageCog(SimpleNamespace())
    # Primary is shut down -> sync_league_roles must not run (updated == 0)
    updated, _assigned, _missing, _details = run(
        cog._apply_leagues(primary_guild, display_guild=sec_guild)
    )
    assert updated == 0

    # Formatting delta with mapped labels must render Secondary role mention, not Primary role ID
    delta = cog._format_league_apply_delta(
        [(10, 5001)], [], role_id_to_label={5001: "<@&6001>"}
    )
    assert "<@&6001>" in delta
    assert "<@&5001>" not in delta


def test_round6_ledit_middle_invalid_boundary_aborts_without_propagate(group_perm_env, monkeypatch):
    """Medium #9 regression: invalid boundary in _ledit_middle must abort _ledit_one cleanly."""
    primary_id, _, _ = group_perm_env
    cog = RolesEditCog(SimpleNamespace())
    ctx = _ctx(primary_id)
    ctx.channel = SimpleNamespace(id=500)
    ctx.guild.roles = [
        SimpleNamespace(id=1, name="Bronze", mention="<@&1>"),
        SimpleNamespace(id=2, name="Silver", mention="<@&2>"),
        SimpleNamespace(id=3, name="Gold", mention="<@&3>"),
    ]
    leagues = [
        ("Bronze", None, 499, "l", "n", 1, 1),
        ("Silver", 500, 699, "n", "n", 2, 1),
        ("Gold", 700, None, "n", "h", 3, 1),
    ]
    # Prompt answers: choose league #2 (Silver), edit_mode=1 (min_elo), invalid min_elo=800 (> max 699)
    answers = iter([2, 1, 800])

    async def _fake_ask(*_a, **_kw):
        return next(answers)

    monkeypatch.setattr(cog, "_ask_reply_number", _fake_ask)
    apply_mock = AsyncMock()
    prop_mock = AsyncMock()
    monkeypatch.setattr(cog, "_apply_leagues", apply_mock)
    monkeypatch.setattr("cogs.roles.edit.propagate_primary_league_changes", prop_mock)

    cancel_ev = cog._try_begin_league_task(ctx)
    run(cog._ledit_one(ctx, leagues, cancel_ev))

    apply_mock.assert_not_awaited()
    prop_mock.assert_not_awaited()
    titles = [kwargs["embed"].title for _args, kwargs in ctx.sent if "embed" in kwargs]
    assert "Invalid Boundary" in titles
    assert "League Updated" not in titles


def test_round7_dm_context_returns_false_even_for_mother_manager(group_perm_env):
    """High #2 regression: is_local_admin / is_admin / is_primary_admin must return False in DMs."""
    mother_ctx_dm = _ctx(100, is_manager=False, primary_manager=False, mother_manager=True)
    mother_ctx_dm.guild = None

    assert is_local_admin(mother_ctx_dm) is False
    assert is_admin(mother_ctx_dm) is False
    assert is_primary_admin(mother_ctx_dm) is False


def test_round7_lannounce_rejects_foreign_guild_channel_and_lhelp_is_public(group_perm_env):
    """Low #6 & #9 regressions: -lannounce rejects foreign channel; lhelp registry entry is public."""
    from utils.command_registry import lookup_command_help

    cog = RolesManageCog(SimpleNamespace())
    ctx = _ctx(200, is_manager=True)
    foreign_ch = SimpleNamespace(id=8888, guild=SimpleNamespace(id=100), mention="<#8888>")

    run(cog.lannounce.callback(cog, ctx, channel=foreign_ch))
    assert len(ctx.sent) == 1
    assert ctx.sent[0][1]["embed"].title == "Invalid Channel"
    assert scdb.get_local_announce_channel_ids(200) == []

    entry = lookup_command_help("lhelp")
    assert entry is not None
    assert entry.admin is False
    assert entry.permission == "Everyone"


def test_primary_only_and_allowed_command_decorations(group_perm_env):
    bot = SimpleNamespace()
    primary_only_prefix_cmds = [
        AdminEloDecayCog(bot).decay,
        AdminEloDecayCog(bot).reset_e,
        AdminEloRegistrationCog(bot).c_reg,
        AdminEloNicknameCog(bot).nickname,
        UtilsCog(bot).devmode,
        RolesManageCog(bot).ladd,
        RolesManageCog(bot).lapply,
        RolesManageCog(bot).lcancel,
        RolesManageCog(bot).lclear,
        RolesEditCog(bot).ledit,
        AdminImportCog(bot).set_id,
        AdminImportCog(bot).sum_lb,
    ]
    for cmd in primary_only_prefix_cmds:
        assert is_primary_admin in cmd.checks, f"{cmd.name} must require is_primary_admin"

    # Slash commands /months and /season require is_primary_admin_interaction
    season_cog = SeasonCog(bot)
    assert is_primary_admin_interaction in season_cog.months.checks
    assert is_primary_admin_interaction in season_cog.season.checks

    # Allowed on Linked servers (per-server local config / view commands)
    assert is_primary_admin not in AdminEloDecayCog(bot).decay_setup.checks
    assert is_local_admin in AdminEloDecayCog(bot).decay_setup.checks
    assert is_primary_admin not in RolesManageCog(bot).lannounce.checks
    assert is_primary_admin not in RolesManageCog(bot).lrannounce.checks
    assert is_primary_admin not in RolesViewCog(bot).ladmin.checks
    assert len(RolesViewCog(bot).lhelp.checks) == 0  # remains public!
    assert is_primary_admin not in AdminImportCog(bot).get_lb.checks


def test_primary_only_error_produces_single_friendly_embed_on_prefix_and_slash(group_perm_env):
    _, linked_id, _ = group_perm_env
    ctx = _ctx(linked_id, is_manager=True, primary_name="Main Server")
    err = PrimaryServerOnlyError(100, "Main Server")

    # Local cog handlers ignore PrimaryServerOnlyError; elobot.on_command_error sends ONCE
    run(AdminEloDecayCog(SimpleNamespace()).cog_command_error(ctx, err))
    run(RolesManageCog(SimpleNamespace()).cog_command_error(ctx, err))
    run(AdminEloNicknameCog(SimpleNamespace()).cog_command_error(ctx, err))
    assert len(ctx.sent) == 0

    run(elobot.on_command_error(ctx, err))
    assert len(ctx.sent) == 1
    embed = ctx.sent[0][1]["embed"]
    assert embed.title == "Primary Server Only"
    assert "Main Server" in embed.description

    # Slash command cog_app_command_error defers to _EloCommandTree.on_error so
    # PrimaryServerOnlyAppError is rendered ONCE (never duplicated via followup).
    inter = _interaction(linked_id, is_manager=True, primary_name="Main Server")
    app_err = PrimaryServerOnlyAppError(100, "Main Server")

    class _InterStub(discord.Interaction):
        def __init__(self, r, f):
            self._r = r
            self._f = f

        @property
        def response(self):
            return self._r

        @property
        def followup(self):
            return self._f

    stub = _InterStub(inter.response, inter.followup)
    run(SeasonCog(SimpleNamespace()).cog_app_command_error(stub, app_err))
    assert len(inter.sent) == 0
    run(elobot.bot.tree.on_error(stub, app_err))
    assert len(inter.sent) == 1
    assert inter.sent[0][1]["embed"].title == "Primary Server Only"


def test_round6_polish_ledit_secondary_mentions_and_private_guild_role_sync(
    group_perm_env, monkeypatch
):
    """Mode 1 prompts use Secondary local role mentions and PRIVATE_GUILD_ID stays active."""
    primary_id, linked_id, _ = group_perm_env
    scdb.set_server_active(primary_id, True)
    scdb.set_server_active(linked_id, True)
    scdb.upsert_server_league_role(linked_id, "Bronze", 6001, created_by_bot=True)
    scdb.upsert_server_league_role(linked_id, "Silver", 6002, created_by_bot=True)
    scdb.upsert_server_league_role(linked_id, "Gold", 6003, created_by_bot=True)

    with elo_db.db_connection(primary_id) as (conn, cursor):
        cursor.executemany(
            "INSERT INTO leagues (name, min_elo, max_elo, min_kind, max_kind, role_id, discovered) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                ("Bronze", None, 499, "l", "n", 5001, 1),
                ("Silver", 500, 699, "n", "n", 5002, 1),
                ("Gold", 700, None, "n", "h", 5003, 1),
            ],
        )
        conn.commit()

    primary_guild = SimpleNamespace(id=primary_id, name="Primary HQ", roles=[])
    sec_roles = [
        SimpleNamespace(id=6001, name="Bronze", mention="<@&6001>"),
        SimpleNamespace(id=6002, name="Silver", mention="<@&6002>"),
        SimpleNamespace(id=6003, name="Gold", mention="<@&6003>"),
    ]
    ctx = _ctx(linked_id, is_manager=False, primary_manager=True)
    ctx.channel = SimpleNamespace(id=500)
    ctx.guild.roles = sec_roles
    bot = SimpleNamespace(
        get_guild=lambda gid: {primary_id: primary_guild, linked_id: ctx.guild}.get(gid)
    )
    ctx.bot = bot

    cog = RolesEditCog(bot)
    # PRIVATE_GUILD_ID is always active even if a server_state row says 0
    scdb.set_server_active(PRIVATE_GUILD_ID, False)
    assert cog._is_guild_active_for_role_sync(PRIVATE_GUILD_ID) is True

    # Pick Silver (2) then cancel at edit_mode prompt (None) -> verify Selected League uses <@&6002>
    answers = iter([2, None])

    async def _fake_ask(*_a, **_kw):
        return next(answers)

    monkeypatch.setattr(cog, "_ask_reply_number", _fake_ask)
    cancel_ev = cog._try_begin_league_task(ctx)
    leagues = [
        ("Bronze", None, 499, "l", "n", 5001, 1),
        ("Silver", 500, 699, "n", "n", 5002, 1),
        ("Gold", 700, None, "n", "h", 5003, 1),
    ]
    run(cog._ledit_one(ctx, leagues, cancel_ev))

    selected_embeds = [
        kwargs["embed"]
        for _args, kwargs in ctx.sent
        if "embed" in kwargs and kwargs["embed"].title == "Selected League"
    ]
    assert len(selected_embeds) == 1
    assert "<@&6002>" in selected_embeds[0].description
    assert "<@&5002>" not in selected_embeds[0].description


def test_round8_ledit_mode1_aborts_if_secondary_unlinked_mid_prompt(group_perm_env, monkeypatch):
    """Low #7 regression: -ledit Mode 1 writes to primary_guild.id and aborts cleanly if unlinked mid-edit."""
    primary_id, linked_id, _ = group_perm_env
    scdb.set_server_active(primary_id, True)
    scdb.set_server_active(linked_id, True)

    with elo_db.db_connection(primary_id) as (conn, cursor):
        cursor.executemany(
            "INSERT INTO leagues (name, min_elo, max_elo, min_kind, max_kind, role_id, discovered) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                ("Silver", None, 599, "l", "n", 5001, 1),
                ("Gold", 600, None, "n", "h", 5002, 1),
            ],
        )
        conn.commit()

    primary_guild = SimpleNamespace(id=primary_id, name="Primary HQ", roles=[])
    ctx = _ctx(linked_id, is_manager=False, primary_manager=True)
    ctx.channel = SimpleNamespace(id=500)
    ctx.guild.roles = []
    bot = SimpleNamespace(
        get_guild=lambda gid: {primary_id: primary_guild, linked_id: ctx.guild}.get(gid)
    )
    ctx.bot = bot

    cog = RolesEditCog(bot)
    step = {"n": 0}

    async def _ask_then_unlink(*_a, **_kw):
        step["n"] += 1
        if step["n"] == 1:
            return 1  # select lowest league (Silver)
        # Unlink secondary before replying with new max_elo
        scdb.unlink_guild_from_group(linked_id)
        return 620

    monkeypatch.setattr(cog, "_ask_reply_number", _ask_then_unlink)
    cancel_ev = cog._try_begin_league_task(ctx)
    leagues = [
        ("Silver", None, 599, "l", "n", 5001, 1),
        ("Gold", 600, None, "n", "h", 5002, 1),
    ]
    run(cog._ledit_one(ctx, leagues, cancel_ev))

    titles = [kwargs["embed"].title for _args, kwargs in ctx.sent if "embed" in kwargs]
    assert "Edit Aborted" in titles
    assert "League Updated" not in titles
    # Primary DB untouched and no phantom DB created for secondary
    assert not elo_db.db_exists(linked_id)
    with elo_db.db_connection(primary_id) as (_conn, cursor):
        cursor.execute("SELECT name, max_elo FROM leagues WHERE name='Silver'")
        assert cursor.fetchone() == ("Silver", 599)
