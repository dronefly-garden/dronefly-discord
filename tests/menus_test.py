"""Tests for Discord menu workspace integration."""

# pylint: disable=missing-function-docstring
import asyncio
import inspect
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from dronefly.core.models import Workspace
from dronefly.discord import menus as dronefly_menus
from dronefly.discord.menus import (
    COMMUNITY_MENU_TIMEOUT,
    DATA_MENU_TIMEOUT,
    CountMenu,
    DiscordBaseMenu,
    ObservationSearchMenu,
    TaxonListMenu,
    TaxonMenu,
)


def make_menu(menu_cls, workspace, author_id=None, cog=None):
    menu = object.__new__(menu_cls)
    discord.ui.View.__init__(menu, timeout=COMMUNITY_MENU_TIMEOUT)
    menu.inat_client = SimpleNamespace(
        ctx=SimpleNamespace(workspace=workspace, author=None)
    )
    menu.author = SimpleNamespace(id=author_id) if author_id else None
    menu.cog = cog
    return menu


def test_menu_timeout_tiers():
    for menu_cls in (CountMenu, TaxonMenu):
        assert (
            inspect.signature(menu_cls.__init__).parameters["timeout"].default
            == COMMUNITY_MENU_TIMEOUT
        )
    for menu_cls in (ObservationSearchMenu, TaxonListMenu):
        assert (
            inspect.signature(menu_cls.__init__).parameters["timeout"].default
            == DATA_MENU_TIMEOUT
        )
    assert DiscordBaseMenu().timeout == 60


def make_interaction(user_id, custom_id="user", owner_ids=()):
    interaction = MagicMock()
    interaction.data = {"custom_id": custom_id}
    interaction.user = SimpleNamespace(id=user_id)
    interaction.client = SimpleNamespace(owner_ids=set(owner_ids))
    interaction.response = MagicMock()
    interaction.response.send_message = AsyncMock()
    return interaction


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("menu_cls", [CountMenu, TaxonMenu])
async def test_known_user_can_use_social_buttons(menu_cls):
    workspace = Workspace(users={"1": {"inat_user_id": 545640, "is_member": True}})
    menu = make_menu(menu_cls, workspace)
    interaction = make_interaction(1)
    assert await menu.interaction_check(interaction) is True
    interaction.response.send_message.assert_not_awaited()


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("menu_cls", [CountMenu, TaxonMenu])
async def test_unknown_user_cannot_use_social_buttons(menu_cls):
    workspace = Workspace()
    menu = make_menu(menu_cls, workspace)
    interaction = make_interaction(999)
    assert await menu.interaction_check(interaction) is False
    interaction.response.send_message.assert_awaited_once()


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("menu_cls", [CountMenu, TaxonMenu])
async def test_other_buttons_require_owner(menu_cls):
    workspace = Workspace()
    menu = make_menu(menu_cls, workspace, author_id=7)

    stranger = make_interaction(999, custom_id="stop")
    assert await menu.interaction_check(stranger) is False

    owner = make_interaction(7, custom_id="stop")
    assert await menu.interaction_check(owner) is True


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("menu_cls", [CountMenu, TaxonMenu])
async def test_stale_menu_refuses_and_seals(menu_cls):
    # A reloaded cog without a usable workspace cannot revive the menu.
    workspace = Workspace(users={"1": {"inat_user_id": 545640, "is_member": True}})
    old_cog = SimpleNamespace(
        qualified_name="INatCog",
        bot=SimpleNamespace(get_cog=lambda name: SimpleNamespace(qualified_name=name)),
    )
    menu = make_menu(menu_cls, workspace, cog=old_cog)
    interaction = make_interaction(1)
    interaction.message = MagicMock()
    interaction.message.edit = AsyncMock()

    assert await menu.interaction_check(interaction) is False
    kwargs = interaction.response.send_message.await_args.kwargs
    assert kwargs.get("ephemeral") is True
    interaction.message.edit.assert_awaited_once_with(view=None)
    assert menu.is_finished()


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("menu_cls", [ObservationSearchMenu, TaxonListMenu])
async def test_owner_paginated_menu_seals_when_cog_reload_is_unusable(menu_cls):
    workspace = Workspace()
    old_cog = SimpleNamespace(
        qualified_name="INatCog",
        bot=SimpleNamespace(get_cog=lambda name: SimpleNamespace(qualified_name=name)),
    )
    menu = make_menu(menu_cls, workspace, author_id=7, cog=old_cog)
    interaction = make_interaction(7, custom_id="back")
    interaction.message = MagicMock()
    interaction.message.edit = AsyncMock()

    assert await menu.interaction_check(interaction) is False
    interaction.message.edit.assert_awaited_once_with(view=None)
    assert menu.is_finished()


