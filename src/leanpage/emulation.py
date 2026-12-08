"""Identity settings shared by top documents and out-of-process frames."""

from .errors import ProtocolError


async def apply_identity(cdp, session, fingerprint, identity, *, child_frame=False):
    p = fingerprint
    if identity:
        await cdp.send(
            "Emulation.setUserAgentOverride",
            {**identity, "acceptLanguage": ",".join(p.languages)},
            session,
        )
    await cdp.send("Emulation.setTimezoneOverride", {"timezoneId": p.timezone}, session)
    try:
        await cdp.send(
            "Emulation.setLocaleOverride", {"locale": p.locale.replace("-", "_")}, session
        )
    except ProtocolError as exc:
        # A child can reuse an ancestor's renderer. Locale is process-wide and
        # Chromium rejects a second owner. Our frames share one context profile;
        # distinct pool profiles live in separate browser contexts/renderers.
        if not child_frame or "Another locale override is already in effect" not in str(exc):
            raise
    await cdp.send(
        "Emulation.setHardwareConcurrencyOverride",
        {"hardwareConcurrency": p.hardware_concurrency},
        session,
    )
    await cdp.send(
        "Network.setExtraHTTPHeaders", {"headers": {"Accept-Language": p.accept_language}}, session
    )
