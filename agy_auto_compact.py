#!/usr/bin/env python3
"""Standalone idle and high-context auto-compaction for Antigravity.

Cross-platform (Windows / macOS / Linux), Python 3.10+ stdlib-only.
Derived from vittoriocompagno/antigravity-kit's standalone compaction module.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import datetime
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

IS_WINDOWS = os.name == "nt"
IS_MACOS = sys.platform == "darwin"
IS_LINUX = sys.platform.startswith("linux")

if IS_WINDOWS:
    import msvcrt
else:
    import fcntl

APP_DATA_CANDIDATES = ("antigravity", "antigravity-cli", "antigravity-ide")
ARCHIVED_PBTXT_RE = re.compile(r"\barchived\s*:\s*true\b", re.IGNORECASE)
HOOK_KEY = "agy-high-context-compact"
WIN_RUN_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
WIN_RUN_VALUE_NAME = "AntigravityAutoCompact"
SYSTEMD_SERVICE_NAME = "agy-auto-compact.service"
SYSTEMD_TIMER_NAME = "agy-auto-compact.timer"
LAUNCHD_LABEL = "com.antigravity.auto-compact"

TOP_LEVEL_CONVS_SQL = """
    SELECT
        conversation_id,
        title,
        step_count,
        last_modified_time,
        workspace_uris,
        status,
        parent_conversation_id,
        nesting_depth,
        not_fully_idle,
        killed
    FROM conversation_summaries
    WHERE parent_conversation_id = ''
      AND nesting_depth = 0
      AND killed = 0
    ORDER BY last_modified_time DESC
    LIMIT 100
