.pragma library

function parseReport(raw) {
  var text = String(raw || "").trim()
  if (text === "") return { ok: false, error: "Collector returned no data" }
  try {
    var report = JSON.parse(text)
    if (!report || report.schemaVersion !== 1 || !Array.isArray(report.jobs))
      return { ok: false, error: "Collector returned an unsupported report" }
    return { ok: true, report: report }
  } catch (error) {
    return { ok: false, error: "Collector returned invalid JSON" }
  }
}

function statusLabel(status) {
  if (status === "healthy") return "All jobs healthy"
  if (status === "running") return "Backup in progress"
  if (status === "attention") return "Backup needs attention"
  return "Backup status unknown"
}

function statusGlyph(status) {
  if (status === "healthy") return "󰄬"
  if (status === "running") return "󰑐"
  if (status === "attention") return "󰅚"
  return "󰋗"
}

function relativeTime(value, nowMs) {
  if (!value) return "Never"
  var timestamp = Date.parse(String(value))
  if (!isFinite(timestamp)) return "Unknown"
  var delta = Math.max(0, (Number(nowMs || Date.now()) - timestamp) / 1000)
  if (delta < 45) return "Just now"
  if (delta < 90) return "1 minute ago"
  if (delta < 3600) return Math.round(delta / 60) + " minutes ago"
  if (delta < 5400) return "1 hour ago"
  if (delta < 86400) return Math.round(delta / 3600) + " hours ago"
  if (delta < 129600) return "1 day ago"
  if (delta < 604800) return Math.round(delta / 86400) + " days ago"
  if (delta < 1209600) return "1 week ago"
  return Math.floor(delta / 604800) + " weeks ago"
}

function futureTime(value, nowMs) {
  if (!value) return "Not scheduled"
  var timestamp = Date.parse(String(value))
  if (!isFinite(timestamp)) return "Unknown"
  var delta = (timestamp - Number(nowMs || Date.now())) / 1000
  if (delta <= 0) return "Due now"
  if (delta < 90) return "In 1 minute"
  if (delta < 3600) return "In " + Math.ceil(delta / 60) + " minutes"
  if (delta < 5400) return "In 1 hour"
  if (delta < 86400) return "In " + Math.round(delta / 3600) + " hours"
  if (delta < 129600) return "In 1 day"
  return "In " + Math.round(delta / 86400) + " days"
}

function formatBytes(value) {
  var bytes = Number(value)
  if (!isFinite(bytes) || bytes < 0) return "Unknown"
  var rounded = Math.round(bytes)
  if (rounded < 1024) return rounded + " B"
  var units = ["KiB", "MiB", "GiB", "TiB", "PiB"]
  var size = bytes
  var index = -1
  do {
    size /= 1024
    index++
  } while (size >= 1024 && index < units.length - 1)
  var digits = size >= 100 ? 0 : size >= 10 ? 1 : 2
  return size.toFixed(digits) + " " + units[index]
}

// restic records a size only for regular files, not for links or pipes.
function entrySize(entry) {
  return typeof entry.size === "number" ? formatBytes(entry.size) : ""
}

function formatDuration(value) {
  var seconds = Number(value)
  if (!isFinite(seconds) || seconds < 0) return "Unknown"
  if (seconds < 60) return Math.max(1, Math.round(seconds)) + "s"
  var totalMinutes = Math.round(seconds / 60)
  if (totalMinutes < 60) return totalMinutes + "m"
  var hours = Math.floor(totalMinutes / 60)
  return hours + "h " + (totalMinutes % 60) + "m"
}

function count(value, singular, plural) {
  var amount = Number(value)
  if (!isFinite(amount)) return "Unknown"
  return Math.round(amount).toLocaleString(Qt.locale(), "f", 0) + " " + (amount === 1 ? singular : plural)
}

function lastRun(job, nowMs) {
  var service = job && job.service ? job.service : null
  var run = service && service.lastRun ? service.lastRun : null
  if (!run) return "No completed run"
  var text = relativeTime(run.finishedAt, nowMs)
  if (run.durationSec !== null && run.durationSec !== undefined)
    text += " · " + formatDuration(run.durationSec)
  return text
}

function nextRun(job, nowMs) {
  return futureTime(job && job.timer ? job.timer.nextRunAt : null, nowMs)
}

