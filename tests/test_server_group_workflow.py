"""Tests for Task 05: self-service server group workflow, DynamicItem persistence, atomic approval, blocklist, disband, and on_guild_remove."""
from __future__ import annotations

import asyncio
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from config import NO_EMOJI, YES_EMOJI
import db.elo_db as elo_db
import db.server_control_db as scdb
from cogs.server_groups import GroupApprovalButton, ServerGroupsCog, build_group_approval_view


def run(coro):
    try:
        loop = asyncio.get_event_loop()
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
    return loop.run_until_complete(coro)


@pytest.fixture
def group_env(tmp_path, monkeypatch):
    monkeypatch.setattr(elo_db, "DB_FOLDER", str(tmp_path))
    monkeypatch.setattr(elo_db, "_migrated_dbs", set())
    monkeypatch.setattr(scdb, "_migrated_control_dbs", set())
    return tmp_path


class _FakeChannel:
    def __init__(self, cid: int, guild_id: int, *, send_ok: bool = True):
        self.id = cid
        self.guild = SimpleNamespace(id=guild_id)
        self.mention = f"<#{cid}>"
        self._send_ok = send_ok
        self.sent = []
        self.messages = {}

    def permissions_for(self, _me):
        return SimpleNamespace(send_messages=self._send_ok, embed_links=self._send_ok)

    async def send(self, *args, **kwargs):
        mid = 50000 + len(self.sent) + 1
        edits = []

        async def _edit(*ea, **ek):
            edits.append((ea, ek))

        msg = SimpleNamespace(id=mid, edit=_edit, edits=edits, args=args, kwargs=kwargs)
        self.sent.append(msg)
        self.messages[mid] = msg
        return msg

    async def fetch_message(self, mid: int):
        return self.messages[mid]


def _make_guild(gid: int, name: str, *, manage_roles: bool = True, channels=None, roles=None):
    ch_map = {c.id: c for c in (channels or [])}
    me = SimpleNamespace(guild_permissions=SimpleNamespace(manage_roles=manage_roles))
    return SimpleNamespace(
        id=gid,
        name=name,
        member_count=25,
        me=me,
        roles=list(roles or [SimpleNamespace(name="Elo Bot Manager", mention="<@&999>")]),
        get_channel=lambda cid: ch_map.get(cid),
    )


def _make_ctx(guild, bot, *, user_id: int = 42, is_manager: bool = True):
    roles = [SimpleNamespace(name="Elo Bot Manager")] if is_manager else []
    author = SimpleNamespace(id=user_id, mention=f"<@{user_id}>", roles=roles)
    sent = []

    async def _send(*args, **kwargs):
        msg = SimpleNamespace(
            id=70000 + len(sent) + 1,
            add_reaction=AsyncMock(),
            remove_reaction=AsyncMock(),
            edit=AsyncMock(),
            args=args,
            kwargs=kwargs,
        )
        sent.append(msg)
        return msg

    return SimpleNamespace(guild=guild, author=author, bot=bot, send=_send, sent=sent)


def test_dynamic_item_template_parses_custom_id_without_state():
    pattern = re.compile(GroupApprovalButton.__discord_ui_compiled_template__.pattern)
    match = pattern.fullmatch("group_req:approve:42")
    assert match is not None
    item = run(GroupApprovalButton.from_custom_id(None, None, match))
    assert item.action == "approve"
    assert item.request_id == 42
    assert item.custom_id == "group_req:approve:42"


