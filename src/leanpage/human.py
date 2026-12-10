"""A person's way with the mouse, the keyboard and the wheel, for `humanize=True`.

Without it input is quick and exact: the mouse jumps to the middle of an element, and a
button or a key goes down and up within the same millisecond. With it the mouse travels a
slightly bent path, slow at both ends and quick in between, and stops somewhere on the
element instead of at its centre; buttons and keys stay down for a moment; typing has an
uneven rhythm; and pages are scrolled with the wheel, a few notches at a time.

The plain functions only plan (points and pauses), so they can be checked without a
browser. The async ones carry a plan out with `send(method, params)`, a protocol call to
the page as a whole, and keep `InputState` up to date.
"""

import asyncio
import math
import random

NOTCH = 100  # Pixels one notch of the wheel scrolls: its deltaY in Chrome on Windows.
PRESSED = 0.5  # The pressure a mouse reports while a button is down; 0 when none is.
BUTTONS = {"left": 1, "right": 2, "middle": 4}  # As in MouseEvent.buttons.
_FRAME = 1 / 60  # Chrome hands mouse moves to a page once per frame.
# No step is shorter: asyncio on Windows with Python 3.12 and older counts a timer that
# is due within its clock's 15.6 ms as due now, and a shorter pause would be none.
_SHORTEST = 0.016
_WORD_ENDS = frozenset(" .,;:!?\n")


class InputState:
    """Where the mouse is and what is held down, for one page and all of its frames."""

    def __init__(self, rng: random.Random | None = None):
        self.position: tuple[int, int] | None = None  # None until the mouse first moves.
        self.buttons = 0  # Mouse buttons down: left 1, right 2, middle 4.
        self.modifiers = 0  # Modifier keys down: Alt 1, Control 2, Meta 4, Shift 8.
        self.keys: set[str] = set()  # Keys held with key_down(), by name.
        self.random = rng or random.Random()

    def mouse(self, kind: str, x: int, y: int, **extra) -> dict:
        """Parameters of Input.dispatchMouseEvent for an event in this state."""
        params = {
            "type": kind,
            "x": x,
            "y": y,
            "modifiers": self.modifiers,
            "buttons": self.buttons,
        }
        if kind == "mouseMoved":  # A move with a button down is a drag.
            params["button"] = next(
                (name for name, bit in BUTTONS.items() if self.buttons & bit), "none"
            )
        if self.buttons:
            params["force"] = PRESSED  # Otherwise Chrome reports 0, which no mouse does.
        return params | extra


# Planning.


def travel_time(distance: float, width: float, rng: random.Random) -> float:
    """Seconds a hand takes to bring the mouse `distance` pixels onto something `width`
    pixels wide: longer for far and for small targets (Fitts's law)."""
    difficulty = math.log2(distance / max(width, 8.0) + 1)
    return min(max((0.09 + 0.11 * difficulty) * rng.uniform(0.85, 1.2), 0.08), 1.4)


def _within(point: tuple[int, int], bounds) -> tuple[int, int]:
    """The point, moved inside a window of `bounds` (width, height) if it is outside."""
    if bounds is None:
        return point
    return (
        min(max(point[0], 0), int(bounds[0]) - 1),
        min(max(point[1], 0), int(bounds[1]) - 1),
    )


def _segment(start, end, width, rng, wait=0.0, bounds=None) -> list[tuple[int, int, float]]:
    (x0, y0), (x1, y1) = start, end
    dx, dy = x1 - x0, y1 - y0
    distance = math.hypot(dx, dy)
    if not distance:
        return []
    duration = travel_time(distance, width, rng)
    steps = max(2, round(duration / _FRAME))
    # Control points a third and two thirds of the way, pushed to one side: a hand turning
    # at the wrist draws an arc, not a line.
    nx, ny = -dy / distance, dx / distance
    bend = distance * rng.uniform(0.04, 0.2) * rng.choice((-1, 1))

    def control(low: float, high: float) -> tuple[float, float]:
        along, side = rng.uniform(low, high), bend * rng.uniform(0.5, 1.2)
        return x0 + dx * along + nx * side, y0 + dy * along + ny * side

    (ax, ay), (bx, by) = control(0.2, 0.4), control(0.6, 0.8)
    points: list[tuple[int, int, float]] = []
    last = (round(x0), round(y0))
    pause = wait
    for step in range(1, steps + 1):
        t = step / steps
        s = t * t * t * (10 - 15 * t + 6 * t * t)  # Minimum jerk: slow, quick, slow.
        u = 1 - s
        pause += max(duration / steps * rng.uniform(0.8, 1.2), _SHORTEST)
        if step == steps:
            point = (round(x1), round(y1))
        else:
            x = u**3 * x0 + 3 * u * u * s * ax + 3 * u * s * s * bx + s**3 * x1
            y = u**3 * y0 + 3 * u * u * s * ay + 3 * u * s * s * by + s**3 * y1
            point = (round(x + rng.gauss(0, 0.5)), round(y + rng.gauss(0, 0.5)))  # Tremor.
            point = _within(point, bounds)  # A mouse outside the window sends the page nothing.
        if point != last:  # A mouse reports nothing while it stands still.
            points.append((*point, pause))
            last, pause = point, 0.0
    return points


