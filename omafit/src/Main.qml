import QtQuick
import QtQuick.Controls
import QtQuick.Controls.Material
import QtQuick.Layouts

// omafit — btop's interaction model, omarchy-fit's numbers.
//
// btop++ is a box monitor with a popup menu (Esc/m), presets, and gauges. This
// window copies that shape: one box per producer, a meter for the reader's
// budget, and a menu with Options, Help, and Quit. The data is the monitor
// channel, not OS resources. Nothing here recomputes F-053/F-052/F-049/F-050/F-046;
// the daemon already did.
ApplicationWindow {
    id: win
    width: 1180
    height: 780
    minimumWidth: 860
    minimumHeight: 600
    visible: true
    title: qsTr("Omarchy Fit")
    color: theme.background

    Material.theme: theme.light ? Material.Light : Material.Dark
    Material.accent: theme.accent
    Material.background: theme.background
    Material.foreground: theme.foreground

    readonly property bool rightToLeft: Qt.application.layoutDirection === Qt.RightToLeft
    readonly property color dim: theme.colors.muted !== undefined ? theme.colors.muted : theme.foreground
    readonly property color good: theme.colors.green !== undefined ? theme.colors.green : theme.accent
    readonly property color bad: theme.colors.red !== undefined ? theme.colors.red : theme.accent
    readonly property color warn: theme.colors.yellow !== undefined ? theme.colors.yellow : theme.accent
    readonly property int gap: 8
    readonly property string dash: "—"

    property int selectedBox: 0
    property int menuIndex: 0
    property int optionsIndex: 0

    readonly property var shownList: {
        const raw = backend.prefs.shown
        if (raw === undefined)
            return ["reader", "siphon", "boost", "deadline", "vpower", "reasons"]
        const out = []
        for (let i = 0; i < raw.length; ++i)
            out.push(String(raw[i]))
        return out
    }
    function boxOn(id) { return shownList.indexOf(id) >= 0 }

    readonly property int preset: Number(backend.prefs.preset || 1)
    readonly property int updateMs: Number(backend.prefs.updateMs || 0)

    function overlayOpen() {
        return menu.opened || help.opened || options.opened
    }
    function closeOverlays() {
        menu.close()
        help.close()
        options.close()
    }
    function openMenu() {
        menuIndex = 0
        help.close()
        options.close()
        menu.open()
    }
    function applyPreset(n) {
        let shown
        if (n === 2)
            shown = ["reader", "siphon", "vpower"]
        else if (n === 3)
            shown = ["reader", "boost", "deadline"]
        else if (n === 4)
            shown = ["reader"]
        else {
            n = 1
            shown = ["reader", "siphon", "boost", "deadline", "vpower", "reasons"]
        }
        backend.savePrefs({ preset: n, shown: shown, updateMs: updateMs })
    }
    function toggleShown(id) {
        const next = shownList.slice()
        const i = next.indexOf(id)
        if (i >= 0) {
            if (next.length === 1)
                return
            next.splice(i, 1)
        } else {
            next.push(id)
        }
        backend.savePrefs({ preset: 0, shown: next, updateMs: updateMs })
    }
    function bumpUpdate(dir) {
        const steps = [0, 500, 1000, 2000, 5000]
        let i = steps.indexOf(updateMs)
        if (i < 0) i = 0
        i = Math.max(0, Math.min(steps.length - 1, i + dir))
        backend.savePrefs({ preset: preset, shown: shownList, updateMs: steps[i] })
    }

    Shortcut { sequence: "?"; enabled: !options.opened; onActivated: help.opened ? help.close() : help.open() }
    Shortcut { sequence: "Q"; enabled: !overlayOpen(); onActivated: Qt.quit() }
    Shortcut { sequence: "R"; enabled: !overlayOpen(); onActivated: backend.refresh() }
    Shortcut { sequence: "V"; enabled: !overlayOpen(); onActivated: backend.probeVpower() }
    Shortcut { sequence: "M"; enabled: !overlayOpen(); onActivated: openMenu() }
    Shortcut { sequence: "Esc"; onActivated: overlayOpen() ? closeOverlays() : openMenu() }
    Shortcut { sequence: "1"; enabled: !overlayOpen(); onActivated: applyPreset(1) }
    Shortcut { sequence: "2"; enabled: !overlayOpen(); onActivated: applyPreset(2) }
    Shortcut { sequence: "3"; enabled: !overlayOpen(); onActivated: applyPreset(3) }
    Shortcut { sequence: "4"; enabled: !overlayOpen(); onActivated: applyPreset(4) }
    Shortcut {
        sequence: "Tab"
        enabled: !overlayOpen()
        onActivated: selectedBox = (selectedBox + 1) % 6
    }
    Shortcut {
        sequence: "Up"
        enabled: menu.opened
        onActivated: menuIndex = (menuIndex + 2) % 3
    }
    Shortcut {
        sequence: "Down"
        enabled: menu.opened
        onActivated: menuIndex = (menuIndex + 1) % 3
    }
    Shortcut {
        sequence: "Return"
        enabled: menu.opened
        onActivated: {
            if (menuIndex === 0) { menu.close(); options.open() }
            else if (menuIndex === 1) { menu.close(); help.open() }
            else Qt.quit()
        }
    }

    Timer {
        interval: Math.max(250, win.updateMs)
        running: win.updateMs > 0
        repeat: true
        onTriggered: backend.refresh()
    }

    Item {
        anchors.fill: parent
        anchors.margins: win.gap
        LayoutMirroring.enabled: win.rightToLeft
        LayoutMirroring.childrenInherit: true

        ColumnLayout {
            anchors.fill: parent
            spacing: win.gap

            Rectangle {
                Layout.fillWidth: true
                implicitHeight: header.implicitHeight + 14
                color: theme.colors.selection !== undefined ? theme.colors.selection : theme.background
                radius: theme.radius
                border.width: 1
                border.color: theme.accent

                RowLayout {
                    id: header
                    anchors.fill: parent
                    anchors.margins: 8
                    spacing: 16

                    Label {
                        text: qsTr("omafit")
                        color: theme.accent
                        font.bold: true
                        font.pixelSize: 16
                    }
                    Label {
                        objectName: "ticks"
                        text: qsTr("%Ln ticks", "", backend.ticks)
                        font.bold: true
                        font.pixelSize: 15
                    }
                    Label {
                        objectName: "liveState"
                        text: backend.live ? qsTr("live") : qsTr("no data")
                        color: backend.live ? win.good : win.bad
                        font.bold: true
                    }
                    Label {
                        visible: !backend.live
                        text: backend.statusReason
                        color: win.dim
                        elide: Text.ElideRight
                        Layout.fillWidth: true
                    }
                    Label {
                        visible: backend.live
                        text: backend.updated
                        color: win.dim
                    }
                    Item { Layout.fillWidth: true }
                    Label {
                        text: qsTr("preset %1").arg(win.preset > 0 ? String(win.preset) : qsTr("custom"))
                        color: win.dim
                    }
                    Label {
                        visible: backend.live && backend.ageSeconds >= 0
                        text: ageText
                        color: backend.ageSeconds > 10 ? win.warn : win.dim
                    }
                    Label {
                        text: qsTr("Esc menu")
                        color: theme.accent
                    }
                }
            }

            GridLayout {
                Layout.fillWidth: true
                Layout.fillHeight: true
                columns: 2
                columnSpacing: win.gap
                rowSpacing: win.gap

                Panel {
                    visible: boxOn("reader")
                    Layout.fillWidth: true
                    Layout.fillHeight: true
                    title: qsTr("cpu")
                    subtitle: qsTr("Reader  F-053 · F-049 · F-046")
                    selected: selectedBox === 0

                    ColumnLayout {
                        anchors.fill: parent
                        spacing: 8

                        Gauge {
                            Layout.fillWidth: true
                            label: qsTr("budget")
                            fraction: readerFraction
                            caption: readerCpu
                            valueName: "readerCpu"
                        }
                        Gauge {
                            Layout.fillWidth: true
                            label: qsTr("latency")
                            fraction: readerLatencyFraction
                            caption: readerLatency
                        }
                        GridLayout {
                            Layout.fillWidth: true
                            columns: 2
                            columnSpacing: 16
                            rowSpacing: 4
                            Stat { label: qsTr("Status"); value: readerStatus }
                            Stat {
                                valueName: "readerCell"
                                label: qsTr("Cell")
                                value: backend.hasReader ? (backend.reader.cell || "") : ""
                                tone: backend.hasReader && (backend.reader.cell === "LG" || backend.reader.cell === "LN") ? "good" : "bad"
                            }
                            Stat { label: qsTr("Selected"); value: backend.hasReader ? (backend.reader.selected || qsTr("none")) : "" }
                            Stat { label: qsTr("Budget"); value: readerBudget }
                            Stat { label: qsTr("Cutoff"); value: readerCutoff }
                            Stat { label: qsTr("Processed"); value: readerProcessed }
                            Stat { label: qsTr("N max"); value: readerNMax }
                            Stat { label: qsTr("Loss"); value: readerLoss }
                            Stat { label: qsTr("Retry"); value: readerRetry }
                        }
                    }
                }

                Panel {
                    visible: boxOn("siphon")
                    Layout.fillWidth: true
                    Layout.fillHeight: true
                    title: qsTr("mem")
                    subtitle: qsTr("Siphon  lawful transport; never a second boost")
                    selected: selectedBox === 1

                    ColumnLayout {
                        anchors.fill: parent
                        spacing: 8
                        Gauge {
                            Layout.fillWidth: true
                            label: qsTr("units")
                            fraction: siphonUnitFraction
                            caption: backend.hasSiphon ? String(backend.siphon.units) : dash
                        }
                        GridLayout {
                            Layout.fillWidth: true
                            columns: 2
                            columnSpacing: 16
                            rowSpacing: 4
                            Stat { label: qsTr("Status"); value: siphonStatus }
                            Stat {
                                label: qsTr("Cell")
                                value: backend.hasSiphon ? (backend.siphon.cell || "") : ""
                                tone: backend.hasSiphon && (backend.siphon.cell === "LG" || backend.siphon.cell === "LN") ? "good" : "bad"
                            }
                            Stat { valueName: "siphonPeers"; label: qsTr("Peers"); value: siphonPeers }
                            Stat { label: qsTr("Capacity"); value: siphonCapacity }
                            Stat { label: qsTr("Sent"); value: backend.hasSiphon ? String(backend.siphon.sent_units) : "" }
                            Stat { label: qsTr("Refused"); value: backend.hasSiphon ? String(backend.siphon.refused) : "" }
                            Stat { label: qsTr("Reason"); value: backend.hasSiphon ? (backend.siphon.reason || "") : "" }
                        }
                    }
                }

                Panel {
                    visible: boxOn("boost")
                    Layout.fillWidth: true
                    Layout.fillHeight: true
                    title: qsTr("net")
                    subtitle: qsTr("Boost  Chaotic Good; grows the fabric")
                    selected: selectedBox === 2

                    GridLayout {
                        anchors.fill: parent
                        columns: 2
                        columnSpacing: 16
                        rowSpacing: 4
                        Stat { label: qsTr("Status"); value: boostStatus }
                        Stat { label: qsTr("Cell"); value: qsTr("CG"); tone: "good" }
                        Stat { label: qsTr("Rate"); value: boostRate }
                        Stat { label: qsTr("Sustain"); value: boostSustain }
                        Stat { label: qsTr("Growth"); value: boostGrowth }
                        Stat { label: qsTr("Cap"); value: boostCap }
                        Stat { label: qsTr("Reason"); value: boostReason }
                    }
                }

                Panel {
                    visible: boxOn("deadline")
                    Layout.fillWidth: true
                    Layout.fillHeight: true
                    title: qsTr("proc")
                    subtitle: qsTr("Deadline & fabric  what the budget is protecting")
                    selected: selectedBox === 3

                    GridLayout {
                        anchors.fill: parent
                        columns: 2
                        columnSpacing: 16
                        rowSpacing: 4
                        Stat { label: qsTr("Tasks"); value: deadlineTasks }
                        Stat { label: qsTr("Misses"); value: deadlineMisses; tone: deadlineMissesTone }
                        Stat { label: qsTr("Worst"); value: deadlineWorst }
                        Stat { label: qsTr("tau2"); value: deadlineTau }
                        Stat { label: qsTr("Peers"); value: fabricPeers }
                        Stat { label: qsTr("Reachable"); value: fabricReachable }
                        Stat { label: qsTr("Usable"); value: fabricUsable }
                        Stat { label: qsTr("Backend"); value: fabricBackend }
                        Stat { label: qsTr("NPC"); value: npcResident }
                    }
                }

                Panel {
                    visible: boxOn("vpower")
                    Layout.fillWidth: true
                    Layout.fillHeight: true
                    title: qsTr("gpu")
                    subtitle: qsTr("v-power  probe, never a silent skip")
                    selected: selectedBox === 4

                    ColumnLayout {
                        anchors.fill: parent
                        spacing: 8
                        Label {
                            text: vpowerText
                            wrapMode: Text.Wrap
                            color: vpowerTone === "bad" ? win.bad : vpowerTone === "good" ? win.good : theme.foreground
                            Layout.fillWidth: true
                        }
                        Label {
                            visible: backend.vpower.reason !== undefined
                            text: String(backend.vpower.reason || "")
                            wrapMode: Text.Wrap
                            color: win.dim
                            Layout.fillWidth: true
                        }
                        Label {
                            text: backend.vpowerRunning ? qsTr("probing…") : qsTr("V  probe now")
                            color: theme.accent
                        }
                    }
                }

                Panel {
                    visible: boxOn("reasons")
                    Layout.fillWidth: true
                    Layout.fillHeight: true
                    title: qsTr("disk")
                    subtitle: qsTr("Plane reasons  a zero with no reason is a failure, not an absence")
                    selected: selectedBox === 5

                    Label {
                        id: reasons
                        anchors.fill: parent
                        text: reasonsText
                        color: win.dim
                        wrapMode: Text.Wrap
                        elide: Text.ElideRight
                        font.family: "monospace"
                    }
                }
            }
        }
    }

    readonly property string ageText: {
        const seconds = Math.max(0, Math.round(backend.ageSeconds))
        if (seconds < 60) return qsTr("%1s ago").arg(seconds)
        const minutes = Math.round(seconds / 60)
        if (minutes < 60) return qsTr("%1 min ago").arg(minutes)
        const hours = Math.round(minutes / 60)
        if (hours < 24) return qsTr("%1 h ago").arg(hours)
        return qsTr("%1 d ago").arg(Math.round(hours / 24))
    }
    readonly property var boostMap: backend.bundle.boost || ({})
    readonly property var deadlineMap: backend.bundle.deadline || ({})
    readonly property var fabricMap: backend.bundle.fabric || ({})
    readonly property var npcMap: backend.bundle.npc || ({})
    readonly property var reasonsMap: backend.bundle.plane_reasons || ({})

    readonly property real readerFraction: (!backend.hasReader || !backend.reader.budget_ns)
        ? -1 : backend.reader.cpu_ns / backend.reader.budget_ns
    readonly property real readerLatencyFraction: (!backend.hasReader || !backend.reader.cutoff_ns)
        ? -1 : backend.reader.latency_ns / backend.reader.cutoff_ns
    readonly property real siphonUnitFraction: !backend.hasSiphon ? -1
        : Math.min(1, Number(backend.siphon.units || 0) / Math.max(1, Number(backend.siphon.sent_units || 1)))

    readonly property string readerStatus: backend.hasReader
        ? (backend.reader.status || dash)
        : qsTr("not reported (daemon predates the reader work)")
    readonly property string readerCpu: backend.hasReader
        ? qsTr("%1 ms / window").arg((backend.reader.cpu_ns / 1e6).toFixed(1)) : dash
    readonly property string readerBudget: backend.hasReader
        ? qsTr("%1 ms").arg((backend.reader.budget_ns / 1e6).toFixed(0)) : dash
    readonly property string readerLatency: backend.hasReader
        ? qsTr("%1 ms").arg((backend.reader.latency_ns / 1e6).toFixed(1)) : dash
    readonly property string readerCutoff: backend.hasReader
        ? qsTr("%1 ms").arg((backend.reader.cutoff_ns / 1e6).toFixed(0)) : dash
    readonly property string readerProcessed: backend.hasReader ? String(backend.reader.processed) : dash
    readonly property string readerNMax: backend.hasReader ? String(backend.reader.n_max) : dash
    readonly property string readerLoss: backend.hasReader
        ? (backend.reader.loss === "⊥" ? qsTr("⊥ discarded") : String(backend.reader.loss)) : dash
    readonly property string readerRetry: backend.hasReader ? String(backend.reader.retry) : dash

    readonly property string siphonStatus: backend.hasSiphon
        ? (backend.siphon.status || dash)
        : qsTr("not reported")
    readonly property string siphonPeers: backend.hasSiphon
        ? qsTr("%1 → %2").arg(backend.siphon.peers_before).arg(backend.siphon.peers_after) : dash
    readonly property string siphonCapacity: backend.hasSiphon
        ? qsTr("%1 → %2").arg(Number(backend.siphon.capacity_before).toFixed(1))
              .arg(Number(backend.siphon.capacity_after).toFixed(1)) : dash

    readonly property string boostStatus: boostMap.status || dash
    readonly property string boostRate: boostMap.rate !== undefined
        ? Number(boostMap.rate.total || 0).toFixed(3) : dash
    readonly property string boostSustain: boostMap.sustain_threshold !== undefined
        ? String(boostMap.sustain_threshold) : dash
    readonly property string boostGrowth: boostMap.fabric_growth !== undefined
        ? String(boostMap.fabric_growth) : dash
    readonly property string boostCap: boostMap.cap_imposed === true ? qsTr("imposed") : qsTr("none")
    readonly property string boostReason: boostMap.reason || dash

    readonly property string deadlineTasks: deadlineMap.tasks !== undefined ? String(deadlineMap.tasks) : dash
    readonly property string deadlineMisses: deadlineMap.misses !== undefined ? String(deadlineMap.misses) : dash
    readonly property string deadlineWorst: deadlineMap.worst_latency_ns !== undefined
        ? qsTr("%1 ms").arg((deadlineMap.worst_latency_ns / 1e6).toFixed(2)) : dash
    readonly property string deadlineTau: deadlineMap.t2_ns !== undefined
        ? qsTr("%1 ms").arg((deadlineMap.t2_ns / 1e6).toFixed(2)) : dash
    readonly property string deadlineMissesTone: deadlineMap.misses > 0 ? "bad" : "good"
    readonly property string fabricPeers: fabricMap.peers !== undefined ? String(fabricMap.peers) : dash
    readonly property string fabricReachable: fabricMap.reachable !== undefined ? String(fabricMap.reachable) : dash
    readonly property string fabricUsable: fabricMap.usable !== undefined
        ? Number(fabricMap.usable).toFixed(3) : dash
    readonly property string fabricBackend: fabricMap.backend || dash
    readonly property string npcResident: npcMap.resident !== undefined ? String(npcMap.resident)
        : (npcMap.available !== undefined ? String(npcMap.available) : dash)

    readonly property string vpowerText: {
        if (backend.vpowerRunning)
            return qsTr("running the probe")
        const v = backend.vpower
        if (!v || Object.keys(v).length === 0)
            return qsTr("not probed")
        if (v.status === "refused" || v.ok === false)
            return qsTr("refused")
        if (v.hardware === true)
            return qsTr("hardware counters available")
        return String(v.status || qsTr("probed"))
    }
    readonly property string vpowerTone: {
        const v = backend.vpower
        if (!v || Object.keys(v).length === 0) return "dim"
        if (v.status === "refused" || v.ok === false) return "bad"
        if (v.hardware === true) return "good"
        return "normal"
    }

    readonly property string reasonsText: {
        const keys = Object.keys(reasonsMap)
        if (keys.length === 0) return qsTr("every producer ran")
        const parts = []
        for (let i = 0; i < keys.length; ++i)
            parts.push(keys[i] + ": " + reasonsMap[keys[i]])
        if (backend.hasModel)
            parts.push("model: " + (backend.model.id || backend.model.name || qsTr("loaded")))
        return parts.join("   ·   ")
    }

    component Panel: Rectangle {
        id: panel
        property string title: ""
        property string subtitle: ""
        property bool selected: false
        default property alias content: body.data

        color: theme.background
        border.color: selected ? theme.accent
                    : (theme.colors.selection !== undefined ? theme.colors.selection : theme.dim)
        border.width: selected ? 2 : 1
        radius: theme.radius

        ColumnLayout {
            anchors.fill: parent
            anchors.margins: 8
            spacing: 6

            RowLayout {
                Layout.fillWidth: true
                spacing: 8
                Label {
                    text: "┌ " + panel.title + " ┐"
                    color: theme.accent
                    font.bold: true
                    font.pixelSize: 12
                    font.family: "monospace"
                }
                Label {
                    text: panel.subtitle
                    color: win.dim
                    font.pixelSize: 11
                    elide: Text.ElideRight
                    Layout.fillWidth: true
                }
            }
            Item {
                id: body
                Layout.fillWidth: true
                Layout.fillHeight: true
            }
        }
    }

    component Gauge: ColumnLayout {
        id: gauge
        property string label: ""
        property real fraction: -1
        property string caption: ""
        property string valueName: ""
        spacing: 2

        RowLayout {
            Layout.fillWidth: true
            Label { text: gauge.label; color: win.dim; font.pixelSize: 11 }
            Item { Layout.fillWidth: true }
            Label {
                objectName: gauge.valueName
                text: gauge.caption
                font.pixelSize: 11
                font.family: "monospace"
            }
        }
        Rectangle {
            Layout.fillWidth: true
            implicitHeight: 10
            color: theme.colors.selection !== undefined ? theme.colors.selection : Qt.darker(theme.background, 1.2)
            radius: Math.min(4, theme.radius)
            Rectangle {
                width: parent.width * Math.max(0, Math.min(1, gauge.fraction < 0 ? 0 : gauge.fraction))
                height: parent.height
                radius: parent.radius
                color: gauge.fraction < 0 ? win.dim
                     : gauge.fraction > 1 ? win.bad
                     : gauge.fraction > 0.8 ? win.warn
                     : win.good
            }
        }
    }

    component Stat: RowLayout {
        id: stat
        property string label: ""
        property string value: ""
        property string tone: "normal"
        property string valueName: ""
        spacing: 6

        Label {
            text: stat.label
            color: win.dim
            font.pixelSize: 11
            Layout.preferredWidth: 78
            elide: Text.ElideRight
        }
        Label {
            objectName: stat.valueName
            text: stat.value
            font.pixelSize: 11
            font.family: "monospace"
            color: stat.tone === "good" ? win.good
                 : stat.tone === "bad" ? win.bad
                 : stat.tone === "dim" ? win.dim
                 : theme.foreground
            elide: Text.ElideRight
            Layout.fillWidth: true
        }
    }

    Popup {
        id: menu
        objectName: "menu"
        anchors.centerIn: Overlay.overlay
        modal: true
        focus: true
        padding: 0
        background: Rectangle {
            color: theme.background
            border.color: theme.accent
            radius: theme.radius
        }

        ColumnLayout {
            spacing: 0
            Label {
                text: qsTr("menu")
                color: theme.accent
                font.bold: true
                padding: 12
            }
            Repeater {
                model: [
                    { id: "options", label: qsTr("Options") },
                    { id: "help", label: qsTr("Help") },
                    { id: "quit", label: qsTr("Quit") }
                ]
                delegate: Rectangle {
                    required property var modelData
                    required property int index
                    Layout.fillWidth: true
                    implicitHeight: 36
                    color: win.menuIndex === index ? theme.accent : "transparent"
                    Label {
                        anchors.verticalCenter: parent.verticalCenter
                        anchors.left: parent.left
                        anchors.leftMargin: 16
                        text: modelData.label
                        color: win.menuIndex === index ? theme.accentForeground : theme.foreground
                    }
                    MouseArea {
                        anchors.fill: parent
                        onClicked: {
                            win.menuIndex = index
                            if (index === 0) { menu.close(); options.open() }
                            else if (index === 1) { menu.close(); help.open() }
                            else Qt.quit()
                        }
                    }
                }
            }
            Label {
                text: qsTr("↑↓ Enter   Esc close")
                color: win.dim
                padding: 10
                font.pixelSize: 11
            }
        }
    }

    Popup {
        id: options
        objectName: "options"
        anchors.centerIn: Overlay.overlay
        modal: true
        focus: true
        padding: 20
        background: Rectangle {
            color: theme.background
            border.color: theme.accent
            radius: theme.radius
        }
        ColumnLayout {
            spacing: 10
            Label { text: qsTr("Options"); color: theme.accent; font.bold: true }
            Label {
                text: qsTr("update rate: %1").arg(win.updateMs === 0 ? qsTr("events only") : qsTr("%1 ms").arg(win.updateMs))
            }
            RowLayout {
                Button { text: "−"; onClicked: bumpUpdate(-1) }
                Button { text: "+"; onClicked: bumpUpdate(1) }
            }
            Label { text: qsTr("shown boxes"); color: win.dim }
            Repeater {
                model: ["reader", "siphon", "boost", "deadline", "vpower", "reasons"]
                delegate: CheckBox {
                    required property string modelData
                    text: modelData
                    checked: boxOn(modelData)
                    onToggled: toggleShown(modelData)
                }
            }
            Label { text: qsTr("1–4 presets   Esc close"); color: win.dim; font.pixelSize: 11 }
        }
    }

    Popup {
        id: help
        objectName: "help"
        anchors.centerIn: Overlay.overlay
        modal: true
        focus: true
        padding: 24
        background: Rectangle {
            color: theme.background
            border.color: theme.colors.selection !== undefined ? theme.colors.selection : theme.dim
            radius: theme.radius
        }

        ColumnLayout {
            spacing: 8
            LayoutMirroring.enabled: win.rightToLeft
            LayoutMirroring.childrenInherit: true
            Label { text: qsTr("Help"); color: theme.accent; font.bold: true }

            Repeater {
                model: [
                    { keys: "Esc / m", action: qsTr("Menu (Options, Help, Quit)") },
                    { keys: "↑↓ Enter", action: qsTr("Move in the menu and pick") },
                    { keys: "1 2 3 4", action: qsTr("Presets") },
                    { keys: "Tab", action: qsTr("Select the next box") },
                    { keys: "R", action: qsTr("Read the bundle again now") },
                    { keys: "V", action: qsTr("Probe v-power") },
                    { keys: "?", action: qsTr("Show or hide the shortcuts") },
                    { keys: "Q", action: qsTr("Quit") }
                ]
                delegate: RowLayout {
                    required property var modelData
                    spacing: 24
                    Label {
                        Layout.preferredWidth: 96
                        text: modelData.keys
                        color: theme.accent
                        font.bold: true
                    }
                    Label { text: modelData.action }
                }
            }
        }
    }
}
