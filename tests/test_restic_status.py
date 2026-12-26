from __future__ import annotations

import hashlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch


PROJECT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_DIR / "scripts"))

import restic_status  # noqa: E402


NOW = datetime(2026, 8, 17, 12, 0, tzinfo=UTC)


def setUpModule():
    unittest.enterModuleContext(patch.dict(os.environ))
    for key in list(os.environ):
        if key.startswith(("RESTIC_", "MISSING_RESTIC_TEST_")):
            del os.environ[key]


def epoch(value: datetime) -> float:
    return value.timestamp()


def journal_entry(
    timestamp: datetime,
    message_id: str | None,
    message: str | list,
    invocation: str = "run-1",
    result: str | None = None,
    seqnum: int | None = None,
    seqnum_id: str | None = None,
    **fields: str,
) -> str:
    entry = {
        "__REALTIME_TIMESTAMP": str(int(timestamp.timestamp() * 1_000_000)),
        "USER_INVOCATION_ID": invocation,
        "MESSAGE": message,
        **fields,
    }
    if seqnum is not None:
        entry["__SEQNUM"] = str(seqnum)
        entry["__SEQNUM_ID"] = seqnum_id or "journal"
    if message_id:
        entry["MESSAGE_ID"] = message_id
    if result:
        entry["JOB_RESULT"] = result
    return json.dumps(entry)


class FakeRunner:
    def __init__(
        self,
        *,
        active: bool = False,
        failed: bool = False,
        restic_error: int = 0,
        stats_error: bool = False,
        systemd_unavailable: bool = False,
        monotonic_timer: str = "",
        duplicate_completion: bool = False,
        history_age_hours: float = 1,
        last_trigger_age_hours: float = 1,
        next_run_hours: float = 23,
        no_history: bool = False,
        calendar: str = "daily UTC",
        exit_status: int = 0,
        service_type: str = "oneshot",
        remain_after_exit: bool = False,
        no_snapshots: bool = False,
        success_exit_status: str = "",
    ):
        self.no_snapshots = no_snapshots
        self.success_exit_status = success_exit_status
        self.active = active
        self.remain_after_exit = remain_after_exit
        self.failed = failed
        self.exit_status = exit_status
        self.service_type = service_type
        self.restic_error = restic_error
        self.stats_error = stats_error
        self.systemd_unavailable = systemd_unavailable
        self.monotonic_timer = monotonic_timer
        self.duplicate_completion = duplicate_completion
        self.history_age_hours = history_age_hours
        self.last_trigger_age_hours = last_trigger_age_hours
        self.next_run_hours = next_run_hours
        self.no_history = no_history
        self.calendar = calendar
        self.calls: list[tuple[list[str], dict[str, str] | None]] = []

    def run(self, command: list[str], *, timeout: int, env: dict[str, str] | None = None):
        self.calls.append((command, env))
        if command[0] == "systemd-analyze":
            return subprocess.run(command, timeout=timeout, env=env, text=True, capture_output=True)
        if command[0] == "systemctl":
            if "list-unit-files" in command or "list-units" in command:
                return subprocess.CompletedProcess(command, 0, "", "")
            unit = command[-1]
            return self._systemctl(command, unit)
        if command[0] == "journalctl":
            if any(argument.startswith("USER_UNIT=") for argument in command):
                return self._history()
            return self._tail()
        if "snapshots" in command:
            return self._snapshots()
        if "stats" in command:
            if self.stats_error:
                return subprocess.CompletedProcess(command, 1, "", "stats unavailable")
            return subprocess.CompletedProcess(command, 0, json.dumps({
                "total_size": 987654321,
                "total_file_count": 321,
                "snapshots_count": 2,
                "compression_ratio": 1.42,
            }), "")
        raise AssertionError(f"Unexpected command: {command}")

    def _systemctl(self, command: list[str], unit: str):
        if self.systemd_unavailable:
            return subprocess.CompletedProcess(command, 1, "", "Failed to connect to user bus")
        if unit.endswith(".timer"):
            output = "\n".join([
                "LoadState=loaded",
                "ActiveState=active",
                "SubState=waiting",
                "UnitFileState=enabled",
                f"LastTriggerUSec=@{epoch(NOW - timedelta(hours=self.last_trigger_age_hours))}",
                (
                    "NextElapseUSecRealtime="
                    if self.monotonic_timer
                    else f"NextElapseUSecRealtime=@{epoch(NOW + timedelta(hours=self.next_run_hours))}"
                ),
                f"NextElapseUSecMonotonic={self.monotonic_timer}",
                "Persistent=yes",
                "WakeSystem=no",
                f"TimersCalendar={{ OnCalendar={self.calendar} ; next_elapse=n/a }}" if self.calendar else "TimersCalendar=",
            ])
            return subprocess.CompletedProcess(command, 0, output, "")

        if self.no_history:
            start_timestamp = ""
            exit_timestamp = ""
        else:
            start_timestamp = f"@{epoch(NOW - timedelta(hours=self.history_age_hours, minutes=2))}"
            exit_timestamp = " " if self.active else f"@{epoch(NOW - timedelta(hours=self.history_age_hours))}"
        output = "\n".join([
            "LoadState=loaded",
            f"Type={self.service_type}",
            f"ActiveState={'active' if self.active or self.remain_after_exit else 'inactive'}",
            f"SubState={'running' if self.active else 'exited' if self.remain_after_exit else 'dead'}",
            f"Result={'exit-code' if self.failed else 'success'}",
            "ExecMainCode=1",
            f"ExecMainStatus={1 if self.failed else 3 if self.success_exit_status else 0}",
            f"SuccessExitStatus={self.success_exit_status}",
            f"ExecMainStartTimestamp={start_timestamp}",
            f"ExecMainExitTimestamp={exit_timestamp}",
        ])
        return subprocess.CompletedProcess(command, 0, output, "")

    def _history(self):
        if self.no_history:
            return subprocess.CompletedProcess([], 0, "", "")
        invocation = f"run-{self.history_age_hours}"
        started = journal_entry(
            NOW - timedelta(hours=self.history_age_hours, minutes=2),
            restic_status.UNIT_STARTING,
            "Starting backup",
            invocation,
            JOB_ID="1",
        )
        if self.active:
            return subprocess.CompletedProcess([], 0, started + "\n", "")
        if self.failed:
            finished = journal_entry(
                NOW - timedelta(hours=self.history_age_hours),
                restic_status.UNIT_FAILED,
                "Backup failed",
                invocation,
                result="failed",
                JOB_ID="1",
            )
            if self.exit_status:
                finished = "\n".join([
                    journal_entry(NOW - timedelta(hours=self.history_age_hours), restic_status.UNIT_PROCESS_EXIT,
                                  "Main process exited", invocation, COMMAND="ExecStart", EXIT_CODE="exited",
                                  EXIT_STATUS=str(self.exit_status)),
                    journal_entry(NOW - timedelta(hours=self.history_age_hours), restic_status.UNIT_FAILURE_RESULT,
                                  "Failed with result 'exit-code'.", invocation, UNIT_RESULT="exit-code"),
                    finished,
                ])
        else:
            finished = journal_entry(
                NOW - timedelta(hours=self.history_age_hours),
                restic_status.UNIT_STARTED,
                "Backup completed",
                invocation,
                result="done",
            )
        output = started + "\n" + finished + "\n"
        if self.duplicate_completion and not self.failed:
            output += journal_entry(
                NOW - timedelta(minutes=59),
                restic_status.UNIT_SUCCESS,
                "Backup deactivated",
                invocation,
                result="done",
            ) + "\n"
        return subprocess.CompletedProcess([], 0, output, "")

    def _tail(self):
        output = "\n".join([
            json.dumps({"MESSAGE": "repository password=super-secret"}),
            json.dumps({"MESSAGE": "request to https://alice:hunter2@backup.example failed"}),
            json.dumps({"MESSAGE": "AWS_SECRET_ACCESS_KEY=aws-secret"}),
            json.dumps({"MESSAGE": "B2_ACCOUNT_KEY: b2-secret"}),
            json.dumps({"MESSAGE": "Authorization: Bearer bearer-secret"}),
        ])
        return subprocess.CompletedProcess([], 0, output, "")

    def _snapshots(self):
        if self.restic_error:
            return subprocess.CompletedProcess([], self.restic_error, "", "repository unavailable")
        if self.no_snapshots:
            return subprocess.CompletedProcess([], 0, "[]", "")
        snapshots = [
            {
                "id": "a" * 64,
                "short_id": "aaaaaaaa",
                "time": "2026-08-01T03:30:00Z",
                "hostname": "forge",
                "paths": ["/home/test"],
                "tags": ["home"],
            },
            {
                "id": "b" * 64,
                "short_id": "bbbbbbbb",
                "time": "2026-08-07T03:30:00Z",
                "hostname": "forge",
                "paths": ["/home/test"],
                "tags": ["home"],
                "summary": {
                    "files_new": 5,
                    "files_changed": 2,
                    "total_files_processed": 100,
                    "total_bytes_processed": 4096,
                    "data_added": 512,
                    "total_duration": 4.25,
                },
            },
        ]
        return subprocess.CompletedProcess([], 0, json.dumps(snapshots), "")


class RollbackRunner(FakeRunner):
    """run1 succeeded at NOW. The clock then stepped back an hour and run2
    failed, so run2 is newer although its wall-clock time is earlier."""

    def __init__(self, *, latest: str = "run2", journal_runs: tuple[str, ...] = ("run1", "run2"),
                 current_boot_runs: tuple[str, ...] | None = None, journal_error: bool = False,
                 fallback_error: bool = False, systemd_invocation: bool = True,
                 seqnum_ids: dict[str, str] | None = None, active_journal: str = "journal",
                 old_successes: int = 0):
        super().__init__()
        self.latest = latest
        self.journal_runs = journal_runs
        self.current_boot_runs = journal_runs if current_boot_runs is None else current_boot_runs
        self.journal_error = journal_error
        self.fallback_error = fallback_error
        self.systemd_invocation = systemd_invocation
        self.seqnum_ids = seqnum_ids or {}
        self.active_journal = active_journal
        self.old_successes = old_successes

    # Journal sequence numbers follow write order whatever the clock says.
    RUNS = {
        "run1": (NOW, "success", 100),
        "run2": (NOW - timedelta(hours=1), "failed", 200),
    }

    def journal_lines(self, runs: tuple[str, ...], limit: int | None = None) -> str:
        lines = []
        # An older journal whose clock ran ahead: its many successes sort after
        # the newer journal's failure when journalctl merges by wall clock.
        for index in range(self.old_successes if runs else 0):
            finished = NOW + timedelta(minutes=index)
            old = {"seqnum_id": "old-journal"}
            lines.append(journal_entry(finished - timedelta(minutes=1), restic_status.UNIT_STARTING,
                                       "Starting backup", f"old{index}", seqnum=10 + 2 * index, **old))
            lines.append(journal_entry(finished, restic_status.UNIT_STARTED, "Backup completed", f"old{index}",
                                       result="done", seqnum=11 + 2 * index, **old))
        for run in runs:
            finished, result, seqnum = self.RUNS[run]
            sequence = {"seqnum_id": self.seqnum_ids.get(run, "journal")}
            lines.append(journal_entry(finished - timedelta(minutes=2), restic_status.UNIT_STARTING,
                                       "Starting backup", run, seqnum=seqnum, **sequence))
            if result == "success":
                lines.append(journal_entry(finished, restic_status.UNIT_STARTED, "Backup completed", run,
                                           result="done", seqnum=seqnum + 1, **sequence))
            else:
                lines.append(journal_entry(finished, restic_status.UNIT_FAILED, "Backup failed", run,
                                           result="failed", seqnum=seqnum + 1, **sequence))
        if self.old_successes:
            lines = lines[2 * self.old_successes:] + lines[:2 * self.old_successes]
        if limit is not None:
            lines = lines[-limit:]
        return "\n".join(lines) + "\n"

    def run(self, command: list[str], *, timeout: int, env: dict[str, str] | None = None):
        if command[0] == "journalctl" and any(argument.startswith("USER_UNIT=") for argument in command):
            self.calls.append((command, env))
            if self.journal_error or (self.fallback_error and "--boot=0" not in command):
                return subprocess.CompletedProcess(command, 1, "", "Failed to open journal")
            runs = self.current_boot_runs if "--boot=0" in command else self.journal_runs
            limit = next((int(argument.split("=", 1)[1]) for argument in command if argument.startswith("--lines=")), None)
            return subprocess.CompletedProcess(command, 0, self.journal_lines(runs, limit), "")
        if command[0] == "journalctl" and "--lines=1" in command:
            self.calls.append((command, env))
            # Merged by wall clock, the latest entry across boots belongs to the
            # older journal whose clock ran ahead; only this boot's own latest
            # entry names the journal being written.
            journal = self.active_journal if "--boot=0" in command or not self.old_successes else "old-journal"
            latest = json.dumps({"MESSAGE": "latest", "__SEQNUM_ID": journal, "__SEQNUM": "999"})
            return subprocess.CompletedProcess(command, 0, latest + "\n", "")
        return super().run(command, timeout=timeout, env=env)

    def _systemctl(self, command: list[str], unit: str):
        if unit.endswith(".timer"):
            return super()._systemctl(command, unit)
        if self.latest is None:
            return subprocess.CompletedProcess(command, 0, "\n".join([
                "LoadState=loaded", "Type=oneshot", "ActiveState=inactive", "SubState=dead", "Result=success",
                "ExecMainCode=0", "ExecMainStatus=0", "ExecMainStartTimestamp=", "ExecMainExitTimestamp=",
            ]), "")
        finished, result, _ = self.RUNS[self.latest]
        failed = result == "failed"
        return subprocess.CompletedProcess(command, 0, "\n".join([
            "LoadState=loaded",
            "Type=oneshot",
            f"ActiveState={'failed' if failed else 'inactive'}",
            f"SubState={'failed' if failed else 'dead'}",
            f"Result={'exit-code' if failed else 'success'}",
            f"InvocationID={self.latest if self.systemd_invocation else ''}",
            "ExecMainCode=1",
            f"ExecMainStatus={1 if failed else 0}",
            f"ExecMainStartTimestamp=@{epoch(finished) - 120}",
            f"ExecMainExitTimestamp=@{epoch(finished)}",
            f"StateChangeTimestamp=@{epoch(finished)}",
        ]), "")


class DiscoveryRunner(FakeRunner):
    def __init__(
        self,
        script: Path,
        *,
        description: str = "restic backup of Documents to archive",
        list_error: bool = False,
        empty_shows: bool = False,
        show_error: bool = False,
        timer: str = "restic-documents.timer",
        trigger_error: bool = False,
    ):
        super().__init__()
        self.script = script
        self.description = description
        self.list_error = list_error
        self.empty_shows = empty_shows
        self.show_error = show_error
        self.timer = timer
        self.trigger_error = trigger_error

    def run(self, command: list[str], *, timeout: int, env: dict[str, str] | None = None):
        if command[0] == "systemctl" and "list-unit-files" in command:
            self.calls.append((command, env))
            if self.list_error:
                return subprocess.CompletedProcess(command, 1, "", "Failed to connect to user bus")
            output = "\n".join([
                f"{self.timer} enabled enabled",
                "systemd-tmpfiles-clean.timer enabled enabled",
            ])
            return subprocess.CompletedProcess(command, 0, output, "")

        if command[0] == "systemctl" and "show" in command:
            if self.empty_shows:
                self.calls.append((command, env))
                return subprocess.CompletedProcess(command, 0, "", "")
            units = command[command.index("--") + 1:]
            if "Triggers" in command or "Description" in command:
                self.calls.append((command, env))
                blocks = []
                for unit in reversed(units):
                    lines = [f"Id={unit}", "LoadState=loaded"]
                    if "Triggers" in command:
                        if self.trigger_error and unit == self.timer:
                            return subprocess.CompletedProcess(command, 1, "", "Failed to get timer properties")
                        trigger = "restic-documents.service" if unit == self.timer else "systemd-tmpfiles-clean.service"
                        lines.append(f"Triggers={trigger}")
                    elif unit == "restic-documents.service":
                        if self.show_error:
                            return subprocess.CompletedProcess(command, 1, "", "Failed to get properties")
                        lines.extend([
                            f"Description={self.description}",
                            f"ExecStart={{ path={self.script} ; argv[]={self.script} ; ignore_errors=no ; }}",
                        ])
                    else:
                        lines.extend([
                            "Description=Daily temporary-file cleanup",
                            "ExecStart={ path=/usr/bin/true ; argv[]=/usr/bin/true ; ignore_errors=no ; }",
                        ])
                    blocks.append("\n".join(lines))
                return subprocess.CompletedProcess(command, 0, "\n\n".join(blocks) + "\n", "")

        return super().run(command, timeout=timeout, env=env)


class ResticStatusTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repository = self.root / "repository"
        self.password = self.root / "password"
        self.repository.write_text("rest:http://backup.example/home\n", encoding="utf-8")
        self.password.write_text("secret\n", encoding="utf-8")
        self.config = self.root / "jobs.json"
        self.config.write_text(json.dumps({
            "schemaVersion": 1,
            "jobs": [{
                "id": "home",
                "name": "Home",
                "service": "restic-home.service",
                "timer": "restic-home.timer",
                "repositoryFile": str(self.repository),
                "passwordFile": str(self.password),
                "restic": sys.executable,
                "tag": "home",
                "maxRunAgeHours": 36,
            }],
        }), encoding="utf-8")
        self.cache = self.root / "cache"

    def collect(
        self,
        runner: FakeRunner,
        *,
        force: bool = False,
        config_path: Path | None = None,
        now: datetime = NOW,
    ):
        return restic_status.collect_report(
            config_path if config_path is not None else self.config,
            cache_dir=self.cache,
            cache_seconds=900,
            force=force,
            log_lines=10,
            timeout=30,
            runner=runner,
            now=now,
        )

    def discovery_script(self) -> Path:
        script = self.root / "documents-backup.sh"
        script.write_text(
            "\n".join([
                "#!/bin/bash",
                f'export RESTIC_REPOSITORY_FILE="{self.repository}"',
                f'export RESTIC_PASSWORD_FILE="{self.password}"',
                f'RESTIC="{sys.executable}"',
                '"$RESTIC" backup --tag documents /home/test',
            ]),
            encoding="utf-8",
        )
        return script

    def test_successful_unchanged_run_is_healthy_even_with_old_snapshot(self):
        runner = FakeRunner()
        with patch.dict(os.environ, RESTIC_PASSWORD="session-password"):
            report = self.collect(runner)
        job = report["jobs"][0]

        self.assertEqual(report["overallStatus"], "healthy")
        self.assertEqual(job["service"]["lastRun"]["result"], "success")
        self.assertEqual(job["repository"]["snapshotCount"], 2)
        self.assertEqual(job["repository"]["latestSnapshot"]["id"], "bbbbbbbb")
        self.assertEqual(job["repository"]["latestSnapshot"]["summary"]["dataAdded"], 512)
        self.assertEqual(job["repository"]["stats"]["totalSize"], 987654321)
        self.assertFalse(any("--no-lock" in command for command, _ in runner.calls))

        snapshot_call = next(call for call in runner.calls if "snapshots" in call[0])
        self.assertIn("--repository-file", snapshot_call[0])
        self.assertIn("--password-file", snapshot_call[0])
        self.assertIn("--cache-dir", snapshot_call[0])
        self.assertNotIn("RESTIC_PASSWORD", snapshot_call[1])
        self.assertTrue(any("list-unit-files" in call[0] for call in runner.calls))

    def test_missing_config_discovers_user_systemd_restic_jobs(self):
        script = self.discovery_script()
        runner = DiscoveryRunner(script)
        report = self.collect(
            runner,
            config_path=self.root / "missing.json",
        )

        self.assertEqual(report["config"]["status"], "discovered")
        self.assertEqual(report["config"]["source"], "systemd")
        self.assertEqual(report["overallStatus"], "healthy")
        self.assertEqual(len(report["jobs"]), 1)
        self.assertEqual(report["jobs"][0]["id"], "restic-documents")
        self.assertEqual(report["jobs"][0]["name"], "Documents")
        self.assertEqual(report["jobs"][0]["source"], "systemd")
        self.assertEqual(report["jobs"][0]["repository"]["snapshotCount"], 2)
        snapshot_call = next(call for call in runner.calls if "snapshots" in call[0])
        self.assertIn("--tag=documents", snapshot_call[0])

    def test_discovery_batches_lookups_and_matches_reordered_results_by_unit(self):
        runner = DiscoveryRunner(self.discovery_script(), timer="nightly.timer")
        jobs, failed = restic_status.discover_jobs(runner, 5)
        self.assertEqual(failed, {})
        self.assertEqual([(job["timer"], job["service"]) for job in jobs], [
            ("nightly.timer", "restic-documents.service"),
        ])
        self.assertEqual(len(runner.calls), 4)
        timers, services = [cmd[cmd.index("--") + 1:] for cmd, _ in runner.calls if "show" in cmd]
        self.assertEqual(timers, ["nightly.timer", "systemd-tmpfiles-clean.timer"])
        self.assertEqual(services, ["restic-documents.service", "systemd-tmpfiles-clean.service"])

    def test_only_an_unmatched_alias_needs_an_individual_lookup(self):
        runner = FakeRunner()
        batch = "Id=canonical.timer\nTriggers=primary.service\n\nId=other.timer\nTriggers=other.service\n"
        with patch.object(runner, "run", side_effect=[
            subprocess.CompletedProcess([], 0, batch, ""),
            subprocess.CompletedProcess([], 0, "Triggers=primary.service\n", ""),
        ]) as run:
            props = restic_status.discovery_properties(["alias.timer", "other.timer"], ["Triggers"], runner, 5)
        self.assertEqual(props["alias.timer"]["Triggers"], "primary.service")
        self.assertEqual(props["other.timer"]["Triggers"], "other.service")
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args.args[0][-2:], ["--", "alias.timer"])

    def test_partial_batch_matches_aliases_and_retries_only_missing_units(self):
        runner = FakeRunner()
        batch = "Id=main.timer\nNames=main.timer alias.timer\nTriggers=primary.service\n"
        with patch.object(runner, "run", side_effect=[
            subprocess.CompletedProcess([], 1, batch, "One unit failed"),
            subprocess.CompletedProcess([], 1, "", "Unit unavailable"),
        ]) as run:
            props = restic_status.discovery_properties(["alias.timer", "other.timer"], ["Triggers"], runner, 5)
        self.assertEqual(props["alias.timer"]["Triggers"], "primary.service")
        self.assertNotIn("other.timer", props)
        self.assertIn("Names", run.call_args_list[0].args[0])
        self.assertEqual(run.call_args.args[0][-2:], ["--", "other.timer"])

    def test_unresponsive_manager_does_not_time_out_once_per_unit(self):
        units = [f"job-{n}.timer" for n in range(20)]
        runner = FakeRunner()
        for error in (subprocess.TimeoutExpired(["systemctl"], 30), OSError("No systemctl")):
            with self.subTest(error=error), patch.object(runner, "run", side_effect=error) as run:
                self.assertEqual(restic_status.discovery_properties(units, ["Triggers"], runner, 30), {})
                run.assert_called_once()

    def test_broken_unit_keeps_its_discovered_job_and_reports_attention(self):
        script = self.discovery_script()
        for unit, state, issue in (
            ("restic-documents.service", "not-found", "service-not-loaded"),
            ("restic-documents.service", "masked", "service-not-loaded"),
            ("restic-documents.service", "bad-setting", "service-not-loaded"),
            ("nightly.timer", "masked", "timer-not-loaded"),
        ):
            with self.subTest(unit=unit, state=state):
                runner = DiscoveryRunner(script, timer="nightly.timer")
                self.assertEqual(self.collect(runner)["overallStatus"], "healthy")
                run = runner.run

                def broken(command, **kwargs):
                    result = run(command, **kwargs)
                    if "show" in command and unit in command:
                        blocks = result.stdout.strip().split("\n\n")
                        result.stdout = "\n\n".join(
                            f"Id={unit}\nLoadState={state}\nActiveState=inactive"
                            if len(blocks) == 1 or block.startswith(f"Id={unit}\n") else block
                            for block in blocks
                        )
                    return result

                runner.run = broken
                report = self.collect(runner)
                self.assertEqual(report["overallStatus"], "attention")
                self.assertEqual(report["config"]["error"], "")
                healthy, affected = report["jobs"]
                self.assertEqual(healthy["status"], "healthy")
                self.assertEqual(affected["source"], "systemd-cache")
                self.assertEqual(affected["timer"]["unit"], "nightly.timer")
                self.assertIn(issue, [entry["code"] for entry in affected["issues"]])

    def test_masked_timer_without_cache_finds_the_same_named_service(self):
        class MaskedTimer(DiscoveryRunner):
            def run(self, command, **kwargs):
                if "list-unit-files" in command:
                    return subprocess.CompletedProcess(command, 0, f"{self.timer} masked enabled\n", "")
                if "show" in command and self.timer in command:
                    output = "LoadState=masked\nUnitFileState=masked\nActiveState=inactive\n"
                    return subprocess.CompletedProcess(command, 0, output, "")
                return super().run(command, **kwargs)

        report = self.collect(MaskedTimer(self.discovery_script()), config_path=self.root / "missing.json")
        [job] = report["jobs"]
        self.assertEqual(job["source"], "systemd")
        self.assertEqual(job["statusText"], "Timer is masked")
        self.assertEqual(report["overallStatus"], "attention")
        self.assertEqual(report["config"]["error"], "")

    def test_an_override_replaces_an_uninspectable_cached_job_without_degrading_discovery(self):
        script = self.discovery_script()
        self.collect(DiscoveryRunner(script))
        config = json.loads(self.config.read_text())
        config["jobs"][0].update(service="restic-documents.service", timer="restic-documents.timer")
        self.config.write_text(json.dumps(config))
        for runner in (DiscoveryRunner(self.root / "unreadable"), DiscoveryRunner(script, trigger_error=True)):
            report = self.collect(runner)
            self.assertEqual(report["overallStatus"], "healthy")
            self.assertEqual(report["config"]["status"], "ready")
            self.assertEqual(report["config"]["error"], "")
            self.assertEqual([job["source"] for job in report["jobs"]], ["config"])

    def test_timer_lists_merge_files_and_loaded_instances(self):
        runner = FakeRunner()
        listings = [
            "backup@.timer disabled enabled\nbackup.timer enabled enabled\n",
            "backup@home.timer loaded active waiting Home backup\n"
            "backup@home\\x20docs.timer loaded active waiting Home docs backup\n"
            "backup.timer loaded active waiting Backup\n"
            "failed.timer loaded failed failed Failed timer\n"
            "missing.timer not-found inactive dead Missing timer\n",
        ]
        with patch.object(runner, "run", side_effect=[
            subprocess.CompletedProcess([], 0, output, "") for output in listings
        ]) as run:
            timers = restic_status.list_user_timers(runner, 30)
        self.assertEqual(timers, [
            "backup.timer", "backup@home.timer", "backup@home\\x20docs.timer", "failed.timer", "missing.timer",
        ])
        self.assertEqual(run.call_args_list[1].args[0], [
            "systemctl", "--user", "list-units", "--all", "--plain", "--type=timer", "--no-legend", "--no-pager",
        ])

    def test_template_timer_discovers_loaded_instance(self):
        script = self.discovery_script()

        class InstanceRunner(FakeRunner):
            def run(self, command, *, timeout, env=None):
                if command[0] == "systemctl":
                    output = None
                    if "list-unit-files" in command:
                        output = "restic-backup@.timer disabled enabled\n"
                    elif "list-units" in command:
                        output = "restic-backup@home.timer loaded active waiting Home backup\n"
                    elif "Triggers" in command:
                        output = "Triggers=restic-backup@home.service\n"
                    elif "Description" in command:
                        output = f"ExecStart={{ path={script} ; argv[]={script} ; ignore_errors=no ; }}\n"
                    if output is not None:
                        self.calls.append((command, env))
                        return subprocess.CompletedProcess(command, 0, output, "")
                return super().run(command, timeout=timeout, env=env)

        runner = InstanceRunner()
        report = self.collect(runner, config_path=self.root / "missing.json")
        self.assertEqual(report["config"]["status"], "discovered")
        self.assertEqual(report["overallStatus"], "healthy")
        self.assertEqual(len(report["jobs"]), 1)
        self.assertEqual(report["jobs"][0]["service"]["unit"], "restic-backup@home.service")
        self.assertEqual(report["jobs"][0]["timer"]["unit"], "restic-backup@home.timer")
        self.assertFalse(any("restic-backup@.timer" in command for command, _ in runner.calls))

    def test_either_timer_listing_failure_reuses_cached_discovery(self):
        config = self.root / "missing.json"
        script = self.discovery_script()
        self.collect(DiscoveryRunner(script), config_path=config)
        for listing in ("list-unit-files", "list-units"):
            for failure in ("exit", "timeout", "os-error"):
                with self.subTest(listing=listing, failure=failure):
                    runner = DiscoveryRunner(script)
                    run = runner.run

                    def fail_listing(command, *, timeout, env=None):
                        if listing in command:
                            if failure == "timeout":
                                raise subprocess.TimeoutExpired(command, timeout)
                            if failure == "os-error":
                                raise OSError("systemctl unavailable")
                            return subprocess.CompletedProcess(command, 1, "", "Failed to connect to user bus")
                        return run(command, timeout=timeout, env=env)

                    runner.run = fail_listing
                    report = self.collect(runner, config_path=config)
                    self.assertEqual(report["config"]["status"], "degraded")
                    self.assertEqual(report["overallStatus"], "unknown")
                    self.assertIn("Could not list user timers", report["config"]["error"])
                    self.assertEqual([job["id"] for job in report["jobs"]], ["restic-documents"])
                    self.assertEqual(report["jobs"][0]["source"], "systemd-cache")

    def test_configured_jobs_merge_with_unmentioned_discovered_jobs(self):
        report = self.collect(DiscoveryRunner(self.discovery_script()))

        self.assertEqual(report["config"]["status"], "ready")
        self.assertEqual(report["config"]["source"], "file")
        self.assertEqual(
            [(job["id"], job["source"]) for job in report["jobs"]],
            [("home", "config"), ("restic-documents", "systemd")],
        )
        self.assertEqual(report["overallStatus"], "healthy")

    def test_configured_job_replaces_discovery_for_the_same_service(self):
        config = json.loads(self.config.read_text(encoding="utf-8"))
        config["jobs"][0].update({
            "id": "documents",
            "name": "Documents override",
            "service": "restic-documents.service",
            "timer": "restic-documents.timer",
            "tag": "documents",
        })
        self.config.write_text(json.dumps(config), encoding="utf-8")

        report = self.collect(DiscoveryRunner(self.discovery_script()))

        self.assertEqual(len(report["jobs"]), 1)
        self.assertEqual(report["jobs"][0]["id"], "documents")
        self.assertEqual(report["jobs"][0]["name"], "Documents override")
        self.assertEqual(report["jobs"][0]["source"], "config")

    def test_configured_jobs_survive_discovery_failure_without_cache(self):
        report = self.collect(
            DiscoveryRunner(self.discovery_script(), list_error=True)
        )

        self.assertEqual(report["overallStatus"], "unknown")
        self.assertEqual(report["config"]["status"], "degraded")
        self.assertEqual(report["config"]["source"], "file")
        self.assertIn("Could not list user timers", report["config"]["error"])
        self.assertEqual(len(report["jobs"]), 1)
        self.assertEqual(report["jobs"][0]["id"], "home")
        self.assertEqual(report["jobs"][0]["status"], "healthy")

    def test_discovered_identity_survives_description_changes(self):
        config = self.root / "missing.json"
        first = self.collect(
            DiscoveryRunner(self.discovery_script()),
            config_path=config,
        )
        renamed_runner = DiscoveryRunner(
            self.discovery_script(),
            description="restic backup of Personal files to archive",
        )
        second = self.collect(renamed_runner, config_path=config)

        self.assertEqual(first["jobs"][0]["id"], "restic-documents")
        self.assertEqual(second["jobs"][0]["id"], "restic-documents")
        self.assertEqual(second["jobs"][0]["name"], "Personal files")
        self.assertFalse(
            any("snapshots" in command or "stats" in command for command, _ in renamed_runner.calls)
        )

    def test_environment_files_override_unit_environment_in_declared_order(self):
        first = self.root / "first.env"
        second = self.root / "second.env"
        first.write_text(f'RESTIC_REPOSITORY_FILE="{self.root / "first-repo"}"\nRESTIC_PASSWORD_FILE="{self.password}"\n')
        second.write_text(f'RESTIC_REPOSITORY_FILE="{self.repository}"\n')
        properties = restic_status.parse_properties("\n".join([
            "ExecStart={ path=/usr/bin/restic ; argv[]=/usr/bin/restic backup /home ; ignore_errors=no ; }",
            "Environment=RESTIC_REPOSITORY_FILE=/old/repo RESTIC_PASSWORD_FILE=/old/password",
            f"EnvironmentFiles={first} (ignore_errors=no)",
            f"EnvironmentFiles={second} (ignore_errors=no)",
        ]))
        job = restic_status.discovered_job("backup.service", "backup.timer", properties)
        self.assertEqual(job["repositoryFile"], str(self.repository))
        self.assertEqual(job["passwordFile"], str(self.password))
        self.assertEqual(job["discoveryError"], "")

    def test_discovery_preserves_repeated_exec_start_commands(self):
        backup = (
            "ExecStart={ path=/usr/bin/restic ; argv[]=/usr/bin/restic"
            " --repo=/srv/backup --password-command=backup-secret backup --tag=home /home ; ignore_errors=no ; }"
        )
        forget = (
            "ExecStart={ path=/usr/bin/restic ; argv[]=/usr/bin/restic"
            " --repo=/srv/other --password-command=other-secret forget --prune ; ignore_errors=no ; }"
        )
        for commands in ((backup, forget), (forget, backup)):
            with self.subTest(commands=commands):
                properties = restic_status.parse_properties("\n".join(commands))
                job = restic_status.discovered_job("backup.service", "backup.timer", properties)
                self.assertIsNotNone(job)
                self.assertEqual(job["repository"], "/srv/backup")
                self.assertEqual(job["passwordCommand"], "backup-secret")
                self.assertEqual(job["tag"], "home")

    def test_discovery_accepts_repository_url_and_password_command(self):
        environment = self.root / "restic.env"
        environment.write_text(
            "RESTIC_REPOSITORY=rclone:remote:Backups/laptop\n"
            'RESTIC_PASSWORD_COMMAND="secret-tool lookup service restic repo laptop"\n'
        )
        properties = restic_status.parse_properties("\n".join([
            "ExecStart={ path=/usr/bin/restic ; argv[]=/usr/bin/restic backup /home ; ignore_errors=no ; }",
            f"EnvironmentFiles={environment} (ignore_errors=no)",
        ]))
        job = restic_status.discovered_job("backup.service", "backup.timer", properties)

        self.assertEqual(job["discoveryError"], "")
        self.assertEqual(job["repositoryFile"], "")
        self.assertEqual(job["passwordFile"], "")
        command = restic_status.restic_command(job, "/usr/bin/restic", self.root)
        self.assertEqual(command, ["/usr/bin/restic", "--json", "--cache-dir", str(self.root)])
        with patch.dict(os.environ, {"RESTIC_REPOSITORY": "/elsewhere", "RESTIC_PASSWORD": "leaked"}):
            env = restic_status.restic_environment(job)
        self.assertEqual(env["RESTIC_REPOSITORY"], "rclone:remote:Backups/laptop")
        self.assertEqual(env["RESTIC_PASSWORD_COMMAND"], "secret-tool lookup service restic repo laptop")
        self.assertNotIn("RESTIC_PASSWORD", env)

    def test_discovery_reads_unquoted_environment_file_values(self):
        environment = self.root / "restic.env"
        environment.write_text(
            "RESTIC_REPOSITORY=rclone:remote:Backups/laptop\n"
            "RESTIC_PASSWORD_COMMAND=secret-tool lookup service restic repo laptop\n"
        )
        properties = restic_status.parse_properties("\n".join([
            "ExecStart={ path=/usr/bin/restic ; argv[]=/usr/bin/restic backup /home ; ignore_errors=no ; }",
            f"EnvironmentFiles={environment} (ignore_errors=no)",
        ]))
        job = restic_status.discovered_job("backup.service", "backup.timer", properties)

        self.assertEqual(job["discoveryError"], "")
        self.assertEqual(job["repository"], "rclone:remote:Backups/laptop")
        self.assertEqual(job["passwordCommand"], "secret-tool lookup service restic repo laptop")

    def test_environment_files_follow_systemd_rules(self):
        variables = {"EMPTY": "old", "HOME": "/home/test"}
        restic_status.parse_environment_file(
            'INNER=/srv/repo"prod"\n'
            'JOINED="/srv/repo" suffix\n'
            'HASH=/srv/repo#prod\n'
            'ESCAPED=/srv/my\\ repo\\ \n'
            'export IGNORED=/srv/repo\n'
            'LITERAL=$HOME/x\n'
            'MULTI="line one\nline two"\n'
            'EMPTY=\n'
            'CONTINUED=a\\\nb\n'
            '# comment \\\n'
            'AFTER_COMMENT=after\n'
            'QUOTED_ESCAPES="a\\"b\\$c\\nd"\n'
            'SPACED = spaced \t\n'
            "SINGLE='single $x\\n'tail\n"
            '; semi comment\n'
            'COMMAND=secret-tool lookup service restic repo laptop\n'
            'APOSTROPHE="printf %s a\\\'b"\n'
            'BACKTICK="x\\`y\\zz"\n'
            'KEPT_SPACE=/srv/repo \\\n\n'
            'NBSP=/srv/right\nNBSP =/srv/wrong\n',
            variables,
        )
        del variables["HOME"]
        self.assertEqual(variables, {
            "INNER": '/srv/repo"prod"',
            "JOINED": "/srv/reposuffix",
            "HASH": "/srv/repo#prod",
            "ESCAPED": "/srv/my repo ",
            "LITERAL": "$HOME/x",
            "MULTI": "line one\nline two",
            "EMPTY": "",
            "CONTINUED": "ab",
            "AFTER_COMMENT": "after",
            "QUOTED_ESCAPES": 'a"b$c\\nd',
            "SPACED": "spaced",
            "SINGLE": "single $x\\ntail",
            "COMMAND": "secret-tool lookup service restic repo laptop",
            "APOSTROPHE": "printf %s a\\'b",
            "BACKTICK": "x`y\\zz",
            "KEPT_SPACE": "/srv/repo ",
            "NBSP": "/srv/right",
        })

    def test_discovery_flags_beat_the_session_environment(self):
        properties = restic_status.parse_properties(
            "ExecStart={ path=/usr/bin/restic ; argv[]=/usr/bin/restic --repo=/srv/service"
            " --password-command=service-secret backup /home ; ignore_errors=no ; }"
        )
        session = {"RESTIC_REPOSITORY_FILE": str(self.repository), "RESTIC_PASSWORD_FILE": str(self.password)}
        with patch.dict(os.environ, session):
            job = restic_status.discovered_job("backup.service", "backup.timer", properties)

        self.assertEqual(job["discoveryError"], "")
        self.assertEqual(job["repositoryFile"], "")
        self.assertEqual(job["repository"], "/srv/service")
        self.assertEqual(job["passwordFile"], "")
        self.assertEqual(job["passwordCommand"], "service-secret")

    def discover(self, exec_start: str, environment: str = "") -> dict:
        properties = restic_status.parse_properties(
            f"ExecStart={{ path={exec_start.split()[0]} ; argv[]={exec_start} ; ignore_errors=no ; }}\n"
            f"Environment={environment}"
        )
        return restic_status.discovered_job("backup.service", "backup.timer", properties)

    def test_discovery_reads_settings_as_the_backup_command_sees_them(self):
        unit = f"RESTIC_REPOSITORY=/srv/unit RESTIC_PASSWORD_FILE={self.password}"
        for exec_start in (
            "/usr/bin/env RESTIC_REPOSITORY=/srv/inline /usr/bin/restic backup /home",
            "/usr/bin/env RESTIC_REPOSITORY=/srv/inline /bin/sh -c restic backup /home",
        ):
            with self.subTest(exec_start=exec_start):
                self.assertEqual(self.discover(exec_start, unit)["repository"], "/srv/inline")

        script = self.root / "backup.sh"
        scripts = {
            "/srv/first": [
                "export RESTIC_REPOSITORY=/srv/first",
                "restic backup /home",
                "export RESTIC_REPOSITORY=/srv/second",
                "export RESTIC_REPOSITORY_FILE=/srv/second-file",
                "restic copy --from-repo /srv/first",
            ],
            # The unit's own setting, then an offsite copy.
            "/srv/unit": ["restic backup /home", "export RESTIC_REPOSITORY=/srv/offsite", "restic copy"],
            "/srv/inline": ["RESTIC_REPOSITORY=/srv/inline restic backup /home", "export RESTIC_REPOSITORY_FILE=/srv/later"],
            # A function defined above the settings it runs with.
            "/srv/later": ["backup() {", "  restic backup /home", "}", "export RESTIC_REPOSITORY=/srv/later", "backup"],
            "/srv/function": [
                "function backup {", "  restic backup /home", "}", "export RESTIC_REPOSITORY=/srv/function", "backup",
            ],
        }
        for expected, lines in scripts.items():
            with self.subTest(expected=expected):
                script.write_text("\n".join(["#!/bin/bash", f"export RESTIC_PASSWORD_FILE={self.password}", *lines]))
                job = self.discover(str(script), "RESTIC_REPOSITORY=/srv/unit")
                self.assertEqual(job["repository"], expected)
                self.assertEqual(job["discoveryError"], "")

    def test_discovery_uses_the_restic_the_backup_command_names(self):
        script = self.root / "backup.sh"
        script.write_text("\n".join([
            "#!/bin/bash", f"export RESTIC_REPOSITORY_FILE={self.repository}",
            f"export RESTIC_PASSWORD_FILE={self.password}", "RESTIC=/usr/bin/restic",
            "nice -n19 ~/.local/bin/restic backup /home",
        ]))
        self.assertEqual(self.discover(str(script))["restic"], str(Path.home() / ".local/bin/restic"))
        properties = restic_status.parse_properties(
            "ExecStart={ path=/usr/bin/restic ; argv[]=restic backup /home ; ignore_errors=no ; }"
        )
        job = restic_status.discovered_job("backup.service", "backup.timer", properties)
        self.assertEqual(job["restic"], "/usr/bin/restic")

    def test_assignments_follow_commands_in_scripts_and_shell_operands(self):
        unit = "RESTIC_REPOSITORY=/srv/old RESTIC_PASSWORD_COMMAND=lookup"
        script = self.root / "backup.sh"
        for body in (
            'export RESTIC_REPOSITORY="/srv/new; repo"; restic backup /home; export RESTIC_REPOSITORY=/srv/after',
            'ROOT="/srv/new; repo" && export RESTIC_REPOSITORY="$ROOT" && restic backup /home',
            'export ROOT="/srv/new; repo" && export RESTIC_REPOSITORY="$ROOT" && restic backup /home',
            'unset ROOT && ROOT="/srv/new; repo" && export ROOT && export RESTIC_REPOSITORY="$ROOT"; restic backup /home',
            'export RESTIC_REPOSITORY="/srv/new; repo" RESTIC_PASSWORD_COMMAND=lookup\nrestic backup /home',
            'sh -c \'export RESTIC_REPOSITORY="/srv/new; repo"; restic backup /home\'',
            'export RESTIC_REPOSITORY=/srv/first\nsave() {\n  restic backup /home\n}\n'
            'export RESTIC_REPOSITORY="/srv/new; repo"; save; export RESTIC_REPOSITORY=/srv/after',
            'save() {\n  restic backup /home\n}\n'
            'RESTIC_REPOSITORY="/srv/new; repo" save; export RESTIC_REPOSITORY=/srv/after',
        ):
            with self.subTest(body=body):
                script.write_text("#!/bin/sh\n" + body)
                job = self.discover(str(script), unit)
                self.assertEqual(job["discoveryError"], "")
                self.assertEqual(job["repository"], "/srv/new; repo")
        for command in (
            '/bin/sh -c export RESTIC_REPOSITORY="/srv/new;  repo"; restic backup /home',
            """/bin/sh -c 'export RESTIC_REPOSITORY="/srv/new;  repo"; restic backup /home'""",
            '/usr/bin/restic --repo "/srv/new;  repo" backup /home',
        ):
            with self.subTest(command=command):
                self.assertEqual(self.discover(command, unit)["repository"], "/srv/new;  repo")

    def test_separate_wrappers_do_not_share_assignments(self):
        setup = self.root / "prepare"
        backup = self.root / "backup"
        setup.write_text("#!/bin/sh\nexport RESTIC_REPOSITORY=/srv/unrelated\n")
        backup.write_text("#!/bin/sh\nrestic backup /home\n")
        unit = "RESTIC_REPOSITORY=/srv/unit RESTIC_PASSWORD_COMMAND=lookup"
        self.assertEqual(self.discover(f"/bin/sh -c {setup} && {backup}", unit)["repository"], "/srv/unit")
        self.assertEqual(self.discover(
            f"/bin/sh -c {setup}; export RESTIC_REPOSITORY=/srv/new; {backup}", unit,
        )["repository"], "/srv/new")
        self.assertEqual(self.discover(
            f"/bin/sh -c 'exec /bin/bash {backup}'", unit,
        )["repository"], "/srv/unit")

    def test_setup_functions_apply_at_the_call_and_keep_locals_private(self):
        script = self.root / "backup.sh"
        unit = "RESTIC_REPOSITORY=/srv/unit RESTIC_PASSWORD_COMMAND=lookup"
        setup = "configure() {\n  export RESTIC_REPOSITORY=/srv/func\n}\n"
        for body, expected in (
            ("configure\nrestic backup /home", "/srv/func"),
            ("run() {\n  restic backup /home\n}\nconfigure\nrun", "/srv/func"),
            ("save() { restic backup /home; }\nconfigure; save", "/srv/func"),
            ("configure; export RESTIC_REPOSITORY=/srv/new; restic backup /home", "/srv/new"),
            ("restic backup /home; configure", "/srv/unit"),
            ("private() { local RESTIC_REPOSITORY=/srv/local; }\nprivate; restic backup /home", "/srv/unit"),
        ):
            with self.subTest(body=body):
                script.write_text("#!/bin/bash\n" + setup + body)
                self.assertEqual(self.discover(str(script), unit)["repository"], expected)

    def test_conditional_assignments_do_not_guess_which_repository_was_used(self):
        script = self.root / "backup.sh"
        unit = "RESTIC_REPOSITORY=/srv/unit RESTIC_PASSWORD_COMMAND=lookup"
        for body in (
            '[ -n "$RESTIC_REPOSITORY" ] || export RESTIC_REPOSITORY=/srv/fallback',
            "prepare && export RESTIC_REPOSITORY=/srv/new",
            "prepare && export ROOT=/srv && export RESTIC_REPOSITORY=/srv/new",
            "if check; then export RESTIC_REPOSITORY=/srv/new; fi",
            "if check; then true; else readonly RESTIC_REPOSITORY=/new; fi",
            "for i in $ITEMS; do declare -x RESTIC_REPOSITORY=/new; done",
            'case "$MODE" in\n a) export RESTIC_REPOSITORY=/a ;;\n b) export RESTIC_REPOSITORY=/b ;;\nesac',
        ):
            with self.subTest(body=body):
                script.write_text("#!/bin/bash\n" + body + "\nrestic backup /home")
                job = self.discover(str(script), unit)
                self.assertEqual(job["repository"], "")
                self.assertIn("RESTIC_REPOSITORY", job["discoveryError"])
                script.write_text("#!/bin/bash\n" + body + "\nrestic -r /known backup /home")
                self.assertEqual(self.discover(str(script), unit)["repository"], "/known")

    def test_text_passed_to_other_commands_does_not_change_later_settings(self):
        script = self.root / "backup.sh"
        unit = "RESTIC_REPOSITORY=/srv/unit RESTIC_PASSWORD_COMMAND=lookup"
        export = "export RESTIC_REPOSITORY=/srv/new\n"
        backup = "restic backup /home\n"
        for body in (
            "cat <<EOF\nif you see this, call for help\nEOF\n" + export + backup,
            "cat <<-'EOF' >/tmp/help\n\twhile it runs\n\tEOF\n" + export + backup,
            'text="$(cat <<EOF\nif you see this\nEOF\n)"\n' + export + backup,
            export + 'cat > "$CONFIG" <<"EOF"\nRESTIC_REPOSITORY=/srv/text\nEOF\n' + backup,
            "help() {\n  cat <<EOF\nrestic -r /srv/text backup /home\nEOF\n}\n" + export + "help\n" + backup,
            "# cat <<EOF\n" + export + backup + "cat <<EOF\ndone\nEOF",
            "bash <<'EOF'\n" + export + backup + "EOF",
            "size=$((1 << 3))\n" + export + backup,
            "df | awk '{\n  if ($5 > 90) {\n    print\n  }\n}'\n" + export + backup,
            "python3 -c '\nfor line in open(\"log\"):\n  print(line)\n'\n" + export + backup,
            'echo "\nDon\'t stop this\nif you can avoid it\n"\n' + export + backup,
            "sh -c '\n" + export + backup + "'",
        ):
            with self.subTest(body=body):
                script.write_text("#!/bin/bash\n" + body)
                job = self.discover(str(script), unit)
                self.assertEqual(job["discoveryError"], "")
                self.assertEqual(job["repository"], "/srv/new")

        # Quoted text does not close a branch that was open around it.
        script.write_text("#!/bin/bash\nif check; then\n  awk '\n  if (x) y\n'\n  " + export + "fi\n" + backup)
        self.assertIn("RESTIC_REPOSITORY", self.discover(str(script), unit)["discoveryError"])

    def test_shell_command_preserves_quoted_prefix_and_ignores_comments(self):
        for argv in (
            "/bin/sh -c # don't skip\nrestic backup /home",
            "/bin/sh -c restic backup /home # John's files",
            "/bin/bash -euoc pipefail restic backup /home",
        ):
            with self.subTest(argv=argv):
                self.assertIsNotNone(restic_status.exec_backup(argv.split()[0], argv))
        job = self.discover('/usr/bin/env RESTIC_REPOSITORY="/srv/a b" /bin/sh -c restic backup /home')
        self.assertEqual(job["repository"], "/srv/a b")

    def test_wrapper_declarations_and_unset_replace_earlier_sources(self):
        script = self.root / "backup.sh"
        unit = "RESTIC_REPOSITORY_FILE=/old/repo RESTIC_REPOSITORY=/old RESTIC_PASSWORD_COMMAND=lookup"
        for body in (
            "readonly RESTIC_REPOSITORY=/new; restic backup /home",
            "declare -x RESTIC_REPOSITORY=/new; restic backup /home",
            "save() {\n  local RESTIC_REPOSITORY=/new\n  restic backup /home\n}\nsave",
            "save()\n{\n  {\n    true\n  }\n  restic backup /home\n}\nexport RESTIC_REPOSITORY=/new\nsave",
        ):
            with self.subTest(body=body):
                script.write_text("#!/bin/bash\nunset RESTIC_REPOSITORY_FILE\n" + body)
                job = self.discover(str(script), unit)
                self.assertEqual(job["repositoryFile"], "")
                self.assertEqual(job["repository"], "/new")

    def test_command_substitutions_cannot_hide_later_backup_flags(self):
        for value in ("$(echo foo)", "$(echo $(hostname) | cut -b1)", "`echo foo`"):
            with self.subTest(value=value):
                command = "restic backup --exclude=" + value
                self.assertIsNone(restic_status.script_backup(command + " --dry-run /home"))
                _, _, flags = restic_status.script_backup(command + " --tag prod /home")
                self.assertEqual(flags["--tag"], "prod")
        script = self.root / "backup.sh"
        script.write_text("#!/bin/bash\nrestic --repo=$(get_repo) backup /home")
        job = self.discover(str(script), "RESTIC_REPOSITORY=/old RESTIC_PASSWORD_COMMAND=lookup")
        self.assertIn("RESTIC_REPOSITORY", job["discoveryError"])

    def test_a_backup_whose_output_is_captured_is_found_with_its_settings(self):
        script = self.root / "backup.sh"
        unit = "RESTIC_REPOSITORY=/srv/unit RESTIC_PASSWORD_COMMAND=lookup"
        export = "export RESTIC_REPOSITORY=/srv/new; "
        for body, repository in (
            ("log=$(restic backup --tag prod /home 2>&1)", "/srv/unit"),
            ('log="$(restic backup --tag prod "$HOME" 2>&1)"', "/srv/unit"),
            ("log=`restic backup --tag prod /home`", "/srv/unit"),
            (export + "if ! log=$(restic backup --tag prod /home); then exit 1; fi", "/srv/new"),
            (export + 'echo "$(date): $(restic backup --tag prod --host $(hostname) /home)"', "/srv/new"),
            ("log=$(restic backup --tag prod /home); export RESTIC_REPOSITORY=/srv/offsite", "/srv/unit"),
            ("log=$(" + export + "restic backup --tag prod /home)", "/srv/new"),
            ("save() {\n  log=$(restic backup --tag prod /home)\n}\n" + export + "save", "/srv/new"),
            ("save() {\n  restic backup --tag prod /home\n}\n" + export + "log=$(save)", "/srv/new"),
            ("save() {\n  restic backup --tag prod /home\n}\nnow=$(date)\n" + export + "save", "/srv/new"),
            ("sh -c '" + export + "log=$(restic backup --tag prod /home)'", "/srv/new"),
        ):
            with self.subTest(body=body):
                script.write_text("#!/bin/bash\n" + body)
                job = self.discover(str(script), unit)
                self.assertEqual(job["discoveryError"], "")
                self.assertEqual((job["repository"], job["tag"]), (repository, "prod"))

        script.write_text("#!/bin/bash\nrestic backup --tag prod /home")
        self.assertEqual(self.discover(f"/bin/sh -c log=$({script})", unit)["tag"], "prod")
        for body in ("log=$(restic backup --dry-run /home)", "# log=$(restic backup /home)", "log=$(restic check)"):
            with self.subTest(body=body):
                self.assertIsNone(restic_status.script_backup(body))

    def test_unresolved_assignments_cannot_reuse_earlier_values_or_session_defaults(self):
        script = self.root / "backup.sh"
        unit = "RESTIC_REPOSITORY=/srv/old RESTIC_PASSWORD_COMMAND=lookup"
        for statement, option, missing in (
            ("export RESTIC_REPOSITORY=$(current_repo)", "", "RESTIC_REPOSITORY"),
            ("RESTIC_REPOSITORY=`cat /repo`", "", "RESTIC_REPOSITORY"),
            ("if true; then export RESTIC_REPOSITORY=$(current_repo); fi", "", "RESTIC_REPOSITORY"),
            ("export RESTIC_REPOSITORY_FILE=$(repo_file)", "", "RESTIC_REPOSITORY"),
            ('RESTIC_PASSWORD_COMMAND="$MISSING_RESTIC_TEST_CMD"', "", "RESTIC_PASSWORD"),
            ('TAG=old; TAG=$(hostname)', '--tag "$TAG"', "all backup tags"),
            ('TAG=old; TAG=$(hostname)', '--tag "${TAG:-default}"', "all backup tags"),
        ):
            with self.subTest(statement=statement), patch.dict(os.environ, {"RESTIC_REPOSITORY": "/session"}):
                script.write_text(f"#!/bin/bash\n{statement}; restic backup {option} /home")
                job = self.discover(str(script), unit)
                self.assertIn(missing, job["discoveryError"])

    def test_session_settings_apply_only_to_jobs_that_declare_none(self):
        session = {"RESTIC_REPOSITORY_FILE": str(self.repository), "RESTIC_PASSWORD_COMMAND": "session-secret"}
        with patch.dict(os.environ, session):
            job = self.discover("/usr/bin/restic backup /home", "RESTIC_REPOSITORY=/srv/unit")

        self.assertEqual(job["repositoryFile"], "")
        self.assertEqual(job["repository"], "/srv/unit")
        self.assertEqual(job["passwordFile"], "")
        self.assertEqual(job["passwordCommand"], "session-secret")

    def test_discovery_reads_the_password_file_shorthand(self):
        properties = restic_status.parse_properties(
            f"ExecStart={{ path=/usr/bin/restic ; argv[]=/usr/bin/restic -r /srv/repo -p {self.password}"
            " backup /home ; ignore_errors=no ; }"
        )
        with patch.dict(os.environ, {"RESTIC_PASSWORD_FILE": "/srv/session-password"}):
            job = restic_status.discovered_job("backup.service", "backup.timer", properties)

        self.assertEqual(job["repository"], "/srv/repo")
        self.assertEqual(job["passwordFile"], str(self.password))
        self.assertEqual(job["passwordCommand"], "")

    def test_attached_short_flags_override_the_environment_on_either_side_of_backup(self):
        unit = "RESTIC_REPOSITORY=/srv/other RESTIC_PASSWORD_FILE=/other/password"
        for options in ("-r/srv/repo -p/keys/pw", "-r=/srv/repo -p=/keys/pw", "-qr/srv/repo -vp/keys/pw"):
            for args in (f"{options} backup", f"backup {options}"):
                with self.subTest(args=args):
                    job = self.discover(f"/usr/bin/restic {args} /home", unit)
                    self.assertEqual(job["repository"], "/srv/repo")
                    self.assertEqual(job["passwordFile"], "/keys/pw")

    def test_repeated_tags_require_all_tags_on_the_same_snapshot(self):
        script = self.discovery_script()
        script.write_text(script.read_text().replace(
            '"$RESTIC" backup', 'JOB_TAG=home\n"$RESTIC" backup --tag=shared,work --tag "$JOB_TAG"'
        ))
        config = self.root / "missing.json"
        runner = DiscoveryRunner(script)
        self.collect(runner, config_path=config)
        for subcommand in ("snapshots", "stats"):
            command = next(cmd for cmd, _ in runner.calls if subcommand in cmd)
            self.assertEqual([arg for arg in command if arg.startswith("--tag")], ["--tag=shared,work,home,documents"])
        [cached] = restic_status.load_discovery_cache(restic_status.discovery_cache_file(self.cache, config))
        self.assertEqual(cached["tag"], "shared,work,home,documents")

    def test_unresolved_flags_do_not_fall_back_to_another_repository_or_fewer_tags(self):
        unit = "RESTIC_REPOSITORY=/srv/other RESTIC_PASSWORD_FILE=/keys/pw"
        for options in ("-r$MISSING_RESTIC_TEST_REPO", "--tag shared --tag=$MISSING_RESTIC_TEST_TAG"):
            with self.subTest(options=options):
                job = self.discover(f"/usr/bin/restic backup {options} /home", unit)
                with self.assertRaises(restic_status.RepositoryUnavailable):
                    restic_status.restic_base(job, self.config, self.cache)
                self.assertTrue(job["discoveryError"])

    def test_unresolved_tag_and_untagged_job_never_share_repository_cache(self):
        config = self.root / "missing.json"
        script = self.discovery_script()
        original = script.read_text()
        for tag, expected in (("", "healthy"), ("--tag $MISSING_RESTIC_TEST_TAG", "attention"), ("", "healthy")):
            with self.subTest(tag=tag):
                script.write_text(original.replace("--tag documents", tag))
                runner = DiscoveryRunner(script)
                report = self.collect(runner, config_path=config)
                self.assertEqual(report["overallStatus"], expected)
                self.assertEqual(any("snapshots" in cmd for cmd, _ in runner.calls), not tag)
                if tag:
                    self.assertIn("all backup tags", report["jobs"][0]["statusText"])

    def test_discovery_prefers_files_over_repository_url_and_password_command(self):
        environment = self.root / "restic.env"
        environment.write_text(
            f"RESTIC_REPOSITORY_FILE={self.repository}\nRESTIC_REPOSITORY=rclone:remote:other\n"
            f"RESTIC_PASSWORD_FILE={self.password}\nRESTIC_PASSWORD_COMMAND=false\n"
        )
        properties = restic_status.parse_properties("\n".join([
            "ExecStart={ path=/usr/bin/restic ; argv[]=/usr/bin/restic backup /home ; ignore_errors=no ; }",
            f"EnvironmentFiles={environment} (ignore_errors=no)",
        ]))
        job = restic_status.discovered_job("backup.service", "backup.timer", properties)

        self.assertEqual(
            restic_status.restic_command(job, "/usr/bin/restic", self.root)[4:],
            ["--repository-file", str(self.repository), "--password-file", str(self.password)],
        )
        with patch.dict(os.environ, RESTIC_REPOSITORY="/elsewhere", RESTIC_PASSWORD_COMMAND="false"):
            env = restic_status.restic_environment(job)
        self.assertNotIn("RESTIC_REPOSITORY", env)
        self.assertNotIn("RESTIC_PASSWORD_COMMAND", env)

    def test_discovery_reads_repo_and_password_command_flags(self):
        properties = restic_status.parse_properties(
            "ExecStart={ path=/usr/bin/restic ; argv[]=/usr/bin/restic -r sftp:host:/srv/restic"
            " --password-command pass-show backup /home ; ignore_errors=no ; }"
        )
        job = restic_status.discovered_job("backup.service", "backup.timer", properties)

        self.assertEqual(job["discoveryError"], "")
        self.assertEqual(job["repository"], "sftp:host:/srv/restic")
        self.assertEqual(job["passwordCommand"], "pass-show")

    def test_discovery_without_credentials_names_both_alternatives(self):
        properties = restic_status.parse_properties(
            "ExecStart={ path=/usr/bin/restic ; argv[]=/usr/bin/restic backup /home ; ignore_errors=no ; }"
        )
        job = restic_status.discovered_job("backup.service", "backup.timer", properties)

        self.assertIn("RESTIC_REPOSITORY_FILE or RESTIC_REPOSITORY", job["discoveryError"])
        self.assertIn("RESTIC_PASSWORD_FILE or RESTIC_PASSWORD_COMMAND", job["discoveryError"])

    def test_effective_environment_preserves_drop_ins_and_environment_file_resets(self):
        old_environment = self.root / "old.env"
        old_environment.write_text("RESTIC_REPOSITORY_FILE=/old/file-repo\n")
        fragment = self.root / "backup.service"
        fragment.write_text(f"[Service]\nEnvironment=RESTIC_REPOSITORY_FILE=/old/base-repo\nEnvironmentFile={old_environment}\n")
        properties = {
            "FragmentPath": str(fragment),
            "ExecStart": "{ path=/usr/bin/restic ; argv[]=/usr/bin/restic backup /home ; ignore_errors=no ; }",
            "Environment": f"RESTIC_REPOSITORY_FILE={self.repository} RESTIC_PASSWORD_FILE={self.password}",
            "EnvironmentFiles": "",
        }
        job = restic_status.discovered_job("backup.service", "backup.timer", properties)
        self.assertEqual(job["repositoryFile"], str(self.repository))
        self.assertEqual(job["passwordFile"], str(self.password))
        self.assertEqual(job["discoveryError"], "")

    def test_discovery_failure_uses_last_discovered_jobs(self):
        config = self.root / "missing.json"
        self.collect(
            DiscoveryRunner(self.discovery_script()),
            config_path=config,
        )
        failed_runner = DiscoveryRunner(self.discovery_script(), list_error=True)

        report = self.collect(failed_runner, config_path=config)

        self.assertEqual(report["overallStatus"], "unknown")
        self.assertEqual(report["config"]["status"], "degraded")
        self.assertEqual(report["config"]["source"], "systemd")
        self.assertIn("Could not list user timers", report["config"]["error"])
        self.assertEqual(len(report["jobs"]), 1)
        self.assertEqual(report["jobs"][0]["id"], "restic-documents")
        self.assertEqual(report["jobs"][0]["source"], "systemd-cache")

    def test_unchanged_discovery_cache_is_not_rewritten(self):
        config = self.root / "missing.json"
        runner = DiscoveryRunner(self.discovery_script())
        self.collect(runner, config_path=config)
        cache = restic_status.discovery_cache_file(self.cache, config)
        inode = cache.stat().st_ino

        self.collect(DiscoveryRunner(runner.script), config_path=config)

        self.assertEqual(cache.stat().st_ino, inode)

    def test_cache_key_is_unchanged_for_file_based_jobs(self):
        job = {
            "repositoryFile": "/repo", "repository": "", "passwordFile": "/password",
            "passwordCommand": "", "restic": "restic", "tag": "",
        }
        before = hashlib.sha256(json.dumps({
            "repositoryFile": "/repo", "passwordFile": "/password", "restic": "restic", "tag": "",
        }, sort_keys=True).encode()).hexdigest()

        self.assertEqual(restic_status.cache_key(job), before)
        self.assertNotEqual(restic_status.cache_key({**job, "passwordCommand": "pass"}), before)

    def test_discovery_cache_without_credential_alternatives_is_ignored(self):
        config = self.root / "missing.json"
        self.collect(DiscoveryRunner(self.discovery_script()), config_path=config)
        cache = restic_status.discovery_cache_file(self.cache, config)
        payload = json.loads(cache.read_text(encoding="utf-8"))
        for job in payload["jobs"]:
            del job["repository"], job["passwordCommand"]
        payload["schemaVersion"] = 1
        cache.write_text(json.dumps(payload), encoding="utf-8")

        self.assertIsNone(restic_status.load_discovery_cache(cache))

    def test_empty_discovery_preserves_nonempty_cache_without_merging_it(self):
        config = self.root / "missing.json"
        script = self.discovery_script()
        self.collect(DiscoveryRunner(script), config_path=config)

        empty = self.collect(
            DiscoveryRunner(script, empty_shows=True),
            config_path=config,
        )
        recovered = self.collect(
            DiscoveryRunner(script, list_error=True),
            config_path=config,
        )

        self.assertEqual(empty["jobs"], [])
        self.assertEqual(recovered["jobs"][0]["id"], "restic-documents")
        self.assertEqual(recovered["jobs"][0]["source"], "systemd-cache")

    def test_per_service_show_failure_reuses_cached_discovery(self):
        config = self.root / "missing.json"
        script = self.discovery_script()
        self.collect(DiscoveryRunner(script), config_path=config)

        report = self.collect(
            DiscoveryRunner(script, show_error=True),
            config_path=config,
        )

        self.assertEqual(len(report["jobs"]), 1)
        self.assertEqual(report["jobs"][0]["id"], "restic-documents")
        self.assertEqual(report["jobs"][0]["source"], "systemd-cache")
        self.assertEqual(report["config"]["status"], "degraded")
        self.assertIn("restic-documents.service", report["config"]["error"])

        recovered = self.collect(
            DiscoveryRunner(script, list_error=True),
            config_path=config,
        )
        self.assertEqual(recovered["jobs"][0]["id"], "restic-documents")
        self.assertEqual(recovered["jobs"][0]["source"], "systemd-cache")

    def test_failed_custom_timer_lookup_reuses_its_cached_service(self):
        config = self.root / "missing.json"
        script = self.discovery_script()
        self.collect(DiscoveryRunner(script, timer="nightly.timer"), config_path=config)

        failed = self.collect(
            DiscoveryRunner(script, timer="nightly.timer", trigger_error=True), config_path=config,
        )

        self.assertEqual(failed["config"]["status"], "degraded")
        self.assertIn("nightly.timer", failed["config"]["error"])
        self.assertEqual([job["id"] for job in failed["jobs"]], ["restic-documents"])
        self.assertEqual(failed["jobs"][0]["source"], "systemd-cache")
        self.assertEqual(failed["jobs"][0]["timer"]["unit"], "nightly.timer")
        cached = restic_status.load_discovery_cache(restic_status.discovery_cache_file(self.cache, config))
        self.assertEqual(cached[0]["service"], "restic-documents.service")

        recovered = self.collect(DiscoveryRunner(script, timer="nightly.timer"), config_path=config)
        self.assertEqual(recovered["config"]["status"], "discovered")
        self.assertEqual(recovered["overallStatus"], "healthy")

    def test_discovery_requires_a_restic_backup_invocation(self):
        direct_backup = (
            "{ path=/usr/bin/restic ; argv[]=/usr/bin/restic backup /home ; "
            "ignore_errors=no ; }"
        )
        flagged_backup = (
            "{ path=/usr/bin/restic ; argv[]=/usr/bin/restic --repo /tmp/repo "
            "--verbose backup /home ; ignore_errors=no ; }"
        )
        prune = (
            "{ path=/usr/bin/restic ; argv[]=/usr/bin/restic prune ; "
            "ignore_errors=no ; }"
        )
        multiple_commands = " ; ".join(
            (
                "{ path=/usr/bin/true ; argv[]=/usr/bin/true ; ignore_errors=no ; }",
                "{ path=/usr/bin/restic ; argv[]=/usr/bin/restic backup /home ; "
                "ignore_errors=no ; }",
            )
        )
        shell_command = (
            "{ path=/bin/bash ; "
            "argv[]=/bin/bash -c restic backup /home ; "
            "ignore_errors=no ; }"
        )

        cases = [
            (direct_backup, "", True),
            (flagged_backup, "", True),
            (multiple_commands, "", True),
            (shell_command, "", True),
            ("", '"$RESTIC" backup --tag home /home', True),
            ("", "/bin/bash -c 'restic backup /home'", True),
            ("", "/bin/bash -lc 'exec nice -n19 restic backup /home'", True),
            ("", "/bin/bash -O extglob -c 'restic backup /home'", True),
            ("", "/bin/bash -euo pipefail -c 'restic backup /home'", True),
            ("", "/bin/bash -oe pipefail -c 'restic backup /home'", True),
            ("", "/bin/bash -euoc pipefail 'restic backup /home'", True),
            ("", "/bin/bash -oo errexit pipefail -c 'restic backup /home'", True),
            ("", "nice -n19 restic backup /home", True),
            ("", "nice -n 19 restic backup /home", True),
            ("", "ionice -c3 restic backup /home", True),
            ("", "chrt -i 0 restic backup /home", True),
            ("", "timeout 3600 restic backup /home", True),
            ("", "timeout --signal TERM 3600 restic backup /home", True),
            ("", "flock -n /tmp/restic.lock restic backup /home", True),
            ("", "flock --timeout 5 /tmp/restic.lock restic backup /home", True),
            ("", "systemd-inhibit --what=sleep restic backup /home", True),
            ("", "systemd-inhibit --what sleep restic backup /home", True),
            ("", "restic --verbose=2 backup /home", True),
            ("", "restic --stuck-request-timeout 10m backup /home", True),
            ("", "restic --http-user-agent agent backup /home", True),
            ("", "restic --insecure-no-password backup /home", True),
            ("", "restic backup --dry-run=false /home", True),
            ("", "restic backup -qn=false /home", True),
            ("", "restic backup -n --dry-run=0 /home", True),
            ("", "restic backup -en -Hname --exclude -n --tag --dry-run /home", True),
            ("", "restic backup -rnas:/repo -p/new/password /home", True),
            ("", "restic backup /home -- -n", True),
            ("", "restic backup --dry-run /home\nrestic backup /home", True),
            ("", "until restic backup /home; do sleep 60; done", True),
            ("", "while ! nice restic backup /home\ndo\n  sleep 60\ndone", True),
            ("", "until log=$(restic backup /home); do sleep 60; done", True),
            ("", "until restic unlock; do sleep 60; done", False),
            (prune, "", False),
            ("", "# restic backup\n/usr/bin/restic prune", False),
            (
                "{ path=/tmp/backup-prune.sh ; argv[]=/tmp/backup-prune.sh ; "
                "ignore_errors=no ; }",
                "/usr/bin/restic prune",
                False,
            ),
            ("", "/usr/bin/restic forget --tag backup", False),
            ("", "restic backup --dry-run /home", False),
            ("", "restic backup -n /home", False),
            ("", "restic backup -qn /home", False),
            ("", "restic backup -nx /home", False),
            ("", "restic backup -n=true /home", False),
            ("", "restic backup --dry-run=1 /home", False),
            ("", "restic backup --dry-run=True /home", False),
            ("", "restic backup --dry-run=false -n=T /home", False),
            ("", "restic backup --help", False),
            ("", "/bin/bash -c 'restic backup -n /home'", False),
            ("", 'echo "restic backup"', False),
            ("", "/bin/bash -c 'restic prune --tag backup'", False),
            ("", "/bin/bash -c 'echo restic backup'", False),
            ("", "/bin/bash -c \"bash -c 'restic backup /home'\"", False),
            ("", "flock /tmp/restic.lock -c 'restic backup /home'", False),
        ]

        for exec_text, script_text, expected in cases:
            with self.subTest(exec_text=exec_text, script_text=script_text):
                with patch.object(restic_status, "read_wrapper_script", return_value=script_text):
                    found = any(restic_status.exec_backup(path, argv)
                                for path, argv in restic_status.exec_entries(exec_text))
                self.assertEqual(found or restic_status.script_backup(script_text) is not None, expected)

    def test_uninspectable_new_units_do_not_degrade_known_jobs(self):
        script = self.discovery_script()
        self.collect(DiscoveryRunner(script))
        unrelated = self.root / "unrelated.sh"
        for broken in ("missing", "invalid-encoding", "oversized", "service-error", "timer-error"):
            with self.subTest(broken=broken):
                unrelated.unlink(missing_ok=True)
                if broken == "invalid-encoding":
                    unrelated.write_bytes(b"#!/bin/sh\n\xff")
                elif broken == "oversized":
                    unrelated.write_bytes(b"#!/bin/sh\n" + b"x" * 1_048_576)
                runner = DiscoveryRunner(script)
                run = runner.run

                def fail_unrelated(command, *, timeout, env=None):
                    if "systemd-tmpfiles-clean.timer" in command and "Triggers" in command and broken == "timer-error":
                        return subprocess.CompletedProcess(command, 1, "", "Failed to get timer properties")
                    if "systemd-tmpfiles-clean.service" in command and "Description" in command:
                        if broken == "service-error":
                            return subprocess.CompletedProcess(command, 1, "", "Failed to get properties")
                        output = f"ExecStart={{ path={unrelated} ; argv[]={unrelated} ; ignore_errors=no ; }}\n"
                        return subprocess.CompletedProcess(command, 0, output, "")
                    return run(command, timeout=timeout, env=env)

                runner.run = fail_unrelated
                for _ in range(2):
                    report = self.collect(runner)
                    self.assertEqual(report["config"]["status"], "ready")
                    self.assertEqual(report["config"]["error"], "")
                    self.assertEqual(report["overallStatus"], "healthy")
                    self.assertEqual([job["id"] for job in report["jobs"]], ["home", "restic-documents"])

    def test_uninspectable_unit_without_cached_discovery_is_ignored(self):
        report = self.collect(DiscoveryRunner(self.root / "missing-executable"))
        self.assertEqual(report["config"]["status"], "ready")
        self.assertEqual(report["config"]["error"], "")
        self.assertEqual(report["overallStatus"], "healthy")
        self.assertEqual([job["id"] for job in report["jobs"]], ["home"])

    def test_cached_unit_timeouts_reuse_discovery_without_naming_unrelated_failures(self):
        script = self.discovery_script()
        self.collect(DiscoveryRunner(script))
        for unit, prop in (("restic-documents.service", "Description"), ("restic-documents.timer", "Triggers")):
            with self.subTest(unit=unit):
                runner = DiscoveryRunner(script)
                run = runner.run

                def time_out(command, *, timeout, env=None):
                    if (unit in command and prop in command) or "systemd-tmpfiles-clean.service" in command:
                        raise subprocess.TimeoutExpired(command, timeout)
                    return run(command, timeout=timeout, env=env)

                runner.run = time_out
                report = self.collect(runner)
                self.assertEqual(report["config"]["status"], "degraded")
                self.assertEqual(report["config"]["error"], f"Could not inspect {unit}, using cached discovery")
                self.assertEqual(report["overallStatus"], "unknown")
                self.assertEqual([job["id"] for job in report["jobs"]], ["home", "restic-documents"])
                self.assertEqual(report["jobs"][1]["source"], "systemd-cache")

    def test_missing_or_unreadable_wrapper_retains_cached_job(self):
        for broken in ("missing", "invalid-encoding", "oversized"):
            with self.subTest(broken=broken):
                script = self.discovery_script()
                before = self.collect(DiscoveryRunner(script))
                if broken == "missing":
                    script.unlink()
                elif broken == "invalid-encoding":
                    script.write_bytes(b"#!/bin/sh\n\xff")
                else:
                    script.write_bytes(b"#!/bin/sh\n" + b"x" * 1_048_576)
                report = self.collect(DiscoveryRunner(script))
                self.assertEqual([job["id"] for job in report["jobs"]], [job["id"] for job in before["jobs"]])
                self.assertEqual(report["overallStatus"], "unknown")
                self.assertEqual(report["config"]["status"], "degraded")
                self.assertIn("restic-documents.service", report["config"]["error"])
                self.assertEqual(report["jobs"][1]["source"], "systemd-cache")
                recovered = self.collect(DiscoveryRunner(self.discovery_script()))
                self.assertEqual(recovered["overallStatus"], "healthy")
                self.assertEqual(recovered["jobs"][1]["source"], "systemd")

    def test_discovery_takes_options_only_from_the_backup_command(self):
        old_options = "--repository-file /old/repo --password-file /old/password --tag old"
        prefixes = [
            f"# Previous command: restic backup {old_options} /home",
            f"restic forget {old_options}",
            f'echo "restic backup {old_options} /home"',
        ]
        commands = [
            '"$RESTIC" backup --tag="current tag" /home',
            '"$RESTIC" --repository-file "$RESTIC_REPOSITORY_FILE" backup '
            '--password-file="$RESTIC_PASSWORD_FILE" --tag "current tag" /home',
        ]
        script = self.discovery_script()
        assignments = script.read_text().rsplit("\n", 1)[0]
        for prefix in prefixes:
            for command in commands:
                with self.subTest(prefix=prefix, command=command):
                    script.write_text("\n".join([assignments, prefix, command]))
                    job = self.discover(str(script))
                    self.assertEqual(job["repositoryFile"], str(self.repository))
                    self.assertEqual(job["passwordFile"], str(self.password))
                    self.assertEqual(job["tag"], "current tag")
                    self.assertEqual(job["discoveryError"], "")

    def test_wrapper_inspection_does_not_read_restic_option_paths(self):
        argv = " ".join(
            (
                "/usr/bin/restic backup",
                "--password-file",
                str(self.password),
                "--repository-file",
                str(self.repository),
                "/home/test",
            )
        )

        with patch.object(restic_status, "read_wrapper_script") as read_script:
            self.assertIsNotNone(restic_status.exec_backup("/usr/bin/restic", argv))

        read_script.assert_not_called()

    def test_shell_wrappers_are_found_after_options_and_setup_commands(self):
        script = self.discovery_script()
        # systemctl show prints argv unquoted, joined with spaces.
        for argv in (
            f"/bin/sh -c {script}",
            f"/bin/sh -c set -e; {script}",
            f"/bin/sh -c cd /home && {script}",
            f"/bin/sh -c if [ -d /tmp ]; then {script}; fi",
            f"/bin/bash -o pipefail {script}",
            f"/bin/bash -euo pipefail {script}",
            f"/bin/bash -oe pipefail -- {script}",
        ):
            with self.subTest(argv=argv):
                self.assertIsNotNone(restic_status.exec_backup(argv.split()[0], argv))

        argv = "/bin/sh -c /usr/bin/true; restic backup /home"
        self.assertIsNotNone(restic_status.exec_backup("/bin/sh", argv))
        check = self.root / "check-mount.sh"
        check.write_text("#!/bin/sh\ntest -d /mnt\n")
        missing = self.root / "missing-hook.sh"
        for argv in (
            f"/bin/sh -c {check} && {script}",
            f"/bin/sh -c [ -x {missing} ] && {missing}; {script}",
        ):
            with self.subTest(argv=argv):
                self.assertIsNotNone(restic_status.exec_backup("/bin/sh", argv))

    def test_active_backup_defers_repository_refresh(self):
        self.collect(FakeRunner())
        runner = FakeRunner(active=True)
        report = self.collect(runner, force=True)
        job = report["jobs"][0]

        self.assertEqual(report["overallStatus"], "running")
        self.assertEqual(job["repository"]["status"], "deferred")
        self.assertEqual(job["repository"]["snapshotCount"], 2)
        self.assertFalse(any("snapshots" in command or "stats" in command for command, _ in runner.calls))

    def test_refresh_waits_for_every_known_service_using_the_repository(self):
        class BusyRunner(FakeRunner):
            busy = ""

            def _systemctl(self, command, unit):
                self.active = unit == self.busy
                return super()._systemctl(command, unit)

        config = json.loads(self.config.read_text())
        [home] = config["jobs"]
        home["checkService"] = "home-check.service"
        url = {key: value for key, value in home.items() if key not in {"repositoryFile", "checkService"}}
        config["jobs"] += [
            # The same repository, given as a location instead of a file.
            dict(url, id="docs", service="docs.service", timer="docs.timer", checkService="docs-check.service",
                 repository="rest:http://backup.example/home"),
            dict(url, id="other", service="other.service", timer="other.timer",
                 repository="rest:http://backup.example/other"),
        ]
        self.config.write_text(json.dumps(config))

        def states(busy: str, force: bool = True) -> list[str]:
            runner = BusyRunner()
            runner.busy = busy
            jobs = self.collect(runner, force=force)["jobs"]
            queries = sum("snapshots" in command for command, _ in runner.calls)
            result = [job["repository"]["status"] for job in jobs]
            self.assertEqual(queries, 0 if not force else result.count("ready"))
            self.assertEqual([job["repository"]["snapshotCount"] for job in jobs], [2, 2, 2])
            return result

        self.assertEqual(states(""), ["ready", "ready", "ready"])
        for busy in ("restic-home.service", "home-check.service", "docs.service", "docs-check.service"):
            with self.subTest(busy=busy):
                self.assertEqual(states(busy), ["deferred", "deferred", "ready"])
        self.assertEqual(states("other.service"), ["ready", "ready", "deferred"])
        # Cached data is still current, so nothing waits.
        self.assertEqual(states("home-check.service", force=False), ["ready", "ready", "ready"])

    def test_failed_run_is_attention_and_logs_are_redacted(self):
        report = self.collect(FakeRunner(failed=True))
        job = report["jobs"][0]

        self.assertEqual(report["overallStatus"], "attention")
        self.assertEqual(job["service"]["lastRun"]["result"], "failed")
        self.assertTrue(any(issue["code"] == "last-run-failed" for issue in job["issues"]))
        combined = " ".join(job["logTail"])
        for secret in (
            "super-secret",
            "hunter2",
            "aws-secret",
            "b2-secret",
            "bearer-secret",
        ):
            self.assertNotIn(secret, combined)
        self.assertIn("[redacted]", combined)

    def test_sensitive_assignments_and_bearer_tokens_are_redacted(self):
        message = " ".join(
            (
                "AWS_SECRET_ACCESS_KEY=aws-secret",
                "B2_ACCOUNT_KEY: b2-secret",
                "api-key=api-secret",
                "Authorization: Bearer auth-secret",
                "Bearer standalone-secret",
                "ordinary=value",
                "RCLONE_CONFIG_PASS=rclone-secret",
                "passphrase: gpg-secret",
                "AZURE_STORAGE_SAS=sas-secret",
                "bypass=true",
            )
        )

        sanitized = restic_status.sanitize(message)

        for secret in (
            "aws-secret",
            "b2-secret",
            "api-secret",
            "auth-secret",
            "standalone-secret",
            "rclone-secret",
            "gpg-secret",
            "sas-secret",
        ):
            self.assertNotIn(secret, sanitized)
        self.assertIn("ordinary=value", sanitized)
        self.assertIn("bypass=true", sanitized)
        self.assertGreaterEqual(sanitized.count("[redacted]"), 8)

    def test_credentials_nested_in_urls_quoted_fields_and_json_are_redacted(self):
        cases = {
            "GET https://s3.example.com/b?X-Amz-Signature=sig-secret&token=url-secret&part=1 failed":
                ["sig-secret", "url-secret"],
            "https://account.blob.core.windows.net/c?sv=2024&sig=sas-secret&se=1": ["sas-secret"],
            'level=error msg="connect failed password=quoted-secret retry"': ["quoted-secret"],
            '{"password":"json-secret","api_key":"json-key","status":"fine"}': ["json-secret", "json-key"],
            'Authorization: "Bearer quoted-bearer"': ["quoted-bearer"],
            '{"Authorization":"Bearer json-bearer"}': ["json-bearer"],
            'password=amp&tail"quote-tail': ["amp", "tail", "quote-tail"],
            'msg="server returned {\\"token\\":\\"escaped-secret\\"}"': ["escaped-secret"],
            'Authorization: "Token scheme-secret"': ["scheme-secret"],
            'Authorization: "Bearer first second"': ["first", "second"],
            json.dumps({"msg": json.dumps({"Authorization": "Basic first second"})}): ["first", "second"],
            "Authorization: SharedKey account:shared-secret": ["shared-secret"],
        }
        for message, secrets in cases.items():
            with self.subTest(message=message):
                sanitized = restic_status.sanitize(message)
                for secret in secrets:
                    self.assertNotIn(secret, sanitized)
                self.assertIn("[redacted]", sanitized)

        self.assertIn("&part=1 failed", restic_status.sanitize(next(iter(cases))))
        self.assertIn('"status":"fine"', restic_status.sanitize('{"password":"x","status":"fine"}'))

    def test_unescaped_url_passwords_are_redacted_whole(self):
        for password in ("sec@ret", "sec/ret", "sec?ret", "sec#ret", "s@e/c@ret", "sec:ret", 'sec"ret'):
            with self.subTest(password=password):
                self.assertEqual(
                    restic_status.sanitize(f"open rest:https://user:{password}@nas.example:8000/home failed"),
                    "open rest:https://[redacted]@nas.example:8000/home failed",
                )
        for url in ("http://user:sec/ret@nas:8000/", "http://user:sec?ret@nas/", "http://user:sec"):
            with self.subTest(url=url):
                error = f'Fatal: parsing repository location failed: parse "{url}": invalid port ":sec" after host'
                for message in (error, json.dumps({"message": error})):
                    redacted = restic_status.sanitize(message)
                    self.assertNotIn("sec", redacted)
                    self.assertNotIn("ret", redacted)
                    self.assertIn("invalid port", redacted)
        for message in ("Get http://nas:8000/user@laptop: refused", "see https://example.com/a@b and c@d",
                        '{"url":"https://nas:8000","user":"me"}'):
            with self.subTest(message=message):
                self.assertEqual(restic_status.sanitize(message), message)

    def test_redaction_does_not_rescan_the_whole_line_for_each_url(self):
        def cost(count):
            text = "a://b:c/" * count
            started = time.process_time()
            result = restic_status.sanitize(text, len(text))
            elapsed = time.process_time() - started
            self.assertEqual(result, text)
            return elapsed

        # Ten times the input costs about 10x with bounded lookahead, 100x
        # if each apparent URL scans to the end looking for a missing @.
        small = cost(2000)
        self.assertLess(small, 1)
        self.assertLess(cost(20000), 30 * small)

    def test_redaction_handles_unclosed_quoted_backslash_runs_in_linear_time(self):
        self.assertEqual(
            restic_status.sanitize(r'secret="sec \" ret"'),
            "secret=[redacted]",
        )
        hostile = 'AWS_SECRET_ACCESS_KEY="' + "\\" * 3000

        started = time.process_time()
        sanitized = restic_status.sanitize(hostile)
        elapsed = time.process_time() - started

        self.assertEqual(sanitized, "AWS_SECRET_ACCESS_KEY=[redacted]")
        self.assertLess(elapsed, 1)

    def test_credential_keys_hide_the_whole_authentication_value(self):
        for key in ("X-Auth-Token: ", "access_token=", "token: ", "secret=", "api_key="):
            for scheme in ("Bearer", "Basic", "Token"):
                with self.subTest(key=key, scheme=scheme):
                    text = restic_status.sanitize(f"{key}{scheme} private-value status=failed")
                    self.assertNotIn("private-value", text)
                    self.assertIn("[redacted]", text)
                    self.assertIn("status=failed", text)

    def test_nested_json_hides_secrets_at_each_escape_depth(self):
        for name in ("password", "token", "Authorization"):
            message = json.dumps({name: 'first "second" third\\', "status": "failed"})
            for depth in range(5):
                with self.subTest(name=name, depth=depth):
                    result = restic_status.sanitize(message, len(message) + 20)
                    for part in ("first", "second", "third"):
                        self.assertNotIn(part, result)
                    self.assertIn("[redacted]", result)
                    self.assertIn("failed", result)
                message = json.dumps({"msg": message})

    def test_redaction_preserves_json_delimiters_and_handles_long_runs_before_urls(self):
        self.assertEqual(restic_status.sanitize('{"Authorization": "Bearer first second"}'),
                         '{"Authorization": [redacted]}')
        text = "a-" * 15000 + " rest:https://user:password@example.test"
        started = time.process_time()
        self.assertEqual(restic_status.sanitize(text, len(text)), "a-" * 15000 + " rest:https://[redacted]@example.test")
        self.assertLess(time.process_time() - started, 1)

    def test_journal_redacts_whole_credentials_inside_escaped_json(self):
        for secret in ("first second third", 'first "second" third', "first,second;third", "first\\"):
            with self.subTest(secret=secret):
                message = json.dumps({"error": json.dumps({"password": secret, "status": "failed"})})
                line = json.dumps({"MESSAGE": message})
                runner = FakeRunner()
                with patch.object(runner, "run", return_value=subprocess.CompletedProcess([], 0, line, "")):
                    [redacted] = restic_status.journal_tail("test.service", 1, runner, 5)
                self.assertEqual(redacted, r'{"error": "{\"password\": [redacted], \"status\": \"failed\"}"}')

    def test_monotonic_timer_deadline_is_converted_to_wall_clock_time(self):
        self.assertAlmostEqual(
            restic_status.systemd_timespan_seconds("1d 15min 4.152112s"),
            87304.152112,
        )
        self.assertAlmostEqual(
            restic_status.systemd_timespan_seconds("87304152112"),
            87304.152112,
        )
        self.assertIsNone(restic_status.systemd_timespan_seconds("not a deadline"))

        with patch.object(restic_status.time, "clock_gettime", return_value=100):
            report = self.collect(FakeRunner(monotonic_timer="2min"))

        self.assertEqual(
            report["jobs"][0]["timer"]["nextRunAt"],
            restic_status.isoformat(NOW + timedelta(seconds=20)),
        )

    def test_journal_byte_messages_are_decoded_for_logs_and_runs(self):
        binary = b"\x1b[2Krestic: caf\xc3\xa9 \xff\x00\x7f password=secret\r\nretry failed"
        cases = [
            ("Backup failed", "Backup failed"),
            (list(binary), "[2Krestic: café \ufffd password=[redacted] retry failed"),
            (binary.decode("utf-8", errors="replace"), "[2Krestic: café \ufffd password=[redacted] retry failed"),
            (["first", "second"], "first second"),
            ([list(b"\x1b[2Kfirst"), "second"], "[2Kfirst second"),
        ]
        for message, expected in cases:
            with self.subTest(message=message):
                output = journal_entry(NOW, restic_status.UNIT_FAILED, message, result="failed")
                runner = FakeRunner()
                with patch.object(runner, "run", return_value=subprocess.CompletedProcess([], 0, output, "")):
                    tail = restic_status.journal_tail("backup.service", 10, runner, 30)
                runs = restic_status.parse_journal_runs(output)
                self.assertEqual(tail, [expected])
                self.assertEqual(runs[0]["message"], expected)
                self.assertTrue(all(character.isprintable() for character in tail[0]))

    def test_duplicate_completion_events_are_one_logical_run(self):
        runner = FakeRunner(duplicate_completion=True)
        runs = restic_status.parse_journal_runs(runner._history().stdout)
        history = restic_status.journal_history(
            "restic-home.service",
            runner,
            30,
        )

        self.assertEqual(len(runs), 1)
        self.assertNotIn("runs", history)
        self.assertEqual(history["lastRun"]["message"], "Backup deactivated")
        self.assertEqual(history["lastRun"]["durationSec"], 180)

    def test_started_service_without_completion_cannot_establish_success(self):
        started = journal_entry(NOW - timedelta(hours=1), restic_status.UNIT_STARTED,
                                "Started backup.", "interrupted")
        for service_type in ("simple", "exec", ""):
            with self.subTest(service_type=service_type):
                runner = FakeRunner(no_history=True, service_type=service_type)
                run = runner.run

                def interrupted_history(command, *, timeout, env=None):
                    if command[0] == "journalctl" and any(value.startswith("USER_UNIT=") for value in command):
                        return subprocess.CompletedProcess(command, 0, "" if "--boot=0" in command else started, "")
                    return run(command, timeout=timeout, env=env)

                runner.run = interrupted_history
                report = self.collect(runner)

                self.assertEqual(report["overallStatus"], "unknown")
                self.assertIsNone(report["jobs"][0]["service"]["lastSuccessAt"])
                self.assertIsNone(report["jobs"][0]["service"]["lastRun"])

    def test_oneshot_finished_history_survives_lost_runtime_state(self):
        class CompletedAfterFailure(RollbackRunner):
            RUNS = {
                "run1": (NOW - timedelta(hours=2), "failed", 100),
                "run2": (NOW - timedelta(hours=1), "success", 200),
            }

        for current_boot_runs in ((), ("run1", "run2")):
            with self.subTest(current_boot_runs=current_boot_runs):
                report = self.collect(CompletedAfterFailure(latest=None, current_boot_runs=current_boot_runs))
                service = report["jobs"][0]["service"]

                self.assertEqual(report["overallStatus"], "healthy")
                self.assertIsNone(service["finishedAt"])
                self.assertEqual(service["lastRun"]["invocationId"], "run2")
                self.assertEqual(service["lastRun"]["durationSec"], 120)
                self.assertEqual(service["lastSuccessAt"], restic_status.isoformat(NOW - timedelta(hours=1)))

    def test_condition_skips_cannot_replace_completed_runs(self):
        for previous in (None, "success", "failed"):
            with self.subTest(previous=previous):
                runner = FakeRunner(no_history=previous is None, failed=previous == "failed")
                history = runner._history().stdout
                skipped = journal_entry(
                    NOW, restic_status.UNIT_STARTED,
                    "Backup skipped, unmet condition check ConditionACPower=true.",
                    "run-1" if previous else "", result="done", JOB_ID="2", JOB_TYPE="start",
                )
                runner._history = lambda: subprocess.CompletedProcess([], 0, history + skipped + "\n", "")

                report = self.collect(runner)
                service = report["jobs"][0]["service"]

                self.assertEqual(report["overallStatus"], {
                    None: "unknown", "success": "healthy", "failed": "attention",
                }[previous])
                self.assertEqual(service["lastSuccessAt"],
                                 restic_status.isoformat(NOW - timedelta(hours=1)) if previous == "success" else None)
                if previous:
                    self.assertEqual(service["lastRun"]["result"], previous)
                    self.assertEqual(service["lastRun"]["finishedAt"], restic_status.isoformat(NOW - timedelta(hours=1)))
                else:
                    self.assertIsNone(service["lastRun"])

    def test_oneshot_history_recovers_start_outside_the_bounded_query(self):
        runner = FakeRunner()
        run = runner.run

        def truncated_history(command, *, timeout, env=None):
            result = run(command, timeout=timeout, env=env)
            if command[0] == "journalctl" and "--boot=0" in command and "--lines=80" in command:
                result.stdout = "\n".join(result.stdout.split("\n")[1:])
            return result

        runner.run = truncated_history
        report = self.collect(runner)

        self.assertEqual(report["overallStatus"], "healthy")
        self.assertEqual(report["jobs"][0]["service"]["lastRun"]["durationSec"], 120)

    def test_oneshot_completion_before_finished_job_is_preserved(self):
        output = "\n".join([
            journal_entry(NOW - timedelta(minutes=2), restic_status.UNIT_STARTING, "Starting backup."),
            journal_entry(NOW, restic_status.UNIT_SUCCESS, "Deactivated successfully."),
            journal_entry(NOW, restic_status.UNIT_STARTED, "Finished backup."),
        ])

        [run] = restic_status.parse_journal_runs(output, service_type="oneshot")

        self.assertEqual(run["result"], "success")
        self.assertEqual(run["finishedAt"], restic_status.isoformat(NOW))
        self.assertEqual(run["durationSec"], 120)

    def test_newer_systemd_failure_overrides_older_journal_success(self):
        state = restic_status.service_state("restic-home.service", FakeRunner(failed=True), 30)
        state.update({"activeState": "failed", "finishedAt": restic_status.isoformat(NOW - timedelta(minutes=1))})
        with patch.object(restic_status, "service_state", return_value=state):
            job = self.collect(FakeRunner())["jobs"][0]
        self.assertEqual(job["status"], "attention")
        self.assertEqual(job["service"]["lastRun"]["result"], "failed")
        self.assertEqual(job["service"]["lastRun"]["finishedAt"], state["finishedAt"])
        self.assertTrue(job["logTail"])

    def test_newer_systemd_success_overrides_older_journal_failure(self):
        state = restic_status.service_state("restic-home.service", FakeRunner(), 30)
        state["finishedAt"] = restic_status.isoformat(NOW - timedelta(minutes=1))
        with patch.object(restic_status, "service_state", return_value=state):
            job = self.collect(FakeRunner(failed=True))["jobs"][0]
        self.assertEqual(job["status"], "healthy")
        self.assertEqual(job["service"]["lastSuccessAt"], state["finishedAt"])

    def test_failure_without_a_new_main_exit_uses_unit_state_change(self):
        for finished in (None, restic_status.isoformat(NOW - timedelta(hours=2))):
            with self.subTest(finished=finished):
                state = restic_status.service_state("restic-home.service", FakeRunner(failed=True), 30)
                state.update({
                    "activeState": "failed", "finishedAt": finished,
                    "stateChangedAt": restic_status.isoformat(NOW - timedelta(minutes=1)),
                })
                with patch.object(restic_status, "service_state", return_value=state):
                    job = self.collect(FakeRunner())["jobs"][0]
                self.assertEqual(job["status"], "attention")
                self.assertEqual(job["service"]["lastRun"]["finishedAt"], state["stateChangedAt"])

    def test_systemd_failure_wins_a_timestamp_tie(self):
        state = restic_status.service_state("restic-home.service", FakeRunner(failed=True), 30)
        with patch.object(restic_status, "service_state", return_value=state):
            job = self.collect(FakeRunner())["jobs"][0]
        self.assertEqual(job["status"], "attention")

    def test_exits_the_unit_counts_as_success_are_successful_runs(self):
        job = self.collect(FakeRunner(success_exit_status="3"))["jobs"][0]
        self.assertEqual(job["status"], "healthy")
        self.assertEqual(job["service"]["lastRun"]["result"], "success")

        # Result=success with an unlisted exit status is a reset failure.
        other = self.collect(FakeRunner(success_exit_status="1 2"), force=True)["jobs"][0]
        self.assertEqual(other["service"]["lastRun"]["result"], "failed")
        self.assertEqual(other["statusText"], "Last run exited with status 3")

    def test_reset_failed_state_keeps_the_failed_invocation_timestamps(self):
        state = {
            "available": True,
            "active": False,
            "activeState": "inactive",
            "result": "success",
            "exitStatus": 3,
            "startedAt": "2026-08-17T10:58:00Z",
            "finishedAt": "2026-08-17T11:00:00Z",
            "stateChangedAt": "2026-08-17T11:55:00Z",
        }

        run = restic_status.fallback_run_from_systemd(state)

        self.assertEqual(run["result"], "failed")
        self.assertEqual(run["message"], "Last run exited with status 3")
        self.assertEqual(run["finishedAt"], "2026-08-17T11:00:00Z")
        self.assertEqual(run["durationSec"], 120)

    def test_without_history_a_refused_restart_is_not_blamed_on_the_earlier_exit(self):
        # systemd 259 keeps Result=exit-code and the old exit status through a
        # restart refused by the start limit.
        state = restic_status.service_state("restic-home.service", FakeRunner(failed=True), 30)
        state.update({"activeState": "failed", "exitStatus": 12,
                      "stateChangedAt": restic_status.isoformat(NOW - timedelta(minutes=5))})
        with patch.object(restic_status, "service_state", return_value=state):
            job = self.collect(FakeRunner(failed=True, no_history=True))["jobs"][0]

        run = job["service"]["lastRun"]
        self.assertEqual(run["result"], "failed")
        self.assertEqual(run["message"], "Service result: exit-code")
        self.assertEqual(run["finishedAt"], state["stateChangedAt"])

    def test_the_exit_reason_reaches_the_status_and_the_notification(self):
        job = self.collect(FakeRunner(failed=True, exit_status=11))["jobs"][0]
        self.assertEqual(job["statusText"], "Could not lock the repository")
        [failed] = [entry for entry in job["issues"] if entry["code"] == "last-run-failed"]
        self.assertEqual(failed["message"], "Could not lock the repository")

    def test_reset_failed_state_reports_the_journal_run_not_the_reset(self):
        state = restic_status.service_state("restic-home.service", FakeRunner(failed=True), 30)
        state.update({
            "activeState": "inactive",
            "subState": "dead",
            "result": "success",
            "stateChangedAt": restic_status.isoformat(NOW - timedelta(minutes=5)),
        })
        with patch.object(restic_status, "service_state", return_value=state):
            job = self.collect(FakeRunner(failed=True))["jobs"][0]

        run = job["service"]["lastRun"]
        self.assertEqual(run["result"], "failed")
        self.assertEqual(run["message"], "Backup failed")
        self.assertEqual(run["finishedAt"], restic_status.isoformat(NOW - timedelta(hours=1)))
        self.assertNotEqual(run["finishedAt"], state["stateChangedAt"])
        self.assertEqual(run["durationSec"], 120)

    def failed_run(self, *entries: tuple[str, str, dict[str, str]]) -> dict:
        output = "\n".join([
            journal_entry(NOW - timedelta(minutes=2), restic_status.UNIT_STARTING, "Starting restic backup...",
                          JOB_ID="1"),
            *(journal_entry(NOW, message_id, message, **fields) for message_id, message, fields in entries),
            journal_entry(NOW, restic_status.UNIT_FAILED, "Failed to start restic backup.", result="failed",
                          JOB_ID="1"),
        ])
        [run] = restic_status.parse_journal_runs(output)
        self.assertEqual(run["result"], "failed")
        return run

    def main_exit(self, code: str, status: int) -> tuple[str, str, dict[str, str]]:
        return (restic_status.UNIT_PROCESS_EXIT, "Main process exited",
                {"COMMAND": "ExecStart", "EXIT_CODE": code, "EXIT_STATUS": str(status)})

    def unit_result(self, result: str) -> tuple[str, str, dict[str, str]]:
        return (restic_status.UNIT_FAILURE_RESULT, f"Failed with result '{result}'.", {"UNIT_RESULT": result})

    def test_failed_run_says_why_the_backup_process_ended_not_failed_to_start(self):
        cases = [
            ("exited", 3, "exit-code", "Some files could not be read, or snapshots could not be removed"),
            ("exited", 11, "exit-code", "Could not lock the repository"),
            ("exited", 2, "exit-code", "Backup exited with status 2"),
            ("killed", 9, "signal", "Backup was stopped by SIGKILL"),
            ("killed", 15, "timeout", "Backup timed out"),
            ("killed", 9, "oom-kill", "Backup ran out of memory"),
            ("killed", 6, "watchdog", "Backup stopped responding"),
            ("dumped", 6, "core-dump", "Backup crashed (SIGABRT)"),
        ]
        for code, status, result, message in cases:
            with self.subTest(code=code, status=status, result=result):
                run = self.failed_run(self.main_exit(code, status), self.unit_result(result))
                self.assertEqual(run["message"], message)

    def test_a_failure_before_the_backup_ran_keeps_systemds_message(self):
        pre = (restic_status.UNIT_PROCESS_EXIT, "Control process exited",
               {"COMMAND": "ExecStartPre", "EXIT_CODE": "exited", "EXIT_STATUS": "1"})
        run = self.failed_run(pre, self.unit_result("exit-code"))
        self.assertEqual(run["message"], "Failed to start restic backup.")

    def test_an_attempt_that_never_ran_does_not_reuse_the_earlier_exit(self):
        earlier = NOW - timedelta(minutes=4)

        def exit_entry(code: str, status: str) -> str:
            return journal_entry(earlier, restic_status.UNIT_PROCESS_EXIT, "Main process exited",
                                 COMMAND="ExecStart", EXIT_CODE=code, EXIT_STATUS=status)

        def result_entry(when: datetime, result: str) -> str:
            return journal_entry(when, restic_status.UNIT_FAILURE_RESULT, "Failed", UNIT_RESULT=result)

        # A stopped job is cancelled and logs no job end, and a simple
        # service's job ends before its process does.
        earlier_runs = {
            "failed job": [exit_entry("exited", "12"), result_entry(earlier, "exit-code"),
                           journal_entry(earlier, restic_status.UNIT_FAILED, "Failed to start.", result="failed",
                                         JOB_ID="1")],
            "stopped job": [exit_entry("killed", "15"), result_entry(earlier, "signal")],
            "simple service": [journal_entry(earlier, restic_status.UNIT_STARTED, "Started.", result="done",
                                             JOB_ID="1"),
                               exit_entry("exited", "12"), result_entry(earlier, "exit-code")],
        }
        refused = journal_entry(NOW, restic_status.UNIT_FAILED, "Failed to start restic backup.", result="failed",
                                JOB_ID="2")
        # systemd 258 and 259 repeat the earlier result on a refused restart.
        later_attempts = {
            "start limit": ([result_entry(NOW, "start-limit-hit"), refused], "Failed to start restic backup."),
            "repeated result": ([result_entry(NOW, "exit-code"), refused], "Failed to start restic backup."),
            "repeated timeout": ([result_entry(NOW, "timeout"), refused], "Failed to start restic backup."),
            "dependency": ([journal_entry(NOW, restic_status.UNIT_FAILED, "Dependency failed for restic backup.",
                                          result="dependency", JOB_ID="2")], "Dependency failed for restic backup."),
        }
        for run_name, ended in earlier_runs.items():
            for attempt_name, (attempt, message) in later_attempts.items():
                with self.subTest(earlier=run_name, later=attempt_name):
                    started = journal_entry(NOW - timedelta(minutes=5), restic_status.UNIT_STARTING, "Starting...",
                                            JOB_ID="1")
                    [run] = restic_status.parse_journal_runs("\n".join([started, *ended, *attempt]))
                    self.assertEqual(run["message"], message)

    def test_a_timeout_without_a_logged_exit_still_says_it_timed_out(self):
        run = self.failed_run(self.unit_result("timeout"))
        self.assertEqual(run["message"], "Backup timed out")

    def test_the_journal_asks_for_the_backup_process_exit(self):
        runner = FakeRunner()
        restic_status.journal_runs("restic-home.service", runner, 30, [])
        command = next(command for command, _ in runner.calls if "--output=json" in command)
        self.assertIn(f"MESSAGE_ID={restic_status.UNIT_PROCESS_EXIT}", command)

    def test_repository_failures_show_readable_errors(self):
        cases = [
            (10, "Repository not found"),
            (11, "Repository is locked by another operation"),
            (12, "Wrong repository password"),
            (1, "Fatal: backend unavailable password=[redacted]"),
        ]
        for query in ("snapshots", "stats"):
            for cached in (False, True):
                for code, expected in cases:
                    with self.subTest(query=query, cached=cached, code=code):
                        restic_status.cache_file(self.cache, self.config, "home").unlink(missing_ok=True)
                        if cached:
                            self.collect(FakeRunner())
                        runner = FakeRunner()
                        run = runner.run

                        def fail_query(command, *, timeout, env=None):
                            if query in command:
                                output = "retrying in 1s\n" + json.dumps({
                                    "message_type": "exit_error", "code": code,
                                    "message": "Fatal: backend unavailable\npassword=secret",
                                })
                                return subprocess.CompletedProcess(command, code, "", output)
                            return run(command, timeout=timeout, env=env)

                        runner.run = fail_query
                        report = self.collect(runner, force=True)
                        job = report["jobs"][0]
                        repository = job["repository"]
                        self.assertEqual(repository["error"], expected)
                        if query == "stats":
                            self.assertEqual(repository["status"], "partial")
                            self.assertEqual(job["status"], "healthy")
                        elif code == 11:
                            self.assertEqual(repository["status"], "busy")
                        else:
                            self.assertEqual(repository["status"], "stale" if cached else "unavailable")
                            self.assertEqual(job["statusText"], expected)

    def test_restic_errors_accept_plain_text_and_json_on_either_stream(self):
        cases = [
            ("Fatal: backend unavailable password=secret", "Fatal: backend unavailable password=[redacted]"),
            ("", "Restic exited with status 1"),
            ("retrying\n" + json.dumps({"message_type": "exit_error", "message": "No route to host"}),
             "No route to host"),
        ]
        for query in ("snapshots", "stats"):
            for stdout in (False, True):
                for output, expected in cases:
                    with self.subTest(query=query, stdout=stdout, output=output):
                        runner = FakeRunner()
                        run = runner.run

                        def fail_query(command, *, timeout, env=None):
                            if query in command:
                                return subprocess.CompletedProcess(command, 1, output if stdout else "", "" if stdout else output)
                            return run(command, timeout=timeout, env=env)

                        runner.run = fail_query
                        self.assertEqual(self.collect(runner, force=True)["jobs"][0]["repository"]["error"], expected)

    def test_repository_timeouts_show_a_plain_sentence(self):
        for query in ("snapshots", "stats"):
            for cached in (False, True):
                with self.subTest(query=query, cached=cached):
                    restic_status.cache_file(self.cache, self.config, "home").unlink(missing_ok=True)
                    if cached:
                        self.collect(FakeRunner())
                    runner = FakeRunner()
                    run = runner.run

                    def time_out(command, *, timeout, env=None):
                        if query in command:
                            raise subprocess.TimeoutExpired(command, timeout)
                        return run(command, timeout=timeout, env=env)

                    runner.run = time_out
                    job = self.collect(runner, force=True)["jobs"][0]
                    self.assertEqual(job["repository"]["error"], "The repository did not respond in time")
                    self.assertEqual(job["repository"]["status"],
                                     "partial" if query == "stats" else "stale" if cached else "unavailable")
                    if query == "snapshots":
                        self.assertEqual(job["statusText"], "The repository did not respond in time")

    def test_systemd_and_journal_timeouts_show_plain_sentences(self):
        runner = FakeRunner()
        with patch.object(runner, "run", side_effect=subprocess.TimeoutExpired(["command", "private-path"], 30)):
            shown = restic_status.systemd_show("backup.service", ["LoadState"], runner, 30)
            self.assertEqual(shown, {"available": False, "error": "The systemd user manager did not respond in time"})
            self.assertEqual(restic_status.journal_runs("backup.service", runner, 30, []),
                             (None, "The journal did not respond in time"))
            report = self.collect(runner)
        self.assertEqual(report["config"]["error"],
                         "Could not list user timers: the systemd user manager did not respond in time")
        self.assertNotIn("private-path", json.dumps(report))

    def test_failed_refresh_keeps_cached_repository_data(self):
        self.collect(FakeRunner())
        report = self.collect(FakeRunner(restic_error=1), force=True)
        repository = report["jobs"][0]["repository"]

        self.assertEqual(report["overallStatus"], "attention")
        self.assertEqual(repository["status"], "stale")
        self.assertEqual(repository["source"], "cache")
        self.assertEqual(repository["snapshotCount"], 2)
        self.assertEqual(report["jobs"][0]["logTail"], [])

        cached_runner = FakeRunner()
        cached_report = self.collect(cached_runner)
        self.assertEqual(cached_report["jobs"][0]["repository"]["status"], "stale")
        self.assertFalse(any("snapshots" in command or "stats" in command for command, _ in cached_runner.calls))

    def test_failed_repository_refresh_backs_off_until_the_attempt_window_passes(self):
        self.collect(FakeRunner())
        self.collect(FakeRunner(restic_error=1), force=True, now=NOW + timedelta(minutes=20))

        backed_off = FakeRunner()
        stale = self.collect(backed_off, now=NOW + timedelta(minutes=21))
        self.assertEqual(stale["jobs"][0]["repository"]["status"], "stale")
        self.assertFalse(
            any("snapshots" in command or "stats" in command for command, _ in backed_off.calls)
        )

        recovered = FakeRunner()
        ready = self.collect(recovered, now=NOW + timedelta(minutes=40))
        self.assertTrue(any("snapshots" in command for command, _ in recovered.calls))
        self.assertEqual(ready["jobs"][0]["repository"]["status"], "ready")

    def test_completed_run_refreshes_fresh_repository_cache_once(self):
        self.collect(FakeRunner())
        later = NOW + timedelta(minutes=5)

        unchanged = FakeRunner()
        self.collect(unchanged, now=later)
        self.assertFalse(any("snapshots" in command for command, _ in unchanged.calls))

        finished = FakeRunner(history_age_hours=-2 / 60)
        self.collect(finished, now=later)
        self.assertTrue(any("snapshots" in command for command, _ in finished.calls))

        settled = FakeRunner(history_age_hours=-2 / 60)
        self.collect(settled, now=later + timedelta(minutes=1))
        self.assertFalse(any("snapshots" in command for command, _ in settled.calls))

    def test_failed_refresh_after_a_completed_run_still_backs_off(self):
        self.collect(FakeRunner())
        later = NOW + timedelta(minutes=5)
        self.collect(FakeRunner(history_age_hours=-2 / 60, restic_error=1), now=later)

        backed_off = FakeRunner(history_age_hours=-2 / 60)
        report = self.collect(backed_off, now=later + timedelta(minutes=1))
        self.assertEqual(report["jobs"][0]["repository"]["status"], "stale")
        self.assertFalse(any("snapshots" in command for command, _ in backed_off.calls))

    def rollback_job(self, runner: FakeRunner, now: datetime = NOW - timedelta(minutes=55)) -> dict:
        return self.collect(runner, now=now)["jobs"][0]

    def test_the_units_own_invocation_is_the_latest_run(self):
        # Journal order, a delayed journal message, or a clock step cannot
        # make an older invocation win over the one systemd reports.
        for journal_runs in (("run1", "run2"), ("run2", "run1"), ("run1",)):
            with self.subTest(journal_runs=journal_runs):
                job = self.rollback_job(RollbackRunner(journal_runs=journal_runs))
                self.assertEqual(job["service"]["lastRun"]["invocationId"], "run2")
                self.assertEqual(job["service"]["lastRun"]["result"], "failed")
                self.assertEqual(job["status"], "attention")

    def test_the_current_boot_decides_the_latest_journal_run(self):
        # Without retained unit state, an older boot's success listed after
        # this boot's failure must not win.
        runner = RollbackRunner(latest=None, journal_runs=("run2", "run1"), current_boot_runs=("run2",))
        job = self.rollback_job(runner)
        self.assertEqual(job["service"]["lastRun"]["invocationId"], "run2")
        self.assertEqual(job["service"]["lastSuccessAt"], restic_status.isoformat(NOW))

    def test_older_boots_follow_journal_sequence_not_clocks(self):
        # Boot A succeeded, boot B failed after a clock step, boot C (now) has
        # not run yet and systemd kept no state.
        for listed in (("run1", "run2"), ("run2", "run1")):
            with self.subTest(listed=listed):
                job = self.rollback_job(RollbackRunner(latest=None, journal_runs=listed, current_boot_runs=()))
                self.assertEqual(job["service"]["lastRun"]["invocationId"], "run2")
                self.assertEqual(job["status"], "attention")

    def test_the_journal_being_written_holds_the_newest_runs(self):
        # 100 older successes whose clock ran ahead would fill an 80-entry
        # tail; the failure in the journal now being written still wins.
        runner = RollbackRunner(latest=None, journal_runs=("run2",), current_boot_runs=(),
                                seqnum_ids={"run2": "new-journal"}, active_journal="new-journal", old_successes=100)
        job = self.rollback_job(runner)
        self.assertEqual(job["service"]["lastRun"]["invocationId"], "run2")
        self.assertEqual(job["status"], "attention")

    def test_older_boots_in_unrelated_journals_are_not_guessed(self):
        runner = RollbackRunner(latest=None, journal_runs=("run2", "run1"), current_boot_runs=(),
                                seqnum_ids={"run1": "old-journal", "run2": "older-journal"},
                                active_journal="new-journal")
        job = self.rollback_job(runner)
        self.assertEqual(job["status"], "unknown")
        self.assertIsNone(job["service"]["lastRun"])
        self.assertIn("run-history-unavailable", [issue["code"] for issue in job["issues"]])

    def test_an_unreadable_older_history_is_unknown_not_empty(self):
        job = self.rollback_job(RollbackRunner(latest=None, current_boot_runs=(), fallback_error=True))
        self.assertEqual(job["status"], "unknown")
        self.assertIn("run-history-unavailable", [issue["code"] for issue in job["issues"]])

    def test_unknown_run_state_is_reported_instead_of_guessed(self):
        job = self.rollback_job(RollbackRunner(latest=None, journal_error=True))
        self.assertEqual(job["status"], "unknown")
        self.assertIn("run-history-unavailable", [issue["code"] for issue in job["issues"]])
        self.assertEqual(
            [issue["severity"] for issue in job["issues"] if issue["code"] == "run-history-unavailable"], ["unknown"]
        )

    def test_a_new_run_after_clock_rollback_refreshes_a_fresh_cache_once(self):
        self.collect(RollbackRunner(latest="run1", journal_runs=("run1",)), now=NOW)
        rolled_back = NOW - timedelta(minutes=55)

        same_run = RollbackRunner(latest="run1", journal_runs=("run1",))
        self.collect(same_run, now=rolled_back)
        self.assertFalse(any("snapshots" in command for command, _ in same_run.calls))

        new_run = RollbackRunner()
        self.collect(new_run, now=rolled_back)
        self.assertTrue(any("snapshots" in command for command, _ in new_run.calls))

        settled = RollbackRunner()
        self.collect(settled, now=rolled_back + timedelta(minutes=1))
        self.assertFalse(any("snapshots" in command for command, _ in settled.calls))

    def test_clock_rollback_after_a_run_refreshes_once_then_caches(self):
        self.collect(FakeRunner())
        # The run finished an hour "after" now: the clock has since moved back.
        future_run = FakeRunner(history_age_hours=-1)
        self.collect(future_run, now=NOW + timedelta(minutes=1))
        self.assertTrue(any("snapshots" in command for command, _ in future_run.calls))

        settled = FakeRunner(history_age_hours=-1)
        self.collect(settled, now=NOW + timedelta(minutes=2))
        self.assertFalse(any("snapshots" in command for command, _ in settled.calls))

    def test_clock_rollback_after_a_run_keeps_failure_backoff(self):
        self.collect(FakeRunner())
        self.collect(FakeRunner(history_age_hours=-1, restic_error=1), now=NOW + timedelta(minutes=1))

        backed_off = FakeRunner(history_age_hours=-1)
        self.collect(backed_off, now=NOW + timedelta(minutes=2))
        self.assertFalse(any("snapshots" in command for command, _ in backed_off.calls))

    def test_forced_repository_refresh_bypasses_failure_backoff(self):
        self.collect(FakeRunner())
        self.collect(FakeRunner(restic_error=1), force=True, now=NOW + timedelta(minutes=20))

        forced = FakeRunner()
        self.collect(forced, force=True, now=NOW + timedelta(minutes=21))
        self.assertTrue(any("snapshots" in command for command, _ in forced.calls))

    def test_cached_lock_failures_back_off_and_allow_forced_recovery(self):
        for force in (False, True):
            with self.subTest(force=force):
                original = self.collect(FakeRunner(), force=True)["jobs"][0]["repository"]
                busy = self.collect(FakeRunner(restic_error=11), now=NOW + timedelta(minutes=16))
                repository = busy["jobs"][0]["repository"]
                self.assertEqual(repository["status"], "busy")
                self.assertEqual(repository["latestSnapshot"], original["latestSnapshot"])
                self.assertEqual(repository["checkedAt"], original["checkedAt"])

                backed_off = FakeRunner()
                cached = self.collect(backed_off, now=NOW + timedelta(minutes=17))
                self.assertEqual(cached["jobs"][0]["repository"]["status"], "busy")
                self.assertFalse(any("snapshots" in command or "stats" in command for command, _ in backed_off.calls))

                recovered = FakeRunner()
                report = self.collect(recovered, force=force, now=NOW + timedelta(minutes=18 if force else 32))
                self.assertEqual(report["jobs"][0]["repository"]["status"], "ready")
                self.assertTrue(any("snapshots" in command for command, _ in recovered.calls))

    def test_missing_run_history_uses_timer_trigger_as_deadline(self):
        overdue = self.collect(FakeRunner(no_history=True, last_trigger_age_hours=100))
        self.assertEqual(overdue["jobs"][0]["status"], "attention")
        self.assertTrue(
            any(issue["code"] == "run-unverified" for issue in overdue["jobs"][0]["issues"])
        )

        recent = self.collect(FakeRunner(no_history=True, last_trigger_age_hours=1))
        self.assertEqual(recent["jobs"][0]["status"], "unknown")

    def test_implicit_max_run_age_follows_timer_cadence(self):
        config = json.loads(self.config.read_text(encoding="utf-8"))
        del config["jobs"][0]["maxRunAgeHours"]
        self.config.write_text(json.dumps(config), encoding="utf-8")
        runner = FakeRunner(
            history_age_hours=144,
            last_trigger_age_hours=144,
            next_run_hours=24,
            calendar="Tue *-*-* 12:00:00 UTC",
        )

        implicit = self.collect(runner)
        self.assertEqual(implicit["jobs"][0]["status"], "healthy")
        self.assertFalse(
            any(issue["code"] == "run-overdue" for issue in implicit["jobs"][0]["issues"])
        )

        config["jobs"][0]["maxRunAgeHours"] = 36
        self.config.write_text(json.dumps(config), encoding="utf-8")
        explicit = self.collect(runner)
        self.assertEqual(explicit["jobs"][0]["status"], "attention")
        self.assertTrue(
            any(issue["code"] == "run-overdue" for issue in explicit["jobs"][0]["issues"])
        )

    def test_missed_triggers_cannot_extend_implicit_deadlines(self):
        config = json.loads(self.config.read_text(encoding="utf-8"))
        del config["jobs"][0]["maxRunAgeHours"]
        self.config.write_text(json.dumps(config), encoding="utf-8")
        for no_history in (False, True):
            with self.subTest(no_history=no_history):
                report = self.collect(FakeRunner(
                    history_age_hours=720, last_trigger_age_hours=720,
                    next_run_hours=23, no_history=no_history,
                ))
                self.assertEqual(report["jobs"][0]["status"], "attention")
                code = "run-unverified" if no_history else "run-overdue"
                self.assertTrue(any(issue["code"] == code for issue in report["jobs"][0]["issues"]))

    def test_calendar_deadlines_follow_irregular_schedules_and_timezones(self):
        cases = [
            (["Mon..Fri *-*-* 12:00:00 UTC"], "2026-09-04T12:01:00Z", 72 - 1 / 60),
            (["monthly UTC"], "2026-08-01T00:00:00Z", 31 * 24),
            (["*-*-* 03:30:00 America/Los_Angeles"], "2026-09-04T10:31:00Z", 24 - 1 / 60),
            (["weekly UTC", "daily UTC"], "2026-09-04T00:00:00Z", 24),
        ]
        for calendar, reference, expected in cases:
            with self.subTest(calendar=calendar):
                self.assertAlmostEqual(restic_status.timer_interval_hours(
                    {"calendar": calendar}, reference, restic_status.Runner(), 5,
                ), expected)

    def test_monotonic_cadence_and_calendar_failure_use_bounded_deadlines(self):
        timer = {"intervalsSec": [7 * 86400], "randomizedDelaySec": 600}
        self.assertAlmostEqual(restic_status.timer_interval_hours(
            timer, restic_status.isoformat(NOW), FakeRunner(), 5,
        ), 168 + 1 / 6)
        with patch.object(FakeRunner, "run", side_effect=OSError("not found")):
            self.assertIsNone(restic_status.timer_interval_hours(
                {"calendar": ["weekly UTC"]}, restic_status.isoformat(NOW), FakeRunner(), 5,
            ))

    def test_timer_schedule_preserves_repeated_systemd_properties(self):
        properties = restic_status.parse_properties("\n".join([
            "TimersMonotonic={ OnUnitActiveUSec=1d ; next_elapse=0 }",
            "TimersMonotonic={ OnStartupUSec=5min ; next_elapse=0 }",
            "TimersCalendar={ OnCalendar=weekly UTC ; next_elapse=n/a }",
            "TimersCalendar={ OnCalendar=daily UTC ; next_elapse=n/a }",
            "RandomizedDelayUSec=10min",
        ]))
        with patch.object(restic_status, "systemd_show", return_value={"available": True, "properties": properties}):
            timer = restic_status.timer_state("backup.timer", FakeRunner(), 5, NOW)
        self.assertEqual(timer["intervalsSec"], [86400])
        self.assertEqual(timer["calendar"], ["weekly UTC", "daily UTC"])
        self.assertEqual(timer["randomizedDelaySec"], 600)

    def test_partial_stats_failure_persists_in_fresh_cache(self):
        report = self.collect(FakeRunner(stats_error=True))
        job = report["jobs"][0]

        self.assertEqual(report["overallStatus"], "healthy")
        self.assertEqual(job["status"], "healthy")
        self.assertEqual(job["repository"]["status"], "partial")

        cached_runner = FakeRunner()
        cached_report = self.collect(cached_runner)
        self.assertEqual(cached_report["overallStatus"], "healthy")
        self.assertEqual(cached_report["jobs"][0]["repository"]["status"], "partial")
        self.assertIn("stats unavailable", cached_report["jobs"][0]["repository"]["error"])
        self.assertFalse(any("snapshots" in command or "stats" in command for command, _ in cached_runner.calls))

    def test_existing_cache_directories_are_hardened(self):
        job_cache = restic_status.cache_file(self.cache, self.config, "home")
        restic_parent = job_cache.parent / "restic"
        restic_parent.mkdir(parents=True)
        for directory in (self.cache, job_cache.parent, restic_parent):
            directory.chmod(0o755)

        self.collect(FakeRunner())

        private_directories = [
            self.cache,
            job_cache.parent,
            restic_parent,
            restic_parent / "home",
        ]
        self.assertTrue(
            all(
                directory.stat().st_mode & 0o777 == 0o700
                for directory in private_directories
            )
        )
        self.assertTrue(
            all(path.stat().st_mode & 0o777 == 0o600 for path in job_cache.parent.glob("*.json"))
        )

    def test_unavailable_systemd_is_unknown_not_a_failure(self):
        report = self.collect(FakeRunner(systemd_unavailable=True))
        job = report["jobs"][0]

        self.assertEqual(report["overallStatus"], "unknown")
        self.assertEqual(job["status"], "unknown")
        self.assertEqual(job["repository"]["status"], "ready")
        self.assertTrue(all(issue["severity"] == "unknown" for issue in job["issues"]))

    def test_a_successful_run_without_matching_snapshots_needs_attention(self):
        report = self.collect(FakeRunner(no_snapshots=True))
        job = report["jobs"][0]

        self.assertEqual(report["overallStatus"], "attention")
        self.assertEqual(job["statusText"], "Last run succeeded, but no snapshots match this job")
        self.assertEqual([entry["code"] for entry in job["issues"]], ["repository-no-snapshots"])

        failed = self.collect(FakeRunner(no_snapshots=True, failed=True), force=True)["jobs"][0]
        self.assertNotIn("repository-no-snapshots", [entry["code"] for entry in failed["issues"]])

    def test_a_unit_that_stays_active_after_its_run_needs_attention(self):
        config = json.loads(self.config.read_text(encoding="utf-8"))
        config["jobs"][0].update({"checkService": "restic-home-check.service", "checkTimer": "restic-home-check.timer"})
        self.config.write_text(json.dumps(config), encoding="utf-8")

        report = self.collect(FakeRunner(remain_after_exit=True))
        job = report["jobs"][0]

        self.assertEqual(report["overallStatus"], "attention")
        self.assertFalse(job["service"]["active"])
        self.assertEqual(job["service"]["lastRun"]["result"], "success")
        self.assertEqual(job["statusText"], "Service stays active after each run, so its timer cannot start it again")
        self.assertEqual(job["repository"]["status"], "ready")
        self.assertEqual(job["integrity"]["status"], "attention")
        self.assertIn("Integrity-check service stays active", job["integrity"]["statusText"])

    def test_configured_integrity_service_is_reported_separately(self):
        config = json.loads(self.config.read_text(encoding="utf-8"))
        config["jobs"][0].update({
            "checkService": "restic-home-check.service",
            "checkTimer": "restic-home-check.timer",
            "checkMaxAgeHours": 720,
        })
        self.config.write_text(json.dumps(config), encoding="utf-8")

        report = self.collect(FakeRunner())
        integrity = report["jobs"][0]["integrity"]
        self.assertEqual(report["overallStatus"], "healthy")
        self.assertEqual(integrity["status"], "healthy")
        self.assertEqual(integrity["statusText"], "Last integrity check passed")

    def test_a_failed_integrity_check_is_not_reported_as_a_backup_failure(self):
        config = json.loads(self.config.read_text(encoding="utf-8"))
        config["jobs"][0].update({"checkService": "restic-home-check.service", "checkMaxAgeHours": 720})
        self.config.write_text(json.dumps(config), encoding="utf-8")
        finished = NOW - timedelta(hours=1)
        failed_check = "\n".join([
            journal_entry(finished - timedelta(minutes=2), restic_status.UNIT_STARTING, "Starting check", "check",
                          JOB_ID="7"),
            journal_entry(finished, restic_status.UNIT_PROCESS_EXIT, "Main process exited", "check",
                          COMMAND="ExecStart", EXIT_CODE="exited", EXIT_STATUS="1"),
            journal_entry(finished, restic_status.UNIT_FAILURE_RESULT, "Failed", "check", UNIT_RESULT="exit-code"),
            journal_entry(finished, restic_status.UNIT_FAILED, "Failed to start check.", "check", result="failed",
                          JOB_ID="7"),
        ]) + "\n"
        runner = FakeRunner()
        run = runner.run

        def check_journal(command: list[str], *, timeout: int, env: dict[str, str] | None = None):
            if command[0] == "journalctl" and "USER_UNIT=restic-home-check.service" in command:
                return subprocess.CompletedProcess(command, 0, failed_check, "")
            return run(command, timeout=timeout, env=env)

        runner.run = check_journal
        job = self.collect(runner)["jobs"][0]

        self.assertEqual(job["service"]["lastRun"]["result"], "success")
        self.assertEqual(job["integrity"]["statusText"], "Integrity check exited with status 1")
        [issue] = [entry for entry in job["issues"] if entry["code"] == "integrity-failed"]
        self.assertEqual(issue["message"], "Integrity check exited with status 1")

    def test_unavailable_integrity_service_cannot_reuse_a_healthy_verdict(self):
        class UnavailableCheck(FakeRunner):
            def _systemctl(self, command, unit):
                if unit == "restic-home-check.service":
                    return subprocess.CompletedProcess(command, 1, "", "Cannot inspect check service")
                return super()._systemctl(command, unit)

        for timer in (None, "restic-home-check.timer"):
            with self.subTest(timer=timer):
                config = json.loads(self.config.read_text())
                config["jobs"][0].update({"checkService": "restic-home-check.service", "checkTimer": timer})
                self.config.write_text(json.dumps(config))
                self.assertEqual(self.collect(FakeRunner())["overallStatus"], "healthy")
                report = self.collect(UnavailableCheck(duplicate_completion=True))
                integrity = report["jobs"][0]["integrity"]
                self.assertEqual(report["overallStatus"], "unknown")
                self.assertEqual(integrity["status"], "unknown")
                self.assertTrue(integrity["lastSuccessAt"])
                self.assertEqual(integrity["statusText"], "Integrity-check service status is unavailable")
                self.assertEqual(self.collect(FakeRunner())["overallStatus"], "healthy")

    def test_integrity_timer_and_service_problems_are_reported_independently(self):
        config = json.loads(self.config.read_text())
        config["jobs"][0].update(checkService="check.service", checkTimer="check.timer")
        self.config.write_text(json.dumps(config))
        timer = {"unit": "check.timer", "available": True, "loadState": "loaded",
                 "activeState": "inactive", "unitFileState": "disabled"}
        failed = {"lastRun": {"result": "failed", "message": "Check failed"}}
        for state, code in (
            (failed, "integrity-failed"),
            ({"lastSuccessAt": restic_status.isoformat(NOW - timedelta(days=31))}, "integrity-overdue"),
            ({"active": True}, None),
            ({"available": False}, "integrity-unknown"),
        ):
            with self.subTest(state=state), patch.object(
                restic_status, "collect_unit", side_effect=[
                    {"available": True, "loadState": "loaded", "lastRun": {"result": "success"}},
                    {"available": True, "loadState": "loaded", **state},
                ],
            ), patch.object(restic_status, "timer_state", side_effect=[
                dict(timer, activeState="active", unitFileState="enabled"), timer,
            ]):
                job = self.collect(FakeRunner())["jobs"][0]
                self.assertEqual(job["status"], "attention")
                self.assertIn("Integrity-check timer needs attention", job["statusText"])
                if code == "integrity-failed":
                    self.assertIn("Check failed", job["statusText"])
                self.assertEqual(job["integrity"]["active"], state.get("active", False))
                expected = [code, "integrity-timer"] if code else ["integrity-timer"]
                self.assertEqual([entry["code"] for entry in job["issues"]], expected)

    def test_invalid_config_returns_an_unknown_report(self):
        self.config.write_text('{"schemaVersion":1,"jobs":[]}', encoding="utf-8")
        report = self.collect(FakeRunner())

        self.assertEqual(report["overallStatus"], "unknown")
        self.assertEqual(report["summary"]["jobs"], 0)
        self.assertEqual(report["config"]["status"], "error")
        self.assertIn("at least one job", report["config"]["error"])

    def test_invalid_utf8_config_returns_a_structured_error(self):
        self.config.write_bytes(b'{"schemaVersion":1,"jobs":["\xff"]}')
        with self.assertRaisesRegex(restic_status.ConfigError, "Jobs file is not valid UTF-8"):
            restic_status.load_config(self.config)
        report = self.collect(FakeRunner())
        self.assertEqual(report["overallStatus"], "unknown")
        self.assertEqual(report["jobs"], [])
        self.assertEqual(report["config"]["status"], "error")
        self.assertEqual(report["config"]["error"], f"Jobs file is not valid UTF-8: {self.config}")

    def test_directory_config_path_returns_a_structured_error(self):
        config_path = restic_status.expanded_path("")
        self.assertTrue(config_path.is_dir())
        report = restic_status.collect_report(
            config_path,
            cache_dir=self.cache,
            cache_seconds=900,
            force=False,
            log_lines=10,
            timeout=30,
            runner=FakeRunner(),
            now=NOW,
        )

        self.assertEqual(report["config"]["status"], "error")
        self.assertIn("Jobs file is not readable", report["config"]["error"])
        self.assertNotIn("Traceback", report["config"]["error"])

    def test_numeric_config_error_names_the_job_and_field(self):
        config = json.loads(self.config.read_text(encoding="utf-8"))
        config["jobs"][0]["checkMaxAgeHours"] = 9000
        self.config.write_text(json.dumps(config), encoding="utf-8")

        report = self.collect(FakeRunner())

        self.assertEqual(report["config"]["status"], "error")
        self.assertIn("jobs[0].checkMaxAgeHours", report["config"]["error"])

    def test_configured_job_accepts_repository_and_password_command(self):
        config = json.loads(self.config.read_text(encoding="utf-8"))
        job = config["jobs"][0]
        del job["repositoryFile"], job["passwordFile"]
        job["repository"] = "rclone:remote:Backups/laptop"
        job["passwordCommand"] = "secret-tool lookup service restic"
        self.config.write_text(json.dumps(config), encoding="utf-8")

        jobs = restic_status.load_config(self.config)

        self.assertEqual(jobs[0]["repository"], "rclone:remote:Backups/laptop")
        self.assertEqual(jobs[0]["passwordCommand"], "secret-tool lookup service restic")

    def test_configured_job_without_any_password_source_is_a_config_error(self):
        config = json.loads(self.config.read_text(encoding="utf-8"))
        del config["jobs"][0]["passwordFile"]
        self.config.write_text(json.dumps(config), encoding="utf-8")

        report = self.collect(FakeRunner())

        self.assertEqual(report["config"]["status"], "error")
        self.assertIn("passwordFile or passwordCommand", report["config"]["error"])

    def test_configured_job_with_a_file_and_its_alternative_is_a_config_error(self):
        config = json.loads(self.config.read_text(encoding="utf-8"))
        config["jobs"][0]["repository"] = "rclone:remote:Backups/laptop"
        self.config.write_text(json.dumps(config), encoding="utf-8")
        with self.assertRaisesRegex(restic_status.ConfigError, "only one of repositoryFile and repository"):
            restic_status.load_config(self.config)

        del config["jobs"][0]["repository"]
        config["jobs"][0]["passwordCommand"] = "secret-tool lookup service restic"
        self.config.write_text(json.dumps(config), encoding="utf-8")
        with self.assertRaisesRegex(restic_status.ConfigError, "only one of passwordFile and passwordCommand"):
            restic_status.load_config(self.config)

    def test_non_numeric_max_run_age_is_a_config_error(self):
        config = json.loads(self.config.read_text(encoding="utf-8"))
        config["jobs"][0]["maxRunAgeHours"] = "thirty"
        self.config.write_text(json.dumps(config), encoding="utf-8")

        report = self.collect(FakeRunner())

        self.assertEqual(report["config"]["status"], "error")
        self.assertIn("jobs[0].maxRunAgeHours", report["config"]["error"])

    def test_machine_output_splits_only_on_newlines(self):
        properties = restic_status.parse_properties(
            "Description=restic backup of Docs\u0085Work to nas\nLoadState=loaded\n"
        )
        self.assertEqual(properties["Description"], "restic backup of Docs\u0085Work to nas")
        self.assertEqual(properties["LoadState"], "loaded")

        output = "\n".join([
            journal_entry(NOW - timedelta(minutes=5), restic_status.UNIT_STARTING, "Start\u2028ing"),
            journal_entry(NOW, restic_status.UNIT_FAILED, "Failed\u2028badly", result="failed"),
        ])
        runs = restic_status.parse_journal_runs(output)
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["result"], "failed")
        self.assertEqual(runs[0]["durationSec"], 300)

    def test_runner_children_stop_when_the_collector_is_killed(self):
        ready = self.root / "ready"
        marker = self.root / "terminated"
        child = "\n".join([
            "import signal, sys, time",
            "from pathlib import Path",
            f"signal.signal(signal.SIGTERM, lambda *_: (Path({str(marker)!r}).write_text('x'), sys.exit(0)))",
            f"Path({str(ready)!r}).touch()",
            "time.sleep(60)",
        ])
        collector = subprocess.Popen([
            sys.executable, "-c",
            "\n".join([
                "import sys",
                f"sys.path.insert(0, {str(PROJECT_DIR / 'scripts')!r})",
                "import restic_status",
                f"restic_status.Runner().run([sys.executable, '-c', {child!r}], timeout=60)",
            ]),
        ])
        self.enterContext(collector)
        self.addCleanup(collector.kill)

        def wait_for(path):
            deadline = time.monotonic() + 10
            while not path.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(path.exists(), path.name)

        wait_for(ready)
        collector.kill()
        collector.wait(timeout=10)
        wait_for(marker)

    def test_runner_timeout_lets_the_whole_group_finish_cleanup(self):
        cleaned = self.root / "cleaned"
        child = "; ".join([
            "import signal, sys, time",
            "from pathlib import Path",
            f"signal.signal(signal.SIGTERM, lambda *_: (time.sleep(1), Path({str(cleaned)!r}).write_text('x'), sys.exit(0)))",
            "time.sleep(60)",
        ])
        leader = "; ".join([
            "import subprocess, sys, time",
            f"subprocess.Popen([sys.executable, '-c', {child!r}])",
            "time.sleep(60)",
        ])
        started = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            restic_status.Runner().run([sys.executable, "-c", leader], timeout=1)
        self.assertLess(time.monotonic() - started, 10)
        self.assertTrue(cleaned.exists(), "the group was killed before its cleanup finished")

    def test_runner_kills_the_stubborn_group_without_waiting_for_detached_children(self):
        pids = self.root / "pids"
        code = "\n".join([
            "import os, signal, subprocess, sys, time",
            "from pathlib import Path",
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)",
            "cmd = [sys.executable, '-c', 'import time; time.sleep(60)']",
            "child = subprocess.Popen(cmd)",
            "detached = subprocess.Popen(cmd, start_new_session=True)",
            "Path(sys.argv[1]).write_text(f'{os.getpid()} {child.pid} {detached.pid}')",
            "time.sleep(60)",
        ])
        started = time.monotonic()
        try:
            with self.assertRaises(subprocess.TimeoutExpired):
                restic_status.Runner().run([sys.executable, "-c", code, str(pids)], timeout=1)
            self.assertLess(time.monotonic() - started, 14)
            leader, child, detached = map(int, pids.read_text().split())
            for pid in (leader, child):
                try:
                    state = Path(f"/proc/{pid}/stat").read_text().split(") ", 1)[1].split()[0]
                except (FileNotFoundError, ProcessLookupError):
                    continue
                self.assertEqual(state, "Z", f"process {pid} survived the timeout")
            self.assertEqual(os.getpgid(detached), detached)
        finally:
            if pids.exists():
                for pid in map(int, pids.read_text().split()):
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass


if __name__ == "__main__":
    unittest.main()
