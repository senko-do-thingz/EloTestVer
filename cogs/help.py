from __future__ import annotations

from datetime import datetime, timezone

import discord
from discord import app_commands
from discord.ext import commands

from db.elo_db import db_exists, get_season_month
from db.server_control_db import is_server_active, resolve_canonical_guild_id
from utils.autocomplete import command_name_autocomplete
from utils.command_registry import (
    ADMIN_CATEGORIES,
    PRIVATE_CATEGORY,
    PUBLIC_CATEGORIES,
    CommandHelp,
    admin_command_names,
    commands_in_category,
    lookup_command_help,
    private_command_names,
    public_command_names,
)
from utils.guards import is_admin, is_admin_interaction, is_special_check_error
from utils.logger import PRIVATE_GUILD_ID

_HELP_VIEW_TIMEOUT = 300.0
_MAX_SELECT_OPTIONS = 25


def _is_private_guild(guild_id: int | None) -> bool:
    return guild_id is not None and guild_id == PRIVATE_GUILD_ID


def _allow_private(guild_id: int | None, include_private: bool | None = None) -> bool:
    if not _is_private_guild(guild_id):
        return False
    return True if include_private is None else bool(include_private)


def _lookup_command_help_scoped(
    raw: str | None,
    guild_id: int | None,
    *,
    include_private: bool | None = None,
) -> CommandHelp | None:
    """Look up command metadata, hiding private-only entries outside PRIVATE_GUILD_ID."""
    entry = lookup_command_help(raw)
    if entry is None:
        return None
    if entry.private and not _allow_private(guild_id, include_private):
        return None
    return entry


async def help_command_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    # Exclude admin-only commands from /help suggestions.
    names = public_command_names()
    return await command_name_autocomplete(interaction, current, names=names)


async def adhelp_command_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    if not is_admin_interaction(interaction):
        return []
    names = admin_command_names()
    guild_id = interaction.guild.id if interaction.guild else None
    if not _is_private_guild(guild_id):
        hidden = set(private_command_names())
        names = [n for n in names if n not in hidden]
    return await command_name_autocomplete(interaction, current, names=names)


def _shutdown_banner(guild_id: int | None) -> str:
    if guild_id is None or is_server_active(guild_id):
        return ""
    return (
        "> **Notice:** EloBot is currently **shut down** on this server. "
        "An admin must run `/start` or `-start` to activate it.\n\n"
    )


def _display_command_name(entry: CommandHelp) -> str:
    space_form = entry.name.replace("_", " ")
    if space_form in entry.aliases:
        return f"/{space_form}"
    if entry.syntax.startswith("Not available as a prefix command.") and entry.is_slash:
        return f"/{entry.name}"
    return f"-{entry.name}"


def _inline_command_usage(entry: CommandHelp) -> str:
    """Return the full command usage (including required/optional inputs)."""
    if not entry.syntax.startswith("Not available as a prefix command."):
        return " | ".join(part.strip() for part in entry.syntax.split("  |  "))
    return entry.slash_syntax


def _slash_command_display(entry: CommandHelp) -> str:
    """Return the slash command invocation name (e.g. '/stats view', '/ad_rp')."""
    if entry.slash_syntax.startswith("/"):
        parts: list[str] = []
        for token in entry.slash_syntax.split():
            if token.startswith(("[", "<")) or ":" in token:
                break
            parts.append(token)
        if parts:
            return " ".join(parts)
    space_form = entry.name.replace("_", " ")
    if space_form in entry.aliases:
        return f"/{space_form}"
    return f"/{entry.name}"


def _format_command_line(entry: CommandHelp, *, show_scope: bool = False) -> str:
    usage = _inline_command_usage(entry)
    slash_note = ""
    if (
        entry.is_slash
        and not entry.syntax.startswith("Not available as a prefix command.")
        and not usage.startswith("/")
    ):
        slash_note = f" / `{_slash_command_display(entry)}`"
    alias_parts = [
        a for a in entry.aliases if a != entry.name.replace("_", " ")
    ]
    alias_note = f" ({', '.join(f'`-{a}`' for a in alias_parts[:2])})" if alias_parts else ""
    scope_tag = ""
    if show_scope:
        if entry.scope == "primary":
            scope_tag = " `[P]`"
        elif entry.scope == "local":
            scope_tag = " `[L]`"
    summary = entry.summary or entry.description.splitlines()[0]
    return f"`{usage}`{slash_note}{alias_note}{scope_tag} - {summary}"


