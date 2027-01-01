"""Central command metadata for /help, /adhelp, and autocomplete."""

from __future__ import annotations

from dataclasses import dataclass

from utils.guards import NAME_RULE_TEXT


def _extract_slash_command_name(slash_syntax: str) -> str | None:
    """Return the slash invocation name without leading '/' (e.g. 'stats view')."""
    if not slash_syntax.startswith("/"):
        return None
    parts: list[str] = []
    for token in slash_syntax[1:].split():
        if token.startswith(("[", "<")) or ":" in token:
            break
        parts.append(token)
    return " ".join(parts).lower() if parts else None


@dataclass(frozen=True)
class CommandHelp:
    name: str
    aliases: tuple[str, ...]
    description: str
    syntax: str
    slash_syntax: str
    permission: str
    examples: tuple[str, ...]
    admin: bool = False
    private: bool = False
    is_slash: bool = True
    category: str = ""
    scope: str = ""
    summary: str = ""
    private_note: str = ""
    private_slash_syntax: str = ""
    private_examples: tuple[str, ...] = ()

    @property
    def lookup_keys(self) -> set[str]:
        keys = {self.name.lower(), f"-{self.name.lower()}", f"/{self.name.lower()}"}
        for alias in self.aliases:
            keys.add(alias.lower())
            keys.add(f"-{alias.lower()}")
            keys.add(f"/{alias.lower()}")
        if self.is_slash:
            slash_cmd = _extract_slash_command_name(self.slash_syntax)
            if slash_cmd:
                keys.add(slash_cmd)
                keys.add(f"-{slash_cmd}")
                keys.add(f"/{slash_cmd}")
        return keys


def _slash_name(name: str) -> str:
    """Slash-command display form of a command name."""
    return name


def _cmd(
    name: str,
    *,
    aliases: tuple[str, ...] = (),
    description: str,
    syntax: str,
    slash_syntax: str | None = None,
    permission: str = "Everyone",
    examples: tuple[str, ...],
    admin: bool = False,
    private: bool = False,
    is_slash: bool = True,
    category: str = "",
    scope: str = "",
    summary: str = "",
    private_note: str = "",
    private_slash_syntax: str = "",
    private_examples: tuple[str, ...] = (),
) -> CommandHelp:
    return CommandHelp(
        name=name,
        aliases=aliases,
        description=description,
        syntax=syntax,
        slash_syntax=slash_syntax or f"/{_slash_name(name)}",
        permission=permission,
        examples=examples,
        admin=admin,
        private=private,
        is_slash=is_slash,
        category=category,
        scope=scope,
        summary=summary,
        private_note=private_note,
        private_slash_syntax=private_slash_syntax,
        private_examples=private_examples,
    )


COMMAND_HELP: dict[str, CommandHelp] = {}


def _register(entry: CommandHelp) -> None:
    COMMAND_HELP[entry.name] = entry


def _register_many(*entries: CommandHelp) -> None:
    for entry in entries:
        _register(entry)


