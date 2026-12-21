"""Tests for cogs/private/servers.py (-servers command)."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from cogs.private import servers as servers_mod


def _run(coro):
    """Reuse a synchronous test loop so later test modules still have a current loop."""
    try:
        loop = asyncio.get_event_loop()
        if loop.is_closed():
            raise RuntimeError("closed")
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
    return loop.run_until_complete(coro)


def test_format_guild_lines_sorts_by_members_desc_then_name():
    guilds = [
        SimpleNamespace(id=1, name="Beta", member_count=10),
        SimpleNamespace(id=2, name="Alpha", member_count=10),
        SimpleNamespace(id=3, name="Big", member_count=50),
        SimpleNamespace(id=4, name="Unknown", member_count=None),
    ]
    lines = servers_mod._format_guild_lines(guilds)
    assert lines == [
        "`1.` **Big** (`3`) - 50 members",
        "`2.` **Alpha** (`2`) - 10 members",
        "`3.` **Beta** (`1`) - 10 members",
        "`4.` **Unknown** (`4`) - ? members",
    ]


def test_chunk_lines_splits_when_exceeding_max_len():
    lines = ["a" * 30, "b" * 30, "c" * 30]
    chunks = servers_mod._chunk_lines(lines, max_len=65)
    assert len(chunks) == 2
    assert chunks[0] == ("a" * 30) + "\n" + ("b" * 30)
    assert chunks[1] == "c" * 30


def test_servers_command_blocks_non_private_guild(monkeypatch):
    sent = []

    async def fake_send(*, embed):
        sent.append(embed)

    monkeypatch.setattr(servers_mod, "is_private_allowed", lambda _g: False)
    bot = SimpleNamespace(guilds=[])
    cog = servers_mod.PrivateServersCog(bot)
    ctx = SimpleNamespace(
        guild=SimpleNamespace(id=999),
        author=SimpleNamespace(id=1, mention="<@1>"),
        bot=bot,
        send=fake_send,
    )

    _run(cog.servers.callback(cog, ctx))
    assert len(sent) == 1
    assert sent[0].title == "Not Available"


def test_servers_command_lists_guilds_in_private_guild(monkeypatch):
    sent = []
    logged = []

    async def fake_send(*, embed):
        sent.append(embed)

    async def fake_bot_log(*args, **kwargs):
        logged.append((args, kwargs))

    monkeypatch.setattr(servers_mod, "is_private_allowed", lambda _g: True)
    monkeypatch.setattr(servers_mod, "bot_log", fake_bot_log)

    bot = SimpleNamespace(
        guilds=[
            SimpleNamespace(id=111, name="Server A", member_count=25),
            SimpleNamespace(id=222, name="Server B", member_count=100),
        ]
    )
    cog = servers_mod.PrivateServersCog(bot)
    ctx = SimpleNamespace(
        guild=SimpleNamespace(id=111),
        author=SimpleNamespace(id=42, mention="<@42>"),
        bot=bot,
        send=fake_send,
    )

    _run(cog.servers.callback(cog, ctx))
    assert len(sent) == 1
    assert sent[0].title == "Servers (2)"
    assert "**Server B** (`222`) - 100 members" in sent[0].description
    assert "**Server A** (`111`) - 25 members" in sent[0].description
    assert len(logged) == 1
