"""Chrome on an Android phone, made from the desktop Chrome a session runs (`mobile=True`)."""

import copy
import re

# A common phone: the window a page sees, in CSS pixels, and its device pixel ratio.
PHONE_SIZE = (412, 915)
PHONE_SCALE = 2.625


def as_phone(identity: dict | None) -> dict | None:
    """The User-Agent override of Chrome on Android, from that of the desktop Chrome.

    The same version and brands; the platform, the model and the Mobile flag of a phone, in
    the reduced form Chrome on Android sends ("Linux; Android 10; K").
    """
    if not identity:
        return identity
    phone = copy.deepcopy(identity)
    agent = phone.get("userAgent", "")
    agent = re.sub(r"\([^)]*\)", "(Linux; Android 10; K)", agent, count=1)
    if " Mobile Safari/" not in agent:
        agent = agent.replace(" Safari/", " Mobile Safari/")
    phone["userAgent"] = agent
    phone["platform"] = "Linux armv81"  # navigator.platform on Android.
    metadata = phone.get("userAgentMetadata")
    if metadata is not None:
        metadata.update(
            platform="Android",
            platformVersion="14.0.0",
            architecture="",
            bitness="",
            model="Pixel 7",
            mobile=True,
            wow64=False,
        )
        if "formFactors" in metadata:
            metadata["formFactors"] = ["Mobile"]
    return phone


def geolocation_of(value) -> tuple[float, float] | None:
    """(latitude, longitude) from what `geolocation=` was given, checked."""
    if value is None:
        return None
    try:
        latitude, longitude = (float(part) for part in value)
    except (TypeError, ValueError):
        raise ValueError("geolocation takes (latitude, longitude)") from None
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        raise ValueError("geolocation is out of range: latitude -90..90, longitude -180..180")
    return latitude, longitude
