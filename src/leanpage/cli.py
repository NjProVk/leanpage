"""Command line: `leanpage get URL`, `leanpage doctor`, `leanpage sweep`, and more."""

import argparse
import asyncio
import json
import os
import platform
import re
import shutil
import sys
import tempfile
from pathlib import Path
from urllib.parse import unquote, unquote_plus, urlsplit

from . import __version__
from .install import missing_libraries, outdated

EXIT_OK, EXIT_BAD_ANSWER, EXIT_FAILED, EXIT_INTERRUPTED = 0, 1, 2, 130
MODES = ("fast", "full", "raw", "status", "auto", "http")  # As in session.py, unimported.


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="leanpage",
        description="Load web pages through a real Chromium. Run `leanpage doctor` first.",
    )
    parser.add_argument("--version", action="version", version=f"leanpage {__version__}")
    commands = parser.add_subparsers(dest="command", required=True, metavar="command")

    get = commands.add_parser("get", help="load a page and print its rendered HTML")
    get.add_argument("url")
    get.add_argument("--proxy", default=os.environ.get("LEANPAGE_PROXY"),
                     help="one proxy; default: $LEANPAGE_PROXY (keeps passwords out of ps)")  # fmt: skip
    get.add_argument("--proxy-file", type=Path, help="a file with one proxy per line to rotate")
    get.add_argument("-H", "--header", action="append", default=[], metavar="NAME:VALUE")
    get.add_argument("-b", "--cookie", action="append", default=[], metavar="NAME=VALUE",
                     help="a cookie for this address; repeatable")  # fmt: skip
    get.add_argument("--timeout", type=float, default=30.0, help="seconds per attempt (30)")
    get.add_argument("--mode", default="fast", choices=MODES,
                     help="fast page (default), full page, the raw bytes without rendering, "
                          "only the status code, auto: raw unless a script must build it, or "
                          "http: Chrome's request without Chrome (needs leanpage[http])")  # fmt: skip
    get.add_argument("--wait-until", default=None,
                     choices=("commit", "domcontentloaded", "load", "networkidle", "settled"))  # fmt: skip
    get.add_argument("--wait-for", metavar="CSS", help="wait until this selector appears")
    get.add_argument("--stop-when", metavar="CSS",
                     help="read the page as soon as this selector matches; stop the rest")  # fmt: skip
    get.add_argument("--humanize", action="store_true",
                     help="look around the page with the mouse and wheel, as a person does, "
                          "before reading it")  # fmt: skip
    get.add_argument("--retry", "--retries", dest="retry", type=int, default=0,
                     help="extra attempts on failure (0)")  # fmt: skip
    get.add_argument("--insecure", action="store_true", help="accept invalid TLS certificates")
    get.add_argument("--no-redirects", action="store_true",
                     help="return a redirect as it is instead of following it")  # fmt: skip
    get.add_argument("--all-resources", action="store_true", help="also load images and fonts")
    get.add_argument("--viewport", metavar="WxH", help="page size in CSS pixels, e.g. 1280x800")
    get.add_argument("-o", "--output", type=Path, help="write the HTML here instead of stdout")
    get.add_argument("--screenshot", type=Path, metavar="PNG")
    get.add_argument("--full-page", action="store_true", help="screenshot the whole page")
    get.add_argument("--pdf", type=Path, metavar="PDF")
    get.add_argument("--eval", dest="evaluate", metavar="JS",
                     help="run JavaScript in the page; print its JSON result instead of HTML")  # fmt: skip
    get.add_argument("--selector", metavar="CSS",
                     help='print the text of matching elements as JSON (needs "leanpage[parse]")')  # fmt: skip
    get.add_argument("--extract", metavar="SPEC",
                     help="an extraction spec, as JSON or a .json file; print what it found")  # fmt: skip
    get.add_argument("--capture", action="append", metavar="PATTERN",
                     help="print the page's own responses whose URL matches (* wildcards) as "
                          "JSON instead of the HTML; repeatable")  # fmt: skip
    get.add_argument("--markdown", action="store_true",
                     help="print the page's main content as Markdown instead of the HTML "
                          "(a PDF: its text, with leanpage[pdf])")  # fmt: skip

    fetch = commands.add_parser("fetch", help="load many addresses, one JSON line per result")
    fetch.add_argument("source", help="a file with one address per line, or - for stdin")
    _many_options(fetch)

    crawl = commands.add_parser("crawl", help="follow a site's links, one JSON line per page")
    crawl.add_argument("url", help="the address to start from")
    crawl.add_argument("--max-pages", type=int, default=1000, help="stop after this many (1000)")
    crawl.add_argument("--max-depth", type=int, default=None, help="links away from the start")
    crawl.add_argument("--scope", default="host", choices=("host", "domain", "all"),
                       help="host (default): the start's host; domain: its subdomains too")  # fmt: skip
    crawl.add_argument("--allow", action="append", metavar="PATTERN",
                       help="follow only addresses matching this (* wildcards); repeatable")  # fmt: skip
    crawl.add_argument("--deny", action="append", metavar="PATTERN",
                       help="never follow addresses matching this; repeatable")  # fmt: skip
    crawl.add_argument("--robots", action="store_true", help="keep to the site's robots.txt")
    crawl.add_argument("--sitemaps", action="store_true",
                       help="also start from the pages the site's sitemaps list")  # fmt: skip
    crawl.add_argument("--checkpoint", type=Path, metavar="FILE",
                       help="keep the queue in FILE; run again with it to go on after a stop "
                            "(the output file is then appended to)")  # fmt: skip
    _many_options(crawl)

    sitemap = commands.add_parser(
        "sitemap", help="list a site's addresses from its sitemaps and links, without rendering"
    )
    sitemap.add_argument("url", help="the site's start address")
    sitemap.add_argument("--limit", type=int, default=10_000, help="at most this many (10000)")
    sitemap.add_argument("--scope", default="host", choices=("host", "domain", "all"))
    sitemap.add_argument("--allow", action="append", metavar="PATTERN",
                         help="list only addresses matching this (* wildcards); repeatable")  # fmt: skip
    sitemap.add_argument("--deny", action="append", metavar="PATTERN",
                         help="leave out addresses matching this; repeatable")  # fmt: skip
    sitemap.add_argument("--no-links", action="store_true",
                         help="only what the sitemaps list, not the start page's links")  # fmt: skip
    sitemap.add_argument("-o", "--output", type=Path, help="write the addresses here")
    sitemap.add_argument("--proxy", default=os.environ.get("LEANPAGE_PROXY"))
    sitemap.add_argument("--proxy-file", type=Path, help="a file with one proxy per line")
    sitemap.add_argument("-H", "--header", action="append", default=[], metavar="NAME:VALUE")
    sitemap.add_argument("--timeout", type=float, default=30.0, help="seconds per file (30)")
    sitemap.add_argument("--insecure", action="store_true")

    watch = commands.add_parser("watch", help="tell which pages changed since the last run")
    watch.add_argument("source", help="a file with one address per line, or - for stdin")
    watch.add_argument("--state", type=Path,
                       help="the JSON file that remembers the pages (default: SOURCE.watch.json)")  # fmt: skip
    watch.add_argument("--mode", default="raw", choices=MODES,
                       help="raw (default) and http send conditional requests; rendered "
                            "modes compare the content only")  # fmt: skip
    watch.add_argument("--content", default="markdown", choices=("markdown", "text"),
                       help="compare the main content as Markdown (default) or the whole body")  # fmt: skip
    watch.add_argument("--all", action="store_true", help="also list unchanged pages")
    watch.add_argument("--json", action="store_true", help="one JSON line per page")
    watch.add_argument("--no-diff", action="store_true", help="do not print what changed")
    watch.add_argument("-c", "--concurrency", type=int, default=4, help="pages at a time (4)")
    watch.add_argument("--proxy", default=os.environ.get("LEANPAGE_PROXY"))
    watch.add_argument("--proxy-file", type=Path, help="a file with one proxy per line")
    watch.add_argument("-H", "--header", action="append", default=[], metavar="NAME:VALUE")
    watch.add_argument("--timeout", type=float, default=30.0, help="seconds per attempt (30)")
    watch.add_argument("--retry", "--retries", dest="retry", type=int, default=0)
    watch.add_argument("--insecure", action="store_true")

    mcp = commands.add_parser("mcp", help="serve tools to language models over MCP, on stdio")
    mcp.add_argument("--allow-private", action="store_true",
                     help="also load private, loopback and link-local addresses")  # fmt: skip
    mcp.add_argument("--proxy", default=os.environ.get("LEANPAGE_PROXY"))
    mcp.add_argument("--proxy-file", type=Path, help="a file with one proxy per line to rotate")
    mcp.add_argument("-H", "--header", action="append", default=[], metavar="NAME:VALUE")
    mcp.add_argument("--timeout", type=float, default=30.0, help="seconds per page (30)")
    mcp.add_argument("--insecure", action="store_true", help="accept invalid TLS certificates")

    serve = commands.add_parser(
        "serve", help="answer an HTTP API: /fetch, /batch, /metrics, and Firecrawl's /v2"
    )
    serve.add_argument("--host", default="127.0.0.1", help="address to listen on (127.0.0.1)")
    serve.add_argument("--port", type=int, default=8000)
    serve.add_argument("--token", default=os.environ.get("LEANPAGE_TOKEN"),
                       help="require 'Authorization: Bearer TOKEN'; default: $LEANPAGE_TOKEN")  # fmt: skip
    serve.add_argument("--proxy", default=os.environ.get("LEANPAGE_PROXY"))
    serve.add_argument("--proxy-file", type=Path, help="a file with one proxy per line to rotate")
    serve.add_argument("--mode", default="fast", choices=MODES, help="default mode of requests")
    serve.add_argument("--timeout", type=float, default=30.0, help="seconds per attempt (30)")
    serve.add_argument("--retry", "--retries", dest="retry", type=int, default=0)
    serve.add_argument("-H", "--header", action="append", default=[], metavar="NAME:VALUE")
    serve.add_argument("--insecure", action="store_true")
    serve.add_argument("--privacy", action="store_true", help="a generated privacy profile")
    serve.add_argument("--timezone", help='timezone pages report, or "auto" per proxy')
    serve.add_argument("--max-pages", type=int, help="tabs loading at the same time")
    serve.add_argument("--session-idle", type=float, default=600.0,
                       help="seconds a named session is kept unused (600)")  # fmt: skip
    serve.add_argument("--max-sessions", type=int, default=100)
    serve.add_argument("--warm", action="store_true", help="start Chromium before the first call")

    api = commands.add_parser("api", help="list the JSON APIs a page fetches its data from")
    api.add_argument("url")
    api.add_argument("--wait-for", metavar="CSS", help="wait until this selector appears")
    api.add_argument("--timeout", type=float, default=30.0)
    api.add_argument("--proxy", default=os.environ.get("LEANPAGE_PROXY"))
    api.add_argument("--json", action="store_true", help="print the responses as JSON")

    install = commands.add_parser("install", help="download a current Chrome for leanpage")
    install.add_argument("version", nargs="?", default="stable",
                         help='"stable" (default), "beta", a major version or an exact one')  # fmt: skip
    install.add_argument("--force", action="store_true", help="download again even if present")
    install.add_argument("--with-deps", action="store_true",
                         help="Linux: also install the system libraries Chrome needs (root)")  # fmt: skip
    install.add_argument("--list", action="store_true", help="only list what is installed")
    install.add_argument("--shell", action="store_true",
                         help="install chrome-headless-shell instead: smaller and lighter, "
                              "headless only, and its fingerprint differs from "
                              "Chrome's, so sites can tell it apart")  # fmt: skip

    doctor = commands.add_parser("doctor", help="check that this machine can render pages")
    doctor.add_argument("--no-launch", action="store_true", help="do not start Chromium")

    sweep = commands.add_parser("sweep", help="remove profiles left by processes that were killed")
    sweep.add_argument("--temp-dir", type=Path, help="default: the configured temporary directory")

    for name, text in (
        ("http", "plain HTTP request without a browser (needs leanpage[full])"),
        ("render", "interactive browser API: privacy profile, Turnstile (needs leanpage[full])"),
    ):
        command = commands.add_parser(name, help=text)
        command.add_argument("url")
        command.add_argument("--proxy", default=os.environ.get("LEANPAGE_PROXY"))
        command.add_argument("--privacy", action="store_true")
        command.add_argument("--extended-privacy", action="store_true")
        command.add_argument("--seed", default=None)
        command.add_argument("--timeout", type=float, default=30)
        command.add_argument("--selector", help="print matching element text as JSON")
        command.add_argument("--output", type=Path)
        command.add_argument("--temp-dir", type=Path)
        command.add_argument("--keep-data", action="store_true", help="keep the browser profile")
        if name == "render":
            command.add_argument("--headed", action="store_true")
            command.add_argument("--wait-for")
            command.add_argument("--screenshot", type=Path)
            command.add_argument("--all-resources", action="store_true")
            command.add_argument("--auto-turnstile", action="store_true")
            command.add_argument("--turnstile-timeout", type=float, default=30)

    fingerprint = commands.add_parser("fingerprint", help="print a reproducible privacy profile")
    fingerprint.add_argument("--seed", default=None)
    fingerprint.add_argument("--protection", choices=("standard", "extended"), default="standard")
    return parser


