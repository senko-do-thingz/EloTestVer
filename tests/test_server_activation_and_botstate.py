"""Tests for Task 02: /start, /shutdown, execution gate, counting gate, -info, and -botstate."""
from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from config import PRIVATE_GUILD_ID
import db.elo_db as elo_db
import db.server_control_db as scdb
import elobot
from cogs.counting import Counting
from cogs.help import HelpCog, build_overview_embed
from cogs.server_control import ServerControlCog
from utils.guards import (
    ServerInactiveAppError,
    ServerInactiveError,
    check_guild_active_for_command,
    is_special_check_error,
    send_special_check_error,
)


def run(coro):
    try:
        loop = asyncio.get_event_loop()
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
    return loop.run_until_complete(coro)


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    monkeypatch.setattr(elo_db, "DB_FOLDER", str(tmp_path))
    monkeypatch.setattr(elo_db, "_migrated_dbs", set())
    monkeypatch.setattr(scdb, "_migrated_control_dbs", set())
    return tmp_path


def _make_role(role_id: int, name: str, position: int = 1):
    r = SimpleNamespace(id=role_id, name=name, mention=f"<@&{role_id}>", position=position)
    # Support >= comparison used for role hierarchy checks
    class _Role:
        def __init__(self, rid, nm, pos):
            self.id = rid
            self.name = nm
            self.mention = f"<@&{rid}>"
            self.position = pos

        def __ge__(self, other):
            return self.position >= other.position

        def __lt__(self, other):
            return self.position < other.position

    return _Role(role_id, name, position)


def _make_guild(guild_id: int, name: str = "Test Guild", *, manage_roles: bool = True, roles=None, channels=None):
    perms = SimpleNamespace(
        view_channel=True,
        send_messages=True,
        embed_links=True,
        attach_files=True,
        add_reactions=True,
        manage_roles=manage_roles,
    )
    top_role = _make_role(99999, "EloBot", position=100)
    me = SimpleNamespace(guild_permissions=perms, top_role=top_role)
    channel_map = {c.id: c for c in (channels or [])}
    return SimpleNamespace(
        id=guild_id,
        name=name,
        me=me,
        roles=list(roles or []),
        get_channel=lambda cid: channel_map.get(cid),
    )


def _make_ctx(guild, *, is_manager: bool = True, cmd_name: str = "stats"):
    roles = [SimpleNamespace(name="Elo Bot Manager")] if is_manager else []
    author = SimpleNamespace(id=42, mention="<@42>", roles=roles)
    sent = []

    async def _send(*args, **kwargs):
        sent.append((args, kwargs))

    ctx = SimpleNamespace(
        guild=guild,
        author=author,
        command=SimpleNamespace(name=cmd_name, root_parent=None),
        send=_send,
        sent=sent,
    )
    return ctx


def test_execution_gate_allows_dm_private_exempt_and_active(isolated_env):
    # DM always allowed (e.g. /msg)
    assert check_guild_active_for_command(None, "msg") is True
    # Private guild always allowed
    assert check_guild_active_for_command(PRIVATE_GUILD_ID, "stats") is True

    # New guild is shut down by default
    assert check_guild_active_for_command(555, "stats") is False
    assert check_guild_active_for_command(555, "report") is False

    # Exempt commands allowed while shut down (including setup group commands)
    for cmd in ("start", "shutdown", "info", "botstate", "help", "adhelp", "group_join", "group_info", "group_leave"):
        assert check_guild_active_for_command(555, cmd) is True

    # After activation, regular commands are allowed
    scdb.set_server_active(555, True, updated_by=42)
    assert check_guild_active_for_command(555, "stats") is True


