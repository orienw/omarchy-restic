import QtQuick
import Quickshell

ShellRoot {
  id: root

  property int stage: 0
  property bool finished: false

  function fail(message) {
    console.error("TEST FAILURE:", message)
    finished = true
    Qt.exit(1)
  }

  function findByName(parent, name) {
    if (parent.objectName === name) return parent
    for (var i = 0; parent.children && i < parent.children.length; i++) {
      var match = findByName(parent.children[i], name)
      if (match) return match
    }
    return null
  }

  QtObject {
    id: fakeService

    property string jobsFile: "/nonexistent/jobs.json"
    property string browsePath: Quickshell.env("RESTIC_PLUGIN_DIR") + "/tests/fake-browse.py"
    property string home: "/home/test"
    property string restoreState: "done"
    property string restoreName: ""
    property real restorePercent: -1
    property string restoreError: ""
    property string restoreFolder: ""
    property string restorePath: "/home/test/Restored/Home/notes.md"
    property var restoreCalls: []

    function restoreEntry(jobId, snapshot, entry) {
      restoreCalls = restoreCalls.concat([[snapshot.shortId, entry.path, entry.type]])
      return "started"
    }
    function clearRestore() { restoreState = "" }
  }

  FloatingWindow {
    visible: true
    implicitWidth: 420
    implicitHeight: 600

    Loader {
      id: loader
      width: 420
      height: 600
      source: "file://" + Quickshell.env("RESTIC_PLUGIN_DIR") + "/SnapshotBrowser.qml"
      onLoaded: {
        item.service = fakeService
        item.open({ id: "home", name: "Home" })
      }
    }
  }

  // Switch as soon as the opening request has been dispatched, before
  // the helper can deliver its listing.
  Connections {
    target: loader.item
    function onLoadingChanged() {
      if (!target.loading) return
      if (!loader.visible) {
        root.fail("a query started after leaving the browser")
        return
      }
      if (!target.snapshot || (root.stage !== 72 && root.stage !== 74)) return
      Qt.callLater(function() {
        if (!loader.item.loading || loader.item.listingReady) {
          root.fail("missed the opening listing at stage " + root.stage)
          return
        }
        loader.item.switchSnapshot(1)
        root.stage++
      })
    }
  }

  Timer {
    interval: 20
    running: true
    repeat: true
    onTriggered: {
      var browser = loader.item
      if (loader.status === Loader.Error) {
        root.fail("the snapshot browser failed to load")
        return
      }
      if (!browser || browser.loading) return

      if (root.stage === 0) {
        if (browser.path !== "/home/test" || browser.entries.length !== 4) return
        if (fakeService.restoreState !== "done") {
          root.fail("opening the browser discarded the background restore result")
          return
        }
        browser.navigate("/home/test/Documents", "")
        root.stage = 1
        return
      }

      if (root.stage === 1) {
        browser.moveSelection(1)
        if (!browser.selectedEntry || browser.selectedEntry.name !== "notes.md") {
          root.fail("the file was not selectable")
          return
        }
        browser.chooseSnapshot("a".repeat(64))
        if (browser.restoreTarget !== null) {
          root.fail("a restore target was offered before the older listing loaded")
          return
        }
        browser.restoreSelected()
        if (fakeService.restoreCalls.length !== 0) {
          root.fail("restoring during a snapshot switch widened the restore: "
            + JSON.stringify(fakeService.restoreCalls))
          return
        }
        root.stage = 2
        return
      }

      if (root.stage === 2) {
        if (!browser.selectedEntry || browser.selectedEntry.name !== "notes.md") {
          root.fail("the selection did not follow the file into the older snapshot")
          return
        }
        browser.restoreSelected()
        if (JSON.stringify(fakeService.restoreCalls)
            !== JSON.stringify([["aaaaaaaa", "/home/test/Documents/notes.md", "file"]])) {
          root.fail("the file was not restored from the older snapshot")
          return
        }
        browser.switchSnapshot(-1)
        var keep = {}
        keep[browser.listingKey(browser.path)] = browser.listings[browser.listingKey(browser.path)]
        browser.listings = keep
        browser.switchSnapshot(1)
        browser.switchSnapshot(-1)
        browser.restoreSelected()
        browser.restoreFolder()
        if (JSON.stringify(fakeService.restoreCalls.slice(1)) !== JSON.stringify([
            ["bbbbbbbb", "/home/test/Documents/notes.md", "file"],
            ["bbbbbbbb", "/home/test/Documents", "dir"]])) {
          root.fail("a quick switch back widened the file restore or mixed it with the folder: "
            + JSON.stringify(fakeService.restoreCalls))
          return
        }
        root.stage = 21
        return
      }

      if (root.stage === 21) {
        if (!browser.selectedEntry || browser.selectedEntry.name !== "notes.md") {
          root.fail("a late older listing disturbed the selection")
          return
        }
        browser.navigate("/home/test/Empty", "")
        root.stage = 22
        return
      }

      if (root.stage === 22) {
        if (!browser.listingReady || !browser.folderRestorable) {
          root.fail("an existing empty folder could not be restored")
          return
        }
        browser.navigate("/home/test/Gone", "")
        root.stage = 23
        return
      }

      if (root.stage === 23) {
        if (!browser.listingReady || browser.folderRestorable) {
          root.fail("a folder missing from the snapshot was offered for restore")
          return
        }
        fakeService.restoreCalls = fakeService.restoreCalls.slice(0, 1)
        browser.switchSnapshot(1)
        browser.navigate("/home/test/Documents", "")
        root.stage = 24
        return
      }

      if (root.stage === 24) {
        browser.switchSnapshot(-1)
        browser.navigate("/home/test/Pictures", "")
        root.stage = 3
        return
      }

      if (root.stage === 3) {
        if (browser.snapshotIndex !== 0 || browser.path !== "/home/test/Pictures") {
          root.fail("the browser did not stay on the newer snapshot's folder")
          return
        }
        browser.switchSnapshot(1)
        browser.switchSnapshot(-1)
        root.stage = 4
        return
      }

      if (root.stage === 4) {
        if (browser.error !== "" || browser.entries.length !== 1 || browser.snapshotIndex !== 0) {
          root.fail("a stale error from the older snapshot covered the current listing: " + browser.error)
          return
        }
        browser.switchSnapshot(1)
        root.stage = 5
        return
      }

      if (root.stage === 5) {
        if (browser.error.indexOf("not found") === -1) {
          root.fail("the current listing's own error was not shown")
          return
        }
        browser.open({ id: "single", name: "Single file" })
        root.stage = 6
        return
      }

      if (root.stage === 6) {
        if (!browser.listingReady) return
        if (browser.path !== "/home/test" || !browser.selectedEntry || browser.selectedEntry.name !== "config.toml") {
          root.fail("a single-file snapshot did not open at its folder with the file selected: " + browser.path)
          return
        }
        browser.open({ id: "empty", name: "Empty" })
        root.stage = 60
        return
      }

      if (root.stage === 60) {
        if (browser.selectedName !== "" || browser.folderExists || browser.restoreLabel() !== "Restore") {
          root.fail("a job without snapshots kept the previous job's selection: " + browser.restoreLabel())
          return
        }
        browser.open({ id: "home", name: "Home" })
        root.stage = 61
        return
      }

      if (root.stage === 61) {
        if (!browser.listingReady) return
        browser.navigate("/home/test/Swap", "")
        root.stage = 7
        return
      }

      if (root.stage === 7) {
        browser.moveSelection(1)
        browser.switchSnapshot(1)
        root.stage = 71
        return
      }

      if (root.stage === 71) {
        if (browser.path !== "/home/test/Swap" || browser.selectedName !== "inside.txt"
            || browser.restoreTarget !== null || browser.folderRestorable) {
          root.fail("a folder that is a symlink in another snapshot redirected the selection: "
            + browser.path + " " + browser.selectedName)
          return
        }
        browser.open({ id: "swaproot", name: "Swap root" })
        root.stage = 72
        return
      }

      if (root.stage === 73) {
        if (!browser.listingReady) return
        if (browser.path !== "/home/test/Swap" || browser.selectedName !== ""
            || browser.restoreTarget !== null || browser.folderRestorable) {
          root.fail("switching during the first listing still redirected to the parent: "
            + browser.path + " " + browser.selectedName)
          return
        }
        browser.open({ id: "linkroot", name: "Link root" })
        root.stage = 74
        return
      }

      if (root.stage === 75) {
        if (!browser.listingReady) return
        browser.moveSelection(1)
        browser.switchSnapshot(-1)
        root.stage = 76
        return
      }

      if (root.stage === 76) {
        if (!browser.listingReady) return
        if (browser.path !== "/home/test/Swap" || browser.selectedName !== "inside.txt"
            || browser.restoreTarget !== null || browser.folderRestorable) {
          root.fail("switching back to the newest snapshot redirected the selection: "
            + browser.path + " " + browser.selectedName)
          return
        }
        browser.open({ id: "relative", name: "Relative" })
        root.stage = 77
        return
      }

      if (root.stage === 77) {
        if (!browser.listingReady) return
        if (browser.path !== "/" || browser.entries.length !== 1 || browser.entries[0].name !== "Relative") {
          root.fail("a relative-path snapshot did not open at its root: " + browser.path)
          return
        }
        browser.navigate("/First", "")
        browser.navigate("/Queued", "")
        loader.visible = false
        root.stage = 78
        return
      }

      if (root.stage === 78) {
        if (browser.listings[browser.listingKey("/Queued")]) {
          root.fail("a queued listing still ran after leaving the browser")
          return
        }
        loader.visible = true
        browser.open({ id: "home", name: "Home" })
        loader.visible = false
        root.stage = 79
        return
      }

      if (root.stage === 79) {
        if (browser.snapshots.length !== 0 || Object.keys(browser.listings).length !== 0) {
          root.fail("opening a job kept querying after leaving the browser")
          return
        }
        loader.visible = true
        root.stage = 8
        return
      }

      if (root.stage === 8) {
        loader.height = 400
        fakeService.restoreState = "error"
        fakeService.restoreError = "A long repository error while restoring files. ".repeat(10)
        root.stage = 9
        return
      }

      if (root.stage === 9) {
        if (!browser.interactive || browser.contentHeight <= browser.height) {
          root.fail("a short browser could not scroll to its restore result")
          return
        }
        browser.contentY = browser.contentHeight - browser.height
        var dismiss = root.findByName(browser, "dismissRestoreButton")
        var point = dismiss.mapToItem(browser, 0, 0)
        if (point.y < 0 || point.y + dismiss.height > browser.height) {
          root.fail("the restore result action was outside the scrolled browser: "
            + [point.y, dismiss.height, browser.height, browser.contentHeight, browser.contentY].join(", "))
          return
        }
      } else {
        root.fail("unexpected browser stage " + root.stage)
        return
      }

      console.log("browser tests passed")
      root.finished = true
      stop()
      Qt.quit()
    }
  }

  Timer {
    interval: 10000
    running: true
    repeat: false
    onTriggered: if (!root.finished) root.fail("browser test timed out at stage " + root.stage)
  }
}