def _get(args) -> int:
    from .proxypool import ProxyPool
    from .session import Session

    headers = {}
    for item in args.header:
        name, separator, value = item.partition(":")
        if not separator or not name.strip():
            raise ValueError(f"--header must look like 'Name: value', got {item!r}")
        headers[name.strip()] = value.strip()
    options: dict = {
        "headers": headers,
        "timeout": args.timeout,
        "mode": args.mode,
        "wait_until": args.wait_until,
        "retry": args.retry,
        "verify": not args.insecure,
    }
    if args.proxy_file:
        options["proxy"] = ProxyPool.from_file(args.proxy_file)
    elif args.proxy:
        options["proxy"] = args.proxy
    if args.all_resources:
        options["block_resources"] = ()
    if args.viewport:
        width, _, height = args.viewport.lower().partition("x")
        options["viewport"] = (int(width), int(height))
    request: dict = {"wait_for": args.wait_for, "evaluate": args.evaluate, "pdf": bool(args.pdf)}
    if args.stop_when:
        request["stop_when"] = args.stop_when
    if args.humanize:
        request["humanize"] = True
    if args.capture:
        request["capture"] = args.capture
    if args.extract:
        request["extract"] = _spec(args.extract)
    if args.no_redirects:
        request["allow_redirects"] = False
    if args.cookie:
        cookies = {}
        for item in args.cookie:
            name, separator, value = item.partition("=")
            if not separator or not name.strip():
                raise ValueError(f"--cookie must look like 'name=value', got {item!r}")
            cookies[name.strip()] = value.strip()
        request["cookies"] = cookies
    if args.screenshot:
        request["screenshot"] = "full" if args.full_page else True

    with Session(**options) as session:
        response = session.get(args.url, **request)
    if args.screenshot:
        args.screenshot.write_bytes(response.screenshot or b"")
    if args.pdf:
        args.pdf.write_bytes(response.pdf or b"")
    if args.mode == "status":
        content = str(response.status_code)  # There is no body: the code is the result.
    elif args.extract:
        content = json.dumps(response.data, ensure_ascii=False, indent=2)
    elif args.capture:
        content = json.dumps(response.captured, ensure_ascii=False, indent=2)
    elif args.evaluate is not None:
        content = json.dumps(response.result, ensure_ascii=False, indent=2)
    elif args.selector:
        found = [node.text() for node in response.css(args.selector)]
        content = json.dumps(found, ensure_ascii=False, indent=2)
    elif args.markdown:
        content = response.markdown()
    else:
        content = response.text
    if args.output:
        args.output.write_text(content, encoding="utf-8")
    else:
        print(content)
    notes = [f"HTTP {response.status_code}", f"{response.elapsed:.2f}s"]
    if response.attempts > 1:
        notes.append(f"{response.attempts} attempts")
    if response.proxy:
        notes.append(f"via {response.proxy}")
    if not response.complete:
        notes.append("page still loading at timeout")
    print("leanpage: " + "; ".join(notes), file=sys.stderr)
    return EXIT_OK if response.ok and response.complete else EXIT_BAD_ANSWER


