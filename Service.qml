import QtQuick
import Quickshell
import Quickshell.Io

QtObject {
    id: root

    readonly property string pluginDir: Quickshell.env("HOME") + "/.config/omarchy/plugins/arzdoon"
    readonly property string executable: pluginDir + "/bin/arzdoon"

    property string phase: "loading"
    property string error: ""
    property string providerId: "alanchand"
    property string providerName: "AlanChand"
    property string providerUrl: "https://alanchand.com/currencies-price"
    property string localUpdatedAt: ""
    property bool stale: false
    property var prices: []
    property var pins: []
    property var providers: []
    property int revision: 0
    property int refreshMinutes: 5
    property string requestedProvider: "alanchand"
    property var pendingActions: []
    property string fetchProvider: ""
    property bool refreshPending: false
    property bool fetchTimedOut: false

    readonly property int maxOutputChars: 2097152
    readonly property int maxRows: 200
    readonly property int maxPins: 32
    readonly property int maxPendingActions: 16
    readonly property int maxErrorChars: 300
    readonly property int fetchDeadlineMs: 30000
    readonly property int actionDeadlineMs: 10000
    readonly property var codePattern: /^[A-Z0-9][A-Z0-9-]{0,11}$/

    function cleanText(value: var, limit: int): string {
        return String(value === undefined || value === null ? "" : value).replace(/[\u0000-\u001f\u007f]+/g, " ").trim().substring(0, limit);
    }

    function safeUrl(value: var): string {
        var text = String(value || "");
        return /^https:\/\/[A-Za-z0-9.-]+(:[0-9]+)?(\/[^\s<>"']*)?$/.test(text) ? text : "";
    }

    function validCode(code: var): bool {
        return codePattern.test(String(code || ""));
    }

    function cleanPrices(rows: var): var {
        var result = [];
        var list = Array.isArray(rows) ? rows : [];
        for (var i = 0; i < list.length && result.length < maxRows; i++) {
            var row = list[i];
            if (!row || typeof row !== "object" || !validCode(row.code))
                continue;
            var buy = Number(row.buy);
            var sell = Number(row.sell);
            result.push({
                code: row.code,
                name: cleanText(row.name, 64),
                buy: row.buy === null || !isFinite(buy) ? null : buy,
                sell: row.sell === null || !isFinite(sell) ? null : sell,
                direction: row.direction === "up" || row.direction === "down" ? row.direction : "flat"
            });
        }
        return result;
    }

    function cleanPins(values: var): var {
        var result = [];
        var list = Array.isArray(values) ? values : [];
        for (var i = 0; i < list.length && result.length < maxPins; i++) {
            if (validCode(list[i]))
                result.push(list[i]);
        }
        return result;
    }

    function cleanProviders(values: var): var {
        var result = [];
        var list = Array.isArray(values) ? values : [];
        for (var i = 0; i < list.length && result.length < 16; i++) {
            var item = list[i];
            if (item && /^[a-z0-9_-]{1,32}$/.test(String(item.id)))
                result.push({
                    id: String(item.id),
                    name: cleanText(item.name, 64),
                    url: safeUrl(item.url)
                });
        }
        return result;
    }

    function configure(provider: string, minutes: var): void {
        var nextProvider = String(provider || "alanchand");
        var nextMinutes = Math.max(1, parseInt(minutes, 10) || 5);
        refreshMinutes = nextMinutes;
        if (requestedProvider !== nextProvider) {
            requestedProvider = nextProvider;
            if (prices.length && providerId !== requestedProvider)
                stale = true;
            refresh();
        }
    }

    function refresh(): void {
        if (fetchProc.running)
            return;
        if (actionProc.running || pendingActions.length) {
            refreshPending = true;
            return;
        }
        refreshPending = false;
        fetchTimedOut = false;
        fetchProvider = requestedProvider;
        phase = prices.length ? "refreshing" : "loading";
        error = "";
        fetchProc.command = [executable, "snapshot", "--provider", fetchProvider];
        fetchProc.running = true;
    }

    function queueAction(kind: string, code: string): void {
        if (!validCode(code) || pendingActions.length >= maxPendingActions)
            return;
        var next = pendingActions.slice();
        next.push([kind, String(code), "--provider", providerId]);
        pendingActions = next;
        runNextAction();
    }

    function runNextAction(): void {
        if (fetchProc.running || actionProc.running)
            return;
        if (!pendingActions.length) {
            if (refreshPending)
                refresh();
            return;
        }
        var next = pendingActions.slice();
        var args = next.shift();
        pendingActions = next;
        actionProc.command = [executable].concat(args);
        actionProc.running = true;
    }

    function togglePin(code: string): void {
        queueAction("pin", code);
    }

    function applyState(data: var): void {
        if (data.selectedProvider === providerId) {
            pins = cleanPins(data.pins);
            revision++;
        }
    }

    function applySnapshot(raw: string): void {
        try {
            var text = String(raw || "");
            if (text.length > maxOutputChars)
                throw new Error("provider response is too large");
            var data = JSON.parse(text);
            if (!data.prices || !data.provider || data.provider.id !== fetchProvider
                    || data.selectedProvider !== fetchProvider)
                throw new Error("invalid provider response");
            var cleaned = cleanPrices(data.prices);
            if (!cleaned.length)
                throw new Error("invalid provider response");
            prices = cleaned;
            providerId = cleanText(data.provider.id, 32);
            providerName = cleanText(data.provider.name, 64);
            providerUrl = safeUrl(data.provider.url);
            localUpdatedAt = cleanText(data.localUpdatedAt, 40);
            stale = data.stale === true;
            applyState(data);
            phase = stale ? "stale" : "ready";
            error = cleanText(data.error, maxErrorChars);
        } catch (e) {
            failRefresh(e);
        }
    }

    function failRefresh(message: var): void {
        stale = prices.length > 0;
        phase = stale ? "stale" : "error";
        error = cleanText(message, maxErrorChars);
    }

    property Process providerProcess: Process {
        command: [root.executable, "providers"]
        stdout: StdioCollector {
            onStreamFinished: {
                try {
                    if (text.length <= root.maxOutputChars)
                        root.providers = root.cleanProviders(JSON.parse(text).providers);
                } catch (e) {
                    // The panel retains its default option if discovery fails.
                }
            }
        }
    }

    property Process fetchProcess: Process {
        id: fetchProc
        stdout: StdioCollector {
            id: snapshotOutput
        }
        stderr: StdioCollector {
            id: snapshotError
        }
        onRunningChanged: {
            if (running)
                fetchWatchdog.restart();
            else
                fetchWatchdog.stop();
        }
        onExited: function (exitCode, exitStatus) {
            if (root.fetchProvider !== root.requestedProvider) {
                root.refreshPending = true;
            } else if (root.fetchTimedOut) {
                root.failRefresh("Price request timed out");
            } else if (exitCode !== 0 || exitStatus !== 0) {
                root.failRefresh(snapshotError.text || "Price request failed");
            } else {
                root.applySnapshot(snapshotOutput.text);
            }
            Qt.callLater(root.runNextAction);
        }
    }

    property Timer fetchWatchdog: Timer {
        interval: root.fetchDeadlineMs
        onTriggered: if (fetchProc.running) {
            root.fetchTimedOut = true;
            fetchProc.running = false;
        }
    }

    property Timer actionWatchdog: Timer {
        interval: root.actionDeadlineMs
        onTriggered: if (actionProc.running)
            actionProc.running = false
    }

    property Process actionProcess: Process {
        id: actionProc
        stdout: StdioCollector {
            waitForEnd: true
            onStreamFinished: {
                try {
                    root.applyState(JSON.parse(String(text || "")));
                } catch (e) {
                    root.error = root.cleanText(e, root.maxErrorChars);
                }
            }
        }
        onRunningChanged: {
            if (running)
                actionWatchdog.restart();
            else
                actionWatchdog.stop();
        }
        onExited: function (exitCode, exitStatus) {
            if (exitCode !== 0)
                root.error = "Could not save selection";
            Qt.callLater(root.runNextAction);
        }
    }

    Component.onCompleted: providerProcess.running = true

    property Timer refreshTimer: Timer {
        interval: root.refreshMinutes * 60 * 1000
        running: true
        repeat: true
        triggeredOnStart: true
        onTriggered: root.refresh()
    }
}
