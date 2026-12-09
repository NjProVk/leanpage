"""How public bot-detection pages see leanpage: a scorecard in Markdown.

    python benchmarks/detection.py --output detection

Loads a few public test pages, each with three setups: leanpage's defaults, privacy=True
(a generated, consistent device profile) and humanize=True (the mouse and wheel look around
the page first). Writes `<output>/results.md` with what each page concluded, and next to it
each page's screenshot and visible text, to check a result by eye.

These are third-party sites that change without notice. A verdict this script cannot read
is reported as such; the screenshot then says what the page showed. It runs on GitHub's
runners (Actions, "Detection"), whose addresses are data-center ones: sites may judge the
address as much as the browser.
"""

import argparse
import asyncio
import json
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from leanpage import AsyncSession, __version__  # noqa: E402

# (session options, request options) per setup.
SETUPS = {
    "default": ({}, {}),
    "privacy=True": ({"privacy": True}, {}),
    "humanize=True": ({}, {"humanize": True}),
}

# Each script waits until the page has reached its verdict (or 25 s passed) and returns
# what it found as plain values. `wait` polls a condition in the page.
_WAIT = """const wait = async (ready) => {
  for (let i = 0; i < 100 && !ready(); i++) await new Promise(r => setTimeout(r, 250));
};
const text = () => document.body ? document.body.innerText : '';"""

SANNYSOFT = f"""(async () => {{ {_WAIT}
  const results = () => [...document.querySelectorAll('td')]
    .filter(cell => /\\b(passed|failed|warn)\\b/.test(cell.className));
  await wait(() => results().length > 10);
  const name = cell => ((cell.parentElement && cell.parentElement.cells[0]) || cell)
    .textContent.trim().replace(/\\s+/g, ' ');
  const kind = k => results().filter(cell => cell.classList.contains(k));
  return {{passed: kind('passed').length, warn: kind('warn').map(name),
          failed: kind('failed').map(name)}};
}})()"""

CREEPJS = f"""(async () => {{ {_WAIT}
  const pattern = /(like headless|headless|stealth)\\s*:?\\s*(\\d+)\\s*%/gi;
  await wait(() => /stealth\\s*:?\\s*\\d+\\s*%/i.test(text()));
  const scores = {{}};
  for (const [, name, value] of text().matchAll(pattern)) {{
    if (!(name.toLowerCase() in scores)) scores[name.toLowerCase()] = Number(value);
  }}
  return {{scores}};
}})()"""

BROWSERSCAN = f"""(async () => {{ {_WAIT}
  const checks = ['Webdriver', 'User-Agent', 'CDP', 'Navigator'];
  const section = () => {{
    const at = text().indexOf('Test Results');
    return at < 0 ? '' : text().slice(at, at + 400);
  }};
  await wait(() => /Normal|Robot|Abnormal|Bot/i.test(section().slice(12)));
  const found = {{}};
  for (const check of checks) {{
    const match = section().match(new RegExp(check + '\\\\s*:?\\\\s*([A-Za-z]+)'));
    if (match) found[check] = match[1];
  }}
  return {{checks: found, section: section()}};
}})()"""

REBROWSER = f"""(async () => {{ {_WAIT}
  const rows = () => [...document.querySelectorAll('table tr')].slice(1)
    .map(row => [...row.cells].map(cell => cell.textContent.trim().replace(/\\s+/g, ' ')))
    .filter(cells => cells.length && cells[0]);
  await new Promise(r => setTimeout(r, 3000));  // Its tests run on their own timers.
  await wait(() => rows().length > 0);
  return {{rows: rows()}};
}})()"""


def _sannysoft(found: dict) -> str:
    failed = found.get("failed") or []
    summary = f"{found.get('passed', 0)} passed, {len(found.get('warn') or [])} warned, "
    summary += f"{len(failed)} failed"
    return summary + (": " + ", ".join(failed[:6]) if failed else "")


def _creepjs(found: dict) -> str:
    scores = found.get("scores") or {}
    if not scores:
        raise ValueError("no scores on the page")
    return ", ".join(f"{name} {value}%" for name, value in scores.items())