"""

_LOG_FILE: Path | None = None
_LOG_MAX_BYTES = 2 * 1024 * 1024


@dataclasses.dataclass(frozen=True)
class CompactConfig:
    """Single-source-of-truth configuration for auto-compaction."""

    min_tokens: int = 150_000
    immediate_tokens: int = 250_000
    min_idle_sec: int = 900
    max_idle_sec: int = 3600
    timeout_sec: int = 240
    error_retry_cooldown_sec: int = 1800
    app_data_dir: str = ""

    @classmethod
    def from_env(cls) -> CompactConfig:
        def _int_env(name: str, default: int) -> int:
            raw = os.environ.get(name)
            if raw is None or not raw.strip():
                return default
            try:
                return int(raw)
            except ValueError:
                return default

        return cls(
            min_tokens=_int_env("AGY_COMPACT_MIN_TOKENS", cls.min_tokens),
            immediate_tokens=_int_env("AGY_COMPACT_IMMEDIATE_TOKENS", cls.immediate_tokens),
            min_idle_sec=_int_env("AGY_COMPACT_MIN_IDLE_SEC", cls.min_idle_sec),
            max_idle_sec=_int_env("AGY_COMPACT_MAX_IDLE_SEC", cls.max_idle_sec),
            timeout_sec=_int_env("AGY_COMPACT_TIMEOUT_SEC", cls.timeout_sec),
            error_retry_cooldown_sec=_int_env(
                "AGY_COMPACT_ERROR_COOLDOWN_SEC", cls.error_retry_cooldown_sec
            ),
            app_data_dir=os.environ.get("AGY_APP_DATA_DIR", "").strip(),
        )


@dataclasses.dataclass(frozen=True)
class RuntimePaths:
    """Resolved filesystem paths rooted at a user home directory."""

    home: Path
    gemini_dir: Path
    app_data_dir: str
    state_dir: Path
    local_bin_dir: Path

    @property
    def app_root(self) -> Path:
        return self.gemini_dir / self.app_data_dir

    @property
    def summary_db(self) -> Path:
        return self.app_root / "conversation_summaries.db"

    @property
    def state_file(self) -> Path:
        return self.state_dir / "state.json"

    @property
    def ignore_file(self) -> Path:
        return self.state_dir / "ignore.json"

    @property
    def lock_file(self) -> Path:
        return self.state_dir / "lock"

    @property
    def daemon_lock_file(self) -> Path:
        return self.state_dir / "daemon.lock"

    @property
    def log_file(self) -> Path:
        return self.state_dir / "compact.log"

    @property
    def hooks_json(self) -> Path:
        return self.gemini_dir / "config" / "hooks.json"

    @property
    def installed_script(self) -> Path:
        return self.local_bin_dir / "agy-auto-compact.py"


def detect_app_data_dir(gemini_dir: Path, override: str = "") -> str:
    if override:
        return override
    for candidate in APP_DATA_CANDIDATES:
        if (gemini_dir / candidate / "conversation_summaries.db").is_file():
            return candidate
    for candidate in APP_DATA_CANDIDATES:
        if (gemini_dir / candidate).is_dir():
            return candidate
    return "antigravity"


def resolve_paths(
    home_override: Path | None = None,
    gemini_override: Path | None = None,
    app_data_override: str = "",
) -> RuntimePaths:
    home = (home_override or Path.home()).expanduser().resolve()
    if gemini_override is not None:
        gemini_dir = gemini_override.expanduser()
    elif home_override is not None:
        gemini_dir = home / ".gemini"
    else:
        env_gemini = os.environ.get("AGY_GEMINI_DIR", "").strip()
        gemini_dir = Path(env_gemini).expanduser() if env_gemini else home / ".gemini"

    if home_override is not None:
        state_dir = home / ".local" / "state" / "agy-idle-compact"
    else:
        xdg_state = os.environ.get("XDG_STATE_HOME", "").strip()
        base_state = Path(xdg_state).expanduser() if xdg_state else home / ".local" / "state"
        state_dir = base_state / "agy-idle-compact"

    app_data_dir = detect_app_data_dir(gemini_dir, app_data_override)
    return RuntimePaths(
        home=home,
        gemini_dir=gemini_dir,
        app_data_dir=app_data_dir,
        state_dir=state_dir,
        local_bin_dir=home / ".local" / "bin",
    )


def resolve_agy_bin(home: Path | None = None) -> str | None:
    env_bin = os.environ.get("AGY_BIN", "").strip()
    if env_bin:
        try:
            p = Path(env_bin).expanduser()
            if p.is_file():
                return str(p)
        except OSError:
            pass
        found = shutil.which(env_bin)
        return found if found else None

    which_bin = shutil.which("agy")
    if which_bin:
        return which_bin

    base_home = home or Path.home()
    local_app_env = os.environ.get("LOCALAPPDATA", "").strip()
    local_app = Path(local_app_env) if local_app_env else (base_home / "AppData" / "Local")
    candidates = [
        local_app / "agy" / "bin" / "agy.exe",
        base_home / ".local" / "bin" / ("agy.exe" if IS_WINDOWS else "agy"),
        Path("/usr/local/bin/agy"),
    ]
    for cand in candidates:
        try:
            if cand.is_file():
                return str(cand)
        except OSError:
            continue
    return None


def is_windows_store_stub(py_path: str) -> bool:
    if not IS_WINDOWS:
        return False
    norm = py_path.replace("/", "\\").lower()
    return "\\microsoft\\windowsapps\\" in norm


def log(msg: str) -> None:
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    line = f"[{ts}] {msg}"
    if _LOG_FILE is not None:
        try:
            _LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
            if _LOG_FILE.exists() and _LOG_FILE.stat().st_size > _LOG_MAX_BYTES:
                old = _LOG_FILE.with_suffix(".log.old")
                _LOG_FILE.replace(old)
            with _LOG_FILE.open("a", encoding="utf-8", errors="replace") as f:
                f.write(line + "\n")
            return
        except OSError:
            pass
    if sys.stdout is not None:
        print(line, flush=True)


def acquire_lock(lock_path: Path):
    """Acquire a non-blocking exclusive lock; returns open file handle or None."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if IS_WINDOWS:
        fd = open(lock_path, "a+b")
        try:
            fd.seek(0, os.SEEK_END)
            if fd.tell() == 0:
                fd.write(b"1")
                fd.flush()
            fd.seek(0)
            msvcrt.locking(fd.fileno(), msvcrt.LK_NBLCK, 1)
            return fd
        except OSError:
            fd.close()
            return None
    fd = open(lock_path, "w", encoding="utf-8")
    try:
        fcntl.flock(fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except BlockingIOError:
        fd.close()
        return None


def release_lock(fd) -> None:
    if fd is None:
        return
    try:
        if IS_WINDOWS:
            fd.seek(0)
            msvcrt.locking(fd.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(fd.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        fd.close()
    except OSError:
        pass


def parse_timestamp(value: str | None) -> float | None:
    if not value:
        return None
    s = value.strip()
    if not s or s.startswith("0001-"):
        return None
    s = re.sub(r"(\.\d{6})\d+", r"\1", s)
    s = s.replace(" ", "T", 1).replace("Z", "+00:00")
    try:
        dt = datetime.datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def load_state(state_file: Path) -> dict:
    try:
        if not state_file.is_file():
            return {"version": 1, "compacted": {}}
        data = json.loads(state_file.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("compacted"), dict):
            return data
    except Exception:
        pass
    return {"version": 1, "compacted": {}}


def save_state(state_file: Path, state: dict) -> None:
    state_file.parent.mkdir(parents=True, exist_ok=True)
    compacted = state.get("compacted", {})
    if isinstance(compacted, dict) and len(compacted) > 200:
        items = sorted(
            compacted.items(),
            key=lambda kv: kv[1].get("attemptedAt", 0) if isinstance(kv[1], dict) else 0,
            reverse=True,
        )[:200]
        state["compacted"] = dict(items)
    tmp = state_file.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    tmp.replace(state_file)


def load_ignore_list(ignore_file: Path) -> list[str]:
    """Fail-open loader for ignore.json (supports UTF-8 BOM, rejects non-list/non-str)."""
    try:
        if not ignore_file.is_file():
            return []
        raw = ignore_file.read_text(encoding="utf-8-sig")
        data = json.loads(raw)
        if not isinstance(data, list):
            return []
        return [item.strip() for item in data if isinstance(item, str) and item.strip()]
    except Exception:
        return []


def is_ignored(cid: str, ignore_entries: list[str]) -> bool:
    if not cid or not ignore_entries:
        return False
    return any(entry and (cid == entry or cid.startswith(entry)) for entry in ignore_entries)


def is_archived(app_root: Path, cid: str) -> bool:
    pbtxt = app_root / "annotations" / f"{cid}.pbtxt"
    try:
        if not pbtxt.is_file():
            return False
        return bool(ARCHIVED_PBTXT_RE.search(pbtxt.read_text(encoding="utf-8", errors="replace")))
    except OSError:
        return False


def _parse_transcript_lines(lines: list[str]) -> dict:
    info = {
        "usedTokens": 0,
        "alreadyCompacted": False,
        "lastStepIndex": -1,
    }
    last_meaningful_type = None
    last_user_text = ""

    for line in reversed(lines):
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(row, dict):
            continue

        step_idx = row.get("step_index")
        if isinstance(step_idx, int) and step_idx > info["lastStepIndex"]:
            info["lastStepIndex"] = step_idx

        rtype = row.get("type")
        if last_meaningful_type is None and rtype in ("CHECKPOINT", "PLANNER_RESPONSE", "USER_INPUT"):
            last_meaningful_type = rtype

        if rtype == "USER_INPUT" and not last_user_text:
            content = row.get("content") or ""
            if isinstance(content, str):
                m = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", content, re.DOTALL)
                last_user_text = (m.group(1) if m else content).strip().lower()

        if rtype == "PLANNER_RESPONSE" and info["usedTokens"] == 0:
            inp = int(row.get("input_tokens") or 0)
            cache = int(row.get("cache_read_tokens") or 0)
            if inp + cache > 0:
                info["usedTokens"] = inp + cache

        if info["usedTokens"] > 0 and last_meaningful_type is not None and last_user_text:
            break

    if last_meaningful_type == "CHECKPOINT":
        info["alreadyCompacted"] = True
    elif last_user_text == "/compact" or last_user_text.startswith("/compact "):
        info["alreadyCompacted"] = True

    return info


def inspect_transcript(
    transcript_path: Path,
    max_tail_bytes: int = 262_144,
    hard_cap_bytes: int = 2_097_152,
) -> dict:
    """Read tail of transcript.jsonl, adaptively expanding up to 2 MB when needed."""
    empty = {"usedTokens": 0, "alreadyCompacted": False, "lastStepIndex": -1}
    try:
        if not transcript_path.is_file():
            return empty
        cap = max(1, hard_cap_bytes)
        window = min(max(1, max_tail_bytes), cap)
        with transcript_path.open("rb") as f:
            size = os.fstat(f.fileno()).st_size
            while True:
                read_len = min(size, window)
                if size > read_len:
                    f.seek(size - read_len)
                    f.readline()
                else:
                    f.seek(0)
                lines = f.read().decode("utf-8", errors="replace").splitlines()
                info = _parse_transcript_lines(lines)
                if info["usedTokens"] > 0 or read_len >= size or window >= cap:
                    return info
                window = min(window * 2, cap)
    except OSError:
        return empty


def workspace_from_uris(raw: str | None, fallback_home: Path) -> str:
    if not raw:
        return str(fallback_home)
    try:
        uris = json.loads(raw)
        if isinstance(uris, list) and uris:
            first = str(uris[0])
            parsed = urllib.parse.urlparse(first)
            if parsed.scheme == "file":
                local_path = urllib.request.url2pathname(parsed.path)
                if parsed.netloc and parsed.netloc.lower() != "localhost":
                    local_path = f"\\\\{parsed.netloc}{local_path}"
                if os.path.isdir(local_path):
                    return local_path
            elif os.path.isdir(first):
                return first
    except Exception:
        pass
    return str(fallback_home)


def should_skip_previous_attempt(
    prev: dict | None,
    step_count: int,
    now_ts: float,
    error_cooldown_sec: int,
) -> tuple[bool, str]:
    if not isinstance(prev, dict) or prev.get("stepCount") != step_count:
        return False, ""
    status = prev.get("status")
    if status == "error" and error_cooldown_sec >= 0:
        elapsed = now_ts - float(prev.get("attemptedAt") or 0)
        if elapsed >= error_cooldown_sec:
            return False, ""
        return True, f"error cooldown ({int(error_cooldown_sec - elapsed)}s left at step {step_count})"
    return True, f"already attempted at step {step_count} (status={status})"


def _evaluate_conversation_row(
    row: tuple,
    paths: RuntimePaths,
    cfg: CompactConfig,
    now_ts: float,
    ignore_entries: list[str],
    compacted_map: dict,
    *,
    only_conv: str | None = None,
    enforce_max_idle: bool = True,
    require_min_tokens: bool = True,
) -> dict | None:
    cid, title, step_count, last_mod, ws_uris, status, parent_id, depth, not_idle, killed = row
    if parent_id or depth or killed:
        return None
    if only_conv and cid != only_conv:
        return None

    mod_ts = parse_timestamp(last_mod)
    if mod_ts is None:
        return None
    idle_sec = now_ts - mod_ts
    step_num = int(step_count or 0)
    transcript_path = paths.app_root / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"

    # Cheap checks before reading transcript from disk
    if is_ignored(cid, ignore_entries):
        return {
            "conversationId": cid,
            "title": title or "",
            "stepCount": step_num,
            "usedTokens": 0,
            "idleSec": idle_sec,
            "idleMin": round(idle_sec / 60, 1),
            "status": status,
            "cwd": workspace_from_uris(ws_uris, paths.home),
            "transcriptPath": transcript_path,
            "eligible": False,
            "reason": "ignored",
        }

    if enforce_max_idle and not only_conv and cfg.max_idle_sec > 0 and idle_sec > cfg.max_idle_sec:
        return None

    tinfo = inspect_transcript(transcript_path)
    used_tokens = tinfo["usedTokens"]
    if require_min_tokens and used_tokens < cfg.min_tokens:
        return None

    is_immediate = cfg.immediate_tokens > 0 and used_tokens >= cfg.immediate_tokens
    reason = "eligible"
    if status != "CASCADE_RUN_STATUS_IDLE" or not_idle:
        reason = f"status={status} not_fully_idle={not_idle}"
    elif tinfo["alreadyCompacted"]:
        reason = "already compacted"
    elif is_archived(paths.app_root, cid):
        reason = "archived"
    elif used_tokens < cfg.min_tokens:
        reason = f"tokens {used_tokens:,} < {cfg.min_tokens:,}"
    elif not only_conv and cfg.max_idle_sec > 0 and idle_sec > cfg.max_idle_sec:
        reason = f"idle {idle_sec/60:.1f}m > {cfg.max_idle_sec/60:.1f}m"
    elif not only_conv and not is_immediate and idle_sec < cfg.min_idle_sec:
        reason = f"idle {idle_sec/60:.1f}m < {cfg.min_idle_sec/60:.1f}m"
    else:
        skip, prev_reason = should_skip_previous_attempt(
            compacted_map.get(cid) if isinstance(compacted_map, dict) else None,
            step_num,
            now_ts,
            cfg.error_retry_cooldown_sec,
        )
        if skip:
            reason = prev_reason

    return {
        "conversationId": cid,
        "title": title or "",
        "stepCount": step_num,
        "usedTokens": used_tokens,
        "idleSec": idle_sec,
        "idleMin": round(idle_sec / 60, 1),
        "status": status,
        "cwd": workspace_from_uris(ws_uris, paths.home),
        "transcriptPath": transcript_path,
        "eligible": reason == "eligible",
        "reason": reason,
    }


def fetch_candidates(
    con: sqlite3.Connection,
    paths: RuntimePaths,
    cfg: CompactConfig,
    now_ts: float,
    only_conv: str | None,
    verbose: bool,
    ignore_entries: list[str] | None = None,
) -> list[dict]:
    entries = load_ignore_list(paths.ignore_file) if ignore_entries is None else ignore_entries
    candidates = []
    for row in con.execute(TOP_LEVEL_CONVS_SQL):
        ev = _evaluate_conversation_row(
            row,
            paths,
            cfg,
            now_ts,
            entries,
            {},
            only_conv=only_conv,
            enforce_max_idle=True,
            require_min_tokens=True,
        )
        if ev is None:
            continue
        if not ev["eligible"]:
            if verbose:
                log(f"skip {ev['conversationId'][:12]} ({ev['title']!r}, {ev['usedTokens']:,} tok): {ev['reason']}")
            continue
        candidates.append(ev)
    return candidates


def list_conversations(
    paths: RuntimePaths,
    cfg: CompactConfig,
    *,
    now_ts: float | None = None,
) -> list[dict]:
    if not paths.summary_db.is_file():
        return []
    current_ts = now_ts if now_ts is not None else time.time()
    ignore_entries = load_ignore_list(paths.ignore_file)
    state = load_state(paths.state_file)
    compacted_map = state.get("compacted", {})

    results: list[dict] = []
    try:
        with contextlib.closing(
            sqlite3.connect(f"{paths.summary_db.resolve().as_uri()}?mode=ro", uri=True, timeout=5.0)
        ) as con:
            for row in con.execute(TOP_LEVEL_CONVS_SQL):
                ev = _evaluate_conversation_row(
                    row,
                    paths,
                    cfg,
                    current_ts,
                    ignore_entries,
                    compacted_map,
                    only_conv=None,
                    enforce_max_idle=False,
                    require_min_tokens=False,
                )
                if ev is None:
                    continue
                results.append(
                    {
                        "conversationId": ev["conversationId"],
                        "title": ev["title"],
                        "usedTokens": ev["usedTokens"],
                        "idleSec": round(ev["idleSec"], 1),
                        "idleMin": ev["idleMin"],
                        "status": ev["status"],
                        "stepCount": ev["stepCount"],
                        "reason": ev["reason"],
                    }
                )
    except sqlite3.Error:
        return []
    return results


def run_acp_compact(
    cid: str,
    cwd: str,
    paths: RuntimePaths,
    timeout_sec: int,
) -> tuple[bool, str]:
    """Trigger native `/compact` CHECKPOINT through `agy acp --stdio`."""
    agy_bin = resolve_agy_bin(paths.home)
    if not agy_bin:
        return False, "agy binary not found"

    cmd = [
        agy_bin,
        "acp",
        "--stdio",
        "--gemini-dir",
        str(paths.gemini_dir),
        "--app-data-dir",
        paths.app_data_dir,
    ]
    popen_kwargs: dict = {
        "stdin": subprocess.PIPE,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if IS_WINDOWS:
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

    proc = subprocess.Popen(cmd, **popen_kwargs)
    deadline = time.time() + timeout_sec

    def send(msg: dict) -> None:
        assert proc.stdin is not None
        proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()

    def recv_until(req_id: int) -> dict:
        assert proc.stdout is not None
        while time.time() < deadline:
            line = proc.stdout.readline()
            if not line:
                err = (proc.stderr.read() if proc.stderr else "")[:300]
                raise RuntimeError(f"EOF from agy acp: {err}")
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if obj.get("id") == req_id:
                if "error" in obj:
                    raise RuntimeError(f"ACP error on id={req_id}: {obj['error']}")
                return obj
        raise TimeoutError(f"timeout after {timeout_sec}s waiting for id={req_id}")

    try:
        send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1, "clientCapabilities": {}}})
        recv_until(1)

        send({"jsonrpc": "2.0", "id": 2, "method": "session/load", "params": {"sessionId": cid, "cwd": cwd, "mcpServers": []}})
        recv_until(2)

        send({"jsonrpc": "2.0", "id": 3, "method": "session/prompt", "params": {"sessionId": cid, "prompt": [{"type": "text", "text": "/compact"}]}})
        res = recv_until(3)
        return True, json.dumps(res.get("result") or {})[:200]
    except Exception as exc:
        return False, str(exc)[:300]
    finally:
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=2)
            except Exception:
                pass


