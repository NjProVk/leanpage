"""What a website can read about the browser leanpage runs on this machine.

python examples/fingerprint_check.py
python examples/fingerprint_check.py --privacy
python examples/fingerprint_check.py --timezone auto --url https://example.org

It loads one page, reads the usual signs of a headless server browser from inside it, and
marks each one "ok" or "!!". On Linux it also prints the flags Chromium was started with;
sites cannot read those, they only see what the flags change.
"""

import argparse
import json
import os

from leanpage import Session

PROBE = r"""(async () => {
  const n = navigator, r = {};
  r.userAgent = n.userAgent;
  r.webdriver = n.webdriver;
  r.platform = n.platform;
  r.languages = n.languages;
  r.plugins = n.plugins.length;
  r.hardwareConcurrency = n.hardwareConcurrency;
  r.deviceMemory = n.deviceMemory;
  r.chromeObject = typeof window.chrome;
  r.screen = [screen.width, screen.height, screen.availWidth, screen.availHeight];
  r.window = [innerWidth, innerHeight, outerWidth, outerHeight];
  r.timezone = Intl.DateTimeFormat().resolvedOptions().timeZone;
  r.locale = Intl.DateTimeFormat().resolvedOptions().locale;
  r.notification = [Notification.permission,
                    (await n.permissions.query({name: "notifications"})).state];
  if (n.userAgentData) {
    const h = await n.userAgentData.getHighEntropyValues(["fullVersionList"]);
    r.brands = h.fullVersionList.map(b => `${b.brand} ${b.version}`);
  }
  try {
    const gl = document.createElement("canvas").getContext("webgl");
    const d = gl.getExtension("WEBGL_debug_renderer_info");
    r.webgl = gl.getParameter(d.UNMASKED_RENDERER_WEBGL);
    r.webglNative = Function.prototype.toString.call(WebGLRenderingContext.prototype.getParameter)
      .includes("[native code]");
  } catch (e) { r.webgl = null; }
  try { r.mediaDevices = (await n.mediaDevices.enumerateDevices()).length; }
  catch (e) { r.mediaDevices = null; }
  let seen = false;  // A page can tell when DevTools' Runtime domain is enabled.
  const e = new Error();
  Object.defineProperty(e, "stack", { get() { seen = true; return ""; } });
  console.debug(e);
  r.devtoolsRuntime = seen;
  return r;
})()"""


def chromium_flags() -> list[str]:
    """The command line of the Chromium leanpage started (Linux only, from /proc)."""
    if not os.path.isdir("/proc"):
        return []
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as file:
                args = file.read().decode(errors="replace").split("\0")
        except OSError:
            continue
        own = any("leanpage-" in arg for arg in args)
        if own and "chrom" in args[0] and not any(a.startswith("--type=") for a in args):
            return [arg for arg in args[1:] if arg]
    return []


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", default="https://example.com")
    parser.add_argument("--privacy", action="store_true", help="Session(privacy=True)")
    parser.add_argument("--timezone", help='a timezone, or "auto"')
    parser.add_argument("--locale")
    options = parser.parse_args()
    chosen = {"privacy": options.privacy, "timezone": options.timezone, "locale": options.locale}

    with Session(mode="full", **chosen) as session:
        info = session.get(options.url, evaluate=PROBE).result
        flags = chromium_flags()

    print(json.dumps(info, indent=2, ensure_ascii=False))
    signs = {
        "HeadlessChrome in the User-Agent": "Headless" in info["userAgent"],
        "a Headless brand": any("Headless" in brand for brand in info.get("brands", [])),
        "no Google Chrome brand": not any("Google Chrome" in b for b in info.get("brands", [])),
        "navigator.webdriver is true": info["webdriver"] is True,
        "no plugins": info["plugins"] == 0,
        "no window.chrome": info["chromeObject"] == "undefined",
        "window larger than the screen": info["window"][2] > info["screen"][0],
        "window.outerWidth/Height is 0": 0 in info["window"][2:4],
        "notifications denied, yet the query says prompt": info["notification"]
        == ["denied", "prompt"],
        "software WebGL (no graphics card)": any(
            word in str(info["webgl"]) for word in ("SwiftShader", "llvmpipe")
        ),
        "WebGL function shows replaced code": info.get("webglNative") is False,
        "no camera, microphone or speakers": info["mediaDevices"] == 0,
        "the page notices DevTools": info["devtoolsRuntime"],
        "timezone UTC (rare on desktops)": info["timezone"] in ("UTC", "Etc/UTC"),
    }
    print("\nWhat a site can see:")
    for name, found in signs.items():
        print(f"  {'!!' if found else 'ok'}  {name}")
    if flags:
        print("\nChromium was started with:")
        for flag in flags:
            print(f"  {flag}")


if __name__ == "__main__":
    main()