function latestSnapshot(job, nowMs) {
  var repository = job && job.repository ? job.repository : null
  var snapshot = repository && repository.latestSnapshot ? repository.latestSnapshot : null
  if (!snapshot) return "No snapshot found"
  var text = relativeTime(snapshot.time, nowMs)
  if (snapshot.id) text += " · " + snapshot.id
  return text
}

function snapshotSummary(job) {
  var repository = job && job.repository ? job.repository : null
  var snapshot = repository && repository.latestSnapshot ? repository.latestSnapshot : null
  var summary = snapshot && snapshot.summary ? snapshot.summary : null
  if (!summary || summary.totalFilesProcessed === undefined) return ""
  var parts = [count(summary.totalFilesProcessed, "file", "files")]
  if (summary.totalBytesProcessed !== undefined) parts.push(formatBytes(summary.totalBytesProcessed) + " scanned")
  if (summary.dataAdded !== undefined) parts.push(formatBytes(summary.dataAdded) + " added")
  return parts.join(" · ")
}

function rawData(job) {
  var stats = job && job.repository && job.repository.stats ? job.repository.stats : null
  return stats && stats.totalSize !== undefined ? formatBytes(stats.totalSize) : "Not available"
}

function snapshotCount(job) {
  var repository = job && job.repository ? job.repository : null
  return count(repository ? repository.snapshotCount : 0, "snapshot", "snapshots")
}

function repositoryState(job, nowMs) {
  var repository = job && job.repository ? job.repository : null
  if (!repository) return "Not configured"
  if (repository.status === "deferred") return "Deferred while repository is in use"
  if (repository.status === "busy") return "Repository busy"
  if (repository.status === "unavailable") return "Unavailable"
  if (repository.status === "stale") return "Cached, refresh failed"
  if (repository.status === "partial") return "Snapshots ready, stats unavailable"
  return repository.checkedAt ? "Checked " + relativeTime(repository.checkedAt, nowMs).toLowerCase() : "Ready"
}

function integrityState(job, nowMs) {
  var integrity = job && job.integrity ? job.integrity : null
  if (!integrity || integrity.status === "not-configured") return "Not configured"
  if (integrity.status === "running") return "Check in progress"
  if (integrity.status === "unknown") return String(integrity.statusText || "Check status unavailable")
  if (integrity.status === "attention") return String(integrity.statusText || "Needs attention")
  if (!integrity.lastSuccessAt) return String(integrity.statusText || "No completed check")
  return "Passed " + relativeTime(integrity.lastSuccessAt, nowMs).toLowerCase()
}

function detailsDefaultOpen(job) {
  if (!job) return false
  if (job.status === "attention") return true
  var repository = job.repository ? job.repository : null
  if (repository) {
    var repositoryStatus = String(repository.status || "")
    if (repositoryStatus === "unavailable" || repositoryStatus === "stale") return true
  }
  var integrity = job.integrity ? job.integrity : null
  return !!(integrity && integrity.status === "attention")
}

function reportMeta(report, refreshing) {
  if (!report || !report.summary || !report.generatedAt)
    return refreshing ? "Refreshing status" : "Waiting for status"
  var jobs = Number(report.summary.jobs || 0)
  if (jobs === 0) return "No Restic jobs found"
  if (report.overallStatus === "attention")
    return count(report.summary.attention, "job", "jobs")
      + (Number(report.summary.attention) === 1 ? " needs attention" : " need attention")
  if (report.overallStatus === "running")
    return count(report.summary.running, "job", "jobs") + " running"
  if (report.overallStatus === "healthy")
    return count(jobs, "job", "jobs") + " checked"
  return "Verification incomplete"
}

function findJob(jobs, jobId) {
  var list = Array.isArray(jobs) ? jobs : []
  for (var i = 0; i < list.length; i++) {
    if (list[i] && String(list[i].id || "") === String(jobId)) return list[i]
  }
  return null
}

function serviceUnit(value) {
  var unit = String(value || "")
  return /^(?:[A-Za-z0-9_.:@-]|\\x[0-9a-f]{2})+\.service$/.test(unit) ? unit : ""
}

function backupUnit(job) {
  return serviceUnit(job && job.service ? job.service.unit : "")
}

// A job can be running while its health still reports an earlier failure,
// so "busy" follows the service itself rather than the health status.
function serviceActive(job) {
  return !!(job && job.service && job.service.active)
}

