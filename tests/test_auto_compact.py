import contextlib
import datetime
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

REPO = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
import agy_auto_compact as aac  # noqa: E402


def _init_db(db_path: pathlib.Path, rows: list[tuple]) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(db_path)) as con:
        con.execute(
            """
            CREATE TABLE conversation_summaries (
                conversation_id TEXT PRIMARY KEY,
                title TEXT,
                step_count INTEGER,
                last_modified_time TEXT,
                workspace_uris TEXT,
                status TEXT,
                parent_conversation_id TEXT,
                nesting_depth INTEGER,
                not_fully_idle INTEGER,
                killed INTEGER
            )
            """
        )
        con.executemany(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        con.commit()


def _write_transcript(app_root: pathlib.Path, cid: str, lines: list[str]) -> pathlib.Path:
    tp = app_root / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
    tp.parent.mkdir(parents=True, exist_ok=True)
    tp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return tp


class TestConfigAndTranscript(unittest.TestCase):
    def test_config_defaults_and_env_override(self):
        default_cfg = aac.CompactConfig()
        self.assertEqual(default_cfg.min_tokens, 150_000)
        self.assertEqual(default_cfg.immediate_tokens, 250_000)
        self.assertEqual(default_cfg.min_idle_sec, 900)
        self.assertEqual(default_cfg.max_idle_sec, 3600)

        old = os.environ.get("AGY_COMPACT_IMMEDIATE_TOKENS")
        try:
            os.environ["AGY_COMPACT_IMMEDIATE_TOKENS"] = "220000"
            env_cfg = aac.CompactConfig.from_env()
            self.assertEqual(env_cfg.immediate_tokens, 220_000)
        finally:
            if old is None:
                os.environ.pop("AGY_COMPACT_IMMEDIATE_TOKENS", None)
            else:
                os.environ["AGY_COMPACT_IMMEDIATE_TOKENS"] = old

    def test_inspect_transcript_tokens_checkpoint_and_malformed(self):
        with tempfile.TemporaryDirectory() as tmp:
            app_root = pathlib.Path(tmp) / ".gemini" / "antigravity"
            self.assertEqual(
                aac.inspect_transcript(app_root / "missing.jsonl"),
                {"usedTokens": 0, "alreadyCompacted": False, "lastStepIndex": -1},
            )

            tp_ok = _write_transcript(
                app_root,
                "c1",
                [
                    "{bad-json",
                    "12345",
                    json.dumps({"step_index": 1, "type": "USER_INPUT", "content": "<USER_REQUEST>hi</USER_REQUEST>"}),
                    json.dumps({"step_index": 2, "type": "PLANNER_RESPONSE", "input_tokens": 1200, "cache_read_tokens": 180000}),
                ],
            )
            info = aac.inspect_transcript(tp_ok)
            self.assertEqual(info["usedTokens"], 181_200)
            self.assertFalse(info["alreadyCompacted"])
            self.assertEqual(info["lastStepIndex"], 2)

            tp_ckpt = _write_transcript(
                app_root,
                "c2",
                [
                    json.dumps({"step_index": 5, "type": "PLANNER_RESPONSE", "input_tokens": 1000, "cache_read_tokens": 200000}),
                    json.dumps({"step_index": 6, "type": "CHECKPOINT"}),
                ],
            )
            self.assertTrue(aac.inspect_transcript(tp_ckpt)["alreadyCompacted"])

            tp_cmd = _write_transcript(
                app_root,
                "c3",
                [
                    json.dumps({"step_index": 7, "type": "PLANNER_RESPONSE", "input_tokens": 1000, "cache_read_tokens": 200000}),
                    json.dumps({"step_index": 8, "type": "USER_INPUT", "content": "<USER_REQUEST>\n/compact\n</USER_REQUEST>"}),
                ],
            )
            self.assertTrue(aac.inspect_transcript(tp_cmd)["alreadyCompacted"])

    def test_inspect_transcript_adaptive_tail_and_2mb_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            app_root = pathlib.Path(tmp) / ".gemini" / "antigravity"
            planner = json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "input_tokens": 5000, "cache_read_tokens": 220000})

            big_tool = json.dumps({"step_index": 2, "type": "GENERIC", "content": "X" * 350_000})
            tp_mid = _write_transcript(app_root, "c-mid", [planner, big_tool])
            self.assertEqual(aac.inspect_transcript(tp_mid)["usedTokens"], 225_000)

            huge_tool = json.dumps({"step_index": 2, "type": "GENERIC", "content": "Y" * 2_400_000})
            tp_huge = _write_transcript(app_root, "c-huge", [planner, huge_tool])
            self.assertEqual(aac.inspect_transcript(tp_huge)["usedTokens"], 0)