def schedule_delayed_compact(cid: str, immediate_tokens: int, paths: RuntimePaths) -> None:
    script = str(Path(__file__).resolve())
    args = [
        script,
        "--conversation",
        cid,
        "--min-tokens",
        str(immediate_tokens),
        "--home",
        str(paths.home),
        "--gemini-dir",
        str(paths.gemini_dir),
        "--app-data-dir",
        paths.app_data_dir,
        "--log-file",
        str(paths.log_file),
    ]

    if IS_WINDOWS:
        py_dir = Path(sys.executable).resolve().parent
        pyw = py_dir / "pythonw.exe"
        py_exec = str(pyw) if pyw.is_file() else sys.executable
        flags = (
            getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        )
        subprocess.Popen(
            [
                py_exec,
                "-c",
                "import subprocess, sys, time; time.sleep(3); subprocess.run(sys.argv[1:], check=False, creationflags=0x08000000)",
                py_exec,
                *args,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
            close_fds=True,
        )
        return

    if shutil.which("systemd-run"):
        safe_id = "".join(c for c in cid if c.isalnum())[:12] or "conv"
        unit = f"agy-compact-{safe_id}-{int(time.time())}"
        subprocess.run(
            [
                "systemd-run",
                "--user",
                "--quiet",
                "--no-block",
                "--collect",
                "--on-active=3s",
                "--timer-property=AccuracySec=1s",
                "--property=CollectMode=inactive-or-failed",
                f"--unit={unit}",
                sys.executable,
                *args,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3,
            check=False,
        )
        return

    subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import subprocess, sys, time; time.sleep(3); subprocess.run(sys.argv[1:], check=False)",
            sys.executable,
            *args,
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )


def handle_stop_hook(cfg: CompactConfig, paths: RuntimePaths, stdin_text: str | None = None) -> int:
    """Fast Antigravity Stop hook (always exits 0 and emits valid JSON)."""
    try:
        raw = stdin_text if stdin_text is not None else sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
    except Exception:
        print("{}")
        return 0

    if not isinstance(payload, dict):
        print("{}")
        return 0

    cid = payload.get("conversationId")
    last_input = (payload.get("lastUserInput") or "").strip().lower()
    if (
        not isinstance(cid, str)
        or not cid
        or cfg.immediate_tokens <= 0
        or last_input == "/compact"
        or last_input.startswith("/compact ")
    ):
        print("{}")
        return 0

    tp_raw = payload.get("transcriptPath")
    transcript_path = (
        Path(tp_raw)
        if isinstance(tp_raw, str) and tp_raw
        else paths.app_root / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
    )

    derived_paths = paths
    try:
        parts = transcript_path.resolve().parts
        if "brain" in parts:
            idx = parts.index("brain")
            if idx >= 2:
                app_root = Path(*parts[:idx])
                derived_paths = dataclasses.replace(
                    paths,
                    gemini_dir=app_root.parent,
                    app_data_dir=app_root.name,
                )
    except Exception:
        pass

    if is_ignored(cid, load_ignore_list(derived_paths.ignore_file)):
        print("{}")
        return 0

    tinfo = inspect_transcript(transcript_path)
    if tinfo["usedTokens"] >= cfg.immediate_tokens and not tinfo["alreadyCompacted"]:
        try:
            schedule_delayed_compact(cid, cfg.immediate_tokens, derived_paths)
        except Exception:
            pass

    print("{}")
    return 0


def run_once(
    cfg: CompactConfig,
    paths: RuntimePaths,
    *,
    dry_run: bool = False,
    verbose: bool = False,
    only_conv: str | None = None,
    now_ts: float | None = None,
) -> int:
    if not paths.summary_db.exists():
        if verbose:
            log(f"summary db not found: {paths.summary_db}")
        return 0

    lock_fd = acquire_lock(paths.lock_file)
    if lock_fd is None:
        if verbose:
            log("another instance is already running, exiting")
        return 0

    try:
        current_ts = now_ts if now_ts is not None else time.time()
        state = load_state(paths.state_file)
        compacted_map = state.setdefault("compacted", {})
        ignore_entries = load_ignore_list(paths.ignore_file)

        with contextlib.closing(
            sqlite3.connect(f"{paths.summary_db.resolve().as_uri()}?mode=ro", uri=True, timeout=5.0)
        ) as con:
            candidates = fetch_candidates(
                con,
                paths=paths,
                cfg=cfg,
                now_ts=current_ts,
                only_conv=only_conv,
                verbose=verbose,
                ignore_entries=ignore_entries,
            )

        if not candidates:
            if verbose:
                log("no eligible Antigravity conversations to compact")
            return 0

        for cand in candidates:
            cid = cand["conversationId"]
            skip, skip_reason = should_skip_previous_attempt(
                compacted_map.get(cid),
                cand["stepCount"],
                current_ts,
                cfg.error_retry_cooldown_sec,
            )
            if skip:
                if verbose:
                    log(f"skip {cid[:12]} ({cand['title']!r}): {skip_reason}")
                continue

            if dry_run:
                log(
                    f"[dry-run] would compact {cid} ({cand['title']!r}): "
                    f"{cand['usedTokens']:,} tok, idle {cand['idleSec']/60:.1f}m, steps={cand['stepCount']}"
                )
                continue

            compacted_map[cid] = {
                "stepCount": cand["stepCount"],
                "attemptedAt": int(time.time()),
                "tokensBefore": cand["usedTokens"],
                "status": "started",
            }
            save_state(paths.state_file, state)

            log(
                f"compacting {cid} ({cand['title']!r}): "
                f"{cand['usedTokens']:,} tok, idle {cand['idleSec']/60:.1f}m"
            )
            ok, detail = run_acp_compact(cid, cand["cwd"], paths, cfg.timeout_sec)
            post_info = inspect_transcript(cand["transcriptPath"])
            verified = ok and post_info["alreadyCompacted"]

            compacted_map[cid].update(
                {
                    "status": "ok" if verified else ("warn_no_checkpoint" if ok else "error"),
                    "detail": detail,
                    "finishedAt": int(time.time()),
                }
            )
            save_state(paths.state_file, state)

            if verified:
                log(f"compacted {cid} ({cand['title']!r}): checkpoint created")
            else:
                log(f"compaction issue on {cid} ({cand['title']!r}): ok={ok} detail={detail}")

        return 0
    finally:
        release_lock(lock_fd)


def build_stop_hook_command(python_exe: str, script_path: Path, cfg: CompactConfig) -> str:
    cmd = f'"{python_exe}" "{script_path}" --stop-hook --immediate-tokens {cfg.immediate_tokens}'
    if cfg.app_data_dir:
        cmd += f' --app-data-dir "{cfg.app_data_dir}"'
    return cmd


def merge_hooks_json(
    hooks_path: Path,
    stop_command: str,
    dry_run: bool = False,
    force: bool = False,
) -> dict:
    existing: dict = {}
    if hooks_path.is_file():
        corrupt_reason: str | None = None
        try:
            loaded = json.loads(hooks_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
            else:
                corrupt_reason = f"hooks.json must be a JSON object: {hooks_path}"
        except (OSError, json.JSONDecodeError) as exc:
            corrupt_reason = f"Invalid hooks.json ({hooks_path}): {exc}"

        if corrupt_reason is not None:
            backup_path = hooks_path.with_name(f"{hooks_path.name}.bak")
            if not dry_run:
                shutil.copy2(hooks_path, backup_path)
            if not force:
                action = f"would back up to {backup_path} (dry-run)" if dry_run else f"backed up to {backup_path}"
                raise ValueError(f"{corrupt_reason}; {action}. Re-run with --force to overwrite.")
            existing = {}

    existing[HOOK_KEY] = {
        "Stop": [
            {
                "type": "command",
                "command": stop_command,
                "timeout": 5,
            }
        ]
    }
    if not dry_run:
        hooks_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = hooks_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(existing, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(hooks_path)
    return existing


def remove_hook_from_json(hooks_path: Path, dry_run: bool = False) -> bool:
    if not hooks_path.is_file():
        return False
    data = json.loads(hooks_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or HOOK_KEY not in data:
        return False
    del data[HOOK_KEY]
    if not dry_run:
        tmp = hooks_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(hooks_path)
    return True


def _daemon_command_args(paths: RuntimePaths, cfg: CompactConfig, interval: int = 120) -> list[str]:
    return [
        str(paths.installed_script),
        "--daemon",
        "--interval",
        str(interval),
        "--min-tokens",
        str(cfg.min_tokens),
        "--immediate-tokens",
        str(cfg.immediate_tokens),
        "--app-data-dir",
        paths.app_data_dir,
        "--log-file",
        str(paths.log_file),
    ]


def setup_scheduler(paths: RuntimePaths, cfg: CompactConfig, dry_run: bool = False) -> str:
    """Register OS-native background daemon / timer for the real user environment."""
    if IS_WINDOWS:
        import winreg

        py_dir = Path(sys.executable).resolve().parent
        pyw = py_dir / "pythonw.exe"
        py_exec = str(pyw) if pyw.is_file() else sys.executable
        cmd_line = subprocess.list2cmdline([py_exec, *_daemon_command_args(paths, cfg)])
        if not dry_run:
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, WIN_RUN_REG_PATH) as key:
                winreg.SetValueEx(key, WIN_RUN_VALUE_NAME, 0, winreg.REG_SZ, cmd_line)
            ps_cmd = (
                "Invoke-CimMethod -ClassName Win32_Process -MethodName Create "
                f"-Arguments @{{ CommandLine = '{cmd_line.replace(chr(39), chr(39)*2)}' }} | Out-Null"
            )
            subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_cmd],
                capture_output=True,
                check=False,
            )
        return f"windows-run-key + daemon ({py_exec})"

    if IS_MACOS:
        plist_path = paths.home / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"
        import plistlib

        plist_data = {
            "Label": LAUNCHD_LABEL,
            "ProgramArguments": [
                sys.executable,
                str(paths.installed_script),
                "--verbose",
                "--min-tokens",
                str(cfg.min_tokens),
                "--immediate-tokens",
                str(cfg.immediate_tokens),
                "--app-data-dir",
                paths.app_data_dir,
                "--log-file",
                str(paths.log_file),
            ],
            "StartInterval": 120,
            "RunAtLoad": True,
            "StandardOutPath": str(paths.log_file),
            "StandardErrorPath": str(paths.log_file),
        }
        if not dry_run:
            plist_path.parent.mkdir(parents=True, exist_ok=True)
            plist_path.write_bytes(plistlib.dumps(plist_data))
            subprocess.run(["launchctl", "unload", str(plist_path)], capture_output=True, check=False)
            subprocess.run(["launchctl", "load", "-w", str(plist_path)], capture_output=True, check=False)
        return f"launchd ({plist_path})"

    if IS_LINUX and shutil.which("systemctl"):
        unit_dir = paths.home / ".config" / "systemd" / "user"
        service_path = unit_dir / SYSTEMD_SERVICE_NAME
        timer_path = unit_dir / SYSTEMD_TIMER_NAME
        exec_args = " ".join(
            [
                sys.executable,
                str(paths.installed_script),
                "--verbose",
                "--min-tokens",
                str(cfg.min_tokens),
                "--immediate-tokens",
                str(cfg.immediate_tokens),
                "--app-data-dir",
                paths.app_data_dir,
            ]
        )
        service_body = (
            "[Unit]\n"
            "Description=Auto compaction for standalone Antigravity conversations\n\n"
            "[Service]\n"
            "Type=oneshot\n"
            f"ExecStart={exec_args}\n"
        )
        timer_body = (
            "[Unit]\n"
            "Description=Run Antigravity auto-compaction every 2 minutes\n\n"
            "[Timer]\n"
            "OnBootSec=3min\n"
            "OnUnitActiveSec=2min\n"
            "AccuracySec=15s\n\n"
            "[Install]\n"
            "WantedBy=timers.target\n"
        )
        if not dry_run:
            unit_dir.mkdir(parents=True, exist_ok=True)
            service_path.write_text(service_body, encoding="utf-8")
            timer_path.write_text(timer_body, encoding="utf-8")
            subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True, check=False)
            subprocess.run(
                ["systemctl", "--user", "enable", "--now", SYSTEMD_TIMER_NAME],
                capture_output=True,
                check=False,
            )
        return f"systemd-user ({timer_path})"

    return "skipped (no supported OS scheduler)"