@pytest.mark.asyncio(loop_scope="session")
async def test_home_place_button_without_home_uses_followup():
    button = dronefly_menus.HomePlaceButton(discord.ButtonStyle.grey, 0)
    workspace = SimpleNamespace(place_id=AsyncMock(return_value=None))
    view = SimpleNamespace(
        inat_client=SimpleNamespace(),
        dronefly_ctx=SimpleNamespace(workspace=workspace),
        source=SimpleNamespace(),
        show_page=AsyncMock(),
    )
    button._view = view
    interaction = MagicMock()
    interaction.user = SimpleNamespace(id=1)
    interaction.response = MagicMock()
    interaction.response.defer = AsyncMock()
    interaction.response.send_message = AsyncMock()
    interaction.followup = MagicMock()
    interaction.followup.send = AsyncMock()

    await button.callback(interaction)

    interaction.response.defer.assert_awaited_once()
    interaction.response.send_message.assert_not_awaited()
    interaction.followup.send.assert_awaited_once_with(
        "You have not set a home place", ephemeral=True
    )


@pytest.mark.asyncio(loop_scope="session")
async def test_restored_menu_registers_with_real_discord_client():
    client = discord.Client(intents=discord.Intents.none())
    hooks = SimpleNamespace(save=AsyncMock(), delete=AsyncMock())
    menu = DiscordBaseMenu(timeout=COMMUNITY_MENU_TIMEOUT, session_hooks=hooks)
    menu.add_item(dronefly_menus.StopButton(discord.ButtonStyle.grey, 0))
    client.add_view(menu, message_id=12345)
    assert menu._cache_key == 12345
    menu.stop()


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("menu_cls", [CountMenu, TaxonMenu])
async def test_live_menu_still_allows_known_user(menu_cls):
    workspace = Workspace(users={"1": {"inat_user_id": 545640, "is_member": True}})
    live_cog = SimpleNamespace(qualified_name="INatCog")
    live_cog.bot = SimpleNamespace(get_cog=lambda name: live_cog)
    menu = make_menu(menu_cls, workspace, cog=live_cog)
    interaction = make_interaction(1)

    assert await menu.interaction_check(interaction) is True
    interaction.response.send_message.assert_not_awaited()


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("menu_cls", [CountMenu, TaxonMenu])
async def test_stale_menu_revives_after_cog_reload(menu_cls):
    class FakeWorkspace:
        def __init__(self):
            self.layered_workspace = object()
            self.cog = None

        async def user_id(self, user):
            return 545640

    workspace = FakeWorkspace()
    old_store = workspace.layered_workspace
    new_store = object()
    bot = SimpleNamespace()
    live_cog = SimpleNamespace(
        qualified_name="INatCog",
        bot=bot,
        _workspace_init_error=None,
        workspace=SimpleNamespace(layered_workspace=new_store),
    )
    old_cog = SimpleNamespace(qualified_name="INatCog", bot=bot)
    bot.get_cog = lambda name: live_cog
    menu = make_menu(menu_cls, workspace, cog=old_cog)
    interaction = make_interaction(1)

    assert await menu.interaction_check(interaction) is True
    assert menu.cog is live_cog
    assert menu.bot is bot
    assert workspace.cog is live_cog
    assert workspace.layered_workspace is new_store
    assert workspace.layered_workspace is not old_store
    interaction.response.send_message.assert_not_awaited()


@pytest.mark.asyncio(loop_scope="session")
async def test_timeout_clears_view_components():
    menu = object.__new__(CountMenu)
    discord.ui.View.__init__(menu, timeout=COMMUNITY_MENU_TIMEOUT)
    menu.message = MagicMock()
    menu.message.edit = AsyncMock()

    await menu.on_timeout()
    menu.message.edit.assert_awaited_once_with(view=None)
    assert menu.is_finished()


def test_menu_items_have_stable_custom_ids():
    button_ids = {
        "StopButton": "stop",
        "ForwardButton": "forward",
        "ImageForwardButton": "image_forward",
        "BackButton": "back",
        "ImageBackButton": "image_back",
        "LastItemButton": "last_item",
        "FirstItemButton": "first_item",
        "PerRankButton": "per_rank",
        "LeafButton": "leaf",
        "DirectButton": "direct",
        "CommonButton": "common",
        "ShowObservationButton": "show_observation",
        "ShowTaxonButton": "show_taxon",
        "UserButton": "user",
        "QueryUserButton": "query_user",
        "HomePlaceButton": "home_place",
        "QueryPlaceButton": "query_place",
        "TaxonomyButton": "taxonomy",
    }
    for class_name, custom_id in button_ids.items():
        item_cls = getattr(dronefly_menus, class_name)
        item = item_cls(discord.ButtonStyle.grey, None)
        assert item.custom_id == custom_id

    view = SimpleNamespace(
        selected=0,
        ctx=SimpleNamespace(selected=0),
        source=SimpleNamespace(
            query_response=SimpleNamespace(user=None),
            formatter=SimpleNamespace(image_number=None),
        ),
    )
    assert (
        dronefly_menus.SelectObservation(view, page=[]).custom_id
        == "select_observation"
    )
    assert (
        dronefly_menus.SelectTaxonListTaxon(view, page=[]).custom_id == "select_taxon"
    )
    assert (
        dronefly_menus.TaxonImageSelect(max_image_number=2).custom_id
        == "taxon_image_select"
    )
    # The inactive-menu fallback views are built from these sets, so every
    # dispatchable item must be listed there.
    assert dronefly_menus.MENU_BUTTON_CUSTOM_IDS == set(button_ids.values())
    assert dronefly_menus.MENU_SELECT_CUSTOM_IDS == {
        "select_observation",
        "select_taxon",
        "taxon_image_select",
    }


