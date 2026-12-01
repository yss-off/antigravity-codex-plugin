#!/usr/bin/env python3
"""Zero-dependency Delegation Runner CLI for asynchronous Codex Thread execution."""

from __future__ import annotations

import argparse
import contextlib
from datetime import date, datetime, time as dt_time, timezone
try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]
import json
import math
import os
from pathlib import Path
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
try:
    import tomllib
except ImportError:  # pragma: no cover - Python < 3.11 fallback
    tomllib = None  # type: ignore[assignment]
from typing import Any, Dict, List, Optional, Tuple
import urllib.parse
import uuid
from xml.sax.saxutils import escape as xml_escape, quoteattr as xml_quoteattr

ANSI_ESCAPE_RE = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")
DEFAULT_MAX_INLINE_BYTES = 8192
DEFAULT_CACHE_MAX_AGE_DAYS = 14.0
DEFAULT_CACHE_MAX_RUNS = 100
VALID_REASONING_EFFORTS = {"minimal", "low", "medium", "high", "xhigh"}


def strip_ansi(text: str) -> str:
    return ANSI_ESCAPE_RE.sub("", text)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_run_id(subcommand: str) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{stamp}-{subcommand}-{uuid.uuid4().hex[:8]}"


def get_home_dir() -> Path:
    env_home = os.environ.get("HOME", "").strip()
    if env_home:
        return Path(env_home)
    return Path.home()


def expand_path(raw: str, home: Path) -> Path:
    if raw == "~":
        expanded = str(home)
    elif raw.startswith("~/"):
        expanded = str(home / raw[2:])
    else:
        expanded = os.path.expanduser(raw)
    return Path(os.path.abspath(expanded))


def parse_semver(version_str: str) -> Tuple[int, ...]:
    nums = [int(x) for x in re.findall(r"\d+", version_str)]
    return tuple(nums) if nums else (0,)


def discover_nvm_codex_bins(home: Path) -> List[Dict[str, Any]]:
    nvm_root_raw = os.environ.get("NVM_DIR", "").strip()
    nvm_root = expand_path(nvm_root_raw, home) if nvm_root_raw else (home / ".nvm")
    nvm_nodes = nvm_root / "versions" / "node"
    ranked: List[Tuple[Tuple[int, ...], Tuple[int, ...], float, str, Dict[str, Any]]] = []
    if not nvm_nodes.is_dir():
        return []

    for node_dir in nvm_nodes.iterdir():
        codex_bin = node_dir / "bin" / "codex"
        if not (codex_bin.is_file() and os.access(codex_bin, os.X_OK)):
            continue
        pkg_ver = "0.0.0"
        pkg_json = node_dir / "lib" / "node_modules" / "@openai" / "codex" / "package.json"
        if pkg_json.is_file():
            try:
                data = json.loads(pkg_json.read_text(encoding="utf-8"))
                if isinstance(data.get("version"), str) and data["version"].strip():
                    pkg_ver = data["version"].strip()
            except (OSError, json.JSONDecodeError):
                pass
        try:
            mtime = codex_bin.lstat().st_mtime
        except OSError:
            mtime = 0.0
        entry = {
            "bin_dir": str(node_dir / "bin"),
            "binary_path": str(codex_bin),
            "version": pkg_ver,
            "node_version": node_dir.name,
        }
        ranked.append(
            (parse_semver(pkg_ver), parse_semver(node_dir.name), mtime, node_dir.name, entry)
        )

    ranked.sort(key=lambda item: (item[0], item[1], item[2], item[3]), reverse=True)
    return [item[4] for item in ranked]


def build_codex_env(home: Path, nvm_candidates: Optional[List[Dict[str, Any]]] = None) -> Dict[str, str]:
    env = os.environ.copy()
    if nvm_candidates is None:
        nvm_candidates = discover_nvm_codex_bins(home)

    ordered_dirs: List[str] = []
    local_bin = home / ".local" / "bin"
    if local_bin.is_dir():
        ordered_dirs.append(str(local_bin))

    for item in nvm_candidates:
        ordered_dirs.append(item["bin_dir"])

    raw_path = env.get("PATH")
    if raw_path is None:
        raw_path = os.defpath
    for entry in raw_path.split(os.pathsep):
        if entry:
            ordered_dirs.append(entry)

    deduped: List[str] = []
    seen = set()
    for d in ordered_dirs:
        if d not in seen:
            seen.add(d)
            deduped.append(d)

    env["PATH"] = os.pathsep.join(deduped)
    return env


def resolve_codex_launcher(home: Path, nvm_candidates: Optional[List[Dict[str, Any]]] = None) -> Tuple[Optional[str], str]:
    if nvm_candidates is None:
        nvm_candidates = discover_nvm_codex_bins(home)

    override = os.environ.get("CODEX_BIN", "").strip()
    if override:
        has_sep = (os.sep in override) or bool(os.altsep and os.altsep in override)
        if override.startswith("~") or has_sep:
            return str(expand_path(override, home)), "CODEX_BIN"
        found = shutil.which(override, path=os.environ.get("PATH"))
        return (os.path.abspath(found) if found else override), "CODEX_BIN"

    local_launcher = home / ".local" / "bin" / "codex"
    if local_launcher.is_file() and os.access(local_launcher, os.X_OK):
        return str(local_launcher), "local_launcher"

    if nvm_candidates:
        return nvm_candidates[0]["binary_path"], "nvm"

    sys_found = shutil.which("codex", path=os.environ.get("PATH"))
    if sys_found:
        return sys_found, "system_path"

    return None, "missing"


def resolve_underlying_codex(launcher: Optional[str], env: Dict[str, str]) -> Optional[str]:
    if not launcher:
        return None
    try:
        launcher_stat = os.stat(launcher)
    except OSError:
        return None

    for entry in env.get("PATH", "").split(os.pathsep):
        if not entry:
            continue
        candidate = os.path.join(entry, "codex")
        if not (os.path.isfile(candidate) and os.access(candidate, os.X_OK)):
            continue
        try:
            if os.path.samestat(os.stat(candidate), launcher_stat):
                continue
        except OSError:
            pass
        return candidate
    return launcher if os.path.isfile(launcher) and os.access(launcher, os.X_OK) else None


PROXY_ENV_KEYS = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy")


def _parse_shell_env_file(env_file: Path) -> Dict[str, str]:
    parsed: Dict[str, str] = {}
    if not env_file.is_file():
        return parsed
    try:
        lines = env_file.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return parsed
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export ") or line.startswith("export\t"):
            line = line[6:].strip()
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        key = k.strip()
        val = v.strip()
        if not key:
            continue
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
            quote = val[0]
            val = val[1:-1].strip()
        else:
            quote = ""
            val = val.split("#", 1)[0].strip()
        if val and quote != "'":
            def _expand_var(m: re.Match[str]) -> str:
                ref = m.group(1) or m.group(2)
                return parsed.get(ref, m.group(0))
            val = re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)", _expand_var, val)
        if val:
            parsed[key] = val
    return parsed


def _probe_proxy_tcp_reachability(proxy_url: Optional[str]) -> Optional[bool]:
    if not proxy_url:
        return None
    candidate = proxy_url if "://" in proxy_url else f"http://{proxy_url}"
    try:
        split = urllib.parse.urlsplit(candidate)
        host = split.hostname
        port = split.port
    except ValueError:
        return False
    if not host:
        return False
    if port is None:
        scheme = (split.scheme or "http").lower()
        if scheme == "https":
            port = 443
        elif scheme.startswith("socks"):
            port = 1080
        else:
            port = 80
    try:
        with socket.create_connection((host, port), timeout=1.0):
            return True
    except OSError:
        return False


def redact_proxy_url(raw_url: Optional[str]) -> Optional[str]:
    if not raw_url:
        return None
    candidate = raw_url.strip()
    if not candidate:
        return None
    has_scheme = "://" in candidate
    parse_target = candidate if has_scheme else f"http://{candidate}"
    try:
        parsed = urllib.parse.urlsplit(parse_target)
    except ValueError:
        return "[REDACTED_PROXY_URL]" if "@" in candidate else candidate
    if parsed.username is None and parsed.password is None:
        return candidate
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"***@{host}"
    if parsed.port is not None:
        netloc = f"{netloc}:{parsed.port}"
    rebuilt = urllib.parse.urlunsplit((parsed.scheme if has_scheme else "", netloc, parsed.path, parsed.query, parsed.fragment))
    return rebuilt if has_scheme else rebuilt.lstrip("/")


def inspect_proxy_launcher(home: Path, launcher: Optional[str], resolved_binary: Optional[str]) -> Dict[str, Any]:
    local_launcher = home / ".local" / "bin" / "codex"
    local_exists = local_launcher.is_file() and os.access(local_launcher, os.X_OK)
    xdg_cfg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    cfg_base = expand_path(xdg_cfg, home) if xdg_cfg else (home / ".config")
    proxy_env_path = cfg_base / "codex" / "clash-proxy.env"
    proxy_env_exists = proxy_env_path.is_file()

    env_proxy_url: Optional[str] = None
    for k in PROXY_ENV_KEYS:
        val = os.environ.get(k, "").strip()
        if val:
            env_proxy_url = val
            break
    env_proxy = env_proxy_url is not None

    wrapper_mentions_proxy = False
    if local_exists:
        try:
            head_bytes = local_launcher.read_bytes()[:4096]
            if b"\x00" not in head_bytes:
                text = head_bytes.decode("utf-8", errors="ignore").lower()
                wrapper_mentions_proxy = "proxy" in text
        except OSError:
            pass

    launcher_is_local = bool(
        launcher
        and local_exists
        and os.path.abspath(launcher) == os.path.abspath(str(local_launcher))
    )
    using_local_wrapper = bool(
        launcher_is_local
        and resolved_binary
        and os.path.abspath(resolved_binary) != os.path.abspath(launcher)
    )

    effective_proxy_url = env_proxy_url
    if effective_proxy_url is None and proxy_env_exists and launcher_is_local:
        file_vars = _parse_shell_env_file(proxy_env_path)
        for k in PROXY_ENV_KEYS:
            if file_vars.get(k):
                effective_proxy_url = file_vars[k]
                break

    proxy_reachable = _probe_proxy_tcp_reachability(effective_proxy_url)
    safe_proxy_url = redact_proxy_url(effective_proxy_url)
    return {
        "detected": bool(proxy_env_exists or env_proxy or wrapper_mentions_proxy),
        "using_local_wrapper": using_local_wrapper,
        "local_launcher_path": str(local_launcher),
        "local_launcher_exists": local_exists,
        "proxy_env_path": str(proxy_env_path),
        "proxy_env_exists": proxy_env_exists,
        "env_proxy_configured": env_proxy,
        "proxy_url": safe_proxy_url,
        "proxy_reachable": proxy_reachable,
    }


def parse_toml_scalar(raw_val: str) -> Optional[Any]:
    s = raw_val.strip()
    if not s:
        return None
    if s[0] in ('"', "'"):
        quote = s[0]
        end_idx = 1
        escaped = False
        chars: List[str] = []
        while end_idx < len(s):
            ch = s[end_idx]
            if escaped:
                chars.append(ch)
                escaped = False
            elif quote == '"' and ch == "\\":
                escaped = True
            elif ch == quote:
                return "".join(chars)
            else:
                chars.append(ch)
            end_idx += 1
        return None

    comment_split = s.split("#", 1)[0].strip()
    if comment_split == "true":
        return True
    if comment_split == "false":
        return False
    if re.fullmatch(r"[+-]?\d+", comment_split):
        return int(comment_split)
    return comment_split or None


def _json_safe_toml_value(val: Any) -> Any:
    if isinstance(val, (datetime, date, dt_time)):
        return val.isoformat()
    if isinstance(val, list):
        return [_json_safe_toml_value(item) for item in val]
    if isinstance(val, dict):
        return {str(k): _json_safe_toml_value(v) for k, v in val.items()}
    return val


def _toml_bracket_delta(line: str) -> int:
    """Count net square-bracket depth outside quotes and comments for fallback scanning."""
    depth = 0
    in_quote: Optional[str] = None
    escaped = False
    for ch in line:
        if in_quote is not None:
            if escaped:
                escaped = False
            elif in_quote == '"' and ch == "\\":
                escaped = True
            elif ch == in_quote:
                in_quote = None
            continue
        if ch == "#":
            break
        if ch in ('"', "'"):
            in_quote = ch
        elif ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
    return depth


def _parse_toml_top_level_fallback(raw_text: str) -> Dict[str, Any]:
    top_level: Dict[str, Any] = {}
    array_depth = 0
    for raw_line in raw_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if array_depth > 0:
            array_depth = max(0, array_depth + _toml_bracket_delta(line))
            continue
        if line.startswith("["):
            break
        m = re.match(r"^([A-Za-z0-9_-]+)\s*=\s*(.+)$", line)
        if not m:
            continue
        key = m.group(1)
        raw_val = m.group(2).strip()
        if raw_val.startswith("["):
            array_depth = max(0, _toml_bracket_delta(raw_val))
            continue
        val = parse_toml_scalar(raw_val)
        if val is not None:
            top_level[key] = val
    return top_level