def path(start, end, width: float, rng: random.Random, bounds=None) -> list[tuple[int, int, float]]:
    """The points the mouse passes from `start` to `end`, each with the seconds before it.

    About one point per frame, in whole pixels, ending exactly on `end`. Long moves now
    and then go a little past the target and come back. `width` is the target's size;
    `bounds`, the window's (width, height), keeps every point inside it.
    """
    (x0, y0), (x1, y1) = start, end
    if (round(x0), round(y0)) == (round(x1), round(y1)):
        return []
    distance = math.hypot(x1 - x0, y1 - y0)
    if distance > 250 and rng.random() < 0.25:
        reach = distance * rng.uniform(0.03, 0.08)
        angle = math.atan2(y1 - y0, x1 - x0) + rng.uniform(-0.3, 0.3)
        past = (round(x1 + reach * math.cos(angle)), round(y1 + reach * math.sin(angle)))
        past = _within(past, bounds)
        if past != (round(x1), round(y1)):
            back = _segment(past, end, width, rng, wait=rng.uniform(0.04, 0.12), bounds=bounds)
            return _segment(start, past, width * 2, rng, bounds=bounds) + back
    return _segment(start, end, width, rng, bounds=bounds)


def spot(quad, rng: random.Random) -> tuple[int, int]:
    """Where a click on an element lands, given the four corners of its box (top-left,
    top-right, bottom-right, bottom-left): near the middle, never on the edge."""

    def share() -> float:
        return min(max(rng.gauss(0.5, 0.17), 0.15), 0.85)

    u, v = share(), share()
    (ax, ay), (bx, by), (cx, cy), (dx, dy) = zip(quad[0::2], quad[1::2], strict=True)
    x = (1 - u) * (1 - v) * ax + u * (1 - v) * bx + u * v * cx + (1 - u) * v * dx
    y = (1 - u) * (1 - v) * ay + u * (1 - v) * by + u * v * cy + (1 - u) * v * dy
    return round(x), round(y)


def entry(viewport, toward, rng: random.Random) -> tuple[int, int]:
    """Where the mouse is first seen on a page: inside the window, a fair way from where it
    is going."""
    width, height = viewport
    for _ in range(20):
        angle, reach = rng.uniform(0, 2 * math.pi), rng.uniform(150, 450)
        x, y = toward[0] + reach * math.cos(angle), toward[1] + reach * math.sin(angle)
        if 1 <= x < width - 1 and 1 <= y < height - 1:
            return round(x), round(y)
    return round(width * rng.uniform(0.2, 0.8)), round(height * rng.uniform(0.2, 0.8))


def key_hold(rng: random.Random) -> float:
    """Seconds a key stays down when it is typed."""
    return min(max(rng.lognormvariate(math.log(0.08), 0.28), 0.03), 0.2)


def key_gap(rng: random.Random, average: float | None = None, after: str = "") -> float:
    """Seconds between letting a key go and pressing the next one, `average` on average
    (0.12 s by default). Longer after a word, and now and then a moment's thought."""
    gap = rng.lognormvariate(math.log(average or 0.12), 0.35)
    if after in _WORD_ENDS:
        gap *= rng.uniform(1.2, 1.8)
    if rng.random() < 0.03:
        gap += rng.uniform(0.25, 0.7)
    return min(gap, 2.0)


