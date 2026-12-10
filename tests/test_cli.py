"""The command line, run the way a user runs it: as a separate process."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from helpers import TEMP, Served, child_path
from leanpage.session import _has_curl

pytestmark = pytest.mark.child


def cli(*arguments: str, **environment: str) -> subprocess.CompletedProcess:
    env = os.environ | {
        "PYTHONPATH": child_path(),
        "PYTHONDONTWRITEBYTECODE": "1",
        "LEANPAGE_TEMP_DIR": str(TEMP),
        **environment,
    }
    return subprocess.run(
        [sys.executable, "-m", "leanpage", *arguments],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        env=env,
        check=False,
    )


def test_doctor_reports_a_working_setup():
    done = cli("doctor", LEANPAGE_MAX_PAGES="3")
    report = json.loads(done.stdout)
    assert done.returncode == 0, report["problems"]
    assert not done.stderr.strip(), f"a healthy setup must not warn: {done.stderr}"
    assert report["ready"] and report["launch"] == "ok" and report["browser"]
    assert report["browser_version"][0].isdigit()
    assert report["max_pages"] == 3, "LEANPAGE_MAX_PAGES must be honoured"
    assert report["temp_dir"] == str(TEMP)

    quick = json.loads(cli("doctor", "--no-launch").stdout)
    assert quick["ready"] and "launch" not in quick

    broken = cli("doctor", LEANPAGE_EXECUTABLE="/no/such/browser")
    assert broken.returncode == 1
    assert json.loads(broken.stdout)["problems"], "a missing browser must be explained"


def test_get_prints_html_and_saves_captures(tmp_path):
    with Served({"anna": "pw"}) as (origin, proxy):
        done = cli("get", origin.url("/"), "--wait-for", "#js", "-H", "X-Cli: yes")
        assert done.returncode == 0, done.stderr
        assert 'id="js"' in done.stdout and "HTTP 200" in done.stderr
        assert origin.last["/"]["x-cli"] == "yes"

        shot, document, page = tmp_path / "p.png", tmp_path / "p.pdf", tmp_path / "p.html"
        done = cli(
            "get", origin.url("/tall"), "--screenshot", str(shot), "--full-page",
            "--pdf", str(document), "-o", str(page), "--viewport", "640x480",
        )  # fmt: skip
        assert done.returncode == 0, done.stderr
        assert shot.read_bytes()[:4] == b"\x89PNG" and document.read_bytes()[:5] == b"%PDF-"
        assert "tall" in page.read_text(encoding="utf-8") and not done.stdout.strip()

        done = cli("get", origin.url("/"), "--eval", "document.title")
        assert json.loads(done.stdout) == "Origin"

        raw = cli("get", origin.url("/"), "--mode", "raw")
        assert raw.returncode == 0 and "<script src=" in raw.stdout
        assert 'id="js"' not in raw.stdout, "raw mode prints what the server sent"
        fast = cli("get", origin.url("/late"), "--mode", "fast", "--wait-for", "#late")
        assert fast.returncode == 0 and 'id="late"' in fast.stdout
        refused = cli("get", origin.url("/"), "--mode", "raw", "--eval", "1")
        assert refused.returncode == 2 and "raw mode" in refused.stderr

        status = cli("get", origin.url("/"), "--mode", "status")
        assert status.returncode == 0 and status.stdout.strip() == "200"
        missing = cli("get", origin.url("/status/404"), "--mode", "status")
        assert missing.returncode == 1 and missing.stdout.strip() == "404"
        moved = cli("get", origin.url("/redirect"), "--mode", "status", "--no-redirects")
        assert moved.returncode == 0 and moved.stdout.strip() == "302"
        baked = cli("get", origin.url("/headers"), "--mode", "raw", "-b", "a=1", "--cookie", "b=2")
        assert sorted(json.loads(baked.stdout)["headers"]["cookie"].split("; ")) == ["a=1", "b=2"]
        retried = cli("get", origin.url("/flaky/cli/1"), "--mode", "status", "--retries", "1")
        assert retried.returncode == 0 and retried.stdout.strip() == "200"

        # The proxy comes from the environment, and its password never reaches the output.
        done = cli("get", origin.url("/headers"), LEANPAGE_PROXY=proxy.url("anna"))
        assert json.loads(done.stdout)["headers"]["x-proxy-user"] == "anna"
        assert "via anna@127.0.0.1" in done.stderr and "pw" not in done.stderr

        listing = tmp_path / "proxies.txt"
        listing.write_text(f"127.0.0.1:{proxy.port}:anna:pw\n", encoding="utf-8")
        done = cli("get", origin.url("/headers"), "--proxy-file", str(listing), "--retry", "1")
        assert done.returncode == 0 and "via anna@" in done.stderr


def test_get_humanize_looks_around_before_printing():
    with Served() as origin:
        done = cli("get", origin.url("/watch"), "--humanize")
    assert done.returncode == 0, done.stderr
    assert '"pointermove"' in done.stdout and '"wheel"' in done.stdout


def test_exit_codes_tell_what_happened():
    with Served() as origin:
        missing = cli("get", origin.url("/status/404"))
        assert missing.returncode == 1 and "HTTP 404" in missing.stderr
        assert "status 404" in missing.stdout, "the page is still printed"

        # Long enough for a fresh process to open its first tab, even on a slow CI machine.
        partial = cli("get", origin.url("/never-loads"), "--mode", "full", "--timeout", "10")
        assert partial.returncode == 1 and "still loading" in partial.stderr

        silent = cli("get", origin.url("/hang"), "--timeout", "1")
        assert silent.returncode == 2 and "RequestTimeout" in silent.stderr

    wrong = cli("get", "ftp://example.com/")
    assert wrong.returncode == 2 and "ValueError" in wrong.stderr
    assert cli("sweep").returncode == 0
    assert cli("--version").stdout.startswith("leanpage ")


def test_fetch_writes_a_json_line_per_address(tmp_path):
    with Served() as origin:
        urls = tmp_path / "urls.txt"
        paths = ("/static-list", "/shell", "/status/404")
        urls.write_text("\n".join(origin.url(p) for p in paths) + "\n# a comment\nnot-a-url\n")
        output = tmp_path / "out.jsonl"
        done = cli("fetch", str(urls), "-o", str(output), "-c", "2")
    lines = [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()]
    by_url = {line["url"].rsplit("/", 1)[-1]: line for line in lines}
    assert len(lines) == 4 and done.returncode == 1, "one address failed"
    plain = "http" if _has_curl() else "raw"  # How auto mode reads a page it need not render.
    assert by_url["static-list"]["mode"] == plain and by_url["static-list"]["title"] == "Shop"
    assert by_url["shell"]["mode"] == "fast", "a script builds it: rendered"
    assert by_url["404"]["status"] == 404
    assert by_url["not-a-url"]["error"]["type"] == "ValueError"
    assert "4/4 done, 1 failed" in done.stderr


def test_crawl_writes_a_json_line_per_page(tmp_path):
    with Served() as origin:
        output = tmp_path / "site.jsonl"
        args = ("--mode", "raw", "--robots", "--deny", "*/quiet", "-o", str(output))
        done = cli("crawl", origin.url("/site/"), *args)
    lines = [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()]
    pages = sorted(line["url"].split("/", 3)[3] for line in lines)
    assert pages == ["site/", "site/a", "site/a/deep", "site/b"]
    assert all(line["status"] == 200 and line["transferred"] > 0 for line in lines)
    assert done.returncode == 0 and "4 pages, 0 failed" in done.stderr


def test_markdown_from_get_fetch_and_crawl(tmp_path):
    with Served() as origin:
        done = cli("get", origin.url("/article"), "--markdown")
        assert done.returncode == 0, done.stderr
        assert done.stdout.startswith("# Pears & apples\n\nFruit is **good** for you.")
        urls = tmp_path / "urls.txt"
        urls.write_text(f"{origin.url('/article')}\n{origin.url('/static-list')}\n")
        fetched = cli("fetch", str(urls), "--markdown", "--mode", "raw")
        assert fetched.returncode == 0, fetched.stderr
        lines = {line["url"]: line for line in map(json.loads, fetched.stdout.splitlines())}
        assert lines[origin.url("/article")]["markdown"].startswith("# Pears & apples")
        assert lines[origin.url("/static-list")]["markdown"].startswith("# Products")
        folder = tmp_path / "site"
        args = ("--mode", "raw", "--robots", "--deny", "*/quiet", "--markdown", "-o", str(folder))
        crawled = cli("crawl", origin.url("/site/"), *args)
    assert crawled.returncode == 0, crawled.stderr
    names = sorted(path.name for path in folder.iterdir())
    assert names == ["site.md", "site_a.md", "site_a_deep.md", "site_b.md"]
    assert f"[/site/a/deep]({origin.url('/site/a/deep')})" in (folder / "site_a.md").read_text(
        encoding="utf-8"
    )
    written = [json.loads(line) for line in crawled.stdout.splitlines()]
    assert sorted(Path(line["file"]).name for line in written) == names
    assert all("markdown" not in line and line["status"] == 200 for line in written)


def test_markdown_files_have_safe_names_that_never_collide(tmp_path):
    from leanpage.cli import _MarkdownFiles

    (tmp_path / "old.md").write_text("from an earlier run")
    files = _MarkdownFiles(tmp_path / "out", "https://example.com/docs/", keep=False)
    named = [
        files.path_for(url).name
        for url in (
            "https://example.com/",
            "https://example.com/docs/intro.html",
            "https://example.com/Docs/Intro",
            "https://example.com/docs/intro?lang=de&x=1",
            "https://example.com/a%20b/caf%C3%A9/",
            "https://example.com/con",
            "https://blog.example.com/post",
            "https://example.com/../../etc/passwd",
            "https://example.com/" + "x" * 300,
        )
    ]
    assert named == [
        "index.md",
        "docs_intro.md",
        "Docs_Intro-2.md",
        "docs_intro_lang_de_x_1.md",
        "a_b_café.md",
        "con_.md",
        "blog.example.com_post.md",
        "etc_passwd.md",
        "x" * 100 + ".md",
    ]
    going_on = _MarkdownFiles(tmp_path, "https://example.com/", keep=True)
    assert going_on.path_for("https://example.com/old").name == "old-2.md", "kept from before"


def test_api_lists_what_a_page_fetches():
    with Served() as origin:
        done = cli("api", origin.url("/spa"), "--wait-for", ".item")
        found = cli("api", origin.url("/spa"), "--wait-for", ".item", "--json")
    assert done.returncode == 0, done.stderr
    assert "/api/items?page=1" in done.stdout and "POST" in done.stdout
    assert "--mode raw" in done.stdout, "it says how to read the API directly"
    records = json.loads(found.stdout)
    assert {record["url"].rsplit("/", 1)[-1] for record in records} >= {"items?page=1", "meta"}


def test_api_lists_the_data_a_page_carries():
    with Served() as origin:
        done = cli("api", origin.url("/state"))
    assert done.returncode == 0, done.stderr
    lines = done.stdout.splitlines()
    sizes = {line.split()[0]: int(line.split()[1]) for line in lines if line.startswith("  __")}
    assert sizes == {"__NEXT_DATA__": 39, "__INITIAL_STATE__": 20}, "compact JSON, in bytes"
    assert "page_data()" in done.stdout, "it says how to read them"


def test_sitemap_prints_a_sites_addresses():
    with Served() as origin:
        done = cli("sitemap", origin.url("/site/"), "--no-links")
        limited = cli("sitemap", origin.url("/site/"), "--limit", "2")
    assert done.returncode == 0, done.stderr
    lines = done.stdout.splitlines()
    assert lines[0] == origin.url("/site/") and len(lines) == 6
    assert "6 addresses" in done.stderr
    assert len(limited.stdout.splitlines()) == 2


def test_a_crawl_with_a_checkpoint_goes_on_after_a_stop(tmp_path):
    with Served() as origin:
        output, state = tmp_path / "site.jsonl", tmp_path / "crawl.state"
        args = ("--mode", "raw", "-c", "1", "--checkpoint", str(state), "-o", str(output))
        first = cli("crawl", origin.url("/site/"), "--max-pages", "3", *args)
        assert first.returncode == 0, first.stderr
        rest = cli("crawl", origin.url("/site/"), "--sitemaps", *args)
    lines = [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()]
    pages = [line["url"].split("/", 3)[3] for line in lines]
    assert len(pages) == len(set(pages)) == 9, "the second run appended the rest"
    assert "site/orphan?x=1&y=2" in pages, "sitemaps read when the crawl went on"
    assert rest.returncode == 0 and "6 pages, 0 failed" in rest.stderr


def test_watch_says_what_changed_since_the_last_run(tmp_path):
    with Served() as origin:
        urls, state = tmp_path / "pages.txt", tmp_path / "pages.json"
        urls.write_text(f"{origin.url('/watched/etag')}\n{origin.url('/watched/plain')}\n")
        first = cli("watch", str(urls), "--state", str(state))
        assert first.returncode == 1 and first.stdout.count("new ") == 2, first.stderr
        quiet = cli("watch", str(urls), "--state", str(state))
        assert quiet.returncode == 0 and quiet.stdout == ""
        assert "2 unchanged" in quiet.stderr
        origin.watched = "first line\nsecond line, edited"
        changed = cli("watch", str(urls), "--state", str(state), "--json")
    lines = [json.loads(line) for line in changed.stdout.splitlines()]
    assert changed.returncode == 1 and [line["status"] for line in lines] == ["changed"] * 2
    assert "+second line, edited" in lines[0]["diff"]
