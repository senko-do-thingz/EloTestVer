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


def _ctx(guild_id: int, *, is_manager: bool = True, primary_name: str = "Primary HQ"):
    roles = [SimpleNamespace(name="Elo Bot Manager")] if is_manager else []
    bot = SimpleNamespace(
        get_guild=lambda gid: SimpleNamespace(id=gid, name=primary_name) if gid == 100 else None
    )
    sent = []

    async def _send(*args, **kwargs):
        sent.append((args, kwargs))

    return SimpleNamespace(
        guild=SimpleNamespace(id=guild_id, name=f"Guild {guild_id}"),
        author=SimpleNamespace(id=1, roles=roles),
        bot=bot,
        send=_send,
        sent=sent,
    )


def _interaction(guild_id: int, *, is_manager: bool = True, primary_name: str = "Primary HQ"):
    class FakeMember(discord.Member):
        pass

    # Use a plain mock with isinstance bypassed? No - construct real-enough subclass or monkeypatch
    roles = [SimpleNamespace(name="Elo Bot Manager")] if is_manager else []
    user = object.__new__(discord.Member)
    object.__setattr__(user, "_roles", SimpleNamespace())
    # Simpler: mock discord.Member check via subclass
    class _MemberStub(discord.Member):
        def __init__(self, r):
            self._r = r

        @property
        def roles(self):
            return self._r

    member = _MemberStub(roles)
    sent = []

    async def _send_msg(*args, **kwargs):
        sent.append((args, kwargs))

    resp = SimpleNamespace(is_done=lambda: False, send_message=_send_msg)
    client = SimpleNamespace(
        get_guild=lambda gid: SimpleNamespace(id=gid, name=primary_name) if gid == 100 else None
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
    assert is_primary_admin(_ctx(linked_id, is_manager=False)) is False

    # Linked admin raises PrimaryServerOnlyError with primary's name
    with pytest.raises(PrimaryServerOnlyError) as exc_info:
        is_primary_admin(_ctx(linked_id, is_manager=True, primary_name="Main Server"))
    assert exc_info.value.primary_guild_id == primary_id
    assert exc_info.value.primary_name == "Main Server"


def test_is_primary_admin_interaction_checks(group_perm_env):
    primary_id, linked_id, standalone_id = group_perm_env

    assert is_primary_admin_interaction(_interaction(standalone_id)) is True
    assert is_primary_admin_interaction(_interaction(primary_id)) is True
    assert is_primary_admin_interaction(_interaction(linked_id, is_manager=False)) is False

    with pytest.raises(PrimaryServerOnlyAppError) as exc_info:
        is_primary_admin_interaction(_interaction(linked_id, is_manager=True, primary_name="Main Server"))
    assert exc_info.value.primary_guild_id == primary_id
    assert "Main Server" in str(exc_info.value)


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
