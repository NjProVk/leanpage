import sys
from dataclasses import dataclass
from pathlib import Path
from xml.etree.ElementTree import Element, SubElement, tostring


@dataclass(frozen=True)
class FontPreferences:
    """Native process-level Fontconfig preferences on Linux, using caller-provided fonts."""

    directories: tuple[str | Path, ...] = ()
    sans_serif: tuple[str, ...] = ()
    serif: tuple[str, ...] = ()
    monospace: tuple[str, ...] = ()
    emoji: tuple[str, ...] = ()

    def validate(self) -> None:
        if not sys.platform.startswith("linux"):
            raise NotImplementedError(
                "Per-process native font preferences require Linux/Fontconfig. "
                "Windows DirectWrite/macOS fonts cannot be isolated with this option."
            )
        for directory in self.directories:
            if not Path(directory).expanduser().is_dir():
                raise ValueError("Each font directory must exist")

    def to_xml(self, cache: Path) -> str:
        root = Element("fontconfig")
        if self.directories:
            for directory in self.directories:
                SubElement(root, "dir").text = str(Path(directory).expanduser().resolve())
        else:
            SubElement(root, "include", {"ignore_missing": "yes"}).text = "/etc/fonts/fonts.conf"
        SubElement(root, "cachedir").text = str(cache.resolve())
        for family, preferred in (
            ("sans-serif", self.sans_serif),
            ("serif", self.serif),
            ("monospace", self.monospace),
            ("emoji", self.emoji),
        ):
            if preferred:
                alias = SubElement(root, "alias")
                SubElement(alias, "family").text = family
                preference = SubElement(alias, "prefer")
                for name in preferred:
                    SubElement(preference, "family").text = name
        return '<?xml version="1.0"?>\n' + tostring(root, encoding="unicode")

    def environment(self, profile: Path) -> dict[str, str]:
        self.validate()
        cache = profile / "font-cache"
        cache.mkdir()
        config = profile / "fonts.conf"
        config.write_text(self.to_xml(cache), encoding="utf-8")
        return {"FONTCONFIG_FILE": str(config), "FONTCONFIG_PATH": str(profile)}
