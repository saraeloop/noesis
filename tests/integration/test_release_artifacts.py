"""Recovery decisions must depend on the exact public file inventory."""

import pytest

from scripts.check_release import missing


def test_publication_recovery():
    expected = {"wheel": "abc", "source": "def"}
    wheel = {"filename": "wheel", "digests": {"sha256": "abc"}, "yanked": False}
    source = {"filename": "source", "digests": {"sha256": "def"}, "yanked": False}
    assert missing(expected, []) == set(expected)
    assert missing(expected, [wheel]) == {"source"}
    assert missing(expected, [source]) == {"wheel"}
    assert missing(expected, [wheel, source]) == set()
    for invalid in (
        [dict(wheel, yanked=True)], [dict(source, filename="foreign")],
        [dict(wheel, digests={"sha256": "different"})], [source, source],
    ):
        with pytest.raises(ValueError):
            missing(expected, invalid)
