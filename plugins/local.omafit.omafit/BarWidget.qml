import QtQuick
import QtQuick.Effects
import Quickshell
import Quickshell.Io
import qs.Commons
import qs.Commons as Commons
import qs.Ui
import "Model.js" as Model

// Omarchy Fit — the runcat sprite, tinted as a traffic light off the
// omarchy-fit monitor channel.
//
// Green: the reader is lawful and inside its budget (running perfect).
// Yellow: tight budget, stale channel, or the daemon is quiet.
// Red: over budget or unlawful — when running like shit.
//
// Left click opens omafit. Hover shows the numbers. The bundle is watched,
// not polled, except for a slow fallback reload after an atomic replace.
BarWidget {
  id: root
  moduleName: "local.omafit.omafit"

  function stringSetting(name, fallback) {
    var value = setting(name, fallback)
    return value === undefined || value === null ? fallback : String(value).trim()
  }

  function boolSetting(name, fallback) {
    var value = setting(name, fallback)
    if (typeof value === "boolean") return value
    var text = String(value).trim().toLowerCase()
    if (["true", "1", "yes", "on"].indexOf(text) !== -1) return true
    if (["false", "0", "no", "off"].indexOf(text) !== -1) return false
    return fallback
  }

  readonly property string bundlePath: stringSetting("bundlePath", "") === ""
    ? "/var/lib/omarchy-fit/bundle.json"
    : stringSetting("bundlePath", "")
  // The reading contract, published by the daemon beside the bundle. The thresholds
  // below are read from it rather than hardcoded, because the bar and omafit2 used to
  // disagree at exactly 100% of budget and on whether cell LN is lawful. `contractPath`
  // follows `bundlePath` so a test fixture gets its own contract instead of the live one.
  readonly property string contractPath: {
    var explicit = stringSetting("contractPath", "")
    if (explicit !== "") return explicit
    var at = bundlePath.lastIndexOf("/")
    return at < 0 ? "contract.json" : bundlePath.substring(0, at + 1) + "contract.json"
  }
  // Compiled fallbacks, used only when the contract is absent. They match the contract's
  // shipped values; `verify_contract.py` fails if any of the three disagree.
  readonly property real overBudgetAt: Number(contract.over_budget_at !== undefined
    ? contract.over_budget_at : 1.0)
  readonly property real tightAt: Number(contract.tight_at !== undefined
    ? contract.tight_at : 0.8)
  readonly property real staleAfter: Number(contract.stale_after_s !== undefined
    ? contract.stale_after_s : 6)
  readonly property var lawfulCells: contract.lawful_cells !== undefined
    ? contract.lawful_cells : ["LG", "LN"]
  // omafit2 is the successor UI: btop++ with the execution plane added. `omafit`
  // remains installed as the fallback, and a user who prefers it can set
  // clickCommand in shell.json.
  readonly property string clickCommand: stringSetting("clickCommand", "omarchy-launch-or-focus-tui omafit2")
  readonly property bool showWhenStale: boolSetting("showWhenStale", true)
  readonly property string display: {
    var want = String(setting("display", "cat")).trim().toLowerCase()
    return ["cat", "cat+reader", "reader"].indexOf(want) === -1 ? "cat" : want
  }
  readonly property int spriteSize: Model.clampInt(setting("size", 22), 22, 8, 32)

  property var bundle: ({})
  property bool hasData: false
  property string statusReason: ""
  property real readerFraction: -1
  property bool readerLawful: false
  property bool siphonLawful: false
  property bool boostFired: false
  property int ticks: 0
  property real ageSeconds: -1
  // The calm claim: the heaviest cgroup weight the kernel holds, how many cgroups carry
  // one, and whether the arbitration experiment says the weight actually arbitrates.
  property int policyWeight: 0
  property int policyCgroups: 0
  property real policyArbitration: -1
  property bool policyArbitrationBinds: false
  // The reading contract, loaded before the bundle is interpreted. Empty until the
  // FileView below has read it; the compiled fallbacks above cover that window.
  property var contract: ({})

  FileView {
    id: contractFile
    path: root.contractPath
    watchChanges: true
    printErrors: false
    onLoaded: {
      try {
        var doc = JSON.parse(text())
        root.contract = (doc && typeof doc === "object") ? doc : ({})
      } catch (e) {
        root.contract = ({})
      }
      // Re-read the bundle so the new thresholds apply to data already on screen.
      bundleFile.reload()
    }
  }

  FileView {
    id: bundleFile
    path: root.bundlePath
    watchChanges: true
    printErrors: false
    onLoaded: root.absorb(text())
    onFileChanged: reload()
    onLoadFailed: {
      root.hasData = false
      root.statusReason = qsTr("no bundle")
      root.bundle = ({})
    }
  }

  Timer {
    interval: Math.max(1, Math.round(Number(setting("interval", 2)))) * 1000
    running: true
    repeat: true
    onTriggered: bundleFile.reload()
  }

  function absorb(raw) {
    if (!raw || raw.length === 0) {
      hasData = false
      statusReason = qsTr("empty bundle")
      return
    }
    var doc
    try {
      doc = JSON.parse(raw)
    } catch (e) {
      hasData = false
      statusReason = qsTr("bundle is not valid JSON")
      return
    }
    if (doc === null || typeof doc !== "object") {
      hasData = false
      statusReason = qsTr("bundle is not an object")
      return
    }

    bundle = doc
    hasData = true
    statusReason = ""
    ticks = Number(doc.ticks || 0)

    var reader = doc.reader
    if (reader && typeof reader === "object") {
      var budget = Number(reader.budget_ns || 0)
      var cpu = Number(reader.cpu_ns || 0)
      readerFraction = budget > 0 ? cpu / budget : -1
      readerLawful = root.lawfulCells.indexOf(reader.cell) !== -1
    } else {
      readerFraction = -1
      readerLawful = false
    }

    var siphon = doc.siphon
    siphonLawful = !!(siphon && typeof siphon === "object"
                      && root.lawfulCells.indexOf(siphon.cell) !== -1)
    var boost = doc.boost
    boostFired = !!(boost && typeof boost === "object" && boost.status === "fired")

    // ---- policy: the calm claim, as the kernel reports it.
    //
    // The bar is the view a user actually looks at, and until now it carried nothing
    // about the thing the project exists to do. `policy.weights` is what the kernel
    // holds for each cgroup and `policy.arbitration` is the bounded experiment that
    // shows the weight arbitrates; both were in the bundle and neither reached here.
    var policy = doc.policy
    if (policy && typeof policy === "object") {
      var weights = policy.weights
      var heaviest = 0
      var cgroups = 0
      if (weights && typeof weights === "object") {
        for (var name in weights) {
          if (!Object.prototype.hasOwnProperty.call(weights, name)) continue
          var w = Number(weights[name] || 0)
          cgroups += 1
          if (w > heaviest) heaviest = w
        }
      }
      policyWeight = heaviest
      policyCgroups = cgroups
      var arbitration = policy.arbitration
      if (arbitration && typeof arbitration === "object") {
        var share = Number(arbitration.share)
        policyArbitration = isNaN(share) ? -1 : share
        // `ok` is the experiment's own verdict, including a false one. A weight the
        // scheduler ignores must not be shown as a calm.
        policyArbitrationBinds = arbitration.ok === true
      } else {
        policyArbitration = -1
        policyArbitrationBinds = false
      }
    } else {
      policyWeight = 0
      policyCgroups = 0
      policyArbitration = -1
      policyArbitrationBinds = false
    }

    if (typeof doc.updated === "string" && doc.updated.length > 0) {
      var then = Date.parse(doc.updated)
      ageSeconds = isNaN(then) ? -1 : Math.max(0, (Date.now() - then) / 1000)
    } else {
      ageSeconds = -1
    }
    root.updateTarget(false)
  }

  readonly property bool readerReported: readerFraction >= 0 || readerLawful
  // `>=`, matching the contract's stated semantics. This was `> 1.0`, so at exactly
  // 100% of budget the cat painted green while the meter painted red -- the divergence
  // `contract.json` exists to end.
  readonly property bool overBudget: readerFraction >= 0 && readerFraction >= overBudgetAt
  readonly property bool unlawful: readerReported && !readerLawful
  // Three daemon ticks, not a minute. The daemon writes every 2 s, so anything past
  // ~6 s means it has stopped. At 60 s the widget showed a healthy colour with the
  // service down, which is the failure the traffic light exists to prevent.
  readonly property bool stale: ageSeconds > staleAfter
  readonly property bool shit: hasData && !stale && (overBudget || unlawful)
  readonly property bool tight: hasData && !stale && !shit && readerFraction >= tightAt
  readonly property bool perfect: hasData && !stale && readerLawful && readerFraction >= 0 && readerFraction < tightAt

  // Full red is "when running like shit". Full green is running perfect.
  readonly property color lightColor: {
    if (shit) return "#ff0000"
    if (!hasData || stale || tight) return "#e8ff00"
    if (perfect) return "#00ff00"
    return "#e8ff00"
  }

  readonly property int runLoad: {
    if (shit) return 100
    if (perfect) return Math.round(Math.max(8, readerFraction * 100))
    if (tight) return 70
    return 0
  }

  readonly property var builtinActiveFrames: [
    Qt.resolvedUrl("assets/active/0.svg"),
    Qt.resolvedUrl("assets/active/1.svg"),
    Qt.resolvedUrl("assets/active/2.svg"),
    Qt.resolvedUrl("assets/active/3.svg"),
    Qt.resolvedUrl("assets/active/4.svg")
  ]
  readonly property var builtinIdleFrames: [Qt.resolvedUrl("assets/idle/0.svg")]
  property int frameIndex: 0
  property var ticker: Model.createTicker(400)
  readonly property bool idlePose: !hasData || stale || runLoad === 0
  readonly property var frames: idlePose ? builtinIdleFrames : builtinActiveFrames
  readonly property int frameCount: frames.length
  readonly property bool animating: frameCount > 1 && !idlePose
  readonly property url currentFrame: frames[frameIndex % frameCount]

  function updateTarget(immediate) {
    root.ticker.setTarget(
      Model.animationCycleMs(root.runLoad, 180, 1100, 2),
      immediate === true
    )
  }

  function stepFrame() {
    if (!root.animating) {
      root.frameIndex = 0
      return
    }
    var result = root.ticker.advanceTo(Date.now(), root.frameCount)
    root.frameIndex = result.index
    frameTimer.interval = result.nextDelayMs
  }

  Timer {
    id: frameTimer
    repeat: true
    running: root.animating
    onTriggered: root.stepFrame()
  }

  onAnimatingChanged: {
    root.ticker = Model.createTicker(400)
    root.updateTarget(true)
    root.stepFrame()
  }

  function tooltipText() {
    if (!hasData)
      return qsTr("omarchy-fit: %1").arg(statusReason)

    var lines = []
    lines.push(qsTr("ns %1 · %2").arg(nsText()).arg(ageText()))
    if (shit)
      lines.push(qsTr("when running like shit"))
    else if (perfect)
      lines.push(qsTr("running perfect"))
    else if (stale)
      lines.push(qsTr("daemon not writing (older than a minute)"))
    else
      lines.push(qsTr("tight budget"))

    if (readerFraction >= 0) {
      lines.push(qsTr("reader %1% of budget").arg(Math.round(readerFraction * 100)))
      if (bundle.reader && bundle.reader.latency_ns !== undefined
          && bundle.reader.cutoff_ns !== undefined)
        lines.push(qsTr("latency %1 ms of %2 ms")
          .arg((Number(bundle.reader.latency_ns) / 1e6).toFixed(1))
          .arg((Number(bundle.reader.cutoff_ns) / 1e6).toFixed(0)))
      lines.push(qsTr("cell %1").arg(String(bundle.reader.cell || "—")))
    } else {
      lines.push(qsTr("reader not reported"))
    }

    if (bundle.siphon && typeof bundle.siphon === "object")
      lines.push(qsTr("siphon %1 · %2 → %3 peers")
        .arg(String(bundle.siphon.cell || "—"))
        .arg(Number(bundle.siphon.peers_before || 0))
        .arg(Number(bundle.siphon.peers_after || 0)))

    // The calm claim. This is what the fit is for, so it belongs in the tooltip rather
    // than only in the TUI: a user who never opens omafit2 still deserves to see
    // whether the machine is being kept calm and whether that claim was tested.
    if (policyWeight > 0) {
      lines.push(qsTr("policy weight %1 across %2 cgroups")
        .arg(policyWeight).arg(policyCgroups))
    } else {
      lines.push(qsTr("policy: no cgroup weights readable"))
    }
    if (policyArbitration >= 0) {
      lines.push(qsTr("arbitration %1% of one contended core (%2)")
        .arg(Math.round(policyArbitration * 100))
        .arg(policyArbitrationBinds ? qsTr("weight binds")
                                    : qsTr("weight does NOT bind")))
    } else {
      lines.push(qsTr("arbitration: not run"))
    }

    if (boostFired) lines.push(qsTr("boost fired (CG)"))
    if (clickCommand !== "") lines.push(qsTr("Left: open omafit2"))
    return lines.join("\n")
  }

  // The reader's own CPU time, in nanoseconds, or the reason it was not measured.
  // This used to print `ticks`, which was the daemon's tick counter rather than a
  // budget unit; the bundle carries `cpu_ns` and `budget_ns`, so show those.
  function nsText() {
    if (!hasData) return qsTr("unmeasured")
    var reader = bundle.reader
    if (!reader || typeof reader !== "object")
      return qsTr("unmeasured · reader not reported")
    var cpu = Number(reader.cpu_ns)
    var budget = Number(reader.budget_ns)
    if (!isFinite(cpu) || !isFinite(budget) || budget <= 0)
      return qsTr("unmeasured · no cpu_ns in bundle")
    return qsTr("%1 ms of %2 ms")
      .arg((cpu / 1e6).toFixed(1))
      .arg((budget / 1e6).toFixed(0))
  }

  function ageText() {
    if (ageSeconds < 0) return qsTr("no timestamp")
    var s = Math.round(ageSeconds)
    if (s < 60) return qsTr("%1s ago").arg(s)
    var m = Math.round(s / 60)
    if (m < 60) return qsTr("%1 min ago").arg(m)
    var h = Math.round(m / 60)
    if (h < 24) return qsTr("%1 h ago").arg(h)
    return qsTr("%1 d ago").arg(Math.round(h / 24))
  }

  function launchCommand() {
    if (clickCommand === "") return
    root.bar.run(clickCommand)
  }

  IpcHandler {
    target: "local.omafit.omafit"
    function refresh(): void { bundleFile.reload() }
    function status(): string {
      if (!root.hasData) return "no data · " + root.statusReason
      if (root.shit) return "when running like shit"
      if (root.perfect) return "running perfect"
      return root.nsText()
    }
  }

  implicitWidth: button.implicitWidth
  implicitHeight: button.implicitHeight
  readonly property bool shouldShow: hasData ? (showWhenStale || !stale) : showWhenStale
  visible: shouldShow

  WidgetButton {
    id: button
    anchors.fill: parent
    bar: root.bar
    text: root.display === "reader"
      ? (root.readerFraction < 0 ? "—" : Math.round(root.readerFraction * 100) + "%")
      : ""
    tooltipText: root.tooltipText()
    hasVisualContent: true
    horizontalMargin: 5
    onPressed: function(pressedButton) {
      if (pressedButton === Qt.LeftButton) root.launchCommand()
    }

    Row {
      anchors.centerIn: parent
      spacing: 4
      visible: root.display !== "reader"

      Item {
        width: root.spriteSize
        height: root.spriteSize

        Image {
          id: sprite
          anchors.fill: parent
          source: root.currentFrame
          fillMode: Image.PreserveAspectFit
          smooth: true
          visible: false
          layer.enabled: true
          sourceSize.width: Math.ceil(32 * Screen.devicePixelRatio)
          sourceSize.height: Math.ceil(32 * Screen.devicePixelRatio)
        }

        MultiEffect {
          anchors.fill: parent
          source: sprite
          colorization: 1.0
          colorizationColor: root.lightColor
        }
      }

      Text {
        visible: root.display === "cat+reader"
        anchors.verticalCenter: parent.verticalCenter
        text: root.readerFraction < 0 ? "—" : Math.round(root.readerFraction * 100) + "%"
        color: root.lightColor
        font.pixelSize: Math.max(8, Math.round(root.spriteSize * 0.45))
      }
    }
  }
}