def _spec(given: str):
    """An extraction spec from the command line: JSON, or the path of a JSON file."""
    text = given
    if not given.lstrip().startswith("{") and Path(given).is_file():
        text = Path(given).read_text(encoding="utf-8")
    try:
        return json.loads(text)
    except ValueError as exc:
        raise ValueError(f"--extract must be JSON or a JSON file: {exc}") from None


def _headers(items: list[str]) -> dict:
    headers = {}
    for item in items:
        name, separator, value = item.partition(":")
        if not separator or not name.strip():
            raise ValueError(f"--header must look like 'Name: value', got {item!r}")
        headers[name.strip()] = value.strip()
    return headers


def _fetch(args) -> int:
    lines = sys.stdin if args.source == "-" else Path(args.source).open(encoding="utf-8")
    with lines:
        urls = [line.strip() for line in lines if line.strip() and not line.startswith("#")]
    return _write_lines(
        args,
        lambda session, request: session.stream(urls, concurrency=args.concurrency, **request),
        len(urls),
    )


def _crawl(args) -> int:
    def pages(session, request):
        return session.crawl(
            args.url,
            max_pages=args.max_pages,
            max_depth=args.max_depth,
            scope=args.scope,
            allow=args.allow,
            deny=args.deny,
            robots=args.robots,
            concurrency=args.concurrency,
            sitemaps=args.sitemaps,
            checkpoint=args.checkpoint,
            **request,
        )

    return _write_lines(args, pages, None)