def test_start_and_shutdown_commands_and_no_phantom_db(isolated_env, monkeypatch):
    bot = SimpleNamespace(
        user=SimpleNamespace(id=1, display_avatar=SimpleNamespace(url="https://example.com/a.png")),
        commands=[],
        tree=SimpleNamespace(get_commands=lambda: []),
        get_guild=lambda gid: None,
    )
    monkeypatch.setattr("cogs.server_control.bot_log", AsyncMock())

    sc_cog = ServerControlCog(bot)
    help_cog = HelpCog(bot)
    guild = _make_guild(777, "Brand New Server")

    # on_guild_join records explicit shutdown
    run(sc_cog.on_guild_join(guild))
    assert scdb.is_server_active(777) is False

    # -info and -botstate while shut down must NOT create databases/777.db
    info_ctx = _make_ctx(guild, is_manager=False, cmd_name="info")
    run(help_cog.info.callback(help_cog, info_ctx))
    assert not elo_db.db_exists(777)
    info_embed = info_ctx.sent[0][1]["embed"]
    fields = {f.name: f.value for f in info_embed.fields}
    assert fields["Bot Status"] == "Shut down"
    assert fields["Season"] == "Not initialised yet"

    bs_ctx = _make_ctx(guild, is_manager=True, cmd_name="botstate")
    run(sc_cog.botstate.callback(sc_cog, bs_ctx))
    assert not elo_db.db_exists(777)
    bs_embed = bs_ctx.sent[0][1]["embed"]
    bs_fields = {f.name: f.value for f in bs_embed.fields}
    assert bs_fields["Bot State"] == "Shut down"
    assert "Action Needed" in bs_fields["Verdict"]

    # -help shows shutdown banner while inactive
    help_embed = build_overview_embed(777)
    assert "shut down" in help_embed.description.lower()

    # /start activates server
    start_ctx = _make_ctx(guild, is_manager=True, cmd_name="start")
    run(sc_cog.start.callback(sc_cog, start_ctx))
    assert scdb.is_server_active(777) is True
    assert "shut down" not in build_overview_embed(777).description.lower()

    # /shutdown deactivates server
    shut_ctx = _make_ctx(guild, is_manager=True, cmd_name="shutdown")
    run(sc_cog.shutdown.callback(sc_cog, shut_ctx))
    assert scdb.is_server_active(777) is False


def test_botstate_linked_server_does_not_demand_primary_only_settings(isolated_env):
    primary_id = 100
    linked_id = 200
    scdb.create_group(primary_id, "Alpha", 9001)
    scdb.link_guild_to_group(linked_id, primary_id)
    scdb.set_server_active(linked_id, True)
    scdb.set_server_active(primary_id, True)

    # Create Primary DB with season & 1 league
    elo_db.set_max_month(primary_id, 3)
    elo_db.set_season_month(primary_id, 2, 1)
    with elo_db.db_connection(primary_id) as (conn, cursor):
        cursor.execute(
            "INSERT INTO leagues (name, min_elo, max_elo, min_kind, max_kind, role_id, discovered) "
            "VALUES ('Gold', 500, 600, 'l', 'h', 1111, 1)"
        )
        conn.commit()

    # Map Gold role & local announce on linked server
    scdb.upsert_server_league_role(linked_id, "Gold", 2222, created_by_bot=True)
    scdb.add_local_announce_channel_id(linked_id, 888)

    announce_ch = SimpleNamespace(id=888, mention="<#888>")
    gold_role = _make_role(2222, "Gold", position=10)
    linked_guild = _make_guild(linked_id, "Secondary Guild", roles=[gold_role], channels=[announce_ch])
    primary_guild = _make_guild(primary_id, "Primary Guild")

    bot = SimpleNamespace(get_guild=lambda gid: {primary_id: primary_guild, linked_id: linked_guild}.get(gid))
    cog = ServerControlCog(bot)
    embed = cog.build_botstate_embed(linked_guild)
    fields = {f.name: f.value for f in embed.fields}

    assert "Not set" in fields["Monthly Decay Log Channel"]
    assert "Managed by Primary" not in fields["Monthly Decay Log Channel"]
    assert "Managed by Primary" in fields["Server Nickname"]
    assert "1/1 league role(s) mapped" in fields["Leagues & Roles"]
    assert "All Set" in fields["Verdict"]

    # When the linked server has its own decay log channel configured (either
    # via -decay_setup or preserved from its pre-link DB), botstate shows it.
    scdb.set_local_decay_log_channel_id(linked_id, 777)
    decay_ch = SimpleNamespace(id=777, mention="<#777>")
    linked_guild_with_decay = _make_guild(
        linked_id, "Secondary Guild", roles=[gold_role], channels=[announce_ch, decay_ch]
    )
    bot_with_decay = SimpleNamespace(
        get_guild=lambda gid: {primary_id: primary_guild, linked_id: linked_guild_with_decay}.get(gid),
        get_channel=lambda cid: {777: decay_ch}.get(cid),
    )
    cog2 = ServerControlCog(bot_with_decay)
    embed2 = cog2.build_botstate_embed(linked_guild_with_decay)
    fields2 = {f.name: f.value for f in embed2.fields}
    assert fields2["Monthly Decay Log Channel"] == "<#777>"
    assert "All Set" in fields2["Verdict"]