def teardown_scheduler(paths: RuntimePaths, dry_run: bool = False) -> str:
    if IS_WINDOWS:
        import winreg

        if not dry_run:
            try:
                with winreg.OpenKey(
                    winreg.HKEY_CURRENT_USER, WIN_RUN_REG_PATH, 0, winreg.KEY_SET_VALUE
                ) as key:
                    winreg.DeleteValue(key, WIN_RUN_VALUE_NAME)
            except FileNotFoundError:
                pass
            except OSError:
                pass
        return "removed windows Run key"

    if IS_MACOS:
        plist_path = paths.home / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"
        if not dry_run and plist_path.exists():
            subprocess.run(["launchctl", "unload", str(plist_path)], capture_output=True, check=False)
            plist_path.unlink(missing_ok=True)
        return "removed launchd plist"

    if IS_LINUX:
        unit_dir = paths.home / ".config" / "systemd" / "user"
        service_path = unit_dir / SYSTEMD_SERVICE_NAME
        timer_path = unit_dir / SYSTEMD_TIMER_NAME
        if not dry_run:
            if shutil.which("systemctl"):
                subprocess.run(
                    ["systemctl", "--user", "disable", "--now", SYSTEMD_TIMER_NAME],
                    capture_output=True,
                    check=False,
                )
            timer_path.unlink(missing_ok=True)
            service_path.unlink(missing_ok=True)
        return "removed systemd user timer"

    return "skipped"


