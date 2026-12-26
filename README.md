# Restic Backups for Omarchy

An Omarchy shell plugin for the restic backups you already run. It finds your existing restic systemd jobs, tells you whether they are working, starts one on demand, and gets files back from any snapshot.

Other restic plugins set up backups for you. This one adopts the setup you already have: no migration, no second config, no new timers.

![Restic job panel and snapshot browser open from the Omarchy bar, with sample data](preview.png)

## What it does

- Overall health in the Omarchy bar and per-job status in the panel
- Last completed run, duration, and next timer run
- Latest snapshot and its backup summary when restic recorded one
- Snapshot count and raw-data statistics
- Repository reachability and cache freshness
- Optional integrity-check service health
- Redacted recent logs when a job needs attention
- A **Back up now** action that starts the job's own systemd service
- A desktop notification when a job needs attention
- A snapshot browser that restores a file or folder into `~/Restored`

Health follows completed systemd runs, not snapshot age. A run that ends with a status the unit lists in `SuccessExitStatus=`, such as restic's 3 for unreadable files, counts as successful, the same as it does for systemd. This matters when a backup uses `--skip-if-unchanged`, because a successful unchanged run intentionally creates no snapshot. A job whose run succeeded but whose repository holds no matching snapshot at all needs attention, because the first backup always creates one. That usually means it is reading the wrong repository or tag. If no run history survives, the timer's last trigger time is used instead.

If collection fails or status is older than two refresh intervals (at least two minutes), the bar reports unknown and the panel explains why. Previously collected job details remain visible.

Repository statistics are supplementary. If snapshots can be read but the stats query fails, the job stays healthy and the card reports that statistics are unavailable.

## Safety boundary

The plugin never changes your repository or backup configuration. For status it runs only:

- `systemctl --user show`
- `systemctl --user list-unit-files`
- `systemctl --user list-units`
- `journalctl --user`
- `systemd-analyze calendar`
- `restic snapshots --json`
- `restic stats --json --mode raw-data`

Browsing and restoring add `restic ls --json` and `restic restore`.

**Back up now** runs `systemctl --user start --no-block` on the job's existing backup service, the same thing its timer does. It is unavailable while the job is running or if systemd reports that the service cannot be loaded. While any job runs, status refreshes every 10 seconds so the result appears promptly.

Discovery inspects effective user-unit properties, including drop-ins, and reads referenced environment files and local wrapper scripts as plain text. It never sources them. Environment files override unit environment settings in their declared order.

Repository commands use normal restic locking. Metadata refreshes, forced ones included, are deferred while the job's backup or integrity-check service is active, or one from another listed job with the same repository. `restic check` and `restic forget --prune` need the repository to themselves, so one that starts during a refresh, or that runs in a service the plugin does not list, can still fail to get its lock. Add `--retry-lock 5m` to those commands to make them wait instead. Browsing and restoring do not wait, because restic lets them share the repository with a running backup. Successful metadata is cached for later display and refreshed after each completed backup run. After a failed refresh, the plugin waits one repository refresh interval before trying again, unless a refresh is forced. Cache directories use mode `0700`, cache files use mode `0600`, and restic gets a private cache directory under the plugin cache.

**Restore** writes only into a new folder it creates under `~/Restored`. It never restores over your current files, and it never reuses a folder, so an earlier restore is never overwritten either.

The plugin never uses `--no-lock`, prunes snapshots, unlocks repositories, or changes restic configuration. It never reads password contents itself. A password command is handed to restic to run, and a repository location reaches restic through its environment, never on the command line where other users could read it.

## Requirements

- Omarchy 4.0.6 or newer
- Python 3
- restic 0.16 or newer, for restoring a single file or folder
- Each monitored backup represented by a user systemd service and timer
- A repository file or location, and a password file or command, usable by restic

## Install

Install and enable the plugin:

```bash
omarchy plugin add https://github.com/orienw/omarchy-restic.git --enable
```

The plugin discovers restic jobs automatically. It lists user systemd timers, including loaded instances of template timers, resolves each triggered service, and inspects static service metadata or a readable local wrapper script. Discovery recognizes `restic backup` jobs and extracts:

- The service and timer names
- `RESTIC_REPOSITORY_FILE`, or `RESTIC_REPOSITORY` / `--repo`
- `RESTIC_PASSWORD_FILE`, or `RESTIC_PASSWORD_COMMAND` / `--password-command`
- The restic executable the backup command names, when its path is static
- All tags on the backup command, including repeated `--tag` flags