def test_post_decay_log_broadcasts_to_all_active_group_servers_including_prelink_db(isolated_env):
    from utils.elo_decay import post_decay_log

    primary_id, linked_active_id, linked_off_id = 5101, 5202, 5303

    # Pre-link secondary already configured its decay channel in its own DB.
    elo_db.set_decay_log_channel_id(linked_active_id, 9202)
    elo_db.set_decay_log_channel_id(primary_id, 9101)

    scdb.create_group(primary_id, "BroadcastGroup", 9000)
    scdb.link_guild_to_group(linked_active_id, primary_id)
    scdb.link_guild_to_group(linked_off_id, primary_id)
    scdb.set_server_active(primary_id, True)
    scdb.set_server_active(linked_active_id, True)
    scdb.set_server_active(linked_off_id, False)
    scdb.set_local_decay_log_channel_id(linked_off_id, 9303)

    # Pre-link secondary channel is automatically discovered without re-running -decay_setup.
    assert scdb.get_local_decay_log_channel_id(linked_active_id) == 9202
    assert scdb.get_group_decay_log_channel_ids(primary_id) == [9101, 9202]

    ch_pri = SimpleNamespace(id=9101, send=AsyncMock())
    ch_sec = SimpleNamespace(id=9202, send=AsyncMock())
    ch_off = SimpleNamespace(id=9303, send=AsyncMock())
    bot = SimpleNamespace(
        get_channel=lambda cid: {9101: ch_pri, 9202: ch_sec, 9303: ch_off}.get(cid)
    )
    primary_embed = discord.Embed(
        title="Elo Decay Applied",
        description="Transition\n\n**File export log:**\n- lb/file\n\nAlice: 600 -> 580",
    )
    secondary_embed = discord.Embed(
        title="Elo Decay Applied",
        description="Transition\n\nAlice: 600 -> 580",
    )

    run(post_decay_log(bot, primary_id, primary_embed, secondary_embed=secondary_embed))
    ch_pri.send.assert_awaited_once_with(embed=primary_embed)
    ch_sec.send.assert_awaited_once_with(embed=secondary_embed)
    ch_off.send.assert_not_awaited()


