"""Tests for Task 06: cross-server league provisioning, cleanup, reconciliation, secondary display, discovery, and single-server announcements."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

import db.elo_db as elo_db
import db.server_control_db as scdb
from cogs.admin_elo.registration import clear_all_registrations
from utils.league import (
    add_league_announce_channel_id,
    cleanup_secondary_league_roles,
    format_league_stat_line,
    get_leagues,
    get_leagues_for_guild,
    propagate_primary_league_changes,
    provision_secondary_league_roles,
    reconcile_secondary_on_start,
    set_leagues,
    sync_league_roles_for_group,
)


def run(coro):
    try:
        loop = asyncio.get_event_loop()
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
    return loop.run_until_complete(coro)


class _FakeRole:
    def __init__(self, rid: int, name: str, *, position: int = 5, colour=None, hoist: bool = False):
        self.id = rid
        self.name = name
        self.mention = f"<@&{rid}>"
        self.position = position
        self.colour = colour if colour is not None else discord.Colour.blue()
        self.hoist = hoist
        self.members = []
        self.deleted = False

    def __ge__(self, other):
        return self.position >= other.position

    def __lt__(self, other):
        return self.position < other.position

    async def delete(self, reason=None):
        self.deleted = True

    async def edit(self, **kwargs):
        if "colour" in kwargs:
            self.colour = kwargs["colour"]
        if "hoist" in kwargs:
            self.hoist = kwargs["hoist"]


class _FakeMember:
    def __init__(self, uid: int, name: str, roles=None):
        self.id = uid
        self.display_name = name
        self.mention = f"<@{uid}>"
        self.roles = list(roles or [])

    async def add_roles(self, *roles, reason=None):
        for r in roles:
            if r not in self.roles:
                self.roles.append(r)
            if self not in r.members:
                r.members.append(self)

    async def remove_roles(self, *roles, reason=None):
        for r in roles:
            if r in self.roles:
                self.roles.remove(r)
            if self in r.members:
                r.members.remove(self)


class _FakeAnnounceChannel(discord.TextChannel):
    """Subclass TextChannel so isinstance(..., discord.TextChannel) passes in get_league_announce_channels."""

    def __init__(self, cid: int):
        self.id = cid
        self.sent = []

    async def send(self, content=None, **kwargs):
        self.sent.append(content)


class _FakeGuild:
    def __init__(self, gid: int, name: str, *, roles=None, members=None, channels=None):
        self.id = gid
        self.name = name
        self.roles = list(roles or [])
        self._members = {m.id: m for m in (members or [])}
        self._channels = {c.id: c for c in (channels or [])}
        self._next_role_id = gid * 1000 + 100
        self.me = SimpleNamespace(
            guild_permissions=SimpleNamespace(manage_roles=True),
            top_role=_FakeRole(999999, "EloBot", position=100),
        )

    def get_member(self, uid: int):
        return self._members.get(uid)

    async def fetch_member(self, uid: int):
        m = self._members.get(uid)
        if m is None:
            raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "Unknown Member")
        return m

    def get_channel(self, cid: int):
        return self._channels.get(cid)

    async def create_role(self, *, name: str, colour=None, hoist: bool = False, reason=None):
        self._next_role_id += 1
        r = _FakeRole(self._next_role_id, name, position=10, colour=colour, hoist=hoist)
        self.roles.append(r)
        return r


@pytest.fixture
def sync_env(tmp_path, monkeypatch):
    monkeypatch.setattr(elo_db, "DB_FOLDER", str(tmp_path))
    monkeypatch.setattr(elo_db, "_migrated_dbs", set())
    monkeypatch.setattr(scdb, "_migrated_control_dbs", set())
    # Speed up c_reg delay in tests
    monkeypatch.setattr("cogs.admin_elo.registration._ROLE_REMOVAL_DELAY", 0.0)
    return tmp_path


def test_provision_reuse_silent_backfill_and_created_by_bot_cleanup(sync_env):
    primary_id, sec_id = 100, 200
    scdb.create_group(primary_id, "Alpha", 9000)
    scdb.link_guild_to_group(sec_id, primary_id)
    scdb.set_server_active(primary_id, True)
    scdb.set_server_active(sec_id, True)

    p_silver = _FakeRole(1001, "Silver", colour=discord.Colour.light_grey())
    p_gold = _FakeRole(1002, "Gold", colour=discord.Colour.gold(), hoist=True)
    primary_guild = _FakeGuild(primary_id, "Primary", roles=[p_silver, p_gold])

    # Secondary already has a pre-existing "silver" role (case-insensitive) -> must reuse (created_by_bot=0)
    s_preexisting_silver = _FakeRole(2001, "silver", position=5)
    sec_ch = _FakeAnnounceChannel(8001)
    m_alice = _FakeMember(10, "Alice")
    m_bob = _FakeMember(20, "Bob")
    sec_guild = _FakeGuild(
        sec_id, "Secondary", roles=[s_preexisting_silver], members=[m_alice, m_bob], channels=[sec_ch]
    )
    add_league_announce_channel_id(sec_id, 8001)

    set_leagues(
        primary_id,
        [
            ("Silver", None, 599, "l", "n", 1001, 1),
            ("Gold", 600, None, "n", "h", 1002, 0),
        ],
    )
    with elo_db.db_connection(primary_id) as (conn, cursor):
        cursor.execute(
            "INSERT INTO players (id, name, elo, games_won, games_lost) VALUES ('10', 'Alice', 550, 3, 1)"
        )
        cursor.execute(
            "INSERT INTO players (id, name, elo, games_won, games_lost) VALUES ('20', 'Bob', 650, 4, 0)"
        )
        conn.commit()

    bot = SimpleNamespace(get_guild=lambda gid: {primary_id: primary_guild, sec_id: sec_guild}.get(gid))

    stats = run(provision_secondary_league_roles(bot, primary_id, sec_guild, delay=0.0))
    assert stats["reused"] == 1
    assert stats["created"] == 1
    # Backfill MUST be completely silent (zero announce messages)
    assert sec_ch.sent == []

    # Alice got reused silver role; Bob got bot-created Gold role
    assert s_preexisting_silver in m_alice.roles
    gold_id = scdb.get_server_league_role_id(sec_id, "Gold")
    assert gold_id is not None and gold_id != 1002
    s_gold = next(r for r in sec_guild.roles if r.id == gold_id)
    assert s_gold in m_bob.roles
    assert s_gold.colour == discord.Colour.gold()

    # Discovery marked by name even though Bob was synced on Secondary!
    leagues_after = {row[0]: row[6] for row in get_leagues(primary_id)}
    assert leagues_after["Gold"] == 1

    # Secondary -stats and -leagues map to Secondary's own role IDs (never Primary's!)
    sec_leagues = get_leagues_for_guild(sec_id)
    assert {r[0]: r[5] for r in sec_leagues} == {"Silver": 2001, "Gold": gold_id}
    with elo_db.db_connection(sec_id) as (_conn, cursor):
        stat_line = format_league_stat_line(get_leagues(sec_id), 650, 4, 0, cursor, guild_id=sec_id)
    assert f"<@&{gold_id}>" in stat_line
    assert "1002" not in stat_line

    # Cleanup on leave: bot-created Gold is DELETED; pre-existing silver is STRIPPED but NOT deleted!
    run(cleanup_secondary_league_roles(bot, sec_guild, delay=0.0))
    assert s_gold.deleted is True
    assert s_preexisting_silver.deleted is False
    assert s_preexisting_silver not in m_alice.roles
    assert scdb.get_server_league_roles(sec_id) == []


def test_single_server_announcement_first_match_guard_fallback_and_bold_name(sync_env):
    primary_id, sec_id = 100, 200
    scdb.create_group(primary_id, "Alpha", 9000)
    scdb.link_guild_to_group(sec_id, primary_id)
    scdb.set_server_active(primary_id, True)
    scdb.set_server_active(sec_id, True)

    p_silver, p_gold = _FakeRole(1001, "Silver"), _FakeRole(1002, "Gold")
    s_silver, s_gold = _FakeRole(2001, "Silver"), _FakeRole(2002, "Gold")
    scdb.upsert_server_league_role(sec_id, "Silver", 2001, created_by_bot=True)
    scdb.upsert_server_league_role(sec_id, "Gold", 2002, created_by_bot=True)

    p_ch = _FakeAnnounceChannel(7001)
    s_ch = _FakeAnnounceChannel(8001)
    add_league_announce_channel_id(primary_id, 7001)
    add_league_announce_channel_id(sec_id, 8001)

    p_alice = _FakeMember(10, "Alice", roles=[p_silver])
    # Player 10 (Alice) is in Primary ONLY (not in Secondary) -> tests bold-name fallback on Secondary!
    # Player 20 (Newbie) is playing their very first match (old_games == 0) -> must NOT announce!
    s_newbie = _FakeMember(20, "Newbie")
    primary_guild = _FakeGuild(primary_id, "Primary", roles=[p_silver, p_gold], members=[p_alice], channels=[p_ch])
    sec_guild = _FakeGuild(sec_id, "Secondary", roles=[s_silver, s_gold], members=[s_newbie], channels=[s_ch])

    set_leagues(
        primary_id,
        [
            ("Silver", None, 499, "l", "n", 1001, 1),
            ("Gold", 500, None, "n", "h", 1002, 1),
        ],
    )
    with elo_db.db_connection(primary_id) as (conn, cursor):
        cursor.execute(
            "INSERT INTO players (id, name, elo, games_won, games_lost) VALUES ('10', 'Alice', 520, 6, 2)"
        )
        cursor.execute(
            "INSERT INTO players (id, name, elo, games_won, games_lost) VALUES ('20', 'Newbie', 485, 0, 3)"
        )
        conn.commit()

    bot = SimpleNamespace(get_guild=lambda gid: {primary_id: primary_guild, sec_id: sec_guild}.get(gid))

    # Match reported on Secondary:
    # - Alice promotes 490 -> 520 (old_games=5 -> 8): announces ONLY on Secondary with **Alice** (not in Secondary!)
    # - Primary receives ZERO announcement, but Alice's Primary role silently updates Silver -> Gold!
    # - Newbie drops 500 -> 485 on first match (old_games=0 -> 3): ZERO announcement!
    run(
        sync_league_roles_for_group(
            bot,
            sec_guild,
            player_transitions={
                10: (490, 5, 520, 8, "Alice"),
                20: (500, 0, 485, 3, "Newbie"),
            },
        )
    )
    assert len(s_ch.sent) == 1
    assert "**Alice**" in s_ch.sent[0]
    assert "promoted" in s_ch.sent[0]
    assert p_ch.sent == []  # Single-server rule: Primary stays quiet!
    assert p_gold in p_alice.roles and p_silver not in p_alice.roles

    # Now remove Secondary's local announce -> fallback to Primary's announce channel (where Alice IS a member -> mention!)
    scdb.clear_local_announce_channels(sec_id)
    run(
        sync_league_roles_for_group(
            bot,
            sec_guild,
            player_transitions={10: (520, 8, 480, 11, "Alice")},
        )
    )
    assert len(p_ch.sent) == 1
    assert "<@10>" in p_ch.sent[0]
    assert "demoted" in p_ch.sent[0]


def test_shutdown_skips_fanout_reconcile_on_start_and_c_reg_clears_all_active_servers(sync_env):
    primary_id, sec_id = 100, 200
    scdb.create_group(primary_id, "Alpha", 9000)
    scdb.link_guild_to_group(sec_id, primary_id)
    scdb.set_server_active(primary_id, True)
    scdb.set_server_active(sec_id, False)  # Shut down during Primary -ladd

    p_gold = _FakeRole(1002, "Gold", colour=discord.Colour.gold())
    p_alice = _FakeMember(10, "Alice", roles=[p_gold])
    s_alice = _FakeMember(10, "Alice")
    primary_guild = _FakeGuild(primary_id, "Primary", roles=[p_gold], members=[p_alice])
    sec_guild = _FakeGuild(sec_id, "Secondary", roles=[], members=[s_alice])

    set_leagues(primary_id, [("Gold", 500, None, "n", "h", 1002, 1)])
    with elo_db.db_connection(primary_id) as (conn, cursor):
        cursor.execute(
            "INSERT INTO players (id, name, elo, games_won, games_lost) VALUES ('10', 'Alice', 600, 3, 0)"
        )
        conn.commit()

    bot = SimpleNamespace(get_guild=lambda gid: {primary_id: primary_guild, sec_id: sec_guild}.get(gid))

    # Primary propagates while Secondary is shut down -> Secondary skipped
    assert run(propagate_primary_league_changes(bot, primary_guild, delay=0.0)) == 0
    assert scdb.get_server_league_roles(sec_id) == []

    # Secondary runs /start -> reconcile_secondary_on_start provisions Gold & assigns Alice
    scdb.set_server_active(sec_id, True)
    rec = run(reconcile_secondary_on_start(bot, sec_guild, delay=0.0))
    assert rec["created"] == 1
    s_gold_id = scdb.get_server_league_role_id(sec_id, "Gold")
    s_gold = next(r for r in sec_guild.roles if r.id == s_gold_id)
    assert s_gold in s_alice.roles

    # Season-end -c_reg strips Gold from Alice on BOTH Primary and Secondary!
    res = run(clear_all_registrations(bot, primary_id))
    assert res.players_cleared == 1
    assert res.roles.removed == 2
    assert p_gold not in p_alice.roles
    assert s_gold not in s_alice.roles


def test_review_bug1_reconcile_on_start_strips_stale_roles_after_c_reg_while_shut_down(sync_env):
    primary_id, sec_id = 100, 200
    scdb.create_group(primary_id, "Alpha", 9000)
    scdb.link_guild_to_group(sec_id, primary_id)
    scdb.set_server_active(primary_id, True)
    scdb.set_server_active(sec_id, True)

    p_gold = _FakeRole(1002, "Gold", colour=discord.Colour.gold())
    s_gold = _FakeRole(2002, "Gold", colour=discord.Colour.gold())
    scdb.upsert_server_league_role(sec_id, "Gold", 2002, created_by_bot=True)

    p_alice = _FakeMember(10, "Alice", roles=[p_gold])
    s_alice = _FakeMember(10, "Alice", roles=[s_gold])
    p_gold.members.append(p_alice)
    s_gold.members.append(s_alice)

    primary_guild = _FakeGuild(primary_id, "Primary", roles=[p_gold], members=[p_alice])
    sec_guild = _FakeGuild(sec_id, "Secondary", roles=[s_gold], members=[s_alice])

    set_leagues(primary_id, [("Gold", 500, None, "n", "h", 1002, 1)])
    with elo_db.db_connection(primary_id) as (conn, cursor):
        cursor.execute(
            "INSERT INTO players (id, name, elo, games_won, games_lost) VALUES ('10', 'Alice', 600, 3, 0)"
        )
        conn.commit()

    bot = SimpleNamespace(get_guild=lambda gid: {primary_id: primary_guild, sec_id: sec_guild}.get(gid))

    # 1. Secondary shuts down; Primary runs season-end -c_reg (skips shut-down Secondary & wipes players)
    scdb.set_server_active(sec_id, False)
    res = run(clear_all_registrations(bot, primary_id))
    assert res.players_cleared == 1
    assert p_gold not in p_alice.roles
    assert s_gold in s_alice.roles  # Still wearing stale previous-season role while shut down

    # 2. Secondary runs /start -> reconcile_secondary_on_start MUST strip stale Gold from Alice!
    scdb.set_server_active(sec_id, True)
    rec = run(reconcile_secondary_on_start(bot, sec_guild, delay=0.0))
    assert rec["stripped_stale"] == 1
    assert s_gold not in s_alice.roles


def test_round2_provisioning_aborts_if_unlinked_midflight_and_decay_summary_includes_secondary_players(sync_env, tmp_path):
    from utils.league import write_decay_league_changes_file
    from cogs.roles.view import RolesViewCog

    primary_id, sec_id = 100, 200
    scdb.create_group(primary_id, "Alpha", 9000)
    scdb.link_guild_to_group(sec_id, primary_id)
    scdb.set_server_active(primary_id, True)
    scdb.set_server_active(sec_id, True)

    p_silver, p_gold = _FakeRole(1001, "Silver"), _FakeRole(1002, "Gold")
    primary_guild = _FakeGuild(primary_id, "Primary", roles=[p_silver, p_gold])
    sec_guild = _FakeGuild(sec_id, "Secondary", roles=[])

    set_leagues(
        primary_id,
        [
            ("Silver", None, 599, "l", "n", 1001, 1),
            ("Gold", 600, None, "n", "h", 1002, 1),
        ],
    )

    # Round 2 #3: Simulate server unlinking right after first create_role completes
    orig_create = sec_guild.create_role

    async def _create_then_unlink(**kwargs):
        role = await orig_create(**kwargs)
        scdb.unlink_guild_from_group(sec_id)
        return role

    sec_guild.create_role = _create_then_unlink
    bot = SimpleNamespace(get_guild=lambda gid: {primary_id: primary_guild, sec_id: sec_guild}.get(gid))
    res = run(provision_secondary_league_roles(bot, primary_id, sec_guild, delay=0.0))
    assert res["created"] == 0
    assert scdb.get_server_league_roles(sec_id) == []
    assert all(r.deleted for r in sec_guild.roles)

    # Round 2 #8: Monthly decay summary includes Secondary-only player (not in Primary guild!)
    scdb.link_guild_to_group(sec_id, primary_id)
    changes_path = str(tmp_path / "decay_changes.txt")
    written = write_decay_league_changes_file(
        primary_id,
        [("99", 620, 580, 5)],
        {"99": ("SecOnlyPlayer", 10)},
        changes_path,
    )
    assert written == 1
    with open(changes_path, encoding="utf-8") as f:
        contents = f.read()
    assert "**SecOnlyPlayer**: Gold -> Silver" in contents

    # Round 2 #5: -leagues <name> renders non-members as **Name** instead of @unknown-user
    with elo_db.db_connection(primary_id) as (conn, cursor):
        cursor.execute(
            "INSERT INTO players (id, name, elo, games_won, games_lost) VALUES ('99', 'SecOnlyPlayer', 650, 4, 0)"
        )
        conn.commit()
    roles_cog = RolesViewCog(bot)
    sent = []

    async def _send(*args, **kwargs):
        sent.append(kwargs)

    ctx = SimpleNamespace(guild=primary_guild, author=SimpleNamespace(id=1, display_name="Admin"), send=_send)
    run(roles_cog._leagues_detail_by_name(ctx, primary_guild, get_leagues(primary_id), "Gold"))
    desc = sent[-1]["embed"].description
    assert "**SecOnlyPlayer**" in desc
    assert "<@99>" not in desc


def test_round3_auto_decay_syncs_inactive_primary_and_start_reconcile_task_is_tracked(sync_env):
    from cogs.server_control import ServerControlCog
    from utils.league import cancel_secondary_sync_task, _secondary_sync_tasks

    primary_id, sec_id = 100, 200
    scdb.create_group(primary_id, "Alpha", 9000)
    scdb.link_guild_to_group(sec_id, primary_id)
    # Primary is SHUT DOWN -> monthly auto-decay with include_inactive_report_guild=True must STILL sync Primary roles
    scdb.set_server_active(primary_id, False)
    scdb.set_server_active(sec_id, False)

    p_silver, p_gold = _FakeRole(1001, "Silver"), _FakeRole(1002, "Gold")
    p_alice = _FakeMember(10, "Alice", roles=[p_gold])
    primary_guild = _FakeGuild(primary_id, "Primary", roles=[p_silver, p_gold], members=[p_alice])
    sec_guild = _FakeGuild(sec_id, "Secondary", roles=[])

    set_leagues(
        primary_id,
        [
            ("Silver", None, 599, "l", "n", 1001, 1),
            ("Gold", 600, None, "n", "h", 1002, 1),
        ],
    )
    with elo_db.db_connection(primary_id) as (conn, cursor):
        cursor.execute(
            "INSERT INTO players (id, name, elo, games_won, games_lost) VALUES ('10', 'Alice', 550, 3, 1)"
        )
        conn.commit()

    bot = SimpleNamespace(get_guild=lambda gid: {primary_id: primary_guild, sec_id: sec_guild}.get(gid))
    run(
        sync_league_roles_for_group(
            bot, primary_guild, silent=True, include_inactive_report_guild=True
        )
    )
    assert p_silver in p_alice.roles and p_gold not in p_alice.roles

    # Round 3 #4: /start reconciliation task is tracked in shared registry and cancellable
    async def _verify_tracked_reconcile():
        sc_cog = ServerControlCog(bot)
        scheduled = await sc_cog._maybe_schedule_start_reconcile(sec_guild)
        assert scheduled is True
        assert sec_id in _secondary_sync_tasks
        await cancel_secondary_sync_task(sec_id)
        assert sec_id not in _secondary_sync_tasks

    run(_verify_tracked_reconcile())


def test_round4_chained_task_awaits_previous_and_propagate_cancels_inflight(sync_env):
    from utils.league import register_secondary_sync_task, _secondary_sync_tasks

    events: list[str] = []

    async def _exercise():
        started = asyncio.Event()
        release_cleanup = asyncio.Event()

        async def _first():
            events.append("first_start")
            started.set()
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                # Simulate async cleanup before exit
                await release_cleanup.wait()
                events.append("first_cleaned_up")
                raise

        async def _second():
            events.append("second_start")

        register_secondary_sync_task(777, _first())
        await started.wait()
        t2 = register_secondary_sync_task(777, _second())
        # Yield briefly: second MUST NOT start until first finishes canceling
        await asyncio.sleep(0)
        assert events == ["first_start"]
        release_cleanup.set()
        await t2
        assert events == ["first_start", "first_cleaned_up", "second_start"]
        assert 777 not in _secondary_sync_tasks

    run(_exercise())

    # Also verify propagate_primary_league_changes cancels an in-flight secondary task
    primary_id, sec_id = 100, 200
    scdb.create_group(primary_id, "Alpha", 9000)
    scdb.link_guild_to_group(sec_id, primary_id)
    scdb.set_server_active(primary_id, True)
    scdb.set_server_active(sec_id, True)

    primary_guild = _FakeGuild(primary_id, "Primary", roles=[])
    sec_guild = _FakeGuild(sec_id, "Secondary", roles=[])
    bot = SimpleNamespace(get_guild=lambda gid: {primary_id: primary_guild, sec_id: sec_guild}.get(gid))

    async def _verify_propagate_cancels():
        canceled = False

        async def _inflight():
            nonlocal canceled
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                canceled = True
                raise

        register_secondary_sync_task(sec_id, _inflight())
        await asyncio.sleep(0)
        await propagate_primary_league_changes(bot, primary_guild, clear_all=True, delay=0.0)
        assert canceled is True

    run(_verify_propagate_cancels())


def test_round4_startup_context_manager_initializes_bot_ready_for_background_loops():
    import inspect
    from discord.ext import commands
    import elobot
    from cogs.server_groups import ServerGroupsCog

    # Confirm elobot.main() enters `async with bot:` before load_extensions()
    src = inspect.getsource(elobot.main)
    assert "async with bot:" in src
    assert src.index("async with bot:") < src.index("load_extensions()")

    # Smoke test: inside `async with test_bot:`, loading ServerGroupsCog starts
    # sweep_expired_requests cleanly without RuntimeError in wait_until_ready()
    async def _smoke():
        intents = discord.Intents.default()
        test_bot = commands.Bot(command_prefix="-", intents=intents)
        async with test_bot:
            cog = ServerGroupsCog(test_bot)
            await test_bot.add_cog(cog)
            await asyncio.sleep(0.05)
            assert cog.sweep_expired_requests.is_running()
            task = cog.sweep_expired_requests.get_task()
            assert task is not None and not task.done()
            await test_bot.remove_cog(cog.qualified_name)

    run(_smoke())


def test_round6_reconcile_preserves_created_by_bot_flag_and_cleanup_deletes_role(sync_env):
    """Critical #1 regression: reconcile must NEVER overwrite created_by_bot=1 -> 0."""
    primary_id, sec_id = 100, 200
    scdb.create_group(primary_id, "Alpha", 9000)
    scdb.link_guild_to_group(sec_id, primary_id)
    scdb.set_server_active(primary_id, True)
    scdb.set_server_active(sec_id, True)

    p_gold = _FakeRole(1001, "Gold")
    p_plat = _FakeRole(1002, "Platinum")
    sec_existing_gold = _FakeRole(2001, "Gold")
    sec_member = _FakeMember(10, "Alice", roles=[])

    primary_guild = _FakeGuild(primary_id, "Primary", roles=[p_gold, p_plat])
    sec_guild = _FakeGuild(
        sec_id, "Secondary", roles=[sec_existing_gold], members=[sec_member]
    )
    set_leagues(
        primary_id,
        [
            ("Gold", None, 599, "l", "n", 1001, 1),
            ("Platinum", 600, None, "n", "h", 1002, 1),
        ],
    )
    bot = SimpleNamespace(
        get_guild=lambda gid: {primary_id: primary_guild, sec_id: sec_guild}.get(gid)
    )

    # Initial provisioning: Gold reused (created_by_bot=False), Platinum created (created_by_bot=True)
    run(provision_secondary_league_roles(bot, primary_id, sec_guild, delay=0))
    rows_before = {r["league_name"]: r for r in scdb.get_server_league_roles(sec_id)}
    assert rows_before["Gold"]["created_by_bot"] is False
    assert rows_before["Platinum"]["created_by_bot"] is True
    created_plat_role = next(r for r in sec_guild.roles if r.name == "Platinum")

    # Running reconcile_secondary_on_start (or -lapply / /start) MUST preserve created_by_bot=True
    run(reconcile_secondary_on_start(bot, sec_guild, delay=0))
    rows_after = {r["league_name"]: r for r in scdb.get_server_league_roles(sec_id)}
    assert rows_after["Gold"]["created_by_bot"] is False
    assert rows_after["Platinum"]["created_by_bot"] is True
    assert rows_after["Platinum"]["role_id"] == created_plat_role.id

    # Cleanup MUST delete bot-created Platinum role and NEVER delete pre-existing Gold role
    run(cleanup_secondary_league_roles(bot, sec_guild, delay=0))
    assert created_plat_role.deleted is True
    assert sec_existing_gold.deleted is False


