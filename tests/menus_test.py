"""Tests for Discord menu workspace integration."""

# pylint: disable=missing-function-docstring
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from dronefly.core.models import Workspace
from dronefly.discord.menus import CountMenu, TaxonMenu


def make_menu(menu_cls, workspace, author_id=None):
    menu = object.__new__(menu_cls)
    menu.inat_client = SimpleNamespace(
        ctx=SimpleNamespace(workspace=workspace, author=None)
    )
    menu.author = SimpleNamespace(id=author_id) if author_id else None
    return menu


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