function activeCount(jobs) {
  return (Array.isArray(jobs) ? jobs : []).filter(serviceActive).length
}

// A missing, masked or still-active unit cannot start a new backup.
function canBackUp(job) {
  return backupUnit(job) !== "" && job.status !== "running" && !serviceActive(job)
    && (!job.service.loadState || job.service.loadState === "loaded")
    && job.service.activeState !== "active"
}

function alertComponent(code) {
  var value = String(code || "")
  if (value.indexOf("timer-") === 0) return "timer"
  if (value.indexOf("integrity-timer") === 0) return "integrity-timer"
  if (value.indexOf("integrity-") === 0) return "integrity"
  if (value.indexOf("repository-") === 0) return "repository"
  return "service"
}

// Whether this report shows a component's current state. A failed query or
// work in progress does not, so its alerts are neither raised nor forgotten
// until the component is seen again.
function componentObserved(job, component) {
  var issues = Array.isArray(job.issues) ? job.issues : []
  for (var i = 0; i < issues.length; i++) {
    if (issues[i] && issues[i].severity === "unknown" && alertComponent(issues[i].code) === component)
      return false
  }
  if (component === "service") return !serviceActive(job)
  if (component === "integrity") return !(job.integrity && (job.integrity.active || job.integrity.status === "running"))
  return true
}

// Every problem worth a notification, each with its own identity, so one
// open problem cannot hide a later failed run.
function alertIssues(job) {
  if (!job) return []
  var issues = Array.isArray(job.issues) ? job.issues : []
  var alerts = []
  for (var i = 0; i < issues.length; i++) {
    var entry = issues[i]
    if (!entry || (entry.severity !== "critical" && entry.severity !== "warning")) continue
    var component = alertComponent(entry.code)
    if (component === "repository" || !componentObserved(job, component)) continue
    var run = null
    if (entry.code === "last-run-failed") run = job.service ? job.service.lastRun : null
    else if (entry.code === "integrity-failed") run = job.integrity ? job.integrity.lastRun : null
    var runId = run ? String(run.invocationId || run.finishedAt || "") : ""
    alerts.push({ key: [job.id, entry.code, runId].join("|"), issue: entry })
  }
  return alerts
}

// Remembers alerts, as key -> job id, until a report shows the problem's
// component without it, so an incomplete report cannot make an open problem
// notify again. Job ids never contain "|".
function nextAlerts(previous, jobs, degraded) {
  var known = {}
  var seen = {}
  var notices = []
  var list = Array.isArray(jobs) ? jobs : []
  var key
  for (var i = 0; i < list.length; i++) {
    var job = list[i]
    var id = String(job.id)
    seen[id] = true
    for (key in previous) {
      if (previous[key] === id && !componentObserved(job, alertComponent(key.split("|")[1])))
        known[key] = id
    }
    var fresh = []
    var alerts = alertIssues(job)
    for (var a = 0; a < alerts.length; a++) {
      known[alerts[a].key] = id
      if (!previous[alerts[a].key]) fresh.push(alerts[a])
    }
    // Integrity problems notify apart, so each notification opens its own journal.
    var integrity = fresh.filter(function(alert) { return alertComponent(alert.issue.code).indexOf("integrity") === 0 })
    var others = fresh.filter(function(alert) { return integrity.indexOf(alert) === -1 })
    if (others.length > 0) notices.push(alertCommand(job, others, backupUnit(job)))
    if (integrity.length > 0)
      notices.push(alertCommand(job, integrity, serviceUnit(job.integrity ? job.integrity.unit : "")))
  }
  if (degraded) {
    for (key in previous) {
      if (!seen[previous[key]]) known[key] = previous[key]
    }
  }
  return { known: known, notices: notices }
}

function alertCommand(job, alerts, unit) {
  var messages = []
  for (var i = 0; i < alerts.length; i++)
    messages.push(String(alerts[i].issue.message || job.statusText || "Open the Restic panel for details"))
  var command = [
    "omarchy-notification-send", "--app-name", "Restic", "-g", "󰁯", "-u", "normal",
    notificationText(String(job.name || job.id) + " backup needs attention"),
    // Notification bodies are StyledText, summaries are plain.
    notificationText(escapeMarkup(messages.join("\n")))
  ]
  if (unit !== "")
    command.push("--exec", "uwsm-app", "--", "xdg-terminal-exec",
      "journalctl", "--user", "--unit", unit, "--pager-end")
  return command
}