def _sitemap(args) -> int:
    from .proxypool import ProxyPool
    from .session import Session

    options: dict = {"headers": _headers(args.header), "verify": not args.insecure}
    if args.proxy_file:
        options["proxy"] = ProxyPool.from_file(args.proxy_file)
    elif args.proxy:
        options["proxy"] = args.proxy
    with Session(**options) as session:
        found = session.site_urls(
            args.url,
            limit=args.limit,
            scope=args.scope,
            allow=args.allow,
            deny=args.deny,
            links=not args.no_links,
            timeout=args.timeout,
        )
    text = "".join(url + "\n" for url in found)
    if args.output:
        args.output.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    print(f"leanpage: {len(found)} addresses", file=sys.stderr)
    return EXIT_OK if found else EXIT_BAD_ANSWER


def _watch(args) -> int:
    from .proxypool import ProxyPool
    from .session import AsyncSession
    from .watch import ChangeWatch

    lines = sys.stdin if args.source == "-" else Path(args.source).open(encoding="utf-8")
    with lines:
        urls = [line.strip() for line in lines if line.strip() and not line.startswith("#")]
    state = args.state or Path(f"{args.source if args.source != '-' else 'stdin'}.watch.json")
    options: dict = {
        "headers": _headers(args.header),
        "timeout": args.timeout,
        "retry": args.retry,
        "verify": not args.insecure,
    }
    if args.proxy_file:
        options["proxy"] = ProxyPool.from_file(args.proxy_file)
    elif args.proxy:
        options["proxy"] = args.proxy
    watch = ChangeWatch(state, content=args.content)
    counts = {"new": 0, "changed": 0, "unchanged": 0, "failed": 0}

    def report(url: str, change, error: Exception | None) -> None:
        status = "failed" if error is not None else change.status
        counts[status] += 1
        if args.json:
            line: dict = {"url": url, "status": status}
            if error is not None:
                line["error"] = {"type": type(error).__name__, "message": str(error)}
            else:
                line |= {"http_status": change.response.status_code, "diff": change.diff}
            print(json.dumps(line, ensure_ascii=False), flush=True)
            return
        if status == "unchanged" and not args.all:
            return
        detail = f"  {type(error).__name__}: {error}" if error is not None else ""
        print(f"{status:9} {url}{detail}", flush=True)
        if change is not None and change.diff and not args.no_diff:
            print("\n".join("    " + line for line in change.diff.splitlines()), flush=True)

    async def run() -> None:
        gate = asyncio.Semaphore(max(1, args.concurrency))
        async with AsyncSession(**options) as session:

            async def one(url: str):
                async with gate:
                    try:
                        return url, await watch.acheck(session, url, mode=args.mode), None
                    except Exception as error:
                        return url, None, error

            for found in asyncio.as_completed([one(url) for url in urls]):
                report(*await found)

    try:
        asyncio.run(run())
    finally:
        watch.save()
    summary = ", ".join(f"{count} {name}" for name, count in counts.items() if count)
    print(f"leanpage: {summary or 'nothing to watch'}", file=sys.stderr)
    if counts["failed"]:
        return EXIT_FAILED
    return EXIT_BAD_ANSWER if counts["new"] or counts["changed"] else EXIT_OK