def cmd_install(args: argparse.Namespace, cfg: CompactConfig, paths: RuntimePaths) -> int:
    source_script = Path(__file__).resolve()
    is_sandboxed = args.home is not None
    dry_run = args.dry_run
    stop_cmd = build_stop_hook_command(sys.executable, paths.installed_script, cfg)

    # Validate (and back up if corrupt) hooks.json BEFORE copying installed_script
    if not args.no_hooks:
        try:
            merge_hooks_json(paths.hooks_json, stop_cmd, dry_run=True, force=args.force)
        except (ValueError, OSError) as exc:
            if not dry_run:
                try:
                    merge_hooks_json(paths.hooks_json, stop_cmd, dry_run=False, force=args.force)
                except (ValueError, OSError) as real_exc:
                    print(f"[install ERROR] {real_exc}", file=sys.stderr)
                    return 1
            else:
                print(f"[install ERROR] {exc}", file=sys.stderr)
                return 1

    if not dry_run:
        paths.local_bin_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source_script, paths.installed_script)
        if not IS_WINDOWS:
            paths.installed_script.chmod(0o755)
    print(f"[install] script -> {paths.installed_script}" + (" (dry-run)" if dry_run else ""))

    if not args.no_hooks:
        if not dry_run:
            try:
                merge_hooks_json(paths.hooks_json, stop_cmd, dry_run=False, force=args.force)
            except (ValueError, OSError) as exc:
                print(f"[install ERROR] {exc}", file=sys.stderr)
                return 1
        print(f"[install] Stop hook '{HOOK_KEY}' -> {paths.hooks_json}" + (" (dry-run)" if dry_run else ""))

    if args.no_scheduler or is_sandboxed:
        reason = "--no-scheduler" if args.no_scheduler else "sandbox --home override"
        print(f"[install] scheduler skipped ({reason})")
    else:
        sched_msg = setup_scheduler(paths, cfg, dry_run=dry_run)
        print(f"[install] scheduler -> {sched_msg}")

    return 0


