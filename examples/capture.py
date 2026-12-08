"""One page load, four results: HTML, a script's value, a screenshot and a PDF.

python examples/capture.py https://example.com
"""

import sys
from pathlib import Path

from leanpage import Session

if __name__ == "__main__":
    url = sys.argv[1] if len(sys.argv) > 1 else "https://example.com"
    with Session(viewport=(1280, 800)) as session:
        response = session.get(
            url,
            evaluate="({title: document.title, links: document.links.length})",
            screenshot="full",
            pdf=True,
        )
    Path("page.html").write_text(response.text, encoding="utf-8")
    Path("page.png").write_bytes(response.screenshot)
    Path("page.pdf").write_bytes(response.pdf)
    print(f"HTTP {response.status_code}: {response.result}")
    print("wrote page.html, page.png, page.pdf")
