"""humanize=True: a person's mouse paths, clicks, typing and wheel; keys and buttons held."""

import asyncio
import json
import random
import re
import statistics
import sys
import time
from itertools import pairwise

import pytest

from helpers import TEMP, Served, run
from leanpage import AsyncSession, Session, human
from leanpage.errors import ProtocolError

# The motion model, without a browser.


def _rng(seed: int = 1) -> random.Random:
    return random.Random(seed)


def test_a_path_ends_on_the_target_in_whole_pixels():
    for seed in range(20):
        points = human.path((10, 20), (510, 320), 120, _rng(seed))
        assert points[-1][:2] == (510, 320)
        assert all(isinstance(x, int) and isinstance(y, int) for x, y, _ in points)
        assert all(a[:2] != b[:2] for a, b in pairwise(points)), "no move without motion"


def test_a_path_takes_a_hands_time_in_frame_sized_steps():
    for seed in range(20):
        points = human.path((10, 20), (510, 320), 120, _rng(seed))
        assert 0.15 <= sum(pause for *_, pause in points) <= 1.8
        assert len(points) >= 8
        assert all(0 < pause <= 0.2 for *_, pause in points)


def test_a_path_bends_and_stays_near_the_way():
    for seed in range(20):
        points = human.path((0, 0), (600, 0), 100, _rng(seed))
        assert max(abs(y) for _, y, _ in points) >= 3, "not a ruler-straight line"
        assert all(-250 <= x <= 850 and abs(y) <= 250 for x, y, _ in points)


def test_a_path_along_the_edge_stays_inside_the_window():
    for seed in range(40):
        # Down the left edge and up to the top: a bend or an overshoot would leave the window,
        # where a real mouse sends the page nothing.
        points = human.path((3, 600), (4, 15), 30, _rng(seed), bounds=(1344, 670))
        assert all(0 <= x < 1344 and 0 <= y < 670 for x, y, _ in points)
        assert points[-1][:2] == (4, 15)
        assert all(a[:2] != b[:2] for a, b in pairwise(points))


def test_short_and_empty_moves():
    assert human.path((5, 5), (5, 5), 10, _rng()) == []
    short = human.path((5, 5), (8, 6), 10, _rng())
    assert short and short[-1][:2] == (8, 6)


def test_spots_spread_over_an_element_away_from_its_edges():
    quad = [300, 200, 421, 200, 421, 241, 300, 241]
    rng = _rng()
    spots = [human.spot(quad, rng) for _ in range(500)]
    assert all(310 <= x <= 411 and 204 <= y <= 237 for x, y in spots)
    assert len(set(spots)) >= 50, "not the same pixel every time"
    assert abs(statistics.mean(x for x, _ in spots) - 360.5) < 5
    assert abs(statistics.mean(y for _, y in spots) - 220.5) < 3


def test_keys_are_held_and_spaced_like_a_typist():
    rng = _rng()
    holds = [human.key_hold(rng) for _ in range(1000)]
    assert all(0.03 <= hold <= 0.2 for hold in holds)
    assert 0.06 <= statistics.median(holds) <= 0.11
    gaps = [human.key_gap(rng) for _ in range(1000)]
    assert all(0 < gap <= 2.0 for gap in gaps)
    assert 0.07 <= statistics.median(gaps) <= 0.2
    assert statistics.pstdev(gaps) > 0.02, "not a metronome"
    slow = [human.key_gap(rng, 0.4) for _ in range(1000)]
    assert 0.3 <= statistics.median(slow) <= 0.5
    after_word = [human.key_gap(rng, after=" ") for _ in range(1000)]
    assert statistics.median(after_word) > statistics.median(gaps)


def test_the_wheel_turns_in_whole_notches():
    rng = _rng()
    down = human.wheel_steps(450, rng)
    assert [delta for delta, _ in down] == [100] * 5
    assert down[0][1] == 0 and all(0.03 <= pause <= 0.6 for _, pause in down[1:])
    assert [delta for delta, _ in human.wheel_steps(-250, rng)] == [-100] * 3
    assert [delta for delta, _ in human.wheel_steps(30, rng)] == [100]