def test_full_create_join_approve_leave_kick_block_and_expire_flow(group_env):
    req_ch = _FakeChannel(9001, 100)
    req_ch_2 = _FakeChannel(9002, 100)
    primary_guild = _make_guild(100, "Primary HQ", channels=[req_ch, req_ch_2])
    sec_no_perm = _make_guild(201, "NoPerm Guild", manage_roles=False)
    sec_ok = _make_guild(202, "Secondary Ok", manage_roles=True)
    sec_block = _make_guild(203, "Spam Guild", manage_roles=True)

    guilds = {g.id: g for g in (primary_guild, sec_no_perm, sec_ok, sec_block)}
    channels = {9001: req_ch, 9002: req_ch_2}

    bot = SimpleNamespace(
        user=SimpleNamespace(id=1),
        get_guild=lambda gid: guilds.get(gid),
        get_channel=lambda cid: channels.get(cid),
        get_user=lambda uid: SimpleNamespace(id=uid, send=AsyncMock()),
    )
    cog = ServerGroupsCog(bot)

    # 1. Create group (Primary must be active to accept join requests)
    scdb.set_server_active(100, True)
    ctx_p = _make_ctx(primary_guild, bot)
    run(cog.group_create.callback(cog, ctx_p, "Alpha", req_ch))
    assert scdb.is_group_primary(100) is True

    # 2. Join blocked immediately when Manage Roles is missing
    ctx_np = _make_ctx(sec_no_perm, bot)
    run(cog.group_join.callback(cog, ctx_np, group_name="Alpha"))
    assert "Manage Roles" in ctx_np.sent[-1].kwargs["embed"].description
    assert len(req_ch.sent) == 0

    # 3. Valid join request sends embed + pings Elo Bot Manager + stores channel_id/message_id
    ctx_ok = _make_ctx(sec_ok, bot, user_id=77)
    run(cog.group_join.callback(cog, ctx_ok, group_name="alpha"))
    assert len(req_ch.sent) == 1
    assert "<@&999>" in (req_ch.sent[0].kwargs["content"] or "")
    pending = scdb.get_pending_request_for_pair(202, 100)
    assert pending is not None
    assert pending["channel_id"] == 9001
    assert pending["message_id"] == req_ch.sent[0].id

    # Change request_channel to 9002 AFTER request was sent -> approve still edits old message in 9001!
    run(cog.group_channel.callback(cog, ctx_p, req_ch_2))
    run(cog.group_approve.callback(cog, ctx_p, pending["id"]))
    assert scdb.is_linked_secondary(202) is True
    assert len(req_ch.sent[0].edits) == 1

    # Second approve on same ID fails atomically
    ok2, msg2 = run(
        cog.process_request_decision("approve", pending["id"], actor_guild_id=100, actor_user_id=42)
    )
    assert ok2 is False and "already handled" in msg2

    # 4. Kick removes link
    run(cog.group_kick.callback(cog, ctx_p, 202))
    assert scdb.is_linked_secondary(202) is False

    # 5. Block auto-denies pending request & prevents re-joining until unblocked
    ctx_blk = _make_ctx(sec_block, bot, user_id=88)
    run(cog.group_join.callback(cog, ctx_blk, group_name="Alpha"))
    blk_req = scdb.get_pending_request_for_pair(203, 100)
    assert blk_req is not None
    run(cog.group_block.callback(cog, ctx_p, 203))
    assert scdb.is_guild_blocked(100, 203) is True
    assert scdb.get_group_request(blk_req["id"])["status"] == "blocked"
    assert len(req_ch_2.sent[-1].edits) == 1

    run(cog.group_join.callback(cog, ctx_blk, group_name="Alpha"))
    assert "blocked" in ctx_blk.sent[-1].kwargs["embed"].description.lower()

    run(cog.group_unblock.callback(cog, ctx_p, 203))
    assert scdb.is_guild_blocked(100, 203) is False

    # 6. Expiry sweeper disables message buttons on stale request
    stale = scdb.create_group_request(203, 100, 88, ttl_seconds=10, now=1000)
    stale_msg = run(req_ch_2.send("placeholder"))
    scdb.set_group_request_message(stale["id"], 9002, stale_msg.id)
    swept = run(cog.run_expiry_sweep(now=2000))
    assert swept == 1
    assert scdb.get_group_request(stale["id"])["status"] == "expired"
    assert len(stale_msg.edits) == 1