def read_codex_config_defaults(home: Path) -> Dict[str, Any]:
    codex_home_raw = os.environ.get("CODEX_HOME", "").strip()
    codex_home = expand_path(codex_home_raw, home) if codex_home_raw else (home / ".codex")
    cfg_path = codex_home / "config.toml"
    top_level: Dict[str, Any] = {}
    exists = cfg_path.is_file()

    if exists:
        try:
            raw_text = cfg_path.read_text(encoding="utf-8", errors="replace")
            parsed_with_tomllib = False
            if tomllib is not None:
                try:
                    doc = tomllib.loads(raw_text)
                    if isinstance(doc, dict):
                        for key, val in doc.items():
                            if not isinstance(val, dict):
                                top_level[key] = _json_safe_toml_value(val)
                        parsed_with_tomllib = True
                except ValueError:
                    parsed_with_tomllib = False
            if not parsed_with_tomllib:
                top_level = _parse_toml_top_level_fallback(raw_text)
        except OSError:
            pass

    effort = top_level.get("model_reasoning_effort")
    effort_str = effort if isinstance(effort, str) else None
    return {
        "config_path": str(cfg_path),
        "exists": exists,
        "model": top_level.get("model") if isinstance(top_level.get("model"), str) else None,
        "sandbox_mode": top_level.get("sandbox_mode") if isinstance(top_level.get("sandbox_mode"), str) else None,
        "model_reasoning_effort": effort_str,
        "reasoning_effort": effort_str,
        "approval_policy": top_level.get("approval_policy") if isinstance(top_level.get("approval_policy"), str) else None,
        "top_level": top_level,
    }


def resolve_max_inline_bytes(cli_value: Optional[int]) -> int:
    if cli_value is not None:
        if cli_value <= 0:
            raise ValueError("--max-inline-bytes must be > 0.")
        return cli_value
    env_raw = os.environ.get("CODEX_DELEGATE_MAX_INLINE_BYTES", "").strip()
    if env_raw:
        try:
            parsed = int(env_raw)
        except ValueError as exc:
            raise ValueError("CODEX_DELEGATE_MAX_INLINE_BYTES must be a positive integer (> 0).") from exc
        if parsed <= 0:
            raise ValueError("CODEX_DELEGATE_MAX_INLINE_BYTES must be a positive integer (> 0).")
        return parsed
    return DEFAULT_MAX_INLINE_BYTES


def resolve_cache_dir(cli_cache_dir: Optional[str], home: Path) -> Path:
    if cli_cache_dir and cli_cache_dir.strip():
        raw = cli_cache_dir.strip()
    elif os.environ.get("CODEX_DELEGATE_CACHE_DIR", "").strip():
        raw = os.environ["CODEX_DELEGATE_CACHE_DIR"].strip()
    elif os.environ.get("XDG_CACHE_HOME", "").strip():
        raw = str(Path(os.environ["XDG_CACHE_HOME"].strip()) / "codex-delegate")
    else:
        raw = str(home / ".cache" / "codex-delegate")
    return expand_path(raw, home)


def write_json_atomic(path: Path, data: Dict[str, Any]) -> None:
    tmp = path.parent / f".{path.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    stat_file = Path(f"/proc/{pid}/stat")
    if stat_file.is_file():
        try:
            stat_text = stat_file.read_text(encoding="utf-8")
            rparen = stat_text.rfind(")")
            if rparen != -1:
                rest = stat_text[rparen + 1 :].split()
                if rest and rest[0] == "Z":
                    return False
        except OSError:
            pass
    return True


def get_process_start_id(pid: int) -> Optional[str]:
    if pid <= 0:
        return None
    stat_file = Path(f"/proc/{pid}/stat")
    if stat_file.is_file():
        try:
            stat_text = stat_file.read_text(encoding="utf-8")
            rparen = stat_text.rfind(")")
            if rparen != -1:
                rest = stat_text[rparen + 1 :].split()
                if len(rest) >= 20:
                    return f"proc_starttime:{rest[19]}"
        except OSError:
            pass
    try:
        res = subprocess.run(
            ["ps", "-p", str(pid), "-o", "lstart="],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2,
        )
        val = res.stdout.strip()
        if res.returncode == 0 and val:
            return f"ps_lstart:{val}"
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def matches_process_identity(pid: Optional[int], expected_start_id: Optional[str]) -> bool:
    if not isinstance(pid, int) or pid <= 0 or not is_pid_alive(pid):
        return False
    if not expected_start_id:
        return True
    actual = get_process_start_id(pid)
    return actual is not None and actual == expected_start_id


def prune_run_cache(runs_dir: Path, *, preserve_run_id: str) -> None:
    if not runs_dir.is_dir():
        return

    try:
        max_age_days = float(os.environ.get("CODEX_DELEGATE_MAX_AGE_DAYS", str(DEFAULT_CACHE_MAX_AGE_DAYS)))
    except ValueError:
        max_age_days = DEFAULT_CACHE_MAX_AGE_DAYS
    try:
        max_runs = int(os.environ.get("CODEX_DELEGATE_MAX_RUNS", str(DEFAULT_CACHE_MAX_RUNS)))
    except ValueError:
        max_runs = DEFAULT_CACHE_MAX_RUNS

    cutoff = time.time() - max(0.0, max_age_days) * 86400.0
    protected_count = 0
    prunable: List[Tuple[float, str, Path]] = []

    try:
        entries = list(runs_dir.iterdir())
    except OSError:
        return

    for entry in entries:
        if not entry.is_dir():
            continue
        if entry.name == preserve_run_id:
            protected_count += 1
            continue

        meta_file = entry / "meta.json"
        is_protected = False
        mtime = 0.0
        try:
            mtime = meta_file.stat().st_mtime if meta_file.is_file() else entry.stat().st_mtime
        except OSError:
            continue

        if meta_file.is_file():
            try:
                mdata = json.loads(meta_file.read_text(encoding="utf-8"))
                if isinstance(mdata, dict):
                    if is_meta_run_active(mdata):
                        is_protected = True
                    wt = mdata.get("worktree_path")
                    if isinstance(wt, str) and wt and os.path.exists(wt):
                        is_protected = True
            except (OSError, json.JSONDecodeError):
                pass

        if is_protected:
            protected_count += 1
        else:
            prunable.append((mtime, entry.name, entry))

    survivors: List[Tuple[float, str, Path]] = []
    for item in prunable:
        mtime, _name, path = item
        if mtime < cutoff:
            shutil.rmtree(path, ignore_errors=True)
        else:
            survivors.append(item)

    if max_runs > 0 and (protected_count + len(survivors)) > max_runs:
        survivors.sort(key=lambda x: (x[0], x[1]))
        while survivors and (protected_count + len(survivors)) > max_runs:
            _, _, oldest_path = survivors.pop(0)
            shutil.rmtree(oldest_path, ignore_errors=True)


def extract_text_from_item(item: Dict[str, Any]) -> Optional[str]:
    text = item.get("text")
    if isinstance(text, str) and text.strip():
        return text
    content = item.get("content")
    if isinstance(content, list):
        parts: List[str] = []
        for block in content:
            if isinstance(block, dict):
                t = block.get("text")
                if isinstance(t, str) and t:
                    parts.append(t)
            elif isinstance(block, str) and block:
                parts.append(block)
        joined = "\n".join(parts).strip()
        if joined:
            return joined
    return None


def parse_events_jsonl(raw_jsonl: str) -> Dict[str, Any]:
    thread_id: Optional[str] = None
    agent_messages: List[str] = []
    usage_totals: Dict[str, int] = {}
    has_usage = False
    errors: List[str] = []
    warnings: List[str] = []
    plain_lines: List[str] = []

    for raw_line in raw_jsonl.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            plain_lines.append(raw_line)
            continue
        if not isinstance(ev, dict):
            continue

        ev_type = ev.get("type", "")
        if ev_type == "thread.started":
            tid = ev.get("thread_id") or ev.get("session_id")
            if isinstance(tid, str) and tid:
                thread_id = tid
        elif ev_type == "item.completed":
            item = ev.get("item")
            if isinstance(item, dict):
                itype = item.get("type", "")
                if itype in ("agent_message", "assistant_message", "message"):
                    msg = extract_text_from_item(item)
                    if msg:
                        agent_messages.append(msg)
                elif itype == "error":
                    msg = item.get("message")
                    if isinstance(msg, str) and msg.strip():
                        warnings.append(msg.strip())
                    else:
                        fallback_msg = extract_text_from_item(item)
                        if fallback_msg:
                            warnings.append(fallback_msg)
        elif ev_type == "turn.completed":
            u = ev.get("usage")
            if isinstance(u, dict):
                for key in (
                    "input_tokens",
                    "cached_input_tokens",
                    "cache_write_input_tokens",
                    "output_tokens",
                    "reasoning_output_tokens",
                ):
                    val = u.get(key)
                    if isinstance(val, int) and not isinstance(val, bool):
                        usage_totals[key] = usage_totals.get(key, 0) + val
                        has_usage = True
        elif ev_type in ("error", "turn.failed"):
            err_obj = ev.get("error")
            if isinstance(err_obj, dict) and isinstance(err_obj.get("message"), str):
                errors.append(err_obj["message"])
            elif isinstance(ev.get("message"), str):
                errors.append(ev["message"])
            elif isinstance(err_obj, str):
                errors.append(err_obj)

    net_new_input: Optional[int] = None
    if has_usage and "input_tokens" in usage_totals:
        net_new_input = max(0, usage_totals["input_tokens"] - usage_totals.get("cached_input_tokens", 0))

    return {
        "thread_id": thread_id,
        "agent_messages": agent_messages,
        "token_usage": usage_totals if has_usage else None,
        "net_new_input_tokens": net_new_input,
        "errors": errors,
        "warnings": warnings,
        "plain_text": "\n".join(plain_lines).strip(),
    }


