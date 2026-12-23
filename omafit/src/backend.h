#pragma once

#include <QByteArray>
#include <QFileSystemWatcher>
#include <QObject>
#include <QString>
#include <QVariantMap>

class QProcess;

// Backend — reads the omarchy-fit monitor channel.
//
// The channel is a file: /var/lib/omarchy-fit/bundle.json, written by the daemon
// once per tick. It is written through a temp file and `os.replace`, so the inode
// changes on every tick and a watcher bound to the old inode goes deaf after the
// first update. QFileSystemWatcher follows paths, not inodes, but it also drops a
// path from its list when the file is replaced, so the watch is re-armed after
// every read. Without that the window would show the first tick forever and look
// like a frozen daemon rather than a broken watcher.
//
// Nothing here parses the bundle's meaning. It hands QML the document and a few
// derived scalars, and QML decides what to draw. That keeps the C++ to the part
// that can fail -- file reading, watch re-arming, JSON validity -- and leaves the
// layout to the language it belongs in.
class Backend : public QObject {
    Q_OBJECT

    // True when the bundle file exists and last parsed as an object. False covers
    // three different situations -- no daemon, no file, unreadable JSON -- and
    // `statusReason` says which, because "not ok" with no reason is the silent
    // default this whole project refuses.
    Q_PROPERTY(bool live READ live NOTIFY bundleChanged)
    Q_PROPERTY(QString statusReason READ statusReason NOTIFY bundleChanged)
    Q_PROPERTY(QString bundlePath READ bundlePath CONSTANT)

    // The whole document, so QML can reach any key without a new property per
    // field. Keys absent from the document read as undefined in QML, which is how
    // the reader/siphon views know the running daemon predates them.
    Q_PROPERTY(QVariantMap bundle READ bundle NOTIFY bundleChanged)

    // Tick and freshness, shown in the header. `ageSeconds` is negative when there
    // is no bundle, so the view can say "no data" rather than "0s old".
    Q_PROPERTY(int ticks READ ticks NOTIFY bundleChanged)
    Q_PROPERTY(QString updated READ updated NOTIFY bundleChanged)
    Q_PROPERTY(double ageSeconds READ ageSeconds NOTIFY bundleChanged)

    // The reader/siphon state, exposed as its own property so the view can tell
    // "the daemon has not reported this yet" from "it reported zero". An empty map
    // means absent.
    Q_PROPERTY(QVariantMap reader READ reader NOTIFY bundleChanged)
    Q_PROPERTY(QVariantMap siphon READ siphon NOTIFY bundleChanged)
    Q_PROPERTY(bool hasReader READ hasReader NOTIFY bundleChanged)
    Q_PROPERTY(bool hasSiphon READ hasSiphon NOTIFY bundleChanged)

    // v-power. It is not a daemon producer -- it is a gate that runs the monitor
    // binary and compares two workload windows -- so it is not in the bundle. The
    // view asks for it explicitly, and the answer is either a measurement or a
    // refusal with the errno that caused it. On this machine it is a refusal: the
    // vpower binary is not installed, so there is nothing to measure with.
    Q_PROPERTY(QVariantMap vpower READ vpower NOTIFY vpowerChanged)
    Q_PROPERTY(bool vpowerRunning READ vpowerRunning NOTIFY vpowerChanged)

    // model.json sits next to the bundle. It is the plane's static description,
    // not a tick, so it is watched the same way but exposed separately.
    Q_PROPERTY(QVariantMap model READ model NOTIFY modelChanged)
    Q_PROPERTY(bool hasModel READ hasModel NOTIFY modelChanged)

    // Window prefs live under ~/.config/omafit/omafit.json. Saved atomically.
    Q_PROPERTY(QVariantMap prefs READ prefs NOTIFY prefsChanged)

public:
    explicit Backend(QObject *parent = nullptr);

    // A backend reading a specific file. Tests use this so they never depend on
    // the daemon running or touch the user's own state directory.
    explicit Backend(const QString &bundlePath, QObject *parent = nullptr);
    Backend(const QString &bundlePath, const QString &prefsPath, QObject *parent = nullptr);

    bool live() const { return m_live; }
    QString statusReason() const { return m_statusReason; }
    QString bundlePath() const;
    QVariantMap bundle() const { return m_bundle; }
    int ticks() const { return m_ticks; }
    QString updated() const { return m_updated; }
    double ageSeconds() const { return m_ageSeconds; }
    QVariantMap reader() const { return m_reader; }
    QVariantMap siphon() const { return m_siphon; }
    bool hasReader() const { return !m_reader.isEmpty(); }
    bool hasSiphon() const { return !m_siphon.isEmpty(); }
    QVariantMap vpower() const { return m_vpower; }
    bool vpowerRunning() const { return m_vpowerRunning; }
    QVariantMap model() const { return m_model; }
    bool hasModel() const { return !m_model.isEmpty(); }
    QVariantMap prefs() const { return m_prefs; }

    // Re-read now. Public so a test can drive it without waiting for a tick, and
    // so the window can offer a manual refresh.
    Q_INVOKABLE void refresh();

    // Run the v-power probe. Deliberately explicit rather than automatic: it
    // spawns a subprocess, so it must not happen on every tick or on startup
    // without the user asking. The view offers it from the v-power box.
    Q_INVOKABLE void probeVpower();

    Q_INVOKABLE void savePrefs(const QVariantMap &prefs);

signals:
    void bundleChanged();
    void vpowerChanged();
    void modelChanged();
    void prefsChanged();

private:
    void armWatch();
    void readBundle();
    void readModel();
    void loadPrefs();
    QVariantMap defaultPrefs() const;

    QFileSystemWatcher m_watcher;
    QString m_path;
    QVariantMap m_bundle;
    QVariantMap m_reader;
    QVariantMap m_siphon;
    QVariantMap m_vpower;
    QVariantMap m_model;
    QVariantMap m_prefs;
    QString m_prefsPath;
    bool m_vpowerRunning = false;
    QProcess *m_vpowerProcess = nullptr;
    bool m_live = false;
    QString m_statusReason = QStringLiteral("no bundle read yet");
    int m_ticks = 0;
    QString m_updated;
    double m_ageSeconds = -1.0;
};