def cmd_uninstall(args: argparse.Namespace, paths: RuntimePaths) -> int:
    is_sandboxed = args.home is not None
    dry_run = args.dry_run

    if paths.installed_script.exists():
        if not dry_run:
            paths.installed_script.unlink()
        print(f"[uninstall] removed {paths.installed_script}" + (" (dry-run)" if dry_run else ""))
    else:
        print(f"[uninstall] script not present: {paths.installed_script}")

    if remove_hook_from_json(paths.hooks_json, dry_run=dry_run):
        print(f"[uninstall] removed '{HOOK_KEY}' from {paths.hooks_json}" + (" (dry-run)" if dry_run else ""))

    if args.no_scheduler or is_sandboxed:
        print("[uninstall] scheduler teardown skipped")
    else:
        sched_msg = teardown_scheduler(paths, dry_run=dry_run)
        print(f"[uninstall] scheduler -> {sched_msg}")

    return 0


def collect_doctor_report(cfg: CompactConfig, paths: RuntimePaths) -> dict:
    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    py_ok = sys.version_info >= (3, 10) and not is_windows_store_stub(sys.executable)
    agy_bin = resolve_agy_bin(paths.home)
    db_exists = paths.summary_db.is_file()
    script_installed = paths.installed_script.is_file()

    hooks_valid = False
    hook_registered = False
    hooks_error = None
    if paths.hooks_json.is_file():
        try:
            hooks_data = json.loads(paths.hooks_json.read_text(encoding="utf-8"))
            hooks_valid = isinstance(hooks_data, dict)
            hook_registered = hooks_valid and HOOK_KEY in hooks_data
        except Exception as exc:
            hooks_error = str(exc)

    state = load_state(paths.state_file)
    compacted_raw = state.get("compacted")
    compacted = compacted_raw if isinstance(compacted_raw, dict) else {}
    recent_errors = [
        {"conversationId": cid, **entry}
        for cid, entry in compacted.items()
        if isinstance(entry, dict) and entry.get("status") == "error"
    ]

    checks = {
        "python": {"ok": py_ok, "executable": sys.executable, "version": py_ver},
        "agyCli": {"ok": agy_bin is not None, "path": agy_bin},
        "summaryDb": {"ok": db_exists, "path": str(paths.summary_db), "appDataDir": paths.app_data_dir},
        "installedScript": {"ok": script_installed, "path": str(paths.installed_script)},
        "hooksJson": {
            "ok": hooks_valid and hook_registered,
            "exists": paths.hooks_json.is_file(),
            "valid": hooks_valid,
            "registered": hook_registered,
            "error": hooks_error,
            "path": str(paths.hooks_json),
        },
        "recentErrors": recent_errors,
    }
    healthy = py_ok and script_installed and hook_registered
    return {
        "healthy": healthy,
        "config": dataclasses.asdict(cfg),
        "home": str(paths.home),
        "checks": checks,
    }


