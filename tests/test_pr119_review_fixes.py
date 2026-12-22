"""Follow-up regression tests from the Archon PR #119 review lenses."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "dev"))
import eval as eval_mod  # noqa: E402

from janus.core.config import JanusSettings  # noqa: E402
from tests.test_shell_scripts import (  # noqa: E402
    DEV,
    _base_env,
    _fake_curl,
    _git,
    _run,
    _setup_dogfood_fixture,
    _setup_monitor,
    _setup_watch,
    _write_exec,
    _write_telegram_profile,
)


class _StubS2:
    def __init__(self, output: str):
        self._output = output

    def generate_patch(self, prompt: str) -> str:
        return self._output


def test_eval_post_patch_green_timeout_returns_infra(monkeypatch):
    fixture = {
        "name": "timeout_fixture",
        "prompt": "fix add in mod.py: it subtracts instead of adding",
        "files": {"mod.py": "def add(a, b):\n    return a - b  # BUG\n"},
        "tests": {},
        "verify_command": "true",
    }
    patch = (
        "file: mod.py\n<<<<<<< SEARCH\n    return a - b  # BUG\n"
        "=======\n    return a + b\n>>>>>>> REPLACE"
    )
    monkeypatch.setattr(
        eval_mod, "LocalGenerativeEngine", lambda settings: _StubS2(patch)
    )

    def boom(root, python, verify, timeout_s=120):
        raise subprocess.TimeoutExpired(["pytest"], timeout_s)

    monkeypatch.setattr(eval_mod, "_tests_green", boom)
    row = eval_mod.run_fixture(
        fixture, "full", JanusSettings(s1_backend="mock"), sys.executable
    )
    assert row["outcome"] == "INFRA"
    assert "post-patch verification failed" in row["error"]


def test_eval_preflight_s1_http_unreachable_fails_before_rows():
    settings = JanusSettings(
        s1_backend="laya",
        s1_serve_url="http://127.0.0.1:1",
        s1_http_max_retries=0,
        s1_http_backoff_s=0.0,
    )
    err = eval_mod.preflight_s1(settings, ["full"])
    assert err is not None
    assert "System1" in err or "backend" in err.lower()


def test_hourly_watch_missing_log_is_unknown_not_complete(tmp_path):
    repo = tmp_path / "repo"
    (repo / "eval_corpus" / "external").mkdir(parents=True)
    (repo / "eval_corpus" / "external" / "fx1.json").write_text("{}")
    fakebin = tmp_path / "bin"
    fakebin.mkdir()
    _write_exec(
        fakebin / "ssh",
        "#!/usr/bin/env bash\n"
        "cmd=\"${@: -1}\"\n"
        "bash -c \"$cmd\"\n",
    )
    _write_exec(fakebin / "pgrep", "#!/usr/bin/env bash\nexit 1\n")
    curl_log = tmp_path / "curl.log"
    _fake_curl(fakebin, curl_log)
    crontab_file = tmp_path / "crontab.txt"
    crontab_file.write_text("0 * * * * /old/dev/hourly_watch.sh\n")
    _write_exec(
        fakebin / "crontab",
        "#!/usr/bin/env bash\n"
        f'f="{crontab_file}"\n'
        "if [ \"${1:-}\" = \"-l\" ]; then cat \"$f\"\n"
        "elif [ \"${1:-}\" = \"-\" ]; then cat > \"$f\"\n"
        "else exit 2; fi\n",
    )
    env = _base_env(tmp_path, fakebin)
    env["PI_TELEGRAM_PROFILE"] = str(_write_telegram_profile(tmp_path))
    env.update(
        {
            "JANUS_REPO_ROOT": str(repo),
            "JANUS_REMOTE_HOST": "fakehost",
            "JANUS_REMOTE_ROOT": str(tmp_path / "no-such-remote"),
        }
    )
    # pgrep eval must also return 0 so completion would trigger if rows were 0.
    _write_exec(
        fakebin / "ssh",
        "#!/usr/bin/env bash\n"
        "cmd=\"${@: -1}\"\n"
        "case \"$cmd\" in\n"
        "  *dev/eval.py*) echo 0 ;;\n"
        "  *) bash -c \"$cmd\" ;;\n"
        "esac\n",
    )
    _run(["bash", str(DEV / "hourly_watch.sh")], env=env)
    assert "hourly_watch.sh" in crontab_file.read_text()
    assert "both janus runs complete" not in curl_log.read_text()


def test_hourly_watch_keeps_cron_when_completion_notify_fails(tmp_path):
    ssh_script = (
        "#!/usr/bin/env bash\n"
        "cmd=\"${@: -1}\"\n"
        "case \"$cmd\" in\n"
        "  *fresh-rank2-full.log*) echo 23 ;;\n"
        "  *dev/eval.py*) echo 0 ;;\n"
        "  *) exit 255 ;;\n"
        "esac\n"
    )
    crontab_file, _curl_log, env = _setup_watch(tmp_path, ssh_script)
    fake_curl_fail = Path(env["PATH"].split(":")[0]) / "curl"
    _write_exec(fake_curl_fail, "#!/usr/bin/env bash\nexit 7\n")
    proc = _run(["bash", str(DEV / "hourly_watch.sh")], env=env, check=False)
    assert proc.returncode != 0
    assert "hourly_watch.sh" in crontab_file.read_text()
    assert "completion notification failed" in proc.stderr


def test_janus_monitor_summary_ssh_failure_keeps_eval_state(tmp_path):
    ssh_script = (
        "#!/usr/bin/env bash\n"
        "cmd=\"${@: -1}\"\n"
        "case \"$cmd\" in\n"
        "  *dev/eval.py*) echo 0; exit 0 ;;\n"
        "  *fresh-rank2-full.md*) exit 255 ;;\n"
        "  *) exit 255 ;;\n"
        "esac\n"
    )
    _repo, state, curl_log, env = _setup_monitor(tmp_path, ssh_script)
    proc = _run(["bash", str(DEV / "janus_monitor.sh")], env=env)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(state.read_text()).get("eval_alive") == "1"
    assert not curl_log.exists() or "died mid-run" not in curl_log.read_text()


def test_janus_monitor_rescue_sentinel_survives_ssh_stderr(tmp_path):
    ssh_script = (
        "#!/usr/bin/env bash\n"
        "cmd=\"${@: -1}\"\n"
        "case \"$cmd\" in\n"
        "  *merge*|*fetch*) echo 'Warning: Permanently added' >&2; printf 'SSH_OK\\n'; exit 1 ;;\n"
        "  *) exit 255 ;;\n"
        "esac\n"
    )
    _repo, state, curl_log, env = _setup_monitor(tmp_path, ssh_script)
    state.write_text(json.dumps({"eval_alive": "0"}))
    proc = _run(["bash", str(DEV / "janus_monitor.sh")], env=env)
    assert proc.returncode == 0, proc.stderr
    data = json.loads(state.read_text())
    assert data.get("laptop_git_frozen") == "1"
    assert "laptop git rescue failed" in curl_log.read_text()


def test_janus_monitor_local_rescue_failure_alerts(tmp_path):
    repo = tmp_path / "repo"
    (repo / "logs").mkdir(parents=True)
    (repo / "eval_corpus" / "external").mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    (repo / "a.txt").write_text("x\n")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-qm", "init")
    _git(repo, "checkout", "-q", "-b", "feature")

    fakebin = tmp_path / "bin"
    fakebin.mkdir()
    _write_exec(fakebin / "ssh", "#!/usr/bin/env bash\nexit 255\n")
    curl_log = tmp_path / "curl.log"
    _fake_curl(fakebin, curl_log)
    env = _base_env(tmp_path, fakebin)
    env["PI_TELEGRAM_PROFILE"] = str(_write_telegram_profile(tmp_path))
    env.update(
        {
            "JANUS_REPO_ROOT": str(repo),
            "JANUS_REMOTE_HOST": "fakehost",
            "JANUS_REMOTE_ROOT": "/remote/janus",
        }
    )
    proc = _run(["bash", str(DEV / "janus_monitor.sh")], env=env)
    assert proc.returncode == 0, proc.stderr
    state = json.loads((repo / "logs" / "monitor-state.json").read_text())
    assert state.get("local_rescue_failed") == "1"
    assert "could not auto-return" in curl_log.read_text()


def test_dogfood_report_warns_when_gh_pr_create_fails(tmp_path):
    repo, _bare, _remote, _new_ledger, _gh_log, _curl_log, env = (
        _setup_dogfood_fixture(tmp_path, branch="main", dirty=False)
    )
    fakebin = Path(env["PATH"].split(":")[0])
    _write_exec(
        fakebin / "gh",
        "#!/usr/bin/env bash\n"
        "case \"${1:-} ${2:-}\" in\n"
        "  \"pr list\") exit 0 ;;\n"
        "  \"pr create\") echo 'gh: auth failed' >&2; exit 1 ;;\n"
        "  *) exit 0 ;;\n"
        "esac\n",
    )
    proc = _run(["bash", str(DEV / "dogfood_report.sh")], env=env)
    assert proc.returncode == 0
    assert "WARN gh pr create failed" in proc.stderr


def test_dogfood_report_warns_when_scp_fetch_fails(tmp_path):
    _repo, _bare, _remote, _new_ledger, _gh_log, _curl_log, env = (
        _setup_dogfood_fixture(tmp_path, branch="main", dirty=False)
    )
    fakebin = Path(env["PATH"].split(":")[0])
    _write_exec(
        fakebin / "scp",
        "#!/usr/bin/env bash\n"
        "while [ \"${1:-}\" = \"-q\" ]; do shift; done\n"
        "src=\"$1\"; dst=\"$2\"\n"
        "case \"$src\" in *eval_ledger.json) exit 1 ;; esac\n"
        "src=\"${src#*:}\"\n"
        "cp \"$src\" \"$dst\"\n",
    )
    proc = _run(["bash", str(DEV / "dogfood_report.sh")], env=env)
    assert proc.returncode == 0
    assert "WARN could not fetch remote eval_ledger.json" in proc.stderr


def test_hourly_watch_http_error_without_fail_flag_would_remove_cron(tmp_path):
    ssh_script = (
        "#!/usr/bin/env bash\n"
        "cmd=\"${@: -1}\"\n"
        "case \"$cmd\" in\n"
        "  *fresh-rank2-full.log*) echo 23 ;;\n"
        "  *dev/eval.py*) echo 0 ;;\n"
        "  *) exit 255 ;;\n"
        "esac\n"
    )
    crontab_file, _curl_log, env = _setup_watch(tmp_path, ssh_script)
    fakebin = Path(env["PATH"].split(":")[0])
    args_log = tmp_path / "curl_args.log"
    _write_exec(
        fakebin / "curl",
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$*" >> "{args_log}"\n'
        "case \" $* \" in *-f*) exit 22 ;; *) exit 0 ;; esac\n",
    )
    proc = _run(["bash", str(DEV / "hourly_watch.sh")], env=env, check=False)
    assert proc.returncode != 0
    assert "hourly_watch.sh" in crontab_file.read_text()
    assert "-fsS" in args_log.read_text()


def test_hourly_watch_crontab_removal_failure_is_reported(tmp_path):
    ssh_script = (
        "#!/usr/bin/env bash\n"
        "cmd=\"${@: -1}\"\n"
        "case \"$cmd\" in\n"
        "  *fresh-rank2-full.log*) echo 23 ;;\n"
        "  *dev/eval.py*) echo 0 ;;\n"
        "  *) exit 255 ;;\n"
        "esac\n"
    )
    _crontab_file, _curl_log, env = _setup_watch(tmp_path, ssh_script)
    fakebin = Path(env["PATH"].split(":")[0])
    _write_exec(
        fakebin / "crontab",
        "#!/usr/bin/env bash\n"
        "if [ \"${1:-}\" = \"-l\" ]; then echo '0 * * * * /old/dev/hourly_watch.sh'; exit 0; fi\n"
        "exit 1\n",
    )
    proc = _run(["bash", str(DEV / "hourly_watch.sh")], env=env, check=False)
    assert proc.returncode != 0
    assert "could not remove cron entry" in proc.stderr


def test_janus_monitor_clears_local_rescue_flag_when_on_main(tmp_path):
    repo = tmp_path / "repo"
    (repo / "logs").mkdir(parents=True)
    (repo / "eval_corpus" / "external").mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    (repo / "a.txt").write_text("x\n")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-qm", "init")
    (repo / "logs" / "monitor-state.json").write_text(
        json.dumps({"eval_alive": "0", "local_rescue_failed": "1"})
    )
    fakebin = tmp_path / "bin"
    fakebin.mkdir()
    _write_exec(fakebin / "ssh", "#!/usr/bin/env bash\nexit 255\n")
    _fake_curl(fakebin, tmp_path / "curl.log")
    env = _base_env(tmp_path, fakebin)
    env["PI_TELEGRAM_PROFILE"] = str(_write_telegram_profile(tmp_path))
    env.update(
        {
            "JANUS_REPO_ROOT": str(repo),
            "JANUS_REMOTE_HOST": "fakehost",
            "JANUS_REMOTE_ROOT": "/remote/janus",
        }
    )
    proc = _run(["bash", str(DEV / "janus_monitor.sh")], env=env)
    assert proc.returncode == 0, proc.stderr
    state = json.loads((repo / "logs" / "monitor-state.json").read_text())
    assert state.get("local_rescue_failed") == "0"


def test_janus_monitor_keeps_eval_state_when_alert_delivery_fails(tmp_path):
    ssh_script = (
        "#!/usr/bin/env bash\n"
        "cmd=\"${@: -1}\"\n"
        "case \"$cmd\" in\n"
        "  *dev/eval.py*) echo 0 ;;\n"
        "  *fresh-rank2-full.md*) echo 0 ;;\n"
        "  *) exit 255 ;;\n"
        "esac\n"
    )
    _repo, state, _curl_log, env = _setup_monitor(tmp_path, ssh_script)
    fakebin = Path(env["PATH"].split(":")[0])
    _write_exec(fakebin / "curl", "#!/usr/bin/env bash\nexit 7\n")
    proc = _run(["bash", str(DEV / "janus_monitor.sh")], env=env)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(state.read_text()).get("eval_alive") == "1"


def test_eval_preflight_rejects_malformed_http_answers(monkeypatch):
    class BadEngine:
        def _predict_http(self, state, questions):
            return {}

    monkeypatch.setattr(eval_mod, "_construct_laya_s1", lambda settings: BadEngine())
    settings = JanusSettings(s1_backend="laya", s1_serve_url="http://s1.invalid")
    err = eval_mod.preflight_s1(settings, ["full"])
    assert err is not None
    assert "malformed" in err.lower()


def test_eval_honors_verify_timeout_setting(monkeypatch):
    fixture = {
        "name": "green_fixture",
        "prompt": "fix add in mod.py: it subtracts instead of adding",
        "files": {"mod.py": "def add(a, b):\n    return a - b  # BUG\n"},
        "tests": {},
        "verify_command": "true",
    }
    patch = (
        "file: mod.py\n<<<<<<< SEARCH\n    return a - b  # BUG\n"
        "=======\n    return a + b\n>>>>>>> REPLACE"
    )
    monkeypatch.setattr(
        eval_mod, "LocalGenerativeEngine", lambda settings: _StubS2(patch)
    )
    seen: list[float] = []

    def green(root, python, verify, timeout_s=120):
        seen.append(timeout_s)
        return True

    monkeypatch.setattr(eval_mod, "_tests_green", green)
    settings = JanusSettings(s1_backend="mock", verify_timeout_s=321.0)
    row = eval_mod.run_fixture(fixture, "full", settings, sys.executable)
    assert row["outcome"] == "PASSED"
    assert seen == [321.0]