def test_a_visit_looks_around_inside_the_page():
    for seed in range(20):
        steps = human.visit_plan((1344, 670), _rng(seed))
        moves = [step for step in steps if step[0] == "move"]
        assert len(moves) >= 2
        assert any(step[0] == "wheel" for step in steps)
        assert all(0 < x < 1344 and 0 < y < 670 for _, x, y in moves)
        assert sum(step[1] for step in steps if step[0] == "pause") <= 3


def test_a_busy_page_does_not_bunch_the_moves_up():
    async def scenario():
        times = []

        async def send(method, params):
            times.append(time.perf_counter())  # Exact on every platform, unlike loop.time().
            if len(times) == 3:
                await asyncio.sleep(0.15)  # The page is busy for a moment.

        state = human.InputState(random.Random(3))
        state.position = (10, 10)
        await human.glide(send, state, 600, 400, 50, (1344, 670))
        gaps = [later - earlier for earlier, later in pairwise(times)]
        assert min(gaps[3:]) >= 0.004, "moves behind time still keep their pauses"

    asyncio.run(scenario())


# What a page sees.


def _of(seen: list, kind: str) -> list:
    return [event for event in seen if event["type"] == kind]


def test_plain_input_presses_shift_and_the_button_as_hardware_does():
    async def scenario(origin):
        async with AsyncSession() as session:
            async with await session.open(origin.url("/watch")) as page:
                await page.type("#field", "Ab!")
                await page.click("#target")
                seen = await page.evaluate("seen")
        assert [e["key"] for e in _of(seen, "keydown")] == ["Shift", "A", "b", "Shift", "!"]
        assert [e["key"] for e in _of(seen, "keyup")] == ["A", "Shift", "b", "!", "Shift"]
        assert [e["shift"] for e in _of(seen, "keydown")] == [True, True, False, True, True]
        press = _of(seen, "pointerdown")[0]
        assert press["pressure"] == 0.5, "a mouse button reports half pressure while down"
        assert (press["x"], press["y"]) == (round(press["x"]), round(press["y"]))

    run(scenario)


def test_humanized_clicks_travel_hold_and_land_in_different_spots():
    async def scenario(origin):
        async with AsyncSession(humanize=True) as session:
            async with await session.open(origin.url("/watch")) as page:
                assert page.humanize is True
                for _ in range(3):
                    await page.click("#target")
                    await page.hover("#field")  # Away, so that the next click comes back.
                await page.mouse_down("#target")
                await page.mouse_up("#field")  # A drag, with the button down all the way.
                seen = await page.evaluate("seen")
        downs, ups = _of(seen, "mousedown"), _of(seen, "mouseup")
        assert len(downs) == len(ups) == 4
        moves = _of(seen[: seen.index(downs[0])], "pointermove")
        assert len(moves) >= 5, "the mouse travels to the button"
        assert (moves[-1]["x"], moves[-1]["y"]) == (downs[0]["x"], downs[0]["y"])
        for down, up in zip(downs[:3], ups[:3], strict=True):
            assert 300 <= down["x"] <= 421 and 200 <= down["y"] <= 241
            assert down["target"] == "target" and up["target"] == "target"
            assert up["t"] - down["t"] >= 30, "held, not released in the same instant"
        assert len({(down["x"], down["y"]) for down in downs[:3]}) >= 2
        assert all(e["pressure"] == 0.5 for e in _of(seen, "pointerdown"))
        dragged = _of(seen[seen.index(downs[3]) : seen.index(ups[3])], "pointermove")
        assert len(dragged) >= 3 and all(e["buttons"] == 1 for e in dragged)
        assert ups[3]["target"] == "field"

    run(scenario)