def test_round6_group_monthly_decay_announcements_respect_active_state(sync_env, tmp_path):
    """High #3 regression: monthly decay posts to every active server's local -lannounce and skips shut-down servers."""
    from utils.elo_decay import announce_decay_league_changes_for_group

    primary_id, sec_active_id, sec_off_id = 100, 200, 300
    scdb.create_group(primary_id, "Alpha", 9000)
    scdb.link_guild_to_group(sec_active_id, primary_id)
    scdb.link_guild_to_group(sec_off_id, primary_id)
    scdb.set_server_active(primary_id, True)
    scdb.set_server_active(sec_active_id, True)
    scdb.set_server_active(sec_off_id, False)

    ch_p = _FakeAnnounceChannel(7001)
    ch_s_on = _FakeAnnounceChannel(7002)
    ch_s_off = _FakeAnnounceChannel(7003)
    scdb.add_local_announce_channel_id(primary_id, 7001)
    scdb.add_local_announce_channel_id(sec_active_id, 7002)
    scdb.add_local_announce_channel_id(sec_off_id, 7003)

    g_p = _FakeGuild(primary_id, "Primary", channels=[ch_p])
    g_s_on = _FakeGuild(sec_active_id, "SecActive", channels=[ch_s_on])
    g_s_off = _FakeGuild(sec_off_id, "SecOff", channels=[ch_s_off])
    bot = SimpleNamespace(
        get_guild=lambda gid: {
            primary_id: g_p,
            sec_active_id: g_s_on,
            sec_off_id: g_s_off,
        }.get(gid)
    )

    f1 = tmp_path / "decay1.txt"
    f1.write_text("**Alice**: Gold -> Silver\n", encoding="utf-8")
    run(announce_decay_league_changes_for_group(bot, primary_id, str(f1)))
    assert len(ch_p.sent) == 1 and "Alice" in ch_p.sent[0]
    assert len(ch_s_on.sent) == 1 and "Alice" in ch_s_on.sent[0]
    assert len(ch_s_off.sent) == 0
    assert not f1.exists()

    # Now shut down Primary: shut-down Primary is skipped while active Secondary still receives summary
    scdb.set_server_active(primary_id, False)
    f2 = tmp_path / "decay2.txt"
    f2.write_text("**Bob**: Platinum -> Gold\n", encoding="utf-8")
    run(announce_decay_league_changes_for_group(bot, primary_id, str(f2)))
    assert len(ch_p.sent) == 1  # No new message on shut-down Primary
    assert len(ch_s_on.sent) == 2 and "Bob" in ch_s_on.sent[1]
    assert len(ch_s_off.sent) == 0