def test_join_warns_when_local_db_has_players_and_on_guild_remove_cleans_up(group_env):
    req_ch = _FakeChannel(9001, 100)
    primary_guild = _make_guild(100, "Primary HQ", channels=[req_ch])
    sec_guild = _make_guild(202, "Local Data Guild", manage_roles=True)

    # Seed local DB on secondary with 1 player
    with elo_db.db_connection(202) as (conn, cursor):
        cursor.execute("INSERT INTO players (id, name, elo) VALUES ('1', 'LocalP', 600)")
        conn.commit()

    scdb.create_group(100, "Alpha", 9001)
    scdb.set_server_active(100, True)
    guilds = {100: primary_guild, 202: sec_guild}
    bot = SimpleNamespace(
        user=SimpleNamespace(id=1),
        get_guild=lambda gid: guilds.get(gid),
        get_channel=lambda cid: req_ch if cid == 9001 else None,
        get_user=lambda uid: None,
        wait_for=AsyncMock(return_value=(SimpleNamespace(emoji=NO_EMOJI), SimpleNamespace(id=77))),
    )
    cog = ServerGroupsCog(bot)
    ctx_sec = _make_ctx(sec_guild, bot, user_id=77)

    # Declining the warning aborts without sending request
    run(cog.group_join.callback(cog, ctx_sec, group_name="Alpha"))
    assert len(req_ch.sent) == 0
    assert "Existing Local Elo Data" in ctx_sec.sent[0].kwargs["embed"].title

    # Link secondary, then remove Primary -> on_guild_remove disbands cleanly
    scdb.link_guild_to_group(202, 100)
    run(cog.on_guild_remove(primary_guild))
    assert scdb.is_group_primary(100) is False
    assert scdb.is_linked_secondary(202) is False


def test_review_bug2_bug3_bug4_disband_cleanup_failed_send_and_cache_invalidation(group_env, monkeypatch):
    from utils import lb_cache

    lb_cache.invalidate_all()

    # Bug #3: req_channel.send raises Forbidden -> request auto-canceled so retry succeeds
    req_ch = _FakeChannel(9001, 100)
    fail_send = AsyncMock(
        side_effect=discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "Missing Access")
    )
    orig_send = req_ch.send
    req_ch.send = fail_send

    primary_guild = _make_guild(100, "Primary HQ", channels=[req_ch])
    sec_guild = _make_guild(202, "Secondary Guild", manage_roles=True)

    # Create a bot-created role on Secondary so we can verify Bug #2 cleanup while shut down
    class _RoleStub:
        def __init__(self, rid: int, name: str, position: int = 5):
            self.id = rid
            self.name = name
            self.position = position
            self.members = []
            self.deleted = False

        def __ge__(self, other):
            return self.position >= other.position

        async def delete(self, reason=None):
            self.deleted = True

    bot_role = _RoleStub(20201, "Gold", position=5)
    sec_guild.roles = [bot_role]
    sec_guild.me.top_role = _RoleStub(99999, "EloBot", position=100)

    guilds = {100: primary_guild, 202: sec_guild}
    bot = SimpleNamespace(
        user=SimpleNamespace(id=1),
        get_guild=lambda gid: guilds.get(gid),
        get_channel=lambda cid: req_ch if cid == 9001 else None,
        get_user=lambda uid: None,
        wait_for=AsyncMock(return_value=(SimpleNamespace(emoji=YES_EMOJI), SimpleNamespace(id=42))),
    )
    cog = ServerGroupsCog(bot)
    scdb.create_group(100, "Alpha", 9001)
    scdb.set_server_active(100, True)

    ctx_sec = _make_ctx(sec_guild, bot, user_id=77)
    run(cog.group_join.callback(cog, ctx_sec, group_name="Alpha"))
    assert scdb.get_pending_request_for_pair(202, 100) is None
    assert "Failed to Send" in ctx_sec.sent[-1].kwargs["embed"].title

    # Restore send -> retry immediately succeeds (not blocked for 24h!)
    req_ch.send = orig_send
    run(cog.group_join.callback(cog, ctx_sec, group_name="Alpha"))
    pending = scdb.get_pending_request_for_pair(202, 100)
    assert pending is not None

    # Bug #4: pre-existing standalone lb_cache on Secondary & Primary invalidated on approve
    lb_cache.put(202, "elo", 0, b"old-standalone-png")
    lb_cache.put(100, "elo", 0, b"old-primary-png")

    ctx_pri = _make_ctx(primary_guild, bot, user_id=42)
    run(cog.group_approve.callback(cog, ctx_pri, pending["id"]))
    assert scdb.is_linked_secondary(202) is True
    assert (202, "elo", 0) not in lb_cache._cache
    assert (100, "elo", 0) not in lb_cache._cache

    # Bug #2: Secondary is SHUT DOWN, yet -group_disband MUST still delete bot-created Discord role
    scdb.set_server_active(202, False)
    scdb.upsert_server_league_role(202, "Gold", 20201, created_by_bot=True)
    lb_cache.put(100, "elo", 0, b"linked-primary-png")

    run(cog.group_disband.callback(cog, ctx_pri))
    assert bot_role.deleted is True
    assert scdb.get_server_league_roles(202) == []
    assert (100, "elo", 0) not in lb_cache._cache