def test_restored_menus_are_persistent_with_timeout():
    hooks = SimpleNamespace(save=AsyncMock(), delete=AsyncMock())
    menu = DiscordBaseMenu(session_hooks=hooks)
    assert menu.is_persistent() is True
    assert menu.timeout == 60
    assert DiscordBaseMenu().is_persistent() is False


@pytest.mark.asyncio(loop_scope="session")
async def test_session_hooks_receive_save_and_delete():
    hooks = SimpleNamespace(save=AsyncMock(), delete=AsyncMock())
    menu = DiscordBaseMenu(session_hooks=hooks)

    await menu._save_session()
    hooks.save.assert_awaited_once_with(menu)

    await menu.cleanup()
    hooks.delete.assert_awaited_once_with(menu)

    hooks.delete.reset_mock()
    menu.message = MagicMock()
    menu.message.edit = AsyncMock()
    await menu.on_timeout()
    hooks.delete.assert_awaited_once_with(menu)


@pytest.mark.asyncio(loop_scope="session")
async def test_show_taxon_button_passes_taxon_to_taxon_command():
    # The copied context carries the interaction, so the taxon command parses
    # the taxon and query arguments separately; the selected taxon id must be
    # the taxon argument, or the taxon argument is empty and the command
    # raises EmptyArgument.
    button = dronefly_menus.ShowTaxonButton(discord.ButtonStyle.grey, 0)
    taxon_command = AsyncMock()
    original_ctx = SimpleNamespace(
        bot=SimpleNamespace(get_command=lambda name: taxon_command),
        interaction=None,
    )
    button._view = SimpleNamespace(
        ctx=original_ctx,
        select_taxon=SimpleNamespace(taxon=lambda: SimpleNamespace(id=52527)),
    )
    interaction = MagicMock()

    await button.callback(interaction)

    taxon_command.assert_awaited_once()
    ctx = taxon_command.await_args.args[0]
    assert ctx.interaction is interaction
    assert ctx is not original_ctx
    assert taxon_command.await_args.kwargs == {"taxon": "52527"}


def make_dispatch_interaction(message_id, custom_id, component_type=2):
    """Minimal interaction for dispatching a component to a view store."""
    return SimpleNamespace(
        data={
            "custom_id": custom_id,
            "component_type": component_type,
            "values": ["inactive"],
        },
        message=SimpleNamespace(id=message_id, edit=AsyncMock()),
        user=SimpleNamespace(id=42),
        response=SimpleNamespace(
            send_message=AsyncMock(),
            defer=AsyncMock(),
            is_done=lambda: False,
        ),
    )


@pytest.mark.asyncio(loop_scope="session")
async def test_inactive_menu_fallback_answers_only_orphaned_components():
    # A menu whose own view is gone (e.g. an owner-only menu after a restart)
    # must answer the press instead of timing out unacknowledged, while live
    # per-message views still win for their own message.
    class LiveButton(discord.ui.Button):
        def __init__(self, on_press):
            super().__init__(style=discord.ButtonStyle.grey, custom_id="back")
            self.on_press = on_press

        async def callback(self, interaction):
            await self.on_press(interaction)

    client = discord.Client(intents=discord.Intents.none())
    live_seen = AsyncMock()
    live_view = discord.ui.View(timeout=None)
    live_view.add_item(LiveButton(live_seen))
    client.add_view(live_view, message_id=111)
    views = dronefly_menus.add_inactive_menu_views(client)
    assert views
    assert all(view.is_persistent() for view in views)

    store = client._connection._view_store
    live_interaction = make_dispatch_interaction(111, "back")
    store.dispatch_view(2, "back", live_interaction)
    orphan_interaction = make_dispatch_interaction(222, "stop")
    store.dispatch_view(2, "stop", orphan_interaction)
    # The stop press goes to the fallback; wait for its scheduled task.
    for _ in range(100):
        if orphan_interaction.response.send_message.await_count:
            break
        await asyncio.sleep(0.01)

    live_seen.assert_awaited_once()
    live_interaction.response.send_message.assert_not_awaited()
    orphan_interaction.response.send_message.assert_awaited_once_with(
        content=dronefly_menus.INACTIVE_MENU_NOTICE, ephemeral=True
    )
    orphan_interaction.message.edit.assert_awaited_once_with(view=None)


@pytest.mark.asyncio(loop_scope="session")
async def test_inactive_menu_fallback_answers_and_clears_components():
    button = dronefly_menus.InactiveMenuButton("select_taxon")
    interaction = make_dispatch_interaction(333, "select_taxon")

    await button.callback(interaction)

    interaction.response.send_message.assert_awaited_once_with(
        content=dronefly_menus.INACTIVE_MENU_NOTICE, ephemeral=True
    )
    interaction.message.edit.assert_awaited_once_with(view=None)
