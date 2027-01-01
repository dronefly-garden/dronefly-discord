import contextlib
from copy import copy
import logging
from math import floor
import re
from typing import Any, Awaitable, Callable, Iterable, Optional, Union

import discord
from discord.ext import commands
from dronefly.core.clients.inat import iNatClient
from dronefly.core.formatters import (
    ObservationFormatter,
    ObservationSearchFormatter,
    TaxonListFormatter,
)
from dronefly.core.menus import (
    CountMenu as CoreCountMenu,
    CountSource as CoreCountSource,
    ObservationSearchMenu as CoreObservationSearchMenu,
    ObservationSearchSource as CoreObservationSearchSource,
    TaxonMenu as CoreTaxonMenu,
    TaxonListMenu as CoreTaxonListMenu,
    TaxonListSource as CoreTaxonListSource,
    TaxonSource as CoreTaxonSource,
)
from pyinaturalist import ROOT_TAXON_ID, Observation, Taxon
from requests import HTTPError

from .embeds import make_count_embed, make_embed, make_image_embed, make_taxa_embed
from .commands import InteractionContext
from .constants import PROTECT_WHITESPACE

logger = logging.getLogger(__name__)

# Menu timeouts, in seconds of inactivity after the last accepted interaction
# (discord.py resets the clock on every interaction). Three tiers:
# - community-accessible menus (social buttons that any linked iNat user may
#   press) live for a day: the message should stay usable in a slow channel;
# - owner-only data menus (paginated results) get 15 minutes: enough to come
#   back after a back-channel exchange, short enough to release the view and
#   its cached data;
# - simple owner-only menus keep DiscordBaseMenu's 60s default (EmbedMenu).
COMMUNITY_MENU_TIMEOUT = 24 * 60 * 60
DATA_MENU_TIMEOUT = 15 * 60

# Wording for a menu whose view is gone (stale seal and inactive-menu fallback).
INACTIVE_MENU_NOTICE = "This menu is no longer active. Please run the command again."

# Every dispatchable component of the posted menus. A posted menu whose own
# view is gone (e.g. an owner-only menu after a restart, since those are not
# persisted) is answered by the persistent fallback views built from these
# ids: discord.py looks a per-message view up first and only falls back to
# persistent views (registered without a message id) when there is none.
MENU_BUTTON_CUSTOM_IDS = frozenset(
    {
        "back",
        "common",
        "direct",
        "first_item",
        "forward",
        "home_place",
        "image_back",
        "image_forward",
        "last_item",
        "leaf",
        "per_rank",
        "query_place",
        "query_user",
        "show_observation",
        "show_taxon",
        "stop",
        "taxonomy",
        "user",
    }
)
MENU_SELECT_CUSTOM_IDS = frozenset(
    {"select_observation", "select_taxon", "taxon_image_select"}
)


class ObservationSearchSource(CoreObservationSearchSource):
    def format_page(
        self,
        page: list[Observation],
        page_number: int = 0,
        selected: Optional[int] = None,
    ):
        formatter = self._observation_search_formatter
        query_response = self.query_response
        embeds = []
        embed = make_embed(
            title=f"{self.formatter.short_description} {query_response.obs_query_description()}"
        )
        if self._url:
            embed.url = self._url
        embed.description = PROTECT_WHITESPACE + formatter.format_page(
            page, page_number, selected
        )
        footer = f"Page {page_number + 1}/{self.get_max_pages()}"
        if self.count < self.total:
            footer = f"{footer} (first {self.count} of {self.total} matches)"
        embed.set_footer(text=footer)
        for i, obs in enumerate(page):
            # add image embeds for all images:
            if i > 0:
                embed = discord.Embed(url=self._url)
            embed.set_image(url=obs.default_photo.original_url)
            embeds.append(embed)
        return embeds


class TaxonListSource(CoreTaxonListSource):
    def format_page(
        self, page: list[Taxon], page_number: int = 0, selected: Optional[int] = None
    ):
        formatter = self._taxon_list_formatter
        query_response = self.query_response
        embed = make_embed(
            title=f"{self.formatter.short_description} {query_response.obs_query_description()}"
        )
        if self._url:
            embed.url = self._url
        embed.description = formatter.format_page(page, page_number, selected)
        embed.set_footer(text=f"Page {page_number + 1}/{self.get_max_pages()}")
        return embed


class StopButton(discord.ui.Button):
    def __init__(
        self,
        style: discord.ButtonStyle,
        row: Optional[int],
    ):
        super().__init__(style=style, row=row, custom_id="stop")
        self.style = style
        self.emoji = "\N{CROSS MARK}"

    async def callback(self, interaction: discord.Interaction):
        self.view.stop()
        if hasattr(self.view, "cleanup"):
            await self.view.cleanup()
        if interaction.message.flags.ephemeral:
            await interaction.response.edit_message(view=None)
            return
        await interaction.message.delete()


class ForwardButton(discord.ui.Button):
    def __init__(
        self,
        style: discord.ButtonStyle,
        row: Optional[int],
    ):
        super().__init__(style=style, row=row, custom_id="forward")
        self.style = style
        self.emoji = "\N{BLACK RIGHT-POINTING TRIANGLE}\N{VARIATION SELECTOR-16}"

    async def callback(self, interaction: discord.Interaction):
        await self.view.show_checked_page(self.view.current_page + 1, interaction)


class ImageForwardButton(discord.ui.Button):
    def __init__(
        self,
        style: discord.ButtonStyle,
        row: Optional[int],
    ):
        super().__init__(style=style, row=row, custom_id="image_forward")
        self.style = style
        self.emoji = "\N{BLACK RIGHT-POINTING TRIANGLE}\N{VARIATION SELECTOR-16}"

    async def callback(self, interaction: discord.Interaction):
        view = self.view
        select = view.taxon_image_select
        if select.selected < select.max_image_number:
            select.selected += 1
        else:
            select.selected = 1
        await view.show_page(interaction)


class BackButton(discord.ui.Button):
    def __init__(
        self,
        style: discord.ButtonStyle,
        row: Optional[int],
    ):
        super().__init__(style=style, row=row, custom_id="back")
        self.style = style
        self.emoji = "\N{BLACK LEFT-POINTING TRIANGLE}\N{VARIATION SELECTOR-16}"

    async def callback(self, interaction: discord.Interaction):
        await self.view.show_checked_page(self.view.current_page - 1, interaction)


class ImageBackButton(discord.ui.Button):
    def __init__(
        self,
        style: discord.ButtonStyle,
        row: Optional[int],
    ):
        super().__init__(style=style, row=row, custom_id="image_back")
        self.style = style
        self.emoji = "\N{BLACK LEFT-POINTING TRIANGLE}\N{VARIATION SELECTOR-16}"

    async def callback(self, interaction: discord.Interaction):
        view = self.view
        select = view.taxon_image_select
        if select.selected > 1:
            select.selected -= 1
        else:
            select.selected = select.max_image_number
        await view.show_page(interaction)