_RESERVED_NAMES = frozenset(
    {"con", "prn", "aux", "nul", *(f"{port}{n}" for port in ("com", "lpt") for n in range(1, 10))}
)
_PAGE_SUFFIX = re.compile(r"\.(?:html?|php|aspx?|jsp)$", re.IGNORECASE)
_UNSAFE_NAME = re.compile(r"[^\w.-]+")


class _MarkdownFiles:
    """A .md file per page in a folder, named after the page's address; no two pages get
    the same name. With `keep`, files already there are not overwritten either."""

    def __init__(self, folder: Path, start: str, keep: bool):
        folder.mkdir(parents=True, exist_ok=True)
        self.folder = folder
        self.host = urlsplit(start).hostname
        self.keep = keep
        self.used: set[str] = set()  # In lower case: some file systems ignore case.

    def path_for(self, url: str) -> Path:
        parts = urlsplit(url)
        path = _PAGE_SUFFIX.sub("", unquote(parts.path))
        segments = [part for part in path.split("/") if part not in ("", ".", "..")]
        stem = "_".join(segments) or "index"
        if parts.query:
            stem += "_" + unquote_plus(parts.query)
        if parts.hostname and parts.hostname != self.host:
            stem = f"{parts.hostname}_{stem}"
        stem = _UNSAFE_NAME.sub("_", stem).strip("._-")[:100].rstrip("._-") or "index"
        if stem.split(".", 1)[0].lower() in _RESERVED_NAMES:
            stem += "_"  # Windows keeps these names for devices.
        name, number = stem, 1
        while name.lower() in self.used or (self.keep and (self.folder / f"{name}.md").exists()):
            number += 1
            name = f"{stem}-{number}"
        self.used.add(name.lower())
        return self.folder / f"{name}.md"


