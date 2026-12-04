import asyncio
import contextlib
import io
from functools import wraps

import discord
import inflect
from pyinaturalist.models import IconPhoto, Photo, Taxon

from dronefly.core import formatters
from dronefly.core.formatters.constants import WWW_BASE_URL
from dronefly.core.formatters.generic import (
    CountFormatter,
    format_taxon_names,
    TaxonFormatter,
)

# This shows up better in Discord than \u{SPARKLE}:
formatters.generic.MEANS_LABEL_EMOJI["endemic"] = ":sparkle:"

EMBED_COLOR = 0x90EE90
# From https://discordapp.com/developers/docs/resources/channel#embed-limits
MAX_EMBED_TITLE_LEN = MAX_EMBED_NAME_LEN = 256
MAX_EMBED_DESCRIPTION_LEN = 2048
MAX_EMBED_FIELDS = 25
MAX_EMBED_VALUE_LEN = 1024
MAX_EMBED_FOOTER_LEN = 2048
MAX_EMBED_AUTHOR_LEN = 256
MAX_EMBED_LEN = 6000
# It's not exactly 2**23 due to overhead, but how much less, we can't determine.
# This is a safe value that works for others.
MAX_EMBED_FILE_LEN = 8000000

p = inflect.engine()


def make_decorator(function):
    """Make a decorator that has arguments."""

    @wraps(function)
    def wrap_make_decorator(*args, **kwargs):
        if len(args) == 1 and (not kwargs) and callable(args[0]):
            # i.e. called as @make_decorator
            return function(args[0])
        # i.e. called as @make_decorator(*args, **kwargs)
        return lambda wrapped_function: function(wrapped_function, *args, **kwargs)

    return wrap_make_decorator


@make_decorator
def format_items_for_embed(function, max_len=MAX_EMBED_NAME_LEN):
    """Format items as delimited list not exceeding Discord length limits."""

    @wraps(function)
    def wrap_format_items_for_embed(*args, **kwargs):
        kwargs["max_len"] = max_len
        return function(*args, **kwargs)

    return wrap_format_items_for_embed


@format_items_for_embed
def format_taxon_names_for_embed(*args, **kwargs):
    """Format taxon names for output in embed."""
    return format_taxon_names(*args, **kwargs)


def make_count_embed(formatter: CountFormatter, description: str):
    """Make a count embed."""
    embed = make_embed(
        url=f"{formatter.source.url}",
        title=f"Observations {formatter.source.query_response.obs_query_description()}",
        description=description,
    )
    return embed


def make_embed(**kwargs):
    """Make a standard embed."""
    return discord.Embed(color=EMBED_COLOR, **kwargs)


def sorry(apology="I don't understand", title="Sorry"):
    """Notify user their request could not be satisfied."""
    return make_embed(title=title, description=apology)


async def apologize(ctx, apology="I don't understand"):
    """Send an apology and remove the message after a while.

    `ctx` only needs `send`, `guild`, and `channel` (a Red context or a
    `dronefly.discord.commands.InteractionContext`).
    """
    if not ctx.guild or ctx.channel.permissions_for(ctx.guild.me).embed_links:
        msg = await ctx.send(embed=sorry(apology=apology, title="Sorry"))
    else:
        msg = await ctx.send(f"Sorry: {apology}")
    await asyncio.sleep(30)
    with contextlib.suppress(discord.HTTPException):
        await msg.delete()


def make_taxa_embed(taxon: Taxon, formatter: TaxonFormatter, description: str):
    """Make a taxon embed."""
    embed = make_embed(
        url=f"{WWW_BASE_URL}/taxa/{taxon.id}",
        title=formatter.format_title(),
        description=description,
    )
    embed.set_thumbnail(
        url=taxon.default_photo.square_url if taxon.default_photo else taxon.icon.url
    )
    return embed


# TODO: migrate into lower level classes
def get_taxon_photo(taxon, index):
    taxon_photo = None
    if (
        index == 1
        and taxon.default_photo
        and not isinstance(taxon.default_photo, IconPhoto)
    ):
        taxon_photo = taxon.default_photo
    elif index >= 1 and index <= len(taxon.taxon_photos):
        taxon_photo = taxon.taxon_photos[index - 1]
    description = ""
    if taxon_photo:
        description = f"Photo {index} of {len(taxon.taxon_photos)}"
    else:
        if index == 1:
            description = "This taxon has no default photo."
        else:
            count = len(taxon.taxon_photos)
            description = (
                f"Photo number {index} not found.\n"
                f"Taxon has {count} {p.plural('photo', count)}."
            )
    return (taxon_photo, description)


async def fetch_image_bytes(
    photo: Photo, size: str = "large", open_timeout: float = 15
) -> bytes | None:
    binary_stream = None
    try:

        def open_and_read():
            nonlocal binary_stream
            binary_stream = photo.open(size)  # blocking; run inside thread
            return binary_stream.read()

        data = await asyncio.to_thread(
            open_and_read,
        )
        return data
    finally:
        if binary_stream is not None:
            binary_stream.close()


async def make_image_embed(
    taxon: Taxon,
    formatter: TaxonFormatter,
    index: int = 1,
    session=None,
):
    title = formatter.format_title()

    taxon_photo, description = get_taxon_photo(taxon, index)
    formatter.image_description = description
    embed = make_embed(url=f"{WWW_BASE_URL}/taxa/{taxon.id}")
    embed.title = title
    file = None
    if taxon_photo:
        image_bytes = await fetch_image_bytes(taxon_photo, "original")
        if image_bytes:
            filename = f"taxon-{taxon.id}-{index}.png"
            buf = io.BytesIO(image_bytes)
            buf.seek(0)
            file = discord.File(buf, filename=filename)
            embed.set_image(url=f"attachment://{filename}")
        else:
            embed.set_image(url=taxon_photo.original_url)
        embed.set_footer(text=taxon_photo.attribution)
    embed.description = formatter.format()
    if file:
        return {"embed": embed, "file": file}
    return embed
