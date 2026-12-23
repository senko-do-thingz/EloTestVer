import re

from discord import app_commands
from discord.ext import commands
from discord.utils import get
import discord

from config import PRIVATE_GUILD_ID
from db.server_control_db import (
    get_group_by_primary,
    is_linked_secondary,
    is_server_active,
    resolve_canonical_guild_id,
)

# Allowed character ranges:
#   a-zA-Z0-9_   -> ASCII letters, digits, underscore
#   \u00C0-\u024F -> Latin Extended (accented letters: à á â ã ä å æ ç è é ê ...
#                    also covers most other Latin-script variants)
#   \u1E00-\u1EFF -> Latin Extended Additional (Vietnamese precomposed
#                    letters not covered above: ệ, ố, ắ, ữ, ỳ, ...)
#   \u0300-\u036F -> Combining diacritical marks (NFD decomposed accents)
#   \.            -> period
# CJK/Hangul (Chinese, Japanese, Korean) and all other scripts (Cyrillic,
# Greek, Arabic, emoji, ...) are blocked. CJK/Hangul used to be allowed, but
# the bundled font can't render every character in those scripts, so an
# unsupported one shows up as a "tofu" box wherever the name is drawn (e.g.
# the /history and /leaderboard images) instead of failing name validation.
_VALID_NAME_RE = re.compile(
    r"^["
    r"a-zA-Z0-9_ "
    r"\u00C0-\u024F"
    r"\u1E00-\u1EFF"
    r"\u0300-\u036F"
    r"\.]+$"
)

# Per-character test used by _find_invalid_chars to pinpoint exactly which
# characters in a name are not allowed.
_VALID_CHAR_RE = re.compile(
    r"["
    r"a-zA-Z0-9_ "
    r"\u00C0-\u024F"
    r"\u1E00-\u1EFF"
    r"\u0300-\u036F"
    r"\."
    r"]"
)

# Min/max name length constants, used by is_valid_name and exposed for
# error messages.
NAME_MIN_LENGTH = 2
NAME_MAX_LENGTH = 20


# Human-readable description of is_valid_name()'s rules, shared by the
# registration error messages and the -help / /help text for register/rename.
NAME_RULE_TEXT = (
    f"Names must be {NAME_MIN_LENGTH}-{NAME_MAX_LENGTH} characters long and may only contain "
    "Latin letters (including accented letters such as a\u0300, u\u0308, and Vietnamese), "
    "numbers, spaces, full stops (`.`), and underscores (`_`). "
    'Names containing "elobot" are not allowed.'
)


def _find_invalid_chars(name: str) -> list[str]:
    """Return a deduplicated, order-preserving list of characters in ``name``
    that are NOT allowed by the naming rules. Used to show users exactly
    which characters caused their name to be rejected, rather than forcing
    them to guess from a generic rule description."""
    seen: set[str] = set()
    result: list[str] = []
    for ch in name:
        if ch not in seen and not _VALID_CHAR_RE.match(ch):
            seen.add(ch)
            result.append(ch)
    return result


def is_valid_name(name: str) -> tuple[bool, str]:
    """Validate a player display name.

    Returns ``(True, "valid")`` on success, or ``(False, reason)`` on
    failure where ``reason`` is a structured string that encodes the
    specific violation:

    - ``"banned"``              - name contains "elobot"
    - ``"too_short:<len>"``     - name is shorter than NAME_MIN_LENGTH
    - ``"too_long:<len>"``      - name is longer than NAME_MAX_LENGTH
    - ``"invalid_chars:<chars>"`` - name contains characters not in the
      allowed set; ``<chars>`` is the offending characters joined together
    - ``"only_spaces"``         - name is nothing but whitespace
    """
    # Check if name contains "elobot" (case insensitive)
    if "elobot" in name.lower():
        return False, "banned"

    # Check length (keep existing UX expectations).
    if len(name) < NAME_MIN_LENGTH:
        return False, f"too_short:{len(name)}"
    if len(name) > NAME_MAX_LENGTH:
        return False, f"too_long:{len(name)}"

    # Names that are entirely whitespace pass the regex but are useless.
    if not name.strip():
        return False, "only_spaces"

    # Allowed: ASCII letters/digits/underscore, Latin with diacritics
    # (Vietnamese and other Latin-script variants), dot (.) - everything
    # else, including CJK/Hangul, is rejected.
    if not _VALID_NAME_RE.match(name):
        bad_chars = _find_invalid_chars(name)
        return False, f"invalid_chars:{''.join(bad_chars)}"

    return True, "valid"