Cloud storage credentials are not picked up. If your backup service or script sets them itself, such as `AWS_ACCESS_KEY_ID` in an `EnvironmentFile=`, the job shows a repository error even though its backups succeed, and its snapshots cannot be browsed. The Omarchy shell needs them too. Add them as `export NAME=value` lines in a file under `~/.config/uwsm/env.d/`, then log out and back in. Every app in your session can read variables set there.

Discovery skips dry runs. If a job uses several tags, the panel and snapshot browser only show snapshots that have all of them. For example, `--tag shared --tag home` excludes snapshots tagged only `shared`.

Discovery never sources or executes a backup script. Direct restic commands and static shell assignments are supported. Assignments count in the order the script makes them, so one made after the backup command does not change it, and assignments in front of the command, as in `env RESTIC_REPOSITORY=/srv/restic restic backup`, apply to it. Flags on the restic command beat the unit's environment, and a file beats its alternative. A password command runs as you, the same way restic runs it for the backup service, so it must work from the Omarchy shell's session (for example `secret-tool` with an unlocked keyring). Variables exported in that session count too, so a `RESTIC_PASSWORD_COMMAND` set there is used for any discovered job that declares no password source of its own. The same goes for a repository. Dynamic command construction and unusual credential loading need an override.

Discovery does not evaluate shell conditions or run commands to find settings. If a branch or command substitution determines the repository, password source or tag, use a job override. An unresolved tag cannot reuse cached results from an unfiltered query.

Discovered job identifiers come from the service unit name, so changing a unit description only changes the label. The last good discovery is cached. If timer discovery later fails, the existing cards remain visible while the panel reports that verification is degraded. If a single service or its wrapper script cannot be inspected, its cached definition is reused the same way unless a job override covers it. Uninspectable units that have never been discovered as restic jobs are ignored.

When a timer is still listed but its backup service is missing or masked, a previously discovered job stays visible and needs attention. A masked timer can also be detected on first use if its backup service has the same name.

## Optional job overrides

If automatic discovery cannot fully describe a job, copy and edit the included override file:

```bash
install -Dm600 \
  ~/.config/omarchy/plugins/io.github.orienw.restic/config/jobs.example.json \
  ~/.config/omarchy-restic/jobs.json
```

When this file exists, its jobs are merged with automatic discovery by service name. A configured job replaces the discovered definition for the same service. Discovered services not mentioned in the file remain visible. Example:

```json
{
  "schemaVersion": 1,
  "jobs": [
    {
      "id": "home",
      "name": "Home",
      "service": "restic-backup.service",
      "timer": "restic-backup.timer",
      "repositoryFile": "~/.config/restic/repository",
      "passwordFile": "~/.config/restic/password",
      "tag": "forge",
      "maxRunAgeHours": 36
    }
  ]
}
```

Job fields:

| Field | Required | Purpose |
| --- | --- | --- |
| `id` | Yes | Stable lowercase identifier |
| `name` | No | Label shown in the panel |
| `service` | Yes | User systemd backup service |
| `timer` | Yes | User systemd schedule timer |
| `repositoryFile` | One of these two | File containing the restic repository location |
| `repository` | One of these two | Repository location, such as `rclone:remote:path` |
| `passwordFile` | One of these two | Restic repository password file |
| `passwordCommand` | One of these two | Command that prints the repository password |
| `restic` | No | Executable name or path, defaults to `restic` |
| `tag` | No | Restricts snapshots and stats to one tag or all tags in a comma-separated list, such as `shared,home` |
| `maxRunAgeHours` | No | Successful-run deadline. Defaults to 36 hours or the configured timer interval plus its random delay and 12 hours, whichever is larger. Calendar deadlines follow the next scheduled occurrence after the last successful run or trigger. If the schedule cannot be evaluated, the default is 36 hours |
| `checkService` | No | Existing user service that runs `restic check` |
| `checkTimer` | No | Timer for the integrity-check service |
| `checkMaxAgeHours` | No | Integrity-check deadline, defaults to 720 hours |

Paths expand `~` and environment variables. Backend credentials needed by restic must already be available to the Omarchy shell process. Their values are never returned in the status report.

## Controls

- Left click opens the details panel.
- Middle click refreshes status without forcing a repository query.
- Right click forces a read-only repository refresh.
- Press `R` in the panel to force a repository refresh.
- Press `↑`/`↓` or `j`/`k` to select a job, then `B` to back it up or `Enter` to browse its snapshots. With a single job, neither needs a selection.
- Press `D` to expand or collapse the selected job's details.

## Getting files back

Choose **Browse snapshots** on a job, or select the job and press `Enter`. The browser opens the newest snapshot at the folder your backup covers, or at the top for a backup of relative paths.