def test_humanized_typing_clicks_into_the_field_and_keeps_a_rhythm():
    async def scenario(origin):
        async with AsyncSession() as session:
            async with await session.open(origin.url("/watch"), humanize=True) as page:
                await page.type("#field", "Hi you")
                assert await page.value("#field") == "Hi you"
                seen = await page.evaluate("seen")
        first = seen.index(_of(seen, "keydown")[0])
        assert any(e["target"] == "field" for e in _of(seen[:first], "mousedown"))
        downs, ups = _of(seen, "keydown"), _of(seen, "keyup")
        assert [e["key"] for e in downs] == ["Shift", "H", "i", " ", "y", "o", "u"]
        typed = [e for e in downs if e["key"] != "Shift"]
        for down in typed:
            up = next(e for e in ups if e["key"] == down["key"] and e["t"] >= down["t"])
            assert up["t"] - down["t"] >= 15
        gaps = [b["t"] - a["t"] for a, b in pairwise(typed)]
        assert max(gaps) - min(gaps) > 10, "not a metronome"
        assert downs[-1]["t"] - downs[0]["t"] >= 400

    run(scenario)


def test_humanized_scrolling_turns_the_wheel():
    async def scenario(origin):
        async with AsyncSession() as session:
            async with await session.open(origin.url("/watch")) as page:
                page.humanize = True
                await page.click("#far")  # 2400 pixels down.
                assert await page.text("#far") == "far clicked"
                await page.scroll(dy=-300)
                seen = await page.evaluate("seen")
        wheels = _of(seen, "wheel")
        down = [e for e in wheels if e["dy"] > 0]
        assert len(down) >= 5 and all(e["dy"] == 100 for e in down)
        assert [e["dy"] for e in wheels if e["dy"] < 0] == [-100] * 3

    run(scenario)


def test_keys_and_buttons_stay_down_until_released():
    with Served() as origin:
        with Session() as session:
            with session.open(origin.url("/watch")) as page:
                assert page.humanize is False
                page.key_down("Shift")
                page.click("#target")
                page.key_up("Shift")
                page.focus("#field")
                page.key_down("a")
                page.key_down("a")  # Still held: the keyboard repeats it.
                page.key_up("a")
                assert page.value("#field") == "aa"
                page.mouse_down("#target")
                page.mouse_move(500, 320)
                page.mouse_up()
                seen = page.evaluate("seen")
    assert _of(seen, "click")[0]["shift"] is True
    keys = [(e["type"], e["repeat"]) for e in seen if e["key"] == "a"]
    assert keys == [("keydown", False), ("keydown", True), ("keyup", False)]
    moved = _of(seen, "pointermove")[-1]
    assert (moved["x"], moved["y"], moved["buttons"]) == (500, 320, 1)
    assert (_of(seen, "pointerup")[-1]["x"], _of(seen, "pointerup")[-1]["y"]) == (500, 320)


def test_get_with_humanize_looks_around_before_reading():
    async def scenario(origin):
        async with AsyncSession() as session:
            plain = await session.get(origin.url("/watch"))
            looked = await session.get(origin.url("/watch"), humanize=True)
            with pytest.raises(ValueError):
                await session.get(origin.url("/watch"), mode="raw", humanize=True)
        async with AsyncSession(humanize=True) as session:
            raw = await session.get(origin.url("/watch"), mode="raw")  # No page to move over.
        assert raw.ok
        assert '<pre id="seen"></pre>' in plain.text
        counts = json.loads(re.search(r'<pre id="seen">(.*?)</pre>', looked.text).group(1))
        assert counts["pointermove"] >= 5 and counts["wheel"] >= 1
        assert not {"pointerdown", "click", "keydown"} & counts.keys(), "it only looks"

    run(scenario)


def test_browser_pages_take_humanize_from_the_browser():
    pytest.importorskip("curl_cffi", reason='needs pip install "leanpage[full]"')
    from leanpage import AsyncBrowser

    async def scenario(origin):
        async with AsyncBrowser(temp_dir=TEMP, humanize=True) as browser:
            async with await browser.open(origin.url("/watch")) as page:
                assert page.humanize is True
                await page.click("#target")
                seen = await page.evaluate("seen")
        first = seen.index(_of(seen, "mousedown")[0])
        assert len(_of(seen[:first], "pointermove")) >= 5

    run(scenario)


