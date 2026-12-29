"""Acceptance: `janus --version` prints the installed package version and exits 0."""

from importlib.metadata import PackageNotFoundError, version

from typer.testing import CliRunner

from janus.cli import app


def test_version_flag_prints_package_version():
    result = CliRunner().invoke(app, ["--version"])
    assert result.exit_code == 0, result.output
    assert "janus" in result.output.lower()
    try:
        expected = version("janus-code")
    except PackageNotFoundError:
        expected = None
    if expected:
        assert expected in result.output
