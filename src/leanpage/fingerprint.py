import json
import platform
import random
from dataclasses import asdict, dataclass
from functools import lru_cache
from importlib.resources import files


@dataclass(frozen=True)
class Fingerprint:
    """Stable per-session emulation settings, not an anonymity guarantee."""

    locale: str = "en-US"
    timezone: str = "Europe/London"
    width: int = 1366
    height: int = 768
    hardware_concurrency: int = 8
    device_memory: float | None = 8
    mask_automation: bool = True
    entropy_seed: int = 0
    partition_noise: bool = True
    canvas_noise: bool = False
    webgl_noise: bool = False
    audio_noise: bool = False
    math_noise: bool = False
    keyboard_policy: str = "native"
    font_policy: str = "native"
    webgl_vendor: str = "Google Inc. (Intel)"
    webgl_renderer: str = (
        "ANGLE (Intel, Intel(R) UHD Graphics 630 (0x00003E92) Direct3D11 vs_5_0 ps_5_0, D3D11)"
    )

    def __post_init__(self) -> None:
        if self.width < 320 or self.height < 240 or self.hardware_concurrency < 1:
            raise ValueError("Invalid viewport or hardware_concurrency")
        if self.device_memory not in {None, 0.25, 0.5, 1, 2, 4, 8, 16, 32}:
            raise ValueError("device_memory must be None or a supported RAM bucket (0.25..32)")
        if not self.locale or not self.timezone:
            raise ValueError("locale and timezone must not be empty")
        if not isinstance(self.entropy_seed, int) or not 0 <= self.entropy_seed < 2**32:
            raise ValueError("entropy_seed must be a 32-bit unsigned integer")
        if self.keyboard_policy not in {"native", "block"}:
            raise ValueError("keyboard_policy must be native or block")
        if self.font_policy not in {"native", "block_local_access"}:
            raise ValueError("font_policy must be native or block_local_access")

    @classmethod
    def generate(
        cls, seed: int | str | None = None, *, protection: str = "standard"
    ) -> "Fingerprint":
        if protection not in {"standard", "extended"}:
            raise ValueError("protection must be standard or extended")
        rng = random.Random(seed)
        width, height = rng.choice([(1366, 768), (1920, 1080), (1536, 864)])
        locales = [("en-US", "America/New_York"), ("en-GB", "Europe/London")]
        locale, timezone = rng.choice(locales)
        gpu = {}
        if platform.system() == "Darwin":
            gpu = {
                "webgl_vendor": "Google Inc. (Apple)",
                "webgl_renderer": (
                    "ANGLE (Apple, ANGLE Metal Renderer: Apple M1, Unspecified Version)"
                ),
            }
        elif platform.system() != "Windows":
            gpu = {
                "webgl_vendor": "Google Inc. (Intel)",
                "webgl_renderer": "ANGLE (Intel, Mesa Intel(R) UHD Graphics 630, OpenGL 4.6)",
            }
        return cls(
            locale=locale,
            timezone=timezone,
            width=width,
            height=height,
            hardware_concurrency=rng.choice([4, 8, 12]),
            entropy_seed=rng.getrandbits(32),
            canvas_noise=protection == "extended",
            webgl_noise=protection == "extended",
            audio_noise=protection == "extended",
            keyboard_policy="block" if protection == "extended" else "native",
            font_policy="block_local_access" if protection == "extended" else "native",
            **gpu,
        )

    @property
    def languages(self) -> list[str]:
        return list(dict.fromkeys([self.locale, self.locale.split("-")[0]]))

    @property
    def accept_language(self) -> str:
        return ",".join(
            lang if i == 0 else f"{lang};q=0.9" for i, lang in enumerate(self.languages)
        )

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, indent=2)

    @classmethod
    def from_json(cls, source: str) -> "Fingerprint":
        return cls(**json.loads(source))

    def init_script(
        self, *, worker: bool = False, identity: dict | None = None, origin: str | None = None
    ) -> str:
        data = asdict(self) | {
            "languages": self.languages,
            "worker": worker,
            "identity": identity,
            "origin": origin,
        }
        # Apply to new documents before page scripts. This is deliberately ordinary,
        # inspectable JS; no claims of undetectable native-function replacement.
        surfaces = (
            _surfaces()
            if any(
                (
                    self.canvas_noise,
                    self.webgl_noise,
                    self.audio_noise,
                    self.math_noise,
                    self.keyboard_policy != "native",
                    self.font_policy != "native",
                )
            )
            else ""
        )
        return r"""(() => {
          const p = PROFILE;
          // Replaced functions answer toString() like the ones they replace. A determined
          // script can still tell; a casual check (fn.toString(), fn.name) cannot.
          const describe = Function.prototype.toString;
          const natives = new WeakMap();
          const native = (replacement, original) => {
            if (typeof original === 'function') {
              natives.set(replacement, describe.call(original));
              Object.defineProperty(replacement, 'name', {value: original.name, configurable: true});
            }
            return replacement;
          };
          if (!natives.has(describe)) {
            const masked = new Proxy(describe, {
              apply: (target, self, args) =>
                natives.has(self) ? natives.get(self) : Reflect.apply(target, self, args),
            });
            natives.set(masked, describe.call(describe));
            Function.prototype.toString = masked;
          }
          const override = (obj, key, get) => {
            try {
              const before = Object.getOwnPropertyDescriptor(obj, key);
              Object.defineProperty(obj, key, {
                get: native(get, before?.get),
                set: before?.set,
                enumerable: before ? before.enumerable : true,
                configurable: true,
              });
            } catch {}
          };
          const navigatorProto = p.worker ? globalThis.WorkerNavigator?.prototype
                                          : globalThis.Navigator?.prototype;
          if (p.worker && navigatorProto) {
            if (p.identity) {
              if (navigator.userAgent !== p.identity.userAgent) {
                override(navigatorProto, 'userAgent', () => p.identity.userAgent);
                override(navigatorProto, 'appVersion',
                         () => p.identity.userAgent.replace(/^Mozilla\//,''));
              }
              if (navigator.platform !== p.identity.platform)
                override(navigatorProto, 'platform', () => p.identity.platform);
            }
            if (navigator.hardwareConcurrency !== p.hardware_concurrency)
              override(navigatorProto, 'hardwareConcurrency', () => p.hardware_concurrency);
            if (navigator.language !== p.locale)
              override(navigatorProto, 'language', () => p.locale);
            if (JSON.stringify([...navigator.languages]) !== JSON.stringify(p.languages)) {
              const languages = Object.freeze(p.languages);
              override(navigatorProto, 'languages', () => languages);
            }
          }
          // CDP supplies language and logical CPU count natively. Only use a JS
          // fallback for memory when the requested value actually differs.
          if (p.device_memory !== null && navigator.deviceMemory !== p.device_memory)
            override(navigatorProto, 'deviceMemory', () => p.device_memory);
          for (const type of ['WebGLRenderingContext', 'WebGL2RenderingContext']) {
            const proto = globalThis[type]?.prototype;
            if (!proto) continue;
            const original = proto.getParameter;
            proto.getParameter = native(function getParameter(parameter) {
              // Ask the real context first, preserving WebGL errors and receiver checks.
              const result = original.call(this, parameter);
              if (result === null) return result;
              if (parameter === 37445) return p.webgl_vendor;
              if (parameter === 37446) return p.webgl_renderer;
              return result;
            }, original);
          }
          SURFACES
        })();""".replace("SURFACES", surfaces).replace("PROFILE", json.dumps(data))


@lru_cache(maxsize=1)
def _surfaces() -> str:
    return files("leanpage").joinpath("scripts", "surfaces.js").read_text(encoding="utf-8")