def test_round6_primary_reconciles_roles_on_start_after_shutdown(sync_env):
    """High #4 regression: Primary /start reconciles league roles and strips stale roles after -c_reg."""
    from cogs.server_control import ServerControlCog
    from utils.league import reconcile_primary_on_start

    primary_id = 100
    scdb.set_server_active(primary_id, False)

    r_silver = _FakeRole(1001, "Silver")
    r_gold = _FakeRole(1002, "Gold")
    alice = _FakeMember(10, "Alice", roles=[r_silver])
    ghost = _FakeMember(20, "Ghost", roles=[r_gold])
    r_silver.members = [alice]
    r_gold.members = [ghost]

    primary_guild = _FakeGuild(
        primary_id, "Primary", roles=[r_silver, r_gold], members=[alice, ghost]
    )
    set_leagues(
        primary_id,
        [
            ("Silver", None, 599, "l", "n", 1001, 1),
            ("Gold", 600, None, "n", "h", 1002, 1),
        ],
    )
    # Alice is now Gold (700 Elo); Ghost was cleared from players table (e.g. -c_reg)
    with elo_db.db_connection(primary_id) as (conn, cursor):
        cursor.execute(
            "INSERT INTO players (id, name, elo, games_won, games_lost) VALUES ('10', 'Alice', 700, 3, 0)"
        )
        conn.commit()

    bot = SimpleNamespace(get_guild=lambda gid: primary_guild if gid == primary_id else None)
    stats = run(reconcile_primary_on_start(bot, primary_guild, delay=0))
    assert r_gold in alice.roles and r_silver not in alice.roles
    assert r_gold not in ghost.roles
    assert stats["stripped_stale"] == 1

    # Also verify ServerControlCog._maybe_schedule_start_reconcile schedules for Primary
    async def _check_schedule():
        sc_cog = ServerControlCog(bot)
        scheduled = await sc_cog._maybe_schedule_start_reconcile(primary_guild)
        assert scheduled is True
        from utils.league import cancel_secondary_sync_task
        await cancel_secondary_sync_task(primary_id)

    run(_check_schedule())