def cmd_doctor(args: argparse.Namespace, cfg: CompactConfig, paths: RuntimePaths) -> int:
    report = collect_doctor_report(cfg, paths)
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=True))
    else:
        c = report["checks"]
        print(f"Python:           {'OK' if c['python']['ok'] else 'FAIL'} ({c['python']['version']} @ {c['python']['executable']})")
        print(f"agy CLI:          {'OK' if c['agyCli']['ok'] else 'MISSING'} ({c['agyCli']['path'] or 'not found'})")
        print(f"App data dir:     {c['summaryDb']['appDataDir']} (db={'found' if c['summaryDb']['ok'] else 'missing'})")
        print(f"Installed script: {'OK' if c['installedScript']['ok'] else 'MISSING'} ({c['installedScript']['path']})")
        print(f"Stop hook:        {'OK' if c['hooksJson']['ok'] else 'MISSING/INVALID'} ({c['hooksJson']['path']})")
        print(f"Recent errors:    {len(c['recentErrors'])}")
    return 0


def _format_conversations_table(items: list[dict]) -> str:
    if not items:
        return "No top-level conversations found."
    headers = ("CONVERSATION_ID", "TOKENS", "IDLE_MIN", "STATUS", "REASON")
    rows = [
        (
            str(it["conversationId"]),
            f"{it['usedTokens']:,}",
            f"{it['idleMin']:.1f}",
            str(it["status"]),
            str(it["reason"]),
        )
        for it in items
    ]
    widths = [max(len(headers[i]), *(len(r[i]) for r in rows)) for i in range(len(headers))]
    fmt = "  ".join(f"{{:<{w}}}" for w in widths)
    lines = [fmt.format(*headers), fmt.format(*("-" * w for w in widths))]
    lines.extend(fmt.format(*r) for r in rows)
    return "\n".join(lines)