def _has_local_manager_role(member: object) -> bool:
    """Return True if *member* holds the 'Elo Bot Manager' role on their guild."""
    roles = getattr(member, "roles", None)
    if not roles:
        return False
    return get(roles, name="Elo Bot Manager") is not None


def has_mother_manager_role(bot, user_id: int | None) -> bool:
    """Return True if *user_id* holds 'Elo Bot Manager' in the Mother server (PRIVATE_GUILD_ID)."""
    if bot is None or user_id is None:
        return False
    mother_guild = bot.get_guild(PRIVATE_GUILD_ID) if hasattr(bot, "get_guild") else None
    if mother_guild is None:
        return False
    get_member = getattr(mother_guild, "get_member", None)
    if not callable(get_member):
        return False
    mother_member = get_member(int(user_id))
    if mother_member is None:
        return False
    return _has_local_manager_role(mother_member)


def has_primary_manager_role(
    bot,
    guild_id: int | None,
    user_id: int | None,
) -> bool:
    """Return True if *user_id* holds 'Elo Bot Manager' in the group's Primary server.

    Only applies when *guild_id* is a linked secondary server (never grants
    cross-server access to standalone servers or PRIVATE_GUILD_ID).
    """
    if bot is None or guild_id is None or user_id is None:
        return False
    gid = int(guild_id)
    if gid == PRIVATE_GUILD_ID or not is_linked_secondary(gid):
        return False
    primary_id = resolve_canonical_guild_id(gid)
    primary_guild = bot.get_guild(primary_id) if hasattr(bot, "get_guild") else None
    if primary_guild is None:
        return False
    get_member = getattr(primary_guild, "get_member", None)
    if not callable(get_member):
        return False
    primary_member = get_member(int(user_id))
    if primary_member is None:
        return False
    return _has_local_manager_role(primary_member)


def is_local_admin(ctx) -> bool:
    """Check if the user has 'Elo Bot Manager' locally, or on the Mother server (PRIVATE_GUILD_ID).

    Used for local physical-server controls (/start, /shutdown, -counting,
    -lannounce, -lrannounce, and group lifecycle commands) so a Primary server
    manager cannot mutate a linked Foreign server's local settings.
    Always returns False in DMs (ctx.guild is None).
    """
    if hasattr(ctx, "guild") and ctx.guild is None:
        return False
    author = getattr(ctx, "author", None)
    if _has_local_manager_role(author):
        return True
    if getattr(ctx, "guild", None) is None:
        return False
    user_id = getattr(author, "id", None)
    return has_mother_manager_role(getattr(ctx, "bot", None), user_id)


def is_local_admin_interaction(interaction: discord.Interaction) -> bool:
    """App-command/component variant of ``is_local_admin``."""
    user = interaction.user
    if not isinstance(user, discord.Member):
        return False
    if _has_local_manager_role(user):
        return True
    return has_mother_manager_role(
        getattr(interaction, "client", None),
        getattr(user, "id", None),
    )


def is_admin(ctx) -> bool:
    """Check if the user has 'Elo Bot Manager' locally, on Mother server, or on the group's Primary server."""
    if is_local_admin(ctx):
        return True
    author = getattr(ctx, "author", None)
    guild = getattr(ctx, "guild", None)
    guild_id = getattr(guild, "id", None) if guild is not None else None
    user_id = getattr(author, "id", None)
    return has_primary_manager_role(getattr(ctx, "bot", None), guild_id, user_id)


