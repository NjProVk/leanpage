"""Extraction specs given as pydantic models: request.data is then an instance."""

import pytest

from helpers import run
from leanpage import AsyncSession
from leanpage.extract import compile_spec, extract_html
from test_specs import SHOP, URL

pydantic = pytest.importorskip("pydantic")
pytest.importorskip("selectolax", reason='needs pip install "leanpage[parse]"')

from leanpage.extract import selector  # noqa: E402  (pydantic is there)


class Card(pydantic.BaseModel):
    name: str = selector(".name")
    price: float = selector(".price")
    link: str = selector("a@href")


class Page(pydantic.BaseModel):
    heading: str = selector("h1")
    cards: list[Card] = selector(".card")
    pictures: list[str] = selector("img@src")
    missing: str | None = selector(".nowhere", default=None)


class Items(pydantic.BaseModel):
    title: str = selector("h1")
    names: list[str] = selector(".item")


def test_a_pydantic_model_is_a_spec():
    expected = {
        "heading": "h1",
        "cards": [{"_": ".card", "name": ".name", "price": ".price", "link": "a@href"}],
        "pictures": ["img@src"],
        "missing": ".nowhere",
    }
    assert compile_spec(Page) == compile_spec(expected)
    found = extract_html(SHOP, Page, URL)
    assert isinstance(found, Page) and found.heading == "Fresh fruit"
    assert found.cards[0] == Card(name="Fruit 1", price=1.5, link="https://shop.example/fruit/1")
    assert found.pictures[2] == "https://shop.example/img/3.png" and found.missing is None

    class Plain(pydantic.BaseModel):  # Selectors as Field(json_schema_extra=...) work too.
        heading: str = pydantic.Field(json_schema_extra={"selector": "h1"})

    assert extract_html(SHOP, Plain, URL).heading == "Fresh fruit"

    class Unmarked(pydantic.BaseModel):
        title: str

    with pytest.raises(ValueError, match="title"):
        compile_spec(Unmarked)


def test_requests_return_model_instances():
    async def scenario(origin):
        async with AsyncSession() as session:
            for mode in ("fast", "raw"):
                response = await session.get(origin.url("/static-list"), mode=mode, extract=Items)
                assert isinstance(response.data, Items), mode
                assert response.data.names == ["Apple EUR", "Pear EUR"]

    run(scenario)