def _public_categories_for(
    guild_id: int | None, *, include_private: bool | None = None
) -> list[tuple[str, str, str]]:
    cats = list(PUBLIC_CATEGORIES)
    if _allow_private(guild_id, include_private):
        cats.append(PRIVATE_CATEGORY)
    return cats


def _admin_categories_for(guild_id: int | None) -> list[tuple[str, str, str]]:
    cats = list(ADMIN_CATEGORIES)
    if _is_private_guild(guild_id):
        cats.append(PRIVATE_CATEGORY)
    return cats


def build_overview_embed(
    guild_id: int | None,
    *,
    title_suffix: str = "",
    include_private: bool | None = None,
) -> discord.Embed:
    """Build the public help overview dashboard embed."""
    allow_private = _allow_private(guild_id, include_private)
    categories = _public_categories_for(guild_id, include_private=allow_private)
    title = "EloBot Help - Overview"
    if title_suffix:
        title += title_suffix
    embed = discord.Embed(
        title=title,
        description=(
            f"{_shutdown_banner(guild_id)}"
            "Pick a tab below to browse commands, or select a command from "
            "the dropdown to inspect its syntax and examples."
        ),
        color=discord.Color.blue(),
    )
    for cat_key, cat_title, _short_label in categories:
        entries = commands_in_category(
            cat_key, admin=False, include_private=allow_private
        )
        preview = ", ".join(f"`{_display_command_name(e)}`" for e in entries[:5])
        if len(entries) > 5:
            preview += f", +{len(entries) - 5} more"
        embed.add_field(
            name=f"{cat_title} ({len(entries)})",
            value=preview or "-",
            inline=False,
        )
    embed.set_footer(text="Tip: Use -help <command> or /help command:<name> for quick lookup")
    return embed


def _build_category_embed(
    guild_id: int | None,
    cat_key: str,
    cat_title: str,
    *,
    admin: bool,
    page_num: int,
    total_pages: int,
    include_private: bool | None = None,
) -> discord.Embed:
    allow_private = _allow_private(guild_id, include_private)
    entries = commands_in_category(
        cat_key, admin=admin, include_private=allow_private
    )
    lines = [_format_command_line(entry, show_scope=admin) for entry in entries]
    header_parts = [_shutdown_banner(guild_id)] if guild_id is not None else []
    if admin and cat_key != "private":
        header_parts.append(
            "Tags: `[P]` Primary server only | `[L]` Local (this server only)\n"
        )
    body = "\n".join(lines) if lines else "No commands available in this category."
    if admin and cat_key == "leagues":
        body += "\n\nTip: Use `-lhelp` for the full league command guide."
    description = "".join(header_parts) + body
    if len(description) > 4000:
        description = description[:3997].rstrip() + "..."
    title_prefix = "Admin Help" if admin else "EloBot Help"
    embed = discord.Embed(
        title=f"{title_prefix} - {cat_title}",
        description=description,
        color=discord.Color.dark_red() if admin else discord.Color.blue(),
    )
    embed.set_footer(
        text=f"Page {page_num}/{total_pages} | Select a command below for syntax and examples"
    )
    return embed


def build_admin_overview_embed(guild_id: int | None) -> discord.Embed:
    """Build the admin help overview dashboard embed."""
    include_private = _is_private_guild(guild_id)
    categories = _admin_categories_for(guild_id)
    embed = discord.Embed(
        title="Admin Help - Overview",
        description=(
            f"{_shutdown_banner(guild_id)}"
            "Choose a category below to browse admin commands, or select a "
            "command to view its syntax, permission scope, and examples.\n"
            "Tags: `[P]` Primary server only | `[L]` Local (this server only)"
        ),
        color=discord.Color.dark_red(),
    )
    for cat_key, cat_title, _short_label in categories:
        entries = commands_in_category(
            cat_key, admin=True, include_private=include_private
        )
        preview = ", ".join(f"`{_display_command_name(e)}`" for e in entries[:4])
        if len(entries) > 4:
            preview += f", +{len(entries) - 4} more"
        embed.add_field(
            name=f"{cat_title} ({len(entries)})",
            value=preview or "-",
            inline=False,
        )
    embed.set_footer(text="Tip: Use -adhelp <command> or /adhelp command:<name> for quick lookup")
    return embed


