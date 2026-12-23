"""Check the Markdown description that PyPI receives from a built wheel."""

from email.parser import Parser
from html.parser import HTMLParser
from pathlib import Path
import re
import sys
from urllib.parse import urlsplit
from zipfile import ZipFile


class ProjectLinks(HTMLParser):
    """Reject links that would resolve against the PyPI project page."""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        for attr in ("href", "src"):
            if attr not in attributes:
                continue
            value = attributes[attr] or ""
            url = urlsplit(value)
            if url.scheme not in ("http", "https") or not url.hostname:
                raise ValueError(f"Expected an absolute URL in README.md, found {attr}={value!r}")


def check_links(html: str) -> None:
    # GFM adds one empty permalink at the end of each heading. Keep links
    # authored inside the heading, even if they point at the same fragment.
    permalink = r'<a href="#user-content-[^"]+" rel="nofollow"></a>(?=</h[1-6]>)'
    links = ProjectLinks()
    links.feed(re.sub(permalink, "", html))
    links.close()


def check_readme(wheel: Path) -> None:
    from readme_renderer.markdown import render

    with ZipFile(wheel) as archive:
        (metadata,) = (name for name in archive.namelist() if name.endswith(".dist-info/METADATA"))
        message = Parser().parsestr(archive.read(metadata).decode("utf-8"))
    if message["Description-Content-Type"] != "text/markdown":
        raise ValueError("Expected a Markdown project description")
    html = render(message.get_payload())
    if not html:
        raise ValueError("PyPI could not render the project description")
    check_links(html)


if __name__ == "__main__":
    check_readme(Path(sys.argv[1]))
