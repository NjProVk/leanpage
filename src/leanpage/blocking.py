"""What the fast mode leaves out, because the page's content does not depend on it."""

# Resource types a page can be read without. Scripts stay: they build the content.
FAST_RESOURCES = frozenset({"Image", "Media", "Font", "Stylesheet"})


_TRACKER_HOSTS = (
    "google-analytics.com",
    "googletagmanager.com",
    "googletagservices.com",
    "googlesyndication.com",
    "googleadservices.com",
    "doubleclick.net",
    "facebook.net",
    "hotjar.com",
    "clarity.ms",
    "mc.yandex.ru",
    "scorecardresearch.com",
    "amazon-adsystem.com",
    "adnxs.com",
    "criteo.com",
    "criteo.net",
    "taboola.com",
    "outbrain.com",
    "segment.io",
    "mixpanel.com",
    "nr-data.net",
)

# Analytics and advertising hosts that are on most pages, slow them down the most, and are
# blocked by so many real browsers that sites work without them. As DevTools URL patterns:
# the host itself and any of its subdomains.
TRACKERS: tuple[str, ...] = tuple(
    pattern for host in _TRACKER_HOSTS for pattern in (f"*://{host}/*", f"*://*.{host}/*")
)

# Cookie-consent platforms, for block_consent=True: without their scripts there is no banner
# over the page, its screenshot and its text. A site that shows nothing until consent is
# given then shows nothing.
_CONSENT_HOSTS = (
    "cookielaw.org",  # OneTrust
    "onetrust.com",
    "cookiebot.com",
    "privacy-center.org",  # Didomi
    "didomi.io",
    "usercentrics.eu",
    "consensu.org",  # IAB consent platforms, Quantcast Choice among them
    "quantcast.com",
    "trustarc.com",
    "truste.com",
    "privacy-mgmt.com",  # Sourcepoint
    "sp-prod.net",
    "consentmanager.net",
    "iubenda.com",
    "cookieyes.com",
    "cdn-cookieyes.com",
    "osano.com",
    "cookie-script.com",
    "termly.io",
    "cookiefirst.com",
    "cookiehub.net",
    "civiccomputing.com",
    "uniconsent.com",
    "fundingchoicesmessages.google.com",
)
CONSENT: tuple[str, ...] = tuple(
    pattern for host in _CONSENT_HOSTS for pattern in (f"*://{host}/*", f"*://*.{host}/*")
)