def test_purge_old_match_history_sends_archive_file_only_to_private_log(isolated_env):
    from config import PRIVATE_GUILD_ID
    from db.match_history_db import add_match_history_row
    from utils.elo_decay import purge_old_match_history

    primary_id, linked_id = 6101, 6202
    elo_db.set_decay_log_channel_id(primary_id, 9611)
    elo_db.set_log_channel_id(PRIVATE_GUILD_ID, 9699)
    scdb.create_group(primary_id, "ArchiveGroup", 9600)
    scdb.link_guild_to_group(linked_id, primary_id)
    scdb.set_server_active(primary_id, True)
    scdb.set_server_active(linked_id, True)
    scdb.set_local_decay_log_channel_id(linked_id, 9622)

    with elo_db.db_connection(primary_id) as (conn, cursor):
        cursor.execute("INSERT INTO players (id, name, elo) VALUES ('1', 'Alice', 600)")
        add_match_history_row(
            cursor,
            match_id=1001,
            player_id="1",
            opponent_name="Bob",
            wins=3,
            losses=1,
            elo_init=580,
            elo_final=600,
            played_at=1_700_000_000,
            season=1,
            month=1,
        )
        conn.commit()

    ch_pri = SimpleNamespace(id=9611, send=AsyncMock())
    ch_sec = SimpleNamespace(id=9622, send=AsyncMock())
    ch_priv_log = SimpleNamespace(id=9699, send=AsyncMock())
    bot = SimpleNamespace(
        get_channel=lambda cid: {9611: ch_pri, 9622: ch_sec, 9699: ch_priv_log}.get(cid)
    )

    # New cursor is Season 1, Month 3 -> 2 months behind is Season 1, Month 1.
    run(purge_old_match_history(bot, primary_id, 1, 3))
    ch_priv_log.send.assert_awaited_once()
    assert ch_priv_log.send.await_args.kwargs.get("file") is not None
    ch_pri.send.assert_not_awaited()
    ch_sec.send.assert_not_awaited()


def test_counting_listener_ignores_messages_when_shut_down(isolated_env):
    counting = Counting(bot=SimpleNamespace(guilds=[]))
    counting.loaded_guilds.add(303)
    counting.counting_channels[999] = {"current": 1, "last_user": None}

    msg = SimpleNamespace(
        author=SimpleNamespace(id=50, bot=False, mention="<@50>"),
        guild=SimpleNamespace(id=303),
        channel=SimpleNamespace(id=999, send=AsyncMock()),
        content="1",
        add_reaction=AsyncMock(),
        reply=AsyncMock(),
    )
    # Server 303 is shut down -> listener must ignore message
    run(counting.on_message(msg))
    msg.add_reaction.assert_not_called()
    assert counting.counting_channels[999]["current"] == 1


def test_global_prefix_check_and_cog_error_handler_produce_single_embed(isolated_env):
    guild = _make_guild(404, "Inactive Server")
    ctx = _make_ctx(guild, is_manager=False, cmd_name="stats")

    # Global check raises ServerInactiveError
    with pytest.raises(ServerInactiveError):
        run(elobot._global_server_active_check(ctx))

    err = ServerInactiveError(404)
    assert is_special_check_error(err) is True

    # HelpCog.cog_command_error must ignore it (no "Permission Denied" sent)
    help_cog = HelpCog(bot=SimpleNamespace())
    run(help_cog.cog_command_error(ctx, err))
    assert len(ctx.sent) == 0

    # Central on_command_error sends exactly ONE shutdown embed
    run(elobot.on_command_error(ctx, err))
    assert len(ctx.sent) == 1
    assert ctx.sent[0][1]["embed"].title == "Bot Is Shut Down"


def test_one_time_startup_seeding_ignores_new_servers_on_restart(isolated_env):
    # Pre-existing Elo DB for guild 1001
    with elo_db.db_connection(1001) as (conn, _c):
        conn.commit()

    seeded = elobot.seed_existing_elo_servers_on_startup()
    assert seeded == 1
    assert scdb.is_server_active(1001) is True

    # New server 2002 joins and even gets a DB later; restart must NOT activate it
    scdb.ensure_server_state_row(2002, default_active=False)
    with elo_db.db_connection(2002) as (conn, _c):
        conn.commit()
    assert elobot.seed_existing_elo_servers_on_startup() == 0
    assert scdb.is_server_active(2002) is False


