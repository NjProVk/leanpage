"""Recognising a protection's page instead of the site's (experimental, off by default)."""

from helpers import Served, run
from leanpage import AsyncSession, ProxyPool, Session
from leanpage.blocks import detect

CHALLENGE = "<html><head><title>Just a moment...</title></head><body></body></html>"


def test_protections_are_recognised_by_their_own_marks():
    cloudflare = {"Server": "cloudflare", "cf-mitigated": "challenge"}
    assert detect(403, cloudflare, CHALLENGE) == "cloudflare"
    denied = "<title>Attention Required! | Cloudflare</title><div id='cf-error-details'>"
    assert detect(403, {"Server": "cloudflare"}, denied) == "cloudflare"
    captcha = "<script src='https://ct.captcha-delivery.com/c.js'></script>"
    assert detect(403, {"X-DataDome": "protected"}, captcha) == "datadome"
    assert detect(403, {}, '<div id="px-captcha"></div>') == "perimeterx"
    assert detect(403, {}, "Request unsuccessful. Incapsula incident ID: 1-2") == "imperva"
    assert detect(202, {"x-amzn-waf-action": "challenge"}) == "aws-waf"
    akamai = "<TITLE>Access Denied</TITLE>Reference #18.4f2c"
    assert detect(403, {"Server": "AkamaiGHost"}, akamai) == "akamai"
    assert detect(429, {"x-kpsdk-ct": "1"}) == "kasada"
    assert detect(429, {"x-vercel-mitigated": "challenge"}) == "vercel"
    assert detect(200, {}, "", "https://www.google.com/sorry/index?continue=x") == "google"
    robot = "<title>Are you a robot?</title><div class='g-recaptcha'></div>"
    assert detect(200, {}, robot) == "captcha"
    assert detect(429, {}) == "rate-limit"


def test_the_sites_own_pages_are_not_taken_for_blocks():
    tagged = "<html><script src='https://js.datadome.co/tags.js'></script><p>shop</p></html>"
    assert detect(200, {"Server": "cloudflare"}, tagged) is None
    injected = "<script src='/_Incapsula_Resource?SWJIYLWA=x'></script><p>news</p>"
    assert detect(200, {}, injected) is None
    login = "<title>Sign in</title><div class='g-recaptcha'></div>" + "<p>text</p>" * 3000
    assert detect(200, {}, login) is None
    assert detect(403, {}, "<h1>Forbidden</h1>") is None
    assert detect(404, {"Server": "cloudflare"}, "<title>Not found</title>") is None


def test_detection_is_off_unless_asked_for():
    async def scenario(origin):
        async with AsyncSession() as session:
            plain = await session.get(origin.url("/status/429"), mode="raw", retry=0)
        async with AsyncSession(detect_blocks=True) as session:
            checked = await session.get(origin.url("/status/429"), mode="raw", retry=0)
        assert plain.blocked is None and checked.blocked == "rate-limit"

    run(scenario)


def test_a_blocked_proxy_is_passed_over_for_that_site_only():
    with Served(users={"flagged": "a", "fine": "b"}) as (origin, proxy):
        pool = ProxyPool([proxy.url("flagged"), proxy.url("fine")])
        with Session(proxy=pool, detect_blocks=True, retry=2) as session:
            first = session.get(origin.url("/guarded"), mode="raw")
            second = session.get(origin.url("/guarded?again"), mode="raw")
            elsewhere = session.get(origin.url("/headers", host="localhost"), mode="raw")
    assert first.status_code == 200 and first.attempts == 2 and first.blocked is None
    assert second.attempts == 1 and second.proxy.startswith("fine@")  # Rests for that site.
    assert elsewhere.proxy.startswith("flagged@")  # Still good for another one.
    flagged = next(entry for entry in pool.stats() if entry.proxy.startswith("flagged@"))
    assert flagged.blocked == 1 and flagged.blocked_on == ("127.0.0.1",)
    assert flagged.last_error == "blocked on 127.0.0.1: cloudflare"
    assert flagged.failures_in_a_row == 0  # Not resting as a whole.
