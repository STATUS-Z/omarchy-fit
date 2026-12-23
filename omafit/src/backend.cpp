#include "backend.h"

#include <QDateTime>
#include <QDir>
#include <QFile>
#include <QFileInfo>
#include <QJsonDocument>
#include <QJsonObject>
#include <QJsonParseError>
#include <QProcess>
#include <QJsonArray>
#include <QSaveFile>
#include <QStandardPaths>
#include <QStringList>
#include <QUrl>

namespace {
// The daemon's state directory. Hardcoded rather than configurable: it is where
// omarchy-fit writes, and a second path would be a second thing to keep in step.
constexpr auto kBundlePath = "/var/lib/omarchy-fit/bundle.json";
} // namespace

Backend::Backend(QObject *parent) : Backend(QString::fromLatin1(kBundlePath), QString(), parent) {}

Backend::Backend(const QString &bundlePath, QObject *parent)
    : Backend(bundlePath, QString(), parent)
{
}

Backend::Backend(const QString &bundlePath, const QString &prefsPath, QObject *parent)
    : QObject(parent), m_path(bundlePath), m_prefsPath(prefsPath)
{
    // A replaced file drops out of the watcher's list, so every read re-arms. The
    // directory is watched as well, because the file may not exist yet and a watch
    // on a missing path never fires -- a daemon started after the window would
    // otherwise never appear.
    connect(&m_watcher, &QFileSystemWatcher::fileChanged, this, [this] {
        readBundle();
        readModel();
        armWatch();
    });
    connect(&m_watcher, &QFileSystemWatcher::directoryChanged, this, [this] {
        readBundle();
        readModel();
        armWatch();
    });

    if (m_prefsPath.isEmpty()) {
        m_prefsPath = QStandardPaths::writableLocation(QStandardPaths::ConfigLocation)
                      + QStringLiteral("/omafit/omafit.json");
    }
    m_prefs = defaultPrefs();
    loadPrefs();

    armWatch();
    readBundle();
    readModel();
}

QString Backend::bundlePath() const
{
    return m_path;
}

void Backend::armWatch()
{
    // Re-add the file if the watcher lost it, and the directory if it exists.
    // `addPath` on an already-watched path is a no-op, so this is safe to call
    // after every read.
    const QString path = bundlePath();
    if (QFileInfo::exists(path) && !m_watcher.files().contains(path)) {
        m_watcher.addPath(path);
    }
    const QString dir = QFileInfo(path).absolutePath();
    if (QFileInfo::exists(dir) && !m_watcher.directories().contains(dir)) {
        m_watcher.addPath(dir);
    }
    const QString modelPath = dir + QStringLiteral("/model.json");
    if (QFileInfo::exists(modelPath) && !m_watcher.files().contains(modelPath)) {
        m_watcher.addPath(modelPath);
    }
}

void Backend::refresh()
{
    readBundle();
    readModel();
    armWatch();
}

QVariantMap Backend::defaultPrefs() const
{
    return QVariantMap{
        {QStringLiteral("preset"), 1},
        {QStringLiteral("updateMs"), 0},
        {QStringLiteral("shown"), QStringList{QStringLiteral("reader"), QStringLiteral("siphon"),
                                              QStringLiteral("boost"), QStringLiteral("deadline"),
                                              QStringLiteral("vpower"), QStringLiteral("reasons")}},
    };
}

void Backend::loadPrefs()
{
    QFile file(m_prefsPath);
    if (!file.exists() || !file.open(QIODevice::ReadOnly))
        return;
    QJsonParseError error{};
    const QJsonDocument doc = QJsonDocument::fromJson(file.readAll(), &error);
    if (error.error != QJsonParseError::NoError || !doc.isObject())
        return;
    QVariantMap loaded = doc.object().toVariantMap();
    QVariantMap merged = defaultPrefs();
    for (auto it = loaded.cbegin(); it != loaded.cend(); ++it)
        merged[it.key()] = it.value();
    m_prefs = merged;
}

void Backend::savePrefs(const QVariantMap &prefs)
{
    QVariantMap merged = defaultPrefs();
    for (auto it = prefs.cbegin(); it != prefs.cend(); ++it)
        merged[it.key()] = it.value();
    m_prefs = merged;
    emit prefsChanged();

    const QDir dir = QFileInfo(m_prefsPath).absoluteDir();
    if (!dir.exists() && !QDir().mkpath(dir.absolutePath()))
        return;

    QSaveFile file(m_prefsPath);
    file.setDirectWriteFallback(false);
    if (!file.open(QIODevice::WriteOnly))
        return;
    file.write(QJsonDocument(QJsonObject::fromVariantMap(m_prefs)).toJson());
    file.commit();
}

void Backend::readModel()
{
    const QString path = QFileInfo(bundlePath()).absolutePath() + QStringLiteral("/model.json");
    QFile file(path);
    if (!file.exists() || !file.open(QIODevice::ReadOnly)) {
        if (!m_model.isEmpty()) {
            m_model.clear();
            emit modelChanged();
        }
        return;
    }
    QJsonParseError error{};
    const QJsonDocument doc = QJsonDocument::fromJson(file.readAll(), &error);
    if (error.error != QJsonParseError::NoError || !doc.isObject())
        return;
    m_model = doc.object().toVariantMap();
    emit modelChanged();
}