def test_round7_lclear_on_shutdown_primary_strips_orphaned_roles_on_start(sync_env):
    """Medium #3 regression: -lclear while Primary is shut down queues role IDs and /start strips them."""
    from cogs.roles.manage import RolesManageCog
    from cogs.server_control import ServerControlCog
    from utils.league import reconcile_primary_on_start, propagate_primary_league_changes

    primary_id, sec_id = 100, 200
    scdb.create_group(primary_id, "Alpha", 9000)
    scdb.link_guild_to_group(sec_id, primary_id)
    scdb.set_server_active(primary_id, False)  # Primary is shut down!
    scdb.set_server_active(sec_id, True)

    r_silver = _FakeRole(1001, "Silver")
    r_gold = _FakeRole(1002, "Gold")
    alice = _FakeMember(10, "Alice", roles=[r_silver])
    bob = _FakeMember(20, "Bob", roles=[r_gold])
    r_silver.members = [alice]
    r_gold.members = [bob]

    primary_guild = _FakeGuild(
        primary_id, "Primary", roles=[r_silver, r_gold], members=[alice, bob]
    )
    sec_guild = _FakeGuild(sec_id, "Secondary", roles=[])
    set_leagues(
        primary_id,
        [
            ("Silver", None, 599, "l", "n", 1001, 1),
            ("Gold", 600, None, "n", "h", 1002, 1),
        ],
    )
    bot = SimpleNamespace(
        get_guild=lambda gid: {primary_id: primary_guild, sec_id: sec_guild}.get(gid)
    )

    # Simulate deferred clear while Primary is shut down (same path as -lclear)
    roles_cog = RolesManageCog(bot)
    deferred = roles_cog._queue_deferred_primary_role_cleanup(primary_id, [])
    assert deferred is True
    set_leagues(primary_id, [])
    assert scdb.get_pending_primary_strip_roles(primary_id) == [1001, 1002]

    # ServerControlCog._maybe_schedule_start_reconcile must schedule even though leagues table is now empty!
    async def _verify_schedule():
        sc_cog = ServerControlCog(bot)
        assert await sc_cog._maybe_schedule_start_reconcile(primary_guild) is True
        from utils.league import cancel_secondary_sync_task
        await cancel_secondary_sync_task(primary_id)

    run(_verify_schedule())

    # When Primary runs /start -> reconcile_primary_on_start strips both orphaned roles and clears queue
    stats = run(reconcile_primary_on_start(bot, primary_guild, delay=0))
    assert stats["stripped_stale"] == 2
    assert r_silver not in alice.roles
    assert r_gold not in bob.roles
    assert scdb.get_pending_primary_strip_roles(primary_id) == []

    # Low #7 regression: propagate_primary_league_changes cancels in-flight task even for shut-down secondary
    scdb.set_server_active(sec_id, False)

    async def _verify_cancel_inactive():
        from utils.league import register_secondary_sync_task, _secondary_sync_tasks

        cancelled = False

        async def _slow_task():
            nonlocal cancelled
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                cancelled = True
                raise

        register_secondary_sync_task(sec_id, _slow_task())
        await asyncio.sleep(0)
        assert sec_id in _secondary_sync_tasks
        await propagate_primary_league_changes(bot, primary_guild, clear_all=True, delay=0)
        assert cancelled is True
        assert sec_id not in _secondary_sync_tasks

    run(_verify_cancel_inactive())