def test_botstate_optional_nickname_does_not_block_all_set(isolated_env):
    gid = 505
    scdb.set_server_active(gid, True)
    elo_db.set_max_month(gid, 3)
    elo_db.set_season_month(gid, 1, 1)
    elo_db.set_decay_log_channel_id(gid, 9001)
    with elo_db.db_connection(gid) as (conn, cursor):
        cursor.execute(
            "INSERT INTO leagues (name, min_elo, max_elo, min_kind, max_kind, role_id, discovered) "
            "VALUES ('Gold', 500, NULL, 'l', 'h', 1111, 1)"
        )
        conn.commit()
    scdb.add_local_announce_channel_id(gid, 9002)

    guild = _make_guild(
        gid,
        "Standalone Ready",
        roles=[_make_role(1111, "Gold", position=10)],
        channels=[
            SimpleNamespace(id=9001, mention="<#9001>"),
            SimpleNamespace(id=9002, mention="<#9002>"),
        ],
    )
    cog = ServerControlCog(SimpleNamespace(get_guild=lambda _id: guild))
    embed = cog.build_botstate_embed(guild)
    fields = {f.name: f.value for f in embed.fields}

    # Nickname is NOT set, yet Verdict MUST be All Set (green) with Optional Recommendations
    assert embed.color == discord.Color.green()
    assert "All Set" in fields["Verdict"]
    assert "Optional Recommendations" in fields["Verdict"]
    assert "-nickname" in fields["Verdict"]


def test_round3_leaderboard_view_init_and_seasonal_views_modal_shutdown_gate(isolated_env):
    from cogs.leaderboard import LeaderboardView
    from cogs.seasonal_lb.season_view import MonthView, SeasonView
    from cogs.seasonal_lb.lb_view import PlayerSearchModal

    # Bug #1 regression: LeaderboardView must initialize refresh_button and rebuild layout
    async def _check_views():
        ctx = SimpleNamespace(
            guild=SimpleNamespace(id=606),
            author=SimpleNamespace(id=1),
        )
        lb_view = LeaderboardView(ctx)
        assert hasattr(lb_view, "refresh_button")
        lb_view._rebuild_layout("lb.png", None)

        # Bug #5 regression: SeasonView, MonthView, and PlayerSearchModal enforce /shutdown gate
        sent = []

        async def _resp_send(*args, **kwargs):
            sent.append(kwargs)

        class _InterStub(discord.Interaction):
            def __init__(self, gid: int):
                self._gid = gid
                self._r = SimpleNamespace(is_done=lambda: False, send_message=_resp_send)
                self._f = SimpleNamespace(send=_resp_send)

            @property
            def guild_id(self):
                return self._gid

            @property
            def response(self):
                return self._r

            @property
            def followup(self):
                return self._f

        inter = _InterStub(606)  # 606 is shut down
        assert await lb_view.interaction_check(inter) is False
        assert await SeasonView(["Season 1"], "lb/606", 606).interaction_check(inter) is False
        assert await MonthView("Season 1", ["Month 1"], "lb/606", 606).interaction_check(inter) is False

        modal = PlayerSearchModal(SimpleNamespace(mpath="lb/606/Season 1/Month 1", lb_guild_id=606))
        await modal.on_submit(inter)
        assert len(sent) == 4
        assert all(s["embed"].title == "Bot Is Shut Down" for s in sent)

    run(_check_views())


def test_round6_prefix_help_in_dm_and_botstate_edge_cases(isolated_env):
    """Low #10 & #11 regressions: -help works in DM; -botstate handles uncached me and inactive Primary fallback."""
    help_cog = HelpCog(bot=SimpleNamespace())
    sent_dm = []

    async def _dm_send(*args, **kwargs):
        sent_dm.append(kwargs)

    dm_ctx = SimpleNamespace(guild=None, author=SimpleNamespace(id=1), send=_dm_send)
    run(help_cog._help_impl(dm_ctx))
    assert len(sent_dm) == 1
    assert "Help" in sent_dm[0]["embed"].title

    # -botstate when guild.me is None reports Unknown (not "All required permissions granted")
    scdb.create_group(100, "Alpha", 9000)
    scdb.link_guild_to_group(200, 100)
    scdb.set_server_active(100, False)  # Primary is shut down!
    scdb.set_server_active(200, True)
    scdb.add_local_announce_channel_id(100, 7777)

    sec_guild = SimpleNamespace(
        id=200,
        name="Linked",
        roles=[],
        me=None,
        get_channel=lambda _cid: None,
    )
    prim_guild = SimpleNamespace(
        id=100,
        name="Primary",
        roles=[],
        get_channel=lambda _cid: None,
    )
    bot = SimpleNamespace(get_guild=lambda gid: {100: prim_guild, 200: sec_guild}.get(gid))
    embed = ServerControlCog(bot).build_botstate_embed(sec_guild)
    fields = {f.name: f.value for f in embed.fields}
    assert "Unavailable" in fields["Bot Permissions"]
    assert "falls back to Primary" not in fields["League Announce Channel(s)"]


