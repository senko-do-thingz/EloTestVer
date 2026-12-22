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
from utils.guards import (
    PrimaryServerOnlyAppError,
    PrimaryServerOnlyError,
    has_primary_manager_role,
    is_admin,
    is_admin_interaction,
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
    user_id: int = 1,
    primary_name: str = "Primary HQ",
):
    roles = [SimpleNamespace(name="Elo Bot Manager")] if is_manager else []
    primary_roles = [SimpleNamespace(name="Elo Bot Manager")] if primary_manager else []
    primary_members = {user_id: SimpleNamespace(id=user_id, roles=primary_roles)}
    primary_guild = SimpleNamespace(
        id=100,
        name=primary_name,
        get_member=lambda uid: primary_members.get(uid),
    )
    bot = SimpleNamespace(
        get_guild=lambda gid: primary_guild if gid == 100 else None
    )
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
    user_id: int = 1,
    primary_name: str = "Primary HQ",
):
    roles = [SimpleNamespace(name="Elo Bot Manager")] if is_manager else []
    primary_roles = [SimpleNamespace(name="Elo Bot Manager")] if primary_manager else []
    primary_members = {user_id: SimpleNamespace(id=user_id, roles=primary_roles)}
    primary_guild = SimpleNamespace(
        id=100,
        name=primary_name,
        get_member=lambda uid: primary_members.get(uid),
    )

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
    client = SimpleNamespace(
        get_guild=lambda gid: primary_guild if gid == 100 else None
    )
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
                ("REGISTER_OID", "register_o"),
                ("rEnAmE_oId", "rename_o"),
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


def test_primary_only_and_allowed_command_decorations(group_perm_env):
    bot = SimpleNamespace()
    primary_only_prefix_cmds = [
        AdminEloDecayCog(bot).decay,
        AdminEloDecayCog(bot).decay_setup,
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

    # Allowed on Linked servers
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

    # Slash command cog_app_command_error renders PrimaryServerOnlyAppError once
    inter = _interaction(linked_id, is_manager=True, primary_name="Main Server")
    app_err = PrimaryServerOnlyAppError(100, "Main Server")
    # Make send_special_check_error recognize our stub interaction via monkeypatch? Wait -
    # isinstance(inter, discord.Interaction) is False for SimpleNamespace; test with subclass!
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
    assert len(inter.sent) == 1
    assert inter.sent[0][1]["embed"].title == "Primary Server Only"