Snapshot labels include the source hostname when restic recorded one, so snapshots from different machines in a shared repository can be distinguished.

- `↑`/`↓` or `j`/`k` select, `Enter` or `→` opens a folder, `Backspace` or `←` goes up.
- Click the up arrow next to the path to return to its parent folder.
- `[` and `]` step to an older or newer snapshot and keep you in the same folder, so you can compare days.
- Click the snapshot label, or press `S`, to choose any snapshot by date, hostname or ID. Search dates as shown or as `YYYY-MM-DD`.
- `R` or **Restore** restores the selected file or folder. The selection stays put when you switch snapshots, and if it is not in a snapshot, nothing is restored.
- `F` or **Restore folder** restores the folder you are in, even an empty one.
- `C` cancels a running restore, from the browser or the job list.
- `Esc` returns to the job list.

Hover over an abbreviated filename or path to see it in full. The snapshot label also shows its full ID on hover.

Each restore lands in its own folder, such as `~/Restored/Home 2026-09-20 0300/notes.md`. Move files back into place yourself, where you can see what you are replacing. A notification says when the restore is done, and clicking it opens the folder. A running restore can be cancelled and keeps going if you close the panel. If it fails or is cancelled partway, the files it already restored stay in its folder, and the browser says where. When a failed restore kept files, clicking its notification opens that folder. If the shell restarts or the plugin reloads mid-restore, restic is told to stop, releases its repository lock, and leaves the partial restore in its folder. If your job's restic command is a wrapper script that does not `exec` restic, the restore instead runs to completion in the background and then releases its lock.

The latest restore result and its **Open folder** action remain in the job list and browser until you dismiss it or start another restore.

Restore waits until the folder's listing for the chosen snapshot has loaded, so it always restores what you see. restic shows filenames that are not valid UTF-8 with a `�`, which can make two different files look identical, so those names cannot be restored one at a time. Restore the folder that contains them instead.

Restore somewhere else with:

```bash
omarchy bar set io.github.orienw.restic restoreDirectory '~/Recovered'
```

## Notifications

When a job fails, falls overdue, has its timer disabled, masked, or stopped, or fails its integrity check, the plugin sends one desktop notification. Clicking it opens the journal of the service with the problem, the backup or its integrity check, in a terminal. Each problem notifies on its own, so an open schedule problem never hides a later failed run. It notifies again for each new failed run, or when a fixed job breaks again, but not on every refresh while a job stays broken, and not when systemd briefly fails to answer. Restarting the shell notifies about problems that are still open. A discovered job whose timer unit is deleted is no longer discovered, so its card leaves the panel without a notification. List it in `jobs.json` to keep watching it.

A repository that is temporarily unreachable, such as a NAS while you are away from home, does not notify. It still shows in the bar and panel.

Turn off all notifications, including restore results, with:

```bash
omarchy bar set io.github.orienw.restic notifications false --json
```

## Update

Update the plugin and restart the shell so every part of it reloads:

```bash
omarchy plugin update io.github.orienw.restic
omarchy restart shell
```

## Remove

```bash
omarchy plugin remove io.github.orienw.restic
```

Removal only removes the Omarchy shell integration. It does not stop or change backup services, timers, repositories, or the optional override file under `~/.config/omarchy-restic/`.

## Not included

Repository creation, prune, unlock, and retention editing are out of scope. Use restic directly.

## Development

Run checks from the repo root without building or installing the plugin. Use the test fixtures for experiments. Even with an empty jobs file, `scripts/restic_status.py` discovers systemd jobs and can query real repositories.

| Change | Focused check |
| --- | --- |
| Discovery, schedules, status and redaction | `PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_restic_status` |
| Snapshot browsing and restore | `PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_restic_browse` |
| QML and Model.js | `tests/lint-qml && tests/test-qml` |
| Panel and keyboard interaction | `tests/test-ui` on Wayland or `tests/test-ui --headless` |
| Manifest | `omarchy plugin validate .` |

While editing, narrow a Python check with a name filter such as `-k discovery`. Check that it selected the intended tests. Before each commit, run the affected checks. The browser imports `restic_status`, so check both modules for shared changes.

For a full check, confirm `restic version` works and `/tmp` is writable. Without restic, Python skips the real restore tests. Keep these tests together so they share one repository initialization. The QML scripts create temporary directories under `/tmp`.

Run `tests/test` once on the finished changes. In Bash, use `set -o pipefail` before filtering output so `tail` or `grep` cannot mask a failure. Reuse a passing result for the same tree and environment.

If `tests/test` skips the UI smoke test, run `tests/test-ui --headless` separately. This requires Sway, wtype and permission to open a private Wayland socket.