def wheel_steps(distance: float, rng: random.Random) -> list[tuple[int, float]]:
    """Notches that scroll about `distance` pixels (negative: up), each with the seconds
    before it: flicks of one to four notches with short rests between them."""
    if not distance:
        return []
    notches = max(1, int(abs(distance) / NOTCH + 0.5))
    delta = NOTCH if distance > 0 else -NOTCH
    steps: list[tuple[int, float]] = []
    flick = 0  # Notches left in the current flick of the finger.
    for index in range(notches):
        if index == 0:
            pause = 0.0
        elif flick:
            pause = rng.uniform(0.03, 0.09)
        else:
            pause = rng.uniform(0.18, 0.5)
        if not flick:
            flick = rng.randint(1, 4)
        flick -= 1
        steps.append((delta, pause))
    return steps


def visit_plan(size, rng: random.Random) -> list[tuple]:
    """What a person does on a page that has just opened, before anything is read: looks
    around with the mouse and turns the wheel a little. Steps are ("move", x, y),
    ("wheel", pixels) and ("pause", seconds); nothing is clicked and nothing is typed."""
    width, height = size
    looks = rng.randint(2, 3)
    steps: list[tuple] = []
    scrolled = False
    for look in range(looks):
        x = round(width * rng.uniform(0.15, 0.85))
        y = round(height * rng.uniform(0.15, 0.85))
        steps += [("move", x, y), ("pause", rng.uniform(0.12, 0.4))]
        if (look == looks - 1 and not scrolled) or rng.random() < 0.35:
            steps += [("wheel", NOTCH * rng.randint(1, 3)), ("pause", rng.uniform(0.15, 0.35))]
            scrolled = True
    return steps


# Carrying it out.


async def _at(when: float) -> None:
    delay = when - asyncio.get_running_loop().time()
    if delay > 0:
        await asyncio.sleep(delay)


async def jump(send, state: InputState, x: int, y: int) -> None:
    """Put the mouse on (x, y) at once."""
    await send("Input.dispatchMouseEvent", state.mouse("mouseMoved", x, y))
    state.position = (x, y)


async def glide(
    send, state: InputState, x: int, y: int, width: float, viewport=None, until=None
) -> None:
    """Move the mouse to (x, y) along a hand's path. `viewport`, the window's (width,
    height), keeps the path inside it, and is needed while the mouse has not been on the
    page yet: it then comes from somewhere inside. `until`, a time of the event loop's
    clock, cuts the move short."""
    if state.position is None:
        state.position = entry(viewport, (x, y), state.random)
        await send("Input.dispatchMouseEvent", state.mouse("mouseMoved", *state.position))
    loop = asyncio.get_running_loop()
    when = loop.time()
    for px, py, pause in path(state.position, (x, y), width, state.random, viewport):
        # From the later of plan and now: a move behind time keeps its pause rather than
        # going out at once with the others, a burst no hand makes.
        when = max(when, loop.time()) + pause
        if until is not None and when > until:
            return
        await _at(when)
        await send("Input.dispatchMouseEvent", state.mouse("mouseMoved", px, py))
        state.position = (px, py)


async def press(send, state: InputState, button: str, count: int = 1) -> None:
    state.buttons |= BUTTONS[button]
    x, y = state.position
    params = state.mouse("mousePressed", x, y, button=button, clickCount=count)
    await send("Input.dispatchMouseEvent", params)


async def release(send, state: InputState, button: str, count: int = 1) -> None:
    state.buttons &= ~BUTTONS[button]
    x, y = state.position
    params = state.mouse("mouseReleased", x, y, button=button, clickCount=count)
    await send("Input.dispatchMouseEvent", params)


async def turn_wheel(
    send, state: InputState, distance: float, *, sideways: bool = False, until=None
) -> None:
    """Scroll about `distance` pixels with the wheel where the mouse is."""
    x, y = state.position
    loop = asyncio.get_running_loop()
    when = loop.time()
    for delta, pause in wheel_steps(distance, state.random):
        when = max(when, loop.time()) + pause
        if until is not None and when > until:
            return
        await _at(when)
        deltas = {"deltaX": delta, "deltaY": 0} if sideways else {"deltaX": 0, "deltaY": delta}
        await send("Input.dispatchMouseEvent", state.mouse("mouseWheel", x, y, **deltas))


async def visit(send, state: InputState, viewport, until: float) -> None:
    """Look around a page as `visit_plan` says, stopping at `until` (event loop time)."""
    loop = asyncio.get_running_loop()
    for step in visit_plan(viewport, state.random):
        left = until - loop.time()
        if left <= 0:
            return
        if step[0] == "move":
            await glide(send, state, step[1], step[2], 100, viewport, until)
        elif step[0] == "wheel":
            await turn_wheel(send, state, step[1], until=until)
        else:
            await asyncio.sleep(min(step[1], left))
