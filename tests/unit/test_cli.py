"""Unit tests for the `mem` CLI entry point."""

import pytest

from mcpmemory import __version__
from mcpmemory.client.cli import main


def test_cli_version_prints_package_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc_info:
        main(["--version"])

    assert exc_info.value.code == 0
    captured = capsys.readouterr()
    assert f"mem {__version__}" in captured.out


def test_cli_without_arguments_prints_help_and_returns_2(
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_code = main([])

    assert exit_code == 2
    captured = capsys.readouterr()
    assert "usage: mem" in captured.out


def test_cli_rejects_unknown_command() -> None:
    with pytest.raises(SystemExit) as exc_info:
        main(["nonexistent-command"])

    assert exc_info.value.code == 2