def test_round2_shutdown_blocks_join_target_and_approval_buttons_and_confirm_rechecks(group_env):
    req_ch = _FakeChannel(9001, 100)
    primary_guild = _make_guild(100, "Primary HQ", channels=[req_ch])
    sec_guild = _make_guild(202, "Secondary Guild", manage_roles=True)
    guilds = {100: primary_guild, 202: sec_guild}

    scdb.create_group(100, "Alpha", 9001)
    # Primary is SHUT DOWN -> -group_join must be blocked immediately
    scdb.set_server_active(100, False)

    bot = SimpleNamespace(
        user=SimpleNamespace(id=1),
        get_guild=lambda gid: guilds.get(gid),
        get_channel=lambda cid: req_ch if cid == 9001 else None,
        get_user=lambda uid: None,
    )
    cog = ServerGroupsCog(bot)
    ctx_sec = _make_ctx(sec_guild, bot, user_id=77)
    run(cog.group_join.callback(cog, ctx_sec, group_name="Alpha"))
    assert len(req_ch.sent) == 0
    assert "Shut Down" in ctx_sec.sent[-1].kwargs["embed"].title

    # Button click on shut-down Primary is also blocked by check_view_server_active
    sent_msgs = []

    async def _resp_send(*args, **kwargs):
        sent_msgs.append(kwargs)

    class _InterStub(discord.Interaction):
        def __init__(self):
            self._r = SimpleNamespace(is_done=lambda: False, send_message=_resp_send)
            self._f = SimpleNamespace(send=_resp_send)
            self._guild = primary_guild

        @property
        def guild(self):
            return self._guild

        @property
        def guild_id(self):
            return 100

        @property
        def response(self):
            return self._r

        @property
        def followup(self):
            return self._f

    run(cog.handle_approval_button(_InterStub(), "approve", 1))
    assert len(sent_msgs) == 1
    assert sent_msgs[0]["embed"].title == "Bot Is Shut Down"

    # Re-validation after 5-minute confirmation wait: Primary blocks Secondary mid-wait
    scdb.set_server_active(100, True)
    with elo_db.db_connection(202) as (conn, cursor):
        cursor.execute("INSERT INTO players (id, name, elo) VALUES ('1', 'LocalP', 600)")
        conn.commit()

    async def _wait_then_block(*_a, **_kw):
        scdb.block_guild(100, 202)
        return (SimpleNamespace(emoji=YES_EMOJI), SimpleNamespace(id=77))

    bot.wait_for = _wait_then_block
    run(cog.group_join.callback(cog, ctx_sec, group_name="Alpha"))
    assert len(req_ch.sent) == 0
    assert "Blocked" in ctx_sec.sent[-1].kwargs["embed"].title


def test_round6_leave_and_kick_unlink_before_cleanup(group_env, monkeypatch):
    """High #5 regression: unlink_guild_from_group must run BEFORE _run_cleanup_secondary."""
    primary_id, sec_id = 100, 200
    scdb.create_group(primary_id, "Alpha", 9000)
    scdb.link_guild_to_group(sec_id, primary_id)
    scdb.set_server_active(primary_id, True)
    scdb.set_server_active(sec_id, True)

    bot = SimpleNamespace(get_guild=lambda _gid: None, user=None)
    cog = ServerGroupsCog(bot)

    observed_linked_during_cleanup: list[bool] = []

    async def _fake_cleanup(target_gid: int, *, db_guild_id: int | None = None):
        observed_linked_during_cleanup.append(scdb.is_linked_secondary(target_gid))

    monkeypatch.setattr(cog, "_run_cleanup_secondary", _fake_cleanup)

    # 1. Test -group_leave
    ctx_sec = _make_ctx(_make_guild(sec_id, "Sec"), bot, user_id=1)
    run(cog.group_leave.callback(cog, ctx_sec))
    assert observed_linked_during_cleanup == [False]
    assert scdb.is_linked_secondary(sec_id) is False

    # 2. Re-link and test -group_kick
    scdb.link_guild_to_group(sec_id, primary_id)
    ctx_prim = _make_ctx(_make_guild(primary_id, "Primary"), bot, user_id=1)
    run(cog.group_kick.callback(cog, ctx_prim, server_id=sec_id))
    assert observed_linked_during_cleanup == [False, False]
    assert scdb.is_linked_secondary(sec_id) is False


