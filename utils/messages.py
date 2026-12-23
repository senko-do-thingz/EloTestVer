"""Shared user-facing embed and formatting helpers (formal British English, ASCII-only)."""

from __future__ import annotations

import discord


def plural(count: int, singular: str, plural_form: str | None = None) -> str:
    """Return a grammatically pluralised count phrase, e.g. '1 game' or '2 games'."""
    word = singular if count == 1 else (plural_form or f"{singular}s")
    return f"{count} {word}"


def permission_denied_embed(*, admin: bool = True) -> discord.Embed:
    """Standard embed when a user lacks permission to run a command."""
    desc = (
        "You do not have permission to use this admin command."
        if admin
        else "You do not have permission to use this command."
    )
    return discord.Embed(
        title="Permission Denied",
        description=desc,
        color=discord.Color.red(),
    )


def not_registered_embed(
    target_mention: str | None = None,
    *,
    is_self: bool = False,
) -> discord.Embed:
    """Standard embed when a player has not registered yet."""
    if is_self:
        desc = (
            "You are not registered yet. "
            "Please use `/register` or `-register <name>` to register."
        )
    elif target_mention:
        desc = (
            f"{target_mention} is not registered yet. "
            "Please use `/register` or `-register <name>` to register."
        )
    else:
        desc = (
            "This player is not registered yet. "
            "Please use `/register` or `-register <name>` to register."
        )
    return discord.Embed(
        title="Player Not Registered",
        description=desc,
        color=discord.Color.red(),
    )


def timeout_embed(
    action: str | None = None,
    *,
    detail: str | None = None,
) -> discord.Embed:
    """Standard embed when a confirmation or reply prompt times out."""
    title = f"{action} Timed Out" if action else "Timed Out"
    if detail is not None:
        desc = detail
    elif action:
        desc = f"{action} confirmation timed out. Please try again."
    else:
        desc = "This request timed out. Please try again."
    return discord.Embed(
        title=title,
        description=desc,
        color=discord.Color.red(),
    )


def cancelled_embed(
    action: str | None = None,
    *,
    detail: str | None = None,
) -> discord.Embed:
    """Standard embed when a user cancels an interactive operation."""
    title = f"{action} Cancelled" if action else "Cancelled"
    if detail is not None:
        desc = detail
    elif action:
        desc = f"{action} has been cancelled."
    else:
        desc = "The action has been cancelled."
    return discord.Embed(
        title=title,
        description=desc,
        color=discord.Color.orange(),
    )


def unexpected_error_embed(context: str = "processing your request") -> discord.Embed:
    """Standard embed for unexpected errors without leaking internal exceptions."""
    return discord.Embed(
        title="Something Went Wrong",
        description=(
            f"An unexpected error occurred while {context}. Please try again later."
        ),
        color=discord.Color.red(),
    )