def _write_lines(args, results, total: int | None) -> int:
    """Run `results(session, request options)` and write one JSON line per outcome."""
    from .proxypool import ProxyPool
    from .session import Session

    options: dict = {
        "headers": _headers(args.header),
        "timeout": args.timeout,
        "mode": args.mode,
        "retry": args.retry,
        "verify": not args.insecure,
    }
    if args.proxy_file:
        options["proxy"] = ProxyPool.from_file(args.proxy_file)
    elif args.proxy:
        options["proxy"] = args.proxy
    request: dict = {}
    if args.wait_for:
        request["wait_for"] = args.wait_for
    if args.stop_when:
        request["stop_when"] = args.stop_when
    if args.humanize:
        request["humanize"] = True
    if args.capture:
        request["capture"] = args.capture
    if args.extract:
        request["extract"] = _spec(args.extract)
    going_on = getattr(args, "checkpoint", None) is not None  # A crawl adds to its output.
    files = None  # crawl --markdown -o DIR: a Markdown file per page in DIR.
    if args.markdown and args.output and getattr(args, "url", None):
        files = _MarkdownFiles(args.output, args.url, keep=going_on)
        out = sys.stdout
    elif args.output:
        out = args.output.open("a" if going_on else "w", encoding="utf-8")
    else:
        out = sys.stdout
    failed = done = 0
    try:
        with Session(**options) as session:
            for url, outcome in results(session, request):
                done += 1
                line: dict = {"url": url}
                if not isinstance(outcome, Exception):
                    line |= {
                        "status": outcome.status_code,
                        "final_url": outcome.url,
                        "title": outcome.title,
                        "mode": outcome.mode,
                        "elapsed": round(outcome.elapsed, 3),
                        "transferred": outcome.transferred,
                        "complete": outcome.complete,
                    }
                    if args.extract:
                        line["data"] = outcome.data
                    if args.capture:
                        line["captured"] = outcome.captured
                    if args.text:
                        line["text"] = outcome.text
                    if args.markdown:
                        try:
                            text = outcome.markdown()
                        except Exception as error:  # A PDF without pypdfium2, a broken one.
                            outcome = error
                        else:
                            if files is None:
                                line["markdown"] = text
                            else:
                                path = files.path_for(url)
                                path.write_text(text, encoding="utf-8")
                                line["file"] = str(path)
                if isinstance(outcome, Exception):
                    failed += 1
                    line["error"] = {"type": type(outcome).__name__, "message": str(outcome)}
                out.write(json.dumps(line, ensure_ascii=False) + "\n")
                out.flush()
                if done % 25 == 0 or done == total:
                    of = f"/{total}" if total is not None else ""
                    print(f"leanpage: {done}{of} done, {failed} failed", file=sys.stderr)
    finally:
        if out is not sys.stdout:
            out.close()
    if total is None:
        print(f"leanpage: {done} pages, {failed} failed", file=sys.stderr)
    return EXIT_OK if not failed else EXIT_BAD_ANSWER


def _mcp(args) -> int:
    from .mcp import run
    from .proxypool import ProxyPool

    options: dict = {
        "headers": _headers(args.header),
        "timeout": args.timeout,
        "verify": not args.insecure,
    }
    if args.proxy_file:
        options["proxy"] = ProxyPool.from_file(args.proxy_file)
    elif args.proxy:
        options["proxy"] = args.proxy
    run(args.allow_private, **options)
    return EXIT_OK


def _serve(args) -> int:
    import logging

    from .proxypool import ProxyPool
    from .server import run

    logging.basicConfig(level=logging.INFO, format="leanpage: %(message)s")
    proxy = ProxyPool.from_file(args.proxy_file) if args.proxy_file else args.proxy
    options: dict = {
        "mode": args.mode,
        "timeout": args.timeout,
        "retry": args.retry,
        "headers": _headers(args.header),
        "verify": not args.insecure,
    }
    if args.privacy:
        options["privacy"] = True
    if args.timezone:
        options["timezone"] = args.timezone

    def ready(host, port) -> None:
        print(f"leanpage: serving on http://{host}:{port} (Ctrl+C stops)", file=sys.stderr)

    run(
        args.host,
        args.port,
        token=args.token,
        proxy=proxy,
        session_idle=args.session_idle,
        max_sessions=args.max_sessions,
        ready=ready,
        warm=args.warm,
        max_pages=args.max_pages,
        **options,
    )
    return EXIT_OK


def _api(args) -> int:
    from .session import Session

    request = {"capture": "*", "wait_until": "networkidle", "timeout": args.timeout}
    if args.wait_for:
        request["wait_for"] = args.wait_for
    with Session(proxy=args.proxy) as session:
        response = session.get(args.url, **request)
    found = [
        record
        for record in response.captured
        if "json" in record or record["type"] in ("xhr", "fetch")
    ]
    if args.json:
        print(json.dumps(found, ensure_ascii=False, indent=2))
        return EXIT_OK if found else EXIT_BAD_ANSWER
    carried = response.page_data()
    if not found and not carried:
        print("No API requests seen. Try --wait-for with a selector of the data you expect.")
        return EXIT_BAD_ANSWER
    if found:
        print(f"{'METHOD':7} {'STATUS':6} {'KIND':5} {'SIZE':>8}  URL")
    for record in found:
        body = record.get("json", record.get("text", ""))
        size = len(json.dumps(body)) if "json" in record else len(body or "")
        kind = "json" if "json" in record else "text"
        print(f"{record['method']:7} {record['status']:<6} {kind:5} {size:>8}  {record['url']}")
    first = next((r for r in found if "json" in r and r["method"] == "GET"), None)
    if first:
        print("\nRead one directly, without rendering (a few milliseconds):")
        print(f"  leanpage get '{first['url']}' --mode raw")
    if carried:
        print(f"{chr(10) if found else ''}JSON in the page itself, for its scripts (bytes):")
        width = max(map(len, carried))
        for source, value in carried.items():
            size = len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())
            print(f"  {source:{width}} {size:>8}")
        print("\nRead it with response.page_data(), often without rendering (--mode raw).")
    return EXIT_OK