def test_round8_reconcile_primary_preserves_blocked_and_failed_strip_roles(sync_env):
    """Medium #2 & #3 regressions: hierarchy-blocked / API-failed strip roles stay queued; require_active stops when shut down."""
    from utils.league import reconcile_primary_on_start

    primary_id = 100
    scdb.set_server_active(primary_id, True)

    # Role 1001 (position 2) < bot_top (5): succeeds
    # Role 1002 (position 8) >= bot_top (5): hierarchy-blocked -> MUST stay queued
    # Role 1003 (position 3) < bot_top (5): member.remove_roles raises -> MUST stay queued
    # Role 1004 (deleted from Discord): resolved and removed from queue
    r_ok = _FakeRole(1001, "Bronze", position=2)
    r_high = _FakeRole(1002, "Mythic", position=8)
    r_err = _FakeRole(1003, "Broken", position=3)
    bot_top = _FakeRole(9999, "EloBot", position=5)

    alice = _FakeMember(10, "Alice", [r_ok, r_high])
    bob = _FakeMember(20, "Bob", [r_err])
    r_ok.members.append(alice)
    r_high.members.append(alice)
    r_err.members.append(bob)

    async def _failing_remove(*_roles, **_kw):
        raise RuntimeError("transient Discord API error")

    bob.remove_roles = _failing_remove
    primary_guild = _FakeGuild(
        primary_id, "Primary", roles=[r_ok, r_high, r_err, bot_top], members=[alice, bob]
    )
    primary_guild.me.top_role = bot_top
    bot = SimpleNamespace(get_guild=lambda gid: primary_guild if gid == primary_id else None)

    scdb.add_pending_primary_strip_roles(primary_id, [1001, 1002, 1003, 1004])

    stats = run(reconcile_primary_on_start(bot, primary_guild, delay=0, require_active=True))
    assert stats["stripped_stale"] == 1
    assert r_ok not in alice.roles
    assert r_high in alice.roles
    assert r_err in bob.roles
    # Only 1001 and 1004 were resolved; 1002 and 1003 remain queued for retry!
    assert scdb.get_pending_primary_strip_roles(primary_id) == [1002, 1003]

    # When shut down, require_active=True aborts without touching roles or queue
    scdb.set_server_active(primary_id, False)
    r_high.position = 1  # now strippable, but server is shut down
    stats_inactive = run(reconcile_primary_on_start(bot, primary_guild, delay=0, require_active=True))
    assert stats_inactive["stripped_stale"] == 0
    assert r_high in alice.roles
    assert scdb.get_pending_primary_strip_roles(primary_id) == [1002, 1003]