def test_humanized_select_check_and_press_use_keys_and_the_mouse():
    async def scenario(origin):
        async with AsyncSession(humanize=True) as session:
            async with await session.open(origin.url("/watch")) as page:
                assert await page.select("#pick", "d") == ["d"]
                await page.check("#hidden")  # Hidden itself: its label takes the click.
                assert await page.evaluate("document.querySelector('#hidden').checked")
                await page.press("#field", "a")
                seen = await page.evaluate("seen")
        arrows = [e["key"] for e in _of(seen, "keydown") if e["key"].startswith("Arrow")]
        if sys.platform != "darwin":  # A Mac opens the list on an arrow key: chosen directly.
            assert arrows == ["ArrowDown", "ArrowDown"], "Beta is disabled: Alpha, Gamma, Delta"
            changes = [e["value"] for e in _of(seen, "change") if e["target"] == "pick"]
            assert changes[-1] == "d", "a trusted change event, as the keyboard makes"
        assert any(e["target"] == "styled" for e in _of(seen, "mousedown"))
        first_key = seen.index(next(e for e in _of(seen, "keydown") if e["key"] == "a"))
        assert any(e["target"] == "field" for e in _of(seen[:first_key], "mousedown"))

    run(scenario)


def test_humanized_scrolling_in_a_frame_scrolls_the_frame():
    async def scenario(origin):
        async with AsyncSession(humanize=True) as session:
            async with await session.open(origin.url("/watch-frame")) as page:
                frame = await page.frame("#box")
                await frame.scroll(dy=300)
                assert await frame.evaluate("scrollY") > 0
                assert await page.evaluate("scrollY") == 0, "the page around it stays put"

    run(scenario)


def test_the_same_seed_moves_the_same_way():
    async def moves(origin, seed):
        async with AsyncSession(humanize=True, seed=seed) as session:
            async with await session.open(origin.url("/watch")) as page:
                await page.click("#target")
                seen = await page.evaluate("seen")
        return [(e["x"], e["y"]) for e in _of(seen, "pointermove")]

    async def scenario(origin):
        first, again, other = [await moves(origin, seed) for seed in (7, 7, 8)]
        assert first == again and len(first) >= 5
        assert first != other

    run(scenario)


def test_the_first_humanized_click_travels_even_onto_a_huge_target():
    # The mouse was put somewhere in the window before every first action, wheel or not;
    # landing on the element, it then clicked there without having moved at all.
    async def scenario(origin):
        async with AsyncSession(humanize=True) as session:
            async with await session.open(origin.url("/cover")) as page:
                await page.click("#cover")
                assert await page.evaluate("moves") >= 5

    run(scenario)


def test_a_click_finds_the_element_a_page_put_in_its_place(monkeypatch):
    # A list redrawn while it fills, as suggestions are: the element found first can be
    # gone before the mouse goes to it. As Chromium then answers, the first look fails;
    # the selector is asked again and the new element is clicked.
    async def scenario(origin):
        async with AsyncSession() as session:
            async with await session.open(origin.url("/pick")) as page:
                real = type(page)._point
                looks = []

                async def replaced_once(self, *args, **kwargs):
                    looks.append(1)
                    if len(looks) % 2:
                        detached = {"code": -32000, "message": "Node is detached from document"}
                        raise ProtocolError("DOM.scrollIntoViewIfNeeded", detached)
                    return await real(self, *args, **kwargs)

                monkeypatch.setattr(type(page), "_point", replaced_once)
                await page.click(".pick")
                page.humanize = True
                await page.click(".pick")
                assert await page.text("#out") == "2"
                assert len(looks) >= 4, "each click looked again"

    run(scenario)
