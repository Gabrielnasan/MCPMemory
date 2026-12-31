"""Unit tests for v1.0.0 release metadata, GHCR/PyPI workflow and benchmark helpers (F14)."""

import importlib.util
import sys
import tomllib
from pathlib import Path

import pytest

from mcpmemory import __version__


def _load_benchmark_module() -> object:
    script_path = Path("scripts/benchmark_vps_1vcpu_1gb.py").resolve()
    spec = importlib.util.spec_from_file_location("benchmark_vps_1vcpu_1gb", script_path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_package_version_is_1_0_0_and_matches_pyproject() -> None:
    pyproject = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))
    project = pyproject["project"]
    assert project["version"] == "1.0.0"
    assert __version__ == "1.0.0"
    assert "Repository" in project["urls"]
    assert "Changelog" in project["urls"]


def test_release_workflow_covers_pypi_ghcr_and_github_release() -> None:
    workflow = Path(".github/workflows/release.yml").read_text(encoding="utf-8")
    for token in (
        "v*.*.*",
        "uv build",
        "SHA256SUMS.txt",
        "ghcr.io",
        "pypa/gh-action-pypi-publish@release/v1",
        "id-token: write",
        "softprops/action-gh-release@v2",
    ):
        assert token in workflow


def test_compose_has_ghcr_image_and_fits_1gb_budget() -> None:
    compose = Path("compose.yaml").read_text(encoding="utf-8")
    assert "ghcr.io/gabrielnasan/mcpmemory:1.0.0" in compose
    assert "mem_limit: 320m" in compose
    assert "mem_limit: 256m" in compose
    assert "mem_limit: 96m" in compose
    assert 320 + 256 + 96 < 1024


def test_benchmark_helpers_parse_memory_percentiles_and_budget() -> None:
    bench = _load_benchmark_module()
    assert bench.compute_percentile([], 95.0) == 0.0  # type: ignore[attr-defined]
    assert bench.compute_percentile([10.0, 20.0, 30.0, 40.0], 50.0) == 20.0  # type: ignore[attr-defined]
    assert bench.compute_percentile([10.0, 20.0, 30.0, 40.0], 95.0) == 40.0  # type: ignore[attr-defined]
    assert bench.parse_docker_mem_mib("42.5MiB") == 42.5  # type: ignore[attr-defined]
    assert bench.parse_docker_mem_mib("1GiB") == 1024.0  # type: ignore[attr-defined]
    with pytest.raises(ValueError, match="Unrecognized"):
        bench.parse_docker_mem_mib("oops")  # type: ignore[attr-defined]

    ok = bench.evaluate_budget(  # type: ignore[attr-defined]
        [
            {"service": "db", "mem_mib": 120.0, "oom_killed": False},
            {"service": "api", "mem_mib": 80.0, "oom_killed": False},
            {"service": "caddy", "mem_mib": 25.0, "oom_killed": False},
        ],
        budget_mib=1024.0,
        error_count=0,
    )
    assert ok.passed is True
    assert ok.total_mem_mib == 225.0

    bad = bench.evaluate_budget(  # type: ignore[attr-defined]
        [{"service": "api", "mem_mib": 100.0, "oom_killed": True}],
        budget_mib=1024.0,
        error_count=0,
    )
    assert bad.passed is False
