import QtQuick
import QtTest
import Quickshell
import qs.Commons

ShellRoot {
  id: root

  property bool finished: false
  property int stage: 0
  property var barButton: null
  property real rotationStart: 0

  function fail(message) {
    console.error("TEST FAILURE:", message)
    finished = true
    Qt.exit(1)
  }

  function findBarButton(parent) {
    if (!parent) return null
    if (typeof parent.triggerPress === "function" && "textRotation" in parent) return parent
    for (var i = 0; parent.children && i < parent.children.length; i++) {
      var match = findBarButton(parent.children[i])
      if (match) return match
    }
    return null
  }

  function findByName(parent, name) {
    if (!parent) return null
    if (parent.objectName === name) return parent
    var i
    if (parent.children) {
      for (i = 0; i < parent.children.length; i++) {
        var childMatch = findByName(parent.children[i], name)
        if (childMatch) return childMatch
      }
    }
    if (parent.contentItem && parent.contentItem !== parent) {
      var contentMatch = findByName(parent.contentItem, name)
      if (contentMatch) return contentMatch
    }
    return null
  }

  function findText(parent, text) {
    if (!parent) return null
    if (parent !== undefined && typeof parent.text === "string" && parent.text === text && "implicitWidth" in parent
        && parent.textFormat !== undefined) return parent
    for (var i = 0; parent.children && i < parent.children.length; i++) {
      var match = findText(parent.children[i], text)
      if (match) return match
    }
    return null
  }

  function literalTextCount(parent) {
    if (!parent) return 0
    var count = 0
    if (typeof parent.text === "string" && parent.text.indexOf("_LITERAL") !== -1) {
      if (parent.textFormat !== Text.PlainText) {
        root.fail("external text was interpreted as markup")
        return -100
      }
      count++
    }
    for (var i = 0; parent.children && i < parent.children.length; i++)
      count += literalTextCount(parent.children[i])
    return count
  }

  TestEvent {
    id: events
  }

  QtObject {
    id: fakeService

    property bool refreshing: false
    property string overallStatus: "attention"
    property string lastError: ""
    property string configError: ""
    property string generatedAt: "2026-08-17T12:00:00Z"
    property int refreshCalls: 0
    property var refreshForces: []
    property string startingJob: ""
    property int activeJobs: 0
    property string actionError: ""
    property var backupCalls: []
    property string jobsFile: "/nonexistent/jobs.json"
    property string browsePath: Quickshell.env("RESTIC_PLUGIN_DIR") + "/tests/fake-browse.py"
    property string home: "/home/test"
    property string restoreState: ""
    property string restoreName: ""
    property real restorePercent: -1
    property string restorePath: ""
    property string restoreError: ""
    property string restoreFolder: ""
    property var restoreCalls: []
    property int cancelCalls: 0
    property var report: ({
      schemaVersion: 1,
      generatedAt: generatedAt,
      overallStatus: overallStatus,
      summary: { jobs: 2, healthy: 1, running: 0, attention: 1, unknown: 0 },
      jobs: jobs
    })
    property var jobs: [
      {
        id: "home",
        name: "Home",
        status: "healthy",
        statusText: "Last run completed successfully",
        service: { unit: "restic-home.service", lastRun: { finishedAt: "2026-08-17T11:00:00Z", durationSec: 3, result: "success" } },
        timer: { nextRunAt: "2026-08-18T03:30:00Z" },
        repository: {
          status: "ready",
          checkedAt: "2026-08-17T11:59:00Z",
          snapshotCount: 4,
          latestSnapshot: {
            id: "a36afc8f",
            time: "2026-08-17T11:00:00Z",
            summary: { totalFilesProcessed: 11520, totalBytesProcessed: 2039661056, dataAdded: 48007632 }
          },
          stats: { totalSize: 604758931 }
        },
        integrity: { status: "not-configured", lastSuccessAt: null },
        logTail: []
      },
      {
        id: "dropbox",
        name: "<b>NAME_LITERAL</b>",
        status: "attention",
        statusText: "Last run failed <i>STATUS_LITERAL</i>",
        service: { unit: "restic-dropbox.service", lastRun: { finishedAt: "2026-08-17T10:55:00Z", durationSec: 4, result: "failed" } },
        timer: { nextRunAt: "2026-08-18T03:50:00Z" },
        repository: { status: "stale", checkedAt: "2026-08-17T10:00:00Z", snapshotCount: 2, latestSnapshot: null, stats: {} },
        integrity: { status: "not-configured", lastSuccessAt: null },
        logTail: ["Backup log <b>LOG_LITERAL</b>"]
      }
    ]

    function refresh(forceRepositories) {
      refreshCalls++
      refreshForces = refreshForces.concat([forceRepositories === true])
      return forceRepositories ? "forced" : "started"
    }

    function backupNow(jobId) {
      backupCalls = backupCalls.concat([jobId])
      return "started"
    }

    function restoreEntry(jobId, snapshot, entry) {
      restoreCalls = restoreCalls.concat([[jobId, snapshot.shortId, entry.path, entry.type]])
      return "started"
    }

    function clearRestore() {}
    function cancelRestore() { cancelCalls++ }
    function openRestoreFolder() {}
  }

  QtObject {
    id: fakeShell
    function serviceFor(pluginId) {
      return pluginId === "io.github.orienw.restic" ? fakeService : null
    }
  }

  QtObject {
    id: fakeBar

    property var shell: fakeShell
    property color foreground: "#f0f0f0"
    property color barForeground: foreground
    property color urgent: "#ff6666"
    property color background: "#111111"
    property string fontFamily: "sans-serif"
    property string position: "top"
    property int barSize: 30
    property int sizeHorizontal: 30
    property bool vertical: false
    property bool foregroundAnimationEnabled: false
    property var activePopout: null
    property var clickTargets: []

    function requestPopout(owner) { activePopout = owner }
    function releasePopout(owner) { if (activePopout === owner) activePopout = null }
    function switchPanelFrom(owner, direction) { return false }
    function targetBelongsToWindow(target, window) { return true }
    function showTooltip(item, text) {}
    function hideTooltip(item) {}
    function registerClickTarget(item) {}
    function unregisterClickTarget(item) {}
    function moduleWidgets(moduleName) { return [] }
  }

  FloatingWindow {
    id: testWindow
    visible: true
    color: "transparent"
    implicitWidth: 60
    implicitHeight: 30

    Item {
      id: anchor
      anchors.fill: parent
    }

    Loader {
      id: widgetLoader
      anchors.fill: parent
      source: "file://" + Quickshell.env("RESTIC_PLUGIN_DIR") + "/BarWidget.qml"
      onLoaded: item.bar = fakeBar
    }
  }

  Loader {
    id: panelLoader
    source: "file://" + Quickshell.env("RESTIC_PLUGIN_DIR") + "/Panel.qml"
    onLoaded: {
      item.bar = fakeBar
      item.anchorItem = anchor
    }
  }

  Timer {
    interval: 100
    running: true
    repeat: true
    onTriggered: {
      if (panelLoader.status === Loader.Error || widgetLoader.status === Loader.Error) {
        root.fail("a UI entry point failed to load")
        return
      }
      if (panelLoader.status !== Loader.Ready || widgetLoader.status !== Loader.Ready) return

      var panel = panelLoader.item
      var widget = widgetLoader.item
      if (root.stage === 0) {
        if (panel.jobs.length !== 2 || widget.resticService !== fakeService || widget.status !== "attention") {
          root.fail("UI did not resolve the service state")
          return
        }
        root.barButton = root.findBarButton(widget)
        if (!root.barButton) {
          root.fail("bar button was not created")
          return
        }
        if (!events.mouseClick(
            root.barButton,
            root.barButton.width / 2,
            root.barButton.height / 2,
            Qt.LeftButton,
            Qt.NoModifier,
            -1
        )) {
          root.fail("the bar window did not accept pointer input")
          return
        }
        if (!widget.opened || fakeService.refreshCalls !== 1 || fakeService.refreshForces[0] !== false) {
          root.fail("the bar button did not open and refresh the panel")
          return
        }
        var homeCard = panel.jobCard("home")
        var dropboxCard = panel.jobCard("dropbox")
        if (!homeCard) {
          root.fail("healthy job card was not created")
          return
        }
        if (homeCard.detailsExpanded) {
          root.fail("healthy job details should start collapsed")
          return
        }
        if (!dropboxCard || !dropboxCard.detailsExpanded) {
          root.fail("attention job details should start open")
          return
        }
        if (root.literalTextCount(dropboxCard) !== 3) {
          root.fail("job names, status messages, and logs were not all rendered literally")
          return
        }
        var homeToggle = root.findByName(homeCard, "jobDetailsToggle-home")
        if (!homeToggle || homeToggle.height < 1 || homeToggle.width < 1) {
          root.fail("healthy job details toggle was not laid out")
          return
        }
        homeCard.toggleDetails()
        if (!homeCard.detailsExpanded) {
          root.fail("toggling details did not expand the healthy job")
          return
        }
        root.stage = 1
        return
      }

      if (root.stage === 1) {
        fakeService.jobs = fakeService.jobs.slice()
        root.stage = 2
        return
      }

      if (root.stage === 2) {
        if (!panel.jobCard("home") || panel.jobCard("home").detailsExpanded !== true) {
          root.fail("healthy job details did not survive a jobs refresh")
          return
        }
        if (!panel.jobCard("dropbox") || panel.jobCard("dropbox").detailsExpanded !== true) {
          root.fail("attention job details did not survive a jobs refresh")
          return
        }
        root.stage = 3
        return
      }

      if (root.stage === 3) {
        if (!events.keyClickChar("R", Qt.NoModifier, -1)) {
          root.fail("the panel window did not accept keyboard input")
          return
        }
        root.stage = 4
        return
      }

      if (root.stage === 4) {
        if (fakeService.refreshCalls !== 2 || fakeService.refreshForces[1] !== true) {
          root.fail("the R key did not force a repository refresh")
          return
        }
        var backupButton = root.findByName(panel.jobCard("home"), "backupButton-home")
        if (!backupButton || !backupButton.enabled || backupButton.text !== "Back up now") {
          root.fail("the backup button was not offered for an idle job")
          return
        }
        if (!events.keyClickChar("b", Qt.NoModifier, -1)) {
          root.fail("the panel window did not accept the backup key")
          return
        }
        if (fakeService.backupCalls.length !== 0) {
          root.fail("the backup key acted without a selected job")
          return
        }
        events.keyClick(Qt.Key_Down, Qt.NoModifier, -1)
        events.keyClickChar("b", Qt.NoModifier, -1)
        root.stage = 45
        return
      }

      if (root.stage === 45) {
        if (fakeService.backupCalls.join() !== "home") {
          root.fail("the backup key did not start the selected job")
          return
        }
        var selectedPanel = root.findByName(widget, "resticPanel")
        var selectedCard = selectedPanel.jobCard("home")
        var expanded = selectedCard.detailsExpanded
        events.keyClickChar("d", Qt.NoModifier, -1)
        if (selectedCard.detailsExpanded === expanded) {
          root.fail("D did not toggle the selected job's details")
          return
        }
        events.keyClickChar("d", Qt.NoModifier, -1)
        fakeService.startingJob = "home"
        var startingButton = root.findByName(panel.jobCard("home"), "backupButton-home")
        if (startingButton.enabled || startingButton.text !== "Starting...") {
          root.fail("a starting job still offered another backup")
          return
        }
        fakeService.startingJob = ""
        fakeService.jobs = [fakeService.jobs[1], fakeService.jobs[0]]
        events.keyClickChar("b", Qt.NoModifier, -1)
        if (fakeService.backupCalls.join() !== "home,home") {
          root.fail("reordered jobs moved the selection to another job: " + fakeService.backupCalls.join())
          return
        }
        if (!events.keyClick(Qt.Key_Return, Qt.NoModifier, -1)) {
          root.fail("the panel window did not accept Enter")
          return
        }
        root.stage = 46
        return
      }

      var livePanel = root.findByName(widget, "resticPanel")
      var browser = livePanel ? livePanel.snapshotBrowser : null
      if (root.stage === 46) {
        if (!livePanel || !livePanel.browsingJob || livePanel.browsingJob.id !== "home") {
          root.fail("Enter on the selected job did not open its snapshots")
          return
        }
        if (browser.loading || browser.entries.length === 0) return
        if (browser.snapshots.length !== 2 || browser.path !== "/home/test"
            || browser.entries[0].name !== "Documents" || browser.selectedIndex !== -1) {
          root.fail("the browser did not open the newest snapshot at the backed-up folder")
          return
        }
        if (root.literalTextCount(browser) !== 1) {
          root.fail("snapshot entry names were not rendered literally")
          return
        }
        events.keyClick(Qt.Key_Down, Qt.NoModifier, -1)
        events.keyClickChar("s", Qt.NoModifier, -1)
        root.stage = 461
        return
      }

      if (root.stage === 461) {
        if (!browser.choosingSnapshot) return
        events.keyClick(Qt.Key_Return, Qt.NoModifier, -1)
        root.stage = 462
        return
      }

      if (root.stage === 462) {
        if (browser.choosingSnapshot) return
        if (browser.path !== "/home/test" || !browser.selectedEntry || browser.selectedEntry.name !== "Documents") {
          root.fail("Enter in the snapshot chooser also opened the selected folder")
          return
        }
        events.keyClick(Qt.Key_Right, Qt.NoModifier, -1)
        root.stage = 47
        return
      }

      if (root.stage === 47) {
        if (browser.loading || browser.path !== "/home/test/Documents" || browser.entries.length !== 1) return
        events.keyClick(Qt.Key_Down, Qt.NoModifier, -1)
        events.keyClickChar("s", Qt.NoModifier, -1)
        root.stage = 471
        return
      }

      if (root.stage === 471) {
        if (!browser.choosingSnapshot) {
          root.fail("S did not open the snapshot chooser")
          return
        }
        events.keyClickChar("r", Qt.NoModifier, -1)
        if (fakeService.restoreCalls.length !== 0) {
          root.fail("typing in snapshot search started a restore")
          return
        }
        events.keyClick(Qt.Key_Backspace, Qt.NoModifier, -1)
        var date = Qt.formatDateTime(new Date(browser.snapshots[1].time), "yyyy-MM-dd")
        for (var i = 0; i < date.length; i++) events.keyClickChar(date[i], Qt.NoModifier, -1)
        events.keyClick(Qt.Key_Return, Qt.NoModifier, -1)
        root.stage = 472
        return
      }

      if (root.stage === 472) {
        if (browser.loading || browser.snapshotIndex !== 1 || browser.entries.length !== 1) return
        events.keyClickChar("s", Qt.NoModifier, -1)
        root.stage = 473
        return
      }

      if (root.stage === 473) {
        var fullId = "b".repeat(64)
        for (var i = 0; i < fullId.length; i++) events.keyClickChar(fullId[i], Qt.NoModifier, -1)
        var picker = root.findByName(browser, "snapshotPicker")
        if (picker.filtered.length !== 1 || picker.filtered[0].value !== fullId) {
          root.fail("the snapshot chooser could not find a full snapshot ID")
          return
        }
        events.keyClick(Qt.Key_Return, Qt.NoModifier, -1)
        root.stage = 474
        return
      }

      if (root.stage === 474) {
        if (browser.loading || browser.snapshotIndex !== 0 || browser.entries.length !== 1) return
        events.keyClickChar("s", Qt.NoModifier, -1)
        root.stage = 475
        return
      }

      if (root.stage === 475) {
        var displayedDate = Qt.formatDateTime(new Date(browser.snapshots[0].time), "yyyy-MM-dd")
        for (var i = 0; i < displayedDate.length; i++) events.keyClickChar(displayedDate[i], Qt.NoModifier, -1)
        var picker = root.findByName(browser, "snapshotPicker")
        if (picker.filtered.length !== 1 || picker.filtered[0].value !== browser.snapshots[0].id) {
          root.fail("the displayed date also matched another snapshot's UTC date")
          return
        }
        events.keyClick(Qt.Key_Return, Qt.NoModifier, -1)
        root.stage = 476
        return
      }

      if (root.stage === 476) {
        if (browser.choosingSnapshot) return
        browser.switchSnapshot(1)
        root.stage = 48
        return
      }

      if (root.stage === 48) {
        if (browser.loading || browser.snapshotIndex !== 1 || browser.entries.length !== 1) return
        var picker = root.findByName(browser, "snapshotPicker")
        browser.switchSnapshot(-1)
        if (picker.value !== "b".repeat(64)) {
          root.fail("arrow navigation left the chooser label on the previous snapshot")
          return
        }
        browser.switchSnapshot(1)
        if (!browser.listingReady) return
        if (browser.path !== "/home/test/Documents") {
          root.fail("switching snapshots left the current folder")
          return
        }
        events.keyClick(Qt.Key_Down, Qt.NoModifier, -1)
        events.keyClickChar("r", Qt.NoModifier, -1)
        if (JSON.stringify(fakeService.restoreCalls)
            !== JSON.stringify([["home", "aaaaaaaa", "/home/test/Documents/notes.md", "file"]])) {
          root.fail("R did not restore the selected file from the chosen snapshot: "
            + JSON.stringify(fakeService.restoreCalls))
          return
        }
        fakeService.restoreState = "running"
        events.keyClickChar("c", Qt.NoModifier, -1)
        if (fakeService.cancelCalls !== 1) {
          root.fail("C did not cancel the running restore")
          return
        }
        fakeService.restoreState = ""
        var upButton = root.findByName(browser, "parentFolderButton")
        if (!upButton || !events.mouseClick(upButton, upButton.width / 2, upButton.height / 2,
            Qt.LeftButton, Qt.NoModifier, -1)) {
          root.fail("the parent folder button did not accept pointer input")
          return
        }
        root.stage = 49
        return
      }

      if (root.stage === 49) {
        if (browser.path !== "/home/test" || browser.selectedEntry === null
            || browser.selectedEntry.name !== "Documents") {
          root.fail("going up did not return to the parent with the folder selected")
          return
        }
        browser.navigate("/home/test/Long", "")
        root.stage = 491
        return
      }

      if (root.stage === 491) {
        if (!browser.listingReady) return
        browser.moveSelection(1)
        root.stage = 492
        return
      }

      if (root.stage === 492) {
        var restoreButton = root.findByName(browser, "restoreButton")
        var label = restoreButton ? root.findText(restoreButton, restoreButton.text) : null
        var labelEnd = label ? label.mapToItem(restoreButton, label.implicitWidth, 0).x : Infinity
        if (!label || labelEnd > restoreButton.width) {
          root.fail("a long file name overflowed the restore button onto its neighbor: "
            + labelEnd + " > " + (restoreButton ? restoreButton.width : "missing"))
          return
        }
        events.keyClick(Qt.Key_Escape, Qt.NoModifier, -1)
        if (livePanel.browsingJob || !widget.opened) {
          root.fail("Escape in the browser did not return to the job list")
          return
        }
        var retryJobs = JSON.parse(JSON.stringify(fakeService.jobs))
        retryJobs.forEach(function(job) { if (job.id === "dropbox") job.service.active = true })
        fakeService.jobs = retryJobs
        fakeService.activeJobs = 1
        root.stage = 50
        return
      }

      if (root.stage === 50) {
        var retryButton = root.findByName(livePanel.jobCard("dropbox"), "backupButton-dropbox")
        if (!retryButton || retryButton.text !== "Backing up..." || !retryButton.iconSpinning) {
          root.fail("a retry of a failed job was not shown as running")
          return
        }
        if (root.barButton.text !== "󰑐") {
          root.fail("the bar did not show a running retry of a failed job")
          return
        }
        var bothJobs = fakeService.jobs
        fakeService.jobs = bothJobs.filter(function(job) { return job.id !== "home" })
        events.keyClickChar("b", Qt.NoModifier, -1)
        if (fakeService.backupCalls.join() !== "home,home") {
          root.fail("a removed selection fell through to another job: " + fakeService.backupCalls.join())
          return
        }
        fakeService.jobs = bothJobs
        fakeService.activeJobs = 0
        if ("reduceMotion" in Style) Style.reduceMotion = false
        fakeService.overallStatus = "running"
        root.rotationStart = root.barButton.textRotation
        root.stage = 5
        return
      }

      if (root.stage === 5) {
        if (widget.status !== "running"
            || Math.abs(root.barButton.textRotation - root.rotationStart) < 1) {
          root.fail("the running state did not animate the bar icon")
          return
        }
        fakeService.overallStatus = "healthy"
        root.stage = 51
        return
      }

      if (root.stage === 51) {
        if (root.barButton.textRotation !== 0) {
          root.fail("the idle bar icon kept the spinner's rotation")
          return
        }
        if ("reduceMotion" in Style) {
          fakeService.overallStatus = "running"
          Style.reduceMotion = true
        }
        root.stage = 52
        return
      }

      if (root.stage === 52) {
        if (root.barButton.textRotation !== 0) {
          root.fail("the running bar icon spun with reduced motion enabled")
          return
        }
        if (!events.keyClick(Qt.Key_Escape, Qt.NoModifier, -1)) {
          root.fail("the panel window did not accept Escape")
          return
        }
        root.stage = 6
        return
      }

      if (widget.opened) {
        root.fail("Escape did not close the panel")
        return
      }

      console.log("UI smoke tests passed")
      root.finished = true
      stop()
      Qt.quit()
    }
  }

  Timer {
    interval: 30000
    running: true
    repeat: false
    onTriggered: if (!root.finished) root.fail("UI smoke test timed out at stage " + root.stage)
  }
}
