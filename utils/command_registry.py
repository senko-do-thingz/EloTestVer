"""Central command metadata for /help and autocomplete."""

from __future__ import annotations

from dataclasses import dataclass

from utils.guards import NAME_RULE_TEXT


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

    @property
    def lookup_keys(self) -> set[str]:
        keys = {self.name.lower(), f"-{self.name.lower()}", f"/{self.name.lower()}"}
        for alias in self.aliases:
            keys.add(alias.lower())
            keys.add(f"-{alias.lower()}")
            keys.add(f"/{alias.lower()}")
        return keys


def _slash_name(name: str) -> str:
    """Slash-command display form of a command name: '_' becomes ' '."""
    return name.replace("_", " ")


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
    )


COMMAND_HELP: dict[str, CommandHelp] = {}


def _register(entry: CommandHelp) -> None:
    COMMAND_HELP[entry.name] = entry


def _register_many(*entries: CommandHelp) -> None:
    for entry in entries:
        _register(entry)


_register_many(
    _cmd(
        "help",
        description="Show available commands or detailed help for one command.",
        syntax="-help [command]",
        slash_syntax="/help [command]",
        examples=("-help", "-help report", "/help history"),
    ),
    _cmd(
        "info",
        description="Show information about the bot.",
        syntax="-info",
        slash_syntax="/info",
        examples=("-info", "/info"),
    ),
    _cmd(
        "register",
        description=f"Register with a custom name and initial 500 Elo. {NAME_RULE_TEXT}",
        syntax="-register <name>",
        slash_syntax="/register name:<name>",
        examples=("-register Senko", "/register name:Senko"),
    ),
    _cmd(
        "rename",
        description=f"Change your registered name (7-day cooldown). {NAME_RULE_TEXT}",
        syntax="-rename <new_name>",
        slash_syntax="/rename new_name:<name>",
        examples=("-rename Senko2", "/rename new_name:Senko2"),
    ),
    _cmd(
        "report",
        aliases=("rp",),
        description="Report a match result between two registered players. The player with the higher score wins.",
        syntax="-report @player1 <score1> <score2> @player2  |  -report @winner <score> @loser",
        slash_syntax="/report player1:<@user> p1_score:<0-4> p2_score:<0-4> player2:<@user>",
        examples=(
            "-report @Senko 3 1 @Autony",
            "-report @Senko 31 @Autony",
            "/report player1:@Senko p1_score:3 p2_score:1 player2:@Autony",
        ),
    ),
    _cmd(
        "history",
        description=(
            "Show your recent match history in a paginated image (10 matches per "
            "page, all matches kept). The prefix form (`-history`) always shows "
            "your own history for this server's current season/month. The slash "
            "form additionally lets you view another player's history and filter "
            "by season and/or month."
        ),
        syntax="-history",
        slash_syntax="/history [name:<@user>] [season:<n>] [month:<n>]",
        examples=(
            "-history",
            "/history",
            "/history name:@Senko",
            "/history season:2",
            "/history season:2 month:1",
        ),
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
    ),
    _cmd(
        "stats",
        description="View Elo, wins, losses, and league info for yourself or another player.",
        syntax="-stats [@player | name | id]",
        slash_syntax="/stats [name:<name> | mention:<@user> | discord_id:<id>]",
        examples=(
            "-stats",
            "-stats @Senko",
            "/stats name:Senko",
            "/stats mention:@Senko",
            "/stats discord_id:123456789012345678",
        ),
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
    ),
    _cmd(
        "compare",
        aliases=("cp",),
        description="Compare two registered players side by side.",
        syntax="-compare <player1> <player2>",
        slash_syntax="/compare player1:<@user|name> player2:<@user|name>",
        examples=("-compare Senko Autony", "/compare player1:Senko player2:Autony"),
    ),
    _cmd(
        "leaderboard",
        aliases=("lb",),
        description="Show the server leaderboard.",
        syntax="-leaderboard",
        slash_syntax="/leaderboard",
        examples=("-lb", "/leaderboard"),
    ),
    _cmd(
        "lbs",
        description="Show archived leaderboards for each season.",
        syntax="-lbs",
        slash_syntax="/lbs",
        examples=("-lbs", "/lbs"),
    ),
    _cmd(
        "leagues",
        description="Show discovered leagues and optional roster filter by name.",
        syntax="-leagues [name]",
        slash_syntax="/leagues [league_query:<substring>]",
        examples=("-leagues", "-leagues Gold", "/leagues league_query:Gold"),
    ),
    _cmd(
        "adhelp",
        description="Show admin-only commands, or detailed help for one admin command.",
        syntax="-adhelp [command]",
        slash_syntax="/adhelp [command:<name>]",
        permission="Elo Bot Manager (local, Primary, or Mother server)",
        examples=("-adhelp", "-adhelp revert", "/adhelp command:revert"),
        admin=True,
    ),
    _cmd(
        "register_o",
        aliases=("register_oid",),
        description="Register another player with a custom name by @mention or Discord ID (admin only).",
        syntax="-register_o <@player | discord_id> <name>",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (local, Primary, or Mother server)",
        examples=("-register_o @Autony Autony", "-register_o 123456789012345678 Autony"),
        admin=True,
        is_slash=False,
    ),
    _cmd(
        "rename_o",
        aliases=("rename_oid",),
        description="Rename another player without cooldown by @mention or Discord ID (admin only).",
        syntax="-rename_o <@player | discord_id> <new_name>",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (local, Primary, or Mother server)",
        examples=("-rename_o @Autony Autony2", "-rename_o 123456789012345678 Autony2"),
        admin=True,
        is_slash=False,
    ),
    _cmd(
        "ad_rp",
        description="Report a match using Discord IDs (admin only).",
        syntax="-ad_rp <id1> <score1> <score2> <id2>  |  -ad_rp <id1> <score> <id2>",
        slash_syntax="/ad rp player1_id:<id> p1_score:<0-4> p2_score:<0-3> player2_id:<id>",
        permission="Elo Bot Manager (local, Primary, or Mother server)",
        examples=("-ad_rp 111 3 1 222", "/ad_rp player1_id:111 p1_score:3 p2_score:1 player2_id:222"),
        admin=True,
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
        permission="Elo Bot Manager (local, Primary, or Mother server)",
        examples=(
            "-match_ids",
            "-revert 482913",
            "/revert match_id:482913",
        ),
        admin=True,
    ),
    _cmd(
        "set_e",
        aliases=("set_eid",),
        description="Set a player's Elo by @mention or Discord ID (admin only).",
        syntax="-set_e <@player | discord_id> <elo>",
        slash_syntax="/set_e player:<@user|id> elo:<number>",
        permission="Elo Bot Manager (local, Primary, or Mother server)",
        examples=("-set_e @Senko 600", "-set_e 123456789012345678 600", "/set_e player:@Senko elo:600"),
        admin=True,
    ),
    _cmd(
        "set_w",
        aliases=("set_wid",),
        description="Set win count for a player by @mention or Discord ID (admin only).",
        syntax="-set_w <@player | discord_id> <wins>",
        slash_syntax="/set_w player:<@user|id> wins:<number>",
        permission="Elo Bot Manager (local, Primary, or Mother server)",
        examples=("-set_w @Senko 10", "-set_w 123456789012345678 10"),
        admin=True,
    ),
    _cmd(
        "set_l",
        aliases=("set_lid",),
        description="Set loss count for a player by @mention or Discord ID (admin only).",
        syntax="-set_l <@player | discord_id> <losses>",
        slash_syntax="/set_l player:<@user|id> losses:<number>",
        permission="Elo Bot Manager (local, Primary, or Mother server)",
        examples=("-set_l @Senko 5", "-set_l 123456789012345678 5"),
        admin=True,
    ),
    _cmd(
        "set_g",
        aliases=("set_gid",),
        description="Set monthly games played for a player by @mention or Discord ID (admin only).",
        syntax="-set_g <@player | discord_id> <games_played>",
        slash_syntax="/set_g player:<@user|id> games_played:<number>",
        permission="Elo Bot Manager (local, Primary, or Mother server)",
        examples=("-set_g @Senko 12", "-set_g 123456789012345678 12"),
        admin=True,
    ),
    _cmd(
        "set_stats",
        description="Set all stats for a player by @mention or Discord ID (admin only).",
        syntax="-set_stats <@player | discord_id> <elo> <wins> <losses> <games_played>",
        slash_syntax="/set_stats player:<@user|id> elo:<n> wins:<n> losses:<n> games_played:<n>",
        permission="Elo Bot Manager (local, Primary, or Mother server)",
        examples=("-set_stats @Senko 600 10 5 15", "-set_stats 123456789012345678 600 10 5 15"),
        admin=True,
    ),
    _cmd(
        "months",
        description=(
            "Set the total number of months a season can have on this server "
            "(admin only). Applies to /season, -decay, and /history going forward."
        ),
        syntax="Not available as a prefix command.",
        slash_syntax="/months total_months:<n>",
        permission="Elo Bot Manager (Primary / Mother server)",
        examples=("/months total_months:3",),
        admin=True,
    ),
    _cmd(
        "season",
        description=(
            "Update the current season and month for this server (admin only). "
            "Requires /months to be set first."
        ),
        syntax="Not available as a prefix command.",
        slash_syntax="/season season:<n> month:<n>",
        permission="Elo Bot Manager (Primary / Mother server)",
        examples=("/season season:1 month:2",),
        admin=True,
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
        permission="Elo Bot Manager (Primary / Mother server)",
        examples=("-c_reg",),
        admin=True,
        is_slash=False,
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
        permission="Elo Bot Manager (Primary / Mother server)",
        examples=("-decay",),
        admin=True,
        is_slash=False,
    ),
    _cmd(
        "decay_setup",
        description=(
            "Set or clear the channel the automatic monthly -decay change "
            "log is posted to (admin only)."
        ),
        syntax="-decay_setup <channel>  |  -decay_setup off",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (Primary / Mother server)",
        examples=("-decay_setup #decay-log", "-decay_setup off"),
        admin=True,
        is_slash=False,
    ),
    _cmd(
        "nickname",
        description=(
            "Assign a short nickname to this server, used purely for file "
            "naming in -get_lb, -sum_lb, and the automatic monthly -decay "
            "task (admin only). In the private/management guild, you can also "
            "pass a <server_id> (or use /nickname) to name another server."
        ),
        syntax="-nickname <name>",
        slash_syntax="/nickname server_id:<id> name:<text> (private guild only)",
        permission="Elo Bot Manager (Primary / Mother server)",
        examples=("-nickname QS", "/nickname server_id:123456789012345678 name:QS"),
        admin=True,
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
        permission="Elo Bot Manager (local, Primary, or Mother server)",
        examples=("-get_lb",),
        admin=True,
        is_slash=False,
    ),
    _cmd(
        "set_id",
        description=(
            "Sync all of this server's registered players' Discord IDs into "
            "the archived lb/ leaderboard files (admin only). In the "
            "private/management guild, an optional <server_id> may be passed."
        ),
        syntax="-set_id",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (Primary / Mother server)",
        examples=("-set_id",),
        admin=True,
        is_slash=False,
    ),
    _cmd(
        "sum_lb",
        description=(
            "Calculate and export the total leaderboard for a specific "
            "season from this server's lb/ archive folder (admin only). In "
            "the private/management guild, an optional <server_id> may be "
            "passed before <season>."
        ),
        syntax="-sum_lb <season>",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (Primary / Mother server)",
        examples=("-sum_lb S2", "-sum_lb 2"),
        admin=True,
        is_slash=False,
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
        permission="Elo Bot Manager (local, Primary, or Mother server)",
        examples=("-match_ids",),
        admin=True,
        is_slash=False,
    ),
    _cmd(
        "devmode",
        description=(
            "Toggle dev mode for this server (admin only). While enabled, "
            "-report/-rp additionally shows a comparison against the "
            "previous Elo formula, for debugging."
        ),
        syntax="-devmode",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (Primary / Mother server)",
        examples=("-devmode",),
        admin=True,
        is_slash=False,
    ),
    _cmd(
        "reset_e",
        description=(
            "Reset every registered player's Elo to 500 and re-sync league roles "
            "(admin only, requires confirmation)."
        ),
        syntax="-reset_e",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (Primary / Mother server)",
        examples=("-reset_e",),
        admin=True,
        is_slash=False,
    ),
    _cmd(
        "say",
        description=(
            "Send a message to a specific channel in another server the bot "
            "is in (private/management guild only)."
        ),
        syntax="-say <server_id> <channel_name> <message>",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (private guild only)",
        examples=("-say 123456789012345678 general Hello everyone!",),
        admin=True,
        private=True,
        is_slash=False,
    ),
    _cmd(
        "counting",
        description=(
            "Enable or disable the counting game in a channel of this server "
            "(admin only). In the private/management guild, an optional "
            "<server_id> may be passed first."
        ),
        syntax="-counting <channel_name> <enable|disable>",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (local server / Mother server)",
        examples=("-counting counting enable", "-counting #counting disable"),
        admin=True,
        is_slash=False,
    ),
    _cmd(
        "ladd",
        description="Create league ranges and sync roles across all registered players (admin only).",
        syntax="-ladd <number>",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (Primary / Mother server)",
        examples=("-ladd 5",),
        admin=True,
        is_slash=False,
    ),
    _cmd(
        "ledit",
        description="Edit league boundaries while keeping leagues non-overlapping (admin only).",
        syntax="-ledit",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (Primary / Mother server)",
        examples=("-ledit",),
        admin=True,
        is_slash=False,
    ),
    _cmd(
        "lapply",
        description="Re-apply league roles for all registered players based on current Elo (admin only).",
        syntax="-lapply",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (Primary / Mother server)",
        examples=("-lapply",),
        admin=True,
        is_slash=False,
    ),
    _cmd(
        "lclear",
        description="Remove all league roles from players and clear all leagues from the bot data (admin only).",
        syntax="-lclear",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (Primary / Mother server)",
        examples=("-lclear",),
        admin=True,
        is_slash=False,
    ),
    _cmd(
        "lcancel",
        description="Cancel any running league task in this channel (admin only).",
        syntax="-lcancel",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (Primary / Mother server)",
        examples=("-lcancel",),
        admin=True,
        is_slash=False,
    ),
    _cmd(
        "lannounce",
        description="Add a channel for league promotion/demotion announcements (admin only).",
        syntax="-lannounce <channel>",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (local server / Mother server)",
        examples=("-lannounce #league-news",),
        admin=True,
        is_slash=False,
    ),
    _cmd(
        "lrannounce",
        description="Remove a channel from league promotion/demotion announcements (admin only).",
        syntax="-lrannounce <channel>",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (local server / Mother server)",
        examples=("-lrannounce #league-news",),
        admin=True,
        is_slash=False,
    ),
    _cmd(
        "ladmin",
        description="Admin view of all leagues, both discovered and undiscovered (admin only).",
        syntax="-ladmin [server_id]",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (local, Primary, or Mother server)",
        examples=("-ladmin", "-ladmin 123456789012345678"),
        admin=True,
        is_slash=False,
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
    ),
    _cmd(
        "lb_id",
        description="View another server's leaderboard by server ID (private/management guild only).",
        syntax="-lb_id <server_id>",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (private guild only)",
        examples=("-lb_id 123456789012345678",),
        admin=True,
        private=True,
        is_slash=False,
    ),
    _cmd(
        "gld",
        description=(
            "Export another server's full leaderboard (Elo, wins, losses, "
            "win rate, monthly games) as a zip file, by server ID "
            "(private/management guild only)."
        ),
        syntax="-gld <server_id>",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (private guild only)",
        examples=("-gld 123456789012345678",),
        admin=True,
        private=True,
        is_slash=False,
    ),
    _cmd(
        "st",
        description=(
            "View a player's stats in another server, by server ID and the "
            "player's Discord ID (private/management guild only)."
        ),
        syntax="-st <server_id> <player_id>",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (private guild only)",
        examples=("-st 123456789012345678 987654321098765432",),
        admin=True,
        private=True,
        is_slash=False,
    ),
    _cmd(
        "hpbd",
        description=(
            "Send a happy-birthday message to a user in another server's "
            "#general channel (private/management guild only)."
        ),
        syntax="-hpbd <@user> <server_id>",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (private guild only)",
        examples=("-hpbd @Senko 123456789012345678",),
        admin=True,
        private=True,
        is_slash=False,
    ),
    _cmd(
        "log",
        description="Set or clear the channel the bot posts activity logs to (private/management guild only).",
        syntax="-log <channel>  |  -log off",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (private guild only)",
        examples=("-log #bot-log", "-log off"),
        admin=True,
        private=True,
        is_slash=False,
    ),
    _cmd(
        "support",
        description=(
            "Set or clear the channel /msg relays DM messages into "
            "(private/management guild only)."
        ),
        syntax="-support <channel>  |  -support off",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (private guild only)",
        examples=("-support #support-relay", "-support off"),
        admin=True,
        private=True,
        is_slash=False,
    ),
    _cmd(
        "status",
        description="Show internal bot/process status: latency, loaded cogs/extensions, command count (private/management guild only).",
        syntax="-status",
        slash_syntax="Not available as a slash command.",
        permission="Everyone (private guild only)",
        examples=("-status",),
        admin=True,
        private=True,
        is_slash=False,
    ),
    _cmd(
        "servers",
        description="List all servers the bot is currently in, with server ID and member count (private/management guild only).",
        syntax="-servers",
        slash_syntax="Not available as a slash command.",
        permission="Everyone (private guild only)",
        examples=("-servers",),
        admin=True,
        private=True,
        is_slash=False,
    ),
    _cmd(
        "ban_msg",
        description="Ban a user from using /msg, with an optional reason (private/management guild only).",
        syntax="-ban_msg <discord_id> [reason]",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (private guild only)",
        examples=("-ban_msg 123456789012345678 spam",),
        admin=True,
        private=True,
        is_slash=False,
    ),
    _cmd(
        "unban_msg",
        description="Unban a user from using /msg, with an optional reason (private/management guild only). Also DMs the user that they've been unbanned.",
        syntax="-unban_msg <discord_id> [reason]",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (private guild only)",
        examples=("-unban_msg 123456789012345678",),
        admin=True,
        private=True,
        is_slash=False,
    ),
    _cmd(
        "lbs_id",
        description="View archived seasonal leaderboards for another server, by server ID (private/management guild only).",
        syntax="-lbs_id <server_id>",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (private guild only)",
        examples=("-lbs_id 123456789012345678",),
        admin=True,
        private=True,
        is_slash=False,
    ),
    _cmd(
        "start",
        description="Activate EloBot on this server so regular commands, counting, and announcements run (admin only).",
        syntax="-start",
        slash_syntax="/start",
        permission="Elo Bot Manager (local server / Mother server)",
        examples=("-start", "/start"),
        admin=True,
        is_slash=True,
    ),
    _cmd(
        "shutdown",
        description="Shut down EloBot on this server, pausing regular commands, counting, and announcements (admin only).",
        syntax="-shutdown",
        slash_syntax="/shutdown",
        permission="Elo Bot Manager (local server / Mother server)",
        examples=("-shutdown", "/shutdown"),
        admin=True,
        is_slash=True,
    ),
    _cmd(
        "botstate",
        description="Show the setup readiness checklist for this server, including bot status, group, season, leagues, channels, and permissions (admin only).",
        syntax="-botstate",
        slash_syntax="/botstate",
        permission="Elo Bot Manager (local, Primary, or Mother server)",
        examples=("-botstate", "/botstate"),
        admin=True,
        is_slash=True,
    ),
    _cmd(
        "group_create",
        description="Create a server group with this server as Primary and set the channel where join requests are posted (admin only).",
        syntax="-group_create <group_name> <#request_channel>",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (local server / Mother server)",
        examples=("-group_create PvZH_Main #group-requests",),
        admin=True,
        is_slash=False,
    ),
    _cmd(
        "group_disband",
        description="Disband this Primary server's group, unlinking all secondary servers and cleaning up bot-created league roles (Primary admin only).",
        syntax="-group_disband",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (Primary server / Mother server)",
        examples=("-group_disband",),
        admin=True,
        is_slash=False,
    ),
    _cmd(
        "group_channel",
        description="Update the channel where join requests for this server's group are posted (Primary admin only).",
        syntax="-group_channel <#request_channel>",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (Primary server / Mother server)",
        examples=("-group_channel #new-group-requests",),
        admin=True,
        is_slash=False,
    ),
    _cmd(
        "group_join",
        description="Request to link this server to an existing server group to share Elo data and league roles (admin only; requires Manage Roles).",
        syntax="-group_join <group_name>",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (local server / Mother server)",
        examples=("-group_join PvZH_Main",),
        admin=True,
        is_slash=False,
    ),
    _cmd(
        "group_approve",
        description="Approve a pending server group join request by Request ID (Primary admin only).",
        syntax="-group_approve <request_id>",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (Primary server / Mother server)",
        examples=("-group_approve 12",),
        admin=True,
        is_slash=False,
    ),
    _cmd(
        "group_deny",
        description="Deny a pending server group join request by Request ID (Primary admin only).",
        syntax="-group_deny <request_id>",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (Primary server / Mother server)",
        examples=("-group_deny 12",),
        admin=True,
        is_slash=False,
    ),
    _cmd(
        "group_block",
        description="Block a server ID from submitting join requests to this group and auto-deny any pending request from it (Primary admin only).",
        syntax="-group_block <server_id>",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (Primary server / Mother server)",
        examples=("-group_block 123456789012345678",),
        admin=True,
        is_slash=False,
    ),
    _cmd(
        "group_unblock",
        description="Remove a server ID from this group's join-request blocklist (Primary admin only).",
        syntax="-group_unblock <server_id>",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (Primary server / Mother server)",
        examples=("-group_unblock 123456789012345678",),
        admin=True,
        is_slash=False,
    ),
    _cmd(
        "group_blocks",
        description="List all servers currently blocked from requesting to join this group (Primary admin only).",
        syntax="-group_blocks",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (Primary server / Mother server)",
        examples=("-group_blocks",),
        admin=True,
        is_slash=False,
    ),
    _cmd(
        "group_leave",
        description="Unlink this secondary server from its server group and clean up bot-created league roles (admin only).",
        syntax="-group_leave",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (local server / Mother server)",
        examples=("-group_leave",),
        admin=True,
        is_slash=False,
    ),
    _cmd(
        "group_kick",
        description="Unlink a secondary server from this Primary server's group and clean up its bot-created league roles (Primary admin only).",
        syntax="-group_kick <server_id>",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (Primary server / Mother server)",
        examples=("-group_kick 123456789012345678",),
        admin=True,
        is_slash=False,
    ),
    _cmd(
        "group_info",
        description="Show current server group membership, Primary server, linked servers, and pending requests (admin only).",
        syntax="-group_info",
        slash_syntax="Not available as a slash command.",
        permission="Elo Bot Manager (local, Primary, or Mother server)",
        examples=("-group_info",),
        admin=True,
        is_slash=False,
    ),
)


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
    """Command names (+ aliases) for entries only usable in the private/
    management guild. Used to strip these out of /adhelp's autocomplete
    (and to reject direct detail lookups) everywhere else."""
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