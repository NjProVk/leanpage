"""Who a session's pages say they are: timezone, language, CPU count and a profile script.

Everything here except the script is a native Chromium override, invisible to the page as
an override. The script comes from a `Fingerprint` and runs before the page's own scripts.
"""

import json
import logging
import os
from dataclasses import dataclass

from .errors import ProtocolError

log = logging.getLogger(__name__)

# Services that tell an address its timezone, tried in turn for timezone="auto". Each
# answers JSON with a "timezone" field. LEANPAGE_GEO_URL puts one of your own first.
GEO_SERVICES = (
    "https://ipinfo.io/json",
    "https://get.geojs.io/v1/ip/geo.json",
    "http://ip-api.com/json/",
)


def geo_services() -> tuple[str, ...]:
    own = os.environ.get("LEANPAGE_GEO_URL", "").strip()
    return (own, *GEO_SERVICES) if own else GEO_SERVICES


def zone_from(text: str) -> str | None:
    try:
        answer = json.loads(text)
    except ValueError:
        return None
    zone = answer.get("timezone") if isinstance(answer, dict) else None
    return zone if isinstance(zone, str) and "/" in zone else None


@dataclass(frozen=True)
class Persona:
    timezone: str | None = None
    locale: str | None = None
    cores: int | None = None
    script: str | None = None  # Runs in every new document before the page's scripts.

    @property
    def languages(self) -> str | None:
        """Accept-Language and navigator.languages: "de-DE,de"."""
        if not self.locale:
            return None
        return ",".join(dict.fromkeys([self.locale, self.locale.split("-")[0]]))

    def __bool__(self) -> bool:
        return any((self.timezone, self.locale, self.cores, self.script))


async def apply(send, persona: Persona, script_id: str | None) -> str | None:
    """Put `persona` in force on a target; returns the id of its script, if it has one.

    `send(method, params)` talks to the target. `script_id` is the script an earlier
    persona left there, which this one replaces.
    """
    await send("Emulation.setTimezoneOverride", {"timezoneId": persona.timezone or ""})
    try:
        locale = (persona.locale or "").replace("-", "_")
        await send("Emulation.setLocaleOverride", {"locale": locale} if locale else {})
    except ProtocolError as exc:
        # The locale belongs to the renderer process, and tabs of one session can share
        # one: the first tab's override, the same as this one, is already in force.
        if "Another locale override is already in effect" not in str(exc):
            raise
    if persona.cores:
        await send(
            "Emulation.setHardwareConcurrencyOverride", {"hardwareConcurrency": persona.cores}
        )
    if script_id:
        await send("Page.removeScriptToEvaluateOnNewDocument", {"identifier": script_id})
        script_id = None
    if persona.script:
        added = await send("Page.addScriptToEvaluateOnNewDocument", {"source": persona.script})
        script_id = added["identifier"]
    return script_id