def _browserscan(found: dict) -> str:
    checks = found.get("checks") or {}
    if not checks:
        raise ValueError("no results on the page")
    return ", ".join(f"{name}: {value}" for name, value in checks.items())


_RED, _GREEN = "\U0001f534", "\U0001f7e2"  # The circles its table marks results with.


def _rebrowser(found: dict) -> str:
    rows = found.get("rows") or []
    if not rows:
        raise ValueError("no results on the page")
    red = [cells[0] for cells in rows if any(_RED in cell for cell in cells)]
    green = [cells[0] for cells in rows if any(_GREEN in cell for cell in cells)]
    summary = f"{len(green)} passed, {len(red)} failed of {len(rows)}"
    return summary + (": " + ", ".join(red[:6]) if red else "")


@dataclass
class Page:
    name: str
    url: str
    script: str
    summary: object  # The page's findings -> one line for the table.


PAGES = [
    Page("bot.sannysoft.com", "https://bot.sannysoft.com/", SANNYSOFT, _sannysoft),
    Page("CreepJS", "https://abrahamjuliot.github.io/creepjs/", CREEPJS, _creepjs),
    Page(
        "BrowserScan bot detection",
        "https://www.browserscan.net/bot-detection",
        BROWSERSCAN,
        _browserscan,
    ),
    Page("rebrowser bot detector", "https://bot-detector.rebrowser.net/", REBROWSER, _rebrowser),
]


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


async def visit(session, page: Page, request: dict, output: Path, setup: str) -> str:
    """One page in one setup: the summary for the table; files for a look by eye."""
    began = time.perf_counter()
    try:
        response = await session.get(
            page.url,
            mode="full",
            wait_until="networkidle",
            evaluate=page.script,
            screenshot="full",
            timeout=60,
            **request,
        )
    except Exception as error:
        return f"failed to load: {type(error).__name__}: {error}"[:160]
    stem = output / f"{_slug(page.name)}--{_slug(setup)}"
    if response.screenshot:
        stem.with_suffix(".png").write_bytes(response.screenshot)
    found = response.result if isinstance(response.result, dict) else {}
    stem.with_suffix(".json").write_text(json.dumps(found, indent=2, ensure_ascii=False))
    seconds = time.perf_counter() - began
    if response.status_code >= 400:
        return f"HTTP {response.status_code}"
    try:
        return f"{page.summary(found)} ({seconds:.0f} s)"
    except Exception as error:
        return f"could not read the verdict ({error}); see the screenshot"


async def main(output: Path, only: list[str] | None) -> str:
    output.mkdir(parents=True, exist_ok=True)
    pages = [p for p in PAGES if not only or any(w.lower() in p.name.lower() for w in only)]
    results: dict[str, dict[str, str]] = {page.name: {} for page in pages}
    for setup, (session_options, request) in SETUPS.items():
        print(f"{setup} ...", file=sys.stderr)
        async with AsyncSession(**session_options) as session:
            for page in pages:
                results[page.name][setup] = await visit(session, page, request, output, setup)
                print(f"  {page.name}: {results[page.name][setup]}", file=sys.stderr)
    return table(results, pages)


def table(results: dict, pages: list[Page]) -> str:
    header = ["page", *SETUPS]
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    for page in pages:
        cells = [f"[{page.name}]({page.url})"]
        cells += [results[page.name].get(setup, "").replace("|", "/") for setup in SETUPS]
        lines.append("| " + " | ".join(cells) + " |")
    note = (
        f"leanpage {__version__}, full mode, waiting for network idle. Screenshots and the "
        "values each page reported are next to this file."
    )
    return "\n".join(lines) + "\n\n" + note + "\n"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--output", type=Path, default=Path("detection"))
    parser.add_argument("--only", action="append", help="pages whose name contains this")
    args = parser.parse_args()
    text = asyncio.run(main(args.output, args.only))
    print(text)
    (args.output / "results.md").write_text(text, encoding="utf-8")