def cmd_list(args: argparse.Namespace, cfg: CompactConfig, paths: RuntimePaths) -> int:
    items = list_conversations(paths, cfg)
    if args.json:
        print(json.dumps(items, indent=2, ensure_ascii=True))
    else:
        print(_format_conversations_table(items))
    return 0


def _add_common_args(parser: argparse.ArgumentParser, defaults: CompactConfig) -> None:
    parser.add_argument("--home", type=Path, default=None, help="Override user home directory")
    parser.add_argument("--gemini-dir", type=Path, default=None, help="Override .gemini directory")
    parser.add_argument("--app-data-dir", default=defaults.app_data_dir, help="Store dir under .gemini")
    parser.add_argument("--min-tokens", type=int, default=defaults.min_tokens)
    parser.add_argument("--immediate-tokens", type=int, default=defaults.immediate_tokens)
    parser.add_argument("--min-idle", type=int, default=defaults.min_idle_sec)
    parser.add_argument("--max-idle", type=int, default=defaults.max_idle_sec)


def _config_from_args(args: argparse.Namespace, base: CompactConfig) -> CompactConfig:
    return dataclasses.replace(
        base,
        min_tokens=args.min_tokens,
        immediate_tokens=args.immediate_tokens,
        min_idle_sec=args.min_idle,
        max_idle_sec=args.max_idle,
        app_data_dir=args.app_data_dir,
    )


def main(argv: list[str] | None = None) -> int:
    global _LOG_FILE

    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    base_cfg = CompactConfig.from_env()
    raw_argv = list(sys.argv[1:] if argv is None else argv)

    subcommands = {"run", "install", "uninstall", "status", "doctor", "list"}
    if raw_argv and raw_argv[0] in subcommands:
        parser = argparse.ArgumentParser(prog="agy-auto-compact")
        sub = parser.add_subparsers(dest="subcommand", required=True)

        p_run = sub.add_parser("run", help="Run compaction check or daemon")
        _add_common_args(p_run, base_cfg)
        p_run.add_argument("--dry-run", action="store_true")
        p_run.add_argument("--verbose", "-v", action="store_true")
        p_run.add_argument("--conversation")
        p_run.add_argument("--stop-hook", action="store_true")
        p_run.add_argument("--daemon", action="store_true")
        p_run.add_argument("--interval", type=int, default=120)
        p_run.add_argument("--log-file", type=Path)

        p_inst = sub.add_parser("install", help="Install script, Stop hook, and scheduler")
        _add_common_args(p_inst, base_cfg)
        p_inst.add_argument("--dry-run", action="store_true")
        p_inst.add_argument("--no-hooks", action="store_true")
        p_inst.add_argument("--no-scheduler", action="store_true")
        p_inst.add_argument("--force", action="store_true", help="Overwrite corrupt hooks.json after backup")

        p_un = sub.add_parser("uninstall", help="Uninstall script, Stop hook, and scheduler")
        _add_common_args(p_un, base_cfg)
        p_un.add_argument("--dry-run", action="store_true")
        p_un.add_argument("--no-scheduler", action="store_true")

        for name in ("status", "doctor"):
            p_doc = sub.add_parser(name, help="Check installation and environment health")
            _add_common_args(p_doc, base_cfg)
            p_doc.add_argument("--json", action="store_true")

        p_list = sub.add_parser("list", help="List top-level conversations and compaction status")
        _add_common_args(p_list, base_cfg)
        p_list.add_argument("--json", action="store_true")

        args = parser.parse_args(raw_argv)
    else:
        parser = argparse.ArgumentParser(description="Standalone auto-compaction for Antigravity")
        _add_common_args(parser, base_cfg)
        parser.add_argument("--dry-run", action="store_true")
        parser.add_argument("--verbose", "-v", action="store_true")
        parser.add_argument("--conversation")
        parser.add_argument("--stop-hook", action="store_true")
        parser.add_argument("--daemon", action="store_true")
        parser.add_argument("--interval", type=int, default=120)
        parser.add_argument("--log-file", type=Path)
        args = parser.parse_args(raw_argv)
        args.subcommand = "run"

    cfg = _config_from_args(args, base_cfg)
    paths = resolve_paths(args.home, args.gemini_dir, cfg.app_data_dir)
    cfg = dataclasses.replace(cfg, app_data_dir=paths.app_data_dir)

    if args.subcommand == "install":
        return cmd_install(args, cfg, paths)
    if args.subcommand == "uninstall":
        return cmd_uninstall(args, paths)
    if args.subcommand in ("status", "doctor"):
        return cmd_doctor(args, cfg, paths)
    if args.subcommand == "list":
        return cmd_list(args, cfg, paths)

    if getattr(args, "log_file", None):
        _LOG_FILE = args.log_file.expanduser()

    if args.stop_hook:
        return handle_stop_hook(cfg, paths)

    if args.daemon:
        daemon_lock = acquire_lock(paths.daemon_lock_file)
        if daemon_lock is None:
            if args.verbose:
                log("daemon already running, exiting")
            return 0
        interval = max(30, args.interval)
        log(
            f"daemon started (interval={interval}s, min_tokens={cfg.min_tokens}, "
            f"immediate_tokens={cfg.immediate_tokens}, app_data_dir={paths.app_data_dir})"
        )
        try:
            while True:
                try:
                    run_once(cfg, paths, dry_run=args.dry_run, verbose=args.verbose)
                except Exception as exc:
                    log(f"daemon cycle error: {exc}")
                time.sleep(interval)
        finally:
            release_lock(daemon_lock)

    return run_once(
        cfg,
        paths,
        dry_run=args.dry_run,
        verbose=args.verbose,
        only_conv=args.conversation,
    )


if __name__ == "__main__":
    raise SystemExit(main())