class LastItemButton(discord.ui.Button):
    def __init__(
        self,
        style: discord.ButtonStyle,
        row: Optional[int],
    ):
        super().__init__(style=style, row=row, custom_id="last_item")
        self.style = style
        self.emoji = "\N{BLACK RIGHT-POINTING DOUBLE TRIANGLE WITH VERTICAL BAR}\N{VARIATION SELECTOR-16}"  # noqa: E501

    async def callback(self, interaction: discord.Interaction):
        await self.view.show_page(self.view.source.get_max_pages() - 1, interaction)


class FirstItemButton(discord.ui.Button):
    def __init__(
        self,
        style: discord.ButtonStyle,
        row: Optional[int],
    ):
        super().__init__(style=style, row=row, custom_id="first_item")
        self.style = style
        self.emoji = "\N{BLACK LEFT-POINTING DOUBLE TRIANGLE WITH VERTICAL BAR}\N{VARIATION SELECTOR-16}"  # noqa: E501

    async def callback(self, interaction: discord.Interaction):
        await self.view.show_page(0, interaction)


class PerRankButton(discord.ui.Button):
    def __init__(
        self,
        style: discord.ButtonStyle,
        row: Optional[int],
    ):
        super().__init__(style=style, row=row, custom_id="per_rank")
        self.style = style
        self.emoji = "\N{UP DOWN ARROW}"

    async def callback(self, interaction: discord.Interaction):
        view = self.view
        per_rank = view.source.per_rank
        if view.source.per_rank in ("leaf", "child"):
            _per_rank = "main"
        elif per_rank == "main":
            _per_rank = "any"
        elif per_rank == "any":
            current_taxon = view.select_taxon.taxon()
            if current_taxon:
                _per_rank = current_taxon.rank
            else:
                _per_rank = "main"
        else:
            _per_rank = "main"
        await view.update_source(interaction, per_rank=_per_rank)


class LeafButton(discord.ui.Button):
    def __init__(
        self,
        style: discord.ButtonStyle,
        row: Optional[int],
    ):
        super().__init__(style=style, row=row, custom_id="leaf")
        self.style = style
        self.emoji = "\N{LEAF FLUTTERING IN WIND}"

    async def callback(self, interaction: discord.Interaction):
        view = self.view
        per_rank = view.source.per_rank
        if per_rank == "leaf":
            _per_rank = "any"
        elif per_rank == "child":
            _per_rank = "leaf"
        else:
            _per_rank = "child"
        await view.update_source(interaction, per_rank=_per_rank)


class DirectButton(discord.ui.Button):
    def __init__(
        self,
        style: discord.ButtonStyle,
        row: Optional[int],
    ):
        super().__init__(style=style, row=row, custom_id="direct")
        self.style = style
        self.emoji = "\N{REGIONAL INDICATOR SYMBOL LETTER D}"

    async def callback(self, interaction: discord.Interaction):
        view = self.view
        formatter = view.source._taxon_list_formatter
        await view.update_source(interaction, with_direct=not formatter.with_direct)


class CommonButton(discord.ui.Button):
    def __init__(
        self,
        style: discord.ButtonStyle,
        row: Optional[int],
    ):
        super().__init__(style=style, row=row, custom_id="common")
        self.style = style
        self.emoji = "\N{REGIONAL INDICATOR SYMBOL LETTER C}"

    async def callback(self, interaction: discord.Interaction):
        view = self.view
        formatter = view.source._taxon_list_formatter
        await view.update_source(interaction, with_common=not formatter.with_common)


class ShowObservationButton(discord.ui.Button):
    def __init__(
        self,
        style: discord.ButtonStyle,
        row: Optional[int],
    ):
        super().__init__(style=style, row=row, custom_id="show_observation")
        self.style = style
        self.emoji = "\N{WHITE HEAVY CHECK MARK}"

    async def callback(self, interaction: discord.Interaction):
        view = self.view
        observation = view.select_observation.observation()
        if observation:
            await interaction.response.defer()
            ctx = copy(self.view.ctx)
            ctx.interaction = interaction
            await view.obs_command(ctx, query=str(observation.uri))


class ShowTaxonButton(discord.ui.Button):
    def __init__(
        self,
        style: discord.ButtonStyle,
        row: Optional[int],
    ):
        super().__init__(style=style, row=row, custom_id="show_taxon")
        self.style = style
        self.emoji = "\N{WHITE HEAVY CHECK MARK}"

    async def callback(self, interaction: discord.Interaction):
        view = self.view
        taxon_command = view.ctx.bot.get_command("taxon")
        taxon = view.select_taxon.taxon()
        if taxon:
            ctx = copy(self.view.ctx)
            ctx.interaction = interaction
            # The copied context carries the interaction, so the taxon command
            # parses the taxon and query arguments separately. An id passed as
            # the query argument leaves the taxon argument empty (EmptyArgument).
            await taxon_command(ctx, taxon=str(taxon.id))


class SelectObservationOption(discord.SelectOption):
    def __init__(
        self,
        value: int,
        label: str,
        description: str,
        default: int,
    ):

        super().__init__(
            label=label, description=description, value=str(value), default=default
        )


class SelectObservation(discord.ui.Select):
    def __init__(
        self,
        view: discord.ui.View,
        placeholder: Optional[str] = "Select an observation",
        page: list[Observation] = [],
        selected: Optional[int] = 0,
    ):
        view.selected = selected
        self.observations = page
        options = self._make_options(view, page)
        super().__init__(
            min_values=1,
            max_values=1,
            placeholder=placeholder,
            options=options,
            custom_id="select_observation",
        )

    async def callback(self, interaction: discord.Interaction):
        self.view.selected = int(self.values[0])
        await self.view.update_source(interaction)

    def observation(self):
        return self.observations[self.view.selected]

    def update_options(self, page=list[Observation], selected: Optional[int] = 0):
        self.view.selected = selected
        self.observations = page
        self.options = self._make_options(self.view, page)

    def _make_options(self, view, observations):
        options = []
        for value, observation in enumerate(observations):
            with_user = not view.source.query_response.user
            obs_formatter = ObservationFormatter(
                observation,
                compact=True,
                with_link=False,
                with_description=False,
                with_user=with_user,
                with_escapes=False,
            )
            label, description = obs_formatter.format_title_summary(
                with_link=False, with_italics=False
            )
            # TODO: format select option directly rather than tearing it apart and
            # reassemble with regex substitutions:
            description = re.sub(r"\`\s+", " ", description, re.MULTILINE)
            description = re.sub(r"^\s+\`", "", description, re.MULTILINE)
            options.append(
                SelectObservationOption(
                    value, label, description, default=(value == view.selected)
                )
            )
        return options