_LEAGUE_RELATED_COMMANDS = (
    ("-ladmin", "Admin view: show all leagues (discovered and undiscovered)."),
    ("-ladd <number>", "Create league ranges and sync roles (admin only)."),
    ("-ledit", "Edit league boundaries (admin only)."),
    ("-lapply", "Re-apply league roles for all registered players (admin only)."),
    ("-lclear", "Remove all league roles and clear all leagues (admin only)."),
    ("-lcancel", "Cancel any running league task in this channel (admin only)."),
    ("-lannounce <channel>", "Add a channel for league promotion/demotion announcements (admin only)."),
    ("-lrannounce <channel>", "Remove a channel from league announcements (admin only)."),
    ("-lhelp", "Show detailed help for all league-related commands."),
)


def build_command_detail_embed(
    entry: CommandHelp,
    *,
    guild_id: int | None = None,
    footer_text: str | None = None,
) -> discord.Embed:
    """Build the inline or standalone detail card for a single command."""
    include_private = _is_private_guild(guild_id)
    alias_text = ", ".join(f"`{a}`" for a in entry.aliases) if entry.aliases else "None"

    description = entry.description
    if include_private and entry.private_note:
        description = f"{description}\n\n{entry.private_note}"

    examples_list = list(entry.examples)
    if include_private and entry.private_examples:
        examples_list.extend(entry.private_examples)
    examples = "\n".join(f"- `{ex}`" for ex in examples_list)

    embed = discord.Embed(
        title=f"Command Detail - {entry.name}",
        description=description,
        color=discord.Color.green(),
    )
    embed.add_field(name="Prefix syntax", value=f"`{entry.syntax}`", inline=False)
    if entry.is_slash:
        embed.add_field(name="Slash syntax", value=f"`{entry.slash_syntax}`", inline=False)
    elif include_private and entry.private_slash_syntax:
        embed.add_field(
            name="Slash syntax", value=f"`{entry.private_slash_syntax}`", inline=False
        )
    embed.add_field(name="Permission", value=entry.permission, inline=True)
    embed.add_field(name="Aliases", value=alias_text, inline=True)
    embed.add_field(name="Examples", value=examples or "-", inline=False)

    if entry.name == "leagues":
        related = "\n".join(
            f"- `{cmd}` - {desc}" for cmd, desc in _LEAGUE_RELATED_COMMANDS
        )
        embed.add_field(name="Related league commands", value=related, inline=False)

    if footer_text:
        embed.set_footer(text=footer_text)
    return embed


def _build_command_select_options(
    entries: list[CommandHelp],
    *,
    selected_name: str | None = None,
) -> list[discord.SelectOption]:
    options: list[discord.SelectOption] = []
    for entry in entries[:_MAX_SELECT_OPTIONS]:
        label = _display_command_name(entry)[:100]
        desc = (entry.summary or entry.description.splitlines()[0])[:100]
        options.append(
            discord.SelectOption(
                label=label,
                value=entry.name,
                description=desc,
                default=(entry.name == selected_name),
            )
        )
    return options


async def _reject_wrong_user(interaction: discord.Interaction) -> None:
    await interaction.response.send_message(
        embed=discord.Embed(
            title="Not Your Menu",
            description="Please run the help command yourself to use this interactive menu.",
            color=discord.Color.red(),
        ),
        ephemeral=True,
    )


class _ScopedHelpView(discord.ui.View):
    """Base interactive view locked to its author with clean timeout handling."""

    def __init__(self, author_id: int, guild_id: int | None):
        super().__init__(timeout=_HELP_VIEW_TIMEOUT)
        self.author_id = author_id
        self.guild_id = guild_id
        self.message: discord.Message | None = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await _reject_wrong_user(interaction)
            return False
        return True

    async def on_timeout(self) -> None:
        for child in self.children:
            if hasattr(child, "disabled"):
                child.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except (discord.NotFound, discord.HTTPException):
                pass


class _PublicTabButton(discord.ui.Button):
    def __init__(self, tab_key: str, label: str):
        super().__init__(
            style=discord.ButtonStyle.secondary,
            label=label,
            row=0,
        )
        self.tab_key = tab_key

    async def callback(self, interaction: discord.Interaction) -> None:
        view: HelpView = self.view  # type: ignore[assignment]
        view.active_tab = self.tab_key
        view.selected_command = None
        view.sync_components()
        await interaction.response.edit_message(embed=view.create_embed(), view=view)


