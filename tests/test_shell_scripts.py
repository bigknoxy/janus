"""Shell-level verification for #103 (dogfood_report git safety) and #113
(install_cron logs dir, infra monitor portability and false-alarm guards)."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
DEV = REPO_ROOT / "dev"


def _write_exec(path: Path, body: str) -> Path:
    path.write_text(body)
    path.chmod(0o755)
    return path


def _run(cmd, cwd=None, env=None, check=True):
    return subprocess.run(
        cmd,
        cwd=cwd,
        env=env,
        text=True,
        capture_output=True,
        check=check,
    )


def _git(cwd, *args):
    return _run(["git", *args], cwd=cwd).stdout.strip()


def _base_env(tmp_path: Path, fakebin: Path) -> dict:
    env = os.environ.copy()
    env["PATH"] = f"{fakebin}:{env['PATH']}"
    env["HOME"] = str(tmp_path / "home")
    Path(env["HOME"]).mkdir(parents=True, exist_ok=True)
    env["PI_TELEGRAM_PROFILE"] = str(tmp_path / "no-telegram.json")
    return env


def _write_telegram_profile(tmp_path: Path) -> Path:
    profile = tmp_path / "telegram.json"
    profile.write_text(
        json.dumps(
            {
                "profiles": {
                    "default": {"botToken": "test-token", "allowedUserId": "12345"}
                }
            }
        )
    )
    return profile


def _fake_curl(fakebin: Path, log_path: Path) -> None:
    _write_exec(
        fakebin / "curl",
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$*" >> "{log_path}"\n'
        "exit 0\n",
    )


def _fake_ssh_exec(fakebin: Path, remote_dir: Path | None = None) -> None:
    """Fake ssh that runs the remote command locally (for dogfood_report)."""
    _write_exec(
        fakebin / "ssh",
        "#!/usr/bin/env bash\n"
        "args=(\"$@\")\n"
        "i=0\n"
        "while [ $i -lt ${#args[@]} ]; do\n"
        "  case \"${args[$i]}\" in\n"
        "    -o) i=$((i+2)) ;;\n"
        "    -*) i=$((i+1)) ;;\n"
        "    *) break ;;\n"
        "  esac\n"
        "done\n"
        "i=$((i+1))\n"
        "cmd=\"${args[*]:$i}\"\n"
        "exec bash -c \"$cmd\"\n",
    )


def _fake_scp(fakebin: Path) -> None:
    _write_exec(
        fakebin / "scp",
        "#!/usr/bin/env bash\n"
        "while [ \"${1:-}\" = \"-q\" ]; do shift; done\n"
        "src=\"$1\"; dst=\"$2\"; src=\"${src#*:}\"\n"
        "cp \"$src\" \"$dst\"\n",
    )


def _fake_gh(fakebin: Path, log_path: Path) -> None:
    _write_exec(
        fakebin / "gh",
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$*" >> "{log_path}"\n'
        "case \"${1:-} ${2:-}\" in\n"
        "  \"pr list\") exit 0 ;;\n"
        "  \"pr create\") echo \"https://github.com/example/repo/pull/1\" ;;\n"
        "  \"pr view\") echo \"https://github.com/example/repo/pull/1\" ;;\n"
        "  *) exit 0 ;;\n"
        "esac\n",
    )


# --- #113: install_cron creates logs/ on a fresh checkout ----------------


def test_install_cron_creates_logs_dir_on_fresh_checkout(tmp_path):
    checkout = tmp_path / "checkout"
    (checkout / "dev").mkdir(parents=True)
    shutil.copy(DEV / "install_cron.sh", checkout / "dev" / "install_cron.sh")
    _write_exec(checkout / "dev" / "dogfood_nightly.sh", "#!/usr/bin/env bash\n")
    assert not (checkout / "logs").exists()

    fakebin = tmp_path / "bin"
    fakebin.mkdir()
    crontab_file = tmp_path / "crontab.txt"
    _write_exec(
        fakebin / "crontab",
        "#!/usr/bin/env bash\n"
        f'f="{crontab_file}"\n'
        "if [ \"${1:-}\" = \"-l\" ]; then [ -f \"$f\" ] && cat \"$f\" || exit 1\n"
        "elif [ \"${1:-}\" = \"-\" ]; then cat > \"$f\"\n"
        "else exit 2; fi\n",
    )
    env = _base_env(tmp_path, fakebin)
    proc = _run(["bash", str(checkout / "dev" / "install_cron.sh")], env=env)
    assert proc.returncode == 0, proc.stderr
    assert (checkout / "logs").is_dir()
    line = crontab_file.read_text()
    assert str(checkout / "logs" / "cron.log") in line
    assert str(checkout / "dev" / "dogfood_nightly.sh") in line


# --- #113: infra script portability / syntax checks -----------------------


@pytest.mark.parametrize(
    "name",
    ["install_cron.sh", "janus_monitor.sh", "hourly_watch.sh", "dogfood_report.sh"],
)
def test_shell_scripts_parse(name):
    _run(["bash", "-n", str(DEV / name)])


def test_infra_scripts_do_not_hardcode_repo_or_secret_paths():
    for name in ("janus_monitor.sh", "hourly_watch.sh", "dogfood_report.sh"):
        text = (DEV / name).read_text()
        assert "/root/janus" not in text, name
        assert "/root/.pi/agent/telegram.json" not in text, name


# --- #103: dogfood_report git safety in a temp repo -----------------------


def _setup_dogfood_fixture(tmp_path: Path, branch: str, dirty: bool):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "eval_ledger.json").write_text('{"runs": [{"date": "local-old"}]}\n')
    (repo / "work.txt").write_text("base\n")
    _git(repo, "add", "eval_ledger.json", "work.txt")
    _git(repo, "commit", "-qm", "init")

    bare = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", str(bare))
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "-q", "-u", "origin", "main")

    if branch != "main":
        _git(repo, "checkout", "-q", "-b", branch)
    if dirty:
        (repo / "work.txt").write_text("local dirty change\n")
        (repo / "untracked.txt").write_text("keep me\n")

    remote = tmp_path / "remote"
    (remote / "logs").mkdir(parents=True)
    (remote / "logs" / "dogfood-20261222-0317.md").write_text(
        "line1\nline2\nline3\nline4\nsummary tail\n"
    )
    (remote / "logs" / "finetune_count.txt").write_text("42")
    new_ledger = '{"runs": [{"date": "laptop-new"}]}\n'
    (remote / "eval_ledger.json").write_text(new_ledger)

    fakebin = tmp_path / "bin"
    fakebin.mkdir()
    _fake_ssh_exec(fakebin)
    _fake_scp(fakebin)
    gh_log = tmp_path / "gh.log"
    _fake_gh(fakebin, gh_log)
    curl_log = tmp_path / "curl.log"
    _fake_curl(fakebin, curl_log)

    env = _base_env(tmp_path, fakebin)
    env.update(
        {
            "JANUS_REPO_ROOT": str(repo),
            "JANUS_REMOTE_HOST": "fakehost",
            "JANUS_REMOTE_ROOT": str(remote),
        }
    )
    return repo, bare, remote, new_ledger, gh_log, curl_log, env


@pytest.mark.parametrize("branch", ["main", "feature"])
def test_dogfood_report_preserves_dirty_other_branch_and_syncs_ledger(
    tmp_path, branch
):
    repo, bare, _remote, new_ledger, gh_log, curl_log, env = (
        _setup_dogfood_fixture(tmp_path, branch=branch, dirty=True)
    )
    before_branch = _git(repo, "branch", "--show-current")
    before_status = _git(repo, "status", "--porcelain")
    before_ledger = (repo / "eval_ledger.json").read_text()

    proc = _run(["bash", str(DEV / "dogfood_report.sh")], env=env)
    assert proc.returncode == 0, proc.stderr
    assert "ledger PR" in curl_log.read_text()

    # Original branch and working tree are byte-for-byte untouched.
    assert _git(repo, "branch", "--show-current") == branch == before_branch
    assert _git(repo, "status", "--porcelain") == before_status
    assert (repo / "work.txt").read_text() == "local dirty change\n"
    assert (repo / "untracked.txt").read_text() == "keep me\n"
    assert (repo / "eval_ledger.json").read_text() == before_ledger

    # Ledger sync happened on an isolated branch/worktree and was pushed
    # without touching main or the local branch.
    assert _git(bare, "rev-parse", "--verify", "refs/heads/ledger-update")
    pushed = _git(bare, "show", "ledger-update:eval_ledger.json")
    assert pushed.strip() == new_ledger.strip()
    assert _git(bare, "show", "main:eval_ledger.json").strip() == before_ledger.strip()

    # No worktree or temp branch left behind.
    worktrees = [ln for ln in _git(repo, "worktree", "list").splitlines() if ln.strip()]
    assert len(worktrees) == 1
    branches = _git(repo, "branch", "--format=%(refname:short)")
    assert not [b for b in branches.splitlines() if b.startswith("ledger-sync-")]
    assert "pr create" in gh_log.read_text()


# --- #113: janus_monitor SSH failure is not eval death --------------------


def _monitor_state(repo: Path) -> Path:
    return repo / "logs" / "monitor-state.json"


def _setup_monitor(tmp_path: Path, ssh_script: str):
    repo = tmp_path / "repo"
    (repo / "logs").mkdir(parents=True)
    (repo / "eval_corpus" / "external").mkdir(parents=True)
    state = _monitor_state(repo)
    state.write_text(json.dumps({"eval_alive": "1"}))

    fakebin = tmp_path / "bin"
    fakebin.mkdir()
    _write_exec(fakebin / "ssh", ssh_script)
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
    return repo, state, curl_log, env


def test_janus_monitor_ssh_read_failure_is_not_eval_death(tmp_path):
    repo, state, curl_log, env = _setup_monitor(
        tmp_path,
        "#!/usr/bin/env bash\nexit 255\n",
    )
    proc = _run(["bash", str(DEV / "janus_monitor.sh")], env=env)
    assert proc.returncode == 0, proc.stderr
    data = json.loads(state.read_text())
    # State file is derived from the repo root, eval_alive preserved (unknown
    # != absent), and no false death alert was emitted.
    assert "miner_alive" in data
    assert data["eval_alive"] == "1"
    assert not curl_log.exists() or "died mid-run" not in curl_log.read_text()


def test_janus_monitor_real_eval_absence_still_alerts(tmp_path):
    ssh_script = (
        "#!/usr/bin/env bash\n"
        "cmd=\"${@: -1}\"\n"
        "case \"$cmd\" in\n"
        "  *dev/eval.py*) echo 0; exit 0 ;;\n"
        "  *fresh-rank2-full.md*) echo 0; exit 0 ;;\n"
        "  *) exit 255 ;;\n"
        "esac\n"
    )
    _repo, state, curl_log, env = _setup_monitor(tmp_path, ssh_script)
    proc = _run(["bash", str(DEV / "janus_monitor.sh")], env=env)
    assert proc.returncode == 0, proc.stderr
    data = json.loads(state.read_text())
    assert data.get("eval_alive") == "0"
    assert "died mid-run" in curl_log.read_text()


def test_janus_monitor_forge_read_failure_keeps_ledger_state(tmp_path):
    ssh_script = (
        "#!/usr/bin/env bash\n"
        "cmd=\"${@: -1}\"\n"
        "case \"$cmd\" in\n"
        "  *show\\ main:eval_ledger.json*) echo '{\"runs\": [{\"remote\": 1}]}'; exit 0 ;;\n"
        "  *) exit 255 ;;\n"
        "esac\n"
    )
    repo, state, curl_log, env = _setup_monitor(tmp_path, ssh_script)
    state.write_text(json.dumps({"eval_alive": "0", "ledger_stale": "1"}))
    proc = _run(["bash", str(DEV / "janus_monitor.sh")], env=env)
    assert proc.returncode == 0, proc.stderr
    data = json.loads(state.read_text())
    assert "miner_alive" in data  # new state path was used
    # Local forge read fails (not a git repo): do not clear stale state or alert.
    assert data.get("ledger_stale") == "1"
    assert not curl_log.exists()


# --- #113: hourly_watch SSH failure must not look like completion ---------


def _setup_watch(tmp_path: Path, ssh_script: str):
    repo = tmp_path / "repo"
    (repo / "eval_corpus" / "external").mkdir(parents=True)
    (repo / "eval_corpus" / "external" / "fx1.json").write_text("{}")

    fakebin = tmp_path / "bin"
    fakebin.mkdir()
    _write_exec(fakebin / "ssh", ssh_script)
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
            "JANUS_REMOTE_ROOT": "/remote/janus",
        }
    )
    return crontab_file, curl_log, env


def test_hourly_watch_ssh_failure_does_not_mark_complete(tmp_path):
    ssh_script = (
        "#!/usr/bin/env bash\n"
        "cmd=\"${@: -1}\"\n"
        "case \"$cmd\" in\n"
        "  *fresh-rank2-full.log*) echo 23; exit 0 ;;\n"
        "  *dev/eval.py*) exit 255 ;;\n"
        "  *) exit 255 ;;\n"
        "esac\n"
    )
    crontab_file, curl_log, env = _setup_watch(tmp_path, ssh_script)
    proc = _run(["bash", str(DEV / "hourly_watch.sh")], env=env)
    assert proc.returncode == 0, proc.stderr
    assert "hourly_watch.sh" in crontab_file.read_text()
    assert "both janus runs complete" not in curl_log.read_text()


def test_hourly_watch_still_completes_when_reads_succeed(tmp_path):
    ssh_script = (
        "#!/usr/bin/env bash\n"
        "cmd=\"${@: -1}\"\n"
        "case \"$cmd\" in\n"
        "  *fresh-rank2-full.log*) echo 23; exit 0 ;;\n"
        "  *dev/eval.py*) echo 0; exit 0 ;;\n"
        "  *) exit 255 ;;\n"
        "esac\n"
    )
    crontab_file, curl_log, env = _setup_watch(tmp_path, ssh_script)
    proc = _run(["bash", str(DEV / "hourly_watch.sh")], env=env)
    assert proc.returncode == 0, proc.stderr
    assert "hourly_watch.sh" not in crontab_file.read_text()
    assert "both janus runs complete" in curl_log.read_text()