class TestCandidatesListAndIgnore(unittest.TestCase):
    def test_fetch_candidates_filtering_and_ignore(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            paths = aac.resolve_paths(home_override=home, app_data_override="antigravity")
            now = time.time()

            def iso(delta_sec: float) -> str:
                dt = datetime.datetime.fromtimestamp(now - delta_sec, tz=datetime.timezone.utc)
                return dt.strftime("%Y-%m-%dT%H:%M:%SZ")

            rows = [
                ("c-idle-ok-long-id", "Idle OK", 10, iso(1200), "[]", "CASCADE_RUN_STATUS_IDLE", "", 0, 0, 0),
                ("c-imm-ok-long-id", "Immediate OK", 12, iso(60), "[]", "CASCADE_RUN_STATUS_IDLE", "", 0, 0, 0),
                ("c-ignored-prefix", "Ignored", 13, iso(1200), "[]", "CASCADE_RUN_STATUS_IDLE", "", 0, 0, 0),
                ("c-too-fresh", "Too Fresh", 8, iso(120), "[]", "CASCADE_RUN_STATUS_IDLE", "", 0, 0, 0),
                ("c-running", "Running", 14, iso(1200), "[]", "CASCADE_RUN_STATUS_RUNNING", "", 0, 1, 0),
                ("c-archived", "Archived", 15, iso(1200), "[]", "CASCADE_RUN_STATUS_IDLE", "", 0, 0, 0),
                ("c-old", "Too Old", 16, iso(7200), "[]", "CASCADE_RUN_STATUS_IDLE", "", 0, 0, 0),
                ("c-sub", "Subagent", 17, iso(1200), "[]", "CASCADE_RUN_STATUS_IDLE", "c-idle-ok-long-id", 1, 0, 0),
            ]
            _init_db(paths.summary_db, rows)

            for cid, tok in [
                ("c-idle-ok-long-id", 160_000),
                ("c-imm-ok-long-id", 260_000),
                ("c-ignored-prefix", 280_000),
                ("c-too-fresh", 160_000),
                ("c-running", 260_000),
                ("c-archived", 260_000),
                ("c-old", 260_000),
                ("c-sub", 260_000),
            ]:
                _write_transcript(
                    paths.app_root,
                    cid,
                    [json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "input_tokens": 0, "cache_read_tokens": tok})],
                )

            ann = paths.app_root / "annotations" / "c-archived.pbtxt"
            ann.parent.mkdir(parents=True, exist_ok=True)
            ann.write_text("archived: true\n", encoding="utf-8")

            paths.ignore_file.parent.mkdir(parents=True, exist_ok=True)
            # UTF-8 BOM + prefix entry
            paths.ignore_file.write_bytes(b"\xef\xbb\xbf" + json.dumps(["c-ignored"]).encode("utf-8"))

            cfg = aac.CompactConfig(app_data_dir="antigravity")
            with contextlib.closing(sqlite3.connect(paths.summary_db)) as con:
                cands = aac.fetch_candidates(con, paths, cfg, now, None, False)

            self.assertEqual({c["conversationId"] for c in cands}, {"c-idle-ok-long-id", "c-imm-ok-long-id"})

            # list --json and plain output (full ID preserved)
            r_json = subprocess.run(
                [sys.executable, str(REPO / "agy_auto_compact.py"), "list", "--home", tmp, "--json"],
                check=True,
                capture_output=True,
                text=True,
            )
            listed = json.loads(r_json.stdout)
            by_id = {row["conversationId"]: row for row in listed}
            self.assertIn("c-idle-ok-long-id", by_id)
            self.assertEqual(by_id["c-ignored-prefix"]["reason"], "ignored")
            self.assertNotIn("c-sub", by_id)

            r_plain = subprocess.run(
                [sys.executable, str(REPO / "agy_auto_compact.py"), "list", "--home", tmp],
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertIn("c-idle-ok-long-id", r_plain.stdout)

    def test_list_missing_empty_db_and_corrupt_ignore_fail_open(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            paths = aac.resolve_paths(home_override=home, app_data_override="antigravity")

            # Missing DB
            r_missing = subprocess.run(
                [sys.executable, str(REPO / "agy_auto_compact.py"), "list", "--home", tmp, "--json"],
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertEqual(json.loads(r_missing.stdout), [])

            # Empty DB + corrupt ignore.json + directory ignore.json
            _init_db(paths.summary_db, [])
            paths.ignore_file.parent.mkdir(parents=True, exist_ok=True)
            paths.ignore_file.write_text("{corrupt", encoding="utf-8")
            self.assertEqual(aac.load_ignore_list(paths.ignore_file), [])

            r_empty = subprocess.run(
                [sys.executable, str(REPO / "agy_auto_compact.py"), "list", "--home", tmp],
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertIn("No top-level conversations found.", r_empty.stdout)

    def test_error_retry_cooldown(self):
        now = 1_000_000.0
        prev_err = {"stepCount": 42, "status": "error", "attemptedAt": now - 600}
        skip, _ = aac.should_skip_previous_attempt(prev_err, 42, now, error_cooldown_sec=1800)
        self.assertTrue(skip)

        prev_err_expired = {"stepCount": 42, "status": "error", "attemptedAt": now - 1900}
        skip2, _ = aac.should_skip_previous_attempt(prev_err_expired, 42, now, error_cooldown_sec=1800)
        self.assertFalse(skip2)

        prev_ok = {"stepCount": 42, "status": "ok", "attemptedAt": now - 9999}
        skip3, _ = aac.should_skip_previous_attempt(prev_ok, 42, now, error_cooldown_sec=1800)
        self.assertTrue(skip3)


class TestHooksLockAndCli(unittest.TestCase):
    def test_stop_hook_fail_open_and_ignore(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            paths = aac.resolve_paths(home_override=home)
            cfg = aac.CompactConfig()
            for raw in ["not-json", "[]", json.dumps({"conversationId": "abc", "lastUserInput": "/compact"})]:
                r = subprocess.run(
                    [sys.executable, str(REPO / "agy_auto_compact.py"), "--home", tmp, "--stop-hook"],
                    input=raw,
                    text=True,
                    capture_output=True,
                    check=True,
                )
                self.assertEqual(json.loads(r.stdout), {})

            self.assertEqual(aac.handle_stop_hook(cfg, paths, stdin_text="{bad"), 0)

            # Ignored conversation skips scheduling even if transcript tokens exceed threshold
            _write_transcript(
                paths.app_root,
                "c-stop-ignored",
                [json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "input_tokens": 0, "cache_read_tokens": 300_000})],
            )
            paths.ignore_file.parent.mkdir(parents=True, exist_ok=True)
            paths.ignore_file.write_text(json.dumps(["c-stop-ignored"]), encoding="utf-8")
            self.assertEqual(
                aac.handle_stop_hook(
                    cfg,
                    paths,
                    stdin_text=json.dumps({"conversationId": "c-stop-ignored", "lastUserInput": "hi"}),
                ),
                0,
            )

    def test_lock_contention_and_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = pathlib.Path(tmp) / "lock"
            fd1 = aac.acquire_lock(lock_path)
            self.assertIsNotNone(fd1)
            fd2 = aac.acquire_lock(lock_path)
            self.assertIsNone(fd2)
            aac.release_lock(fd1)
            fd3 = aac.acquire_lock(lock_path)
            self.assertIsNotNone(fd3)
            aac.release_lock(fd3)

    def test_install_corrupt_hooks_backup_dry_run_and_force(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            hooks_file = home / ".gemini" / "config" / "hooks.json"
            hooks_file.parent.mkdir(parents=True, exist_ok=True)
            bad_raw = "{corrupt json"
            hooks_file.write_text(bad_raw, encoding="utf-8")
            bak_file = hooks_file.with_name("hooks.json.bak")

            # dry-run must fail cleanly WITHOUT creating .bak or installing script
            r_dry = subprocess.run(
                [sys.executable, str(REPO / "agy_auto_compact.py"), "install", "--home", tmp, "--no-scheduler", "--dry-run"],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(r_dry.returncode, 0)
            self.assertFalse(bak_file.exists())
            self.assertFalse((home / ".local" / "bin" / "agy-auto-compact.py").exists())

            # real run without --force backs up and exits non-zero BEFORE copying script
            r_fail = subprocess.run(
                [sys.executable, str(REPO / "agy_auto_compact.py"), "install", "--home", tmp, "--no-scheduler"],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(r_fail.returncode, 0)
            self.assertTrue(bak_file.is_file())
            self.assertEqual(bak_file.read_text(encoding="utf-8"), bad_raw)
            self.assertFalse((home / ".local" / "bin" / "agy-auto-compact.py").exists())

            # --force succeeds and registers hook
            r_force = subprocess.run(
                [sys.executable, str(REPO / "agy_auto_compact.py"), "install", "--home", tmp, "--no-scheduler", "--force"],
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertEqual(r_force.returncode, 0)
            parsed = json.loads(hooks_file.read_text(encoding="utf-8"))
            self.assertIn(aac.HOOK_KEY, parsed)

    def test_install_doctor_resilient_and_uninstall_isolated(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp)
            hooks_file = home / ".gemini" / "config" / "hooks.json"
            hooks_file.parent.mkdir(parents=True, exist_ok=True)
            hooks_file.write_text(json.dumps({"agy-superpowers": {"SessionStart": []}}), encoding="utf-8")

            # Corrupt state.json with non-dict compacted must not crash doctor
            state_file = home / ".local" / "state" / "agy-idle-compact" / "state.json"
            state_file.parent.mkdir(parents=True, exist_ok=True)
            state_file.write_text(json.dumps({"version": 1, "compacted": None}), encoding="utf-8")

            subprocess.run(
                [sys.executable, str(REPO / "agy_auto_compact.py"), "install", "--home", tmp, "--no-scheduler"],
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertTrue((home / ".local" / "bin" / "agy-auto-compact.py").is_file())

            hooks_after = json.loads(hooks_file.read_text(encoding="utf-8"))
            self.assertIn("agy-superpowers", hooks_after)
            self.assertIn(aac.HOOK_KEY, hooks_after)

            env = os.environ.copy()
            env["PATH"] = ""
            env["AGY_BIN"] = ""
            env["LOCALAPPDATA"] = ""
            doc = subprocess.run(
                [sys.executable, str(REPO / "agy_auto_compact.py"), "doctor", "--home", tmp, "--json"],
                env=env,
                check=True,
                capture_output=True,
                text=True,
            )
            report = json.loads(doc.stdout)
            self.assertFalse(report["checks"]["agyCli"]["ok"])
            self.assertFalse(report["checks"]["summaryDb"]["ok"])
            self.assertTrue(report["checks"]["installedScript"]["ok"])
            self.assertTrue(report["checks"]["hooksJson"]["ok"])

            subprocess.run(
                [sys.executable, str(REPO / "agy_auto_compact.py"), "uninstall", "--home", tmp, "--no-scheduler"],
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertFalse((home / ".local" / "bin" / "agy-auto-compact.py").exists())
            hooks_clean = json.loads(hooks_file.read_text(encoding="utf-8"))
            self.assertIn("agy-superpowers", hooks_clean)
            self.assertNotIn(aac.HOOK_KEY, hooks_clean)


if __name__ == "__main__":
    unittest.main()
