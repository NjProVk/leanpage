"""The command line, run the way a user runs it: as a separate process."""

import json
import os
import subprocess
import sys

import pytest

from helpers import TEMP, Served, child_path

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


def test_exit_codes_tell_what_happened():
    with Served() as origin:
        missing = cli("get", origin.url("/status/404"))
        assert missing.returncode == 1 and "HTTP 404" in missing.stderr
        assert "status 404" in missing.stdout, "the page is still printed"

        # Long enough for a fresh process to open its first tab, even on a slow CI machine.
        partial = cli("get", origin.url("/never-loads"), "--mode", "full", "--timeout", "4")
        assert partial.returncode == 1 and "still loading" in partial.stderr

        silent = cli("get", origin.url("/hang"), "--timeout", "1")
        assert silent.returncode == 2 and "RequestTimeout" in silent.stderr

    wrong = cli("get", "ftp://example.com/")
    assert wrong.returncode == 2 and "ValueError" in wrong.stderr
    assert cli("sweep").returncode == 0
    assert cli("--version").stdout.startswith("leanpage ")
