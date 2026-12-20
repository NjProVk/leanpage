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
    return place_from(text).get("timezone")


# The language people of a country use, for locale="auto": where there are several, the
# one most of them speak. A country missing here keeps the browser's own language.
LOCALES = {
    "AE": "ar-AE", "AR": "es-AR", "AT": "de-AT", "AU": "en-AU", "BD": "bn-BD", "BE": "nl-BE",
    "BG": "bg-BG", "BR": "pt-BR", "BY": "ru-BY", "CA": "en-CA", "CH": "de-CH", "CL": "es-CL",
    "CN": "zh-CN", "CO": "es-CO", "CZ": "cs-CZ", "DE": "de-DE", "DK": "da-DK", "EE": "et-EE",
    "EG": "ar-EG", "ES": "es-ES", "FI": "fi-FI", "FR": "fr-FR", "GB": "en-GB", "GR": "el-GR",
    "HK": "zh-HK", "HR": "hr-HR", "HU": "hu-HU", "ID": "id-ID", "IE": "en-IE", "IL": "he-IL",
    "IN": "en-IN", "IT": "it-IT", "JP": "ja-JP", "KR": "ko-KR", "KZ": "ru-KZ", "LT": "lt-LT",
    "LV": "lv-LV", "MX": "es-MX", "MY": "ms-MY", "NG": "en-NG", "NL": "nl-NL", "NO": "nb-NO",
    "NZ": "en-NZ", "PE": "es-PE", "PH": "en-PH", "PK": "ur-PK", "PL": "pl-PL", "PT": "pt-PT",
    "RO": "ro-RO", "RS": "sr-RS", "RU": "ru-RU", "SA": "ar-SA", "SE": "sv-SE", "SG": "en-SG",
    "SI": "sl-SI", "SK": "sk-SK", "TH": "th-TH", "TR": "tr-TR", "TW": "zh-TW", "UA": "uk-UA",
    "US": "en-US", "VN": "vi-VN", "ZA": "en-ZA",
}  # fmt: skip


def place_from(text: str) -> dict:
    """What a geo service says of an address: "timezone", "country" (two letters) and
    "coords" (latitude, longitude), those it gives. ipinfo, geojs and ip-api name them
    differently."""
    try:
        answer = json.loads(text)
    except ValueError:
        return {}
    return place_of(answer)


def place_of(answer) -> dict:
    """The same of an answer already read: a dict with "timezone", "country" or
    "country_code", and "loc" ("52.52,13.40") or "latitude" and "longitude"."""
    if not isinstance(answer, dict):
        return {}
    place: dict = {}
    zone = answer.get("timezone")
    if isinstance(zone, str) and "/" in zone:
        place["timezone"] = zone
    country = answer.get("country_code") or answer.get("countryCode") or answer.get("country")
    if isinstance(country, str) and len(country) == 2:
        place["country"] = country.upper()
    try:
        if isinstance(answer.get("loc"), str):  # ipinfo: "52.52,13.40"
            latitude, longitude = (float(part) for part in answer["loc"].split(","))
        else:
            latitude = float(answer.get("latitude", answer.get("lat")))
            longitude = float(answer.get("longitude", answer.get("lon")))
        if -90 <= latitude <= 90 and -180 <= longitude <= 180:
            place["coords"] = (latitude, longitude)
    except (TypeError, ValueError):
        pass
    return place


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