def test_round6_expired_button_acknowledges_before_edit_and_button_logs(group_env, monkeypatch):
    """Medium #6 & #8 regression: expired button replies before msg.edit; valid button writes bot_log."""
    primary_id, sec_id = 100, 200
    scdb.create_group(primary_id, "Alpha", 9000)
    scdb.set_server_active(primary_id, True)
    req = scdb.create_group_request(sec_id, primary_id, 55, now=1000)

    order: list[str] = []
    cog = ServerGroupsCog(SimpleNamespace(get_guild=lambda _gid: None, get_channel=lambda _cid: None))

    async def _fake_disable(*_a, **_kw):
        order.append("disable_msg")

    async def _fake_send_msg(*_a, **_kw):
        order.append("ack_interaction")

    monkeypatch.setattr(cog, "_disable_request_message", _fake_disable)
    inter = SimpleNamespace(
        response=SimpleNamespace(send_message=_fake_send_msg),
    )

    ok, _msg = run(
        cog.process_request_decision(
            "approve",
            req["id"],
            actor_guild_id=primary_id,
            actor_user_id=99,
            interaction=inter,
            now=1000 + 86401,
        )
    )
    assert ok is False
    assert order == ["ack_interaction", "disable_msg"]

    # Medium #8: valid button decision triggers bot_log
    req2 = scdb.create_group_request(sec_id, primary_id, 55)
    logged: list[tuple] = []

    async def _fake_bot_log(*args, **kwargs):
        logged.append((args, kwargs))

    monkeypatch.setattr("cogs.server_groups.bot_log", _fake_bot_log)

    class _MgrStub(discord.Member):
        def __init__(self):
            self._r = [SimpleNamespace(name="Elo Bot Manager")]

        @property
        def id(self):
            return 99

        @property
        def mention(self):
            return "<@99>"

        @property
        def roles(self):
            return self._r

    class _BtnInterStub(discord.Interaction):
        def __init__(self):
            self._u = _MgrStub()
            self._g = SimpleNamespace(id=primary_id)
            self._r = SimpleNamespace(is_done=lambda: False, send_message=_fake_send_msg)
            self._f = SimpleNamespace(send=_fake_send_msg)
            self._c = SimpleNamespace(get_guild=lambda _gid: None)

        @property
        def user(self):
            return self._u

        @property
        def guild(self):
            return self._g

        @property
        def guild_id(self):
            return primary_id

        @property
        def client(self):
            return self._c

        @property
        def response(self):
            return self._r

        @property
        def followup(self):
            return self._f

    run(cog.handle_approval_button(_BtnInterStub(), "deny", req2["id"]))
    assert len(logged) == 1
    assert "deny" in logged[0][0][2]


def test_round6_group_disband_revalidates_after_confirmation(group_env):
    """Medium #7 regression: concurrent -group_disband aborts cleanly if already disbanded mid-wait."""
    primary_id = 100
    scdb.create_group(primary_id, "Alpha", 9000)

    async def _wait_and_disband(*_a, **_kw):
        scdb.disband_group(primary_id)
        return (SimpleNamespace(emoji=YES_EMOJI), SimpleNamespace(id=1))

    bot = SimpleNamespace(get_guild=lambda _gid: None, user=None, wait_for=_wait_and_disband)
    cog = ServerGroupsCog(bot)
    ctx = _make_ctx(_make_guild(primary_id, "Primary"), bot, user_id=1)

    run(cog.group_disband.callback(cog, ctx))
    last_edit = ctx.sent[-1].edit.await_args.kwargs["embed"]
    assert last_edit.title == "Group Already Disbanded"