void Backend::readBundle()
{
    const QString path = bundlePath();

    QFile file(path);
    if (!file.exists()) {
        m_live = false;
        m_statusReason = QStringLiteral("no bundle at %1; the omarchy-fit daemon is not running").arg(path);
        m_bundle.clear();
        m_reader.clear();
        m_siphon.clear();
        m_ticks = 0;
        m_updated.clear();
        m_ageSeconds = -1.0;
        emit bundleChanged();
        return;
    }

    // Read-only is enough; the daemon owns the file. If the daemon is mid-replace
    // the open can fail transiently, which is not an error worth reporting -- the
    // next tick's watch fires and reads again.
    if (!file.open(QIODevice::ReadOnly)) {
        m_live = false;
        m_statusReason = QStringLiteral("bundle exists but could not be read: %1").arg(file.errorString());
        emit bundleChanged();
        return;
    }

    const QByteArray raw = file.readAll();
    file.close();

    QJsonParseError error{};
    const QJsonDocument doc = QJsonDocument::fromJson(raw, &error);
    if (error.error != QJsonParseError::NoError) {
        m_live = false;
        m_statusReason = QStringLiteral("bundle is not valid JSON at offset %1: %2")
                             .arg(error.offset)
                             .arg(error.errorString());
        emit bundleChanged();
        return;
    }
    if (!doc.isObject()) {
        m_live = false;
        m_statusReason = QStringLiteral("bundle parsed but is not a JSON object");
        emit bundleChanged();
        return;
    }

    m_bundle = doc.object().toVariantMap();
    m_live = true;
    m_statusReason.clear();

    m_ticks = m_bundle.value(QStringLiteral("ticks")).toInt();
    m_updated = m_bundle.value(QStringLiteral("updated")).toString();

    // Absent rather than zero. A daemon older than the reader work writes no
    // `reader` key at all, and showing 0.0% CPU for a reader that was never
    // measured would be the silent default this project exists to avoid.
    m_reader = m_bundle.value(QStringLiteral("reader")).toMap();
    m_siphon = m_bundle.value(QStringLiteral("siphon")).toMap();

    // Age from the document's own `updated` stamp, not from the file's mtime: a
    // daemon that stopped ticking leaves the mtime fresh only if something else
    // touched the file, while the stamp is what the daemon itself last wrote.
    if (!m_updated.isEmpty()) {
        const QDateTime stamp = QDateTime::fromString(m_updated, Qt::ISODate);
        if (stamp.isValid()) {
            m_ageSeconds = stamp.secsTo(QDateTime::currentDateTime());
        } else {
            m_ageSeconds = -1.0;
        }
    } else {
        m_ageSeconds = -1.0;
    }

    emit bundleChanged();
}

void Backend::probeVpower()
{
    // The v-power gate lives in the daemon's tree, not in the bundle: it runs the
    // monitor binary over two workload windows and compares the hardware counters.
    // That means a subprocess and a measured second, so it is only ever run when
    // asked, never on a tick.
    if (m_vpowerRunning)
        return;

    const QStringList scripts{
        QStringLiteral("/usr/local/lib/omarchy-fit/vpower.py"),
        QDir::homePath() + QStringLiteral("/Work/omarchy-fit-delta/vpower.py"),
    };
    QString script;
    for (const QString &candidate : scripts) {
        if (QFileInfo::exists(candidate)) {
            script = candidate;
            break;
        }
    }

    // Software evidence is cgroup v2 plus fabric V_t. The Rust PMU binary is
    // optional enrichment, not a requirement.
    if (script.isEmpty()) {
        m_vpower = QVariantMap{
            {QStringLiteral("ok"), false},
            {QStringLiteral("status"), QStringLiteral("refused")},
            {QStringLiteral("reason"),
             QStringLiteral("vpower.py is not installed under /usr/local/lib/omarchy-fit or ~/Work/omarchy-fit-delta")},
        };
        emit vpowerChanged();
        return;
    }

    m_vpowerRunning = true;
    emit vpowerChanged();

    if (m_vpowerProcess == nullptr) {
        m_vpowerProcess = new QProcess(this);
        connect(m_vpowerProcess, &QProcess::finished, this,
                [this](int code, QProcess::ExitStatus status) {
                    m_vpowerRunning = false;
                    const QByteArray out = m_vpowerProcess->readAllStandardOutput();
                    const QByteArray err = m_vpowerProcess->readAllStandardError();
                    QJsonParseError parseError{};
                    const QJsonDocument doc = QJsonDocument::fromJson(out, &parseError);
                    if (status == QProcess::NormalExit && code == 0 && doc.isObject()) {
                        m_vpower = doc.object().toVariantMap();
                    } else {
                        // A refusal is a result. Record what the gate said rather
                        // than an empty map that would read as "not run".
                        m_vpower = QVariantMap{
                            {QStringLiteral("ok"), false},
                            {QStringLiteral("status"), QStringLiteral("refused")},
                            {QStringLiteral("reason"),
                             QString::fromUtf8(err).trimmed().isEmpty()
                                 ? QStringLiteral("the probe exited %1").arg(code)
                                 : QString::fromUtf8(err).trimmed().left(300)},
                        };
                    }
                    emit vpowerChanged();
                });
    }

    // `--probe` asks what the monitor can see without running the comparison,
    // which is the cheap question and the one the box answers.
    m_vpowerProcess->start(QStringLiteral("python3"),
                           {script, QStringLiteral("--probe"), QStringLiteral("--json")});
}