def test_round7_shutdown_rejected_on_mother_server(isolated_env):
    """Medium #4 regression: /shutdown on PRIVATE_GUILD_ID rejects without mutating server_state."""
    from config import PRIVATE_GUILD_ID

    mother_guild = _make_guild(PRIVATE_GUILD_ID, "Mother Server")
    ctx = _make_ctx(mother_guild, is_manager=True, cmd_name="shutdown")
    cog = ServerControlCog(SimpleNamespace(get_guild=lambda _id: mother_guild))

    run(cog.shutdown.callback(cog, ctx))
    assert len(ctx.sent) == 1
    assert ctx.sent[0][1]["embed"].title == "Cannot Shut Down Management Server"
    assert scdb.get_server_state(PRIVATE_GUILD_ID) is None
    assert scdb.is_server_active(PRIVATE_GUILD_ID) is True


def test_round8_shutdown_cancels_inflight_start_reconcile_task(isolated_env):
    """Medium #3 regression: /shutdown immediately cancels an in-flight /start reconcile task."""
    from utils.league import _secondary_sync_tasks, register_secondary_sync_task

    gid = 555001
    scdb.set_server_active(gid, True)
    guild = _make_guild(gid, "Active Server")
    ctx = _make_ctx(guild, is_manager=True, cmd_name="shutdown")
    cog = ServerControlCog(SimpleNamespace(get_guild=lambda _id: guild, get_channel=lambda _cid: None))

    async def _run_case():
        cancelled = False

        async def _slow_reconcile():
            nonlocal cancelled
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                cancelled = True
                raise

        register_secondary_sync_task(gid, _slow_reconcile())
        await asyncio.sleep(0)
        assert gid in _secondary_sync_tasks

        await cog.shutdown.callback(cog, ctx)
        assert cancelled is True
        assert gid not in _secondary_sync_tasks
        assert scdb.is_server_active(gid) is False

    run(_run_case())