async def _launch() -> dict:
    """Start the same Chromium a session would use, ask its version, stop it."""
    from .engine import Engine

    engine = Engine(asyncio.get_running_loop())
    try:
        cdp = await engine.connect()
        version = await cdp.send("Browser.getVersion")
        return {
            "launch": "ok",
            "browser_version": version.get("product", "").split("/")[-1],
            "user_agent": version.get("userAgent", ""),
        }
    finally:
        await engine._stop()


def _doctor(args) -> int:
    from .chromium import _small_shared_memory, find_browser
    from .engine import options
    from .errors import LeanpageError

    chosen = options()
    report: dict = {
        "leanpage": __version__,
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "max_pages": chosen.max_pages,
    }
    problems: list[str] = []
    try:
        report["browser"] = find_browser(chosen.executable)
    except LeanpageError as error:
        report["browser"] = None
        problems.append(str(error))

    temp = Path(chosen.temp_dir or tempfile.gettempdir())
    report["temp_dir"] = str(temp)
    try:
        temp.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=temp):
            pass
    except OSError as error:
        problems.append(f"The temporary directory {temp} is not writable: {error}")

    if sys.platform.startswith("linux"):
        root = os.geteuid() == 0
        if chosen.sandbox is False:
            report["sandbox"] = "off (configured)"
        elif root and chosen.sandbox is None:
            report["sandbox"] = "off (running as root)"
        else:
            report["sandbox"] = "on"
        report["shared_memory"] = "small: using the temp dir" if _small_shared_memory() else "ok"
        report["watchdog"] = bool(shutil.which("sh"))
        if not report["watchdog"]:
            problems.append(
                "No `sh` found: if this process is killed, Chromium is only cleaned up by the"
                " next start."
            )
    else:
        report["sandbox"] = "off (configured)" if chosen.sandbox is False else "on"

    for module in ("websockets", "curl_cffi", "selectolax"):
        try:
            report[module] = __import__(module).__version__
        except ImportError:
            report[module] = None
    if report["websockets"] is None:
        problems.append("The `websockets` package is missing: pip install websockets")

    if report["browser"] and not args.no_launch and report["websockets"]:
        try:
            report |= asyncio.run(_launch())
        except Exception as error:
            report["launch"] = "failed"
            problems.append(f"{type(error).__name__}: {error}")
            missing = missing_libraries(Path(report["browser"]))
            if missing:
                problems.append(
                    "Missing system libraries: "
                    + ", ".join(missing)
                    + ". `leanpage install --with-deps` installs them (as root)."
                )
        warning = outdated(report.pop("user_agent", ""))
        if warning:
            problems.append(warning)
    report["ready"] = not problems and (args.no_launch or report.get("launch") == "ok")
    report["problems"] = problems
    print(json.dumps(report, indent=2))
    return EXIT_OK if not problems else EXIT_BAD_ANSWER


def _sweep(args) -> int:
    from . import storage
    from .engine import options

    root = Path(args.temp_dir or options().temp_dir or tempfile.gettempdir())
    grace, storage.GRACE = storage.GRACE, 0.0  # Asked for explicitly: do not wait.
    try:
        removed = storage.sweep_stale(root)
    finally:
        storage.GRACE = grace
    print(f"leanpage: removed {removed} abandoned profile(s) from {root}", file=sys.stderr)
    return EXIT_OK


def _fingerprint(args) -> int:
    from dataclasses import asdict

    from .fingerprint import Fingerprint

    profile = Fingerprint.generate(args.seed, protection=args.protection)
    print(json.dumps(asdict(profile), indent=2))
    return EXIT_OK