_register_many(
    # ------------------------------------------------------------------
    # Public commands - Matches & Profile
    # ------------------------------------------------------------------
    _cmd(
        "register",
        description=(
            f"Register your account in this server's Elo rankings with a custom display name "
            f"and a starting Elo of 500. {NAME_RULE_TEXT} If you run `-register` without a name, "
            "the bot prompts you to reply with one within 5 minutes."
        ),
        syntax="-register <name>",
        slash_syntax="/register name:<name>",
        examples=("-register Senko", "/register name:Senko"),
        category="matches",
        summary="Register with a custom name and 500 starting Elo",
    ),
    _cmd(
        "rename",
        description=(
            f"Change your registered player name (7-day cooldown). {NAME_RULE_TEXT} "
            "Asks for reaction confirmation before applying, then updates your name "
            "in match history, head-to-head stats, and archived leaderboards."
        ),
        syntax="-rename <new_name>",
        slash_syntax="/rename new_name:<name>",
        examples=("-rename Senko2", "/rename new_name:Senko2"),
        category="matches",
        summary="Change your registered name (7-day cooldown)",
    ),
    _cmd(
        "report",
        aliases=("rp",),
        description=(
            "Report a match result between two registered players. Both players must "
            "react to confirm within 1 hour before Elo, wins, losses, monthly games, "
            "head-to-head stats, match history, and league roles are updated. "
            "The player with the higher score wins."
        ),
        syntax="-report @player1 <score1> <score2> @player2  |  -report @winner <score> @loser",
        slash_syntax="/report player1:<@user> p1_score:<0-4> p2_score:<0-4> player2:<@user>",
        examples=(
            "-report @Senko 3 1 @Autony",
            "-report @Senko 31 @Autony",
            "/report player1:@Senko p1_score:3 p2_score:1 player2:@Autony",
        ),
        category="matches",
        summary="Report a match result between two players",
    ),
    _cmd(
        "history",
        description=(
            "Show recent match history in a paginated image (10 matches per "
            "page, all matches kept). Defaults to your own history for this "
            "server's current season and month. Both `-history` and `/history` "
            "let you view another player's history and filter by season and/or "
            "month; `/history` also prompts for a month if only a season is given."
        ),
        syntax="-history [player] [season] [month]",
        slash_syntax="/history [name:<@user>] [season:<n>] [month:<n>]",
        examples=(
            "-history",
            "-history @Senko 2 1",
            "/history",
            "/history name:@Senko",
            "/history season:2",
            "/history season:2 month:1",
        ),
        category="matches",
        summary="Show paginated match history as an image",
    ),
    _cmd(
        "export_history",
        aliases=("export history",),
        description=(
            "Export your full match history to an Excel (.xlsx) file, sent as "
            "an attachment. The workbook has one sheet per season, and within "
            "each season's sheet, one table per month with date, opponent, "
            "score, Elo change, and Elo before/after for every match."
        ),
        syntax="Not available as a prefix command.",
        slash_syntax="/export history",
        examples=("/export history",),
        category="matches",
        summary="Export your full match history to Excel (.xlsx)",
    ),
    # ------------------------------------------------------------------
    # Public commands - Stats & Rankings
    # ------------------------------------------------------------------
    _cmd(
        "stats",
        description=(
            "View a player's Elo, wins, losses, win rate, monthly games played, "
            "daily streak, and current league role. Includes buttons to view "
            "extended stats and head-to-head matchups. Omit the player argument "
            "to view your own stats."
        ),
        syntax="-stats [@player | name | id]",
        slash_syntax="/stats view [name:<name> | mention:<@user> | discord_id:<id>]",
        examples=(
            "-stats",
            "-stats @Senko",
            "/stats view name:Senko",
            "/stats view mention:@Senko",
            "/stats view discord_id:123456789012345678",
        ),
        category="stats",
        summary="View Elo, wins, losses, and league info",
    ),
    _cmd(
        "stats_expanded",
        aliases=("stats expanded",),
        description=(
            "View your Elo, wins, losses, and win rate averaged/summed across "
            "one or more season/month combinations. Each entry in the "
            "`seasons` field is written as `s<season>` (that season's Overall "
            "stats) or `s<season>m<month>m<month>...` (that season, only the "
            "listed months), and multiple entries are separated by a space to "
            "combine and average them together. If you list every month of a "
            "season, it automatically collapses to that season's Overall "
            "stats. If you are not currently registered, the bot falls back "
            "to the name recorded (by your Discord ID) in the archive for the "
            "first season/month you list."
        ),
        syntax="Not available as a prefix command.",
        slash_syntax="/stats expanded seasons:<s1m1m2 s2m2 ...>",
        examples=(
            "/stats expanded seasons:s2",
            "/stats expanded seasons:s1m2",
            "/stats expanded seasons:s1m1m2 s2m2 s3m1m2m3",
        ),
        category="stats",
        summary="Combined stats across multiple seasons/months",
    ),
    _cmd(
        "compare",
        aliases=("cp",),
        description=(
            "Compare two registered players side by side, including Elo difference, "
            "overall record, win rate, monthly games, and head-to-head score between them."
        ),
        syntax="-compare <player1> <player2>",
        slash_syntax="/compare player1:<@user|name> player2:<@user|name>",
        examples=("-compare Senko Autony", "/compare player1:Senko player2:Autony"),
        category="stats",
        summary="Compare two registered players side by side",
    ),
    _cmd(
        "leaderboard",
        aliases=("lb",),
        description=(
            "Show the current server leaderboard as a paginated image. "
            "Use the buttons and dropdown to sort by Elo, wins, losses, win rate, "
            "or monthly games, and refresh the standings."
        ),
        syntax="-leaderboard",
        slash_syntax="/leaderboard",
        examples=("-lb", "/leaderboard"),
        category="stats",
        summary="Show the current server leaderboard",
    ),
    _cmd(
        "lbs",
        description=(
            "Browse archived leaderboards from previous seasons and months. "
            "Select a season, then a month (or Overall) to view paginated rankings "
            "and search for a specific player."
        ),
        syntax="-lbs",
        slash_syntax="/lbs",
        examples=("-lbs", "/lbs"),
        category="stats",
        summary="Show archived leaderboards by season",
    ),
    # ------------------------------------------------------------------
    # Public commands - Leagues & Utilities
    # ------------------------------------------------------------------
    _cmd(
        "leagues",
        description=(
            "Show all discovered leagues on this server with their Elo ranges "
            "and player counts. Pass a league name or substring to inspect the "
            "full roster of players currently in that league."
        ),
        syntax="-leagues [name]",
        slash_syntax="/leagues [league_query:<substring>]",
        examples=("-leagues", "-leagues Gold", "/leagues league_query:Gold"),
        category="leagues",
        summary="Show discovered leagues and Elo ranges",
    ),
    _cmd(
        "lhelp",
        description="Show detailed help for all league-related commands.",
        syntax="-lhelp",
        slash_syntax="Not available as a slash command.",
        permission="Everyone",
        examples=("-lhelp",),
        admin=False,
        is_slash=False,
        category="leagues",
        summary="Show detailed guide for league commands",
    ),
    _cmd(
        "info",
        description="Show information about the bot.",
        syntax="-info",
        slash_syntax="/info",
        examples=("-info", "/info"),
        category="leagues",
        summary="Show general information about EloBot",
    ),
    _cmd(
        "help",
        description="Show available commands or detailed help for one command.",
        syntax="-help [command]",
        slash_syntax="/help [command:<name>]",
        examples=("-help", "-help report", "/help command:history"),
        category="leagues",
        summary="Show this help menu or command details",
    ),
    _cmd(
        "msg",
        description=(
            "DM the bot to send a private message to the support team. Only "
            "usable in the bot's DMs, not in a server. Each message is "
            "relayed into a thread (named after you) in the support channel "
            "the admins have configured."
        ),
        syntax="Not available as a prefix command.",
        slash_syntax="/msg content:<text>",
        examples=("/msg content:Hi, I found a bug with -report.",),
        category="leagues",
        summary="DM the bot to contact support",
    ),
    # ------------------------------------------------------------------
    # Admin commands - Players & Archive
    # ------------------------------------------------------------------
    _cmd(
        "register_o",
        description="Register another player with a custom name by @mention or Discord ID (admin only).",
        syntax="-register_o <@player | discord_id> <name>",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager",
        examples=("-register_o @Autony Autony", "-register_o 123456789012345678 Autony"),
        admin=True,
        is_slash=False,
        category="players",
        summary="Register another player by mention or ID",
    ),
    _cmd(
        "rename_o",
        description="Rename another player without cooldown by @mention or Discord ID (admin only).",
        syntax="-rename_o <@player | discord_id> <new_name>",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager",
        examples=("-rename_o @Autony Autony2", "-rename_o 123456789012345678 Autony2"),
        admin=True,
        is_slash=False,
        category="players",
        summary="Rename another player (no cooldown)",
    ),
    _cmd(
        "get_lb",
        description=(
            "Export all leaderboard stats for this server to a zip file "
            "containing separate text files for each stat (Elo, wins, "
            "losses, win rate, monthly games played) (admin only)."
        ),
        syntax="-get_lb",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager",
        examples=("-get_lb",),
        admin=True,
        is_slash=False,
        category="players",
        summary="Export full leaderboard stats as a zip",
    ),
    _cmd(
        "set_id",
        description=(
            "Sync all of this server's registered players' Discord IDs into "
            "the archived lb/ leaderboard files (admin only)."
        ),
        private_note="On this server, an optional <server_id> may be passed.",
        syntax="-set_id",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (Primary server)",
        examples=("-set_id",),
        admin=True,
        is_slash=False,
        category="players",
        scope="primary",
        summary="Sync player Discord IDs into archive files",
    ),
    _cmd(
        "sum_lb",
        description=(
            "Calculate and export the total leaderboard for a specific "
            "season from this server's lb/ archive folder (admin only)."
        ),
        private_note="On this server, an optional <server_id> may be passed before <season>.",
        syntax="-sum_lb <season>",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (Primary server)",
        examples=("-sum_lb S2", "-sum_lb 2"),
        admin=True,
        is_slash=False,
        category="players",
        scope="primary",
        summary="Export total leaderboard for a season",
    ),
    _cmd(
        "match_ids",
        description=(
            "Export every recorded match in this server to an Excel file, "
            "showing each match's ID (needed for -revert <match_id>) plus "
            "the exact date/time it was recorded (admin only)."
        ),
        syntax="-match_ids",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager",
        examples=("-match_ids",),
        admin=True,
        is_slash=False,
        category="players",
        summary="Export match IDs to an Excel file",
    ),
    # ------------------------------------------------------------------
    # Admin commands - Matches & Stats
    # ------------------------------------------------------------------
    _cmd(
        "ad_rp",
        description=(
            "Report a match between two registered players using their Discord IDs "
            "(admin only). Works the same as `-report`, except it accepts raw user IDs "
            "and lets an admin submit and confirm the result on the players' behalf. "
            "Also syncs league roles and updates the leaderboard cache."
        ),
        syntax="-ad_rp <id1> <score1> <score2> <id2>  |  -ad_rp <id1> <score> <id2>",
        slash_syntax="/ad_rp player1_id:<id> p1_score:<0-4> p2_score:<0-3> player2_id:<id>",
        permission="Elo Bot Manager",
        examples=("-ad_rp 111 3 1 222", "/ad_rp player1_id:111 p1_score:3 p2_score:1 player2_id:222"),
        admin=True,
        category="players",
        summary="Report a match using Discord IDs",
    ),
    _cmd(
        "revert",
        description=(
            "Undo a previously recorded match by its Match ID (admin only). "
            "Use `-match_ids` to export every recorded match's ID in this "
            "server to an Excel file, then pass that ID here. Revert reads "
            "the exact Elo values stored for that match at report time, so "
            "it restores both players' Elo precisely (no re-typing scores "
            "or guessing which order they were reported in), reverses the "
            "win/loss and monthly-games counts, and deletes the match from "
            "history. Asks for reaction confirmation before applying."
        ),
        syntax="-revert <match_id>",
        slash_syntax="/revert match_id:<id>",
        permission="Elo Bot Manager",
        examples=(
            "-match_ids",
            "-revert 482913",
            "/revert match_id:482913",
        ),
        admin=True,
        category="players",
        summary="Undo a recorded match by Match ID",
    ),
    _cmd(
        "set_e",
        description=(
            "Manually set a registered player's Elo by @mention or Discord ID (admin only). "
            "Asks for reaction confirmation before applying, then re-syncs league roles "
            "and refreshes the leaderboard cache."
        ),
        syntax="-set_e <@player | discord_id> <elo>",
        slash_syntax="/set_e player:<@user|id> elo:<number>",
        permission="Elo Bot Manager",
        examples=("-set_e @Senko 600", "-set_e 123456789012345678 600", "/set_e player:@Senko elo:600"),
        admin=True,
        category="players",
        summary="Set a player's Elo",
    ),
    _cmd(
        "set_w",
        description=(
            "Manually set a registered player's total win count by @mention or Discord ID "
            "(admin only). Asks for reaction confirmation before applying."
        ),
        syntax="-set_w <@player | discord_id> <wins>",
        slash_syntax="/set_w player:<@user|id> wins:<number>",
        permission="Elo Bot Manager",
        examples=("-set_w @Senko 10", "-set_w 123456789012345678 10"),
        admin=True,
        category="players",
        summary="Set a player's win count",
    ),
    _cmd(
        "set_l",
        description=(
            "Manually set a registered player's total loss count by @mention or Discord ID "
            "(admin only). Asks for reaction confirmation before applying."
        ),
        syntax="-set_l <@player | discord_id> <losses>",
        slash_syntax="/set_l player:<@user|id> losses:<number>",
        permission="Elo Bot Manager",
        examples=("-set_l @Senko 5", "-set_l 123456789012345678 5"),
        admin=True,
        category="players",
        summary="Set a player's loss count",
    ),
    _cmd(
        "set_g",
        description=(
            "Manually set a registered player's monthly games played count by @mention "
            "or Discord ID (admin only). Asks for reaction confirmation before applying "
            "and re-syncs league roles if league eligibility changes."
        ),
        syntax="-set_g <@player | discord_id> <games_played>",
        slash_syntax="/set_g player:<@user|id> games_played:<number>",
        permission="Elo Bot Manager",
        examples=("-set_g @Senko 12", "-set_g 123456789012345678 12"),
        admin=True,
        category="players",
        summary="Set a player's monthly games played",
    ),
    _cmd(
        "set_stats",
        description=(
            "Manually set all core stats for a player (Elo, wins, losses, and monthly games) "
            "in a single confirmed command (admin only). Re-syncs league roles and refreshes "
            "the leaderboard cache afterward."
        ),
        syntax="-set_stats <@player | discord_id> <elo> <wins> <losses> <games_played>",
        slash_syntax="/set_stats player:<@user|id> elo:<n> games_won:<n> games_lost:<n> games_played:<n>",
        permission="Elo Bot Manager",
        examples=("-set_stats @Senko 600 10 5 15", "-set_stats 123456789012345678 600 10 5 15"),
        admin=True,
        category="players",
        summary="Set all stats for a player at once",
    ),
    _cmd(
        "devmode",
        description=(
            "Toggle dev mode for this server (Primary admin only). "
            "When dev mode is ON: (1) `-report` / `-rp` / `/report` displays the "
            "Elo formula breakdown during confirmation, and (2) `-decay` unlocks "
            "manual execution (with a preview and confirmation prompt, including "
            "season-end export and `-c_reg` on the final month of a season). "
            "When dev mode is OFF (default), `-decay` only shows the countdown to "
            "the next automatic monthly decay. Automatic monthly decay always runs "
            "regardless of this setting."
        ),
        syntax="-devmode",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (Primary server)",
        examples=("-devmode",),
        admin=True,
        is_slash=False,
        category="players",
        scope="primary",
        summary="Toggle dev mode (formula breakdown & manual -decay)",
    ),
    # ------------------------------------------------------------------
    # Admin commands - Season & Decay
    # ------------------------------------------------------------------
    _cmd(
        "months",
        description=(
            "Set the total number of months a season can have on this server "
            "(admin only). Applies to /season, -decay, and /history going forward."
        ),
        syntax="Not available as a prefix command.",
        slash_syntax="/months total_months:<n>",
        permission="Elo Bot Manager (Primary server)",
        examples=("/months total_months:3",),
        admin=True,
        category="season",
        scope="primary",
        summary="Set total months per season",
    ),
    _cmd(
        "season",
        description=(
            "Update the current season and month for this server (admin only). "
            "Requires /months to be set first."
        ),
        syntax="Not available as a prefix command.",
        slash_syntax="/season season:<n> month:<n>",
        permission="Elo Bot Manager (Primary server)",
        examples=("/season season:1 month:2",),
        admin=True,
        category="season",
        scope="primary",
        summary="Set current season and month",
    ),
    _cmd(
        "decay",
        description=(
            "With dev mode off (see -devmode), shows the time remaining "
            "until the next automatic Elo decay, using Discord's own "
            "timestamp formatting (admin only). With dev mode on, manually "
            "runs Elo decay for all players instead: shows a preview of "
            "every player's Elo change and asks for reaction confirmation "
            "before applying it. Elo decay also runs automatically every "
            "calendar month regardless of dev mode. If the server's "
            "current month is the season's last configured month (see "
            "/months), decay is skipped, a season-end leaderboard export "
            "runs instead, and -c_reg runs automatically right after with "
            "no separate confirmation."
        ),
        syntax="-decay",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (Primary server)",
        examples=("-decay",),
        admin=True,
        is_slash=False,
        category="season",
        scope="primary",
        summary="View decay countdown or run manual decay",
    ),
    _cmd(
        "decay_setup",
        description=(
            "Set or clear the channel on this server where the automatic monthly "
            "-decay change log is posted (admin only). Stored per server so linked "
            "servers in a group can each receive decay logs in their own channel."
        ),
        syntax="-decay_setup <channel>  |  -decay_setup off",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (this server)",
        examples=("-decay_setup #decay-log", "-decay_setup off"),
        admin=True,
        is_slash=False,
        category="season",
        scope="local",
        summary="Set or clear the monthly decay log channel",
    ),
    _cmd(
        "reset_e",
        description=(
            "Reset every registered player's Elo to 500 and re-sync league roles "
            "(admin only, requires confirmation)."
        ),
        syntax="-reset_e",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (Primary server)",
        examples=("-reset_e",),
        admin=True,
        is_slash=False,
        category="season",
        scope="primary",
        summary="Reset all registered players' Elo to 500",
    ),
    _cmd(
        "c_reg",
        description=(
            "Clear all registered player data for this server (admin only). "
            "Deletes every player's registration along with their match "
            "history and head-to-head stats. Asks for reaction confirmation "
            "first; this cannot be undone."
        ),
        syntax="-c_reg",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (Primary server)",
        examples=("-c_reg",),
        admin=True,
        is_slash=False,
        category="season",
        scope="primary",
        summary="Clear all registered players and stats",
    ),
    _cmd(
        "nickname",
        description=(
            "Assign a short nickname to this server, used purely for file "
            "naming in -get_lb, -sum_lb, and the automatic monthly -decay "
            "task (admin only)."
        ),
        private_note="On this server, you can also use /nickname <server_id> <name> to name another server.",
        syntax="-nickname <name>",
        slash_syntax="Not available as a slash command.",
        private_slash_syntax="/nickname server_id:<id> name:<text>",
        permission="Elo Bot Manager (Primary server)",
        examples=("-nickname QS",),
        private_examples=("/nickname server_id:123456789012345678 name:QS",),
        admin=True,
        is_slash=False,
        category="season",
        scope="primary",
        summary="Set server nickname for archive file names",
    ),
    # ------------------------------------------------------------------
    # Admin commands - Leagues
    # ------------------------------------------------------------------
    _cmd(
        "ladd",
        description=(
            "Interactively create <number> league tiers with non-overlapping Elo ranges "
            "and link each tier to a Discord role (Primary admin only). After setup, "
            "syncs roles across all registered players and propagates changes to active "
            "linked servers in the group."
        ),
        syntax="-ladd <number>",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (Primary server)",
        examples=("-ladd 5",),
        admin=True,
        is_slash=False,
        category="leagues",
        scope="primary",
        summary="Create league ranges and sync roles",
    ),
    _cmd(
        "ledit",
        description=(
            "Interactively edit league Elo boundaries while keeping ranges non-overlapping "
            "(Primary admin only). Choose Mode 1 to adjust one league (with adjacent leagues "
            "updated cleanly) or Mode 2 to replace all leagues at once, then re-sync roles."
        ),
        syntax="-ledit",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (Primary server)",
        examples=("-ledit",),
        admin=True,
        is_slash=False,
        category="leagues",
        scope="primary",
        summary="Edit league Elo boundaries",
    ),
    _cmd(
        "lapply",
        description=(
            "Re-apply league roles for all registered players based on their current Elo "
            "and marks populated leagues as discovered (Primary admin only). Also propagates "
            "updates to active linked servers in the group."
        ),
        syntax="-lapply",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (Primary server)",
        examples=("-lapply",),
        admin=True,
        is_slash=False,
        category="leagues",
        scope="primary",
        summary="Re-apply league roles to all players",
    ),
    _cmd(
        "lclear",
        description=(
            "Remove all configured league roles from players and delete all league "
            "definitions from the database (Primary admin only). Asks for confirmation "
            "before clearing and propagates cleanup to active linked servers."
        ),
        syntax="-lclear",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (Primary server)",
        examples=("-lclear",),
        admin=True,
        is_slash=False,
        category="leagues",
        scope="primary",
        summary="Remove all league roles and clear leagues",
    ),
    _cmd(
        "lcancel",
        description=(
            "Cancel any interactive league setup/edit task (`-ladd`, `-ledit`, `-lclear`) "
            "currently running for this server or group (Primary admin only)."
        ),
        syntax="-lcancel",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (Primary server)",
        examples=("-lcancel",),
        admin=True,
        is_slash=False,
        category="leagues",
        scope="primary",
        summary="Cancel a running league task",
    ),
    _cmd(
        "lannounce",
        description=(
            "Add a local text channel on this server for league promotion and demotion "
            "announcements (admin only). Multiple channels can be added. Stored per server "
            "so linked servers can each choose their own channel."
        ),
        syntax="-lannounce <channel>",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (this server)",
        examples=("-lannounce #league-news",),
        admin=True,
        is_slash=False,
        category="leagues",
        scope="local",
        summary="Add a local league announcement channel",
    ),
    _cmd(
        "lrannounce",
        description=(
            "Remove a channel from this server's league promotion and demotion "
            "announcements list (admin only)."
        ),
        syntax="-lrannounce <channel>",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (this server)",
        examples=("-lrannounce #league-news",),
        admin=True,
        is_slash=False,
        category="leagues",
        scope="local",
        summary="Remove a local league announcement channel",
    ),
    _cmd(
        "ladmin",
        description=(
            "Show all configured leagues, including undiscovered ones, along with their "
            "Elo boundaries, mapped Discord roles, and player counts (admin only)."
        ),
        private_note="On this server, an optional <server_id> may be passed.",
        syntax="-ladmin",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager",
        examples=("-ladmin",),
        private_examples=("-ladmin 123456789012345678",),
        admin=True,
        is_slash=False,
        category="leagues",
        summary="Show all leagues (discovered and undiscovered)",
    ),
    # ------------------------------------------------------------------
    # Admin commands - Server Control & Groups
    # ------------------------------------------------------------------
    _cmd(
        "start",
        description="Activate EloBot on this server so regular commands, counting, and announcements run (admin only).",
        syntax="-start",
        slash_syntax="/start",
        permission="Elo Bot Manager (this server)",
        examples=("-start", "/start"),
        admin=True,
        is_slash=True,
        category="groups",
        scope="local",
        summary="Activate EloBot on this server",
    ),
    _cmd(
        "shutdown",
        description="Shut down EloBot on this server, pausing regular commands, counting, and announcements (admin only).",
        syntax="-shutdown",
        slash_syntax="/shutdown",
        permission="Elo Bot Manager (this server)",
        examples=("-shutdown", "/shutdown"),
        admin=True,
        is_slash=True,
        category="groups",
        scope="local",
        summary="Shut down EloBot on this server",
    ),
    _cmd(
        "botstate",
        description="Show the setup readiness checklist for this server, including bot status, group, season, leagues, channels, and permissions (admin only).",
        syntax="-botstate",
        slash_syntax="/botstate",
        permission="Elo Bot Manager",
        examples=("-botstate", "/botstate"),
        admin=True,
        is_slash=True,
        category="groups",
        summary="Show setup readiness checklist",
    ),
    _cmd(
        "counting",
        description="Enable or disable the counting game in a channel of this server (admin only).",
        private_note="On this server, an optional <server_id> may be passed first.",
        syntax="-counting <channel_name> <enable|disable>",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (this server)",
        examples=("-counting counting enable", "-counting #counting disable"),
        admin=True,
        is_slash=False,
        category="groups",
        scope="local",
        summary="Enable or disable the counting game",
    ),
    _cmd(
        "group_create",
        description="Create a server group with this server as Primary and set the channel where join requests are posted (admin only).",
        syntax="-group_create <group_name> <#request_channel>",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (this server)",
        examples=("-group_create PvZH_Main #group-requests",),
        admin=True,
        is_slash=False,
        category="groups",
        scope="local",
        summary="Create a server group as Primary",
    ),
    _cmd(
        "group_disband",
        description="Disband this Primary server's group, unlinking all secondary servers and cleaning up bot-created league roles (Primary admin only).",
        syntax="-group_disband",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (Primary server)",
        examples=("-group_disband",),
        admin=True,
        is_slash=False,
        category="groups",
        scope="primary",
        summary="Disband this Primary server's group",
    ),
    _cmd(
        "group_channel",
        description="Update the channel where join requests for this server's group are posted (Primary admin only).",
        syntax="-group_channel <#request_channel>",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (Primary server)",
        examples=("-group_channel #new-group-requests",),
        admin=True,
        is_slash=False,
        category="groups",
        scope="primary",
        summary="Update the group join-request channel",
    ),
    _cmd(
        "group_join",
        description="Request to link this server to an existing server group to share Elo data and league roles (admin only; requires Manage Roles).",
        syntax="-group_join <group_name>",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (this server)",
        examples=("-group_join PvZH_Main",),
        admin=True,
        is_slash=False,
        category="groups",
        scope="local",
        summary="Request to join an existing group",
    ),
    _cmd(
        "group_approve",
        description="Approve a pending server group join request by Request ID (Primary admin only).",
        syntax="-group_approve <request_id>",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (Primary server)",
        examples=("-group_approve 12",),
        admin=True,
        is_slash=False,
        category="groups",
        scope="primary",
        summary="Approve a pending join request",
    ),
    _cmd(
        "group_deny",
        description="Deny a pending server group join request by Request ID (Primary admin only).",
        syntax="-group_deny <request_id>",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (Primary server)",
        examples=("-group_deny 12",),
        admin=True,
        is_slash=False,
        category="groups",
        scope="primary",
        summary="Deny a pending join request",
    ),
    _cmd(
        "group_block",
        description="Block a server ID from submitting join requests to this group and auto-deny any pending request from it (Primary admin only).",
        syntax="-group_block <server_id>",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (Primary server)",
        examples=("-group_block 123456789012345678",),
        admin=True,
        is_slash=False,
        category="groups",
        scope="primary",
        summary="Block a server ID from joining",
    ),
    _cmd(
        "group_unblock",
        description="Remove a server ID from this group's join-request blocklist (Primary admin only).",
        syntax="-group_unblock <server_id>",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (Primary server)",
        examples=("-group_unblock 123456789012345678",),
        admin=True,
        is_slash=False,
        category="groups",
        scope="primary",
        summary="Unblock a server ID",
    ),
    _cmd(
        "group_blocks",
        description="List all servers currently blocked from requesting to join this group (Primary admin only).",
        syntax="-group_blocks",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (Primary server)",
        examples=("-group_blocks",),
        admin=True,
        is_slash=False,
        category="groups",
        scope="primary",
        summary="List blocked server IDs",
    ),
    _cmd(
        "group_leave",
        description="Unlink this secondary server from its server group and clean up bot-created league roles (admin only).",
        syntax="-group_leave",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (this server)",
        examples=("-group_leave",),
        admin=True,
        is_slash=False,
        category="groups",
        scope="local",
        summary="Leave the current server group",
    ),
    _cmd(
        "group_kick",
        description="Unlink a secondary server from this Primary server's group and clean up its bot-created league roles (Primary admin only).",
        syntax="-group_kick <server_id>",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (Primary server)",
        examples=("-group_kick 123456789012345678",),
        admin=True,
        is_slash=False,
        category="groups",
        scope="primary",
        summary="Kick a linked server from this group",
    ),
    _cmd(
        "group_info",
        description="Show current server group membership, Primary server, linked servers, and pending requests (admin only).",
        syntax="-group_info",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager",
        examples=("-group_info",),
        admin=True,
        is_slash=False,
        category="groups",
        summary="Show group membership and status",
    ),
    _cmd(
        "adhelp",
        description="Show admin-only commands, or detailed help for one admin command.",
        syntax="-adhelp [command]",
        slash_syntax="/adhelp [command:<name>]",
        permission="Elo Bot Manager",
        examples=("-adhelp", "-adhelp revert", "/adhelp command:revert"),
        admin=True,
        category="groups",
        summary="Show this admin help menu",
    ),
    # ------------------------------------------------------------------
    # Private commands (only exposed inside PRIVATE_GUILD_ID)
    # ------------------------------------------------------------------
    _cmd(
        "say",
        description="Send a message to a specific channel in another server the bot is in.",
        syntax="-say <server_id> <channel_name> <message>",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager",
        examples=("-say 123456789012345678 general Hello everyone!",),
        admin=True,
        private=True,
        is_slash=False,
        category="private",
        scope="private",
        summary="Send a message to a channel in another server",
    ),
    _cmd(
        "lb_id",
        description="View another server's leaderboard by server ID.",
        syntax="-lb_id <server_id>",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager",
        examples=("-lb_id 123456789012345678",),
        admin=True,
        private=True,
        is_slash=False,
        category="private",
        scope="private",
        summary="View another server's leaderboard",
    ),
    _cmd(
        "lbs_id",
        description="View archived seasonal leaderboards for another server, by server ID.",
        syntax="-lbs_id <server_id>",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager",
        examples=("-lbs_id 123456789012345678",),
        admin=True,
        private=True,
        is_slash=False,
        category="private",
        scope="private",
        summary="View another server's archived leaderboards",
    ),
    _cmd(
        "gld",
        description=(
            "Export another server's full leaderboard (Elo, wins, losses, "
            "win rate, monthly games) as a zip file, by server ID."
        ),
        syntax="-gld <server_id>",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager",
        examples=("-gld 123456789012345678",),
        admin=True,
        private=True,
        is_slash=False,
        category="private",
        scope="private",
        summary="Export another server's full leaderboard",
    ),
    _cmd(
        "st",
        description=(
            "View a player's stats in another server, by server ID and the "
            "player's Discord ID."
        ),
        syntax="-st <server_id> <player_id>",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager",
        examples=("-st 123456789012345678 987654321098765432",),
        admin=True,
        private=True,
        is_slash=False,
        category="private",
        scope="private",
        summary="View a player's stats in another server",
    ),
    _cmd(
        "his",
        description=(
            "View a player's match history in another server, by server ID "
            "and the player's Discord ID, with optional season and month filters."
        ),
        syntax="-his <server_id> <player_id> [season] [month]",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager",
        examples=(
            "-his 123456789012345678 987654321098765432",
            "-his 123456789012345678 987654321098765432 2 1",
        ),
        admin=True,
        private=True,
        is_slash=False,
        category="private",
        scope="private",
        summary="View a player's match history in another server",
    ),
    _cmd(
        "decay_preview",
        description=(
            "Run a read-only preview of monthly Elo decay routing, channel "
            "permissions, and player Elo/league changes for any server or "
            "server group (resolving linked secondary IDs to their Primary). "
            "Defaults to a dry run of the upcoming decay; pass `last` to "
            "reconstruct the previous month from archived `lb/` snapshots."
        ),
        syntax="-decay_preview <server_id> [last]",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager",
        examples=(
            "-decay_preview 123456789012345678",
            "-decay_preview 123456789012345678 last",
        ),
        admin=True,
        private=True,
        is_slash=False,
        category="private",
        scope="private",
        summary="Read-only preview of monthly decay routing and changes",
    ),
    _cmd(
        "decay_resend",
        description=(
            "Reconstruct the most recent monthly decay log from archived `lb/` "
            "snapshots and resend the embed(s) to every active `-decay_setup` "
            "channel in the server's group after confirmation. Never modifies "
            "any database or Elo values."
        ),
        syntax="-decay_resend <server_id>",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager",
        examples=("-decay_resend 123456789012345678",),
        admin=True,
        private=True,
        is_slash=False,
        category="private",
        scope="private",
        summary="Resend the last monthly decay log after confirmation",
    ),
    _cmd(
        "hpbd",
        description="Send a happy-birthday message to a user in another server's #general channel.",
        syntax="-hpbd <@user> <server_id>",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager",
        examples=("-hpbd @Senko 123456789012345678",),
        admin=True,
        private=True,
        is_slash=False,
        category="private",
        scope="private",
        summary="Send a birthday message in another server",
    ),
    _cmd(
        "log",
        description="Set or clear the channel the bot posts activity logs to.",
        syntax="-log <channel>  |  -log off",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager",
        examples=("-log #bot-log", "-log off"),
        admin=True,
        private=True,
        is_slash=False,
        category="private",
        scope="private",
        summary="Set or clear the bot log channel",
    ),
    _cmd(
        "support",
        description="Set or clear the channel /msg relays DM messages into.",
        syntax="-support <channel>  |  -support off",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager",
        examples=("-support #support-relay", "-support off"),
        admin=True,
        private=True,
        is_slash=False,
        category="private",
        scope="private",
        summary="Set or clear the /msg relay channel",
    ),
    _cmd(
        "status",
        description="Show internal bot/process status: latency, loaded cogs/extensions, and command count.",
        syntax="-status",
        slash_syntax="Not available as a slash command.",
        permission="Everyone",
        examples=("-status",),
        admin=True,
        private=True,
        is_slash=False,
        category="private",
        scope="private",
        summary="Show internal bot and process status",
    ),
    _cmd(
        "servers",
        description="List all servers the bot is currently in, with server ID and member count.",
        syntax="-servers",
        slash_syntax="Not available as a slash command.",
        permission="Everyone",
        examples=("-servers",),
        admin=True,
        private=True,
        is_slash=False,
        category="private",
        scope="private",
        summary="List all servers the bot is in",
    ),
    _cmd(
        "ban_msg",
        description="Ban a user from using /msg, with an optional reason.",
        syntax="-ban_msg <discord_id> [reason]",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager",
        examples=("-ban_msg 123456789012345678 spam",),
        admin=True,
        private=True,
        is_slash=False,
        category="private",
        scope="private",
        summary="Ban a user from using /msg",
    ),
    _cmd(
        "unban_msg",
        description="Unban a user from using /msg, with an optional reason. Also DMs the user.",
        syntax="-unban_msg <discord_id> [reason]",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager",
        examples=("-unban_msg 123456789012345678",),
        admin=True,
        private=True,
        is_slash=False,
        category="private",
        scope="private",
        summary="Unban a user from using /msg",
    ),
)