def test_round7_group_join_rejects_mother_server(group_env):
    """High #1 regression: -group_join on PRIVATE_GUILD_ID is rejected cleanly."""
    from config import PRIVATE_GUILD_ID

    scdb.create_group(100, "Alpha", 9000)
    scdb.set_server_active(100, True)

    mother_guild = _make_guild(PRIVATE_GUILD_ID, "Mother Server", manage_roles=True)
    bot = SimpleNamespace(get_guild=lambda _gid: None, user=None)
    cog = ServerGroupsCog(bot)
    ctx = _make_ctx(mother_guild, bot, user_id=1)

    run(cog.group_join.callback(cog, ctx, group_name="Alpha"))
    assert len(ctx.sent) == 1
    assert ctx.sent[0].kwargs["embed"].title == "Not Allowed on Management Server"
    assert scdb.get_pending_request_for_pair(PRIVATE_GUILD_ID, 100) is None


def test_round8_group_block_rejects_currently_linked_server(group_env):
    """Low #5 regression: -group_block rejects blocking a server that is currently linked."""
    primary_id, sec_id = 100, 200
    scdb.create_group(primary_id, "Alpha", 9000)
    scdb.link_guild_to_group(sec_id, primary_id)

    primary_guild = _make_guild(primary_id, "Primary")
    sec_guild = _make_guild(sec_id, "Secondary")
    bot = SimpleNamespace(
        get_guild=lambda gid: {primary_id: primary_guild, sec_id: sec_guild}.get(gid),
        user=None,
    )
    cog = ServerGroupsCog(bot)
    ctx = _make_ctx(primary_guild, bot, user_id=1)

    run(cog.group_block.callback(cog, ctx, sec_id))
    assert len(ctx.sent) == 1
    assert ctx.sent[0].kwargs["embed"].title == "Server Is Currently Linked"
    assert scdb.is_guild_blocked(primary_id, sec_id) is False



def test_round9_workflow_sweeper_shutdown_approve_remove_and_embed_limits(group_env, monkeypatch):
    """Round 9 regressions: resilient sweeper, inactive secondary approval skips immediate provision, on_guild_remove resets is_active, offline guild auto-cancel, embed limits."""
    import sqlite3

    primary_id, sec_id = 100, 200
    req_ch = _FakeChannel(9001, primary_id)
    primary_guild = _make_guild(primary_id, "Primary", channels=[req_ch])
    sec_guild = _make_guild(sec_id, "ShutDownSec", manage_roles=True)

    scdb.create_group(primary_id, "Alpha", 9001)
    scdb.set_server_active(primary_id, True)
    scdb.set_server_active(sec_id, False)

    guilds = {primary_id: primary_guild, sec_id: sec_guild}
    bot = SimpleNamespace(
        user=SimpleNamespace(id=1),
        get_guild=lambda gid: guilds.get(gid),
        get_channel=lambda cid: req_ch if cid == 9001 else None,
        get_user=lambda _uid: None,
        get_cog=lambda _name: None,
    )
    cog = ServerGroupsCog(bot)

    # 1. Approving a shut-down secondary links it WITHOUT starting background provisioning
    prov_calls = []
    monkeypatch.setattr(cog, "_start_provision_task", lambda p, g: prov_calls.append((p, g.id)))
    req = scdb.create_group_request(sec_id, primary_id, 50)
    ok, msg = run(
        cog.process_request_decision("approve", req["id"], actor_guild_id=primary_id, actor_user_id=1)
    )
    assert ok is True
    assert "currently shut down" in msg
    assert prov_calls == []
    assert scdb.is_linked_secondary(sec_id) is True

    # 2. Approving a request whose guild bot left offline auto-cancels the request
    req_gone = scdb.create_group_request(999, primary_id, 55)
    ok_g, msg_g = run(
        cog.process_request_decision("approve", req_gone["id"], actor_guild_id=primary_id, actor_user_id=1)
    )
    assert ok_g is False
    assert "cancelled" in msg_g.lower()
    assert scdb.get_group_request(req_gone["id"])["status"] == "canceled"

    # 3. sweep_expired_requests catches sqlite3.Error without propagating
    monkeypatch.setattr(
        cog,
        "run_expiry_sweep",
        AsyncMock(side_effect=sqlite3.OperationalError("database is locked")),
    )
    run(cog.sweep_expired_requests.coro(cog))

    # 4. -group_blocks and -group_info truncate cleanly within Discord embed limits
    for idx in range(1, 120):
        scdb.block_guild(primary_id, 10000 + idx)
    ctx_p = _make_ctx(primary_guild, bot, user_id=1)
    run(cog.group_blocks.callback(cog, ctx_p))
    assert len(ctx_p.sent[-1].kwargs["embed"].description) <= 4096

    for idx in range(1, 40):
        scdb.link_guild_to_group(20000 + idx, primary_id)
    run(cog.group_info.callback(cog, ctx_p))
    linked_field = ctx_p.sent[-1].kwargs["embed"].fields[-1].value
    assert len(linked_field) <= 1024

    # 5. on_guild_remove resets server_state.is_active to False
    scdb.set_server_active(primary_id, True)
    run(cog.on_guild_remove(primary_guild))
    assert scdb.is_server_active(primary_id) is False