// omarchy-notification-send reads a leading "-" as an option, so a job
// named "--urgency=critical" would change the notification instead of
// titling it. A zero-width space keeps such text positional and invisible.
function notificationText(value) {
  var text = String(value)
  return text.charAt(0) === "-" ? "\u200b" + text : text
}

function escapeMarkup(value) {
  return String(value).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
}

function parentPath(path) {
  var value = String(path || "/")
  var index = value.lastIndexOf("/")
  return index <= 0 ? "/" : value.substring(0, index)
}

// Undecodable filename bytes arrive from restic as U+FFFD, so the path may
// name a different file than the one shown.
function exactPath(path) {
  return String(path || "").indexOf("\ufffd") === -1
}

function baseName(path) {
  var value = String(path || "")
  return value.substring(value.lastIndexOf("/") + 1)
}

// The deepest folder shared by every backed-up path, so browsing starts
// where the files are rather than at the filesystem root.
function browseRoot(snapshot) {
  var paths = snapshot && Array.isArray(snapshot.paths) ? snapshot.paths : []
  if (paths.length === 0) return "/"
  var common = String(paths[0]).split("/")
  for (var i = 1; i < paths.length; i++) {
    var parts = String(paths[i]).split("/")
    var shared = 0
    while (shared < common.length && shared < parts.length && common[shared] === parts[shared]) shared++
    common = common.slice(0, shared)
  }
  var root = common.join("/")
  return root.charAt(0) === "/" && root.length > 1 ? root : "/"
}

function snapshotLabel(snapshot) {
  if (!snapshot) return "No snapshot"
  var time = new Date(Date.parse(String(snapshot.time || "")))
  var months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
  var pad = function(value) { return value < 10 ? "0" + value : String(value) }
  var label = isFinite(time.getTime())
    ? months[time.getMonth()] + " " + time.getDate() + ", " + time.getFullYear()
      + " " + pad(time.getHours()) + ":" + pad(time.getMinutes())
    : "Unknown time"
  return [label, snapshot.hostname, snapshot.shortId].filter(Boolean).join(" · ")
}

function snapshotSearchText(snapshot) {
  var time = new Date(Date.parse(String(snapshot.time || "")))
  var localDate = isFinite(time.getTime()) ? Qt.formatDateTime(time, "yyyy-MM-dd") : ""
  return [localDate, snapshot.id].filter(Boolean).join(" · ")
}

function tildePath(path, home) {
  var value = String(path || "")
  var prefix = String(home || "")
  if (prefix === "" || prefix === "/") return value
  if (value === prefix) return "~"
  return value.indexOf(prefix + "/") === 0 ? "~" + value.substring(prefix.length) : value
}

// Where a failed or cancelled restore kept the files it had restored.
function partialFiles(folder, home) {
  return folder ? "Partial files are in " + tildePath(folder, home) : ""
}

function restoreResult(service) {
  if (!service) return ""
  if (service.restoreState === "running") return "Restoring " + service.restoreName + "..."
  if (service.restoreState === "done") return "Restored to " + tildePath(service.restorePath, service.home)
  if (service.restoreState !== "error" && service.restoreState !== "cancelled") return ""
  return [service.restoreState === "cancelled" ? "Restore cancelled" : service.restoreError,
    partialFiles(service.restoreFolder, service.home)].filter(Boolean).join("\n")
}

function restoreNotice(event, name, home) {
  var base = ["omarchy-notification-send", "--app-name", "Restic", "-g", "󰁯", "-u", "normal"]
  if (event.type === "done")
    return base.concat([
      notificationText("Restored " + name),
      notificationText(escapeMarkup(tildePath(event.path, home))),
      "--exec", "uwsm-app", "--", "xdg-open", String(event.folder)
    ])
  var failed = base.concat([
    notificationText("Could not restore " + name),
    notificationText(escapeMarkup([event.error || "Restore failed", partialFiles(event.folder, home)]
      .filter(Boolean).join("\n")))
  ])
  return event.folder ? failed.concat(["--exec", "uwsm-app", "--", "xdg-open", String(event.folder)]) : failed
}