PUBLIC_CATEGORIES: tuple[tuple[str, str, str], ...] = (
    ("matches", "Matches & Profile", "Matches"),
    ("stats", "Stats & Rankings", "Stats"),
    ("leagues", "Leagues & Utilities", "Leagues"),
)

ADMIN_CATEGORIES: tuple[tuple[str, str, str], ...] = (
    ("players", "Players & Matches", "Players"),
    ("season", "Season & Decay", "Season"),
    ("leagues", "Leagues", "Leagues"),
    ("groups", "Server Control & Groups", "Groups"),
)

PRIVATE_CATEGORY: tuple[str, str, str] = ("private", "Private Commands", "Private")


def commands_in_category(
    category: str, *, admin: bool = False, include_private: bool = False
) -> list[CommandHelp]:
    """Return registry entries for a given category, strictly scoped."""
    if category == "private":
        if not include_private:
            return []
        return [entry for entry in COMMAND_HELP.values() if entry.private]
    return [
        entry
        for entry in COMMAND_HELP.values()
        if not entry.private
        and entry.admin == admin
        and entry.category == category
    ]


def lookup_command_help(raw: str | None) -> CommandHelp | None:
    if not raw:
        return None
    key = raw.strip().lower().lstrip("-").lstrip("/")
    if not key:
        return None
    if key in COMMAND_HELP:
        return COMMAND_HELP[key]
    for entry in COMMAND_HELP.values():
        if key in entry.lookup_keys or key in {a.lower() for a in entry.aliases}:
            return entry
    return None