def read_rollout_context_usage(home: Path, thread_id: Optional[str]) -> Optional[Dict[str, Any]]:
    if not thread_id or "/" in thread_id or "\\" in thread_id or ".." in thread_id:
        return None
    codex_home_raw = os.environ.get("CODEX_HOME", "").strip()
    codex_home = expand_path(codex_home_raw, home) if codex_home_raw else (home / ".codex")
    sessions_dir = codex_home / "sessions"
    if not sessions_dir.is_dir():
        return None

    candidates: List[Tuple[float, Path]] = []
    try:
        for path in sessions_dir.rglob(f"*{thread_id}.jsonl"):
            if path.is_file():
                try:
                    candidates.append((path.stat().st_mtime, path))
                except OSError:
                    continue
    except OSError:
        return None

    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    rollout_path = candidates[0][1]

    ctx_tokens: Optional[int] = None
    ctx_window: Optional[int] = None
    rollout_model: Optional[str] = None
    try:
        with rollout_path.open("r", encoding="utf-8", errors="replace") as rf:
            for raw_line in rf:
                if "token_count" not in raw_line and "turn_context" not in raw_line:
                    continue
                try:
                    rec = json.loads(raw_line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(rec, dict):
                    continue
                rtype = rec.get("type")
                payload = rec.get("payload")
                if not isinstance(payload, dict):
                    continue
                if rtype == "turn_context":
                    m = payload.get("model")
                    if isinstance(m, str) and m.strip():
                        rollout_model = m.strip()
                elif rtype == "event_msg" and payload.get("type") == "token_count":
                    info = payload.get("info")
                    if not isinstance(info, dict):
                        continue
                    last_u = info.get("last_token_usage")
                    if isinstance(last_u, dict):
                        inp = last_u.get("input_tokens")
                        if isinstance(inp, int) and not isinstance(inp, bool):
                            ctx_tokens = inp
                    win = info.get("model_context_window")
                    if isinstance(win, int) and not isinstance(win, bool) and win > 0:
                        ctx_window = win
    except OSError:
        return None

    if ctx_tokens is None and rollout_model is None:
        return None
    utilization = round(ctx_tokens / ctx_window, 4) if (ctx_tokens is not None and ctx_window) else None
    return {
        "context_tokens": ctx_tokens,
        "context_window": ctx_window,
        "utilization": utilization,
        "model": rollout_model,
    }


def format_token_summary(usage: Optional[Dict[str, int]]) -> str:
    if not usage:
        return "unavailable"
    bits: List[str] = []
    if "input_tokens" in usage:
        bits.append(f"in={usage['input_tokens']}")
    if "cached_input_tokens" in usage:
        bits.append(f"cached={usage['cached_input_tokens']}")
    if "output_tokens" in usage:
        bits.append(f"out={usage['output_tokens']}")
    return ", ".join(bits) if bits else "unavailable"


def render_output_body(body: str, last_msg_path: Path, max_inline_bytes: int) -> Tuple[str, bool]:
    raw_bytes = body.encode("utf-8")
    total_bytes = len(raw_bytes)
    if total_bytes <= max_inline_bytes:
        return body.rstrip(), False

    slice_budget = min(max(64, int(max_inline_bytes * 0.42)), total_bytes // 2)
    head_text = raw_bytes[:slice_budget].decode("utf-8", errors="ignore").rstrip()

    tail_raw = raw_bytes[-slice_budget:]
    idx = 0
    while idx < len(tail_raw) and (tail_raw[idx] & 0xC0) == 0x80:
        idx += 1
    tail_text = tail_raw[idx:].decode("utf-8", errors="ignore").lstrip("\r\n").rstrip()

    shown_bytes = len(head_text.encode("utf-8")) + len(tail_text.encode("utf-8"))
    omitted_bytes = max(0, total_bytes - shown_bytes)

    preview = (
        f"[TRUNCATED: response is {total_bytes} bytes (inline limit {max_inline_bytes} bytes). "
        f"Full output saved to: {last_msg_path}]\n\n"
        f"--- BEGIN HEAD PREVIEW ---\n"
        f"{head_text}\n"
        f"--- OMITTED {omitted_bytes} BYTES (read {last_msg_path} for full response) ---\n"
        f"{tail_text}\n"
        f"--- END TAIL PREVIEW ---"
    )
    return preview, True


def read_prompt_input(args: argparse.Namespace, home: Path) -> str:
    prompt_file = getattr(args, "prompt_file", None)
    stdin_marker = getattr(args, "stdin_marker", None)

    if stdin_marker is not None and stdin_marker != "-":
        raise ValueError(
            f"Unexpected positional prompt {stdin_marker!r}. Pass prompt via stdin ('-') or --prompt-file."
        )

    if prompt_file is not None and prompt_file != "-":
        p = expand_path(prompt_file, home)
        if not p.is_file():
            raise ValueError(f"--prompt-file does not exist or is not a file: {prompt_file}")
        text = p.read_text(encoding="utf-8")
    else:
        if sys.stdin.isatty() and stdin_marker != "-" and prompt_file != "-":
            raise ValueError("No prompt provided. Pipe prompt via stdin or pass --prompt-file.")
        text = sys.stdin.read()

    if not text or not text.strip():
        raise ValueError("Prompt must be a non-empty string.")
    return text


def read_optional_prompt_input(args: argparse.Namespace, home: Path) -> Optional[str]:
    prompt_file = getattr(args, "prompt_file", None)
    stdin_marker = getattr(args, "stdin_marker", None)

    if stdin_marker is not None and stdin_marker != "-":
        raise ValueError(
            f"Unexpected positional prompt {stdin_marker!r}. Pass prompt via stdin ('-') or --prompt-file."
        )

    if prompt_file is not None and prompt_file != "-":
        p = expand_path(prompt_file, home)
        if not p.is_file():
            raise ValueError(f"--prompt-file does not exist or is not a file: {prompt_file}")
        text = p.read_text(encoding="utf-8")
        if not text.strip():
            raise ValueError("Prompt file must not be empty.")
        return text

    if stdin_marker == "-" or prompt_file == "-":
        text = sys.stdin.read()
        if not text or not text.strip():
            raise ValueError("Prompt read from stdin must be a non-empty string.")
        return text

    if sys.stdin.isatty():
        return None

    try:
        ready, _, _ = select.select([sys.stdin], [], [], 0.0)
    except (OSError, ValueError):
        return None
    if not ready:
        return None
    text = sys.stdin.read()
    return text if (text and text.strip()) else None


def _infer_default_adversarial_diff_desc(effective_cwd: str) -> str:
    st_res = run_git(["status", "--porcelain"], cwd=effective_cwd)
    if st_res.returncode != 0:
        return (
            "Inspect uncommitted working-tree changes (`git status --short` and `git diff HEAD`); "
            "if the working tree is clean, inspect the latest commit on HEAD (`git show HEAD`)."
        )
    if st_res.stdout.strip():
        return (
            "Inspect uncommitted staged, unstaged, and untracked working-tree changes "
            "(`git status --short` and `git diff HEAD`)."
        )

    head_res = run_git(["rev-parse", "--verify", "HEAD"], cwd=effective_cwd)
    head_sha = head_res.stdout.strip() if head_res.returncode == 0 else ""
    if head_sha:
        for cand in ("main", "master", "origin/HEAD", "origin/main", "origin/master"):
            ver_res = run_git(["rev-parse", "--verify", "--quiet", cand], cwd=effective_cwd)
            if ver_res.returncode != 0:
                continue
            mb_res = run_git(["merge-base", cand, "HEAD"], cwd=effective_cwd)
            if mb_res.returncode == 0:
                mb_sha = mb_res.stdout.strip()
                if mb_sha and mb_sha != head_sha:
                    return (
                        f"Inspect all committed branch changes ahead of `{cand}` "
                        f"(`{mb_sha}..HEAD`: `git log --oneline {mb_sha}..HEAD` and `git diff {mb_sha}..HEAD`)."
                    )
    return "Inspect the latest commit on HEAD (`git show HEAD`)."


def resolve_review_request(
    args: argparse.Namespace,
    *,
    home: Path,
    effective_cwd: str,
) -> Dict[str, Any]:
    sub = args.subcommand
    uncommitted = bool(getattr(args, "uncommitted", False))
    base_raw = getattr(args, "base", None)
    commit_raw = getattr(args, "commit", None)
    title_raw = getattr(args, "title", None)
    spec_raw = getattr(args, "spec", None)

    base_ref = base_raw.strip() if isinstance(base_raw, str) else None
    if base_raw is not None and not base_ref:
        raise ValueError("--base must be a non-empty string.")

    commit_sha = commit_raw.strip() if isinstance(commit_raw, str) else None
    if commit_raw is not None and not commit_sha:
        raise ValueError("--commit must be a non-empty string.")

    title_str = title_raw.strip() if isinstance(title_raw, str) else None
    if title_raw is not None and not title_str:
        raise ValueError("--title must be a non-empty string.")

    optional_prompt = read_optional_prompt_input(args, home)
    diff_flag_count = int(uncommitted) + int(bool(base_ref)) + int(bool(commit_sha))

    if sub == "review":
        total_targets = diff_flag_count + int(optional_prompt is not None)
        if total_targets > 1:
            raise ValueError(
                "`review` targets (`--uncommitted`, `--base`, `--commit`, and custom prompt) are mutually exclusive "
                "in Codex CLI. Use `adversarial-review` to combine a diff target with custom instructions or `--spec`."
            )
        if total_targets == 0:
            uncommitted = True

        if uncommitted:
            review_args = ["--uncommitted"]
            prompt_record = "[review --uncommitted]\n"
            stdin_payload = ""
        elif base_ref:
            review_args = ["--base", base_ref]
            prompt_record = f"[review --base {base_ref}]\n"
            stdin_payload = ""
        elif commit_sha:
            review_args = ["--commit", commit_sha]
            prompt_record = f"[review --commit {commit_sha}]\n"
            stdin_payload = ""
        else:
            assert optional_prompt is not None
            review_args = ["-"]
            prompt_record = optional_prompt
            stdin_payload = optional_prompt

        if title_str:
            review_args = ["--title", title_str, *review_args]

        return {
            "review_args": review_args,
            "stdin_payload": stdin_payload,
            "prompt_record": prompt_record,
            "spec_path": None,
            "fresh_thread": True,
        }

    if sub == "adversarial-review":
        if diff_flag_count > 1:
            raise ValueError("Choose at most one diff selector among `--uncommitted`, `--base`, and `--commit`.")

        spec_path_resolved: Optional[Path] = None
        spec_text: Optional[str] = None
        if spec_raw is not None:
            spec_candidate = expand_path(spec_raw, home)
            if not spec_candidate.is_file():
                raise ValueError(f"--spec does not exist or is not a file: {spec_raw}")
            spec_path_resolved = spec_candidate.resolve()
            spec_text = spec_path_resolved.read_text(encoding="utf-8")

        target_files = [f.strip() for f in (getattr(args, "files", None) or []) if isinstance(f, str) and f.strip()]
        untracked_targets: List[str] = []
        if target_files:
            for tf in target_files:
                ls_res = run_git(["ls-files", "--error-unmatch", "--", tf], cwd=effective_cwd)
                if ls_res.returncode != 0:
                    tf_path = Path(tf) if Path(tf).is_absolute() else (Path(effective_cwd) / tf)
                    if tf_path.exists():
                        untracked_targets.append(tf)

        if uncommitted:
            diff_desc = (
                "Inspect uncommitted staged, unstaged, and untracked working-tree changes "
                "(`git status --short` and `git diff HEAD`)."
            )
        elif base_ref:
            diff_desc = (
                f"Inspect all changes against base ref `{base_ref}` "
                f"(`git diff {base_ref}...HEAD` plus any uncommitted working-tree changes)."
            )
        elif commit_sha:
            diff_desc = f"Inspect the changes introduced by commit `{commit_sha}` (`git show {commit_sha}`)."
        else:
            diff_desc = _infer_default_adversarial_diff_desc(effective_cwd)

        if untracked_targets:
            diff_desc += (
                " Note: target file(s) "
                + ", ".join(f"`{p}`" for p in untracked_targets)
                + " are untracked in Git (`??`), so `git diff` produces zero lines for them; "
                "read those files directly against the specification and disclose baseline diff unavailability."
            )
        elif not target_files and not commit_sha:
            st_chk = run_git(["status", "--porcelain"], cwd=effective_cwd)
            if st_chk.returncode == 0:
                porcelain_lines = [ln for ln in st_chk.stdout.splitlines() if ln.strip()]
                has_untracked = any(ln.startswith("?? ") for ln in porcelain_lines)
                has_tracked_dirty = any(not ln.startswith("?? ") for ln in porcelain_lines)
                if has_untracked and not has_tracked_dirty:
                    diff_desc += (
                        " Note: working-tree changes are untracked in Git (`??`), so `git diff` returns zero lines "
                        "for them; inspect untracked files directly against the specification."
                    )

        target_lines = [
            "<review_target>",
            f"  <cwd>{xml_escape(effective_cwd)}</cwd>",
            f"  <diff_scope>{xml_escape(diff_desc)}</diff_scope>",
        ]
        if target_files:
            target_lines.append("  <target_files>" + xml_escape(", ".join(target_files)) + "</target_files>")
        if optional_prompt:
            target_lines.append(f"  <focus_instructions>{xml_escape(optional_prompt)}</focus_instructions>")
        target_lines.append("</review_target>")

        xml_parts: List[str] = [
            "<task>\n"
            "Run an independent, fresh-eyes adversarial architecture, correctness, rollback-safety, and risk review "
            "in strictly read-only mode. Hunt for subtle failure modes, concurrency or signal races, state-recovery "
            "gaps, boundary-condition bugs, sandbox/security leaks, tautological tests, and specification drift.\n"
            "</task>",
            "\n".join(target_lines),
        ]

        if spec_path_resolved is not None and spec_text is not None:
            xml_parts.append(
                f"<specification path={xml_quoteattr(str(spec_path_resolved))}>\n"
                f"{xml_escape(spec_text)}\n"
                "</specification>"
            )

        xml_parts.extend(
            [
                "<anti_sycophancy_rules>\n"
                "- Evaluate the code with zero co-author loyalty or benefit of the doubt.\n"
                "- Do not praise style or offer filler summaries; challenge unstated assumptions and edge cases.\n"
                "- Verify every suspected defect directly against repository files before reporting it.\n"
                "</anti_sycophancy_rules>",
                "<grounding_rules>\n"
                "- Every finding MUST cite concrete `file:line` (or `file:start-end`) primary evidence.\n"
                "- Assign an explicit severity tier (`[P0 / Critical]`, `[P1 / High]`, `[P2 / Medium]`, `[P3 / Low]`) "
                "and describe the exact failure trigger and user-visible blast radius.\n"
                "- Omit ungrounded style nitpicks that lack a concrete `file:line` defect or specification violation.\n"
                "- Conclude with `Verdict: PASS` or `Verdict: CHANGES_REQUIRED`.\n"
                "</grounding_rules>",
                "<dig_deeper_nudge>\n"
                "Before finalizing, trace at least one cross-boundary interaction beyond the changed lines "
                "(caller/callee contracts, error/signal cleanup paths, persisted metadata invariants, and test seam "
                "coverage) using read-only commands.\n"
                "</dig_deeper_nudge>",
            ]
        )

        xml_prompt = "\n\n".join(xml_parts) + "\n"
        return {
            "review_args": [],
            "stdin_payload": xml_prompt,
            "prompt_record": xml_prompt,
            "spec_path": str(spec_path_resolved) if spec_path_resolved is not None else None,
            "fresh_thread": True,
            "target_files": target_files,
            "untracked_targets": untracked_targets,
        }

    raise ValueError(f"Unsupported review subcommand: {sub}")


def handle_status(args: argparse.Namespace) -> int:
    home = get_home_dir()
    nvm_candidates = discover_nvm_codex_bins(home)
    launcher, source = resolve_codex_launcher(home, nvm_candidates)
    env = build_codex_env(home, nvm_candidates)
    resolved_binary = resolve_underlying_codex(launcher, env)
    proxy_info = inspect_proxy_launcher(home, launcher, resolved_binary)
    config_info = read_codex_config_defaults(home)
    cache_dir = resolve_cache_dir(getattr(args, "cache_dir", None), home)

    launcher_exists = bool(launcher and os.path.isfile(launcher) and os.access(launcher, os.X_OK))
    version_out: Optional[str] = None
    version_err: Optional[str] = None
    version_rc: Optional[int] = None

    if launcher and launcher_exists:
        try:
            res = subprocess.run(
                [launcher, "--version"],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
            )
            version_rc = res.returncode
            version_out = strip_ansi(res.stdout).strip() or None
            version_err = strip_ansi(res.stderr).strip() or None
        except (OSError, subprocess.SubprocessError) as exc:
            version_err = str(exc)

    ok = bool(launcher_exists and version_rc == 0)
    payload = {
        "ok": ok,
        "resolution_source": source,
        "launcher_path": launcher,
        "launcher_exists": launcher_exists,
        "resolved_binary": resolved_binary,
        "proxy_url": proxy_info["proxy_url"],
        "proxy_reachable": proxy_info["proxy_reachable"],
        "proxy_launcher": proxy_info,
        "version": version_out,
        "version_exit_code": version_rc,
        "version_stderr": version_err,
        "config": config_info,
        "nvm_candidates": nvm_candidates,
        "cache_dir": str(cache_dir),
        "enforced_default_sandbox": "read-only",
    }
    sys.stdout.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    return 0 if ok else 1


def resolve_target_thread_and_marker(args: argparse.Namespace) -> Tuple[Optional[str], Optional[str]]:
    sub = args.subcommand
    if sub in ("start", "review", "adversarial-review"):
        return None, getattr(args, "stdin_marker", None)

    pos = list(getattr(args, "pos_args", []) or [])
    opt_tid = getattr(args, "thread_id_opt", None)
    use_last = bool(getattr(args, "last", False))

    chosen: Optional[str] = None
    if use_last:
        chosen = "last"
    if opt_tid is not None:
        if chosen is not None and opt_tid.strip() != chosen:
            raise ValueError("Cannot combine --last and --thread-id.")
        chosen = opt_tid.strip()

    if chosen is None and pos and pos[0] != "-":
        chosen = pos.pop(0).strip()

    stdin_marker: Optional[str] = None
    if pos:
        if pos == ["-"]:
            stdin_marker = "-"
        else:
            raise ValueError(
                f"Unexpected positional arguments {pos!r}. Pass prompt via stdin ('-') or --prompt-file."
            )

    if not chosen:
        raise ValueError(f"`{sub}` requires a Codex Thread ID (positional <thread_id> or --thread-id).")
    if chosen.startswith("-"):
        raise ValueError(f"Invalid thread_id {chosen!r}: must not start with '-'.")
    if sub == "fork" and chosen == "last":
        raise ValueError("`fork` requires an explicit Codex Thread ID (cannot use 'last').")
    return chosen, stdin_marker


def find_git_binary() -> str:
    found = shutil.which("git")
    if found:
        return found
    fallback_path = os.pathsep.join([os.defpath, "/usr/local/bin", "/usr/bin", "/bin"])
    return shutil.which("git", path=fallback_path) or "git"


READONLY_GIT_SUBCOMMANDS = {"status", "rev-parse", "merge-base", "diff", "show", "log"}


def run_git(git_args: List[str], *, cwd: Optional[str] = None) -> subprocess.CompletedProcess[str]:
    cmd = [find_git_binary()]
    first = git_args[0] if git_args else ""
    if first in READONLY_GIT_SUBCOMMANDS or (first == "worktree" and len(git_args) >= 2 and git_args[1] == "list"):
        cmd.append("--no-optional-locks")
    if cwd is not None:
        cmd.extend(["-C", cwd])
    cmd.extend(git_args)
    return subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )


def resolve_git_common_dir(repo_or_wt: Path) -> Optional[Path]:
    if not repo_or_wt.is_dir():
        return None
    common_res = run_git(["rev-parse", "--git-common-dir"], cwd=str(repo_or_wt))
    if common_res.returncode != 0 or not common_res.stdout.strip():
        return None
    cdir = Path(common_res.stdout.strip())
    if not cdir.is_absolute():
        return (repo_or_wt / cdir).resolve()
    return cdir.resolve()


def infer_source_repo_from_worktree(wt_path: Path) -> Optional[str]:
    cdir = resolve_git_common_dir(wt_path)
    if cdir is not None and cdir.name == ".git":
        return str(cdir.parent)
    return None


def is_managed_worktree_path(wt_raw: str, worktrees_root: Path) -> bool:
    wt_root_resolved = worktrees_root.resolve()
    wt_resolved = Path(wt_raw).resolve()
    wt_abs = Path(os.path.abspath(wt_raw))
    return (
        wt_resolved != wt_root_resolved
        and wt_resolved.is_relative_to(wt_root_resolved)
        and wt_abs != wt_root_resolved
        and wt_abs.is_relative_to(wt_root_resolved)
    )


def is_registered_git_worktree(src_root: str, wt_resolved: Path) -> bool:
    res = run_git(["worktree", "list", "--porcelain"], cwd=src_root)
    if res.returncode != 0:
        return False
    for line in res.stdout.splitlines():
        if line.startswith("worktree "):
            cand = line[len("worktree ") :].strip()
            if cand:
                try:
                    if Path(cand).resolve() == wt_resolved:
                        return True
                except OSError:
                    continue
    return False


def remove_managed_worktree(
    *,
    wt_raw: str,
    worktrees_root: Path,
    src_root: Optional[str],
    wt_branch: Optional[str],
) -> Optional[str]:
    if not is_managed_worktree_path(wt_raw, worktrees_root):
        return f"Refusing to remove unmanaged worktree path outside {worktrees_root}: {wt_raw}"

    wt_resolved = Path(wt_raw).resolve()
    if src_root and Path(src_root).resolve() == wt_resolved:
        return f"Refusing to delete primary repository root {src_root!r}."

    if src_root and os.path.isdir(src_root):
        if os.path.exists(wt_raw) or os.path.islink(wt_raw):
            rm_res = run_git(["worktree", "remove", "--force", wt_raw], cwd=src_root)
            if rm_res.returncode != 0:
                if is_registered_git_worktree(src_root, wt_resolved):
                    detail = rm_res.stderr.strip() or rm_res.stdout.strip() or f"exit code {rm_res.returncode}"
                    return f"Git refused to remove registered worktree {wt_raw}: {detail}"
                shutil.rmtree(wt_raw, ignore_errors=True)
        run_git(["worktree", "prune"], cwd=src_root)
        if wt_branch and wt_branch.startswith("codex-delegate/"):
            run_git(["branch", "-D", wt_branch], cwd=src_root)
    elif os.path.exists(wt_raw) or os.path.islink(wt_raw):
        shutil.rmtree(wt_raw, ignore_errors=True)

    if os.path.exists(wt_raw) or os.path.islink(wt_raw):
        return f"Failed to remove worktree directory: {wt_raw}"
    try:
        (_worktree_lock_path(worktrees_root, wt_resolved)).unlink(missing_ok=True)
    except OSError:
        pass
    return None


def _worktree_lock_path(worktrees_root: Path, wt_path: Path) -> Path:
    locks_dir = worktrees_root.parent / "locks"
    locks_dir.mkdir(parents=True, exist_ok=True)
    return locks_dir / f"{wt_path.name}.lock"


@contextlib.contextmanager
def hold_worktree_shared_lock(wt_raw: Optional[str], worktrees_root: Path):
    if not wt_raw or fcntl is None or not is_managed_worktree_path(wt_raw, worktrees_root):
        yield
        return
    worktrees_root.mkdir(parents=True, exist_ok=True)
    lpath = _worktree_lock_path(worktrees_root, Path(wt_raw).resolve())
    lf = lpath.open("a+", encoding="utf-8")
    try:
        fcntl.flock(lf.fileno(), fcntl.LOCK_SH)
        yield
    finally:
        try:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        lf.close()


def is_worktree_locked_by_runner(wt_raw: str, worktrees_root: Path) -> bool:
    if fcntl is None or not is_managed_worktree_path(wt_raw, worktrees_root):
        return False
    lpath = _worktree_lock_path(worktrees_root, Path(wt_raw).resolve())
    if not lpath.exists():
        return False
    try:
        with lpath.open("a+", encoding="utf-8") as lf:
            try:
                fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            else:
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
                return False
    except OSError:
        return False


def resolve_latest_cached_thread_id(runs_dir: Path, *, requested_cwd: Optional[str] = None) -> Optional[str]:
    if not runs_dir.is_dir():
        return None
    req_path = Path(requested_cwd).resolve() if requested_cwd else None
    req_git_root: Optional[Path] = None
    if req_path is not None:
        top = run_git(["rev-parse", "--show-toplevel"], cwd=str(req_path))
        if top.returncode == 0 and top.stdout.strip():
            req_git_root = Path(top.stdout.strip()).resolve()

    newest: Optional[Tuple[float, str, str, str]] = None
    try:
        entries = list(runs_dir.iterdir())
    except OSError:
        return None
    for entry in entries:
        meta_file = entry / "meta.json"
        if not meta_file.is_file():
            continue
        try:
            mdata = json.loads(meta_file.read_text(encoding="utf-8"))
            mtime = meta_file.stat().st_mtime
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(mdata, dict):
            continue
        if is_meta_run_active(mdata):
            continue
        tid = mdata.get("thread_id")
        if not isinstance(tid, str) or not tid.strip() or tid.strip() == "last":
            continue
        if req_path is not None:
            m_src = mdata.get("source_repo_root")
            m_wt = mdata.get("worktree_path")
            m_cwd = mdata.get("cwd")
            matched = False
            for raw_p in (m_src, m_wt, m_cwd):
                if isinstance(raw_p, str) and raw_p:
                    try:
                        rp = Path(raw_p).resolve()
                        if req_path == rp or req_path.is_relative_to(rp) or (req_git_root is not None and req_git_root == rp):
                            matched = True
                            break
                    except OSError:
                        continue
            if not matched:
                continue
        cand = (mtime, str(mdata.get("started_at") or ""), entry.name, tid.strip())
        if newest is None or cand[:3] > newest[:3]:
            newest = cand
    return newest[3] if newest is not None else None


def _latest_run_had_worktree(runs_dir: Path) -> bool:
    if not runs_dir.is_dir():
        return False
    newest: Optional[Tuple[float, str, str, Dict[str, Any]]] = None
    try:
        entries = list(runs_dir.iterdir())
    except OSError:
        return False
    for entry in entries:
        meta_file = entry / "meta.json"
        if not meta_file.is_file():
            continue
        try:
            mdata = json.loads(meta_file.read_text(encoding="utf-8"))
            mtime = meta_file.stat().st_mtime
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(mdata, dict):
            continue
        cand = (mtime, str(mdata.get("started_at") or ""), entry.name, mdata)
        if newest is None or cand[:3] > newest[:3]:
            newest = cand
    if newest is None:
        return False
    return bool(newest[3].get("worktree_path"))


def find_prior_thread_worktree(
    runs_dir: Path,
    target_thread: Optional[str],
    *,
    _visited_last: bool = False,
) -> Optional[Dict[str, Any]]:
    if not runs_dir.is_dir() or not target_thread:
        return None
    worktrees_root = runs_dir.parent / "worktrees"
    candidates: List[Tuple[float, str, str, Dict[str, Any]]] = []
    try:
        entries = list(runs_dir.iterdir())
    except OSError:
        return None

    for entry in entries:
        meta_file = entry / "meta.json"
        if not meta_file.is_file():
            continue
        try:
            mdata = json.loads(meta_file.read_text(encoding="utf-8"))
            mtime = meta_file.stat().st_mtime
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(mdata, dict):
            continue
        if target_thread != "last" and mdata.get("thread_id") != target_thread:
            continue
        wt = mdata.get("worktree_path")
        valid_wt = (
            isinstance(wt, str)
            and bool(wt)
            and os.path.isdir(wt)
            and not mdata.get("worktree_cleaned")
            and is_managed_worktree_path(wt, worktrees_root)
        )
        if not valid_wt:
            if target_thread == "last":
                # Still record newest overall run so we only reuse if the latest thread has a live worktree
                candidates.append((mtime, str(mdata.get("started_at") or ""), entry.name, mdata))
            continue
        candidates.append((mtime, str(mdata.get("started_at") or ""), entry.name, mdata))

    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    chosen = candidates[0][3]
    wt = chosen.get("worktree_path")
    if (
        isinstance(wt, str)
        and wt
        and os.path.isdir(wt)
        and not chosen.get("worktree_cleaned")
        and is_managed_worktree_path(wt, worktrees_root)
    ):
        return chosen
    if target_thread == "last" and not _visited_last:
        newest_tid = chosen.get("thread_id")
        if isinstance(newest_tid, str) and newest_tid and newest_tid != "last":
            return find_prior_thread_worktree(runs_dir, newest_tid, _visited_last=True)
    return None


def _build_reused_worktree_workspace(
    prior: Dict[str, Any],
    *,
    sandbox_mode: str,
    write_mode: Optional[str],
    cwd_arg: Optional[str],
    target_cwd: str,
) -> Dict[str, Any]:
    wt_root = Path(prior["worktree_path"]).resolve()
    src_raw = prior.get("source_repo_root")
    src_path = Path(src_raw).resolve() if isinstance(src_raw, str) and src_raw else None
    wt_branch = prior.get("worktree_branch") if isinstance(prior.get("worktree_branch"), str) else None
    if cwd_arg is not None:
        req_cwd = Path(target_cwd).resolve()
        if req_cwd.is_relative_to(wt_root):
            mapped = req_cwd
        elif src_path is not None and req_cwd.is_relative_to(src_path):
            mapped = wt_root / req_cwd.relative_to(src_path)
        else:
            mapped = wt_root
    else:
        prior_cwd = prior.get("cwd")
        if (
            isinstance(prior_cwd, str)
            and prior_cwd
            and os.path.isdir(prior_cwd)
            and Path(prior_cwd).resolve().is_relative_to(wt_root)
        ):
            mapped = Path(prior_cwd).resolve()
        elif src_path is not None and Path(target_cwd).resolve().is_relative_to(src_path):
            mapped = wt_root / Path(target_cwd).resolve().relative_to(src_path)
        else:
            mapped = wt_root
    if not mapped.is_dir() or not mapped.resolve().is_relative_to(wt_root):
        mapped = wt_root
    return {
        "sandbox_mode": sandbox_mode,
        "write_mode": write_mode,
        "effective_cwd": str(mapped),
        "pass_cd": True,
        "worktree_path": str(wt_root),
        "worktree_branch": wt_branch,
        "source_repo_root": str(src_path) if src_path else None,
        "worktree_reused": True,
        "auto_skip_git": False,
    }


def prepare_workspace_and_sandbox(
    args: argparse.Namespace,
    *,
    home: Path,
    cache_root: Path,
    run_id: str,
    cwd_arg: Optional[str],
    target_cwd: str,
    target_thread: Optional[str],
) -> Dict[str, Any]:
    want_write = bool(getattr(args, "write", False))
    in_place = bool(getattr(args, "in_place", False))
    new_worktree = bool(getattr(args, "new_worktree", False))

    if not want_write:
        if in_place:
            raise ValueError("`--in-place` requires `--write`.")
        if new_worktree:
            raise ValueError("`--new-worktree` requires `--write`.")
        if getattr(args, "add_dirs", None):
            raise ValueError("`--add-dir` grants writable directory access and requires `--write`.")
        if args.subcommand == "reply":
            prior_ro = find_prior_thread_worktree(cache_root / "runs", target_thread)
            if prior_ro is not None:
                return _build_reused_worktree_workspace(
                    prior_ro,
                    sandbox_mode="read-only",
                    write_mode=None,
                    cwd_arg=cwd_arg,
                    target_cwd=target_cwd,
                )
        return {
            "sandbox_mode": "read-only",
            "write_mode": None,
            "effective_cwd": target_cwd,
            "pass_cd": cwd_arg is not None,
            "worktree_path": None,
            "worktree_branch": None,
            "source_repo_root": None,
            "worktree_reused": False,
            "auto_skip_git": False,
        }

    if in_place:
        if new_worktree:
            raise ValueError("Cannot combine `--in-place` with `--new-worktree`.")
        git_chk = run_git(["rev-parse", "--is-inside-work-tree"], cwd=target_cwd)
        inside_git = git_chk.returncode == 0 and git_chk.stdout.strip() == "true"
        return {
            "sandbox_mode": "workspace-write",
            "write_mode": "in-place",
            "effective_cwd": target_cwd,
            "pass_cd": True,
            "worktree_path": None,
            "worktree_branch": None,
            "source_repo_root": None,
            "worktree_reused": False,
            "auto_skip_git": not inside_git,
        }

    if args.subcommand == "reply" and not new_worktree:
        prior = find_prior_thread_worktree(cache_root / "runs", target_thread)
        if prior is not None:
            return _build_reused_worktree_workspace(
                prior,
                sandbox_mode="workspace-write",
                write_mode="worktree",
                cwd_arg=cwd_arg,
                target_cwd=target_cwd,
            )

    top_res = run_git(["rev-parse", "--show-toplevel"], cwd=target_cwd)
    if top_res.returncode != 0:
        raise ValueError(
            f"`--write` isolates changes in a Git worktree by default, but {target_cwd!r} is not inside a Git "
            "repository. Pass `--write --in-place` to mutate a non-Git directory directly."
        )

    src_root_path = Path(top_res.stdout.strip()).resolve()
    req_resolved = Path(target_cwd).resolve()
    rel_sub = req_resolved.relative_to(src_root_path) if req_resolved.is_relative_to(src_root_path) else Path(".")

    wt_path = cache_root / "worktrees" / run_id
    wt_path.parent.mkdir(parents=True, exist_ok=True)
    branch_name: Optional[str] = f"codex-delegate/{run_id}"

    add_res = run_git(["worktree", "add", "-b", branch_name, str(wt_path), "HEAD"], cwd=str(src_root_path))
    if add_res.returncode != 0:
        branch_name = None
        detach_res = run_git(["worktree", "add", "--detach", str(wt_path), "HEAD"], cwd=str(src_root_path))
        if detach_res.returncode != 0:
            raise ValueError(
                f"Failed to create isolated Git worktree at {wt_path}: {detach_res.stderr.strip() or add_res.stderr.strip()}"
            )

    mapped_dir = wt_path / rel_sub
    if not mapped_dir.is_dir() or not mapped_dir.resolve().is_relative_to(wt_path.resolve()):
        mapped_dir = wt_path

    return {
        "sandbox_mode": "workspace-write",
        "write_mode": "worktree",
        "effective_cwd": str(mapped_dir),
        "pass_cd": True,
        "worktree_path": str(wt_path),
        "worktree_branch": branch_name,
        "source_repo_root": str(src_root_path),
        "worktree_reused": False,
        "auto_skip_git": False,
    }


FORBIDDEN_CONFIG_KEYS = {
    "sandbox_mode",
    "sandbox_permissions",
    "sandbox_workspace_write",
    "writable_roots",
    "network_access",
    "approval_policy",
    "profile",
}


def _is_forbidden_config_segment(seg: str) -> bool:
    norm = seg.strip().lower()
    return norm in FORBIDDEN_CONFIG_KEYS or norm.startswith(("dangerously_bypass", "sandbox_"))


def should_disable_memories(args: argparse.Namespace) -> bool:
    sub = args.subcommand
    if bool(getattr(args, "with_memories", False)):
        return False
    if sub == "adversarial-review":
        return True
    if sub == "start" and bool(getattr(args, "fresh", False)):
        return True
    return False


def _split_toml_key_and_value(raw: str) -> Tuple[List[str], str]:
    quote: Optional[str] = None
    escaped = False
    eq_idx = -1
    for idx, ch in enumerate(raw):
        if escaped:
            escaped = False
            continue
        if quote is not None:
            if quote == '"' and ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
            continue
        if ch in ('"', "'"):
            quote = ch
        elif ch == "=":
            eq_idx = idx
            break

    if quote is not None or eq_idx == -1:
        raise ValueError(f"Invalid -c/--config override (expected key=value): {raw!r}")

    lhs = raw[:eq_idx].strip()
    rhs = raw[eq_idx + 1 :].strip()
    if not lhs:
        raise ValueError(f"Invalid -c/--config override with empty key: {raw!r}")

    segments: List[str] = []
    buf: List[str] = []
    q: Optional[str] = None
    esc = False
    for ch in lhs:
        if esc:
            buf.append(ch)
            esc = False
            continue
        if q is not None:
            if q == '"' and ch == "\\":
                esc = True
            elif ch == q:
                q = None
            else:
                buf.append(ch)
            continue
        if ch in ('"', "'"):
            q = ch
        elif ch == ".":
            seg = "".join(buf).strip()
            if not seg:
                raise ValueError(f"Invalid dotted key in -c/--config override: {raw!r}")
            segments.append(seg)
            buf = []
        else:
            buf.append(ch)

    last_seg = "".join(buf).strip()
    if not last_seg:
        raise ValueError(f"Invalid dotted key in -c/--config override: {raw!r}")
    segments.append(last_seg)
    return segments, rhs


def _extract_inline_table_keys(rhs: str) -> List[str]:
    found: List[str] = []
    if not rhs.startswith("{"):
        return found
    # Strip string literals first so string values inside inline tables do not false-positive
    stripped_chars: List[str] = []
    quote: Optional[str] = None
    escaped = False
    token_buf: List[str] = []
    in_key_quote = False
    for ch in rhs:
        if escaped:
            if in_key_quote:
                token_buf.append(ch)
            escaped = False
            continue
        if quote is not None:
            if quote == '"' and ch == "\\":
                escaped = True
            elif ch == quote:
                if in_key_quote:
                    stripped_chars.append("".join(token_buf))
                    token_buf = []
                    in_key_quote = False
                quote = None
            elif in_key_quote:
                token_buf.append(ch)
            continue
        if ch in ('"', "'"):
            # Treat quoted token right after '{' or ',' or '.' as a potential key segment
            prev_non_space = ""
            for prev_ch in reversed(stripped_chars):
                if not prev_ch.isspace():
                    prev_non_space = prev_ch[-1]
                    break
            in_key_quote = prev_non_space in ("{", ",", ".")
            quote = ch
            if not in_key_quote:
                stripped_chars.append('""')
        else:
            stripped_chars.append(ch)

    sanitized = "".join(stripped_chars)
    for m in re.finditer(r"(?:[{,]\s*)([A-Za-z0-9_./:-]+)\s*=", sanitized):
        for part in m.group(1).split("."):
            if part.strip():
                found.append(part.strip())
    return found


@contextlib.contextmanager
def hold_run_meta_lock(run_dir: Path):
    if fcntl is None:
        yield
        return
    run_dir.mkdir(parents=True, exist_ok=True)
    lock_path = run_dir / ".meta.lock"
    with lock_path.open("a+", encoding="utf-8") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            try:
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass


def validate_config_override(item: str, *, memories_disabled: bool = False) -> None:
    segments, rhs = _split_toml_key_and_value(item)
    all_segs = [*segments, *_extract_inline_table_keys(rhs)]
    for seg in all_segs:
        if _is_forbidden_config_segment(seg):
            raise ValueError(
                f"Overriding `{seg}` via -c/--config is forbidden; sandboxing and approval policy are enforced by codex_run.py."
            )
        if memories_disabled and seg.strip().lower() in ("memories", "use_memories", "generate_memories"):
            raise ValueError(
                f"Overriding `{seg}` via -c/--config conflicts with --fresh memory isolation; pass --with-memories explicitly."
            )


def build_exec_command(
    launcher: str,
    args: argparse.Namespace,
    *,
    home: Path,
    pass_cd: bool,
    effective_cwd: str,
    last_msg_path: Path,
    target_thread: Optional[str],
    sandbox_mode: str = "read-only",
    auto_skip_git: bool = False,
    resume_all: bool = False,
    review_args: Optional[List[str]] = None,
) -> List[str]:
    sub = args.subcommand
    cmd: List[str] = [launcher, "exec", "--color", "never"]
    if pass_cd or sub in ("review", "adversarial-review"):
        cmd.extend(["-C", effective_cwd])

    if getattr(args, "add_dirs", None) and sandbox_mode != "workspace-write":
        raise ValueError("`--add-dir` grants writable directory access and requires `--write`.")
    for raw_dir in getattr(args, "add_dirs", None) or []:
        d_path = expand_path(raw_dir, home)
        if not d_path.is_dir():
            raise ValueError(f"--add-dir does not exist or is not a directory: {raw_dir}")
        cmd.extend(["--add-dir", str(d_path)])

    if sub == "review":
        for raw_img in getattr(args, "images", None) or []:
            img_path = expand_path(raw_img, home)
            if not img_path.is_file():
                raise ValueError(f"--image does not exist or is not a file: {raw_img}")
            cmd.extend(["-i", str(img_path)])

    if sub in ("start", "adversarial-review"):
        cmd.extend(["--json", "-o", str(last_msg_path), "-s", sandbox_mode])
    elif sub == "reply":
        cmd.extend(["resume", "--json", "-o", str(last_msg_path)])
    elif sub == "fork":
        cmd.extend(["fork", "--json", "-o", str(last_msg_path)])
    elif sub == "review":
        cmd.extend(["review", "--json", "-o", str(last_msg_path)])
    else:
        raise ValueError(f"Unsupported execution subcommand: {sub}")

    model = getattr(args, "model", None)
    if model is not None:
        if not model.strip():
            raise ValueError("--model must be a non-empty string.")
        cmd.extend(["-m", model.strip()])

    effort = getattr(args, "reasoning_effort", None)
    if effort is not None:
        effort_clean = effort.strip()
        if effort_clean not in VALID_REASONING_EFFORTS:
            raise ValueError(
                f"--reasoning-effort must be one of {sorted(VALID_REASONING_EFFORTS)}, got {effort!r}."
            )
        cmd.extend(["-c", f'model_reasoning_effort="{effort_clean}"'])

    if sub != "review":
        for raw_img in getattr(args, "images", None) or []:
            img_path = expand_path(raw_img, home)
            if not img_path.is_file():
                raise ValueError(f"--image does not exist or is not a file: {raw_img}")
            cmd.extend(["-i", str(img_path)])

    if bool(getattr(args, "skip_git_repo_check", False)) or auto_skip_git:
        cmd.append("--skip-git-repo-check")

    disable_mem = should_disable_memories(args)
    if disable_mem:
        cmd.extend(
            [
                "-c",
                "features.memories=false",
                "-c",
                "memories.use_memories=false",
                "-c",
                "memories.generate_memories=false",
            ]
        )

    for item in getattr(args, "config_overrides", None) or []:
        validate_config_override(item, memories_disabled=disable_mem)
        cmd.extend(["-c", item])

    if sub in ("reply", "fork"):
        cmd.extend(["-c", f'sandbox_mode="{sandbox_mode}"'])
        assert target_thread is not None
        if sub == "reply" and target_thread == "last":
            if resume_all:
                cmd.append("--all")
            cmd.append("--last")
        else:
            cmd.append(target_thread)
        cmd.append("-")
    elif sub == "review":
        cmd.extend(["-c", 'sandbox_mode="read-only"'])
        cmd.extend(review_args or ["--uncommitted"])
    else:
        cmd.append("-")

    return cmd


def is_pgid_alive(pgid: int) -> bool:
    if pgid <= 0:
        return False
    proc_root = Path("/proc")
    if proc_root.is_dir():
        try:
            for entry in proc_root.iterdir():
                if not entry.name.isdigit():
                    continue
                stat_file = entry / "stat"
                try:
                    stat_text = stat_file.read_text(encoding="utf-8")
                except OSError:
                    continue
                rparen = stat_text.rfind(")")
                if rparen == -1:
                    continue
                fields = stat_text[rparen + 1 :].split()
                if len(fields) >= 3 and fields[0] != "Z":
                    try:
                        if int(fields[2]) == pgid:
                            return True
                    except ValueError:
                        continue
            return False
        except OSError:
            pass
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def terminate_pgid_by_id(
    pgid: Optional[int],
    pid: Optional[int],
    *,
    proc: Optional[subprocess.Popen] = None,
) -> None:
    target_pgid = pgid if isinstance(pgid, int) and pgid > 0 else (pid if isinstance(pid, int) and pid > 0 else None)
    if target_pgid is not None:
        try:
            os.killpg(target_pgid, signal.SIGTERM)
        except OSError:
            if isinstance(pid, int) and pid > 0:
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError:
                    pass

        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline:
            if proc is not None:
                proc.poll()
            if not is_pgid_alive(target_pgid):
                return
            time.sleep(0.05)

        try:
            os.killpg(target_pgid, signal.SIGKILL)
        except OSError:
            if isinstance(pid, int) and pid > 0:
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass

        kill_deadline = time.monotonic() + 1.0
        while time.monotonic() < kill_deadline:
            if proc is not None:
                proc.poll()
            if not is_pgid_alive(target_pgid):
                return
            time.sleep(0.05)


def terminate_process_group(proc: subprocess.Popen) -> None:
    terminate_pgid_by_id(proc.pid, proc.pid, proc=proc)
    if proc.poll() is None:
        try:
            proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            pass


def rollback_created_worktree(ws: Dict[str, Any], worktrees_root: Path) -> None:
    if ws.get("write_mode") != "worktree" or ws.get("worktree_reused"):
        return
    wt_raw = ws.get("worktree_path")
    src_root = ws.get("source_repo_root")
    wt_branch = ws.get("worktree_branch")
    if isinstance(wt_raw, str) and wt_raw:
        remove_managed_worktree(
            wt_raw=wt_raw,
            worktrees_root=worktrees_root,
            src_root=src_root if isinstance(src_root, str) else None,
            wt_branch=wt_branch if isinstance(wt_branch, str) else None,
        )


def execute_codex_run(args: argparse.Namespace) -> int:
    home = get_home_dir()
    is_review_sub = args.subcommand in ("review", "adversarial-review")

    try:
        target_thread, stdin_marker = resolve_target_thread_and_marker(args)
        args.stdin_marker = stdin_marker
        if not is_review_sub:
            prompt_text = read_prompt_input(args, home)
        else:
            prompt_text = ""
    except ValueError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 2

    try:
        max_inline_bytes = resolve_max_inline_bytes(getattr(args, "max_inline_bytes", None))
    except ValueError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 2

    timeout_seconds = getattr(args, "timeout", None)
    if timeout_seconds is not None and (
        math.isnan(timeout_seconds) or math.isinf(timeout_seconds) or timeout_seconds <= 0
    ):
        sys.stderr.write("Error: --timeout must be a positive number of seconds (> 0).\n")
        return 2

    cwd_arg = getattr(args, "cwd", None)
    if cwd_arg is not None:
        cwd_path = expand_path(cwd_arg, home)
        if not cwd_path.is_dir():
            sys.stderr.write(f"Error: --cwd does not exist or is not a directory: {cwd_arg}\n")
            return 2
        target_cwd = str(cwd_path)
    else:
        target_cwd = os.getcwd()

    nvm_candidates = discover_nvm_codex_bins(home)
    launcher, _ = resolve_codex_launcher(home, nvm_candidates)
    if not launcher or not (os.path.isfile(launcher) and os.access(launcher, os.X_OK)):
        sys.stderr.write("Error: Codex CLI binary not found. Run `codex_run.py status` to inspect launcher discovery.\n")
        return 127
    env = build_codex_env(home, nvm_candidates)

    cache_root = resolve_cache_dir(getattr(args, "cache_dir", None), home)
    if args.subcommand == "reply" and target_thread == "last":
        resolved_last_tid = resolve_latest_cached_thread_id(
            cache_root / "runs",
            requested_cwd=target_cwd if cwd_arg is not None else None,
        )
        if resolved_last_tid is not None:
            target_thread = resolved_last_tid
    run_id = make_run_id(args.subcommand)
    run_dir = cache_root / "runs" / run_id
    last_msg_path = run_dir / "last_message.md"

    try:
        ws = prepare_workspace_and_sandbox(
            args,
            home=home,
            cache_root=cache_root,
            run_id=run_id,
            cwd_arg=cwd_arg,
            target_cwd=target_cwd,
            target_thread=target_thread,
        )
    except ValueError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 2

    with hold_worktree_shared_lock(ws["worktree_path"], cache_root / "worktrees"):
        return _execute_codex_run_with_workspace(
            args,
            home=home,
            cache_root=cache_root,
            launcher=launcher,
            env=env,
            run_id=run_id,
            run_dir=run_dir,
            last_msg_path=last_msg_path,
            ws=ws,
            target_thread=target_thread,
            is_review_sub=is_review_sub,
            prompt_text=prompt_text,
            max_inline_bytes=max_inline_bytes,
            timeout_seconds=timeout_seconds,
        )


def _execute_codex_run_with_workspace(
    args: argparse.Namespace,
    *,
    home: Path,
    cache_root: Path,
    launcher: str,
    env: Dict[str, str],
    run_id: str,
    run_dir: Path,
    last_msg_path: Path,
    ws: Dict[str, Any],
    target_thread: Optional[str],
    is_review_sub: bool,
    prompt_text: str,
    max_inline_bytes: int,
    timeout_seconds: Optional[float],
) -> int:
    effective_cwd = ws["effective_cwd"]
    sandbox_mode = ws["sandbox_mode"]

    review_req: Optional[Dict[str, Any]] = None
    stdin_payload = prompt_text
    prompt_record = prompt_text
    if is_review_sub:
        try:
            review_req = resolve_review_request(args, home=home, effective_cwd=effective_cwd)
        except ValueError as exc:
            rollback_created_worktree(ws, cache_root / "worktrees")
            sys.stderr.write(f"Error: {exc}\n")
            return 2
        stdin_payload = review_req["stdin_payload"]
        prompt_record = review_req["prompt_record"]

    try:
        cmd = build_exec_command(
            launcher,
            args,
            home=home,
            pass_cd=ws["pass_cd"],
            effective_cwd=effective_cwd,
            last_msg_path=last_msg_path,
            target_thread=target_thread,
            sandbox_mode=sandbox_mode,
            auto_skip_git=ws["auto_skip_git"],
            resume_all=bool(
                ws.get("worktree_path")
                or (args.subcommand == "reply" and target_thread == "last" and _latest_run_had_worktree(cache_root / "runs"))
            ),
            review_args=review_req["review_args"] if review_req is not None else None,
        )
    except ValueError as exc:
        rollback_created_worktree(ws, cache_root / "worktrees")
        sys.stderr.write(f"Error: {exc}\n")
        return 2

    run_dir.mkdir(parents=True, exist_ok=True)
    prompt_path = run_dir / "prompt.txt"
    events_path = run_dir / "events.jsonl"
    stderr_path = run_dir / "stderr.log"
    meta_path = run_dir / "meta.json"

    prompt_path.write_text(prompt_record, encoding="utf-8")
    events_path.write_text("", encoding="utf-8")
    stderr_path.write_text("", encoding="utf-8")

    paths_record = {
        "run_dir": str(run_dir),
        "prompt": str(prompt_path),
        "last_message": str(last_msg_path),
        "events": str(events_path),
        "stderr": str(stderr_path),
        "meta": str(meta_path),
    }

    started_wall = time.monotonic()
    started_iso = utc_now_iso()
    config_defaults = read_codex_config_defaults(home)
    effective_model = getattr(args, "model", None) or config_defaults.get("model")
    meta_lock = threading.Lock()
    meta: Dict[str, Any] = {
        "run_id": run_id,
        "subcommand": args.subcommand,
        "status": "running",
        "thread_id": target_thread if (args.subcommand == "reply" and target_thread != "last") else None,
        "parent_thread_id": target_thread,
        "fresh": bool(getattr(args, "fresh", False)),
        "fresh_thread": True if args.subcommand in ("start", "review", "adversarial-review") else False,
        "memories_disabled": should_disable_memories(args),
        "spec_path": review_req["spec_path"] if review_req is not None else None,
        "target_files": review_req.get("target_files", []) if review_req is not None else [],
        "untracked_targets": review_req.get("untracked_targets", []) if review_req is not None else [],
        "sandbox_mode": sandbox_mode,
        "write_mode": ws["write_mode"],
        "model": effective_model,
        "reasoning_effort": getattr(args, "reasoning_effort", None),
        "cwd": effective_cwd,
        "source_repo_root": ws["source_repo_root"],
        "worktree_path": ws["worktree_path"],
        "worktree_branch": ws["worktree_branch"],
        "worktree_reused": ws["worktree_reused"],
        "worktree_cleaned": False if ws["worktree_path"] else None,
        "launcher_path": launcher,
        "command": cmd,
        "runner_pid": os.getpid(),
        "runner_start_id": get_process_start_id(os.getpid()),
        "pid": None,
        "pid_start_id": None,
        "pgid": None,
        "exit_code": None,
        "timed_out": False,
        "timeout_seconds": getattr(args, "timeout", None),
        "started_at": started_iso,
        "finished_at": None,
        "duration_seconds": None,
        "token_usage": None,
        "net_new_input_tokens": None,
        "context_usage": None,
        "errors": [],
        "warnings": [],
        "progress": {
            "completed_commands": 0,
            "agent_messages": 0,
            "last_event_at": None,
            "last_message_preview": None,
        },
        "output_bytes": 0,
        "truncated": False,
        "paths": paths_record,
    }
    write_json_atomic(meta_path, meta)

    _cancelled = threading.Event()
    proc_holder: Dict[str, Any] = {"proc": None, "signum": None}

    def _on_signal(signum: int, _frame: Any) -> None:
        if proc_holder["signum"] is None:
            proc_holder["signum"] = signum
        _cancelled.set()
        p = proc_holder["proc"]
        if p is not None and p.pid > 0:
            try:
                os.killpg(p.pid, signal.SIGTERM)
            except OSError:
                try:
                    os.kill(p.pid, signal.SIGTERM)
                except OSError:
                    pass

    timed_out = False
    stdout_chunks: List[str] = []
    stderr_chunks: List[str] = []
    t_in: Optional[threading.Thread] = None
    t_out: Optional[threading.Thread] = None
    t_err: Optional[threading.Thread] = None

    prev_sigint = signal.getsignal(signal.SIGINT)
    prev_sigterm = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)
    try:
        if _cancelled.is_set():
            sig = int(proc_holder["signum"] or signal.SIGTERM)
            with meta_lock:
                meta["status"] = "cancelled"
                meta["exit_code"] = 128 + sig
                meta["finished_at"] = utc_now_iso()
                meta["duration_seconds"] = round(time.monotonic() - started_wall, 3)
                meta["errors"] = [f"Terminated by signal {sig}."]
                last_msg_path.write_text("", encoding="utf-8")
                write_json_atomic(meta_path, meta)
            return 128 + sig

        try:
            proc = subprocess.Popen(
                cmd,
                cwd=effective_cwd,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                start_new_session=True,
            )
            proc_holder["proc"] = proc
        except OSError as exc:
            with meta_lock:
                meta["status"] = "failed"
                meta["finished_at"] = utc_now_iso()
                meta["errors"] = [f"Failed to launch Codex CLI: {exc}"]
                last_msg_path.write_text("", encoding="utf-8")
                write_json_atomic(meta_path, meta)
            sys.stderr.write(f"Error: Failed to launch Codex CLI: {exc}\n")
            return 127

        with meta_lock:
            meta["pid"] = proc.pid
            meta["pid_start_id"] = get_process_start_id(proc.pid)
            meta["pgid"] = proc.pid
            write_json_atomic(meta_path, meta)

        def feed_stdin() -> None:
            assert proc.stdin is not None
            try:
                if stdin_payload:
                    proc.stdin.write(stdin_payload)
            except OSError:
                pass
            finally:
                try:
                    proc.stdin.close()
                except OSError:
                    pass

        def drain_stdout() -> None:
            assert proc.stdout is not None
            last_meta_flush = 0.0
            with events_path.open("w", encoding="utf-8") as ef:
                for line in proc.stdout:
                    stdout_chunks.append(line)
                    ef.write(line)
                    ef.flush()
                    stripped = line.strip()
                    if not stripped.startswith("{"):
                        continue
                    try:
                        ev = json.loads(stripped)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(ev, dict):
                        continue
                    ev_type = ev.get("type", "")
                    urgent = False
                    updated = False
                    now_mono = time.monotonic()
                    with meta_lock:
                        if ev_type == "thread.started":
                            tid = ev.get("thread_id") or ev.get("session_id")
                            if isinstance(tid, str) and tid and meta.get("thread_id") != tid:
                                meta["thread_id"] = tid
                                meta["progress"]["last_event_at"] = utc_now_iso()
                                urgent = True
                                updated = True
                        elif ev_type == "item.completed":
                            item = ev.get("item")
                            if isinstance(item, dict):
                                itype = item.get("type", "")
                                if itype == "command_execution":
                                    meta["progress"]["completed_commands"] += 1
                                    meta["progress"]["last_event_at"] = utc_now_iso()
                                    updated = True
                                elif itype in ("agent_message", "assistant_message", "message"):
                                    msg = extract_text_from_item(item)
                                    if msg:
                                        meta["progress"]["agent_messages"] += 1
                                        meta["progress"]["last_message_preview"] = msg.strip()[:160]
                                        meta["progress"]["last_event_at"] = utc_now_iso()
                                        updated = True
                        if updated and (urgent or (now_mono - last_meta_flush) >= 2.0):
                            try:
                                write_json_atomic(meta_path, meta)
                                last_meta_flush = now_mono
                            except OSError:
                                pass

        def drain_stderr() -> None:
            assert proc.stderr is not None
            with stderr_path.open("w", encoding="utf-8") as sf:
                for line in proc.stderr:
                    clean = strip_ansi(line)
                    stderr_chunks.append(clean)
                    sf.write(clean)
                    sf.flush()

        t_in = threading.Thread(target=feed_stdin, daemon=True)
        t_out = threading.Thread(target=drain_stdout, daemon=True)
        t_err = threading.Thread(target=drain_stderr, daemon=True)
        t_in.start()
        t_out.start()
        t_err.start()

        deadline = (time.monotonic() + timeout_seconds) if timeout_seconds is not None else None
        while True:
            if _cancelled.is_set():
                terminate_process_group(proc)
                break
            if proc.poll() is not None:
                break
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    terminate_process_group(proc)
                    break
                wait_slice = min(0.1, remaining)
            else:
                wait_slice = 0.1
            try:
                proc.wait(timeout=wait_slice)
                break
            except subprocess.TimeoutExpired:
                continue

        if _cancelled.is_set():
            terminate_process_group(proc)
    finally:
        signal.signal(signal.SIGINT, prev_sigint)
        signal.signal(signal.SIGTERM, prev_sigterm)

    cancelled_by_signal: Optional[int] = proc_holder["signum"]
    if t_in is not None:
        t_in.join(timeout=2)
    if t_out is not None:
        t_out.join(timeout=2)
    if t_err is not None:
        t_err.join(timeout=2)

    raw_events = "".join(stdout_chunks)
    clean_stderr = "".join(stderr_chunks).strip()
    parsed = parse_events_jsonl(raw_events)
    resolved_tid = parsed["thread_id"] or (
        target_thread if (args.subcommand == "reply" and target_thread != "last") else None
    )

    body = ""
    if last_msg_path.is_file():
        body = last_msg_path.read_text(encoding="utf-8", errors="replace")
    if not body.strip() and parsed["agent_messages"]:
        body = parsed["agent_messages"][-1]
        last_msg_path.write_text(body, encoding="utf-8")
    elif not last_msg_path.is_file():
        last_msg_path.write_text("", encoding="utf-8")

    external_cancel = (run_dir / "cancel.requested").is_file()
    was_cancelled = cancelled_by_signal is not None or external_cancel

    errors_list = list(parsed["errors"])
    warnings_list = list(parsed["warnings"])
    if was_cancelled:
        status = "cancelled"
        final_rc = (128 + cancelled_by_signal) if cancelled_by_signal is not None else 143
        if cancelled_by_signal is not None:
            errors_list.append(f"Terminated by signal {cancelled_by_signal}.")
        else:
            errors_list.append("Cancelled via codex_run.py cancel.")
    elif timed_out:
        status = "timed_out"
        final_rc = 124
        errors_list.append(f"Codex run timed out after {timeout_seconds}s.")
    elif proc.returncode == 0:
        status = "succeeded"
        final_rc = 0
    else:
        status = "failed"
        final_rc = proc.returncode if proc.returncode is not None else 1
        if not errors_list and warnings_list:
            errors_list.extend(warnings_list)

    rollout_ctx = read_rollout_context_usage(home, resolved_tid)
    final_model = meta["model"]
    context_usage: Optional[Dict[str, Any]] = None
    if rollout_ctx is not None:
        if not getattr(args, "model", None) and rollout_ctx.get("model"):
            final_model = rollout_ctx["model"]
        if rollout_ctx.get("context_tokens") is not None:
            context_usage = {
                "context_tokens": rollout_ctx["context_tokens"],
                "context_window": rollout_ctx["context_window"],
                "utilization": rollout_ctx["utilization"],
            }

    output_bytes = len(body.encode("utf-8"))
    rendered_body, truncated = render_output_body(body, last_msg_path, max_inline_bytes)
    with meta_lock:
        with hold_run_meta_lock(run_dir):
            meta.update(
                {
                    "status": status,
                    "thread_id": resolved_tid,
                    "model": final_model,
                    "exit_code": final_rc if timed_out or was_cancelled else proc.returncode,
                    "timed_out": timed_out,
                    "finished_at": utc_now_iso(),
                    "duration_seconds": round(time.monotonic() - started_wall, 3),
                    "token_usage": parsed["token_usage"],
                    "net_new_input_tokens": parsed["net_new_input_tokens"],
                    "context_usage": context_usage,
                    "errors": errors_list,
                    "warnings": warnings_list,
                    "output_bytes": output_bytes,
                    "truncated": truncated,
                }
            )
            write_json_atomic(meta_path, meta)
    prune_run_cache(cache_root / "runs", preserve_run_id=run_id)

    tok_str = format_token_summary(parsed["token_usage"])
    tid_str = resolved_tid or "none"
    wt_part = f" | worktree={ws['worktree_path']}" if ws["worktree_path"] else ""
    net_part = (
        f" | net_in={parsed['net_new_input_tokens']}"
        if parsed["net_new_input_tokens"] is not None
        else ""
    )
    ctx_part = ""
    if context_usage is not None and context_usage.get("context_tokens") is not None:
        if context_usage.get("context_window"):
            pct = (context_usage["context_tokens"] / context_usage["context_window"]) * 100.0
            ctx_part = f" | ctx={context_usage['context_tokens']}/{context_usage['context_window']} ({pct:.1f}%)"
        else:
            ctx_part = f" | ctx={context_usage['context_tokens']}"
    warn_part = f" | warnings={len(warnings_list)}" if warnings_list else ""
    header = (
        f"[codex-delegate | run_id={run_id} | thread_id={tid_str} | "
        f"status={status}{wt_part} | tokens({tok_str}){net_part}{ctx_part}{warn_part} | output={last_msg_path}]"
    )

    sections: List[str] = [header]
    if status != "succeeded":
        diag_lines = [f"Run {status} (exit_code={meta['exit_code']})."]
        if errors_list:
            diag_lines.append("Errors: " + "; ".join(errors_list))
        if clean_stderr:
            diag_lines.append(f"Stderr tail ({stderr_path}):\n{clean_stderr[-1500:]}")
        sections.append("\n".join(diag_lines))
    if rendered_body:
        sections.append(rendered_body)

    sys.stdout.write("\n\n".join(sections) + "\n")
    return final_rc


