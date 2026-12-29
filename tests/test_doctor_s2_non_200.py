"""Acceptance tests for `janus doctor` System 2 endpoint status handling."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

import janus.cli as cli

runner = CliRunner()


class _Resp:
    def __init__(self, status_code: int, payload: dict[str, Any]) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self) -> dict[str, Any]:
        return self._payload


def _invoke_doctor(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("JANUS_S1_BACKEND", "mock")
    monkeypatch.delenv("JANUS_S1_SERVE_URL", raising=False)
    return runner.invoke(
        cli.app,
        [
            "doctor",
            "--root",
            str(tmp_path),
            "--s1-backend",
            "mock",
            "--s2-url",
            "http://stub/v1",
        ],
    )


def _system2_section(output: str) -> str:
    lines = output.splitlines()
    start = next((i for i, line in enumerate(lines) if "system2 endpoint" in line), None)
    assert start is not None, output
    end = next(
        (i for i, line in enumerate(lines) if i > start and "repo map" in line),
        start + 1,
    )
    return "\n".join(lines[start:end])


@pytest.mark.parametrize(
    ("status", "payload"),
    [
        (503, {"error": "unavailable"}),
        (404, {"detail": "Not Found"}),
        (401, {"error": "unauthorized"}),
    ],
)
def test_doctor_reports_non_200_s2_response_as_error(
    monkeypatch, tmp_path: Path, status: int, payload: dict[str, Any]
):
    monkeypatch.setattr(httpx, "get", lambda url, timeout=0.0: _Resp(status, payload))
    result = _invoke_doctor(monkeypatch, tmp_path)
    assert result.exit_code == 0, result.output
    section = _system2_section(result.output)
    assert "❌" in section
    assert str(status) in section


def test_doctor_reports_200_empty_models_as_ok(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(httpx, "get", lambda url, timeout=0.0: _Resp(200, {"data": []}))
    result = _invoke_doctor(monkeypatch, tmp_path)
    assert result.exit_code == 0, result.output
    section = _system2_section(result.output)
    assert "✅" in section
    assert "no models listed" in section
    assert "❌" not in section
    assert "system1 (mock)" in result.output
    assert "repo map" in result.output


def test_doctor_reports_s2_transport_error(monkeypatch, tmp_path: Path):
    def boom(url: str, timeout: float = 0.0):
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(httpx, "get", boom)
    result = _invoke_doctor(monkeypatch, tmp_path)
    assert result.exit_code == 0, result.output
    section = _system2_section(result.output)
    assert "❌" in section
    assert "connection refused" in section