def is_admin_interaction(interaction: discord.Interaction) -> bool:
    """App-command variant of ``is_admin``."""
    if is_local_admin_interaction(interaction):
        return True
    user = interaction.user
    if not isinstance(user, discord.Member):
        return False
    guild = getattr(interaction, "guild", None)
    guild_id = guild.id if guild is not None else getattr(interaction, "guild_id", None)
    return has_primary_manager_role(
        getattr(interaction, "client", None),
        guild_id,
        getattr(user, "id", None),
    )


# ---------------------------------------------------------------------------
# Server activation gate & Primary-only permission error classes
# ---------------------------------------------------------------------------

ACTIVE_GATE_EXEMPT_COMMANDS: frozenset[str] = frozenset(
    {
        "start",
        "shutdown",
        "info",
        "botstate",
        "help",
        "adhelp",
        "group_join",
        "group_info",
        "group_leave",
    }
)


class ServerInactiveError(commands.CheckFailure):
    """Raised by the global prefix check when a guild is shut down."""

    def __init__(self, guild_id: int | None = None) -> None:
        self.guild_id = guild_id
        super().__init__("Bot is currently shut down on this server.")


class ServerInactiveAppError(app_commands.CheckFailure):
    """Raised by CommandTree.interaction_check when a guild is shut down."""

    def __init__(self, guild_id: int | None = None) -> None:
        self.guild_id = guild_id
        super().__init__("Bot is currently shut down on this server.")


class PrimaryServerOnlyError(commands.CheckFailure):
    """Raised when a Primary-only prefix command is run on a linked secondary."""

    def __init__(
        self,
        primary_guild_id: int | None = None,
        primary_name: str | None = None,
    ) -> None:
        self.primary_guild_id = primary_guild_id
        self.primary_name = primary_name or (
            str(primary_guild_id) if primary_guild_id is not None else "Primary Server"
        )
        super().__init__(
            f"This command requires the Elo Bot Manager role on the group's primary server ({self.primary_name})."
        )


class PrimaryServerOnlyAppError(app_commands.CheckFailure):
    """Raised when a Primary-only slash command is run on a linked secondary."""

    def __init__(
        self,
        primary_guild_id: int | None = None,
        primary_name: str | None = None,
    ) -> None:
        self.primary_guild_id = primary_guild_id
        self.primary_name = primary_name or (
            str(primary_guild_id) if primary_guild_id is not None else "Primary Server"
        )
        super().__init__(
            f"This command requires the Elo Bot Manager role on the group's primary server ({self.primary_name})."
        )


_SPECIAL_CHECK_ERRORS = (
    ServerInactiveError,
    ServerInactiveAppError,
    PrimaryServerOnlyError,
    PrimaryServerOnlyAppError,
)


def is_special_check_error(error: BaseException) -> bool:
    """Return True if *error* is a server-inactive or primary-only check failure."""
    return isinstance(error, _SPECIAL_CHECK_ERRORS)


def build_special_check_error_embed(error: BaseException) -> discord.Embed | None:
    """Build the user-facing embed for a special check failure, or None."""
    if isinstance(error, (ServerInactiveError, ServerInactiveAppError)):
        return discord.Embed(
            title="Bot Is Shut Down",
            description=(
                "EloBot is currently **shut down** on this server.\n"
                "An admin with the `Elo Bot Manager` role must run `/start` or `-start` "
                "to activate the bot.\n\n"
                "Whilst the bot is shut down, you may still use `-info`, `-help`, `-botstate`, and `-group_join`."
            ),
            color=discord.Color.orange(),
        )
    if isinstance(error, (PrimaryServerOnlyError, PrimaryServerOnlyAppError)):
        safe_name = discord.utils.escape_markdown(str(error.primary_name))
        return discord.Embed(
            title="Primary Server Only",
            description=(
                f"This command requires the `Elo Bot Manager` role on the group's "
                f"primary server (**{safe_name}**)."
            ),
            color=discord.Color.red(),
        )
    return None


async def send_special_check_error(
    target: commands.Context | discord.Interaction,
    error: BaseException,
) -> bool:
    """Send the embed for a special check error if applicable. Returns True if handled."""
    embed = build_special_check_error_embed(error)
    if embed is None:
        return False

    if isinstance(target, discord.Interaction):
        if target.response.is_done():
            await target.followup.send(embed=embed, ephemeral=True)
        else:
            await target.response.send_message(embed=embed, ephemeral=True)
        return True

    await target.send(embed=embed)
    return True