def validate_run_id_token(raw_id: str) -> str:
    rid = raw_id.strip()
    if not rid or "/" in rid or "\\" in rid or ".." in rid:
        raise ValueError(f"Invalid run_id: {raw_id!r}")
    return rid


def is_meta_run_active(mdata: Dict[str, Any]) -> bool:
    if mdata.get("status") != "running":
        return False
    pid = mdata.get("pid")
    pid_start_id = mdata.get("pid_start_id") if isinstance(mdata.get("pid_start_id"), str) else None
    if isinstance(pid, int) and matches_process_identity(pid, pid_start_id):
        return True
    runner_pid = mdata.get("runner_pid")
    runner_start_id = mdata.get("runner_start_id") if isinstance(mdata.get("runner_start_id"), str) else None
    if pid is None and isinstance(runner_pid, int) and matches_process_identity(runner_pid, runner_start_id):
        return True
    return False


def handle_cancel(args: argparse.Namespace) -> int:
    home = get_home_dir()
    cache_root = resolve_cache_dir(getattr(args, "cache_dir", None), home)
    runs_dir = cache_root / "runs"

    raw_ids = list(getattr(args, "run_ids", []) or [])
    opt_id = getattr(args, "run_id_opt", None)
    if opt_id:
        raw_ids.append(opt_id)
    cancel_all = bool(getattr(args, "all", False))

    if cancel_all and raw_ids:
        sys.stderr.write("Error: Cannot combine `<run_id>` with `--all`.\n")
        return 2
    if not cancel_all and not raw_ids:
        sys.stderr.write("Error: `cancel` requires `<run_id>` or `--all`.\n")
        return 2

    try:
        target_ids = [validate_run_id_token(r) for r in raw_ids]
    except ValueError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 2

    cancelled: List[str] = []
    already_finished: List[str] = []
    errors: List[str] = []

    if cancel_all:
        candidate_ids: List[str] = []
        if runs_dir.is_dir():
            for entry in sorted(runs_dir.iterdir(), key=lambda p: p.name):
                mfile = entry / "meta.json"
                if not mfile.is_file():
                    continue
                try:
                    mdata = json.loads(mfile.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                if isinstance(mdata, dict) and mdata.get("status") == "running":
                    candidate_ids.append(entry.name)
    else:
        candidate_ids = target_ids

    for rid in candidate_ids:
        run_dir = runs_dir / rid
        meta_path = run_dir / "meta.json"
        if not meta_path.is_file():
            msg = f"Run not found: {rid}"
            errors.append(msg)
            sys.stderr.write(f"Error: {msg}\n")
            continue

        try:
            mdata = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            msg = f"Failed to read meta.json for {rid}: {exc}"
            errors.append(msg)
            sys.stderr.write(f"Error: {msg}\n")
            continue

        if not isinstance(mdata, dict):
            msg = f"Corrupt meta.json for {rid}"
            errors.append(msg)
            sys.stderr.write(f"Error: {msg}\n")
            continue

        cur_status = mdata.get("status")
        if cur_status != "running":
            already_finished.append(rid)
            continue

        # Mark cancellation intent before signaling so wrapper process records status="cancelled"
        try:
            (run_dir / "cancel.requested").write_text(utc_now_iso() + "\n", encoding="utf-8")
        except OSError:
            pass

        pid = mdata.get("pid") if isinstance(mdata.get("pid"), int) else None
        pid_start_id = mdata.get("pid_start_id") if isinstance(mdata.get("pid_start_id"), str) else None
        pgid = mdata.get("pgid") if isinstance(mdata.get("pgid"), int) else pid
        runner_pid = mdata.get("runner_pid") if isinstance(mdata.get("runner_pid"), int) else None
        runner_start_id = (
            mdata.get("runner_start_id") if isinstance(mdata.get("runner_start_id"), str) else None
        )

        runner_verified = bool(
            runner_pid
            and runner_pid != os.getpid()
            and matches_process_identity(runner_pid, runner_start_id)
        )
        child_verified = matches_process_identity(pid, pid_start_id)

        if runner_verified and runner_pid is not None:
            try:
                os.kill(runner_pid, signal.SIGTERM)
            except OSError:
                pass

        if child_verified:
            terminate_pgid_by_id(pgid, pid)

        if runner_verified and runner_pid is not None:
            wait_deadline = time.monotonic() + 1.0
            while time.monotonic() < wait_deadline and matches_process_identity(runner_pid, runner_start_id):
                time.sleep(0.03)

        # Ensure meta.json reflects status == "cancelled" without racing runner's terminal write
        with hold_run_meta_lock(run_dir):
            try:
                latest = json.loads(meta_path.read_text(encoding="utf-8"))
                if isinstance(latest, dict):
                    mdata = latest
            except (OSError, json.JSONDecodeError):
                pass

            if mdata.get("status") == "running":
                mdata["status"] = "cancelled"
                if mdata.get("finished_at") is None:
                    mdata["finished_at"] = utc_now_iso()
                if mdata.get("exit_code") is None:
                    mdata["exit_code"] = 143
                errs = list(mdata.get("errors") or [])
                if not any("cancel" in str(e).lower() or "signal" in str(e).lower() for e in errs):
                    errs.append("Cancelled via codex_run.py cancel.")
                mdata["errors"] = errs
                write_json_atomic(meta_path, mdata)
                cancelled.append(rid)
            elif mdata.get("status") == "cancelled":
                cancelled.append(rid)
            else:
                already_finished.append(rid)

    ok = len(errors) == 0
    payload = {
        "ok": ok,
        "cancelled": cancelled,
        "already_finished": already_finished,
        "errors": errors,
    }
    sys.stdout.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    return 0 if ok else 1


def handle_cleanup(args: argparse.Namespace) -> int:
    home = get_home_dir()
    cache_root = resolve_cache_dir(getattr(args, "cache_dir", None), home)
    runs_dir = cache_root / "runs"
    worktrees_root = cache_root / "worktrees"

    raw_ids = list(getattr(args, "run_ids", []) or [])
    opt_id = getattr(args, "run_id_opt", None)
    if opt_id:
        raw_ids.append(opt_id)
    clean_all = bool(getattr(args, "all", False))
    force = bool(getattr(args, "force", False))

    if clean_all and raw_ids:
        sys.stderr.write("Error: Cannot combine `<run_id>` with `--all`.\n")
        return 2
    if not clean_all and not raw_ids:
        sys.stderr.write("Error: `cleanup` requires `<run_id>` or `--all`.\n")
        return 2

    try:
        target_ids = [validate_run_id_token(r) for r in raw_ids]
    except ValueError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 2

    all_metas: Dict[str, Tuple[Path, Dict[str, Any]]] = {}
    if runs_dir.is_dir():
        for entry in sorted(runs_dir.iterdir(), key=lambda p: p.name):
            mfile = entry / "meta.json"
            if not mfile.is_file():
                continue
            try:
                mdata = json.loads(mfile.read_text(encoding="utf-8"))
                if isinstance(mdata, dict):
                    all_metas[entry.name] = (mfile, mdata)
            except (OSError, json.JSONDecodeError):
                continue

    cleaned_ids: List[str] = []
    cleaned_worktrees: List[str] = []
    skipped: List[Dict[str, Any]] = []
    errors: List[str] = []
    processed_wt_paths: set[str] = set()

    if clean_all:
        candidate_ids = list(all_metas.keys())
        if worktrees_root.is_dir():
            for wt_entry in sorted(worktrees_root.iterdir(), key=lambda p: p.name):
                if wt_entry.is_dir() and wt_entry.name not in all_metas:
                    candidate_ids.append(wt_entry.name)
    else:
        candidate_ids = target_ids

    for rid in candidate_ids:
        meta_pair = all_metas.get(rid)
        fallback_wt = worktrees_root / rid
        if meta_pair is None and not fallback_wt.exists():
            if not clean_all:
                msg = f"Run not found: {rid}"
                errors.append(msg)
                sys.stderr.write(f"Error: {msg}\n")
            continue

        mdata = meta_pair[1] if meta_pair is not None else {}
        wt_raw = mdata.get("worktree_path")
        if not isinstance(wt_raw, str) or not wt_raw:
            if fallback_wt.is_dir():
                wt_raw = str(fallback_wt)
            else:
                if not clean_all:
                    skipped.append({"run_id": rid, "reason": "no_worktree"})
                continue

        wt_resolved_str = str(Path(wt_raw).resolve())
        if wt_resolved_str in processed_wt_paths:
            if mdata.get("worktree_cleaned") and rid not in cleaned_ids:
                cleaned_ids.append(rid)
            continue

        if mdata.get("worktree_cleaned") and not os.path.exists(wt_raw):
            if not clean_all:
                skipped.append({"run_id": rid, "worktree_path": wt_raw, "reason": "already_cleaned"})
            continue

        # Check whether any run sharing this worktree is still actively running
        sharing_runs = [
            (other_rid, other_mfile, other_meta)
            for other_rid, (other_mfile, other_meta) in all_metas.items()
            if isinstance(other_meta.get("worktree_path"), str)
            and other_meta["worktree_path"]
            and str(Path(other_meta["worktree_path"]).resolve()) == wt_resolved_str
        ]
        active_holders = [other_rid for other_rid, _, other_meta in sharing_runs if is_meta_run_active(other_meta)]
        wt_locked = is_worktree_locked_by_runner(wt_raw, worktrees_root)
        if (active_holders or wt_locked) and not force:
            holder_list = active_holders or [rid]
            skipped.append(
                {
                    "run_id": rid,
                    "worktree_path": wt_raw,
                    "reason": "active_run",
                    "active_runs": holder_list,
                }
            )
            if not clean_all:
                msg = f"Run {holder_list[0]} is still active; cancel it first or pass --force."
                errors.append(msg)
                sys.stderr.write(f"Error: {msg}\n")
            continue

        src_root = mdata.get("source_repo_root") if isinstance(mdata.get("source_repo_root"), str) else None
        if not src_root:
            for _, _, other_meta in sharing_runs:
                if isinstance(other_meta.get("source_repo_root"), str) and other_meta["source_repo_root"]:
                    src_root = other_meta["source_repo_root"]
                    break
        if not src_root or not os.path.isdir(src_root):
            src_root = infer_source_repo_from_worktree(Path(wt_raw))

        wt_branch = mdata.get("worktree_branch") if isinstance(mdata.get("worktree_branch"), str) else None
        if not wt_branch:
            for _, _, other_meta in sharing_runs:
                if isinstance(other_meta.get("worktree_branch"), str) and other_meta["worktree_branch"]:
                    wt_branch = other_meta["worktree_branch"]
                    break
        if not wt_branch and fallback_wt.name == rid:
            wt_branch = f"codex-delegate/{rid}"

        rm_err = remove_managed_worktree(
            wt_raw=wt_raw,
            worktrees_root=worktrees_root,
            src_root=src_root,
            wt_branch=wt_branch,
        )
        if rm_err is not None:
            errors.append(rm_err)
            sys.stderr.write(f"Error: {rm_err}\n")
            continue

        processed_wt_paths.add(wt_resolved_str)
        cleaned_worktrees.append(wt_raw)
        cleaned_at = utc_now_iso()
        if sharing_runs:
            for other_rid, other_mfile, other_meta in sharing_runs:
                other_meta["worktree_cleaned"] = True
                other_meta["worktree_cleaned_at"] = cleaned_at
                write_json_atomic(other_mfile, other_meta)
                if other_rid not in cleaned_ids:
                    cleaned_ids.append(other_rid)
        else:
            cleaned_ids.append(rid)

    ok = len(errors) == 0
    payload = {
        "ok": ok,
        "cleaned": cleaned_ids,
        "cleaned_worktrees": cleaned_worktrees,
        "skipped": skipped,
        "errors": errors,
    }
    sys.stdout.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    return 0 if ok else 1


def add_execution_arguments(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("--prompt-file", help="Read prompt text from UTF-8 file (or '-' for stdin).")
    sub.add_argument("--cwd", "-C", help="Working directory for the Codex run.")
    sub.add_argument(
        "--add-dir",
        dest="add_dirs",
        action="append",
        default=[],
        help="Additional writable directory path (requires --write).",
    )
    sub.add_argument("--model", "-m", help="Override Codex model name.")
    sub.add_argument("--reasoning-effort", help="Override model reasoning effort (low, medium, high, xhigh).")
    sub.add_argument("--image", "-i", dest="images", action="append", default=[], help="Attach image file(s).")
    sub.add_argument("--skip-git-repo-check", action="store_true", help="Allow running outside a Git repository.")
    sub.add_argument(
        "-c",
        "--config",
        dest="config_overrides",
        action="append",
        default=[],
        help="Codex config override key=value (repeatable; sandbox/approval overrides are disallowed).",
    )
    sub.add_argument("--timeout", type=float, default=None, help="Optional timeout in seconds (default: unbounded).")


def add_write_arguments(sub: argparse.ArgumentParser) -> None:
    sub.add_argument(
        "--write",
        action="store_true",
        help="Authorize workspace mutations (isolated in a Git worktree by default unless --in-place is set).",
    )
    sub.add_argument(
        "--in-place",
        action="store_true",
        help="With --write, mutate the target working directory directly instead of creating a Git worktree.",
    )
    sub.add_argument(
        "--new-worktree",
        action="store_true",
        help="With --write on reply, create a fresh Git worktree instead of reusing the thread's worktree.",
    )


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--cache-dir",
        default=argparse.SUPPRESS,
        help="Override external cache directory (default: $CODEX_DELEGATE_CACHE_DIR or ~/.cache/codex-delegate).",
    )
    common.add_argument(
        "--max-inline-bytes",
        type=int,
        default=argparse.SUPPRESS,
        help="Maximum response bytes returned inline before head/tail truncation (default: $CODEX_DELEGATE_MAX_INLINE_BYTES or 8192).",
    )

    parser = argparse.ArgumentParser(
        prog="codex_run.py",
        description="Zero-dependency Delegation Runner CLI for Codex Thread execution.",
        parents=[common],
    )
    subparsers = parser.add_subparsers(dest="subcommand", required=True)
    subparsers.add_parser(
        "status",
        parents=[common],
        help="Inspect Codex CLI launcher resolution, proxy wrapper, version, and config defaults.",
    )

    start_parser = subparsers.add_parser(
        "start",
        parents=[common],
        help="Start a new Codex Thread (read-only by default; isolated Git worktree with --write).",
    )
    add_execution_arguments(start_parser)
    add_write_arguments(start_parser)
    start_parser.add_argument(
        "--fresh",
        action="store_true",
        help="Explicitly confirm starting a brand-new Codex Thread (disables Codex persistent memories by default).",
    )
    start_parser.add_argument(
        "--with-memories",
        action="store_true",
        help="Keep Codex persistent memories enabled even when --fresh is set.",
    )
    start_parser.add_argument(
        "stdin_marker",
        nargs="?",
        default=None,
        help="Optional '-' marker indicating prompt should be read from stdin.",
    )

    reply_parser = subparsers.add_parser(
        "reply",
        parents=[common],
        help="Continue an existing Codex Thread (read-only by default; isolated Git worktree with --write).",
    )
    reply_parser.add_argument("--thread-id", dest="thread_id_opt", help="Target Codex Thread ID (or 'last').")
    reply_parser.add_argument("--last", action="store_true", help="Resume the most recent Codex Thread.")
    add_execution_arguments(reply_parser)
    add_write_arguments(reply_parser)
    reply_parser.add_argument(
        "pos_args",
        nargs="*",
        help="Target <thread_id> (or 'last') and optional '-' stdin marker.",
    )

    fork_parser = subparsers.add_parser(
        "fork",
        parents=[common],
        help="Fork an existing Codex Thread into a new Codex Thread.",
    )
    fork_parser.add_argument("--thread-id", dest="thread_id_opt", help="Source Codex Thread ID to fork.")
    add_execution_arguments(fork_parser)
    add_write_arguments(fork_parser)
    fork_parser.add_argument(
        "pos_args",
        nargs="*",
        help="Source <thread_id> and optional '-' stdin marker.",
    )

    review_parser = subparsers.add_parser(
        "review",
        parents=[common],
        help="Run a read-only Codex code review (--uncommitted, --base, --commit, or custom instructions).",
    )
    add_execution_arguments(review_parser)
    review_parser.add_argument(
        "--uncommitted",
        action="store_true",
        help="Review staged, unstaged, and untracked changes (default when no target or prompt is passed).",
    )
    review_parser.add_argument("--base", help="Review changes against the given base branch/ref.")
    review_parser.add_argument("--commit", help="Review changes introduced by a commit SHA.")
    review_parser.add_argument("--title", help="Optional commit/PR title to display in the review summary.")
    review_parser.add_argument(
        "stdin_marker",
        nargs="?",
        default=None,
        help="Optional '-' marker indicating custom review instructions should be read from stdin.",
    )

    adv_parser = subparsers.add_parser(
        "adversarial-review",
        parents=[common],
        help="Run a fresh read-only skeptical architecture/risk review with file:line grounding and optional --spec.",
    )
    add_execution_arguments(adv_parser)
    adv_parser.add_argument(
        "--spec",
        help="Optional specification or Resolution Brief file path to verify the diff against.",
    )
    adv_parser.add_argument(
        "--uncommitted",
        action="store_true",
        help="Focus review on staged, unstaged, and untracked working-tree changes.",
    )
    adv_parser.add_argument("--base", help="Focus review on changes against the given base branch/ref.")
    adv_parser.add_argument("--commit", help="Focus review on changes introduced by a commit SHA.")
    adv_parser.add_argument(
        "--files",
        "--file",
        dest="files",
        action="append",
        default=[],
        help="Target file path(s) to focus review on (repeatable; detects Git untracked files).",
    )
    adv_parser.add_argument(
        "--fresh",
        action="store_true",
        default=True,
        help="Run in a brand-new fresh Codex Thread with persistent memories disabled by default (ADR-0002).",
    )
    adv_parser.add_argument(
        "--with-memories",
        action="store_true",
        help="Keep Codex persistent memories enabled during adversarial-review.",
    )
    adv_parser.add_argument(
        "stdin_marker",
        nargs="?",
        default=None,
        help="Optional '-' marker indicating additional focus instructions should be read from stdin.",
    )

    cancel_parser = subparsers.add_parser(
        "cancel",
        parents=[common],
        help="Terminate active Codex run process groups cleanly and mark meta.json cancelled.",
    )
    cancel_parser.add_argument("--run-id", dest="run_id_opt", help="Specific active run_id to cancel.")
    cancel_parser.add_argument("--all", action="store_true", help="Cancel all actively running Codex runs.")
    cancel_parser.add_argument("run_ids", nargs="*", help="One or more active <run_id> values to cancel.")

    cleanup_parser = subparsers.add_parser(
        "cleanup",
        parents=[common],
        help="Remove temporary delegated Git worktrees safely without harming the primary checkout.",
    )
    cleanup_parser.add_argument("--run-id", dest="run_id_opt", help="Specific run_id worktree to clean up.")
    cleanup_parser.add_argument("--all", action="store_true", help="Clean up all inactive delegated worktrees.")
    cleanup_parser.add_argument("--force", action="store_true", help="Force removal even if run is marked active.")
    cleanup_parser.add_argument("run_ids", nargs="*", help="One or more <run_id> values to clean up.")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.subcommand == "status":
        return handle_status(args)
    if args.subcommand == "cancel":
        return handle_cancel(args)
    if args.subcommand == "cleanup":
        return handle_cleanup(args)
    if args.subcommand in ("start", "reply", "fork", "review", "adversarial-review"):
        return execute_codex_run(args)
    parser.error(f"Unknown subcommand: {args.subcommand}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
