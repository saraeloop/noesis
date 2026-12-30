"""Recovery decisions must depend on the exact public file inventory."""

import io
import json
from unittest.mock import Mock
from urllib.error import HTTPError

import pytest

from scripts import check_release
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


EXPECTED = {
    "noesis_core-1.1.16-py3-none-any.whl": "abc",
    "noesis_core-1.1.16.tar.gz": "def",
}
WHEEL, SOURCE = EXPECTED


def simple_response(*files, name="noesis-core"):
    return io.BytesIO(json.dumps({"name": name, "files": files}).encode())


def simple_file(filename, *, digest=None, yanked=False):
    return {"filename": filename, "hashes": {"sha256": digest or EXPECTED[filename]}, "yanked": yanked}


def test_simple_index_reads_exact_candidate_only(monkeypatch):
    old = {"filename": "noesis_core-1.1.15.tar.gz", "hashes": {"sha256": "old"}}
    fetch = Mock(return_value=simple_response(old, simple_file(WHEEL)))
    monkeypatch.setattr(check_release, "urlopen", fetch)
    assert check_release.simple_missing(EXPECTED) == {SOURCE}
    request = fetch.call_args.args[0]
    assert request.full_url == "https://pypi.org/simple/noesis-core/"
    assert request.get_header("Accept") == "application/vnd.pypi.simple.v1+json"
    assert request.get_header("Cache-control") == "no-cache"


def test_simple_index_delayed_visibility(monkeypatch):
    fetch = Mock(side_effect=[
        simple_response(),
        simple_response(simple_file(WHEEL)),
        simple_response(simple_file(WHEEL), simple_file(SOURCE)),
    ])
    sleep = Mock()
    monkeypatch.setattr(check_release, "urlopen", fetch)
    monkeypatch.setattr(check_release.time, "sleep", sleep)
    check_release.wait_for_simple_index(EXPECTED)
    assert fetch.call_count == 3
    assert sleep.call_count == 2


def test_simple_index_initial_404(monkeypatch):
    error = HTTPError("https://pypi.org/simple/noesis-core/", 404, "Not Found", {}, None)
    monkeypatch.setattr(check_release, "urlopen", Mock(side_effect=error))
    assert check_release.simple_missing(EXPECTED) == set(EXPECTED)


@pytest.mark.parametrize("files", [
    [simple_file(WHEEL, digest="wrong")],
    [simple_file(WHEEL, yanked=True)],
    [simple_file(WHEEL, yanked="")],
    [simple_file(WHEEL), simple_file(WHEEL)],
])
def test_simple_index_conflict_stops_immediately(monkeypatch, files):
    fetch = Mock(return_value=simple_response(*files))
    sleep = Mock()
    monkeypatch.setattr(check_release, "urlopen", fetch)
    monkeypatch.setattr(check_release.time, "sleep", sleep)
    with pytest.raises(ValueError, match="Conflicting PyPI artifact"):
        check_release.wait_for_simple_index(EXPECTED)
    assert fetch.call_count == 1
    sleep.assert_not_called()


def test_simple_index_wrong_project(monkeypatch):
    monkeypatch.setattr(check_release, "urlopen", Mock(return_value=simple_response(name="other")))
    with pytest.raises(ValueError, match="Wrong project"):
        check_release.simple_missing(EXPECTED)


def test_simple_index_timeout_is_bounded(monkeypatch):
    check = Mock(return_value={SOURCE})
    sleep = Mock()
    monkeypatch.setattr(check_release, "simple_missing", check)
    monkeypatch.setattr(check_release.time, "sleep", sleep)
    with pytest.raises(RuntimeError, match="Simple index did not serve"):
        check_release.wait_for_simple_index(EXPECTED)
    assert check.call_count == 18
    assert sleep.call_count == 17


def test_verify_waits_for_simple_index_after_public_bytes(monkeypatch):
    expected = {WHEEL: check_release.sha256(b"wheel").hexdigest(), SOURCE: check_release.sha256(b"source").hexdigest()}
    records = [
        {"filename": filename, "digests": {"sha256": digest}, "yanked": False,
         "url": f"https://files.pythonhosted.org/{filename}"}
        for filename, digest in expected.items()
    ]
    monkeypatch.setattr(check_release, "distributions", Mock(return_value=expected))
    monkeypatch.setattr(check_release, "index", Mock(return_value=records))
    download = Mock(side_effect=[io.BytesIO(b"wheel"), io.BytesIO(b"source")])
    monkeypatch.setattr(check_release, "urlopen", download)

    def wait(files):
        assert files == expected
        assert download.call_count == 2

    wait_for_index = Mock(side_effect=wait)
    monkeypatch.setattr(check_release, "wait_for_simple_index", wait_for_index)
    monkeypatch.setattr("sys.argv", ["check_release.py", "verify", "1.1.16"])
    check_release.main()
    wait_for_index.assert_called_once_with(expected)


def test_simple_index_non_404_fails_without_waiting(monkeypatch):
    error = HTTPError("https://pypi.org/simple/noesis-core/", 503, "Unavailable", {}, None)
    fetch = Mock(side_effect=error)
    sleep = Mock()
    monkeypatch.setattr(check_release, "urlopen", fetch)
    monkeypatch.setattr(check_release.time, "sleep", sleep)
    with pytest.raises(HTTPError):
        check_release.wait_for_simple_index(EXPECTED)
    assert fetch.call_count == 1
    sleep.assert_not_called()


def test_verify_rejects_mismatched_download_before_index_wait(monkeypatch):
    expected = {WHEEL: check_release.sha256(b"wheel").hexdigest(), SOURCE: check_release.sha256(b"source").hexdigest()}
    records = [
        {"filename": filename, "digests": {"sha256": digest}, "yanked": False,
         "url": f"https://files.pythonhosted.org/{filename}"}
        for filename, digest in expected.items()
    ]
    monkeypatch.setattr(check_release, "distributions", Mock(return_value=expected))
    monkeypatch.setattr(check_release, "index", Mock(return_value=records))
    monkeypatch.setattr(check_release, "urlopen", Mock(return_value=io.BytesIO(b"wrong")))
    wait_for_index = Mock()
    monkeypatch.setattr(check_release, "wait_for_simple_index", wait_for_index)
    monkeypatch.setattr("sys.argv", ["check_release.py", "verify", "1.1.16"])
    with pytest.raises(ValueError, match="Published bytes differ"):
        check_release.main()
    wait_for_index.assert_not_called()
