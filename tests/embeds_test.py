"""Tests for Discord embed helpers."""

from dronefly.discord.embeds import make_embed, sorry


def test_make_embed():
    embed = make_embed(title="a", url="b", description="c")
    assert embed.title == "a"
    assert embed.url == "b"
    assert embed.description == "c"
    assert embed.color is not None


def test_sorry():
    assert sorry().title == "Sorry"
    assert sorry().description == "I don't understand"
    assert sorry("x").description == "x"
