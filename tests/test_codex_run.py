from __future__ import annotations

import ast
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "skills" / "codex-delegate" / "scripts" / "codex_run.py"


def write_executable(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def make_version_shim(path: Path, version_label: str) -> Path:
    return write_executable(
        path,
        f"#!{sys.executable}\nimport sys\nif '--version' in sys.argv:\n    print({version_label!r})\n    sys.exit(0)\nsys.exit(0)\n",
    )


def run_cli(args: list[str], *, env: dict[str, str], input_text: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT_PATH), *args],
        env=env,
        input=input_text,
        text=True,
        capture_output=True,
        timeout=15,
    )


def test_script_is_executable_and_free_of_hardcoded_personal_paths() -> None:
    assert SCRIPT_PATH.is_file(), f"Expected runner script at {SCRIPT_PATH}"
    assert os.access(SCRIPT_PATH, os.X_OK), "codex_run.py must be executable (chmod +x)"
    lines = SCRIPT_PATH.read_text(encoding="utf-8").splitlines()
    assert lines and lines[0] == "#!/usr/bin/env python3"
    full_source = "\n".join(lines)
    assert "/home/" not in full_source, "codex_run.py must not contain hardcoded /home/ paths"
    assert "/Users/" not in full_source, "codex_run.py must not contain hardcoded /Users/ paths"


def test_status_resolves_launcher_priority_chain(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    cache_dir = tmp_path / "cache"
    sys_bin = tmp_path / "sys_bin"
    sys_bin.mkdir()
    base_env = {
        "HOME": str(home),
        "PATH": str(sys_bin),
        "CODEX_DELEGATE_CACHE_DIR": str(cache_dir),
    }

    # 1. Nothing installed anywhere -> non-zero exit and ok=False
    res_missing = run_cli(["status"], env=base_env)
    assert res_missing.returncode != 0
    data_missing = json.loads(res_missing.stdout)
    assert data_missing["ok"] is False
    assert data_missing["resolution_source"] == "missing"

    # 2. Only system PATH has codex -> resolves system_path
    sys_codex = make_version_shim(sys_bin / "codex", "codex-cli 0.100.0-sys")
    res_sys = run_cli(["status"], env=base_env)
    assert res_sys.returncode == 0, res_sys.stderr
    data_sys = json.loads(res_sys.stdout)
    assert data_sys["ok"] is True
    assert data_sys["resolution_source"] == "system_path"
    assert data_sys["launcher_path"] == str(sys_codex)
    assert data_sys["version"] == "codex-cli 0.100.0-sys"

    # 3. Multiple NVM versions installed -> picks newest @openai/codex semver over system PATH
    nvm_old = home / ".nvm" / "versions" / "node" / "v20.11.0"
    make_version_shim(nvm_old / "bin" / "codex", "codex-cli 0.150.0-nvm-old")
    old_pkg = nvm_old / "lib" / "node_modules" / "@openai" / "codex" / "package.json"
    old_pkg.parent.mkdir(parents=True, exist_ok=True)
    old_pkg.write_text(json.dumps({"name": "@openai/codex", "version": "0.150.0"}), encoding="utf-8")

    nvm_new = home / ".nvm" / "versions" / "node" / "v22.2.0"
    nvm_new_bin = make_version_shim(nvm_new / "bin" / "codex", "codex-cli 0.172.0-nvm-new")
    new_pkg = nvm_new / "lib" / "node_modules" / "@openai" / "codex" / "package.json"
    new_pkg.parent.mkdir(parents=True, exist_ok=True)
    new_pkg.write_text(json.dumps({"name": "@openai/codex", "version": "0.172.0"}), encoding="utf-8")

    res_nvm = run_cli(["status"], env=base_env)
    assert res_nvm.returncode == 0, res_nvm.stderr
    data_nvm = json.loads(res_nvm.stdout)
    assert data_nvm["ok"] is True
    assert data_nvm["resolution_source"] == "nvm"
    assert data_nvm["launcher_path"] == str(nvm_new_bin)
    assert data_nvm["version"] == "codex-cli 0.172.0-nvm-new"

    # 4. ~/.local/bin/codex exists -> takes priority over NVM and delegates cleanly via PATH
    local_launcher = make_version_shim(home / ".local" / "bin" / "codex", "codex-cli 0.172.0-local")
    res_local = run_cli(["status"], env=base_env)
    assert res_local.returncode == 0, res_local.stderr
    data_local = json.loads(res_local.stdout)
    assert data_local["ok"] is True
    assert data_local["resolution_source"] == "local_launcher"
    assert data_local["launcher_path"] == str(local_launcher)
    assert data_local["version"] == "codex-cli 0.172.0-local"

    # 5. Explicit CODEX_BIN override -> highest priority over ~/.local/bin/codex
    override_bin = make_version_shim(tmp_path / "custom" / "my-codex", "codex-cli 0.999.0-override")
    override_env = {**base_env, "CODEX_BIN": str(override_bin)}
    res_override = run_cli(["status"], env=override_env)
    assert res_override.returncode == 0, res_override.stderr
    data_override = json.loads(res_override.stdout)
    assert data_override["ok"] is True
    assert data_override["resolution_source"] == "CODEX_BIN"
    assert data_override["launcher_path"] == str(override_bin)
    assert data_override["version"] == "codex-cli 0.999.0-override"


def test_status_reports_proxy_wrapper_underlying_binary_and_config_defaults(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    sys_bin = tmp_path / "sys_bin"
    sys_bin.mkdir()

    # Underlying NVM codex binary
    nvm_bin = make_version_shim(
        home / ".nvm" / "versions" / "node" / "v22.4.0" / "bin" / "codex",
        "codex-cli 0.172.0",
    )

    # Scoped proxy env file + ~/.local/bin/codex wrapper that delegates to underlying codex on PATH
    proxy_env_file = home / ".config" / "codex" / "clash-proxy.env"
    proxy_env_file.parent.mkdir(parents=True, exist_ok=True)
    proxy_env_file.write_text("export HTTPS_PROXY=http://127.0.0.1:7890\n", encoding="utf-8")

    local_wrapper = write_executable(
        home / ".local" / "bin" / "codex",
        f"#!{sys.executable}\n"
        "import os, subprocess, sys\n"
        "# Proxy wrapper forwarding to next codex in PATH\n"
        "self_stat = os.stat(sys.argv[0])\n"
        "for entry in os.environ.get('PATH', '').split(os.pathsep):\n"
        "    cand = os.path.join(entry, 'codex')\n"
        "    if os.path.isfile(cand) and os.access(cand, os.X_OK):\n"
        "        if not os.path.samestat(os.stat(cand), self_stat):\n"
        "            sys.exit(subprocess.call([cand, *sys.argv[1:]]))\n"
        "sys.exit(127)\n",
    )

    # Top-level config.toml defaults + nested table that should NOT overwrite top-level defaults
    codex_cfg = home / ".codex" / "config.toml"
    codex_cfg.parent.mkdir(parents=True, exist_ok=True)
    codex_cfg.write_text(
        '# User Codex defaults\n'
        'model = "gpt-5.4"\n'
        'sandbox_mode = "danger-full-access" # inline comment\n'
        "model_reasoning_effort = 'xhigh'\n"
        'approval_policy = "never"\n'
        "\n"
        '[projects."/some/project"]\n'
        'model = "gpt-4.1-mini"\n'
        'sandbox_mode = "read-only"\n',
        encoding="utf-8",
    )

    explicit_cache = tmp_path / "cli_cache_override"
    env = {
        "HOME": str(home),
        "PATH": str(sys_bin),
        "XDG_CACHE_HOME": str(tmp_path / "xdg_cache"),
    }

    res = run_cli(["status", "--cache-dir", str(explicit_cache)], env=env)
    assert res.returncode == 0, res.stderr
    data = json.loads(res.stdout)

    assert data["ok"] is True
    assert data["resolution_source"] == "local_launcher"
    assert data["launcher_path"] == str(local_wrapper)
    assert data["resolved_binary"] == str(nvm_bin)
    assert data["version"] == "codex-cli 0.172.0"
    assert data["cache_dir"] == str(explicit_cache)

    proxy = data["proxy_launcher"]
    assert proxy["detected"] is True
    assert proxy["local_launcher_exists"] is True
    assert proxy["proxy_env_exists"] is True
    assert proxy["proxy_env_path"] == str(proxy_env_file)

    cfg = data["config"]
    assert cfg["exists"] is True
    assert cfg["config_path"] == str(codex_cfg)
    assert cfg["model"] == "gpt-5.4"
    assert cfg["sandbox_mode"] == "danger-full-access"
    assert cfg["model_reasoning_effort"] == "xhigh"
    assert cfg["reasoning_effort"] == "xhigh"
    assert cfg["approval_policy"] == "never"


def make_fake_codex(bin_path: Path) -> Path:
    """Create a realistic fake codex CLI shim controlled via FAKE_CODEX_* env vars."""
    script = f"""#!{sys.executable}
import json
import os
import subprocess
import sys
import time
from pathlib import Path

argv = sys.argv[1:]
if "--version" in argv:
    print("codex-cli 0.172.0-fake")
    sys.exit(0)

capture_path = os.environ.get("FAKE_CODEX_CAPTURE")
stdin_data = sys.stdin.read() if not sys.stdin.isatty() else ""

out_file = None
cwd_override = None
for idx, arg in enumerate(argv):
    if arg in ("-o", "--output-last-message") and idx + 1 < len(argv):
        out_file = argv[idx + 1]
    elif arg in ("-C", "--cd") and idx + 1 < len(argv):
        cwd_override = argv[idx + 1]

effective_dir = Path(cwd_override) if cwd_override else Path(os.getcwd())

if capture_path:
    Path(capture_path).write_text(
        json.dumps(
            {{
                "argv": argv,
                "cwd": os.getcwd(),
                "effective_dir": str(effective_dir),
                "stdin": stdin_data,
                "out_file": out_file,
            }},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

write_rel = os.environ.get("FAKE_CODEX_WRITE_RELPATH")
if write_rel:
    target_write = effective_dir / write_rel
    target_write.parent.mkdir(parents=True, exist_ok=True)
    target_write.write_text(os.environ.get("FAKE_CODEX_WRITE_CONTENT", "written\\n"), encoding="utf-8")

grandchild_pid_file = os.environ.get("FAKE_CODEX_SPAWN_SLEEP_PID_FILE")
if grandchild_pid_file:
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    Path(grandchild_pid_file).write_text(str(child.pid), encoding="utf-8")

sleep_sec = float(os.environ.get("FAKE_CODEX_SLEEP_SECONDS", "0"))
if sleep_sec > 0:
    time.sleep(sleep_sec)

stderr_msg = os.environ.get("FAKE_CODEX_STDERR", "\\x1b[36mReading repository files...\\x1b[0m\\n")
if stderr_msg:
    sys.stderr.write(stderr_msg)
    sys.stderr.flush()

exit_code = int(os.environ.get("FAKE_CODEX_EXIT_CODE", "0"))
thread_id = os.environ.get("FAKE_CODEX_THREAD_ID", "0195f3a0-1111-7222-8333-444455556666")
reply_body = os.environ.get("FAKE_CODEX_RESPONSE", "Verified module seam cleanly.")
body_file = os.environ.get("FAKE_CODEX_RESPONSE_FILE")
if body_file:
    reply_body = Path(body_file).read_text(encoding="utf-8")

if exit_code != 0:
    err_text = os.environ.get("FAKE_CODEX_ERROR_EVENT", "Simulated upstream failure")
    print(json.dumps({{"type": "thread.started", "thread_id": thread_id}}), flush=True)
    print(json.dumps({{"type": "turn.failed", "error": {{"message": err_text}}}}), flush=True)
    sys.exit(exit_code)

if out_file and os.environ.get("FAKE_CODEX_SKIP_OUT_FILE") != "1":
    Path(out_file).write_text(reply_body, encoding="utf-8")

print(json.dumps({{"type": "thread.started", "thread_id": thread_id}}), flush=True)
print(
    json.dumps(
        {{
            "type": "item.completed",
            "item": {{"id": "item_1", "type": "agent_message", "text": reply_body}},
        }}
    ),
    flush=True,
)
print(
    json.dumps(
        {{
            "type": "turn.completed",
            "usage": {{"input_tokens": 1240, "cached_input_tokens": 800, "output_tokens": 95}},
        }}
    ),
    flush=True,
)
sys.exit(0)
"""
    return write_executable(bin_path, script)


def test_start_enforces_readonly_persists_cache_artifacts_and_inlines_small_output(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    # Even when user config defaults to danger-full-access, start MUST enforce read-only
    codex_cfg = home / ".codex" / "config.toml"
    codex_cfg.parent.mkdir(parents=True)
    codex_cfg.write_text('sandbox_mode = "danger-full-access"\n', encoding="utf-8")

    fake_codex = make_fake_codex(home / ".local" / "bin" / "codex")
    cache_dir = tmp_path / "ext_cache"
    capture_file = tmp_path / "capture.json"

    repo_dir = tmp_path / "sample_repo"
    repo_dir.mkdir()
    subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "--allow-empty", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)

    tricky_prompt = 'Audit `foo("bar")`\nCheck $HOME & math: \\sum_{i=1}^n x_i = \'ok\'\n'
    expected_reply = "## Findings\nNo regressions found in `sample_repo`."

    env = {
        "HOME": str(home),
        "PATH": str(fake_codex.parent),
        "CODEX_DELEGATE_CACHE_DIR": str(cache_dir),
        "FAKE_CODEX_CAPTURE": str(capture_file),
        "FAKE_CODEX_RESPONSE": expected_reply,
    }

    res = run_cli(["start", "--cwd", str(repo_dir)], env=env, input_text=tricky_prompt)
    assert res.returncode == 0, res.stderr

    captured = json.loads(capture_file.read_text(encoding="utf-8"))
    argv = captured["argv"]
    assert argv[0] == "exec"
    assert "--json" in argv
    assert "-s" in argv
    s_idx = argv.index("-s")
    assert argv[s_idx + 1] == "read-only"
    assert argv[-1] == "-"
    assert captured["stdin"] == tricky_prompt
    assert Path(captured["cwd"]).resolve() == repo_dir.resolve()

    # Check isolated external cache artifacts
    runs_dir = cache_dir / "runs"
    run_dirs = list(runs_dir.iterdir())
    assert len(run_dirs) == 1
    run_dir = run_dirs[0]

    assert (run_dir / "prompt.txt").read_text(encoding="utf-8") == tricky_prompt
    assert (run_dir / "last_message.md").read_text(encoding="utf-8") == expected_reply
    events_lines = (run_dir / "events.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert len(events_lines) == 3
    stderr_log = (run_dir / "stderr.log").read_text(encoding="utf-8")
    assert "Reading repository files..." in stderr_log
    assert "\x1b[" not in stderr_log

    meta = json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))
    assert meta["run_id"] == run_dir.name
    assert meta["subcommand"] == "start"
    assert meta["status"] == "succeeded"
    assert meta["sandbox_mode"] == "read-only"
    assert meta["thread_id"] == "0195f3a0-1111-7222-8333-444455556666"
    assert meta["exit_code"] == 0
    assert meta["token_usage"] == {
        "input_tokens": 1240,
        "cached_input_tokens": 800,
        "output_tokens": 95,
    }
    assert meta["paths"]["last_message"] == str(run_dir / "last_message.md")
    assert meta["paths"]["events"] == str(run_dir / "events.jsonl")
    assert meta["paths"]["prompt"] == str(run_dir / "prompt.txt")
    assert meta["paths"]["stderr"] == str(run_dir / "stderr.log")

    # Check stdout envelope
    lines = res.stdout.splitlines()
    header = lines[0]
    assert header.startswith("[codex-delegate | ")
    assert f"run_id={run_dir.name}" in header
    assert "thread_id=0195f3a0-1111-7222-8333-444455556666" in header
    assert "status=succeeded" in header
    assert "tokens(in=1240, cached=800, out=95)" in header
    assert f"output={run_dir / 'last_message.md'}" in header
    assert expected_reply in res.stdout

    # Repository Git status remains completely clean
    git_status = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
        text=True,
    )
    assert git_status.stdout == ""


