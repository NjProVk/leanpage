"""MkDocs hooks for the documentation site (mkdocs.yml): README.md is the home page, and
links that leave docs/ point at the files on GitHub.

The README links to the documentation by full addresses, of the site or of the files on
GitHub, so that they work on PyPI; on the site they become links between its own pages.
"""

import re
from pathlib import Path

from mkdocs.structure.files import File

REPOSITORY = "https://github.com/NjProVk/leanpage/blob/main/"
_OWN_PAGES = re.compile(
    r"\]\(https://github\.com/NjProVk/leanpage/blob/main/docs/([\w.-]+\.md)(#[^)\s]*)?\)"
)
_SITE_PAGES = re.compile(r"\]\(https://njprovk\.github\.io/leanpage/([\w-]+)/(#[^)\s]*)?\)")
_OUTSIDE = re.compile(r"\]\(\.\./([^)\s]+)\)")


def on_files(files, config):
    readme = Path(config.config_file_path).parent / "README.md"
    files.append(File.generated(config, "index.md", content=readme.read_text(encoding="utf-8")))
    return files


def on_page_markdown(markdown, page, config, files):
    markdown = _OWN_PAGES.sub(lambda found: f"]({found[1]}{found[2] or ''})", markdown)
    markdown = _SITE_PAGES.sub(lambda found: f"]({found[1]}.md{found[2] or ''})", markdown)
    return _OUTSIDE.sub(lambda found: f"]({REPOSITORY}{found[1]})", markdown)