def test_round10_compact_fixes(group_env, monkeypatch):
    """Round 10 compact fixes: pre-link announce migration, ID bounds validation, no phantom Primary DB."""
    from utils.league import (
        get_league_announce_channel_ids,
        provision_secondary_league_roles,
        reconcile_secondary_on_start,
    )

    primary_id, sec_id = 3100, 3200
    req_ch = _FakeChannel(9100, primary_id)
    mgr_role = SimpleNamespace(id=999, name="Elo Bot Manager", mention="<@&999>")
    primary_guild = _make_guild(primary_id, "FreshPrimary", channels=[req_ch], roles=[mgr_role])
    sec_guild = _make_guild(sec_id, "LegacySec", manage_roles=True, roles=[mgr_role])

    # Legacy secondary has settings.league_announce_channel_ids before ever migrating
    with elo_db.db_connection(sec_id) as (conn, cursor):
        cursor.execute(
            "INSERT OR REPLACE INTO settings (guild_id, league_announce_channel_ids) VALUES (?, ?)",
            (sec_id, "[777123]"),
        )
        conn.commit()

    scdb.create_group(primary_id, "FreshGroup", 9100)
    scdb.set_server_active(primary_id, True)
    scdb.set_server_active(sec_id, True)

    guilds = {primary_id: primary_guild, sec_id: sec_guild}
    bot = SimpleNamespace(
        user=SimpleNamespace(id=1),
        get_guild=lambda gid: guilds.get(gid),
        get_channel=lambda cid: req_ch if cid == 9100 else None,
        get_user=lambda _uid: None,
        get_cog=lambda _name: None,
    )
    cog = ServerGroupsCog(bot)

    # 1. Approving migrates legacy secondary's announce channels before linking
    #    and provisioning/reconciling does NOT create a phantom Primary .db
    monkeypatch.setattr(cog, "_start_provision_task", lambda _p, _g: None)
    req = scdb.create_group_request(sec_id, primary_id, 50)
    ok, _msg = run(
        cog.process_request_decision("approve", req["id"], actor_guild_id=primary_id, actor_user_id=1)
    )
    assert ok is True
    assert get_league_announce_channel_ids(sec_id) == [777123]

    assert elo_db.db_exists(primary_id) is False
    run(provision_secondary_league_roles(bot, primary_id, sec_guild))
    run(reconcile_secondary_on_start(bot, sec_guild))
    assert elo_db.db_exists(primary_id) is False

    # 2. Invalid IDs (<= 0 or > 64-bit SQLite int) return clean embeds without OverflowError
    ctx_p = _make_ctx(primary_guild, bot, user_id=1)
    huge = 10**30
    for cmd_fn, bad_val in [
        (cog.group_approve.callback, huge),
        (cog.group_approve.callback, 0),
        (cog.group_deny.callback, huge),
        (cog.group_block.callback, -5),
        (cog.group_block.callback, huge),
        (cog.group_unblock.callback, huge),
    ]:
        ctx_p.sent.clear()
        run(cmd_fn(cog, ctx_p, bad_val))
        assert len(ctx_p.sent) == 1
        assert "Invalid" in ctx_p.sent[0].kwargs["embed"].title
    assert scdb.list_blocked_guilds(primary_id) == []