def check_guild_active_for_command(
    guild_id: int | None,
    root_command_name: str | None,
) -> bool:
    """Return True if a command is allowed to execute under the activation gate.

    Always allows DMs (`guild_id is None`), `PRIVATE_GUILD_ID`, exempt setup/info
    commands, and active guilds.
    """
    if guild_id is None:
        return True
    if int(guild_id) == PRIVATE_GUILD_ID:
        return True
    if (root_command_name or "").lower() in ACTIVE_GATE_EXEMPT_COMMANDS:
        return True
    return is_server_active(guild_id)


async def check_view_server_active(interaction: discord.Interaction) -> bool:
    """Component-interaction counterpart of the global /shutdown execution gate.

    Blocks button/select/modal interactions on shut-down guilds (since
    CommandTree.interaction_check only runs for slash commands).
    """
    guild_id = getattr(interaction, "guild_id", None)
    if guild_id is None:
        guild = getattr(interaction, "guild", None)
        guild_id = getattr(guild, "id", None)
    if guild_id is None or is_server_active(guild_id):
        return True
    await send_special_check_error(interaction, ServerInactiveAppError(guild_id))
    return False


def _resolve_primary_display_name(bot, primary_guild_id: int) -> str:
    if bot is not None:
        primary_guild = bot.get_guild(primary_guild_id)
        if primary_guild is not None and getattr(primary_guild, "name", None):
            return primary_guild.name
    group = get_group_by_primary(primary_guild_id)
    if group and group.get("group_name"):
        return group["group_name"]
    return f"Server {primary_guild_id}"


def is_primary_admin(ctx) -> bool:
    """Prefix check: enforces Mother > Primary > Foreign for Primary-only commands."""
    if not is_admin(ctx):
        return False
    guild = getattr(ctx, "guild", None)
    if guild is None or guild.id == PRIVATE_GUILD_ID:
        return True
    if is_linked_secondary(guild.id):
        bot = getattr(ctx, "bot", None)
        user_id = getattr(getattr(ctx, "author", None), "id", None)
        if has_mother_manager_role(bot, user_id) or has_primary_manager_role(bot, guild.id, user_id):
            return True
        primary_id = resolve_canonical_guild_id(guild.id)
        primary_name = _resolve_primary_display_name(bot, primary_id)
        raise PrimaryServerOnlyError(primary_id, primary_name)
    return True


def is_primary_admin_interaction(interaction: discord.Interaction) -> bool:
    """Slash check: enforces Mother > Primary > Foreign for Primary-only commands."""
    if not is_admin_interaction(interaction):
        return False
    guild = getattr(interaction, "guild", None)
    guild_id = guild.id if guild is not None else getattr(interaction, "guild_id", None)
    if guild_id is None or guild_id == PRIVATE_GUILD_ID:
        return True
    if is_linked_secondary(guild_id):
        client = getattr(interaction, "client", None)
        user_id = getattr(getattr(interaction, "user", None), "id", None)
        if has_mother_manager_role(client, user_id) or has_primary_manager_role(client, guild_id, user_id):
            return True
        primary_id = resolve_canonical_guild_id(guild_id)
        primary_name = _resolve_primary_display_name(client, primary_id)
        raise PrimaryServerOnlyAppError(primary_id, primary_name)
    return True


_USER_MENTION_RE = re.compile(r"^<@!?(\d+)>$")


def parse_user_id(raw: object) -> int | None:
    """Extract a numeric Discord user ID from a Member/User, int, numeric string, or <@mention>."""
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw if raw > 0 else None
    if hasattr(raw, "id") and isinstance(raw.id, int):
        return raw.id if raw.id > 0 else None
    if isinstance(raw, str):
        text = raw.strip()
        if text.isdigit():
            val = int(text)
            return val if val > 0 else None
        match = _USER_MENTION_RE.match(text)
        if match:
            val = int(match.group(1))
            return val if val > 0 else None
    return None