class _CommandDetailSelect(discord.ui.Select):
    def __init__(self, *, row: int, placeholder: str, options: list[discord.SelectOption]):
        super().__init__(
            placeholder=placeholder,
            min_values=1,
            max_values=1,
            options=options,
            row=row,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        selected = self.values[0]
        entry = _lookup_command_help_scoped(
            selected,
            view.guild_id,
            include_private=getattr(view, "include_private", None),
        )
        if entry is None:
            await interaction.response.send_message(
                embed=discord.Embed(
                    title="Command Not Found",
                    description="That command is not available here.",
                    color=discord.Color.red(),
                ),
                ephemeral=True,
            )
            return
        view.selected_command = entry.name
        view.sync_components()
        await interaction.response.edit_message(embed=view.create_embed(), view=view)


class HelpView(_ScopedHelpView):
    """Design 2 view for -help / /help: Overview + tab buttons + inline detail select."""

    def __init__(
        self,
        author_id: int,
        guild_id: int | None,
        *,
        include_private: bool | None = None,
    ):
        super().__init__(author_id=author_id, guild_id=guild_id)
        self.include_private: bool = _allow_private(guild_id, include_private)
        self.categories = _public_categories_for(
            guild_id, include_private=self.include_private
        )
        self.category_map = {key: title for key, title, _short in self.categories}
        self.active_tab: str = "overview"
        self.selected_command: str | None = None
        self.sync_components()

    def _current_entries(self) -> list[CommandHelp]:
        if self.active_tab == "overview":
            # Keep Overview dropdown focused on public commands so it never
            # silently truncates past Discord's 25-option select limit on
            # PRIVATE_GUILD_ID (the Private tab lists all private commands).
            entries: list[CommandHelp] = []
            for key, _title, _short in PUBLIC_CATEGORIES:
                entries.extend(
                    commands_in_category(key, admin=False, include_private=False)
                )
            return entries[:_MAX_SELECT_OPTIONS]
        return commands_in_category(
            self.active_tab, admin=False, include_private=self.include_private
        )

    def sync_components(self) -> None:
        self.clear_items()
        overview_btn = _PublicTabButton("overview", "Overview")
        overview_btn.style = (
            discord.ButtonStyle.primary
            if self.active_tab == "overview"
            else discord.ButtonStyle.secondary
        )
        self.add_item(overview_btn)

        for key, _title, short_label in self.categories:
            btn = _PublicTabButton(key, short_label)
            btn.style = (
                discord.ButtonStyle.primary
                if self.active_tab == key
                else discord.ButtonStyle.secondary
            )
            self.add_item(btn)

        entries = self._current_entries()
        if entries:
            placeholder = (
                "Inspect a command's syntax and examples..."
                if self.selected_command is None
                else f"Selected: {self.selected_command} (pick another command)"
            )
            self.add_item(
                _CommandDetailSelect(
                    row=1,
                    placeholder=placeholder[:150],
                    options=_build_command_select_options(
                        entries, selected_name=self.selected_command
                    ),
                )
            )

    def create_embed(self) -> discord.Embed:
        if self.selected_command is not None:
            entry = _lookup_command_help_scoped(
                self.selected_command,
                self.guild_id,
                include_private=self.include_private,
            )
            if entry is not None:
                tab_label = self.category_map.get(self.active_tab, "Overview")
                return build_command_detail_embed(
                    entry,
                    guild_id=self.guild_id if self.include_private else None,
                    footer_text=f"{tab_label} | Click a tab above to return",
                )
        if self.active_tab == "overview":
            return build_overview_embed(
                self.guild_id, include_private=self.include_private
            )
        keys = [key for key, _title, _short in self.categories]
        idx = keys.index(self.active_tab) + 1
        return _build_category_embed(
            self.guild_id,
            self.active_tab,
            self.category_map[self.active_tab],
            admin=False,
            page_num=idx,
            total_pages=len(keys),
            include_private=self.include_private,
        )


class _AdminTabButton(discord.ui.Button):
    def __init__(self, tab_key: str, label: str, *, row: int):
        super().__init__(
            style=discord.ButtonStyle.secondary,
            label=label,
            row=row,
        )
        self.tab_key = tab_key

    async def callback(self, interaction: discord.Interaction) -> None:
        view: AdminHelpView = self.view  # type: ignore[assignment]
        view.set_page_by_key(self.tab_key)
        view.selected_command = None
        view.sync_components()
        await interaction.response.edit_message(embed=view.create_embed(), view=view)


class AdminHelpView(_ScopedHelpView):
    """Design 2 view for -adhelp / /adhelp: Overview + tab buttons + inline detail select."""

    def __init__(self, author_id: int, guild_id: int | None):
        super().__init__(author_id=author_id, guild_id=guild_id)
        self.categories = _admin_categories_for(guild_id)
        self.category_map = {key: title for key, title, _short in self.categories}
        self.page_order: list[str] = ["overview"] + [key for key, _t, _s in self.categories]
        self.page = 0
        self.total_pages = len(self.page_order)
        self.selected_command: str | None = None
        self.sync_components()

    @property
    def active_key(self) -> str:
        return self.page_order[self.page]

    def set_page_by_key(self, key: str) -> None:
        if key in self.page_order:
            self.page = self.page_order.index(key)

    def _current_entries(self) -> list[CommandHelp]:
        include_private = _is_private_guild(self.guild_id)
        if self.active_key == "overview":
            # Offer quick access to common admin commands from Overview
            quick_keys = (
                "ad_rp", "revert", "set_e", "set_stats", "season", "decay",
                "ladd", "start", "shutdown", "botstate", "group_create",
                "group_join", "group_info",
            )
            entries: list[CommandHelp] = []
            for name in quick_keys:
                entry = lookup_command_help(name)
                if entry is not None and (not entry.private or include_private):
                    entries.append(entry)
            return entries[:_MAX_SELECT_OPTIONS]
        return commands_in_category(
            self.active_key, admin=True, include_private=include_private
        )

    def sync_components(self) -> None:
        self.clear_items()

        # Row 0: Overview + 4 standard categories (5 buttons on normal servers)
        # Row 1: Private tab on PRIVATE_GUILD_ID (overflow row)
        all_tabs = [("overview", "Overview")] + [
            (key, short_label) for key, _title, short_label in self.categories
        ]
        for idx, (tab_key, label) in enumerate(all_tabs):
            row = 0 if idx < 5 else 1
            btn = _AdminTabButton(tab_key, label, row=row)
            btn.style = (
                discord.ButtonStyle.primary
                if self.active_key == tab_key
                else discord.ButtonStyle.secondary
            )
            self.add_item(btn)

        # Single command detail dropdown directly below the tab button row(s)
        select_row = 1 if len(all_tabs) <= 5 else 2
        entries = self._current_entries()
        if entries:
            placeholder = (
                "Inspect a command's syntax and examples..."
                if self.selected_command is None
                else f"Selected: {self.selected_command} (pick another command)"
            )
            self.add_item(
                _CommandDetailSelect(
                    row=select_row,
                    placeholder=placeholder[:150],
                    options=_build_command_select_options(
                        entries, selected_name=self.selected_command
                    ),
                )
            )

    def create_embed(self) -> discord.Embed:
        if self.selected_command is not None:
            entry = _lookup_command_help_scoped(self.selected_command, self.guild_id)
            if entry is not None:
                tab_label = self.category_map.get(self.active_key, "Overview")
                return build_command_detail_embed(
                    entry,
                    guild_id=self.guild_id,
                    footer_text=f"{tab_label} | Click a tab above to return",
                )
        if self.active_key == "overview":
            return build_admin_overview_embed(self.guild_id)
        return _build_category_embed(
            self.guild_id,
            self.active_key,
            self.category_map[self.active_key],
            admin=True,
            page_num=self.page,
            total_pages=len(self.categories),
        )


class HelpCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def cog_command_error(self, ctx: commands.Context, error: Exception) -> None:
        if is_special_check_error(error):
            return
        if isinstance(error, commands.CheckFailure):
            embed = discord.Embed(
                title="Permission Denied",
                description="You do not have permission to use this admin command.",
                color=discord.Color.red(),
            )
            if getattr(ctx, "interaction", None) is not None:
                await ctx.send(embed=embed, ephemeral=True)
            else:
                await ctx.send(embed=embed)
            return
        raise error

    async def cog_app_command_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        if is_special_check_error(error):
            return
        if isinstance(error, app_commands.CheckFailure):
            embed = discord.Embed(
                title="Permission Denied",
                description="You do not have permission to use this admin command.",
                color=discord.Color.red(),
            )
            if interaction.response.is_done():
                await interaction.followup.send(embed=embed, ephemeral=True)
            else:
                await interaction.response.send_message(embed=embed, ephemeral=True)
            return
        raise error

    async def _help_impl(self, ctx: commands.Context, command: str | None = None) -> None:
        guild_id = ctx.guild.id if ctx.guild else None
        allow_private = _is_private_guild(guild_id) and is_admin(ctx)
        if command:
            entry = _lookup_command_help_scoped(
                command, guild_id, include_private=allow_private
            )
            if entry is None:
                await ctx.send(
                    embed=discord.Embed(
                        title="Command Not Found",
                        description=(
                            f"No command named `{command}` was found.\n"
                            "Please use `-help` on its own to view all available commands."
                        ),
                        color=discord.Color.red(),
                    )
                )
                return
            await ctx.send(
                embed=build_command_detail_embed(
                    entry, guild_id=guild_id if allow_private else None
                )
            )
            return

        view = HelpView(
            author_id=ctx.author.id,
            guild_id=guild_id,
            include_private=allow_private,
        )
        msg = await ctx.send(embed=view.create_embed(), view=view)
        if msg is not None:
            view.message = msg

    @commands.hybrid_command(
        name="help",
        description="Show available commands or detailed help for one command.",
        with_app_command=True,
    )
    @app_commands.describe(command="Command name for detailed help (optional)")
    @app_commands.autocomplete(command=help_command_autocomplete)
    @app_commands.guild_only()
    async def help_command(
        self, ctx: commands.Context, *, command: str | None = None
    ):
        await self._help_impl(ctx, command)

    @commands.hybrid_command(
        name="info",
        description="Show information about the bot.",
        help="Show information about the bot.",
        with_app_command=True,
    )
    async def info(self, ctx: commands.Context):
        current_time = datetime.now(timezone.utc).strftime("%d %b %Y, %H:%M:%S UTC")

        prefix_command_names = {cmd.qualified_name for cmd in self.bot.commands}
        tree_command_names = {cmd.qualified_name for cmd in self.bot.tree.get_commands()}
        command_count = len(prefix_command_names | tree_command_names)

        embed = discord.Embed(
            title="EloBot Information",
            description="> A Discord bot built for managing Elo-based PvZH competitions.",
            color=discord.Color.blue(),
        )
        if self.bot.user:
            embed.set_thumbnail(url=self.bot.user.display_avatar.url)

        embed.add_field(name="Developer", value="Senko", inline=True)
        embed.add_field(name="Created", value="8 Dec 2024", inline=True)
        embed.add_field(name="Programming Language", value="Python 3.13", inline=True)
        if ctx.guild is not None:
            canonical_id = resolve_canonical_guild_id(ctx.guild.id)
            if db_exists(canonical_id):
                season, month = get_season_month(canonical_id)
                season_text = f"Season: {season}, Month: {month}"
            else:
                season_text = "Not initialised yet"
            bot_status_text = "Active" if is_server_active(ctx.guild.id) else "Shut down"
        else:
            season_text = "Not available outside a server"
            bot_status_text = "Direct Message"
        embed.add_field(name="Season", value=season_text, inline=True)
        embed.add_field(name="Bot Status", value=bot_status_text, inline=True)
        embed.add_field(name="Bot Time (UTC)", value=current_time, inline=True)
        embed.add_field(name="Commands", value=str(command_count), inline=True)
        embed.add_field(
            name="\u200b",
            value=(
                "Thank you for using EloBot!\n"
                "If you encounter any issues or have suggestions, please use "
                "`/msg` to contact <@674610469977194521>."
            ),
            inline=False,
        )

        await ctx.send(embed=embed)

    @commands.hybrid_command(
        name="adhelp",
        help="Show admin-only commands, or detailed help for one admin command (admin only).",
        description="Show admin-only commands, or detailed help for one admin command (admin only).",
        with_app_command=True,
    )
    @app_commands.describe(command="Admin command name for detailed help (optional)")
    @app_commands.autocomplete(command=adhelp_command_autocomplete)
    @app_commands.guild_only()
    @commands.check(is_admin)
    async def adhelp(self, ctx: commands.Context, *, command: str | None = None):
        guild_id = ctx.guild.id if ctx.guild else None
        if command:
            entry = _lookup_command_help_scoped(command, guild_id)
            if entry is None:
                await ctx.send(
                    embed=discord.Embed(
                        title="Command Not Found",
                        description=(
                            f"No command named `{command}` was found.\n"
                            "Please use `-adhelp` on its own to view all admin commands."
                        ),
                        color=discord.Color.red(),
                    )
                )
                return
            await ctx.send(
                embed=build_command_detail_embed(entry, guild_id=guild_id)
            )
            return

        view = AdminHelpView(author_id=ctx.author.id, guild_id=guild_id)
        msg = await ctx.send(embed=view.create_embed(), view=view)
        if msg is not None:
            view.message = msg


async def setup(bot: commands.Bot):
    await bot.add_cog(HelpCog(bot))