class SelectTaxonOption(discord.SelectOption):
    def __init__(
        self,
        value: int,
        taxon: Taxon,
        default: int,
    ):
        super().__init__(label=taxon.full_name, value=str(value), default=default)


class SelectTaxonListTaxon(discord.ui.Select):
    def __init__(
        self,
        view: discord.ui.View,
        placeholder: Optional[str] = "Select a taxon",
        page: list[Taxon] = [],
        selected: Optional[int] = 0,
    ):
        view.ctx.selected = selected
        self.taxa = page
        options = self._make_options(selected)
        super().__init__(
            min_values=1,
            max_values=1,
            placeholder=placeholder,
            options=options,
            custom_id="select_taxon",
        )

    async def callback(self, interaction: discord.Interaction):
        self.view.ctx.selected = self.values[0]
        await self.view.update_source(interaction)

    def taxon(self):
        return self.taxa[int(self.view.ctx.selected)]

    def update_options(self, page=list[Taxon], selected: Optional[int] = 0):
        self.view.ctx.selected = selected
        self.taxa = page
        self.options = self._make_options(selected)

    def _make_options(self, selected):
        options = []
        for value, taxon in enumerate(self.taxa):
            options.append(SelectTaxonOption(value, taxon, default=(value == selected)))
        return options


class TaxonImageOption(discord.SelectOption):
    def __init__(
        self,
        *args,
        value: int,
        max_image_number: int,
        **kwargs,
    ):
        label = f"Taxon image {value}/{max_image_number}"
        _kwargs = {"value": value, "label": label, **kwargs}
        super().__init__(*args, **_kwargs)


class TaxonImageSelect(discord.ui.Select):
    def __init__(
        self,
        max_image_number: int = 1,
        placeholder: Optional[str] = "",
        selected: Optional[int] = 1,
        **kwargs,
    ):
        options = self._make_options(selected, max_image_number)
        self._initially_selected = selected
        self.max_image_number = max_image_number
        super().__init__(
            min_values=1,
            max_values=1,
            placeholder=placeholder,
            options=options,
            custom_id="taxon_image_select",
            **kwargs,
        )

    @property
    def selected(self):
        return self.view.source.formatter.image_number or self._initially_selected

    @selected.setter
    def selected(self, value: int = 1):
        self.view.source.formatter.image_number = value
        for image_number in range(1, self.max_image_number + 1):
            self.options[image_number - 1].default = image_number == value

    async def callback(self, interaction: discord.Interaction):
        image_number = int(self.values[0])
        self.selected = image_number
        await self.view.show_page(interaction)

    def _make_options(self, selected: int = 1, max_image_number: int = 1):
        options = []
        if max_image_number > 1:
            range_end_exclusive = max_image_number + 1
            for value in range(1, range_end_exclusive):
                options.append(
                    TaxonImageOption(
                        value=value,
                        max_image_number=max_image_number,
                        default=value == selected,
                    )
                )
            return options


