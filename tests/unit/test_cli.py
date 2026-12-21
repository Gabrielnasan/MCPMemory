"""Unit tests for the `mem` CLI entry point."""

import subprocess
import sys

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


def test_cli_import_does_not_load_server_dependencies() -> None:
    script = (
        "import sys\n"
        "import mcpmemory\n"
        "from mcpmemory.client.cli import main\n"
        "assert main.__name__ == 'main'\n"
        "forbidden = ('fastapi', 'sqlalchemy', 'psycopg', 'alembic')\n"
        "loaded = [mod for mod in forbidden if mod in sys.modules]\n"
        "assert not loaded, f'Server dependencies loaded by CLI: {loaded}'\n"
        "try:\n"
        "    main(['--version'])\n"
        "except SystemExit as exc:\n"
        "    assert exc.code == 0, exc.code\n"
    )
    result = subprocess.run(  # noqa: S603 - fixed literal code executed with current interpreter
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert f"mem {__version__}" in result.stdout
