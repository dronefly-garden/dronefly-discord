"""Dronefly Discord library.

Discord.py-only helpers shared by Dronefly and other discord.py frontends
(e.g. Bombus). Nothing in this package depends on Red-DiscordBot; menus are
available from `dronefly.discord.menus`.
"""

from .commands import InteractionContext
from .embeds import apologize, make_embed, sorry
from .settings import USER_SETTINGS_NAMES, build_settings, format_user_settings
from .users import (
    LOWEST_DISCORD_ID,
    MemberLookupError,
    convert_member,
    find_guild_member_by_inat_id,
    find_member,
    make_user_embed,
    resolve_user_context,
)

__all__ = [
    "InteractionContext",
    "LOWEST_DISCORD_ID",
    "USER_SETTINGS_NAMES",
    "MemberLookupError",
    "apologize",
    "build_settings",
    "convert_member",
    "find_guild_member_by_inat_id",
    "find_member",
    "format_user_settings",
    "make_embed",
    "make_user_embed",
    "resolve_user_context",
    "sorry",
]