def _browser(args) -> int:
    """`http` and `render`: the interactive API, kept for its privacy and challenge options."""
    from .sync import Browser

    settings = dict(
        proxy=args.proxy,
        privacy="extended" if args.extended_privacy else args.privacy,
        seed=args.seed,
        timeout=args.timeout,
        temp_dir=args.temp_dir,
        cleanup=not args.keep_data,
    )
    if args.command == "render":
        settings["headless"] = not args.headed
        settings["auto_turnstile"] = args.auto_turnstile
        settings["turnstile_timeout"] = args.turnstile_timeout
        if args.all_resources:
            settings["block_resources"] = ()
    challenge = None
    with Browser(**settings) as browser:
        if args.command == "http":
            result = browser.get(args.url)
        else:
            with browser.open(args.url) as page:
                if args.wait_for:
                    page.wait_for(args.wait_for)
                if args.screenshot:
                    page.screenshot(args.screenshot, full_page=True)
                result = page.snapshot()
                challenge = page.challenge_status
        if args.selector:
            found = [node.text() for node in result.css(args.selector)]
            content = json.dumps(found, ensure_ascii=False, indent=2)
        else:
            content = result.text
        if args.output:
            args.output.write_text(content, encoding="utf-8")
        else:
            print(content)
        print(
            f"leanpage: {result.mode}; HTTP {result.status_code}; {result.elapsed:.3f}s",
            file=sys.stderr,
        )
        if challenge and challenge.detected:
            print(
                f"leanpage: challenge {challenge.state}; clicks={challenge.clicks}; "
                f"reloads={challenge.reloads}",
                file=sys.stderr,
            )
        failed = result.status_code >= 400 or (challenge and challenge.state == "timeout")
        return EXIT_BAD_ANSWER if failed else EXIT_OK


def _install(args) -> int:
    from .install import browsers_dir, install, install_system_packages, installed

    if args.list:
        for version, executable in installed():
            print(f"{version}  {executable}")
        if not installed():
            print(f"Nothing installed in {browsers_dir()}")
        return EXIT_OK
    executable = install(args.version, force=args.force, shell=args.shell)
    missing = missing_libraries(executable)
    if missing and args.with_deps:
        install_system_packages(executable)  # As root it installs; otherwise it says how.
        missing = missing_libraries(executable)
    if missing:
        print("Chrome needs system libraries this machine lacks: " + ", ".join(missing))
        if not args.with_deps:
            print("`leanpage install --with-deps` installs them, or prints the command that does.")
        return EXIT_FAILED
    return EXIT_OK


def _many_options(command) -> None:
    """The options `fetch` and `crawl` share."""
    command.add_argument("-o", "--output", type=Path,
                         help="JSON Lines file (default: stdout); for crawl --markdown, the "
                              "folder of .md files")  # fmt: skip
    command.add_argument("-c", "--concurrency", type=int, default=None,
                         help="loads at the same time (default: the browser's max_pages)")  # fmt: skip
    command.add_argument("--mode", default="auto", choices=MODES,
                         help="auto (default): raw unless a script must build the page")  # fmt: skip
    command.add_argument("--proxy", default=os.environ.get("LEANPAGE_PROXY"))
    command.add_argument("--proxy-file", type=Path,
                         help="a file with one proxy per line to rotate")  # fmt: skip
    command.add_argument("-H", "--header", action="append", default=[], metavar="NAME:VALUE")
    command.add_argument("--timeout", type=float, default=30.0, help="seconds per attempt (30)")
    command.add_argument("--retry", "--retries", dest="retry", type=int, default=0)
    command.add_argument("--insecure", action="store_true")
    command.add_argument("--wait-for", metavar="CSS")
    command.add_argument("--stop-when", metavar="CSS")
    command.add_argument("--humanize", action="store_true",
                         help="look around each page with the mouse and wheel first; renders every page")  # fmt: skip
    command.add_argument("--capture", action="append", metavar="PATTERN",
                         help="add the page's own responses matching this to each line")  # fmt: skip
    command.add_argument("--text", action="store_true", help="add the page's HTML to each line")
    command.add_argument("--markdown", action="store_true",
                         help="add the page as Markdown to each line; crawl with -o DIR: a "
                              ".md file per page in DIR")  # fmt: skip
    command.add_argument("--extract", metavar="SPEC",
                         help="an extraction spec, as JSON or a .json file: adds `data`")  # fmt: skip


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    args = _parser().parse_args(argv)
    handlers = {
        "get": _get,
        "doctor": _doctor,
        "install": _install,
        "fetch": _fetch,
        "crawl": _crawl,
        "sitemap": _sitemap,
        "watch": _watch,
        "mcp": _mcp,
        "api": _api,
        "serve": _serve,
        "sweep": _sweep,
        "fingerprint": _fingerprint,
        "http": _browser,
        "render": _browser,
    }
    try:
        return handlers[args.command](args)
    except KeyboardInterrupt:
        return EXIT_INTERRUPTED
    except ImportError as error:
        print(f"leanpage: {error}", file=sys.stderr)
        if args.command in {"http", "render", "fingerprint"}:
            print('leanpage: this command needs: pip install "leanpage[full]"', file=sys.stderr)
        return EXIT_FAILED
    except Exception as error:
        message = str(error)
        proxy = getattr(args, "proxy", None)
        if proxy:  # Never echo credentials that an upstream message may contain.
            message = message.replace(proxy, "<proxy>")
        print(f"leanpage: {type(error).__name__}: {message}", file=sys.stderr)
        return EXIT_FAILED


if __name__ == "__main__":
    raise SystemExit(main())
