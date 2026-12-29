"""Acceptance: `janus doctor --json` prints one JSON object with the three checks."""

import json

import httpx
from typer.testing import CliRunner

from janus.cli import app


class _FakeResponse:
    status_code = 200

    def json(self):
        return {"data": [{"id": "stub-model"}]}


def test_doctor_json_emits_machine_readable_checks(monkeypatch, tmp_path):
    monkeypatch.setattr(httpx, "get", lambda *a, **k: _FakeResponse())
    result = CliRunner().invoke(
        app,
        ["doctor", "--json", "--s1-backend", "mock", "--root", str(tmp_path)],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert set(payload) == {"system1", "system2", "repo_map"}
    for key, check in payload.items():
        assert isinstance(check["ok"], bool), key
        assert isinstance(check["detail"], str) and check["detail"], key
    assert payload["system2"]["ok"] is True