def public_command_names() -> list[str]:
    names: list[str] = []
    for entry in COMMAND_HELP.values():
        if entry.admin or entry.private:
            continue
        space_form = entry.name.replace("_", " ")
        if space_form in entry.aliases:
            # The underscore name (e.g. "export_history") is not itself a
            # usable command, only the space form (e.g. "export history")
            # is - so show only the space form, not both.
            names.append(space_form)
            names.extend(a for a in entry.aliases if a != space_form)
        else:
            names.append(entry.name)
            names.extend(entry.aliases)
    return sorted(set(names))


def admin_command_names() -> list[str]:
    """Command names (+ aliases) for admin-only entries, used by /adhelp's
    autocomplete so a regular member's /help never shows these, while
    /adhelp (itself admin-gated) still offers them as suggestions."""
    names: list[str] = []
    for entry in COMMAND_HELP.values():
        if not entry.admin:
            continue
        names.append(entry.name)
        names.extend(entry.aliases)
    return sorted(set(names))


def private_command_names() -> list[str]:
    """Command names (+ aliases) for entries restricted to the private guild.
    Used to strip these out of autocomplete and reject direct detail lookups
    everywhere else."""
    names: list[str] = []
    for entry in COMMAND_HELP.values():
        if not entry.private:
            continue
        names.append(entry.name)
        names.extend(entry.aliases)
    return sorted(set(names))


def all_command_names() -> list[str]:
    names: list[str] = []
    for entry in COMMAND_HELP.values():
        names.append(entry.name)
        names.extend(entry.aliases)
    return sorted(set(names))