class DiscordBaseMenu(discord.ui.View):
    def __init__(
        self,
        timeout: float = 60,
        session_hooks: Any = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(timeout=timeout)
        self.message = None
        self.session_hooks = session_hooks

    def is_persistent(self) -> bool:
        """Allow ``bot.add_view`` to re-register menus with session hooks.

        Posted community menus are restored from persisted state with their
        remaining inactivity timeout, and every item has an explicit
        ``custom_id``. Timeouts still apply; the view is not persistent across
        a restart by itself, it is rebuilt from its session row.
        """
        return getattr(self, "session_hooks", None) is not None

    async def _save_session(self) -> None:
        hooks = getattr(self, "session_hooks", None)
        if hooks is not None:
            await hooks.save(self)

    async def _delete_session(self) -> None:
        hooks = getattr(self, "session_hooks", None)
        if hooks is not None:
            await hooks.delete(self)

    async def cleanup(self) -> None:
        """Called when the menu is dismissed (e.g. via its Stop button)."""
        await self._delete_session()

    async def on_timeout(self):
        self.stop()
        await self._delete_session()

        if self.message is None:
            return

        try:
            await self.message.edit(view=None)
        except (discord.HTTPException, discord.NotFound):
            pass

    def _live_cog(self):
        """Return the currently loaded cog with this menu's cog name, if any."""
        cog = getattr(self, "cog", None)
        bot = getattr(cog, "bot", None)
        get_cog = getattr(bot, "get_cog", None)
        name = getattr(cog, "qualified_name", None)
        if not name or get_cog is None:
            return None
        return get_cog(name)

    def _is_stale(self) -> bool:
        """Whether the cog that created this menu is no longer the live cog.

        A reload closes the cog's workspace store, but discord.py keeps
        dispatching interactions on the old view until it is stopped or times
        out. Such a menu must not touch the closed store.
        """
        cog = getattr(self, "cog", None)
        bot = getattr(cog, "bot", None)
        if getattr(bot, "get_cog", None) is None:
            return False
        if not getattr(cog, "qualified_name", None):
            return False
        return self._live_cog() is not cog

    def _revive_after_reload(self) -> bool:
        """Reattach a posted menu to a reloaded cog so its buttons keep working.

        A cog reload closes the old workspace store but leaves the posted view
        registered (until its timeout) with its source/formatter state intact.
        Repointing the captured workspace and cog at the live cog's store is
        enough to revive it. Returns False when there is no usable live cog.
        """
        cog = getattr(self, "cog", None)
        live = self._live_cog()
        if live is None or live is cog:
            return False
        if getattr(live, "_workspace_init_error", None) is not None:
            return False
        live_workspace = getattr(
            getattr(live, "workspace", None), "layered_workspace", None
        )
        if live_workspace is None:
            return False
        inat_client = getattr(self, "inat_client", None)
        if inat_client is None:
            inat_client = getattr(getattr(self, "ctx", None), "inat_client", None)
        dronefly_ctx = getattr(inat_client, "ctx", None)
        workspace = getattr(dronefly_ctx, "workspace", None)
        if workspace is None:
            return False
        try:
            workspace.layered_workspace = live_workspace
            if hasattr(workspace, "cog"):
                workspace.cog = live
        except AttributeError:
            return False
        self.cog = live
        self.bot = getattr(live, "bot", None)
        if inat_client is not None and hasattr(inat_client, "cog"):
            inat_client.cog = live
        return True

    async def _ensure_live(self, interaction: discord.Interaction) -> bool:
        """Revive a reloaded menu or seal it if no live cog can take over."""
        if self._is_stale() and not self._revive_after_reload():
            return await self._seal_stale(interaction)
        return True

    async def _seal_stale(self, interaction: discord.Interaction) -> bool:
        """Explain that a stale menu is inactive, then clear its components."""
        await interaction.response.send_message(
            content=INACTIVE_MENU_NOTICE, ephemeral=True
        )
        self.stop()
        await self._delete_session()
        await _clear_menu_components(interaction)
        return False


async def _clear_menu_components(interaction: discord.Interaction) -> None:
    """Remove the components of the interaction's message, if it still exists."""
    message = getattr(interaction, "message", None)
    edit = getattr(message, "edit", None)
    if edit is not None:
        with contextlib.suppress(discord.HTTPException):
            await edit(view=None)


async def _answer_inactive_menu(interaction: discord.Interaction) -> None:
    """Explain that a posted menu is inactive, then clear its components."""
    await interaction.response.send_message(
        content=INACTIVE_MENU_NOTICE, ephemeral=True
    )
    await _clear_menu_components(interaction)


class InactiveMenuButton(discord.ui.Button):
    """Answer a button on a posted menu whose own view no longer exists."""

    def __init__(self, custom_id: str) -> None:
        super().__init__(style=discord.ButtonStyle.grey, custom_id=custom_id)

    async def callback(self, interaction: discord.Interaction):
        await _answer_inactive_menu(interaction)


class InactiveMenuSelect(discord.ui.Select):
    """Answer a select on a posted menu whose own view no longer exists.

    The option is never shown: this item is only registered for dispatch by
    :func:`add_inactive_menu_views`, while the stale message keeps its own
    components until they are cleared.
    """

    def __init__(self, custom_id: str) -> None:
        super().__init__(
            custom_id=custom_id,
            options=[discord.SelectOption(label="Inactive menu", value="inactive")],
        )

    async def callback(self, interaction: discord.Interaction):
        await _answer_inactive_menu(interaction)


def build_inactive_menu_views(
    extra_button_ids: Iterable[str] = (),
    extra_select_ids: Iterable[str] = (),
) -> list[discord.ui.View]:
    """Build the persistent views that answer orphaned menu components.

    One item per view: a select takes a whole row and these items only need to
    be dispatchable, not laid out. Register them with
    :func:`add_inactive_menu_views`.
    """
    button_ids = (set(MENU_BUTTON_CUSTOM_IDS) | set(extra_button_ids)) - set(
        extra_select_ids
    )
    select_ids = set(MENU_SELECT_CUSTOM_IDS) | set(extra_select_ids)
    views = []
    for item_cls, custom_ids in (
        (InactiveMenuButton, button_ids),
        (InactiveMenuSelect, select_ids),
    ):
        for custom_id in sorted(custom_ids):
            view = discord.ui.View(timeout=None)
            view.add_item(item_cls(custom_id))
            views.append(view)
    return views


def add_inactive_menu_views(
    bot: Any,
    extra_button_ids: Iterable[str] = (),
    extra_select_ids: Iterable[str] = (),
) -> list[discord.ui.View]:
    """Register the inactive-menu fallback views once per bot.

    A component interaction on a posted menu that has no live view (e.g. an
    owner-only menu after a restart, or a restored menu whose session row was
    discarded) would otherwise never be acknowledged and the client would
    report that the bot did not respond. discord.py looks a per-message view up
    before falling back to persistent views, so live and restored menus are
    unaffected.
    """
    views = getattr(bot, "_dronefly_inactive_menu_views", None)
    if views is not None:
        return views
    views = build_inactive_menu_views(extra_button_ids, extra_select_ids)
    for view in views:
        bot.add_view(view)
    with contextlib.suppress(AttributeError, TypeError):
        bot._dronefly_inactive_menu_views = views
    return views


class UserButton(discord.ui.Button):
    def __init__(
        self,
        style: discord.ButtonStyle,
        row: Optional[int],
    ):
        super().__init__(style=style, row=row, custom_id="user")
        self.style = style
        self.emoji = "\N{BUST IN SILHOUETTE}"

    async def callback(self, interaction: discord.Interaction):
        view = self.view
        inat_client = view.inat_client
        await interaction.response.defer()
        user = await (
            await inat_client.users.from_dronefly_users(
                [interaction.user], ctx=inat_client.ctx
            )
        ).async_one()
        await self.view.source.toggle_user_count(inat_client, user)
        await self.view.show_page(interaction)


class QueryUserModal(discord.ui.Modal):
    def __init__(self, view=None):
        super().__init__(title="Add or remove a user")
        self.view = view
        self.discord_user = discord.ui.UserSelect()
        self.user_select_label = discord.ui.Label(
            text="Select a member to add/remove", component=self.discord_user
        )
        self.user_text = discord.ui.TextInput(required=False)
        self.user_text_label = discord.ui.Label(
            text="Or type an iNat username", component=self.user_text
        )
        self.add_item(self.user_select_label)
        self.add_item(self.user_text_label)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            view = self.view
            inat_client = view.inat_client
            workspace = view.dronefly_ctx.workspace

            discord_user_values = self.discord_user.values
            discord_user_value = None
            user_text_value = self.user_text.value

            if not (discord_user_values or user_text_value):
                await interaction.response.send_message(
                    content="No member selected or iNat username typed.", ephemeral=True
                )
                return
            elif discord_user_values and user_text_value:
                await interaction.response.send_message(
                    content="Choose only a member or iNat username, not both.",
                    ephemeral=True,
                )
                return
            user_for_member = None
            user_for_text = None
            inat_user_id = None
            if discord_user_values:
                discord_user_value = discord_user_values[0]
                if not isinstance(discord_user_value, discord.Member):
                    discord_user_value = await commands.MemberConverter().convert(
                        self.view.ctx, discord_user_value
                    )
                inat_user_id = await workspace.user_id(discord_user_value)
                if inat_user_id:
                    user_for_member = await inat_client.users.from_ids(
                        inat_user_id
                    ).async_one()
                    if user_for_member:
                        await view.source.toggle_user_count(
                            inat_client, user_for_member
                        )
            if user_text_value:
                inat_user_id = await workspace.user_id(user_text_value)
                if inat_user_id:
                    user_for_text = await inat_client.users.from_ids(
                        inat_user_id
                    ).async_one()
                    await view.source.toggle_user_count(inat_client, user_for_text)
        except (HTTPError, LookupError):
            pass
        if user_for_member or user_for_text:
            await view.show_page(interaction)
        elif discord_user_value:
            await interaction.response.send_message(
                content="iNat user not known for that member.", ephemeral=True
            )
        else:
            await interaction.response.send_message(
                content="iNat user not found.", ephemeral=True
            )
            return


class QueryUserButton(discord.ui.Button):
    def __init__(
        self,
        style: discord.ButtonStyle,
        row: Optional[int],
    ):
        super().__init__(style=style, row=row, custom_id="query_user")
        self.style = style
        self.emoji = "\N{BUSTS IN SILHOUETTE}"

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_modal(QueryUserModal(view=self.view))


class HomePlaceButton(discord.ui.Button):
    def __init__(
        self,
        style: discord.ButtonStyle,
        row: Optional[int],
    ):
        super().__init__(style=style, row=row, custom_id="home_place")
        self.style = style
        self.emoji = "\N{HOUSE BUILDING}"

    async def callback(self, interaction: discord.Interaction):
        view = self.view
        inat_client = view.inat_client
        workspace = view.dronefly_ctx.workspace

        await interaction.response.defer()
        place_id = await workspace.place_id("home", interaction.user)
        place = None
        if place_id:
            place = await inat_client.places.from_ids(place_id).async_one()
        if place:
            await self.view.source.toggle_place_count(inat_client, place)
            await self.view.show_page(interaction)
        else:
            await interaction.followup.send(
                "You have not set a home place", ephemeral=True
            )


class QueryPlaceModal(discord.ui.Modal):
    def __init__(self, view=None):
        super().__init__(title="Add or remove a place")
        self.view = view
        self.place_text = discord.ui.TextInput(required=True)
        self.place_text_label = discord.ui.Label(
            text="Type an iNat place or abbreviation", component=self.place_text
        )
        self.add_item(self.place_text_label)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            view = self.view
            inat_client = view.inat_client
            workspace = view.dronefly_ctx.workspace

            place_text_value = self.place_text.value

            if place_text_value:
                inat_place_id = await workspace.place_id(place_text_value)
                if inat_place_id:
                    place_for_text = await inat_client.places.from_ids(
                        inat_place_id
                    ).async_one()
                else:
                    places_for_text = await inat_client.places.autocomplete(
                        q=place_text_value, limit=1
                    ).async_all()
                    if places_for_text:
                        place_for_text = places_for_text[0]
                if place_for_text:
                    await view.source.toggle_place_count(inat_client, place_for_text)
                    await view.show_page(interaction)
                    return
        except (HTTPError, LookupError):
            pass
        await interaction.response.send_message(
            content="iNat place not found.", ephemeral=True
        )


class QueryPlaceButton(discord.ui.Button):
    def __init__(
        self,
        style: discord.ButtonStyle,
        row: Optional[int],
    ):
        super().__init__(style=style, row=row, custom_id="query_place")
        self.style = style
        self.emoji = "\N{EARTH GLOBE EUROPE-AFRICA}"

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_modal(QueryPlaceModal(view=self.view))


class TaxonomyButton(discord.ui.Button):
    def __init__(
        self,
        style: discord.ButtonStyle,
        row: Optional[int],
    ):
        super().__init__(style=style, row=row, custom_id="taxonomy")
        self.style = style
        self.emoji = "\N{REGIONAL INDICATOR SYMBOL LETTER T}"

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.defer()
        self.view.source.toggle_ancestors()
        await self.view.show_page(interaction)


class ObservationSearchMenu(DiscordBaseMenu, CoreObservationSearchMenu):
    def __init__(
        self,
        source: ObservationSearchSource,
        cog: commands.Cog,
        obs_command: Callable[[commands.Context, Any], Awaitable[Any]] = None,
        message: discord.Message = None,
        timeout: Optional[int] = DATA_MENU_TIMEOUT,
        **kwargs: Any,
    ) -> None:
        super().__init__(timeout=timeout, **kwargs)
        self.source = source
        self.cog = cog
        self.bot = None
        self.message = message
        self.ctx = None
        self.author: Optional[discord.Member] = None
        self.current_page = kwargs.get("page_start", 0)
        self.forward_button = ForwardButton(discord.ButtonStyle.grey, 0)
        self.back_button = BackButton(discord.ButtonStyle.grey, 0)
        self.first_item = FirstItemButton(discord.ButtonStyle.grey, 0)
        self.last_item = LastItemButton(discord.ButtonStyle.grey, 0)
        self.stop_button = StopButton(discord.ButtonStyle.grey, 0)
        self.show_obs_button = ShowObservationButton(discord.ButtonStyle.grey, 0)
        self.obs_command = obs_command
        self.select_observation = SelectObservation(view=self, page=[], selected=0)

    async def start(self, ctx: commands.Context):
        self.selected = 0
        self.ctx = ctx
        self.bot = self.cog.bot
        self.author = ctx.author
        # await self.source._prepare_once()
        return await self.send_initial_message(ctx)

    async def _get_kwargs_from_page(self, page):
        selected = None
        if isinstance(self.source, ObservationSearchSource):
            selected = self.selected
        value = await discord.utils.maybe_coroutine(
            self.source.format_page, page, self.current_page, selected
        )
        if isinstance(value, dict):
            return value
        elif isinstance(value, str):
            return {"content": value, "embed": None}
        elif isinstance(value, list):
            return {"embeds": value, "content": None}
        elif isinstance(value, discord.Embed):
            return {"embed": value, "content": None}

    async def get_page(self, page_number):
        _page_number = page_number
        try:
            page = await self.source.get_page(page_number)
        except StopAsyncIteration:
            # Back up and read the last page instead of the
            # requested page:
            _page_number = self.source.get_max_pages() - 1
            page = await self.source.get_page(_page_number)
        self.current_page = _page_number
        return page

    async def send_initial_message(self, ctx: commands.Context):
        """|coro|
        The default implementation of :meth:`Menu.send_initial_message`
        for the interactive pagination session.
        This implementation shows the first page of the source.
        """
        self.ctx = ctx
        page = await self.get_page(self.current_page)
        kwargs = await self._get_kwargs_from_page(page)
        if kwargs.get("embeds"):
            pages = self.source.get_max_pages()
            if pages > 1:
                self.add_item(self.back_button)
                self.add_item(self.forward_button)
            if pages > 3:
                self.add_item(self.last_item)
            if self.obs_command:
                self.add_item(self.show_obs_button)
            self.add_item(self.stop_button)
            self.select_observation = SelectObservation(
                view=self, page=page, selected=0
            )
            self.add_item(self.select_observation)
        self.message = await ctx.send(**kwargs, view=self)
        return self.message

    async def show_page(
        self, page_number: int, interaction: discord.Interaction, selected: int = 0
    ):
        page = await self.get_page(page_number)
        self.selected = selected
        self.select_observation.update_options(page, selected)
        kwargs = await self._get_kwargs_from_page(page)
        if interaction.response.is_done():
            await interaction.edit_original_response(**kwargs, view=self)
        else:
            await interaction.response.edit_message(**kwargs, view=self)

    async def show_checked_page(
        self, page_number: int, interaction: discord.Interaction
    ) -> None:
        max_pages = self.source.get_max_pages()
        try:
            if max_pages is None:
                # If it doesn't give maximum pages, it cannot be checked
                await self.show_page(page_number, interaction)
            elif page_number >= max_pages:
                await self.show_page(0, interaction)
            elif page_number < 0:
                await self.show_page(max_pages - 1, interaction)
            elif max_pages > page_number >= 0:
                await self.show_page(page_number, interaction)
        except IndexError:
            # An error happened that can be handled, so ignore it.
            pass

    async def interaction_check(self, interaction: discord.Interaction):
        """Allow only the command owner to use interactions."""
        if not await self._ensure_live(interaction):
            return False
        if interaction.user.id not in (
            *interaction.client.owner_ids,
            getattr(self.author, "id", None),
        ):
            await interaction.response.send_message(
                content="You are not authorized to interact with this.", ephemeral=True
            )
            return False
        return True

    @property
    def formatter(self) -> ObservationSearchFormatter:
        return self.source.formatter

    async def update_source(self, interaction: discord.Interaction, **kwargs):
        await interaction.response.defer()
        await self.show_page(self.current_page, interaction, self.selected)


def is_life_list(source):
    return bool(getattr(source.entries[0], "descendant_obs_count", None))


class TaxonListMenu(DiscordBaseMenu, CoreTaxonListMenu):
    def __init__(
        self,
        source: TaxonListSource,
        cog: commands.Cog,
        message: discord.Message = None,
        timeout: Optional[int] = DATA_MENU_TIMEOUT,
        **kwargs: Any,
    ) -> None:
        super().__init__(timeout=timeout, **kwargs)
        self.source = source
        self.cog = cog
        self.bot = None
        self.message = message
        self.ctx = None
        self.author: Optional[discord.Member] = None
        self.current_page = kwargs.get("page_start", 0)
        self.forward_button = ForwardButton(discord.ButtonStyle.grey, 0)
        self.back_button = BackButton(discord.ButtonStyle.grey, 0)
        if is_life_list(self.source):
            stop_row = 1
            self.first_item = FirstItemButton(discord.ButtonStyle.grey, 0)
        else:
            stop_row = 0
        self.last_item = LastItemButton(discord.ButtonStyle.grey, 0)
        self.show_button = ShowTaxonButton(discord.ButtonStyle.grey, 0)
        self.leaf_button = LeafButton(discord.ButtonStyle.grey, 1)
        self.per_rank_button = PerRankButton(discord.ButtonStyle.grey, 1)
        self.direct_button = DirectButton(discord.ButtonStyle.grey, 1)
        self.common_button = CommonButton(discord.ButtonStyle.grey, 1)
        self.stop_button = StopButton(discord.ButtonStyle.grey, stop_row)
        self.select_taxon = None
        self.root_taxon_id_stack = []

    async def start(self, ctx: commands.Context):
        ctx.selected = 0
        self.ctx = ctx
        self.bot = self.cog.bot
        self.author = ctx.author
        # await self.source._prepare_once()
        return await self.send_initial_message(ctx)

    async def _get_kwargs_from_page(self, page):
        selected = None
        if isinstance(self.source, TaxonListSource):
            selected = self.ctx.selected
        value = await discord.utils.maybe_coroutine(
            self.source.format_page, page, self.current_page, selected
        )
        if isinstance(value, dict):
            return value
        elif isinstance(value, str):
            return {"content": value, "embed": None}
        elif isinstance(value, discord.Embed):
            return {"embed": value, "content": None}

    async def send_initial_message(self, ctx: commands.Context):
        """|coro|
        The default implementation of :meth:`Menu.send_initial_message`
        for the interactive pagination session.
        This implementation shows the first page of the source.
        """
        self.ctx = ctx
        page = await self.source.get_page(self.current_page)
        kwargs = await self._get_kwargs_from_page(page)
        is_life = is_life_list(self.source)
        if is_life:
            self.add_item(self.first_item)
        self.add_item(self.back_button)
        self.add_item(self.forward_button)
        self.add_item(self.last_item)
        self.add_item(self.show_button)
        if is_life:
            # Source modifier buttons for life list:
            self.add_item(self.leaf_button)
            self.add_item(self.per_rank_button)
            self.add_item(self.direct_button)
            if self.source.query_response.user:
                self.add_item(self.common_button)
        self.add_item(self.stop_button)
        self.select_taxon = SelectTaxonListTaxon(view=self, page=page, selected=0)
        self.add_item(self.select_taxon)
        self.message = await ctx.send(**kwargs, view=self)
        return self.message

    async def show_page(
        self, page_number: int, interaction: discord.Interaction, selected: int = 0
    ):
        page = await self.source.get_page(page_number)
        self.current_page = page_number
        self.ctx.selected = selected
        kwargs = await self._get_kwargs_from_page(page)
        self.select_taxon.update_options(page, selected)
        if interaction.response.is_done():
            await interaction.edit_original_response(**kwargs, view=self)
        else:
            await interaction.response.edit_message(**kwargs, view=self)

    async def show_checked_page(
        self, page_number: int, interaction: discord.Interaction
    ) -> None:
        max_pages = self.source.get_max_pages()
        try:
            if max_pages is None:
                # If it doesn't give maximum pages, it cannot be checked
                await self.show_page(page_number, interaction)
            elif page_number >= max_pages:
                await self.show_page(0, interaction)
            elif page_number < 0:
                await self.show_page(max_pages - 1, interaction)
            elif max_pages > page_number >= 0:
                await self.show_page(page_number, interaction)
        except IndexError:
            # An error happened that can be handled, so ignore it.
            pass

    async def interaction_check(self, interaction: discord.Interaction):
        """Allow only the command owner to use interactions."""
        if not await self._ensure_live(interaction):
            return False
        if interaction.user.id not in (
            *interaction.client.owner_ids,
            getattr(self.author, "id", None),
        ):
            await interaction.response.send_message(
                content="You are not authorized to interact with this.", ephemeral=True
            )
            return False
        return True

    @property
    def formatter(self) -> TaxonListFormatter:
        return self.source.formatter

    async def update_source(self, interaction: discord.Interaction, **kwargs):
        await interaction.response.defer()
        # Replace the source with a new source, preserving the currently
        # selected taxon
        per_rank = kwargs.get("per_rank") or self.source.per_rank
        with_direct = kwargs.get("with_direct")
        if with_direct is None:
            with_direct = self.formatter.with_direct
        with_common = kwargs.get("with_common")
        if with_common is None:
            with_common = self.formatter.with_common
        short_description = self.formatter.short_description
        toggle_taxon_root = kwargs.get("toggle_taxon_root")
        per_page = self.source.per_page
        taxon_list = self.source._entries
        query_response = self.source.query_response
        current_taxon = self.select_taxon.taxon()
        root_taxon_id = (
            self.root_taxon_id_stack[-1] if self.root_taxon_id_stack else None
        )
        sort_by = kwargs.get("sort_by") or self.source.sort_by
        order = kwargs.get("order") or self.source.order
        if toggle_taxon_root:
            if current_taxon.id in self.root_taxon_id_stack:
                self.root_taxon_id_stack.pop()
                root_taxon_id = (
                    self.root_taxon_id_stack[-1] if self.root_taxon_id_stack else None
                )
            else:
                query_taxon = query_response.taxon
                # If at the top of the stack, and a taxon was specified in
                # the query, generate a new life list for its immediate
                # ancestor.
                if (
                    query_taxon
                    and query_taxon.id != ROOT_TAXON_ID
                    and not self.root_taxon_id_stack
                    and self.current_page == 0
                    and self.ctx.selected == 0
                ):
                    if query_taxon.parent_id == ROOT_TAXON_ID:
                        # Simplify the request by removing the taxon filter
                        # if we hit the top (Life)
                        query_response.taxon = None
                    else:
                        paginator = self.ctx.inat_client.taxa.from_ids(
                            query_taxon.parent_id,
                            limit=1,
                        )
                        if paginator:
                            taxa = await paginator.async_all()
                            query_response.taxon = taxa[0] if taxa else None

                    # And in either case, get a new taxon_list for the updated query response:
                    life_list = await self.ctx.inat_client.observations.life_list(
                        **query_response.obs_args()
                    )
                    if life_list:
                        taxon_list = life_list.data
                    # The first taxon on page 0 is selected:
                    root_taxon_id = None
                    current_taxon = None
                else:
                    root_taxon_id = current_taxon.id
                    self.root_taxon_id_stack.append(root_taxon_id)
        # Replace the formatter; TODO: support updating existing formatter
        formatter = TaxonListFormatter(
            with_taxa=True,
            with_direct=with_direct,
            with_common=with_common,
            short_description=short_description,
        )
        self._taxon_list_formatter = formatter
        # Replace the source
        self.source = self.source.__class__(
            taxon_list,
            query_response,
            formatter,
            per_rank=per_rank,
            per_page=per_page,
            root_taxon_id=root_taxon_id,
            sort_by=sort_by,
            order=order,
        )
        # Find the current taxon
        if current_taxon:
            # Find the taxon or the first taxon that is a descendant of it (e.g.
            # "leaf" case may have dropped the taxon if was above all of the taxa
            # in the new display)
            taxon_index = next(
                (
                    i
                    for i, taxon in enumerate(self.source.entries)
                    if current_taxon.id == taxon.id
                    or current_taxon.id in (t.id for t in taxon.ancestors)
                ),
                None,
            )

            # Or the lowest ancestor of the taxon e.g. the "main" case may have
            # dropped the taxon if it was below all of the taxa in the new display
            if taxon_index is None:
                ancestor_indices = reversed(
                    list(
                        i
                        for i, taxon in enumerate(self.source.entries)
                        if taxon.id in (t.id for t in current_taxon.ancestors)
                    )
                )
                taxon_index = next(ancestor_indices, 0)

            # Show the page with the matched taxon on it
            page = floor(taxon_index / per_page)
            selected = taxon_index % per_page
        else:
            # Should never get here as we require the select to always have a value
            page = 0
            selected = 0
        await self.show_page(page, interaction, selected)


class CountSource(CoreCountSource):
    def format_page(self):
        embed = make_count_embed(
            formatter=self.formatter,
            description=self.formatter.format(),
        )
        return embed


class CountMenu(DiscordBaseMenu, CoreCountMenu):
    ctx: commands.Context = None
    author: discord.Member = None
    message: discord.Message = None
    home_place_button: discord.Button = None
    query_place_button: discord.Button = None
    user_button: discord.Button = None
    query_user_button: discord.Button = None

    def __init__(
        self,
        cog: commands.Cog,
        inat_client: iNatClient,
        source: CountSource,
        for_place: bool = None,
        timeout: Optional[float] = COMMUNITY_MENU_TIMEOUT,
        **kwargs: Any,
    ) -> None:
        self.cog = cog
        self.bot = self.cog.bot
        self.inat_client = inat_client
        self.source = source
        self.for_place = for_place
        if for_place:
            self.home_place_button = HomePlaceButton(discord.ButtonStyle.grey, 0)
            self.query_place_button = QueryPlaceButton(discord.ButtonStyle.grey, 0)
        else:
            self.user_button = UserButton(discord.ButtonStyle.grey, 0)
            self.query_user_button = QueryUserButton(discord.ButtonStyle.grey, 0)
        super().__init__(timeout=timeout, **kwargs)

    def _add_buttons(self):
        # Place or user social buttons
        if self.for_place:
            self.add_item(self.home_place_button)
            self.add_item(self.query_place_button)
        else:
            self.add_item(self.user_button)
            self.add_item(self.query_user_button)
        # Owner-only button to cancel the menu
        self.stop_button = StopButton(discord.ButtonStyle.grey, 0)
        self.add_item(self.stop_button)

    async def start(self, ctx: commands.Context):
        self.ctx = ctx
        self.author = ctx.author
        self._add_buttons()
        message = await self.send_initial_message(ctx)
        await self._save_session()
        return message

    async def _get_kwargs_from_page(self):
        value = await discord.utils.maybe_coroutine(self.source.format_page)
        if isinstance(value, dict):
            return value
        elif isinstance(value, str):
            return {"content": value, "embed": None}
        elif isinstance(value, discord.Embed):
            return {"embed": value, "content": None}

    async def send_initial_message(self, ctx: commands.Context):
        """|coro|
        The default implementation of :meth:`Menu.send_initial_message`
        for the interactive pagination session.
        This implementation shows the first page of the source.
        """
        self.ctx = ctx
        kwargs = await self._get_kwargs_from_page()
        self.message = await ctx.send(**kwargs, view=self)
        return self.message

    async def show_page(self, interaction: discord.Interaction):
        self.current_page = 0
        kwargs = await self._get_kwargs_from_page()
        file = kwargs.pop("file", None)
        if file is not None:
            if not interaction.response.is_done():
                await interaction.response.defer()
            self.message = await self.message.edit(
                attachments=[file],
                view=self,
                **kwargs,
            )
            await self._save_session()
            return
        if interaction.response.is_done():
            await interaction.edit_original_response(**kwargs, view=self)
        else:
            await interaction.response.edit_message(**kwargs, view=self)
        await self._save_session()

    async def interaction_check(self, interaction: discord.Interaction):
        """Allow owner and known iNat user interactions."""
        if not await self._ensure_live(interaction):
            return False
        # Only some buttons can be pressed by known users:
        if interaction.data.get("custom_id") in [
            "user",
            "query_user",
            "home_place",
            "query_place",
            # "taxonomy",
        ]:
            workspace = self.dronefly_ctx.workspace
            try:
                user_id = await workspace.user_id(interaction.user)
                if not user_id:
                    raise LookupError("iNat user not known.")
            except LookupError:
                await interaction.response.send_message(
                    content="Your iNat account is not known here.", ephemeral=True
                )
                return False
            return True
        elif interaction.user.id not in (
            *interaction.client.owner_ids,
            getattr(self.author, "id", None),
        ):
            # Other buttons can only be pressed by the owner:
            await interaction.response.send_message(
                content="Only the command owner can do this.", ephemeral=True
            )
            return False
        return True


class TaxonSource(CoreTaxonSource):
    async def format_page(self, session=None):
        # TODO: migrate photo concerns into taxon source & formatter:
        if self.formatter.image_number is None:
            embed = make_taxa_embed(
                taxon=self.query_response.taxon,
                formatter=self.formatter,
                description=self.formatter.format(
                    with_title=False, with_ancestors=self.with_ancestors
                ),
            )
        else:
            embed = await make_image_embed(
                taxon=self.query_response.taxon,
                formatter=self.formatter,
                index=self.formatter.image_number,
                session=session,
            )
        return embed


class TaxonMenu(DiscordBaseMenu, CoreTaxonMenu):
    ctx: commands.Context = None
    author: discord.Member = None
    message: discord.Message = None
    taxon_image_select: discord.ui.Select = None
    home_place_button: discord.Button = None
    query_place_button: discord.Button = None
    user_button: discord.Button = None
    query_user_button: discord.Button = None

    def _add_social_buttons(self):
        if self.for_place:
            self.add_item(self.home_place_button)
            self.add_item(self.query_place_button)
        else:
            self.add_item(self.user_button)
            self.add_item(self.query_user_button)

    def __init__(
        self,
        inat_client: iNatClient,
        source: TaxonSource,
        cog: commands.Cog,
        message: discord.Message = None,
        for_place: bool = False,
        image_number: int = None,
        related_embed: discord.Embed = None,
        timeout: Optional[float] = COMMUNITY_MENU_TIMEOUT,
        **kwargs: Any,
    ) -> None:
        super().__init__(timeout=timeout, **kwargs)
        self.inat_client = inat_client
        self.source = source
        self.cog = cog
        self.bot = None
        self.message = message
        self.ctx = None
        self.author: Optional[discord.Member] = None
        self.for_place = for_place
        self.related_embed = related_embed

        row = 0
        self.home_place_button = HomePlaceButton(discord.ButtonStyle.grey, row)
        self.query_place_button = QueryPlaceButton(discord.ButtonStyle.grey, row)
        self.user_button = UserButton(discord.ButtonStyle.grey, row)
        self.query_user_button = QueryUserButton(discord.ButtonStyle.grey, row)
        self.image_back_button = ImageBackButton(discord.ButtonStyle.grey, row)
        self.image_forward_button = ImageForwardButton(discord.ButtonStyle.grey, row)
        self.taxonomy_button = TaxonomyButton(discord.ButtonStyle.grey, row)
        self.stop_button = StopButton(discord.ButtonStyle.grey, row)

        row = 1

        self._add_social_buttons()
        if source.formatter.image_number is not None:
            taxon_photos = source.formatter.query_response.taxon.taxon_photos
            max_image_number = len(taxon_photos)
            add_image_nav_controls = max_image_number > 1
            if add_image_nav_controls:
                self.taxon_image_select = TaxonImageSelect(
                    selected=image_number, max_image_number=max_image_number, row=row
                )
                self.add_item(self.image_back_button)
                self.add_item(self.image_forward_button)
            self.add_item(self.stop_button)
            if add_image_nav_controls:
                self.add_item(self.taxon_image_select)
        else:
            self.add_item(self.taxonomy_button)
            self.add_item(self.stop_button)

    async def start(self, ctx: Union[InteractionContext, commands.Context]):
        self.ctx = ctx
        self.bot = self.cog.bot
        self.author = ctx.author
        message = await self.send_initial_message(ctx)
        await self._save_session()
        return message

    async def _get_kwargs_from_page(self):
        if (
            isinstance(self.source, TaxonSource)
            and self.source.formatter.image_number is not None
        ):
            value = await self.source.format_page(session=self.inat_client.session)
        else:
            value = await discord.utils.maybe_coroutine(self.source.format_page)
        if isinstance(value, dict):
            return value
        elif isinstance(value, str):
            return {"content": value, "embed": None}
        elif isinstance(value, discord.Embed):
            if self.related_embed:
                embeds = [self.related_embed, value]
            else:
                embeds = [value]
            return {"embeds": embeds, "content": None}

    async def send_initial_message(
        self, ctx: Union[InteractionContext, commands.Context]
    ):
        kwargs = await self._get_kwargs_from_page()
        interaction = getattr(ctx, "interaction", None)
        if interaction is None:
            self.message = await ctx.send(**kwargs, view=self)
            return self.message

        if not interaction.response.is_done():
            msg = await interaction.response.send_message(**kwargs, view=self)
            if msg is None:
                self.message = await interaction.original_response()
            else:
                self.message = msg
        else:
            self.message = await interaction.followup.send(**kwargs, view=self)

        return self.message

    async def show_page(self, interaction: discord.Interaction):
        self.current_page = 0
        kwargs = await self._get_kwargs_from_page()
        file = kwargs.pop("file", None)

        if file is not None:
            if not interaction.response.is_done():
                await interaction.response.defer()
                self.message = await interaction.original_response()
                await self.message.edit(attachments=[file], view=self, **kwargs)
            else:
                await interaction.edit_original_response(
                    attachments=[file], view=self, **kwargs
                )
            await self._save_session()
            return

        if not interaction.response.is_done():
            await interaction.response.edit_message(**kwargs, view=self)
            self.message = await interaction.original_response()
        else:
            await interaction.edit_original_response(**kwargs, view=self)
            self.message = await interaction.original_response()
        await self._save_session()

    async def interaction_check(self, interaction: discord.Interaction):
        """Allow owner and known iNat user interactions."""
        if not await self._ensure_live(interaction):
            return False
        # Only some buttons can be pressed by known users:
        if interaction.data.get("custom_id") in [
            "user",
            "query_user",
            "home_place",
            "query_place",
            # "taxonomy",
        ]:
            workspace = self.dronefly_ctx.workspace
            try:
                user_id = await workspace.user_id(interaction.user)
                if not user_id:
                    raise LookupError("iNat user not known.")
            except LookupError:
                await interaction.response.send_message(
                    content="Your iNat account is not known here.", ephemeral=True
                )
                return False
            return True
        elif interaction.user.id not in (
            *interaction.client.owner_ids,
            getattr(self.author, "id", None),
        ):
            # Other buttons can only be pressed by the owner:
            await interaction.response.send_message(
                content="Only the command owner can do this.", ephemeral=True
            )
            return False
        return True