def test_round9_cleanup_retains_blocked_rows_duplicate_role_and_shared_lcancel(sync_env):
    """Round 9 regressions: failed/blocked cleanup keeps DB tracking rows, duplicate role names keep tracked role_id, shared _pending_league_task lets -lcancel cancel -ledit, and Secondary delta avoids raw unknown-user mentions."""
    from cogs.roles.edit import RolesEditCog
    from cogs.roles.manage import RolesManageCog

    primary_id, sec_id = 100, 200
    scdb.create_group(primary_id, "Alpha", 9000)
    scdb.link_guild_to_group(sec_id, primary_id)
    scdb.set_server_active(primary_id, True)
    scdb.set_server_active(sec_id, True)

    # 1. cleanup_secondary_league_roles retains hierarchy-blocked row instead of wiping server_league_roles
    bot_top = _FakeRole(9999, "EloBot", position=5)
    r_ok = _FakeRole(2001, "Bronze", position=2)
    r_high = _FakeRole(2002, "Mythic", position=9)
    sec_guild = _FakeGuild(sec_id, "Secondary", roles=[r_ok, r_high, bot_top])
    sec_guild.me.top_role = bot_top
    scdb.upsert_server_league_role(sec_id, "Bronze", 2001, created_by_bot=True)
    scdb.upsert_server_league_role(sec_id, "Mythic", 2002, created_by_bot=True)

    bot = SimpleNamespace(get_guild=lambda gid: sec_guild if gid == sec_id else None)
    cleaned = run(cleanup_secondary_league_roles(bot, sec_guild, delay=0))
    assert cleaned == 1
    assert r_ok.deleted is True
    assert r_high.deleted is False
    remaining = scdb.get_server_league_roles(sec_id)
    assert len(remaining) == 1 and remaining[0]["league_name"] == "Mythic"

    # 2. Duplicate role names on Secondary: provision prefers tracked role_id over name overwrite
    scdb.clear_server_league_roles(sec_id)
    p_gold = _FakeRole(1001, "Gold", position=2)
    p_guild = _FakeGuild(primary_id, "Primary", roles=[p_gold])
    set_leagues(primary_id, [("Gold", 500, None, "n", "h", 1001, 1)])

    s_gold_bot = _FakeRole(3001, "Gold", position=2)
    s_gold_dup = _FakeRole(3002, "Gold", position=3)
    sec_dup_guild = _FakeGuild(sec_id, "SecDup", roles=[s_gold_bot, s_gold_dup, bot_top])
    sec_dup_guild.me.top_role = bot_top
    scdb.upsert_server_league_role(sec_id, "Gold", 3001, created_by_bot=True)

    bot2 = SimpleNamespace(
        get_guild=lambda gid: {primary_id: p_guild, sec_id: sec_dup_guild}.get(gid)
    )
    run(provision_secondary_league_roles(bot2, primary_id, sec_dup_guild, delay=0, backfill=False))
    rows = scdb.get_server_league_roles(sec_id)
    assert len(rows) == 1
    assert rows[0]["role_id"] == 3001
    assert rows[0]["created_by_bot"] is True

    # 3. Shared _pending_league_task: -lcancel in RolesManageCog cancels -ledit in RolesEditCog
    shared_bot = SimpleNamespace()
    edit_cog = RolesEditCog(shared_bot)
    manage_cog = RolesManageCog(shared_bot)
    ctx_edit = SimpleNamespace(
        guild=SimpleNamespace(id=primary_id),
        channel=SimpleNamespace(id=10),
        author=SimpleNamespace(id=42),
        send=AsyncMock(),
    )
    ev = edit_cog._try_begin_league_task(ctx_edit)
    assert ev is not None
    # Another admin on linked Secondary is blocked from starting a concurrent edit
    ctx_other = SimpleNamespace(
        guild=SimpleNamespace(id=sec_id),
        channel=SimpleNamespace(id=20),
        author=SimpleNamespace(id=99),
        send=AsyncMock(),
    )
    assert manage_cog._try_begin_league_task(ctx_other) is None
    # Original author runs -lcancel on RolesManageCog -> sets RolesEditCog's event!
    run(manage_cog.lcancel.callback(manage_cog, ctx_edit))
    assert ev.is_set() is True
    edit_cog._end_league_task(ctx_edit, cancel_event=ev)
    # Starting a new task and calling _end_league_task again with stale ev must NOT pop new_ev
    new_ev = manage_cog._try_begin_league_task(ctx_other)
    assert new_ev is not None
    edit_cog._end_league_task(ctx_edit, cancel_event=ev)
    assert edit_cog._pending_league_task.get(primary_id) is new_ev
    manage_cog._end_league_task(ctx_other, cancel_event=new_ev)
    assert primary_id not in edit_cog._pending_league_task

    # 4. _format_league_apply_delta uses bold player name when player is absent from Secondary
    text = edit_cog._format_league_apply_delta(
        added=[(777, 1001)],
        removed=[],
        role_id_to_label={1001: "<@&3001>"},
        display_guild=sec_dup_guild,
        player_names={777: "PrimaryOnlyUser"},
    )
    assert "<@777>" not in text
    assert "**PrimaryOnlyUser**" in text

    # 5. reconcile_secondary_on_start keeps _guild_sync_locks held during stale-role stripping
    import utils.league as _league_mod

    stale_member = _FakeMember(5555, [s_gold_bot])
    s_gold_bot.members = [stale_member]
    lock_held_during_strip = []
    orig_remove = stale_member.remove_roles

    async def _checked_remove(*args, **kwargs):
        lock_held_during_strip.append(_league_mod._get_guild_sync_lock(sec_id).locked())
        return await orig_remove(*args, **kwargs)

    stale_member.remove_roles = _checked_remove
    res_rec = run(reconcile_secondary_on_start(bot2, sec_dup_guild, delay=0, require_active=True))
    assert res_rec["stripped_stale"] == 1
    assert lock_held_during_strip == [True]