def test_reply_and_fork_enforce_readonly_config_and_track_thread_lineage(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    codex_cfg = home / ".codex" / "config.toml"
    codex_cfg.parent.mkdir(parents=True)
    codex_cfg.write_text('sandbox_mode = "workspace-write"\n', encoding="utf-8")

    fake_codex = make_fake_codex(home / ".local" / "bin" / "codex")
    cache_dir = tmp_path / "cache"
    capture_file = tmp_path / "capture.json"

    base_tid = "0195f3a0-aaaa-7bbb-8ccc-ddddeeeeffff"
    forked_tid = "0195f3a0-9999-7888-8777-666655554444"

    # 1. reply <thread_id> with --prompt-file
    prompt_file = tmp_path / "followup.md"
    prompt_file.write_text("Verify edge case on empty input.", encoding="utf-8")

    env_reply = {
        "HOME": str(home),
        "PATH": str(fake_codex.parent),
        "CODEX_DELEGATE_CACHE_DIR": str(cache_dir),
        "FAKE_CODEX_CAPTURE": str(capture_file),
        "FAKE_CODEX_THREAD_ID": base_tid,
        "FAKE_CODEX_RESPONSE": "Edge case confirmed safe.",
    }
    res_reply = run_cli(["reply", base_tid, "--prompt-file", str(prompt_file)], env=env_reply)
    assert res_reply.returncode == 0, res_reply.stderr

    cap_reply = json.loads(capture_file.read_text(encoding="utf-8"))
    argv_reply = cap_reply["argv"]
    assert "resume" in argv_reply
    assert "-s" not in argv_reply  # codex exec resume takes -c sandbox_mode="read-only", not -s
    assert 'sandbox_mode="read-only"' in argv_reply
    cfg_idx = argv_reply.index('sandbox_mode="read-only"')
    assert argv_reply[cfg_idx - 1] == "-c"
    assert argv_reply[-2:] == [base_tid, "-"]
    assert cap_reply["stdin"] == "Verify edge case on empty input."

    # Also support `reply last`: resolves cached thread_id atomically when cache is populated,
    # and falls back to `--last` when the cache has no prior runs.
    res_last = run_cli(["reply", "last"], env=env_reply, input_text="Continue latest")
    assert res_last.returncode == 0, res_last.stderr
    cap_last = json.loads(capture_file.read_text(encoding="utf-8"))
    assert cap_last["argv"][-2:] == [base_tid, "-"]

    empty_cache_env = {**env_reply, "CODEX_DELEGATE_CACHE_DIR": str(tmp_path / "empty-cache")}
    res_last_empty = run_cli(["reply", "last"], env=empty_cache_env, input_text="Continue uncached latest")
    assert res_last_empty.returncode == 0, res_last_empty.stderr
    cap_last_empty = json.loads(capture_file.read_text(encoding="utf-8"))
    assert cap_last_empty["argv"][-2:] == ["--last", "-"]

    # 2. fork <thread_id> emits new forked thread_id while recording parent_thread_id
    env_fork = {
        **env_reply,
        "FAKE_CODEX_THREAD_ID": forked_tid,
        "FAKE_CODEX_RESPONSE": "Forked exploration complete.",
    }
    res_fork = run_cli(["fork", base_tid], env=env_fork, input_text="Explore alternative design B")
    assert res_fork.returncode == 0, res_fork.stderr

    cap_fork = json.loads(capture_file.read_text(encoding="utf-8"))
    argv_fork = cap_fork["argv"]
    assert "fork" in argv_fork
    assert 'sandbox_mode="read-only"' in argv_fork
    f_cfg_idx = argv_fork.index('sandbox_mode="read-only"')
    assert argv_fork[f_cfg_idx - 1] == "-c"
    assert argv_fork[-2:] == [base_tid, "-"]
    assert cap_fork["stdin"] == "Explore alternative design B"
    assert f"thread_id={forked_tid}" in res_fork.stdout.splitlines()[0]

    fork_runs = sorted((cache_dir / "runs").glob("*-fork-*"))
    assert len(fork_runs) == 1
    fork_meta = json.loads((fork_runs[0] / "meta.json").read_text(encoding="utf-8"))
    assert fork_meta["subcommand"] == "fork"
    assert fork_meta["parent_thread_id"] == base_tid
    assert fork_meta["thread_id"] == forked_tid
    assert fork_meta["sandbox_mode"] == "read-only"


def test_common_options_forwarding_and_sandbox_override_rejection(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    fake_codex = make_fake_codex(home / ".local" / "bin" / "codex")
    cache_dir = tmp_path / "cache"
    capture_file = tmp_path / "capture.json"

    work_dir = tmp_path / "work"
    work_dir.mkdir()
    extra_dir_1 = tmp_path / "extra1"
    extra_dir_1.mkdir()
    extra_dir_2 = tmp_path / "extra2"
    extra_dir_2.mkdir()
    img_1 = tmp_path / "diag1.png"
    img_1.write_bytes(b"\x89PNG\r\n\x1a\n")
    img_2 = tmp_path / "diag2.png"
    img_2.write_bytes(b"\x89PNG\r\n\x1a\n")

    env = {
        "HOME": str(home),
        "PATH": str(fake_codex.parent),
        "CODEX_DELEGATE_CACHE_DIR": str(cache_dir),
        "FAKE_CODEX_CAPTURE": str(capture_file),
    }

    res = run_cli(
        [
            "reply",
            "0195f3a0-aaaa-7bbb-8ccc-ddddeeeeffff",
            "--cwd",
            str(work_dir),
            "--model",
            "gpt-5.4",
            "--reasoning-effort",
            "xhigh",
            "--image",
            str(img_1),
            "--image",
            str(img_2),
            "--skip-git-repo-check",
            "-c",
            "shell_environment_policy.inherit=all",
            "-c",
            "features.fast_search=true",
        ],
        env=env,
        input_text="Inspect diagrams in read-only mode",
    )
    assert res.returncode == 0, res.stderr

    argv = json.loads(capture_file.read_text(encoding="utf-8"))["argv"]
    resume_idx = argv.index("resume")
    pre_sub = argv[:resume_idx]
    assert "-C" in pre_sub and str(work_dir) in pre_sub

    post_sub = argv[resume_idx + 1 :]
    assert "-m" in post_sub and post_sub[post_sub.index("-m") + 1] == "gpt-5.4"
    assert 'model_reasoning_effort="xhigh"' in post_sub
    assert post_sub.count("-i") == 2
    assert str(img_1) in post_sub and str(img_2) in post_sub
    assert "--skip-git-repo-check" in post_sub
    assert "shell_environment_policy.inherit=all" in post_sub
    assert "features.fast_search=true" in post_sub
    assert 'sandbox_mode="read-only"' in post_sub

    # --add-dir is rejected on read-only runs, and allowed when --write is passed
    capture_file.unlink(missing_ok=True)
    ro_add_dir = run_cli(
        ["start", "--cwd", str(work_dir), "--add-dir", str(extra_dir_1), "--skip-git-repo-check"],
        env=env,
        input_text="Attempt read-only --add-dir",
    )
    assert ro_add_dir.returncode != 0
    assert "--add-dir" in ro_add_dir.stderr and "--write" in ro_add_dir.stderr
    assert not capture_file.exists(), "Codex must not launch when read-only --add-dir is rejected"

    rw_add_dir = run_cli(
        [
            "reply",
            "0195f3a0-aaaa-7bbb-8ccc-ddddeeeeffff",
            "--write",
            "--in-place",
            "--cwd",
            str(work_dir),
            "--add-dir",
            str(extra_dir_1),
            "--add-dir",
            str(extra_dir_2),
        ],
        env=env,
        input_text="Authorized write with extra dirs",
    )
    assert rw_add_dir.returncode == 0, rw_add_dir.stderr
    rw_argv = json.loads(capture_file.read_text(encoding="utf-8"))["argv"]
    rw_pre = rw_argv[: rw_argv.index("resume")]
    assert rw_pre.count("--add-dir") == 2
    assert str(extra_dir_1) in rw_pre and str(extra_dir_2) in rw_pre

    # Attempting to subvert sandboxing or approval policy via any dotted/quoted/nested -c form must fail fast
    forbidden_overrides = [
        'sandbox_mode="danger-full-access"',
        '"sandbox_mode" = "workspace-write"',
        "'sandbox_mode'='danger-full-access'",
        'projects."/tmp/my.repo".sandbox_mode="danger-full-access"',
        'projects."/tmp/repo"."sandbox_permissions"=["disk-full-write-access"]',
        'sandbox_permissions=["disk-full-write-access"]',
        'approval_policy="never"',
        'profiles.default.approval_policy = "never"',
        'dangerously_bypass_approvals_and_sandbox=true',
        'features.dangerously_bypass_hook_trust=true',
        'projects."/tmp/repo" = { sandbox_mode = "danger-full-access" }',
    ]
    for bad_cfg in forbidden_overrides:
        capture_file.unlink(missing_ok=True)
        bypass = run_cli(
            ["start", "--skip-git-repo-check", "-c", bad_cfg],
            env=env,
            input_text="Attempt bypass",
        )
        assert bypass.returncode != 0, f"Expected forbidden -c override {bad_cfg!r} to be rejected"
        assert not capture_file.exists(), f"Codex must not launch for forbidden -c override {bad_cfg!r}"


def test_large_response_returns_structured_head_tail_preview_and_preserves_full_file(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    fake_codex = make_fake_codex(home / ".local" / "bin" / "codex")
    cache_dir = tmp_path / "cache"

    # Build a ~22 KB response with multi-byte UTF-8 characters so byte slicing hits 3-byte codepoints
    large_body = (
        "HEAD_ANCHOR_START: Architectural audit summary\n"
        + ("模块边界与流式缓存验证 — UTF-8 multi-byte boundary safety check line.\n" * 260)
        + "MIDDLE_ONLY_MARKER_SHOULD_BE_OMITTED\n"
        + ("继续验证尾部截断完整性 — ensuring tail slice starts on clean codepoint.\n" * 260)
        + "TAIL_ANCHOR_FINISH: End of audit report."
    )
    large_body_bytes = len(large_body.encode("utf-8"))
    assert large_body_bytes > 20000

    large_file = tmp_path / "large_reply.md"
    large_file.write_text(large_body, encoding="utf-8")

    env = {
        "HOME": str(home),
        "PATH": str(fake_codex.parent),
        "CODEX_DELEGATE_CACHE_DIR": str(cache_dir),
        "FAKE_CODEX_RESPONSE_FILE": str(large_file),
    }

    res = run_cli(["start"], env=env, input_text="Run repository-wide audit")
    assert res.returncode == 0, res.stderr

    run_dirs = list((cache_dir / "runs").iterdir())
    assert len(run_dirs) == 1
    run_dir = run_dirs[0]
    last_msg_path = run_dir / "last_message.md"

    # Full output is preserved untouched on disk
    assert last_msg_path.read_text(encoding="utf-8") == large_body

    meta = json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))
    assert meta["output_bytes"] == large_body_bytes
    assert meta["truncated"] is True

    # Stdout contains metadata header + head/tail preview, omits middle, and has zero broken UTF-8
    assert res.stdout.splitlines()[0].startswith("[codex-delegate | ")
    assert str(last_msg_path) in res.stdout
    assert "HEAD_ANCHOR_START" in res.stdout
    assert "TAIL_ANCHOR_FINISH" in res.stdout
    assert "MIDDLE_ONLY_MARKER_SHOULD_BE_OMITTED" not in res.stdout
    assert "\ufffd" not in res.stdout
    assert len(res.stdout.encode("utf-8")) < 9500

    # Also verify a response just under 8192 bytes stays inline (truncated=False),
    # while --max-inline-bytes override triggers preview at custom budget.
    near_limit_body = "NEAR_LIMIT_START\n" + ("x" * 7900) + "\nNEAR_LIMIT_END"
    near_file = tmp_path / "near_reply.md"
    near_file.write_text(near_limit_body, encoding="utf-8")
    env_near = {**env, "FAKE_CODEX_RESPONSE_FILE": str(near_file)}

    res_inline = run_cli(["start"], env=env_near, input_text="Near limit inline check")
    assert res_inline.returncode == 0, res_inline.stderr
    assert near_limit_body in res_inline.stdout

    res_custom_cap = run_cli(
        ["start", "--max-inline-bytes", "600"],
        env=env_near,
        input_text="Custom inline cap check",
    )
    assert res_custom_cap.returncode == 0, res_custom_cap.stderr
    assert "NEAR_LIMIT_START" in res_custom_cap.stdout
    assert "NEAR_LIMIT_END" in res_custom_cap.stdout
    assert len(res_custom_cap.stdout.encode("utf-8")) < 1600


def pid_is_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # Guard against zombie processes in fast local checks
    stat_file = Path(f"/proc/{pid}/stat")
    if stat_file.is_file():
        try:
            fields = stat_file.read_text(encoding="utf-8").split()
            if len(fields) >= 3 and fields[2] == "Z":
                return False
        except OSError:
            pass
    return True


def test_timeout_kills_process_group_and_default_timeout_is_unbounded(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    fake_codex = make_fake_codex(home / ".local" / "bin" / "codex")
    cache_dir = tmp_path / "cache"

    base_env = {
        "HOME": str(home),
        "PATH": str(fake_codex.parent),
        "CODEX_DELEGATE_CACHE_DIR": str(cache_dir),
    }

    # Invalid non-positive --timeout values are rejected immediately
    bad_timeout = run_cli(["start", "--timeout", "0"], env=base_env, input_text="Invalid timeout")
    assert bad_timeout.returncode == 2

    # Default run has timeout_seconds = None (unbounded)
    res_ok = run_cli(["start"], env=base_env, input_text="Default unbounded check")
    assert res_ok.returncode == 0
    ok_runs = list((cache_dir / "runs").iterdir())
    assert len(ok_runs) == 1
    ok_meta = json.loads((ok_runs[0] / "meta.json").read_text(encoding="utf-8"))
    assert ok_meta["timeout_seconds"] is None
    assert ok_meta["timed_out"] is False

    # Explicit --timeout terminates both fake codex and its grandchild process
    grandchild_pid_file = tmp_path / "grandchild.pid"
    slow_cache = tmp_path / "slow_cache"
    slow_env = {
        **base_env,
        "CODEX_DELEGATE_CACHE_DIR": str(slow_cache),
        "FAKE_CODEX_SPAWN_SLEEP_PID_FILE": str(grandchild_pid_file),
        "FAKE_CODEX_SLEEP_SECONDS": "30",
    }
    res_to = run_cli(["start", "--timeout", "0.5"], env=slow_env, input_text="Will time out")
    assert res_to.returncode != 0
    assert "status=timed_out" in res_to.stdout

    assert grandchild_pid_file.is_file(), "Fake codex should have spawned grandchild before timeout"
    grandchild_pid = int(grandchild_pid_file.read_text(encoding="utf-8").strip())
    assert not pid_is_alive(grandchild_pid), "Grandchild process should be killed with the process group"

    to_runs = list((slow_cache / "runs").iterdir())
    assert len(to_runs) == 1
    to_dir = to_runs[0]
    for expected_name in ("prompt.txt", "last_message.md", "events.jsonl", "stderr.log", "meta.json"):
        assert (to_dir / expected_name).is_file()
    to_meta = json.loads((to_dir / "meta.json").read_text(encoding="utf-8"))
    assert to_meta["status"] == "timed_out"
    assert to_meta["timed_out"] is True
    assert to_meta["timeout_seconds"] == 0.5


def test_nonzero_codex_exit_surfaces_error_and_persists_all_cache_files(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    fake_codex = make_fake_codex(home / ".local" / "bin" / "codex")
    cache_dir = tmp_path / "cache"

    env = {
        "HOME": str(home),
        "PATH": str(fake_codex.parent),
        "CODEX_DELEGATE_CACHE_DIR": str(cache_dir),
        "FAKE_CODEX_EXIT_CODE": "3",
        "FAKE_CODEX_ERROR_EVENT": "Model quota temporarily exhausted",
        "FAKE_CODEX_STDERR": "Upstream 429 error detail\n",
    }
    res = run_cli(["start"], env=env, input_text="Trigger failure")
    assert res.returncode == 3
    assert "status=failed" in res.stdout
    combined = res.stdout + "\n" + res.stderr
    assert "Model quota temporarily exhausted" in combined

    run_dir = next((cache_dir / "runs").iterdir())
    for expected_name in ("prompt.txt", "last_message.md", "events.jsonl", "stderr.log", "meta.json"):
        assert (run_dir / expected_name).is_file()

    meta = json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))
    assert meta["status"] == "failed"
    assert meta["exit_code"] == 3
    assert "Model quota temporarily exhausted" in meta["errors"]


def seed_cached_run(
    runs_dir: Path,
    run_id: str,
    *,
    mtime: float,
    status: str = "succeeded",
    pid: int | None = None,
) -> Path:
    d = runs_dir / run_id
    d.mkdir(parents=True, exist_ok=True)
    meta_file = d / "meta.json"
    meta_file.write_text(
        json.dumps({"run_id": run_id, "status": status, "pid": pid}),
        encoding="utf-8",
    )
    (d / "last_message.md").write_text("cached", encoding="utf-8")
    os.utime(meta_file, (mtime, mtime))
    os.utime(d, (mtime, mtime))
    return d


def test_automatic_cache_pruning_removes_expired_and_excess_runs_safely(tmp_path: Path) -> None:
    import time

    home = tmp_path / "home"
    home.mkdir()
    fake_codex = make_fake_codex(home / ".local" / "bin" / "codex")
    cache_dir = tmp_path / "cache"
    runs_dir = cache_dir / "runs"
    now = time.time()

    # 1. Expired run (> 14 days old) should be pruned by age under default settings
    expired_dir = seed_cached_run(runs_dir, "20260101T000000Z-start-expired1", mtime=now - 20 * 86400)
    # 2. Active concurrent run (status="running" with live PID) must NEVER be pruned even if older
    active_dir = seed_cached_run(
        runs_dir,
        "20260102T000000Z-start-liverun1",
        mtime=now - 25 * 86400,
        status="running",
        pid=os.getpid(),
    )
    # 3. Seed 102 recent completed runs (within last 2 days) so default count cap (100) also triggers
    seeded_recent: list[Path] = []
    for idx in range(102):
        rdir = seed_cached_run(
            runs_dir,
            f"20261129T000000Z-start-{idx:08d}",
            mtime=now - 3600 + idx,
        )
        seeded_recent.append(rdir)

    env = {
        "HOME": str(home),
        "PATH": str(fake_codex.parent),
        "CODEX_DELEGATE_CACHE_DIR": str(cache_dir),
    }

    res = run_cli(["start"], env=env, input_text="Trigger automatic cache pruning")
    assert res.returncode == 0, res.stderr

    remaining_names = {p.name for p in runs_dir.iterdir()}
    # Expired run was pruned
    assert expired_dir.name not in remaining_names
    # Live concurrent run was preserved
    assert active_dir.name in remaining_names
    # Oldest excess recent runs were pruned while newest recent runs + new run remain within 100 cap
    assert len(remaining_names) <= 100
    assert seeded_recent[0].name not in remaining_names
    assert seeded_recent[-1].name in remaining_names


def test_default_xdg_cache_resolution_and_jsonl_message_fallback(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    fake_codex = make_fake_codex(home / ".local" / "bin" / "codex")

    # 1. Default ~/.cache/codex-delegate when neither --cache-dir, CODEX_DELEGATE_CACHE_DIR, nor XDG_CACHE_HOME is set
    # Also test fallback to events.jsonl agent_message when -o file is not written by codex
    path_entries = [str(fake_codex.parent), str(Path(sys.executable).parent)]
    python3_bin = shutil.which("python3")
    if python3_bin:
        py3_dir = str(Path(python3_bin).parent)
        if py3_dir not in path_entries:
            path_entries.append(py3_dir)
    env_default = {
        "HOME": str(home),
        "PATH": os.pathsep.join(path_entries),
        "FAKE_CODEX_SKIP_OUT_FILE": "1",
        "FAKE_CODEX_RESPONSE": "Recovered from events.jsonl stream.",
    }
    res = subprocess.run(
        [str(SCRIPT_PATH), "start", "-"],
        env=env_default,
        input="Check default cache path via shebang",
        text=True,
        capture_output=True,
        timeout=15,
    )
    assert res.returncode == 0, res.stderr
    assert "Recovered from events.jsonl stream." in res.stdout
    default_runs = list((home / ".cache" / "codex-delegate" / "runs").iterdir())
    assert len(default_runs) == 1
    assert (default_runs[0] / "last_message.md").read_text(encoding="utf-8") == "Recovered from events.jsonl stream."

    # 2. XDG_CACHE_HOME fallback -> $XDG_CACHE_HOME/codex-delegate
    xdg_dir = tmp_path / "custom_xdg"
    env_xdg = {**env_default, "XDG_CACHE_HOME": str(xdg_dir)}
    res_xdg = run_cli(["start"], env=env_xdg, input_text="Check XDG cache fallback")
    assert res_xdg.returncode == 0, res_xdg.stderr
    assert len(list((xdg_dir / "codex-delegate" / "runs").iterdir())) == 1


def init_git_repo(repo_dir: Path) -> Path:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo_dir, check=True)
    pkg_dir = repo_dir / "pkg"
    pkg_dir.mkdir(parents=True, exist_ok=True)
    (pkg_dir / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=repo_dir, check=True, capture_output=True)
    return repo_dir


def extract_run_id(stdout: str) -> str:
    import re

    m = re.search(r"run_id=([^\s|\]]+)", stdout.splitlines()[0])
    assert m is not None, f"Missing run_id in header: {stdout.splitlines()[0]!r}"
    return m.group(1)


def test_write_mode_isolates_in_git_worktree_reuses_thread_worktree_and_guards_non_git(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    fake_codex = make_fake_codex(home / ".local" / "bin" / "codex")
    cache_dir = tmp_path / "cache"
    capture_file = tmp_path / "capture.json"
    repo_dir = init_git_repo(tmp_path / "primary_repo")
    thread_id = "0195f3a0-2222-7333-8444-555566667777"

    base_env = {
        "HOME": str(home),
        "PATH": f"{fake_codex.parent}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "CODEX_DELEGATE_CACHE_DIR": str(cache_dir),
        "FAKE_CODEX_CAPTURE": str(capture_file),
        "FAKE_CODEX_THREAD_ID": thread_id,
    }

    # 1. `start --write` inside a subdirectory of a Git repo isolates edits in <cache>/worktrees/<run_id>
    env_w1 = {
        **base_env,
        "FAKE_CODEX_WRITE_RELPATH": "helper.py",
        "FAKE_CODEX_WRITE_CONTENT": "def helper():\n    return 42\n",
    }
    res_w1 = run_cli(
        ["start", "--write", "--cwd", str(repo_dir / "pkg")],
        env=env_w1,
        input_text="Create helper.py",
    )
    assert res_w1.returncode == 0, res_w1.stderr

    start_runs = sorted((cache_dir / "runs").glob("*-start-*"))
    assert len(start_runs) == 1
    start_meta = json.loads((start_runs[0] / "meta.json").read_text(encoding="utf-8"))
    expected_wt = cache_dir / "worktrees" / start_meta["run_id"]

    assert start_meta["sandbox_mode"] == "workspace-write"
    assert start_meta["write_mode"] == "worktree"
    assert start_meta["worktree_path"] == str(expected_wt)
    assert start_meta["worktree_branch"] == f"codex-delegate/{start_meta['run_id']}"
    assert Path(start_meta["source_repo_root"]).resolve() == repo_dir.resolve()
    assert f"worktree={expected_wt}" in res_w1.stdout.splitlines()[0]

    cap_w1 = json.loads(capture_file.read_text(encoding="utf-8"))
    argv_w1 = cap_w1["argv"]
    assert argv_w1[argv_w1.index("-s") + 1] == "workspace-write"
    assert "--dangerously-bypass-approvals-and-sandbox" not in argv_w1
    assert "danger-full-access" not in argv_w1
    assert Path(cap_w1["effective_dir"]).resolve() == (expected_wt / "pkg").resolve()

    # Worktree received the file while primary checkout stayed completely clean
    assert (expected_wt / "pkg" / "helper.py").read_text(encoding="utf-8") == "def helper():\n    return 42\n"
    assert not (repo_dir / "pkg" / "helper.py").exists()
    primary_status = subprocess.run(
        ["git", "status", "--porcelain"], cwd=repo_dir, check=True, capture_output=True, text=True
    )
    assert primary_status.stdout == ""

    # 2. `reply --write` on the same thread reuses the live worktree by default
    env_w2 = {
        **base_env,
        "FAKE_CODEX_WRITE_RELPATH": "second.py",
        "FAKE_CODEX_WRITE_CONTENT": "SECOND = True\n",
    }
    res_w2 = run_cli(
        ["reply", thread_id, "--write"],
        env=env_w2,
        input_text="Add second.py in same worktree",
    )
    assert res_w2.returncode == 0, res_w2.stderr
    cap_w2 = json.loads(capture_file.read_text(encoding="utf-8"))
    assert 'sandbox_mode="workspace-write"' in cap_w2["argv"]
    assert Path(cap_w2["effective_dir"]).resolve() == (expected_wt / "pkg").resolve()
    assert (expected_wt / "pkg" / "helper.py").is_file()
    assert (expected_wt / "pkg" / "second.py").is_file()
    assert f"worktree={expected_wt}" in res_w2.stdout.splitlines()[0]

    # 3. `fork --write --new-worktree` allocates a fresh isolated worktree
    env_w3 = {
        **base_env,
        "FAKE_CODEX_THREAD_ID": "0195f3a0-fork-7333-8444-555566668888",
        "FAKE_CODEX_WRITE_RELPATH": "fork_only.py",
        "FAKE_CODEX_WRITE_CONTENT": "FORK = 1\n",
    }
    res_w3 = run_cli(
        ["fork", thread_id, "--write", "--new-worktree", "--cwd", str(repo_dir)],
        env=env_w3,
        input_text="Fork into fresh wt",
    )
    assert res_w3.returncode == 0, res_w3.stderr
    fork_runs = sorted((cache_dir / "runs").glob("*-fork-*"))
    assert len(fork_runs) == 1
    fork_meta = json.loads((fork_runs[0] / "meta.json").read_text(encoding="utf-8"))
    fork_wt = Path(fork_meta["worktree_path"])
    assert fork_wt != expected_wt
    assert (fork_wt / "fork_only.py").is_file()
    assert not (expected_wt / "fork_only.py").exists()

    # 4. Non-Git directory rejects `--write` without `--in-place` before invoking codex
    non_git_dir = tmp_path / "plain_non_git"
    non_git_dir.mkdir()
    capture_file.unlink(missing_ok=True)
    res_nongit = run_cli(
        ["start", "--write", "--cwd", str(non_git_dir)],
        env={**base_env, "FAKE_CODEX_WRITE_RELPATH": "oops.txt"},
        input_text="Should fail fast",
    )
    assert res_nongit.returncode != 0
    assert "--in-place" in res_nongit.stderr
    assert "worktree" in res_nongit.stderr.lower()
    assert not capture_file.exists(), "Codex must not be launched when non-Git --write check fails"
    assert not (non_git_dir / "oops.txt").exists()

    # `--in-place` without `--write` and `--dangerously-bypass-approvals-and-sandbox` are rejected
    res_inplace_only = run_cli(
        ["start", "--in-place", "--cwd", str(non_git_dir)],
        env=base_env,
        input_text="No write flag",
    )
    assert res_inplace_only.returncode != 0
    res_bypass = run_cli(
        ["start", "--dangerously-bypass-approvals-and-sandbox"],
        env=base_env,
        input_text="Forbidden bypass",
    )
    assert res_bypass.returncode != 0

    wt_count_before = len(list((cache_dir / "worktrees").iterdir()))
    res_bad_cfg = run_cli(
        ["start", "--write", "--cwd", str(repo_dir), "-c", 'sandbox_mode="danger-full-access"'],
        env=base_env,
        input_text="Bad cfg",
    )
    assert res_bad_cfg.returncode != 0
    assert len(list((cache_dir / "worktrees").iterdir())) == wt_count_before, "Failed config validation must roll back worktree"

    # 5. Explicit `--write --in-place` runs directly in target directory
    res_inplace = run_cli(
        ["start", "--write", "--in-place", "--cwd", str(non_git_dir)],
        env={**base_env, "FAKE_CODEX_WRITE_RELPATH": "direct.txt", "FAKE_CODEX_WRITE_CONTENT": "in-place ok\n"},
        input_text="Authorized in-place write",
    )
    assert res_inplace.returncode == 0, res_inplace.stderr
    assert (non_git_dir / "direct.txt").read_text(encoding="utf-8") == "in-place ok\n"
    inplace_run_id = extract_run_id(res_inplace.stdout)
    inplace_meta = json.loads((cache_dir / "runs" / inplace_run_id / "meta.json").read_text(encoding="utf-8"))
    assert inplace_meta["sandbox_mode"] == "workspace-write"
    assert inplace_meta["write_mode"] == "in-place"
    assert inplace_meta["worktree_path"] is None


def test_cleanup_removes_delegated_worktrees_prunes_branches_and_protects_active_runs(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    fake_codex = make_fake_codex(home / ".local" / "bin" / "codex")
    cache_dir = tmp_path / "cache"
    repo_dir = init_git_repo(tmp_path / "repo")

    env = {
        "HOME": str(home),
        "PATH": f"{fake_codex.parent}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "CODEX_DELEGATE_CACHE_DIR": str(cache_dir),
        "FAKE_CODEX_WRITE_RELPATH": "pkg/dirty.py",
        "FAKE_CODEX_WRITE_CONTENT": "DIRTY = True\n",
    }

    run_ids_created: list[str] = []
    for idx in range(3):
        res = run_cli(
            ["start", "--write", "--cwd", str(repo_dir)],
            env={**env, "FAKE_CODEX_THREAD_ID": f"0195f3a0-000{idx}-7000-8000-00000000000{idx}"},
            input_text=f"Write run {idx}",
        )
        assert res.returncode == 0, res.stderr
        run_ids_created.append(extract_run_id(res.stdout))

    run_dirs = [cache_dir / "runs" / rid for rid in run_ids_created]
    assert len(run_dirs) == 3
    metas = [json.loads((d / "meta.json").read_text(encoding="utf-8")) for d in run_dirs]
    run_a, run_b, run_c = [m["run_id"] for m in metas]
    wt_a, wt_b, wt_c = [Path(m["worktree_path"]) for m in metas]
    br_a, br_b, br_c = [m["worktree_branch"] for m in metas]

    # Mark run_c as actively running with a live PID (drop stale child pid_start_id so identity check matches)
    meta_c_path = run_dirs[2] / "meta.json"
    meta_c_data = json.loads(meta_c_path.read_text(encoding="utf-8"))
    meta_c_data["status"] = "running"
    meta_c_data["pid"] = os.getpid()
    meta_c_data.pop("pid_start_id", None)
    meta_c_path.write_text(json.dumps(meta_c_data, indent=2), encoding="utf-8")

    # 1. `cleanup <run_a>` removes dirty worktree, prunes worktree metadata, deletes temp branch, updates meta.json
    res_clean_a = run_cli(["cleanup", run_a], env=env)
    assert res_clean_a.returncode == 0, res_clean_a.stderr
    payload_a = json.loads(res_clean_a.stdout)
    assert payload_a["ok"] is True
    assert run_a in payload_a["cleaned"]
    assert not wt_a.exists()
    assert wt_b.is_dir() and wt_c.is_dir()

    branches_after_a = subprocess.run(
        ["git", "branch", "--list"], cwd=repo_dir, check=True, capture_output=True, text=True
    ).stdout
    assert br_a not in branches_after_a
    assert br_b in branches_after_a

    updated_meta_a = json.loads((run_dirs[0] / "meta.json").read_text(encoding="utf-8"))
    assert updated_meta_a["worktree_cleaned"] is True

    # 2. Explicit `cleanup <run_c>` refuses while run_c has an active PID unless --force is passed
    res_refuse_c = run_cli(["cleanup", run_c], env=env)
    assert res_refuse_c.returncode != 0
    assert wt_c.is_dir()

    # 3. `cleanup --all` cleans inactive wt_b while safely skipping active wt_c
    res_all = run_cli(["cleanup", "--all"], env=env)
    assert res_all.returncode == 0, res_all.stderr
    payload_all = json.loads(res_all.stdout)
    assert run_b in payload_all["cleaned"]
    assert any(item["run_id"] == run_c for item in payload_all["skipped"])
    assert not wt_b.exists()
    assert wt_c.is_dir()

    # 4. `cleanup <run_c> --force` cleans wt_c even when marked running
    res_force_c = run_cli(["cleanup", run_c, "--force"], env=env)
    assert res_force_c.returncode == 0, res_force_c.stderr
    assert not wt_c.exists()
    updated_meta_c = json.loads(meta_c_path.read_text(encoding="utf-8"))
    assert updated_meta_c["worktree_cleaned"] is True

    branches_final = subprocess.run(
        ["git", "branch", "--list"], cwd=repo_dir, check=True, capture_output=True, text=True
    ).stdout
    assert br_b not in branches_final and br_c not in branches_final
    wt_list = subprocess.run(
        ["git", "worktree", "list", "--porcelain"], cwd=repo_dir, check=True, capture_output=True, text=True
    ).stdout
    assert str(wt_a) not in wt_list and str(wt_b) not in wt_list and str(wt_c) not in wt_list
    assert (repo_dir / "pkg" / "mod.py").read_text(encoding="utf-8") == "VALUE = 1\n"

    # Missing target or unknown run_id returns non-zero
    assert run_cli(["cleanup"], env=env).returncode != 0
    assert run_cli(["cleanup", "nonexistent-run-id"], env=env).returncode != 0


def wait_for_running_run(runs_dir: Path, grandchild_pid_file: Path, *, existing_ids: set[str]) -> tuple[Path, dict]:
    import time

    deadline = time.monotonic() + 8.0
    while time.monotonic() < deadline:
        if grandchild_pid_file.is_file() and grandchild_pid_file.read_text(encoding="utf-8").strip():
            if runs_dir.is_dir():
                for d in runs_dir.iterdir():
                    if d.name in existing_ids or not (d / "meta.json").is_file():
                        continue
                    try:
                        m = json.loads((d / "meta.json").read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError):
                        continue
                    if m.get("status") == "running" and isinstance(m.get("pid"), int):
                        return d, m
        time.sleep(0.05)
    raise AssertionError("Timed out waiting for background codex_run.py to enter running state")


def test_cancel_subcommand_and_signals_kill_entire_process_group_and_update_meta(tmp_path: Path) -> None:
    import signal

    home = tmp_path / "home"
    home.mkdir()
    fake_codex = make_fake_codex(home / ".local" / "bin" / "codex")
    cache_dir = tmp_path / "cache"
    runs_dir = cache_dir / "runs"

    base_env = {
        "HOME": str(home),
        "PATH": f"{fake_codex.parent}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "CODEX_DELEGATE_CACHE_DIR": str(cache_dir),
    }

    # Seed one completed succeeded run to ensure cancel never clobbers completed runs
    bg_prompt_file = tmp_path / "bg_prompt.txt"
    bg_prompt_file.write_text("Long background run\n", encoding="utf-8")
    ok_res = run_cli(["start"], env=base_env, input_text="Quick completed run")
    assert ok_res.returncode == 0
    completed_dir = next(runs_dir.iterdir())
    completed_id = completed_dir.name

    # 1. Live background run cancelled via `codex_run.py cancel <run_id>`
    gc1_file = tmp_path / "gc1.pid"
    env_slow1 = {
        **base_env,
        "FAKE_CODEX_SPAWN_SLEEP_PID_FILE": str(gc1_file),
        "FAKE_CODEX_SLEEP_SECONDS": "60",
    }
    bg1 = subprocess.Popen(
        [sys.executable, str(SCRIPT_PATH), "start", "--prompt-file", str(bg_prompt_file)],
        env=env_slow1,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        run1_dir, meta1_running = wait_for_running_run(runs_dir, gc1_file, existing_ids={completed_id})
        run1_id = meta1_running["run_id"]
        codex1_pid = int(meta1_running["pid"])
        gc1_pid = int(gc1_file.read_text(encoding="utf-8").strip())
        assert pid_is_alive(codex1_pid) and pid_is_alive(gc1_pid)

        cancel_res = run_cli(["cancel", run1_id], env=base_env)
        assert cancel_res.returncode == 0, cancel_res.stderr
        cancel_payload = json.loads(cancel_res.stdout)
        assert cancel_payload["ok"] is True
        assert run1_id in cancel_payload["cancelled"]

        out1, _ = bg1.communicate(timeout=5)
        assert bg1.returncode != 0
        assert "status=cancelled" in out1
        assert not pid_is_alive(codex1_pid)
        assert not pid_is_alive(gc1_pid)

        meta1_final = json.loads((run1_dir / "meta.json").read_text(encoding="utf-8"))
        assert meta1_final["status"] == "cancelled"
    finally:
        if bg1.poll() is None:
            bg1.kill()
            bg1.wait(timeout=2)

    # 2. Direct SIGTERM sent to a running `codex_run.py` wrapper kills child + grandchild and records cancelled
    gc2_file = tmp_path / "gc2.pid"
    env_slow2 = {
        **base_env,
        "FAKE_CODEX_SPAWN_SLEEP_PID_FILE": str(gc2_file),
        "FAKE_CODEX_SLEEP_SECONDS": "60",
    }
    bg2 = subprocess.Popen(
        [sys.executable, str(SCRIPT_PATH), "start", "--prompt-file", str(bg_prompt_file)],
        env=env_slow2,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        run2_dir, meta2_running = wait_for_running_run(
            runs_dir, gc2_file, existing_ids={completed_id, run1_id}
        )
        run2_id = meta2_running["run_id"]
        codex2_pid = int(meta2_running["pid"])
        gc2_pid = int(gc2_file.read_text(encoding="utf-8").strip())

        os.kill(bg2.pid, signal.SIGTERM)
        out2, _ = bg2.communicate(timeout=5)
        assert bg2.returncode != 0
        assert "status=cancelled" in out2
        assert not pid_is_alive(codex2_pid)
        assert not pid_is_alive(gc2_pid)

        meta2_final = json.loads((run2_dir / "meta.json").read_text(encoding="utf-8"))
        assert meta2_final["status"] == "cancelled"
    finally:
        if bg2.poll() is None:
            bg2.kill()
            bg2.wait(timeout=2)

    # 3. `cancel --all` terminates active runs while leaving completed runs intact
    gc3_file = tmp_path / "gc3.pid"
    env_slow3 = {
        **base_env,
        "FAKE_CODEX_SPAWN_SLEEP_PID_FILE": str(gc3_file),
        "FAKE_CODEX_SLEEP_SECONDS": "60",
    }
    bg3 = subprocess.Popen(
        [sys.executable, str(SCRIPT_PATH), "start", "--prompt-file", str(bg_prompt_file)],
        env=env_slow3,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        run3_dir, meta3_running = wait_for_running_run(
            runs_dir, gc3_file, existing_ids={completed_id, run1_id, run2_id}
        )
        run3_id = meta3_running["run_id"]
        gc3_pid = int(gc3_file.read_text(encoding="utf-8").strip())

        cancel_all_res = run_cli(["cancel", "--all"], env=base_env)
        assert cancel_all_res.returncode == 0, cancel_all_res.stderr
        all_payload = json.loads(cancel_all_res.stdout)
        assert run3_id in all_payload["cancelled"]

        bg3.communicate(timeout=5)
        assert not pid_is_alive(gc3_pid)
        assert json.loads((run3_dir / "meta.json").read_text(encoding="utf-8"))["status"] == "cancelled"
    finally:
        if bg3.poll() is None:
            bg3.kill()
            bg3.wait(timeout=2)

    # Completed run remains status == "succeeded" even if explicitly passed to cancel
    res_done = run_cli(["cancel", completed_id], env=base_env)
    assert res_done.returncode == 0
    done_payload = json.loads(res_done.stdout)
    assert completed_id in done_payload["already_finished"]
    assert json.loads((completed_dir / "meta.json").read_text(encoding="utf-8"))["status"] == "succeeded"

    # Missing arguments or unknown run_id returns non-zero
    assert run_cli(["cancel"], env=base_env).returncode != 0
    assert run_cli(["cancel", "nonexistent-run-id"], env=base_env).returncode != 0


def test_review_supports_targets_defaults_to_uncommitted_and_enforces_mutual_exclusivity(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    codex_cfg = home / ".codex" / "config.toml"
    codex_cfg.parent.mkdir(parents=True)
    codex_cfg.write_text('sandbox_mode = "workspace-write"\n', encoding="utf-8")

    fake_codex = make_fake_codex(home / ".local" / "bin" / "codex")
    cache_dir = tmp_path / "cache"
    capture_file = tmp_path / "capture.json"
    repo_dir = init_git_repo(tmp_path / "repo")

    env = {
        "HOME": str(home),
        "PATH": f"{fake_codex.parent}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "CODEX_DELEGATE_CACHE_DIR": str(cache_dir),
        "FAKE_CODEX_CAPTURE": str(capture_file),
        "FAKE_CODEX_RESPONSE": "No blocking defects found.",
    }

    # 1. Default `review` with no target or prompt defaults to `--uncommitted` in read-only mode
    res_def = run_cli(["review", "--cwd", str(repo_dir)], env=env)
    assert res_def.returncode == 0, res_def.stderr
    cap_def = json.loads(capture_file.read_text(encoding="utf-8"))
    argv_def = cap_def["argv"]
    rev_idx = argv_def.index("review")
    assert "-C" in argv_def[:rev_idx] and str(repo_dir) in argv_def[:rev_idx]
    post_rev = argv_def[rev_idx + 1 :]
    assert "--json" in post_rev
    assert "-o" in post_rev
    assert 'sandbox_mode="read-only"' in post_rev
    assert "--uncommitted" in post_rev
    assert "-" not in post_rev

    # 2. `--base` + `--title`
    res_base = run_cli(["review", "--cwd", str(repo_dir), "--base", "main", "--title", "Feat PR"], env=env)
    assert res_base.returncode == 0, res_base.stderr
    argv_base = json.loads(capture_file.read_text(encoding="utf-8"))["argv"]
    assert "--base" in argv_base and argv_base[argv_base.index("--base") + 1] == "main"
    assert "--title" in argv_base and argv_base[argv_base.index("--title") + 1] == "Feat PR"
    assert "--uncommitted" not in argv_base

    # 3. `--commit <sha>`
    res_commit = run_cli(["review", "--cwd", str(repo_dir), "--commit", "deadbeef"], env=env)
    assert res_commit.returncode == 0, res_commit.stderr
    argv_commit = json.loads(capture_file.read_text(encoding="utf-8"))["argv"]
    assert "--commit" in argv_commit and argv_commit[argv_commit.index("--commit") + 1] == "deadbeef"

    # 4. Custom review prompt (via stdin or --prompt) passes `-` without `--uncommitted`
    res_custom = run_cli(["review", "--cwd", str(repo_dir)], env=env, input_text="Audit error handling")
    assert res_custom.returncode == 0, res_custom.stderr
    cap_custom = json.loads(capture_file.read_text(encoding="utf-8"))
    assert "--uncommitted" not in cap_custom["argv"]
    assert cap_custom["argv"][-1] == "-"
    assert cap_custom["stdin"] == "Audit error handling"

    # 5. Mutual exclusivity: combining diff target flags or combining diff target + custom prompt fails fast
    capture_file.unlink(missing_ok=True)
    assert run_cli(["review", "--uncommitted", "--base", "main"], env=env).returncode != 0
    assert run_cli(["review", "--base", "main", "--commit", "deadbeef"], env=env).returncode != 0
    custom_rev_file = tmp_path / "custom_review_prompt.txt"
    custom_rev_file.write_text("Custom prompt\n", encoding="utf-8")
    assert run_cli(["review", "--uncommitted", "--prompt-file", str(custom_rev_file)], env=env).returncode != 0
    assert run_cli(["review", "--base", "main"], env=env, input_text="Piped custom prompt").returncode != 0
    assert run_cli(["review", "--write"], env=env).returncode != 0
    assert not capture_file.exists()


def test_adversarial_review_enforces_fresh_readonly_thread_embeds_spec_and_xml_grounding_contract(
    tmp_path: Path,
) -> None:
    import xml.etree.ElementTree as ET

    home = tmp_path / "home"
    home.mkdir()
    fake_codex = make_fake_codex(home / ".local" / "bin" / "codex")
    cache_dir = tmp_path / "cache"
    capture_file = tmp_path / "capture.json"
    repo_dir = init_git_repo(tmp_path / "repo")

    spec_file = tmp_path / "resolution_brief.md"
    spec_content = (
        "# Resolution Brief\n\n"
        "## Final Decisions\n"
        "- [Grounded: pkg/mod.py:1] Enforce strict atomic writes and process-group teardown.\n"
    )
    spec_file.write_text(spec_content, encoding="utf-8")

    env = {
        "HOME": str(home),
        "PATH": f"{fake_codex.parent}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "CODEX_DELEGATE_CACHE_DIR": str(cache_dir),
        "FAKE_CODEX_CAPTURE": str(capture_file),
        "FAKE_CODEX_RESPONSE": "[P1 / High] pkg/mod.py:1 — Missing fsync on fallback path.\n\nVerdict: CHANGES_REQUIRED",
    }

    # 1. Exact roundtable post-implementation invocation: `adversarial-review --fresh --spec <brief> --cwd <repo>`
    res_spec = run_cli(
        ["adversarial-review", "--fresh", "--spec", str(spec_file), "--cwd", str(repo_dir)],
        env=env,
    )
    assert res_spec.returncode == 0, res_spec.stderr

    cap = json.loads(capture_file.read_text(encoding="utf-8"))
    argv = cap["argv"]
    assert argv[0] == "exec"
    assert "resume" not in argv and "fork" not in argv and "review" not in argv
    assert argv[argv.index("-s") + 1] == "read-only"
    assert argv[-1] == "-"

    xml_prompt = cap["stdin"]
    # Wrap in root tag to verify well-formed XML structure even when spec has `<` or `&`
    wrapped_root = ET.fromstring(f"<adversarial_review_envelope>\n{xml_prompt}\n</adversarial_review_envelope>")
    child_tags = [elem.tag for elem in wrapped_root]
    for required_tag in (
        "task",
        "review_target",
        "specification",
        "anti_sycophancy_rules",
        "grounding_rules",
        "dig_deeper_nudge",
    ):
        assert required_tag in child_tags, f"Missing <{required_tag}> in adversarial-review XML prompt"

    spec_elem = wrapped_root.find("specification")
    assert spec_elem is not None
    assert spec_elem.attrib.get("path") == str(spec_file.resolve())
    assert "Enforce strict atomic writes" in (spec_elem.text or "")
    grounding_text = "".join(wrapped_root.find("grounding_rules").itertext())  # type: ignore[union-attr]
    assert "file:line" in grounding_text

    # 2. Combining `--base`, `--spec` (with tricky XML chars `& < >`), and custom stdin focus works cleanly
    tricky_spec = tmp_path / "tricky_spec.md"
    tricky_spec.write_text("Require x < 10 && y > 0 in `pkg/mod.py:1`.\n", encoding="utf-8")
    res_combo = run_cli(
        [
            "adversarial-review",
            "--cwd",
            str(repo_dir),
            "--base",
            "main",
            "--spec",
            str(tricky_spec),
            "--reasoning-effort",
            "xhigh",
        ],
        env=env,
        input_text="Focus on rollback hazards & signal races <SIGTERM>",
    )
    assert res_combo.returncode == 0, res_combo.stderr
    cap_combo = json.loads(capture_file.read_text(encoding="utf-8"))
    combo_root = ET.fromstring(f"<root>{cap_combo['stdin']}</root>")
    target_text = "".join(combo_root.find("review_target").itertext())  # type: ignore[union-attr]
    assert "main" in target_text
    assert "Focus on rollback hazards & signal races <SIGTERM>" in cap_combo["stdin"] or "&lt;SIGTERM&gt;" in cap_combo["stdin"]

    adv_runs = list((cache_dir / "runs").glob("*-adversarial-review-*"))
    assert len(adv_runs) == 2
    combo_run_id = extract_run_id(res_combo.stdout)
    adv_meta = json.loads((cache_dir / "runs" / combo_run_id / "meta.json").read_text(encoding="utf-8"))
    assert adv_meta["sandbox_mode"] == "read-only"
    assert adv_meta["fresh_thread"] is True
    assert adv_meta["spec_path"] == str(tricky_spec.resolve())

    # 3. Missing `--spec` file, conflicting diff selectors, `--thread-id`, or `--write` are rejected
    assert run_cli(["adversarial-review", "--spec", str(tmp_path / "missing.md")], env=env).returncode != 0
    assert run_cli(["adversarial-review", "--uncommitted", "--base", "main"], env=env).returncode != 0
    assert run_cli(["adversarial-review", "--thread-id", "0195f3a0-1111"], env=env).returncode != 0
    assert run_cli(["adversarial-review", "--write"], env=env).returncode != 0


_PY39_STDLIB_FALLBACK = frozenset(
    {
        "__future__",
        "argparse",
        "ast",
        "contextlib",
        "datetime",
        "errno",
        "fcntl",
        "functools",
        "hashlib",
        "http",
        "io",
        "itertools",
        "json",
        "logging",
        "math",
        "os",
        "pathlib",
        "re",
        "select",
        "shlex",
        "shutil",
        "signal",
        "socket",
        "stat",
        "subprocess",
        "sys",
        "tempfile",
        "textwrap",
        "threading",
        "time",
        "typing",
        "urllib",
        "uuid",
        "xml",
    }
)


_OPTIONAL_PY311_STDLIB = frozenset({"tomllib"})


def _stdlib_module_names() -> frozenset[str]:
    if sys.version_info >= (3, 10) and hasattr(sys, "stdlib_module_names"):
        return frozenset(sys.stdlib_module_names)
    return _PY39_STDLIB_FALLBACK


def _collect_import_roots(node: ast.AST) -> set[str]:
    roots: set[str] = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Import):
            for alias in child.names:
                roots.add(alias.name.split(".")[0])
        elif isinstance(child, ast.ImportFrom) and child.module and child.level == 0:
            roots.add(child.module.split(".")[0])
    return roots


def test_delegate_skill_md_and_runner_stdlib_contract() -> None:
    import ast
    import re

    # 1. Verify codex_run.py uses strictly Python 3.9+ stdlib modules and never exposes sandbox-bypass flags
    source = SCRIPT_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(SCRIPT_PATH), feature_version=(3, 9))
    imported_roots = _collect_import_roots(tree)

    guarded_optional_imports: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Try):
            catches_import_error = any(
                h.type is None
                or (isinstance(h.type, ast.Name) and h.type.id in {"ImportError", "ModuleNotFoundError"})
                or (
                    isinstance(h.type, ast.Tuple)
                    and any(
                        isinstance(elt, ast.Name) and elt.id in {"ImportError", "ModuleNotFoundError"}
                        for elt in h.type.elts
                    )
                )
                for h in node.handlers
            )
            if catches_import_error:
                for stmt in node.body:
                    guarded_optional_imports.update(_collect_import_roots(stmt))

    allowed_optional = guarded_optional_imports & _OPTIONAL_PY311_STDLIB
    non_stdlib = imported_roots - (_stdlib_module_names() | allowed_optional)
    assert not non_stdlib, f"Third-party imports forbidden in codex_run.py: {non_stdlib}"
    assert not (imported_roots - (_PY39_STDLIB_FALLBACK | allowed_optional)), (
        f"Imports must also exist in Python 3.9 fallback set: {imported_roots - (_PY39_STDLIB_FALLBACK | allowed_optional)}"
    )
    assert "--dangerously-bypass-approvals-and-sandbox" not in source

    # 2. Verify skills/codex-delegate/SKILL.md structure, bilingual triggers, and protocol guidance
    skill_md = REPO_ROOT / "skills" / "codex-delegate" / "SKILL.md"
    assert skill_md.is_file(), "skills/codex-delegate/SKILL.md must exist"
    raw = skill_md.read_text(encoding="utf-8")
    assert "/home/" not in raw and "/Users/" not in raw
    assert not re.search(r"--prompt(?!-file)\b", raw), "SKILL.md must not reference removed inline --prompt flag"

    fm_match = re.match(r"^---\n(.*?)\n---\n(.*)$", raw, flags=re.DOTALL)
    assert fm_match is not None, "SKILL.md must start with valid YAML frontmatter"
    frontmatter, body = fm_match.group(1), fm_match.group(2)

    assert re.search(r"^name:\s*codex-delegate\s*$", frontmatter, flags=re.MULTILINE)
    assert "disable-model-invocation: true" not in frontmatter
    assert "description:" in frontmatter
    assert "codex" in frontmatter.lower()
    assert re.search(r"[\u4e00-\u9fff]", frontmatter), (
        "SKILL.md description must include Chinese trigger phrases alongside English"
    )
    assert len(frontmatter) <= 520, f"Frontmatter description should avoid synonym stuffing (got {len(frontmatter)} chars)"

    # Cross-references and glossary alignment
    assert "./scripts/codex_run.py" in body
    assert "../codex-roundtable/SKILL.md" in body
    for term in ("Conversation", "Codex Thread", "Resolution Brief"):
        assert term in body, f"SKILL.md must use canonical glossary term {term!r}"
    for banned in ("Codex session", "MCP session", "chat window", "host session"):
        assert banned.lower() not in body.lower(), f"Avoid non-canonical glossary synonym {banned!r}"

    # All 8 subcommands documented
    for subcmd in ("status", "start", "reply", "fork", "review", "adversarial-review", "cancel", "cleanup"):
        assert subcmd in body, f"SKILL.md must document `{subcmd}` subcommand"

    # Language rule, dynamic model/effort selection, async execution, and worktree diff-audit workflow
    assert "language" in body.lower()
    for effort_tier in ("medium", "high", "xhigh"):
        assert effort_tier in body
    assert "--model" in body and "--reasoning-effort" in body
    assert "WaitMsBeforeAsync" in body and "NotificationTimeoutSeconds" in body
    assert "--write" in body and "--in-place" in body
    assert "diff" in body and "worktree" in body.lower()
    assert "--spec" in body and "--fresh" in body
    assert re.search(r"adversarial-review\s+--fresh\s+--spec\s+\S+\s+--base\b", body), (
        "SKILL.md post-implementation review command must align `adversarial-review --fresh --spec <brief> --base <branch>`"
    )
    assert "last_message.md" in body

    non_empty_lines = [ln for ln in raw.splitlines() if ln.strip()]
    assert len(non_empty_lines) <= 135, (
        f"SKILL.md should stay concise and scannable (got {len(non_empty_lines)} non-empty lines)"
    )


def test_unsafe_and_dead_flags_rejected_and_cleanup_enforces_cache_worktree_boundary(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    fake_codex = make_fake_codex(home / ".local" / "bin" / "codex")
    cache_dir = tmp_path / "cache"
    repo_dir = init_git_repo(tmp_path / "repo")

    env = {
        "HOME": str(home),
        "PATH": f"{fake_codex.parent}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "CODEX_DELEGATE_CACHE_DIR": str(cache_dir),
    }

    # 1. Inline --prompt is removed across all execution subcommands (must use stdin or --prompt-file)
    for sub_args in (
        ["start", "--prompt", "inline"],
        ["reply", "0195f3a0-1111", "--prompt", "inline"],
        ["fork", "0195f3a0-1111", "--prompt", "inline"],
        ["review", "--prompt", "inline"],
        ["adversarial-review", "--prompt", "inline"],
    ):
        assert run_cli(sub_args, env=env).returncode != 0, f"Expected --prompt to be rejected in {sub_args}"

    # 2. Unsafe --worktree-path, dead --json on cancel/cleanup, and meaningless review --fresh are rejected
    ext_wt = tmp_path / "user_owned_worktree"
    subprocess.run(
        ["git", "worktree", "add", "-b", "user-feature", str(ext_wt), "HEAD"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    (ext_wt / "uncommitted_user_work.txt").write_text("DO NOT DELETE\n", encoding="utf-8")

    for bad_args in (
        ["start", "--write", "--worktree-path", str(ext_wt)],
        ["reply", "0195f3a0-1111", "--write", "--worktree-path", str(ext_wt)],
        ["fork", "0195f3a0-1111", "--write", "--worktree-path", str(ext_wt)],
        ["cancel", "--all", "--json"],
        ["cleanup", "--all", "--json"],
        ["review", "--cwd", str(repo_dir), "--fresh"],
    ):
        assert run_cli(bad_args, env=env).returncode != 0, f"Expected {bad_args} to be rejected"

    # 3. `fresh` metadata field is recorded accurately (`start --fresh` & `adversarial-review` -> True; plain `start` -> False)
    r_plain = run_cli(["start", "--cwd", str(repo_dir)], env=env, input_text="Plain start")
    assert r_plain.returncode == 0, r_plain.stderr
    meta_plain = json.loads((cache_dir / "runs" / extract_run_id(r_plain.stdout) / "meta.json").read_text(encoding="utf-8"))
    assert meta_plain["fresh"] is False

    r_fresh = run_cli(["start", "--fresh", "--cwd", str(repo_dir)], env=env, input_text="Explicit fresh start")
    assert r_fresh.returncode == 0, r_fresh.stderr
    meta_fresh = json.loads((cache_dir / "runs" / extract_run_id(r_fresh.stdout) / "meta.json").read_text(encoding="utf-8"))
    assert meta_fresh["fresh"] is True

    r_adv = run_cli(["adversarial-review", "--cwd", str(repo_dir), "--commit", "HEAD"], env=env)
    assert r_adv.returncode == 0, r_adv.stderr
    meta_adv = json.loads((cache_dir / "runs" / extract_run_id(r_adv.stdout) / "meta.json").read_text(encoding="utf-8"))
    assert meta_adv["fresh"] is True

    # 4. `cleanup` MUST verify worktree_path is strictly inside <cache_root>/worktrees/ BEFORE `git worktree remove --force`
    rogue_id = "20261130T000000Z-start-roguewt1"
    rogue_dir = cache_dir / "runs" / rogue_id
    rogue_dir.mkdir(parents=True, exist_ok=True)
    (rogue_dir / "meta.json").write_text(
        json.dumps(
            {
                "run_id": rogue_id,
                "status": "succeeded",
                "source_repo_root": str(repo_dir),
                "worktree_path": str(ext_wt),
                "worktree_branch": "codex-delegate/rogue",
                "worktree_cleaned": False,
            }
        ),
        encoding="utf-8",
    )

    res_rogue_clean = run_cli(["cleanup", rogue_id], env=env)
    assert res_rogue_clean.returncode != 0
    assert ext_wt.is_dir(), "External user worktree outside <cache>/worktrees/ must NEVER be removed by cleanup!"
    assert (ext_wt / "uncommitted_user_work.txt").read_text(encoding="utf-8") == "DO NOT DELETE\n"


def test_fork_write_creates_fresh_worktree_and_readonly_reply_resolves_prior_worktree(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    fake_codex = make_fake_codex(home / ".local" / "bin" / "codex")
    cache_dir = tmp_path / "cache"
    capture_file = tmp_path / "capture.json"
    repo_dir = init_git_repo(tmp_path / "repo")
    tid_a = "0195f3a0-aaaa-7111-8222-333344445555"

    base_env = {
        "HOME": str(home),
        "PATH": f"{fake_codex.parent}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "CODEX_DELEGATE_CACHE_DIR": str(cache_dir),
        "FAKE_CODEX_CAPTURE": str(capture_file),
        "FAKE_CODEX_THREAD_ID": tid_a,
    }

    # 1. Initial `start --write` inside `pkg/` creates isolated worktree wt_a and edits `pkg/draft.py`
    r_start = run_cli(
        ["start", "--write", "--cwd", str(repo_dir / "pkg")],
        env={
            **base_env,
            "FAKE_CODEX_WRITE_RELPATH": "draft.py",
            "FAKE_CODEX_WRITE_CONTENT": "DRAFT = 1\n",
        },
        input_text="Write draft.py",
    )
    assert r_start.returncode == 0, r_start.stderr
    wt_a = cache_dir / "worktrees" / extract_run_id(r_start.stdout)
    assert (wt_a / "pkg" / "draft.py").is_file()

    # 2. Read-only `reply <tid>` runs inside wt_a/pkg (seeing draft.py) while strictly enforcing read-only sandbox
    r_ro_tid = run_cli(
        ["reply", tid_a],
        env=base_env,
        input_text="Inspect draft.py in read-only mode",
    )
    assert r_ro_tid.returncode == 0, r_ro_tid.stderr
    cap_ro_tid = json.loads(capture_file.read_text(encoding="utf-8"))
    assert 'sandbox_mode="read-only"' in cap_ro_tid["argv"]
    assert Path(cap_ro_tid["effective_dir"]).resolve() == (wt_a / "pkg").resolve()

    # 3. Read-only `reply last` (with explicit --cwd mapped from source repo subdir) atomically resolves tid_a + wt_a/pkg
    r_ro_last = run_cli(
        ["reply", "last", "--cwd", str(repo_dir / "pkg")],
        env=base_env,
        input_text="Inspect via reply last",
    )
    assert r_ro_last.returncode == 0, r_ro_last.stderr
    cap_ro_last = json.loads(capture_file.read_text(encoding="utf-8"))
    assert 'sandbox_mode="read-only"' in cap_ro_last["argv"]
    assert Path(cap_ro_last["effective_dir"]).resolve() == (wt_a / "pkg").resolve()
    assert cap_ro_last["argv"][-2:] == [tid_a, "-"]

    # 4. `fork <tid> --write` WITHOUT `--new-worktree` creates its own fresh isolated worktree by default
    r_fork_w = run_cli(
        ["fork", tid_a, "--write", "--cwd", str(repo_dir / "pkg")],
        env={
            **base_env,
            "FAKE_CODEX_THREAD_ID": "0195f3a0-bbbb-7111-8222-333344446666",
            "FAKE_CODEX_WRITE_RELPATH": "fork_branch.py",
            "FAKE_CODEX_WRITE_CONTENT": "FORK_DEFAULT = True\n",
        },
        input_text="Fork into default isolated worktree",
    )
    assert r_fork_w.returncode == 0, r_fork_w.stderr
    fork_run_id = extract_run_id(r_fork_w.stdout)
    fork_meta = json.loads((cache_dir / "runs" / fork_run_id / "meta.json").read_text(encoding="utf-8"))
    wt_fork = Path(fork_meta["worktree_path"])
    assert wt_fork.resolve() != wt_a.resolve(), "fork --write must create a new isolated worktree by default"
    assert fork_meta["worktree_reused"] is False
    assert (wt_fork / "pkg" / "fork_branch.py").is_file()
    assert not (wt_a / "pkg" / "fork_branch.py").exists()


def test_signal_cancellation_with_sigterm_ignoring_child_and_zombie_reaping_without_procfs(
    tmp_path: Path,
    monkeypatch,
) -> None:
    import importlib.util
    import signal
    import time

    # 1. Stubborn child that traps SIGTERM: sending SIGTERM to codex_run.py while blocked in unbounded wait
    # must NOT re-entrantly deadlock _waitpid_lock inside the signal handler and must escalate to SIGKILL cleanly.
    home = tmp_path / "home"
    home.mkdir()
    cache_dir = tmp_path / "cache"
    runs_dir = cache_dir / "runs"
    ready_file = tmp_path / "stubborn_ready.pid"
    prompt_file = tmp_path / "prompt.txt"
    prompt_file.write_text("Stubborn child test\n", encoding="utf-8")

    write_executable(
        home / ".local" / "bin" / "codex",
        f"#!{sys.executable}\n"
        "import os, signal, time\n"
        "from pathlib import Path\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        f"Path({str(ready_file)!r}).write_text(str(os.getpid()), encoding='utf-8')\n"
        "time.sleep(60)\n",
    )

    env = {
        "HOME": str(home),
        "PATH": f"{home / '.local' / 'bin'}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "CODEX_DELEGATE_CACHE_DIR": str(cache_dir),
    }

    bg = subprocess.Popen(
        [sys.executable, str(SCRIPT_PATH), "start", "--prompt-file", str(prompt_file)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        run_dir, meta_running = wait_for_running_run(runs_dir, ready_file, existing_ids=set())
        stubborn_pid = int(ready_file.read_text(encoding="utf-8").strip())
        # Give main thread 50ms to enter unbounded wait so SIGTERM hits while waiting
        time.sleep(0.05)

        os.kill(bg.pid, signal.SIGTERM)
        out, _ = bg.communicate(timeout=4.5)
        assert bg.returncode == 128 + signal.SIGTERM
        assert "status=cancelled" in out
        assert not pid_is_alive(stubborn_pid)
        meta_final = json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))
        assert meta_final["status"] == "cancelled"
    finally:
        if bg.poll() is None:
            bg.kill()
            bg.wait(timeout=2)
        if ready_file.is_file():
            try:
                os.kill(int(ready_file.read_text(encoding="utf-8").strip()), signal.SIGKILL)
            except OSError:
                pass

    # 2. On systems without /proc (e.g. macOS), terminate_process_group must reap proc via proc.poll()
    # BEFORE probing os.killpg(pgid, 0) so a zombie group leader does not stall for 2.5s.
    spec = importlib.util.spec_from_file_location("codex_run_mod", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    orig_is_dir = Path.is_dir
    monkeypatch.setattr(
        Path,
        "is_dir",
        lambda self: False if str(self) == "/proc" else orig_is_dir(self),
    )

    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        start_new_session=True,
    )
    t0 = time.monotonic()
    mod.terminate_process_group(child)
    elapsed = time.monotonic() - t0
    assert child.poll() is not None
    assert elapsed < 0.8, f"Expected fast zombie reaping without /proc, stalled for {elapsed:.2f}s"


def test_relative_codex_bin_live_proxy_status_and_adversarial_multicommit_diff(
    tmp_path: Path,
) -> None:
    import socket

    home = tmp_path / "home"
    home.mkdir()
    cache_dir = tmp_path / "cache"
    capture_file = tmp_path / "capture.json"

    # 1. Relative CODEX_BIN="./rel_bin/codex" resolves to abspath before Popen(..., cwd=effective_cwd)
    caller_dir = tmp_path / "caller_cwd"
    caller_dir.mkdir()
    make_fake_codex(caller_dir / "rel_bin" / "codex")
    other_work_dir = tmp_path / "other_cwd"
    other_work_dir.mkdir()

    rel_env = {
        "HOME": str(home),
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "CODEX_BIN": "./rel_bin/codex",
        "CODEX_DELEGATE_CACHE_DIR": str(cache_dir),
        "FAKE_CODEX_CAPTURE": str(capture_file),
    }
    res_rel = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_PATH),
            "start",
            "--cwd",
            str(other_work_dir),
            "--skip-git-repo-check",
        ],
        cwd=caller_dir,
        env=rel_env,
        input="Run with relative CODEX_BIN",
        text=True,
        capture_output=True,
        timeout=15,
    )
    assert res_rel.returncode == 0, res_rel.stderr

    # 2. Live proxy TCP reachability in `status` (None when absent, True when listening, False when closed)
    nvm_bin = make_version_shim(
        home / ".nvm" / "versions" / "node" / "v22.4.0" / "bin" / "codex",
        "codex-cli 0.172.0",
    )
    write_executable(
        home / ".local" / "bin" / "codex",
        f"#!{sys.executable}\n"
        "import subprocess, sys\n"
        f"sys.exit(subprocess.call([{str(nvm_bin)!r}, *sys.argv[1:]]))\n",
    )
    status_env_none = {
        "HOME": str(home),
        "PATH": "/usr/bin:/bin",
        "CODEX_DELEGATE_CACHE_DIR": str(cache_dir),
    }
    st_none = json.loads(run_cli(["status"], env=status_env_none).stdout)
    assert st_none["proxy_url"] is None
    assert st_none["proxy_reachable"] is None

    proxy_env_file = home / ".config" / "codex" / "clash-proxy.env"
    proxy_env_file.parent.mkdir(parents=True, exist_ok=True)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(2)
        live_port = listener.getsockname()[1]
        proxy_env_file.write_text(f'export HTTPS_PROXY="http://127.0.0.1:{live_port}"\n', encoding="utf-8")
        st_live = json.loads(run_cli(["status"], env=status_env_none).stdout)
        assert st_live["proxy_url"] == f"http://127.0.0.1:{live_port}"
        assert st_live["proxy_reachable"] is True

    # Once the listener socket is closed, TCP check reports proxy_reachable == False
    st_closed = json.loads(run_cli(["status"], env=status_env_none).stdout)
    assert st_closed["proxy_url"] == f"http://127.0.0.1:{live_port}"
    assert st_closed["proxy_reachable"] is False

    # Env HTTPS_PROXY override also works directly
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s_closed:
        s_closed.bind(("127.0.0.1", 0))
        dead_port = s_closed.getsockname()[1]
    st_env_proxy = json.loads(
        run_cli(["status"], env={**status_env_none, "HTTPS_PROXY": f"http://127.0.0.1:{dead_port}"}).stdout
    )
    assert st_env_proxy["proxy_url"] == f"http://127.0.0.1:{dead_port}"
    assert st_env_proxy["proxy_reachable"] is False

    # 3. `adversarial-review` auto-detects <merge_base>..HEAD on clean multi-commit feature branch ahead of main
    repo_dir = tmp_path / "branch_repo"
    repo_dir.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo_dir, check=True)
    (repo_dir / "a.py").write_text("A = 0\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "base on main"], cwd=repo_dir, check=True, capture_output=True)
    base_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo_dir, check=True, capture_output=True, text=True
    ).stdout.strip()

    subprocess.run(["git", "checkout", "-b", "feat/multi-commit"], cwd=repo_dir, check=True, capture_output=True)
    (repo_dir / "a.py").write_text("A = 1\n", encoding="utf-8")
    subprocess.run(["git", "commit", "-am", "feat commit 1"], cwd=repo_dir, check=True, capture_output=True)
    (repo_dir / "b.py").write_text("B = 2\n", encoding="utf-8")
    subprocess.run(["git", "add", "b.py"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "feat commit 2"], cwd=repo_dir, check=True, capture_output=True)

    fake_codex = make_fake_codex(tmp_path / "fake_bin" / "codex")
    adv_env = {
        "HOME": str(home),
        "PATH": f"{fake_codex.parent}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "CODEX_BIN": str(fake_codex),
        "CODEX_DELEGATE_CACHE_DIR": str(cache_dir),
        "FAKE_CODEX_CAPTURE": str(capture_file),
    }
    res_adv_branch = run_cli(["adversarial-review", "--cwd", str(repo_dir)], env=adv_env)
    assert res_adv_branch.returncode == 0, res_adv_branch.stderr
    adv_stdin = json.loads(capture_file.read_text(encoding="utf-8"))["stdin"]
    assert f"{base_sha}..HEAD" in adv_stdin, (
        f"Expected multi-commit branch range {base_sha}..HEAD in diff_scope, got:\n{adv_stdin}"
    )

    # On `main` itself (HEAD == main, clean working tree), falls back to inspecting HEAD
    subprocess.run(["git", "checkout", "main"], cwd=repo_dir, check=True, capture_output=True)
    res_adv_main = run_cli(["adversarial-review", "--cwd", str(repo_dir)], env=adv_env)
    assert res_adv_main.returncode == 0, res_adv_main.stderr
    adv_main_stdin = json.loads(capture_file.read_text(encoding="utf-8"))["stdin"]
    assert "..HEAD" not in adv_main_stdin
    assert "git show HEAD" in adv_main_stdin


def test_cancel_skips_recycled_pids_and_cleanup_respects_git_worktree_lock(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    fake_codex = make_fake_codex(home / ".local" / "bin" / "codex")
    cache_dir = tmp_path / "cache"
    repo_dir = init_git_repo(tmp_path / "repo")

    env = {
        "HOME": str(home),
        "PATH": f"{fake_codex.parent}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "CODEX_DELEGATE_CACHE_DIR": str(cache_dir),
    }

    # 1. Start an unrelated live bystander process, then forge a stale running meta.json
    # pointing at bystander.pid with a mismatched start_id -> `cancel` must NOT kill bystander!
    bystander = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        stale_run_id = "20261130T000000Z-start-deadbeef"
        stale_dir = cache_dir / "runs" / stale_run_id
        stale_dir.mkdir(parents=True)
        (stale_dir / "meta.json").write_text(
            json.dumps(
                {
                    "run_id": stale_run_id,
                    "subcommand": "start",
                    "status": "running",
                    "runner_pid": bystander.pid,
                    "runner_start_id": "proc_starttime:0",
                    "pid": bystander.pid,
                    "pid_start_id": "proc_starttime:0",
                    "pgid": bystander.pid,
                    "errors": [],
                }
            ),
            encoding="utf-8",
        )
        res_cancel = run_cli(["cancel", stale_run_id], env=env)
        assert res_cancel.returncode == 0, res_cancel.stderr
        assert bystander.poll() is None, "cancel signaled an unrelated recycled PID!"
        updated_meta = json.loads((stale_dir / "meta.json").read_text(encoding="utf-8"))
        assert updated_meta["status"] == "cancelled"
    finally:
        bystander.terminate()
        bystander.wait(timeout=3)

    # 2. Create a real delegated worktree, lock it with `git worktree lock`, and confirm
    # `cleanup` surfaces Git's refusal rather than deleting the locked worktree directory!
    res_wt = run_cli(["start", "--write", "--cwd", str(repo_dir)], env=env, input_text="No-op")
    assert res_wt.returncode == 0, res_wt.stderr
    wt_run_id = extract_run_id(res_wt.stdout)
    wt_path = cache_dir / "worktrees" / wt_run_id
    assert wt_path.is_dir()

    subprocess.run(["git", "worktree", "lock", str(wt_path)], cwd=repo_dir, check=True, capture_output=True)
    res_clean_locked = run_cli(["cleanup", wt_run_id], env=env)
    assert res_clean_locked.returncode != 0
    assert wt_path.is_dir(), "cleanup deleted a git-locked worktree!"

    subprocess.run(["git", "worktree", "unlock", str(wt_path)], cwd=repo_dir, check=True, capture_output=True)
    res_clean_unlocked = run_cli(["cleanup", wt_run_id], env=env)
    assert res_clean_unlocked.returncode == 0, res_clean_unlocked.stderr
    assert not wt_path.exists()


def test_telemetry_warnings_live_meta_and_rollout_context_usage(tmp_path: Path) -> None:
    import time

    home = tmp_path / "home"
    home.mkdir()
    cache_dir = tmp_path / "cache"
    cfg_path = home / ".codex" / "config.toml"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text('model = "gpt-6.2-sol"\nmodel_reasoning_effort = "high"\n', encoding="utf-8")

    # Create a matching rollout file with realistic 10-step cache hits vs final context occupancy
    tid = "01a22ffe-46c7-7f30-a2f1-2e0e7f82a0a2"
    rollout_dir = home / ".codex" / "sessions" / "2026" / "12" / "01"
    rollout_dir.mkdir(parents=True, exist_ok=True)
    rollout_file = rollout_dir / f"rollout-2026-12-01T13-05-25-{tid}.jsonl"
    rollout_file.write_text(
        "\n".join(
            [
                json.dumps({"type": "session_meta", "payload": {"id": tid}}),
                json.dumps({"type": "turn_context", "payload": {"model": "gpt-6.2-sol"}}),
                json.dumps(
                    {
                        "type": "event_msg",
                        "payload": {
                            "type": "token_count",
                            "info": {
                                "total_token_usage": {
                                    "input_tokens": 909717,
                                    "cached_input_tokens": 765824,
                                    "output_tokens": 12544,
                                    "reasoning_output_tokens": 2543,
                                },
                                "last_token_usage": {
                                    "input_tokens": 154786,
                                    "cached_input_tokens": 149888,
                                    "output_tokens": 6865,
                                },
                                "model_context_window": 828400,
                            },
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    # Custom fake codex that emits thread.started + item.error + progress message, sleeps briefly
    # so we can verify live meta.json updates, then emits final agent_message + turn.completed
    slow_codex = write_executable(
        home / ".local" / "bin" / "codex",
        f"""#!{sys.executable}
import json, os, sys, time
from pathlib import Path
argv = sys.argv[1:]
if "--version" in argv:
    print("codex-cli 0.172.0")
    sys.exit(0)
_ = sys.stdin.read()
exit_code = int(os.environ.get("TEST_EXIT_CODE", "0"))
print(json.dumps({{"type": "thread.started", "thread_id": {tid!r}}}), flush=True)
print(json.dumps({{"type": "item.completed", "item": {{"id": "item_0", "type": "error", "message": "Configured service tier ultrafast is not supported"}}}}), flush=True)
print(json.dumps({{"type": "item.completed", "item": {{"id": "item_1", "type": "agent_message", "text": "Intermediate progress chatter"}}}}), flush=True)
print(json.dumps({{"type": "item.completed", "item": {{"id": "item_2", "type": "command_execution", "command": "ls", "exit_code": 0}}}}), flush=True)
delay = float(os.environ.get("TEST_DELAY", "0"))
if delay > 0:
    time.sleep(delay)
if exit_code != 0:
    sys.exit(exit_code)
print(json.dumps({{"type": "item.completed", "item": {{"id": "item_3", "type": "agent_message", "text": "Final concise answer"}}}}), flush=True)
print(json.dumps({{"type": "turn.completed", "usage": {{"input_tokens": 909717, "cached_input_tokens": 765824, "cache_write_input_tokens": 0, "output_tokens": 12544, "reasoning_output_tokens": 2543}}}}), flush=True)
sys.exit(0)
""",
    )

    env = {
        "HOME": str(home),
        "PATH": f"{slow_codex.parent}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "CODEX_DELEGATE_CACHE_DIR": str(cache_dir),
        "TEST_DELAY": "1.2",
    }

    # 1. Start async and verify live meta.json gets thread_id + progress + effective model WHILE RUNNING
    proc = subprocess.Popen(
        [sys.executable, str(SCRIPT_PATH), "start", "-"],
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert proc.stdin is not None
    proc.stdin.write("Inspect telemetry")
    proc.stdin.close()

    live_tid_seen = None
    live_model_seen = None
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and proc.poll() is None:
        metas = list((cache_dir / "runs").glob("*/meta.json")) if (cache_dir / "runs").is_dir() else []
        if metas:
            try:
                m = json.loads(metas[0].read_text(encoding="utf-8"))
                if m.get("status") == "running" and m.get("thread_id") == tid:
                    live_tid_seen = m["thread_id"]
                    live_model_seen = m.get("model")
                    break
            except (OSError, json.JSONDecodeError):
                pass
        time.sleep(0.05)

    assert proc.stdout is not None and proc.stderr is not None
    proc.wait(timeout=15)
    stdout = proc.stdout.read()
    stderr = proc.stderr.read()
    assert proc.returncode == 0, stderr
    assert live_tid_seen == tid, "meta.json must populate thread_id live before process exits"
    assert live_model_seen == "gpt-6.2-sol", "meta.json must resolve effective model from config.toml"

    run_id = extract_run_id(stdout)
    header = stdout.splitlines()[0]
    assert "tokens(in=909717, cached=765824, out=12544)" in header
    assert "net_in=143893" in header
    assert "ctx=154786/828400" in header
    assert "warnings=1" in header

    meta = json.loads((cache_dir / "runs" / run_id / "meta.json").read_text(encoding="utf-8"))
    assert meta["model"] == "gpt-6.2-sol"
    assert meta["errors"] == []
    assert meta["warnings"] == ["Configured service tier ultrafast is not supported"]
    assert meta["net_new_input_tokens"] == 143893
    assert meta["token_usage"]["reasoning_output_tokens"] == 2543
    assert meta["context_usage"]["context_tokens"] == 154786
    assert meta["context_usage"]["context_window"] == 828400
    assert meta["progress"]["completed_commands"] == 1

    # -o fallback must keep only the final agent_message, not intermediate progress chatter
    last_msg = (cache_dir / "runs" / run_id / "last_message.md").read_text(encoding="utf-8")
    assert last_msg == "Final concise answer"

    # 2. On nonzero exit where error only appeared as item.completed(type="error"), surface it in meta["errors"]
    res_fail = run_cli(["start"], env={**env, "TEST_DELAY": "0", "TEST_EXIT_CODE": "1"}, input_text="Fail check")
    assert res_fail.returncode == 1
    fail_run_id = extract_run_id(res_fail.stdout)
    fail_meta = json.loads((cache_dir / "runs" / fail_run_id / "meta.json").read_text(encoding="utf-8"))
    assert "Configured service tier ultrafast is not supported" in fail_meta["errors"]


def test_fresh_memory_isolation_untracked_adversarial_review_and_security_hardening(tmp_path: Path) -> None:
    import socket
    import xml.etree.ElementTree as ET

    home = tmp_path / "home"
    home.mkdir()
    cache_dir = tmp_path / "cache"
    capture_file = tmp_path / "capture.json"
    fake_codex = make_fake_codex(home / ".local" / "bin" / "codex")
    repo_dir = init_git_repo(tmp_path / "repo")

    env = {
        "HOME": str(home),
        "PATH": f"{fake_codex.parent}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "CODEX_DELEGATE_CACHE_DIR": str(cache_dir),
        "FAKE_CODEX_CAPTURE": str(capture_file),
    }

    # 1. `start --fresh` disables Codex persistent memories by default; `--with-memories` opts back in;
    # plain `start` does not inject memory-disable overrides.
    r_plain = run_cli(["start", "--cwd", str(repo_dir)], env=env, input_text="Plain start")
    assert r_plain.returncode == 0, r_plain.stderr
    plain_argv = json.loads(capture_file.read_text(encoding="utf-8"))["argv"]
    assert "features.memories=false" not in plain_argv
    plain_meta = json.loads((cache_dir / "runs" / extract_run_id(r_plain.stdout) / "meta.json").read_text(encoding="utf-8"))
    assert plain_meta["memories_disabled"] is False

    r_fresh = run_cli(["start", "--fresh", "--cwd", str(repo_dir)], env=env, input_text="Fresh blind start")
    assert r_fresh.returncode == 0, r_fresh.stderr
    fresh_argv = json.loads(capture_file.read_text(encoding="utf-8"))["argv"]
    assert "features.memories=false" in fresh_argv
    assert "memories.use_memories=false" in fresh_argv
    assert "memories.generate_memories=false" in fresh_argv
    fresh_meta = json.loads((cache_dir / "runs" / extract_run_id(r_fresh.stdout) / "meta.json").read_text(encoding="utf-8"))
    assert fresh_meta["memories_disabled"] is True

    r_optin = run_cli(
        ["start", "--fresh", "--with-memories", "--cwd", str(repo_dir)],
        env=env,
        input_text="Fresh with opt-in memories",
    )
    assert r_optin.returncode == 0, r_optin.stderr
    optin_argv = json.loads(capture_file.read_text(encoding="utf-8"))["argv"]
    assert "features.memories=false" not in optin_argv
    optin_meta = json.loads((cache_dir / "runs" / extract_run_id(r_optin.stdout) / "meta.json").read_text(encoding="utf-8"))
    assert optin_meta["memories_disabled"] is False

    # 2. `adversarial-review --files` disables memories and detects untracked (`??`) target files cleanly
    untracked_doc = repo_dir / "docs" / "draft_plan.md"
    untracked_doc.parent.mkdir(parents=True, exist_ok=True)
    untracked_doc.write_text("# Draft Plan\n", encoding="utf-8")
    spec_file = tmp_path / "brief.md"
    spec_file.write_text("# Resolution Brief\n- Keep Section 3.1 flat\n", encoding="utf-8")

    r_adv = run_cli(
        [
            "adversarial-review",
            "--fresh",
            "--spec",
            str(spec_file),
            "--files",
            "docs/draft_plan.md",
            "--cwd",
            str(repo_dir),
        ],
        env=env,
    )
    assert r_adv.returncode == 0, r_adv.stderr
    adv_captured = json.loads(capture_file.read_text(encoding="utf-8"))
    assert "features.memories=false" in adv_captured["argv"]
    adv_xml = ET.fromstring(f"<root>\n{adv_captured['stdin']}\n</root>")
    diff_scope_el = adv_xml.find("./review_target/diff_scope")
    target_files_el = adv_xml.find("./review_target/target_files")
    assert diff_scope_el is not None and diff_scope_el.text is not None
    assert target_files_el is not None and target_files_el.text is not None
    assert "docs/draft_plan.md" in target_files_el.text
    assert "untracked" in diff_scope_el.text.lower()
    adv_meta = json.loads((cache_dir / "runs" / extract_run_id(r_adv.stdout) / "meta.json").read_text(encoding="utf-8"))
    assert adv_meta["memories_disabled"] is True
    assert adv_meta["untracked_targets"] == ["docs/draft_plan.md"]

    # 3. Hardened FORBIDDEN_CONFIG_KEYS rejects sandbox_workspace_write & profile overrides,
    # and --fresh rejects -c overrides trying to silently re-enable memories
    for bad_cfg in (
        'sandbox_workspace_write.writable_roots=["/"]',
        "sandbox_workspace_write.network_access=true",
        'profile="unsafe_admin"',
        'sandbox_custom="bypass"',
    ):
        r_bad = run_cli(["start", "-c", bad_cfg, "--cwd", str(repo_dir)], env=env, input_text="Blocked")
        assert r_bad.returncode == 2, f"Expected config override {bad_cfg!r} to be rejected"

    r_mem_bypass = run_cli(
        ["start", "--fresh", "-c", "memories.use_memories=true", "--cwd", str(repo_dir)],
        env=env,
        input_text="Memory bypass attempt",
    )
    assert r_mem_bypass.returncode == 2, "Expected --fresh -c memories override to be rejected"

    # 4. Proxy env parser expands $VAR / ${VAR} references safely
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    try:
        proxy_env_file = home / ".config" / "codex" / "clash-proxy.env"
        proxy_env_file.parent.mkdir(parents=True, exist_ok=True)
        proxy_env_file.write_text(
            f'export BASE_PROXY="http://127.0.0.1:{port}"\nexport HTTPS_PROXY="$BASE_PROXY"\n',
            encoding="utf-8",
        )
        res_st = run_cli(["status"], env={**env, "CODEX_BIN": ""})
        assert res_st.returncode == 0, res_st.stderr
        st_data = json.loads(res_st.stdout)
        assert st_data["proxy_url"] == f"http://127.0.0.1:{port}"
        assert st_data["proxy_reachable"] is True
    finally:
        srv.close()

    # 5. Cleanup does NOT treat a stale worktree with a recycled PID (mismatched pid_start_id) as active
    r_wt = run_cli(["start", "--write", "--cwd", str(repo_dir)], env=env, input_text="Make worktree")
    assert r_wt.returncode == 0, r_wt.stderr
    wt_rid = extract_run_id(r_wt.stdout)
    wt_meta_path = cache_dir / "runs" / wt_rid / "meta.json"
    bystander = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        wt_meta = json.loads(wt_meta_path.read_text(encoding="utf-8"))
        wt_meta["status"] = "running"
        wt_meta["pid"] = bystander.pid
        wt_meta["pid_start_id"] = "proc_starttime:0"
        wt_meta["runner_pid"] = bystander.pid
        wt_meta["runner_start_id"] = "proc_starttime:0"
        wt_meta_path.write_text(json.dumps(wt_meta, indent=2), encoding="utf-8")

        r_clean = run_cli(["cleanup", wt_rid], env=env)
        assert r_clean.returncode == 0, f"Recycled PID should not block cleanup: {r_clean.stderr}"
        assert not (cache_dir / "worktrees" / wt_rid).exists()
    finally:
        bystander.terminate()
        bystander.wait(timeout=3)

    # 6. `cancel` TOCTOU guard: if the runner finishes with `status="succeeded"` while cancel waits,
    # cancel MUST NOT overwrite the terminal `succeeded` status with `cancelled`.
    race_rid = "20261201T000000Z-start-race0001"
    race_dir = cache_dir / "runs" / race_rid
    race_dir.mkdir(parents=True)
    race_meta_path = race_dir / "meta.json"
    finisher = subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                "import json, signal, time; "
                "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                "time.sleep(0.2); "
                f"p = {str(race_meta_path)!r}; "
                "d = json.loads(open(p).read()); "
                "d['status'] = 'succeeded'; d['exit_code'] = 0; "
                "open(p, 'w').write(json.dumps(d))"
            ),
        ]
    )
    try:
        import importlib.util

        spec = importlib.util.spec_from_file_location("codex_run_mod", str(SCRIPT_PATH))
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        fin_start_id = mod.get_process_start_id(finisher.pid)
        race_meta_path.write_text(
            json.dumps(
                {
                    "run_id": race_rid,
                    "subcommand": "start",
                    "status": "running",
                    "runner_pid": finisher.pid,
                    "runner_start_id": fin_start_id,
                    "pid": None,
                    "pid_start_id": None,
                    "pgid": None,
                    "errors": [],
                }
            ),
            encoding="utf-8",
        )
        r_race = run_cli(["cancel", race_rid], env=env)
        assert r_race.returncode == 0, r_race.stderr
        race_out = json.loads(r_race.stdout)
        assert race_rid in race_out["already_finished"]
        assert race_rid not in race_out["cancelled"]
        final_race_meta = json.loads(race_meta_path.read_text(encoding="utf-8"))
        assert final_race_meta["status"] == "succeeded"
    finally:
        finisher.wait(timeout=5)


def test_status_parses_multiline_toml_arrays_and_fallback(tmp_path: Path) -> None:
    """config.toml with multiline arrays and dates must parse cleanly on tomllib and fallback."""
    home = tmp_path / "home"
    sys_bin = tmp_path / "sys_bin"
    sys_bin.mkdir(parents=True)
    make_fake_codex(sys_bin / "codex")

    codex_cfg = home / ".codex" / "config.toml"
    codex_cfg.parent.mkdir(parents=True, exist_ok=True)
    raw_toml = (
        "# Multiline array before scalar defaults\n"
        "notify = [\n"
        '  "terminal-notifier",\n'
        '  "-title",\n'
        '  "Codex"\n'
        "]\n"
        "last_checked = 2026-12-01\n"
        'model = "gpt-6-astra"\n'
        'model_reasoning_effort = "xhigh"\n'
        'service_tier = "default"\n'
        "\n"
        '[projects."/other"]\n'
        'model = "gpt-4.1-mini"\n'
    )
    codex_cfg.write_text(raw_toml, encoding="utf-8")

    env = {"HOME": str(home), "PATH": str(sys_bin)}
    res = run_cli(["status"], env=env)
    assert res.returncode == 0, res.stderr
    data = json.loads(res.stdout)

    cfg = data["config"]
    assert cfg["model"] == "gpt-6-astra"
    assert cfg["model_reasoning_effort"] == "xhigh"
    assert cfg["reasoning_effort"] == "xhigh"
    assert cfg["top_level"]["service_tier"] == "default"
    if sys.version_info >= (3, 11):
        assert cfg["top_level"]["notify"] == ["terminal-notifier", "-title", "Codex"]
        assert cfg["top_level"]["last_checked"] == "2026-12-01"

    # Also verify Python < 3.11 fallback scanner handles multiline arrays (including nested `[`).
    import importlib.util

    spec = importlib.util.spec_from_file_location("codex_run_toml_fb", str(SCRIPT_PATH))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    fallback_toml = (
        "notify = [\n"
        '  ["nested", "entry"],\n'
        '  "ok"\n'
        "]\n"
        'model = "gpt-6-astra"\n'
        'model_reasoning_effort = "high"\n'
        "\n"
        "[nested]\n"
        'model = "should-not-override"\n'
    )
    fb = mod._parse_toml_top_level_fallback(fallback_toml)
    assert "notify" not in fb
    assert fb["model"] == "gpt-6-astra"
    assert fb["model_reasoning_effort"] == "high"


def test_max_inline_bytes_env_override_and_validation(tmp_path: Path) -> None:
    """CODEX_DELEGATE_MAX_INLINE_BYTES configures default cap; CLI flag takes precedence."""
    home = tmp_path / "home"
    sys_bin = tmp_path / "sys_bin"
    sys_bin.mkdir(parents=True)
    make_fake_codex(sys_bin / "codex")

    reply_body = "ENV_CAP_START\n" + ("a" * 1600) + "\nENV_CAP_END"
    reply_file = tmp_path / "reply.md"
    reply_file.write_text(reply_body, encoding="utf-8")

    cache_dir = tmp_path / "cache"
    base_env = {
        "HOME": str(home),
        "PATH": str(sys_bin),
        "CODEX_DELEGATE_CACHE_DIR": str(cache_dir),
        "FAKE_CODEX_RESPONSE_FILE": str(reply_file),
    }

    # 1. Env var triggers truncation when smaller than response.
    res_env_cap = run_cli(
        ["start"],
        env={**base_env, "CODEX_DELEGATE_MAX_INLINE_BYTES": "600"},
        input_text="Check env cap truncation",
    )
    assert res_env_cap.returncode == 0, res_env_cap.stderr
    assert "[TRUNCATED:" in res_env_cap.stdout
    assert "inline limit 600 bytes" in res_env_cap.stdout

    # 2. Explicit CLI --max-inline-bytes overrides env var.
    res_cli_override = run_cli(
        ["start", "--max-inline-bytes", "4000"],
        env={**base_env, "CODEX_DELEGATE_MAX_INLINE_BYTES": "600"},
        input_text="Check CLI override over env cap",
    )
    assert res_cli_override.returncode == 0, res_cli_override.stderr
    assert "[TRUNCATED:" not in res_cli_override.stdout
    assert reply_body in res_cli_override.stdout

    # 3. Invalid env var fails fast with exit code 2.
    res_bad_env = run_cli(
        ["start"],
        env={**base_env, "CODEX_DELEGATE_MAX_INLINE_BYTES": "not-a-number"},
        input_text="Invalid env cap",
    )
    assert res_bad_env.returncode == 2
    assert "CODEX_DELEGATE_MAX_INLINE_BYTES" in res_bad_env.stderr

    res_zero_env = run_cli(
        ["start"],
        env={**base_env, "CODEX_DELEGATE_MAX_INLINE_BYTES": "0"},
        input_text="Zero env cap",
    )
    assert res_zero_env.returncode == 2
    assert "CODEX_DELEGATE_MAX_INLINE_BYTES" in res_zero_env.stderr




