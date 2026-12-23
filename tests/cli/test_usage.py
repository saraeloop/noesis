from __future__ import annotations

import pytest

from noesis import __version__
from noesis.cli import main


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["veiw"], "Error: No such command 'veiw'. Did you mean 'view'?\nTry 'noesis --help' for help.\n"),
        (["neww"], "Error: No such command 'neww'.\nTry 'noesis --help' for help.\n"),
        (["new'"], "Error: No such command \"new'\".\nTry 'noesis --help' for help.\n"),
        (["vew"], "Error: No such command 'vew'. Did you mean 'view'?\nTry 'noesis --help' for help.\n"),
        (["view"], "Error: Missing argument 'episode_id'.\nTry 'noesis view --help' for help.\n"),
        (["view", "--bad"], "Error: No such option: --bad\nTry 'noesis view --help' for help.\n"),
    ],
)
def test_usage_errors(argv: list[str], expected: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(argv) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == expected


def test_version_flag_does_not_open_session(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr("noesis.cli.__main__.build_context", lambda *a, **kw: pytest.fail("opened session"))
    assert main(["--version"]) == 0
    captured = capsys.readouterr()
    assert captured.out == f"Noesis {__version__}\n"
    assert captured.err == ""


def test_debug_is_opt_in(capsys: pytest.CaptureFixture[str]) -> None:
    for argv in (["--debug", "view"], ["--debug", "--bad"]):
        assert main(argv) == 2
        assert "Traceback" in capsys.readouterr().err
    assert main(["view", "--", "--debug", "extra"]) == 2
    assert "Traceback" not in capsys.readouterr().err
    assert main(["run", "--json"]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Traceback" not in captured.err
    assert "noesis run --help" in captured.err
