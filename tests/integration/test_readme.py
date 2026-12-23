"""PyPI link checks run on sanitized HTML, including renderer-generated anchors."""

import pytest

from scripts.check_readme import check_links


@pytest.mark.parametrize("url", ["LICENSE", "../guide", "/docs", "//example.org", "#setup", ""])
@pytest.mark.parametrize("tag,attr", [("a", "href"), ("img", "src")])
def test_relative_readme_url_fails(tag: str, attr: str, url: str) -> None:
    with pytest.raises(ValueError, match="absolute URL"):
        check_links(f'<{tag} {attr}="{url}">')


def test_only_generated_heading_permalink_is_exempt() -> None:
    heading = '<h2 id="user-content-start">'
    permalink = '<a href="#user-content-start" rel="nofollow"></a></h2>'
    check_links(heading + "Start" + permalink + '<a href="https://example.org/"><img src="https://example.org/diagram.png"></a>')
    with pytest.raises(ValueError, match="absolute URL"):
        check_links(heading + '<a href="#user-content-start" rel="nofollow">Start</a>' + permalink)
    with pytest.raises(ValueError, match="absolute URL"):
        check_links(heading + "Start" + permalink + '<a href="#user-content-start">Start</a>')
