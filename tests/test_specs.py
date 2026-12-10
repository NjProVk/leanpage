"""Extraction specs written by a language model, and specs given as pydantic models."""

import json

import pytest

from leanpage.extract import skeleton, suggest_spec
from leanpage.response import Response

pytest.importorskip("selectolax", reason='needs pip install "leanpage[parse]"')

SHOP = (
    """<!doctype html><html><head><title>Shop</title><script>var tracking = 1;</script>
<style>.card { color: red }</style></head><body>
<nav class="menu"><a href="/">Home</a><a href="/about">About</a></nav>
<main><h1 id="heading">Fresh fruit</h1>
"""
    + "".join(
        f"""<div class="card" data-sku="{n}"><h2 class="name">Fruit {n}</h2>
<span class="price">{n}.50</span><a class="more" href="/fruit/{n}">More about fruit {n}</a>
<img src="/img/{n}.png" alt="Picture of fruit {n}"></div>"""
        for n in range(1, 31)
    )
    + """<p class="note">"""
    + "Very long text. " * 40
    + """</p></main></body></html>"""
)
URL = "https://shop.example/fruit"
GOOD = {"heading": "h1", "items": [{"_": ".card", "name": ".name", "price": ".price"}]}


def test_a_skeleton_shows_the_structure_in_little_space():
    shown = skeleton(SHOP, 3000)
    assert len(shown) <= 3000
    assert '<h1 id="heading">Fresh fruit</h1>' in shown
    assert '<div class="card" data-sku="1">' in shown and 'class="price">1.50</span>' in shown
    assert "Fruit 3" not in shown and '28 more <div class="card">' in shown
    assert "tracking" not in shown and "color: red" not in shown
    assert "Very long text. Very long" in shown and "Very long text. " * 10 not in shown


def test_a_model_writes_a_spec_that_is_checked_against_the_page():
    prompts = []

    def ask(prompt: str) -> str:
        prompts.append(prompt)
        return "Here it is:\n```json\n" + json.dumps(GOOD) + "\n```"

    page = Response(URL, 200, {"content-type": "text/html"}, SHOP, 0.0)
    found = suggest_spec(page, {"heading": "the page's title", "items": "name and price"}, ask)
    assert found.ok and found.spec == GOOD and not found.empty
    assert found.data["items"][1] == {"name": "Fruit 2", "price": "2.50"}
    assert len(prompts) == 1, "one question"
    assert "heading: the page's title" in prompts[0] and '<h1 id="heading">' in prompts[0]
    assert "JSON" in prompts[0] and URL in prompts[0]


def test_a_spec_that_finds_nothing_is_reported_and_can_be_asked_again():
    answers = iter(
        [
            '{"heading": "h1", "price": ".cost"}',  # No .cost on the page.
            "not json at all",
            '{"heading": "h1", "price": ".price"}',
        ]
    )
    prompts = []

    def ask(prompt: str) -> str:
        prompts.append(prompt)
        return next(answers)

    once = suggest_spec(SHOP, "the heading and the first price", ask, url=URL)
    assert not once.ok and once.empty == ["price"] and once.data["heading"] == "Fresh fruit"

    fixed = suggest_spec(SHOP, ["heading", "price"], ask, url=URL, retries=2)
    assert fixed.ok and fixed.data == {"heading": "Fresh fruit", "price": "1.50"}
    assert "not valid JSON" in prompts[-1] or "JSON" in prompts[-1]

    with pytest.raises(ValueError, match="spec"):
        suggest_spec(SHOP, "anything", lambda prompt: "[1, 2]", url=URL)
