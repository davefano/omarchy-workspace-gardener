import QtQuick
import Quickshell
import Quickshell.Io
import Quickshell.Hyprland
import Quickshell.Wayland
import "Model.js" as Model

Item {
    id: root
    property var shell: null
    property bool locked: true
    property bool lockStatusKnown: false
    readonly property string lockStatusError: lockStatusKnown ? "" : "Could not read the screen lock state. Check `omarchy-shell lock isLocked`."
    readonly property string stateDir: (Quickshell.env("XDG_STATE_HOME") || Quickshell.env("HOME") + "/.local/state") + "/omarchy/gardener"
    property var usageData: null
    property int focusedId: 0
    property string focusedMonitor: ""
    property var specials: ({})
    property bool ready: false
    property bool frozen: false
    property bool counting: false
    property string error: ""
    property string transaction: ""

    ElapsedTimer { id: elapsed }

    function settle() {
        var ms = elapsed.restartMs();
        if (ready) Model.account(usageData, focusedId, ms, Date.now(), counting);
    }
    function updateCounting() {
        counting = ready && !frozen && !locked && !idle.isIdle && focusedId > 0 && !specials[focusedMonitor];
    }
    function persist() {
        if (!ready) return;
        stateFile.setText(JSON.stringify(usageData));
    }
    function boundary() {
        settle();
        updateCounting();
        if (!counting) persist();
    }
    function resumeTracking(focusedIdStr) {
        const focused = Number(focusedIdStr);
        if (focused > 0) root.focusedId = focused;
        root.frozen = false;
        root.transaction = "";
        lease.stop();
        Hyprland.refreshMonitors();
        Hyprland.refreshWorkspaces();
        elapsed.restartMs();
        root.updateCounting();
    }
    onLockedChanged: boundary()

    Process {
        id: lockStatus
        property bool receivedExit: false
        command: ["omarchy-shell", "lock", "isLocked"]
        stdout: StdioCollector { id: lockOutput }
        onRunningChanged: {
            if (running) receivedExit = false;
            else Qt.callLater(function() {
                // FailedToStart stops the process without emitting exited.
                if (!lockStatus.running && !lockStatus.receivedExit) {
                    root.lockStatusKnown = false;
                    root.locked = true;
                }
            });
        }
        onExited: function(exitCode, exitStatus) {
            receivedExit = true;
            var value = lockOutput.text.trim();
            root.lockStatusKnown = exitCode === 0 && exitStatus === 0 && (value === "true" || value === "false");
            root.locked = !root.lockStatusKnown || value === "true";
        }
    }
    Timer {
        interval: 2000
        repeat: true
        running: root.ready && !idle.isIdle
        triggeredOnStart: true
        onTriggered: {
            if (!lockStatus.running) {
                lockStatus.receivedExit = false;
                lockStatus.running = true;
            }
        }
    }

    function receive(event) {
        if (!ready || frozen) return;
        var name = String(event.name);
        if (["workspacev2", "focusedmonv2", "activespecialv2", "destroyworkspacev2", "createworkspacev2"].indexOf(name) < 0) return;
        var parts = String(event.data).split(",");
        settle();
        if (name === "workspacev2") focusedId = Number(parts[0]);
        if (name === "focusedmonv2") { focusedMonitor = parts[0]; focusedId = Number(parts[1]); }
        if (name === "activespecialv2") specials[parts[2]] = Number(parts[0]) !== 0;
        if (name === "destroyworkspacev2" || name === "createworkspacev2") delete usageData.seconds[parts[0]];
        updateCounting();
    }
    Connections {
        target: Hyprland
        function onRawEvent(event) { root.receive(event); }
    }
    IdleMonitor {
        id: idle
        enabled: root.ready
        timeout: 120
        respectInhibitors: false
        onIsIdleChanged: root.boundary()
    }
    Timer {
        interval: 60000
        repeat: true
        running: root.counting
        onTriggered: { root.settle(); root.persist(); }
    }
    // A killed CLI must not leave accounting paused forever. Keep the journal
    // for explicit recovery rather than guessing at a half-finished renumber.
    Timer {
        id: lease
        interval: 120000
        onTriggered: { root.error = "Cleanup interrupted; run gardener recover."; root.persist(); }
    }
    FileView {
        id: stateFile
        path: root.stateDir + "/state.json"
        blockLoading: true
        blockWrites: true
        atomicWrites: true
        printErrors: false
        onSaveFailed: { root.error = "Could not save workspace usage."; }
    }
    Process {
        id: bootstrap
        command: ["python3", decodeURIComponent(Qt.resolvedUrl("gardener.py").toString().replace("file://", "")), "snapshot"]
        stdout: StdioCollector {
            onStreamFinished: {
                try {
                    const snapshot = JSON.parse(text);
                    let raw = null;
                    try { raw = JSON.parse(stateFile.text()); } catch (_) {}
                    root.usageData = Model.restore(raw, snapshot.instance, snapshot.workspaces.map(function(w) { return w.id; }), Date.now());
                    snapshot.monitors.forEach(function(m) {
                        root.specials[m.name] = m.specialWorkspace.id !== 0;
                        if (m.focused) { root.focusedId = m.activeWorkspace.id; root.focusedMonitor = m.name; }
                    });
                    root.frozen = snapshot.interrupted;
                    if (root.frozen) root.error = "Cleanup interrupted; run gardener recover.";
                    elapsed.restartMs();
                    root.ready = true;
                    root.updateCounting();
                } catch (e) { root.error = "Could not initialize Gardener: " + e; }
            }
        }
    }
    Component.onCompleted: { elapsed.restartMs(); bootstrap.running = true; }
    Component.onDestruction: { settle(); persist(); }

    IpcHandler {
        target: "gardener"
        function status(): string {
            root.settle();
            return JSON.stringify({ready: root.ready, frozen: root.frozen, counting: root.counting, locked: root.locked, lockStatusKnown: root.lockStatusKnown, error: root.error || root.lockStatusError, state: root.usageData});
        }
        function freeze(token: string): string {
            if (!root.lockStatusKnown) return JSON.stringify({error: root.lockStatusError});
            if (!root.ready || root.frozen || root.locked || root.error) return JSON.stringify({error: root.error || "Gardener is busy or the screen is locked."});
            root.settle(); root.frozen = true; root.transaction = token; root.updateCounting(); root.persist(); lease.restart();
            return JSON.stringify({state: root.usageData});
        }
        function finish(token: string, mappingJson: string, focusedIdStr: string): string {
            if (!root.frozen || token !== root.transaction) return "invalid transaction";
            const mapping = JSON.parse(mappingJson);
            Model.remap(root.usageData, mapping);
            const nextFocused = Number(focusedIdStr) || Number(mapping[String(root.focusedId)] || root.focusedId);
            root.persist();
            root.resumeTracking(nextFocused);
            return root.error || "ok";
        }
        function cancel(token: string): string {
            if (token !== root.transaction) return "invalid transaction";
            root.settle(); root.frozen = false; root.transaction = ""; lease.stop(); root.updateCounting();
            return "ok";
        }
        function restore(stateJson: string, focusedIdStr: string): string {
            if (!root.lockStatusKnown) return root.lockStatusError;
            if (!root.frozen || root.locked) return "Recovery requires paused tracking and an unlocked screen.";
            const restored = JSON.parse(stateJson);
            if (restored.instance !== root.usageData.instance || restored.version !== 1) return "invalid state";
            root.error = "";
            root.usageData = restored;
            root.persist();
            root.resumeTracking(focusedIdStr);
            return root.error || "ok";
        }
        function resume(focusedIdStr: string): string {
            if (!root.lockStatusKnown) return root.lockStatusError;
            if (!root.frozen || root.locked) return "Recovery requires paused tracking and an unlocked screen.";
            root.error = "";
            root.resumeTracking(focusedIdStr);
            return "ok";
        }
    }
}