def test_round9_autocomplete_bypasses_tree_gate_and_start_repairs_active_guild(isolated_env):
    """High #1, Medium #5, Low #5/#6/#7 regressions: autocomplete bypass, /start repair, hierarchy check, ephemeral hybrid deny, adhelp autocomplete gate."""
    from discord.ext import commands
    from cogs.help import adhelp_command_autocomplete
    from utils.command_registry import lookup_command_help
    from utils.league import _secondary_sync_tasks, cancel_secondary_sync_task, set_leagues

    # High #1: autocomplete on a shut-down guild must NOT raise ServerInactiveAppError
    scdb.set_server_active(777001, False)
    ac_inter = SimpleNamespace(
        type=discord.InteractionType.autocomplete,
        guild_id=777001,
        command=SimpleNamespace(name="compare", root_parent=None),
    )
    assert run(elobot.bot.tree.interaction_check(ac_inter)) is True

    # Low #7: reset_e registered in COMMAND_HELP with accurate description; adhelp autocomplete gated to admins
    reset_e_entry = lookup_command_help("reset_e")
    assert reset_e_entry is not None
    assert "wins/losses" not in reset_e_entry.description.lower()
    non_admin_inter = SimpleNamespace(
        guild=SimpleNamespace(id=777002),
        user=SimpleNamespace(id=1, roles=[]),
    )
    assert run(adhelp_command_autocomplete(non_admin_inter, "")) == []

    # Low #6: hybrid admin slash Permission Denied uses ephemeral=True
    sent_hybrid = []

    async def _send_hybrid(*args, **kwargs):
        sent_hybrid.append((args, kwargs))

    hybrid_ctx = SimpleNamespace(
        interaction=SimpleNamespace(id=123),
        send=_send_hybrid,
    )
    sc_cog = ServerControlCog(
        SimpleNamespace(get_guild=lambda _gid: None, get_channel=lambda _cid: None)
    )
    run(sc_cog.cog_command_error(hybrid_ctx, commands.CheckFailure("denied")))
    assert len(sent_hybrid) == 1
    assert sent_hybrid[0][1].get("ephemeral") is True

    # Low #5: /botstate flags role hierarchy issue on Standalone/Primary servers
    p_id = 777010
    scdb.set_server_active(p_id, True)
    set_leagues(p_id, [("Gold", 500, None, "n", "h", 5001, 1)])

    class _RolePos:
        def __init__(self, rid, name, pos):
            self.id = rid
            self.name = name
            self.position = pos

        def __ge__(self, other):
            return self.position >= other.position

    r_gold = _RolePos(5001, "Gold", 10)
    r_bot = _RolePos(9999, "EloBot", 5)
    p_guild = _make_guild(p_id, "Primary", roles=[r_gold, r_bot])
    p_guild.me.top_role = r_bot
    embed = sc_cog.build_botstate_embed(p_guild)
    assert "above bot's top role" in embed.fields[3].value
    assert any("Move the bot's role above" in f.value for f in embed.fields)

    # Medium #5: /start on an ALREADY ACTIVE linked secondary with missing role mappings still reconciles
    s_id = 777020
    scdb.create_group(p_id, "RepairGroup", 9000)
    scdb.link_guild_to_group(s_id, p_id)
    scdb.set_server_active(s_id, True)
    s_guild = _make_guild(s_id, "Secondary", roles=[])
    s_ctx = _make_ctx(s_guild, is_manager=True, cmd_name="start")
    bot = SimpleNamespace(get_guild=lambda gid: {p_id: p_guild, s_id: s_guild}.get(gid), get_channel=lambda _cid: None)
    sc_cog2 = ServerControlCog(bot)

    async def _run_repair():
        await sc_cog2.start.callback(sc_cog2, s_ctx)
        assert "Synchronising linked group league roles" in s_ctx.sent[0][1]["embed"].description
        await cancel_secondary_sync_task(s_id)
        assert s_id not in _secondary_sync_tasks

    run(_run_repair())

    # Active linked secondary with retained stale role mapping after Primary cleared all leagues still needs reconcile
    set_leagues(p_id, [])
    scdb.upsert_server_league_role(s_id, "StaleRemoved", 6001, created_by_bot=True)
    assert sc_cog2._needs_active_reconcile(s_guild) is True


def test_shutdown_cancels_pending_reports(isolated_env):
    """/shutdown immediately cancels pending reports for the guild so locks are released."""
    gid = 778001
    scdb.set_server_active(gid, True)
    guild = _make_guild(gid, "ActiveGuild")
    ctx = _make_ctx(guild, is_manager=True, cmd_name="shutdown")

    cancelled = []
    fake_reporting = SimpleNamespace(
        cancel_pending_reports_for_guild=lambda g: cancelled.append(g)
    )
    bot = SimpleNamespace(
        get_guild=lambda g: guild if g == gid else None,
        get_channel=lambda _cid: None,
        get_cog=lambda name: fake_reporting if name == "ReportingCog" else None,
    )
    cog = ServerControlCog(bot)
    run(cog.shutdown.callback(cog, ctx))

    assert scdb.is_server_active(gid) is False
    assert cancelled == [gid]
