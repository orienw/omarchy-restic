from __future__ import annotations

import json
import os
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch


PROJECT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_DIR / "scripts"))

import restic_browse  # noqa: E402

SNAPSHOT = "a" * 64
FAKE_RESTIC = """#!/usr/bin/env python3
import json, os, re, sys, time
from pathlib import Path

args = sys.argv[1:]
Path(os.environ["FAKE_RESTIC_LOG"]).write_text(json.dumps(args))
mode = os.environ.get("FAKE_RESTIC_MODE", "ok")
if mode == "password":
    print(json.dumps({"message_type": "exit_error", "code": 12, "message": "Fatal: wrong password"}))
    sys.exit(12)
if mode == "partial":
    partial = Path(args[args.index("--target") + 1])
    partial.mkdir(parents=True, exist_ok=True)
    (partial / "big.iso").write_text("half")
progress = json.dumps({"message_type": "status", "percent_done": 0.5})
if mode in ("slow", "partial", "wrapper", "wrapper-cleanup"):
    import signal, subprocess
    marker = os.environ.get("FAKE_RESTIC_TERM_MARKER")
    def stop(signum, frame):
        if marker:
            Path(marker).write_text("terminated")
        sys.exit(143)
    signal.signal(signal.SIGTERM, stop)
    if mode == "wrapper":
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        Path(os.environ["FAKE_RESTIC_CHILD"]).write_text(str(child.pid))
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        print(progress, flush=True)
        child.wait()
    elif mode == "wrapper-cleanup":
        # The wrapper exits at once; its child needs a second to clean up.
        cleanup = "; ".join([
            "import signal, sys, time",
            "from pathlib import Path",
            "signal.signal(signal.SIGTERM, lambda *_: (time.sleep(1), Path(sys.argv[1]).write_text('clean'), sys.exit(0)))",
            "print(sys.argv[2], flush=True)",
            "time.sleep(60)",
        ])
        subprocess.Popen([sys.executable, "-c", cleanup, os.environ["FAKE_RESTIC_CLEANED"], progress])
    else:
        print(progress, flush=True)
    time.sleep(30)
print(progress, flush=True)
target = Path(args[args.index("--target") + 1])
name = re.sub(r"\\\\(.)", r"\\1", args[args.index("--include") + 1].lstrip("/"))
if mode != "empty":
    target.mkdir(parents=True, exist_ok=True)
    (target / name).write_text("restored")
print(json.dumps({"message_type": "summary", "files_restored": 1, "bytes_restored": 8}))
"""


class ListRunner:
    def __init__(self, stdout: str, returncode: int = 0, stderr: str = ""):
        self.result = subprocess.CompletedProcess([], returncode, stdout, stderr)
        self.calls: list[list[str]] = []

    def run(self, command, *, timeout, env=None):
        self.calls.append(command)
        return self.result


def alive(pid: int) -> bool:
    try:
        state = Path(f"/proc/{pid}/stat").read_text().split(") ", 1)[1].split()[0]
    except (FileNotFoundError, ProcessLookupError):
        return False
    return state != "Z"


def node(path: str, kind: str = "file", size: int | None = 1) -> str:
    return json.dumps({
        "struct_type": "node", "name": Path(path).name, "type": kind, "path": path, "size": size,
    })


class ResticBrowseTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.restic = self.root / "restic"
        self.restic.write_text(FAKE_RESTIC, encoding="utf-8")
        self.restic.chmod(0o755)
        self.log = self.root / "restic-args.json"
        self.folder = self.root / "Restored" / "Home 2026-08-17 0330"
        self.folder.mkdir(parents=True)
        self.events: list[dict] = []
        os.environ["FAKE_RESTIC_LOG"] = str(self.log)
        os.environ.pop("FAKE_RESTIC_MODE", None)

    def tearDown(self):
        os.environ.pop("FAKE_RESTIC_LOG", None)
        os.environ.pop("FAKE_RESTIC_MODE", None)
        self.temporary.cleanup()

    def restore(self, path: str) -> dict:
        restic_browse.restore([str(self.restic), "--json"], SNAPSHOT, path, self.folder, self.events.append)
        return self.events[-1]

    def restic_args(self) -> list[str]:
        return json.loads(self.log.read_text(encoding="utf-8"))

    def test_first_helper_run_leaves_plugin_files_unchanged(self):
        scripts = self.root / "plugin" / "scripts"
        scripts.mkdir(parents=True)
        original = {}
        for name in ("restic_browse.py", "restic_status.py"):
            shutil.copy2(PROJECT_DIR / "scripts" / name, scripts / name)
            original[name] = (scripts / name).read_bytes()

        result = subprocess.run(
            [sys.executable, "-E", str(scripts / "restic_browse.py"), "--help"],
            capture_output=True, text=True, timeout=10,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(sorted(path.name for path in scripts.iterdir()), sorted(original))
        for name, contents in original.items():
            self.assertEqual((scripts / name).read_bytes(), contents)

    def test_file_restore_includes_only_the_escaped_file_from_its_parent(self):
        event = self.restore("/home/test/x*y [1]?.txt")

        args = self.restic_args()
        self.assertIn(f"{SNAPSHOT}:/home/test", args)
        self.assertEqual(args[args.index("--include") + 1], r"/x\*y \[1\]\?.txt")
        self.assertEqual(args[args.index("--target") + 1], str(self.folder))
        self.assertEqual(event["type"], "done")
        self.assertEqual(event["path"], str(self.folder / "x*y [1]?.txt"))
        self.assertIn({"type": "progress", "percent": 0.5}, self.events)

    def test_directory_restore_includes_the_folder_from_its_parent(self):
        event = self.restore("/home/test/Documents")

        args = self.restic_args()
        self.assertIn(f"{SNAPSHOT}:/home/test", args)
        self.assertEqual(args[args.index("--include") + 1], "/Documents")
        self.assertEqual(args[args.index("--target") + 1], str(self.folder))
        self.assertEqual(event["path"], str(self.folder / "Documents"))

    def test_failed_restore_reports_the_error_and_removes_the_empty_folder(self):
        os.environ["FAKE_RESTIC_MODE"] = "password"
        event = self.restore("/home/test/notes.md")

        self.assertEqual(event, {"type": "error", "error": "Wrong repository password", "folder": ""})
        self.assertFalse(self.folder.exists())

    def test_restore_that_writes_nothing_is_an_error(self):
        os.environ["FAKE_RESTIC_MODE"] = "empty"
        event = self.restore("/home/test/notes.md")

        self.assertEqual(event["type"], "error")
        self.assertEqual(event["error"], "Nothing was restored")
        self.assertFalse(self.folder.exists())

    def test_restore_folders_are_new_private_and_never_reused(self):
        root = self.root / "targets"
        first = restic_browse.unique_directory(root, "Home 2026-08-17 0330")
        (first / "keep.txt").write_text("mine")
        second = restic_browse.unique_directory(root, "Home 2026-08-17 0330")

        self.assertEqual(second.name, "Home 2026-08-17 0330 2")
        self.assertEqual(first.stat().st_mode & 0o777, 0o700)
        self.assertEqual((first / "keep.txt").read_text(), "mine")

    def test_restore_label_cannot_escape_the_target_root(self):
        label = restic_browse.restore_label({"id": "home", "name": "../.hidden/evil"}, "")
        self.assertNotIn("/", label)
        self.assertFalse(label.startswith("."))

    def test_long_restore_labels_keep_the_timestamp_and_collision_suffix(self):
        snapshot_time = "2026-08-17T03:30:00Z"
        stamp = restic_browse.restore_label({"id": "home", "name": "Home"}, snapshot_time)[4:]
        for index, name in enumerate(("a" * 300, "家" * 100, "🙂" * 100)):
            with self.subTest(name=name[:1]):
                label = restic_browse.restore_label({"id": "home", "name": name}, snapshot_time)
                root = self.root / f"targets-{index}"
                first = restic_browse.unique_directory(root, label)
                second = restic_browse.unique_directory(root, label)

                self.assertTrue(first.name.startswith(name[:10]))
                self.assertTrue(first.name.endswith(stamp))
                self.assertEqual(second.name, label + " 2")
                self.assertLessEqual(len((label + " 999").encode("utf-8")), 255)

    def test_invalid_snapshots_and_paths_are_rejected(self):
        for value in ("relative", "/home/../etc", "/home/", "/home\0x", "//home", "/home/name-\ufffd"):
            with self.subTest(path=value), self.assertRaises(restic_browse.BrowseError):
                restic_browse.snapshot_path(value)
        for value in ("abc", "latest", "A" * 64, "a" * 63):
            with self.subTest(snapshot=value), self.assertRaises(restic_browse.BrowseError):
                restic_browse.snapshot_id(value)

    def test_values_starting_with_a_dash_stay_values(self):
        args = restic_browse.parser().parse_args([
            "restore", "--config=-jobs.json", "--job=home", f"--snapshot={SNAPSHOT}",
            "--path=/home/test/notes.md", "--target-root=-Restored",
        ])
        self.assertEqual(args.config.name, "-jobs.json")
        self.assertEqual(args.target_root.name, "-Restored")

    def test_restores_from_a_panel_loaded_before_an_update_still_parse(self):
        args = restic_browse.parser().parse_args([
            "restore", "--config=jobs.json", "--job=home", f"--snapshot={SNAPSHOT}",
            "--path=/home/test/Documents", "--type=dir", "--target-root=Restored",
        ])
        self.assertEqual(args.path, "/home/test/Documents")

    def test_directory_listing_keeps_only_direct_children_with_folders_first(self):
        runner = ListRunner("\n".join([
            json.dumps({"struct_type": "snapshot", "id": SNAPSHOT}),
            node("/home/test", "dir", None),
            node("/home/test/zeta.txt"),
            node("/home/test/Alpha", "dir", None),
            node("/home/test/Alpha/nested.txt"),
            node("/home/test/beta.txt"),
        ]))

        entries, truncated, kind = restic_browse.list_directory(["restic"], SNAPSHOT, "/home/test", runner, 30)

        self.assertEqual([entry["name"] for entry in entries], ["Alpha", "beta.txt", "zeta.txt"])
        self.assertFalse(truncated)
        self.assertEqual(kind, "dir")
        self.assertEqual(runner.calls[0][-3:], ["ls", SNAPSHOT, "/home/test"])

    def test_directory_listing_tells_an_empty_folder_from_a_missing_one(self):
        snapshot_line = json.dumps({"struct_type": "snapshot", "id": SNAPSHOT})
        empty = ListRunner("\n".join([snapshot_line, node("/home/test/Empty", "dir", None)]))
        missing = ListRunner(snapshot_line)

        single = ListRunner("\n".join([snapshot_line, node("/home/test/config.toml")]))
        self.assertEqual(
            restic_browse.list_directory(["restic"], SNAPSHOT, "/home/test/Empty", empty, 30), ([], False, "dir")
        )
        self.assertEqual(
            restic_browse.list_directory(["restic"], SNAPSHOT, "/home/test/Gone", missing, 30), ([], False, "missing")
        )
        self.assertEqual(
            restic_browse.list_directory(["restic"], SNAPSHOT, "/home/test/config.toml", single, 30), ([], False, "file")
        )
        self.assertEqual(restic_browse.list_directory(["restic"], SNAPSHOT, "/", missing, 30)[2], "dir")

    def test_directory_listing_accepts_current_and_legacy_node_markers(self):
        for markers in ({"message_type": "node"}, {"struct_type": "node"},
                        {"message_type": "node", "struct_type": "node"}):
            with self.subTest(markers=markers):
                records = [
                    {**markers, "path": "/home/test", "type": "dir"},
                    {**markers, "path": "/home/test/zeta.txt", "type": "file"},
                    {**markers, "path": "/home/test/Empty", "type": "dir"},
                    {**markers, "path": "/home/test/nested/child", "type": "file"},
                    {"message_type": "snapshot", "struct_type": "snapshot", "path": "/home/test/ignored"},
                ]
                runner = ListRunner("\n".join(json.dumps(record) for record in records))
                entries, truncated, kind = restic_browse.list_directory(["restic"], SNAPSHOT, "/home/test", runner, 30)
                self.assertEqual([entry["name"] for entry in entries], ["Empty", "zeta.txt"])
                self.assertFalse(truncated)
                self.assertEqual(kind, "dir")
                empty = ListRunner(json.dumps(records[2]))
                self.assertEqual(restic_browse.list_directory(["restic"], SNAPSHOT, "/home/test/Empty", empty, 30),
                                 ([], False, "dir"))
                single = ListRunner(json.dumps(records[1]))
                self.assertEqual(restic_browse.list_directory(["restic"], SNAPSHOT, "/home/test/zeta.txt", single, 30),
                                 ([], False, "file"))

    def test_snapshots_are_newest_first_and_filtered_by_tag(self):
        runner = ListRunner(json.dumps([
            {"id": "a" * 64, "time": "2026-08-01T03:30:00Z", "hostname": "forge", "paths": ["/home/test"]},
            {"id": "b" * 64, "time": "2026-08-07T03:30:00Z", "hostname": "forge", "paths": ["/home/test"]},
            {"id": "not-a-snapshot", "time": "2026-08-09T03:30:00Z"},
        ]))

        snapshots = restic_browse.list_snapshots({"tag": "home"}, ["restic"], runner, 30)

        self.assertEqual([snapshot["shortId"] for snapshot in snapshots], ["bbbbbbbb", "aaaaaaaa"])
        self.assertEqual(runner.calls[0][-2:], ["snapshots", "--tag=home"])

    def test_restic_failures_become_readable_errors(self):
        for code, expected in ((10, "Repository not found"), (11, "Repository is locked by another operation"),
                               (12, "Wrong repository password")):
            with self.subTest(code=code):
                runner = ListRunner("", code)
                with self.assertRaisesRegex(restic_browse.BrowseError, expected):
                    restic_browse.list_snapshots({"tag": ""}, ["restic"], runner, 30)

        runner = ListRunner("", 1, "retrying\n" + json.dumps({"message_type": "exit_error", "code": 1, "message": "path nope: not found"}))
        with self.assertRaisesRegex(restic_browse.BrowseError, "path nope: not found"):
            restic_browse.list_directory(["restic"], SNAPSHOT, "/nope", runner, 30)

    def test_restic_timeout_shows_a_plain_sentence(self):
        runner = ListRunner("")
        with patch.object(runner, "run", side_effect=subprocess.TimeoutExpired(["restic", "snapshots"], 30)):
            with self.assertRaisesRegex(restic_browse.BrowseError, "^The repository did not respond in time$"):
                restic_browse.list_snapshots({"tag": ""}, ["restic"], runner, 30)

    def config(self) -> Path:
        repository = self.root / "repository"
        password = self.root / "password"
        repository.write_text("/srv/restic\n", encoding="utf-8")
        password.write_text("secret\n", encoding="utf-8")
        config = self.root / "jobs.json"
        config.write_text(json.dumps({"schemaVersion": 1, "jobs": [{
            "id": "home", "name": "Home", "service": "restic-home.service", "timer": "restic-home.timer",
            "repositoryFile": str(repository), "passwordFile": str(password), "restic": str(self.restic),
        }]}), encoding="utf-8")
        return config

    def test_invalid_utf8_config_does_not_crash_job_resolution(self):
        config = self.config()
        status = restic_browse.status
        job = dict(status.load_config(config)[0], discoveryError="")
        cache = self.root / "cache"
        config.write_bytes(b"\xff")
        runner = ListRunner("")
        with self.assertRaisesRegex(restic_browse.BrowseError, "Unknown backup job: home"):
            restic_browse.resolve_job(config, cache, "home", runner, 30)
        self.assertTrue(all(command[0] == "systemctl" for command in runner.calls))

        status.save_discovery_cache(status.discovery_cache_file(cache, config), [job], cache)
        runner = ListRunner("")
        resolved = restic_browse.resolve_job(config, cache, "home", runner, 30)
        self.assertEqual(resolved["id"], "home")
        self.assertEqual(resolved["source"], "systemd-cache")
        self.assertEqual(runner.calls, [])

    def test_unknown_jobs_are_reported_without_running_restic(self):
        output = subprocess.run(
            [sys.executable, str(PROJECT_DIR / "scripts" / "restic_browse.py"), "snapshots",
             "--config", str(self.config()), "--cache-dir", str(self.root / "cache"), "--job", "missing"],
            capture_output=True, text=True, timeout=30,
            env=dict(os.environ, XDG_RUNTIME_DIR=str(self.root), DBUS_SESSION_BUS_ADDRESS="unix:path=/nonexistent"),
        )
        event = json.loads(output.stdout)
        self.assertEqual(event["type"], "error")
        self.assertFalse(self.log.exists())

    def start_restore(self, mode: str, **env: str) -> subprocess.Popen:
        helper = [sys.executable, str(PROJECT_DIR / "scripts" / "restic_browse.py")]
        if mode == "wrapper":
            # Only the stubborn wrapper needs to exhaust the cancellation grace.
            helper = [sys.executable, "-c",
                      "import restic_browse as b; b.CANCEL_GRACE_SECONDS = 0.5; raise SystemExit(b.main())"]
        process = subprocess.Popen(
            helper + ["restore",
             "--config", str(self.config()), "--cache-dir", str(self.root / "cache"), "--job", "home",
             "--snapshot", SNAPSHOT, "--path", "/home/test/big.iso", "--target-root", str(self.root / "out")],
            cwd=PROJECT_DIR / "scripts", stdout=subprocess.PIPE, text=True,
            env=dict(os.environ, FAKE_RESTIC_MODE=mode, **env),
        )
        self.enterContext(process)
        self.addCleanup(process.kill)
        self.assertTrue(select.select([process.stdout], [], [], 10)[0], "restore never reported progress")
        self.assertEqual(json.loads(process.stdout.readline())["type"], "progress")
        return process

    def cancel(self, process: subprocess.Popen) -> dict:
        process.terminate()
        output, _ = process.communicate(timeout=10)
        self.assertEqual(process.returncode, 0)
        event = json.loads(output)
        self.assertEqual(event["type"], "cancelled")
        return event

    def wait_for(self, condition, timeout: float = 10) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if condition():
                return True
            time.sleep(0.05)
        return False

    def test_cancel_stops_restic_and_reports_cancelled(self):
        marker = self.root / "terminated"
        process = self.start_restore("slow", FAKE_RESTIC_TERM_MARKER=str(marker))
        self.assertEqual(self.cancel(process), {"type": "cancelled", "folder": ""})
        self.assertTrue(marker.exists())
        self.assertEqual(list((self.root / "out").iterdir()), [])

    def test_cancel_names_the_folder_that_kept_partial_files(self):
        process = self.start_restore("partial")
        event = self.cancel(process)
        folder = Path(event["folder"])
        self.assertEqual(folder.parent, self.root / "out")
        self.assertEqual(list(folder.iterdir()), [folder / "big.iso"])
        self.assertEqual((folder / "big.iso").read_text(), "half")

    def test_restic_that_cannot_start_leaves_no_folder(self):
        self.restic.write_bytes(b"\x7fELF-not-really")
        output = subprocess.run(
            [sys.executable, str(PROJECT_DIR / "scripts" / "restic_browse.py"), "restore",
             "--config", str(self.config()), "--cache-dir", str(self.root / "cache"), "--job", "home",
             "--snapshot", SNAPSHOT, "--path", "/home/test/notes.md", "--target-root", str(self.root / "out")],
            capture_output=True, text=True, timeout=30,
        )

        self.assertEqual(json.loads(output.stdout)["type"], "error")
        self.assertEqual(list((self.root / "out").iterdir()), [])

    def test_cancel_stops_every_process_a_restic_wrapper_started(self):
        child_file = self.root / "child.pid"
        process = self.start_restore("wrapper", FAKE_RESTIC_CHILD=str(child_file))
        child = int(child_file.read_text())
        self.addCleanup(lambda: os.kill(child, signal.SIGKILL) if alive(child) else None)

        self.cancel(process)
        self.assertTrue(self.wait_for(lambda: not alive(child)))

    def test_cancel_waits_for_restic_cleanup_after_the_wrapper_exits(self):
        cleaned = self.root / "cleaned"
        process = self.start_restore("wrapper-cleanup", FAKE_RESTIC_CLEANED=str(cleaned))
        self.cancel(process)
        self.assertTrue(cleaned.exists(), "restic was killed before it finished cleaning up")

    def test_killed_helper_asks_restic_to_stop(self):
        marker = self.root / "terminated"
        process = self.start_restore("slow", FAKE_RESTIC_TERM_MARKER=str(marker))
        process.kill()
        process.wait(timeout=10)
        self.assertTrue(self.wait_for(marker.exists))


@unittest.skipUnless(shutil.which("restic"), "restic is not installed")
class ResticRoundTripTest(unittest.TestCase):
    def test_a_single_file_snapshot_lists_as_a_file(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "config.toml").write_text("setting = 1")
            (root / "repository").write_text(str(root / "repo"))
            (root / "password").write_text("secret")
            config = root / "jobs.json"
            config.write_text(json.dumps({"schemaVersion": 1, "jobs": [{
                "id": "one", "name": "One", "service": "one.service", "timer": "one.timer",
                "repositoryFile": str(root / "repository"), "passwordFile": str(root / "password"),
            }]}))
            restic = ["restic", "-q", "--repository-file", str(root / "repository"),
                      "--password-file", str(root / "password"), "--cache-dir", str(root / "restic-cache")]
            subprocess.run(restic + ["init"], check=True, capture_output=True)
            subprocess.run(restic + ["backup", str(root / "config.toml")], check=True, capture_output=True)

            def browse(*args: str) -> dict:
                output = subprocess.run(
                    [sys.executable, str(PROJECT_DIR / "scripts" / "restic_browse.py"), *args,
                     "--config", str(config), "--cache-dir", str(root / "cache"), "--job", "one"],
                    capture_output=True, text=True, timeout=60, check=True,
                )
                return json.loads(output.stdout.splitlines()[-1])

            snapshot = browse("snapshots")["snapshots"][0]
            self.assertEqual(snapshot["paths"], [str(root / "config.toml")])
            listing = browse("ls", "--snapshot", snapshot["id"], "--path", str(root / "config.toml"))
            self.assertEqual(listing["kind"], "file")
            self.assertFalse(listing["exists"])

    def test_repository_location_and_password_command_browse_and_restore(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "notes.md").write_text("keep me")
            (root / "password").write_text("secret")
            config = root / "jobs.json"
            config.write_text(json.dumps({"schemaVersion": 1, "jobs": [{
                "id": "one", "name": "One", "service": "one.service", "timer": "one.timer",
                "repository": str(root / "repo"),
                "passwordCommand": f"cat {root / 'password'}",
            }]}))
            restic = ["restic", "-q", "--repo", str(root / "repo"),
                      "--password-file", str(root / "password"), "--cache-dir", str(root / "restic-cache")]
            subprocess.run(restic + ["init"], check=True, capture_output=True)
            subprocess.run(restic + ["backup", str(root / "notes.md")], check=True, capture_output=True)

            def browse(*args: str) -> dict:
                output = subprocess.run(
                    [sys.executable, str(PROJECT_DIR / "scripts" / "restic_browse.py"), *args,
                     "--config", str(config), "--cache-dir", str(root / "cache"), "--job", "one"],
                    capture_output=True, text=True, timeout=60, check=True,
                )
                return json.loads(output.stdout.splitlines()[-1])

            snapshot = browse("snapshots")["snapshots"][0]
            listing = browse("ls", "--snapshot", snapshot["id"], "--path", str(root / "notes.md"))
            self.assertEqual(listing["kind"], "file")
            result = browse(
                "restore", "--snapshot", snapshot["id"], "--snapshot-time", snapshot["time"],
                "--path", str(root / "notes.md"),
                "--target-root", str(root / "Restored"),
            )
            self.assertEqual(result["type"], "done", result)
            self.assertEqual(Path(result["path"]).read_text(), "keep me")

    def test_names_restic_cannot_show_exactly_are_never_restored(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            source.mkdir()
            with open(os.fsencode(source) + b"/name-\xff", "wb") as raw:
                raw.write(b"raw bytes")
            (source / "name-\ufffd").write_text("unicode")
            (root / "repository").write_text(str(root / "repo"))
            (root / "password").write_text("secret")
            config = root / "jobs.json"
            config.write_text(json.dumps({"schemaVersion": 1, "jobs": [{
                "id": "odd", "name": "Odd", "service": "odd.service", "timer": "odd.timer",
                "repositoryFile": str(root / "repository"), "passwordFile": str(root / "password"),
            }]}))
            restic = ["restic", "-q", "--repository-file", str(root / "repository"),
                      "--password-file", str(root / "password"), "--cache-dir", str(root / "restic-cache")]
            subprocess.run(restic + ["init"], check=True, capture_output=True)
            subprocess.run(restic + ["backup", str(source)], check=True, capture_output=True)

            def browse(*args: str) -> dict:
                output = subprocess.run(
                    [sys.executable, str(PROJECT_DIR / "scripts" / "restic_browse.py"), *args,
                     "--config", str(config), "--cache-dir", str(root / "cache"), "--job", "odd"],
                    capture_output=True, text=True, timeout=60, check=True,
                )
                return json.loads(output.stdout.splitlines()[-1])

            snapshot = browse("snapshots")["snapshots"][0]["id"]
            names = [entry["name"] for entry in browse("ls", "--snapshot", snapshot, "--path", str(source))["entries"]]
            self.assertEqual(names.count("name-\ufffd"), 2)

            restored = browse("restore", "--snapshot", snapshot, "--path", str(source / "name-\ufffd"),
                              "--target-root", str(root / "Restored"))
            self.assertEqual(restored["type"], "error")
            self.assertFalse((root / "Restored").exists() and any((root / "Restored").iterdir()))

    def test_killed_restore_releases_the_repository_lock(self):
        self.kill_restore_and_expect_no_lock(exec_restic=True, size=8 * 1024 * 1024)

    def test_killed_restore_under_a_non_exec_wrapper_finishes_and_releases_the_lock(self):
        self.kill_restore_and_expect_no_lock(exec_restic=False, size=1024 * 1024)

    def kill_restore_and_expect_no_lock(self, *, exec_restic: bool, size: int) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "source").mkdir()
            (root / "source" / "big.bin").write_bytes(os.urandom(size))
            (root / "repository").write_text(str(root / "repo"))
            (root / "password").write_text("secret")
            slow = root / "slow-restic"
            launch = "exec restic" if exec_restic else "restic"
            slow.write_text(f'#!/bin/sh\n{launch} --limit-download 256 "$@"\n')
            slow.chmod(0o755)
            config = root / "jobs.json"
            config.write_text(json.dumps({"schemaVersion": 1, "jobs": [{
                "id": "big", "name": "Big", "service": "big.service", "timer": "big.timer",
                "repositoryFile": str(root / "repository"), "passwordFile": str(root / "password"),
                "restic": str(slow),
            }]}))
            restic = ["restic", "-q", "--repository-file", str(root / "repository"),
                      "--password-file", str(root / "password"), "--cache-dir", str(root / "restic-cache")]
            subprocess.run(restic + ["init"], check=True, capture_output=True)
            subprocess.run(restic + ["backup", str(root / "source")], check=True, capture_output=True)
            snapshot = json.loads(subprocess.run(
                restic + ["snapshots", "--json"], check=True, capture_output=True, text=True,
            ).stdout)[0]["id"]

            def locks() -> list[str]:
                return subprocess.run(
                    restic + ["list", "locks", "--no-lock"], check=True, capture_output=True, text=True,
                ).stdout.split()

            helper = subprocess.Popen(
                [sys.executable, str(PROJECT_DIR / "scripts" / "restic_browse.py"), "restore",
                 "--config", str(config), "--cache-dir", str(root / "cache"), "--job", "big",
                 "--snapshot", snapshot, "--path", str(root / "source" / "big.bin"),
                 "--target-root", str(root / "Restored")],
                stdout=subprocess.DEVNULL,
            )
            try:
                deadline = time.monotonic() + 15
                while not locks() and time.monotonic() < deadline:
                    time.sleep(0.1)
                self.assertTrue(locks(), "restore never took a repository lock")
            finally:
                helper.kill()
                helper.wait(timeout=10)

            deadline = time.monotonic() + 30
            while locks() and time.monotonic() < deadline:
                time.sleep(0.2)
            self.assertEqual(locks(), [])

    def test_browse_and_restore_files_with_pattern_characters(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            (source / "Docs" / "sub").mkdir(parents=True)
            for name in ("x*y.txt", "xay.txt", "[br].txt", "q?.txt", "next\u0085line.txt", "para\u2029.txt"):
                (source / "Docs" / name).write_text(name)
            (source / "Docs" / "sub" / "b.txt").write_text("nested")
            (source / "Docs" / "sub").chmod(0o755)
            os.utime(source / "Docs" / "sub", (1577934245, 1577934245))
            (root / "repository").write_text(str(root / "repo"))
            (root / "password").write_text("secret")
            config = root / "jobs.json"
            config.write_text(json.dumps({"schemaVersion": 1, "jobs": [{
                "id": "docs", "name": "Docs", "service": "docs.service", "timer": "docs.timer",
                "repositoryFile": str(root / "repository"), "passwordFile": str(root / "password"),
            }]}))
            restic = ["restic", "-q", "--repository-file", str(root / "repository"),
                      "--password-file", str(root / "password"), "--cache-dir", str(root / "restic-cache")]
            subprocess.run(restic + ["init"], check=True, capture_output=True)
            subprocess.run(restic + ["backup", str(source)], check=True, capture_output=True)

            def browse(*args: str) -> dict:
                output = subprocess.run(
                    [sys.executable, str(PROJECT_DIR / "scripts" / "restic_browse.py"), *args,
                     "--config", str(config), "--cache-dir", str(root / "cache"), "--job", "docs"],
                    capture_output=True, text=True, timeout=60, check=True,
                )
                return json.loads(output.stdout.splitlines()[-1])

            snapshot = browse("snapshots")["snapshots"][0]
            docs = str(source / "Docs")
            listing = browse("ls", "--snapshot", snapshot["id"], "--path", docs)
            self.assertEqual(
                [entry["name"] for entry in listing["entries"]],
                ["sub", "[br].txt", "next\u0085line.txt", "para\u2029.txt", "q?.txt", "x*y.txt", "xay.txt"],
            )

            target = root / "Restored"
            restored = browse("restore", "--snapshot", snapshot["id"], "--snapshot-time", snapshot["time"],
                              "--path", docs + "/x*y.txt", "--target-root", str(target))
            self.assertEqual(restored["type"], "done")
            self.assertEqual(sorted(path.name for path in Path(restored["folder"]).iterdir()), ["x*y.txt"])

            folder = browse("restore", "--snapshot", snapshot["id"], "--path", docs + "/sub",
                            "--target-root", str(target))
            self.assertEqual(sorted(path.name for path in Path(folder["folder"]).iterdir()), ["sub"])
            self.assertEqual(Path(folder["path"], "b.txt").read_text(), "nested")
            self.assertEqual(Path(folder["path"]).stat().st_mode & 0o777, 0o755)
            self.assertEqual(Path(folder["path"]).stat().st_mtime, 1577934245)
            self.assertNotEqual(folder["folder"], restored["folder"])


if __name__ == "__main__":
    unittest.main()
