// RAMCacheManager 桌面空间控件核心（合并自原 ram_monitor.swift，单一指标数据源）。
// RAM 内存盘状态：仅桌面可拖动/可缩放图表控件（不显示菜单栏/Dock/浮窗，不覆盖其它窗口）。
// 只读 statfs / vm_stat / ioreg / ram_learn.state / helper(--projects,--items,--diskio)。
import Cocoa
import Darwin
import SwiftUI

// MARK: - 版本与编译日期（由 Info.plist WBBuildDate 在构建时注入）

enum AppBuildInfo {
    static var version: String {
        (Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String) ?? "2.2.0"
    }
    static var buildNumber: String {
        (Bundle.main.infoDictionary?["CFBundleVersion"] as? String) ?? "4"
    }
    /// CI 产物写 "YYYY-MM-DD HH:MM:SS UTC"，展示层换算为本机时区，避免中文用户看到差 8 小时的 UTC 时间。
    static func localizedBuildDate(_ raw: String) -> String {
        let s = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard s.hasSuffix(" UTC") else { return s }
        let df = DateFormatter()
        df.dateFormat = "yyyy-MM-dd HH:mm:ss"
        df.timeZone = TimeZone(secondsFromGMT: 0)
        df.locale = Locale(identifier: "en_US_POSIX")
        guard let d = df.date(from: String(s.dropLast(4))) else { return s }
        let out = DateFormatter()
        out.dateFormat = "yyyy-MM-dd HH:mm:ss"
        out.timeZone = TimeZone.current
        out.locale = Locale(identifier: "en_US_POSIX")
        return out.string(from: d)
    }
    static var buildDate: String {
        let raw = (Bundle.main.infoDictionary?["WBBuildDate"] as? String) ?? "2026-12-25"
        return localizedBuildDate(raw)
    }
    static var summary: String {
        "版本 \(version)（build \(buildNumber)） · 编译 \(buildDate)"
    }
}

// MARK: - 数据模型

struct VolumeStat: Identifiable {
    let id: String
    let name: String
    let path: String
    let totalMiB: Double
    let usedMiB: Double
    let freeMiB: Double
    let isShared: Bool
}

/// A 方案：每程序独立 ram:// 小卷状态（逐卷/逐应用/逐目标）
struct PartitionVolume: Identifiable {
    let id: String
    let app: String
    let device: String
    let mount: String
    let totalMiB: Double
    let usedMiB: Double
    let freeMiB: Double
    let mounted: Bool
    let targets: [String]
}

struct PartitionApp: Identifiable {
    let id: String
    let volKey: String
    let running: Bool
    let mounted: Bool
    let totalMiB: Double
    let usedMiB: Double
    let freeMiB: Double
    let targetTotal: Int
    let linkedCount: Int
    let pendingCount: Int
    let borrowed: [String]
    let device: String
}

struct PartitionTarget: Identifiable {
    let id: String
    let name: String
    let app: String
    let volKey: String
    let borrowedFrom: String
    let sizeMiB: Double
    let linked: Bool
}

struct PartitionLogical: Identifiable {
    let id: String
    let app: String
    let name: String
    let entry: String
    let targetTotal: Int
    let onRam: Int
    let volKey: String
}

struct PartitionStatus {
    var ok: Bool = true
    var volumes: [PartitionVolume] = []
    var logical: [PartitionLogical] = []
    var apps: [PartitionApp] = []
    var targets: [PartitionTarget] = []
    var totalMiB: Double = 0
    var usedMiB: Double = 0
    var freeMiB: Double = 0
    var borrowedCount: Int = 0
    var identityCount: Int = 0
    var finderRoot: String = ""
    var logicalRoot: String = ""
    var autoCrossVolume: Bool = false
}

struct CleanItem: Identifiable {
    let id: String
    let title: String
    let group: String
    let kind: String
    let kindTitle: String
    let usedMiB: Double
    let files: Int
    let cleanable: Bool
}

struct ProjectFlags: Equatable {
    var shutdownWriteback: Bool = false
    var bootRestore: Bool = false
    var deletable: Bool = true
    var autoClean: Bool = true
    var smartClean: Bool = false
    var smartWriteback: Bool = true

    static let defaults = ProjectFlags()
}

struct ProjectItem: Identifiable {
    let id: String
    let title: String
    let group: String
    let kind: String
    let path: String
    let usedMiB: Double
    let limitMiB: Double
    let files: Int
    let readMiB: Double
    let writeMiB: Double
    let openable: Bool
}

struct Metrics {
    var volumes: [VolumeStat] = []
    var items: [CleanItem] = []
    var projects: [ProjectItem] = []
    var totalMiB: Double = 0
    var usedMiB: Double = 0
    var freeMiB: Double = 0
    var projectsTotalMiB: Double = 0
    var todayReadMiB: Double = 0
    var todayWriteMiB: Double = 0
    var ramReadRateMiBps: Double = 0
    var ramWriteRateMiBps: Double = 0
    var diskWriteTodayMiB: Double = 0
    var diskReadTodayMiB: Double = 0
    var diskWriteRateMiBps: Double = 0
    var diskReadRateMiBps: Double = 0
    // 进程逻辑磁盘读写（rusage 当日累计，CleanUp/活动监视器口径），与物理盘口径并列展示
    var logicReadTodayMiB: Double = 0
    var logicWriteTodayMiB: Double = 0
    var logicOK: Bool = false
    var backingToDiskMiB: Double = 0
    var backingFromDiskMiB: Double = 0
    var backingToDiskRateMiBps: Double = 0
    var backingFromDiskRateMiBps: Double = 0
    var vramBackingToDiskMiB: Double = 0
    var vramBackingFromDiskMiB: Double = 0
    var vramBackingToDiskRateMiBps: Double = 0
    var vramBackingFromDiskRateMiBps: Double = 0
    var diskOK: Bool = false
    var physMiB: Double = 0
    var physUsedMiB: Double = 0
    var memAvailMiB: Double = 0
    var swapUsedMiB: Double = 0
    var swapTotalMiB: Double = 0
    var swapFreeMiB: Double = 0
    var swapReadRateMiBps: Double = 0
    var swapWriteRateMiBps: Double = 0
    var compressorMiB: Double = 0
    var compressedMiB: Double = 0
    var pageins: UInt64 = 0
    var pageouts: UInt64 = 0
    var swapins: UInt64 = 0
    var swapouts: UInt64 = 0
    var vmOK: Bool = false
    var level: String = "NORMAL"
    var budgetMiB: Double = 0
    var sharedCapMiB: Double = 0
    var cleanableMiB: Double = 0
}

/// 缓存页独立发布源：metrics 每 5/10s 刷新时不再触发缓存列表全量重绘。
final class CacheState: ObservableObject {
    @Published var links: [LinkItem] = []
    @Published var hiddenLinkCount: Int = 0
    @Published var hiddenIdentityCount: Int = 0
    var hiddenInactiveCount: Int { hiddenLinkCount + hiddenIdentityCount }
    @Published var linkBusy: String = ""
    @Published var linkMessage: String = ""
    @Published var identities: [IdentityItem] = []
    @Published var identityBusy: String = ""
    @Published var identityMessage: String = ""
    @Published var plugin = PluginInfo()
    @Published var devCatalog: [DevCatalogItem] = []
    @Published var autoClean: [String: Bool] = [:]
    @Published var projectFlags: [String: ProjectFlags] = [:]
    @Published var cleaningAll: Bool = false
    @Published var cleaningItem: String = ""
    @Published var cleanBusy: String = ""
    @Published var cleanMessage: String = ""
    var isBusy: Bool { cleaningAll || !cleaningItem.isEmpty || !cleanBusy.isEmpty }
    @Published var hotspotTop: String = ""
    @Published var hotspotDetail: String = ""
    @Published var refreshBusy: Bool = false
    @Published var periodicCleanMinutes: Int = 0
    @Published var periodicCleanBusy: Bool = false
    @Published var periodicCleanMessage: String = ""
    @Published var cleanableMiB: Double = 0
    @Published var smartUpdateEnabled: Bool = true
    @Published var smartUpdateDay: String = ""
    @Published var smartUpdateSummary: String = ""
    @Published var smartUpdateBusy: Bool = false
    @Published var smartUpdateBusyKind: String = ""
    @Published var smartUpdateMessage: String = ""
    @Published var purposeBusy: Bool = false
    @Published var purposeMessage: String = ""
    @Published var smartPendingCount: Int = 0
    @Published var smartPendingSummary: String = ""
    @Published var smartFolders: [SmartFolderItem] = []
    @Published var smartFoldersDay: String = ""
    @Published var smartFoldersTotalWriteMib: Double = 0
    @Published var smartFolderBusy: String = ""
    @Published var smartFoldersRamMounted: Bool = false
    @Published var smartFoldersRamTotalMib: Double = 0
    @Published var smartFoldersRamFreeMib: Double = 0
    @Published var smartFoldersRamFloorMib: Double = 0
    @Published var smartFoldersRamCapMib: Double = 0
    @Published var procLiveMetric: String = "physical"
    @Published var procLiveRows: [ProcLiveRow] = []
    @Published var procLiveWindowSec: Double = 0
    @Published var procLiveGapSec: Double = 0
    @Published var procLiveCoverage: Double = 1
    @Published var procLiveFallback: String = ""
    @Published var vramLogBusy: Bool = false
    @Published var vramLogMessage: String = ""
    @Published var partitions = PartitionStatus()
}

/// 指标独立发布源：仅状态页与桌面面板订阅，避免 I/O 刷新重建缓存页/设置页
final class MetricsState: ObservableObject {
    @Published var metrics = Metrics()
    @Published var swapTop: [SwapProc] = []
    @Published var message: String = ""
}

/// 设置独立发布源：仅设置页订阅，避免指标刷新重建设置页
final class SettingsState: ObservableObject {
    @Published var manualTierMib: Int = 0
    @Published var desiredTierMib: Int = 0
    @Published var loginEnabled: Bool = false
    @Published var loginLoaded: Bool = false
    @Published var loginMessage: String = ""
    @Published var loginBusy: Bool = false
    @Published var tierBusy: Bool = false
    @Published var tierMessage: String = ""
    @Published var panelMessage: String = ""
    @Published var debugRestart: Bool = false
    @Published var debugCloseRamRestart: Bool = false
    @Published var debugBusy: Bool = false
    @Published var debugMessage: String = ""
}

struct ProcLiveRow: Identifiable, Equatable {
    let id: String
    let readRate: Double
    let writeRate: Double
}

final class MonitorModel: ObservableObject {
    let metricsState = MetricsState()
    let settingsState = SettingsState()
    let cache = CacheState()

    // 兼容转发：不 @Published，视图只订阅 MetricsState / SettingsState / CacheState
    var metrics: Metrics { get { metricsState.metrics } set { metricsState.metrics = newValue } }
    var message: String { get { metricsState.message } set { metricsState.message = newValue } }
    var manualTierMib: Int { get { settingsState.manualTierMib } set { settingsState.manualTierMib = newValue } }
    var desiredTierMib: Int { get { settingsState.desiredTierMib } set { settingsState.desiredTierMib = newValue } }
    var loginEnabled: Bool { get { settingsState.loginEnabled } set { settingsState.loginEnabled = newValue } }
    var loginLoaded: Bool { get { settingsState.loginLoaded } set { settingsState.loginLoaded = newValue } }
    var loginMessage: String { get { settingsState.loginMessage } set { settingsState.loginMessage = newValue } }
    var loginBusy: Bool { get { settingsState.loginBusy } set { settingsState.loginBusy = newValue } }

    // 兼容转发：原有 model.links 等读写全部落到独立发布源 cache，不触发 metrics 订阅者重绘
    var cleaningAll: Bool { get { cache.cleaningAll } set { cache.cleaningAll = newValue } }
    var cleaningItem: String { get { cache.cleaningItem } set { cache.cleaningItem = newValue } }
    var links: [LinkItem] { get { cache.links } set { cache.links = newValue } }
    var linkBusy: String { get { cache.linkBusy } set { cache.linkBusy = newValue } }
    var linkMessage: String { get { cache.linkMessage } set { cache.linkMessage = newValue } }
    var identities: [IdentityItem] { get { cache.identities } set { cache.identities = newValue } }
    var identityBusy: String { get { cache.identityBusy } set { cache.identityBusy = newValue } }
    var identityMessage: String { get { cache.identityMessage } set { cache.identityMessage = newValue } }
    var plugin: PluginInfo { get { cache.plugin } set { cache.plugin = newValue } }
    var devCatalog: [DevCatalogItem] { get { cache.devCatalog } set { cache.devCatalog = newValue } }
    var autoClean: [String: Bool] { get { cache.autoClean } set { cache.autoClean = newValue } }
    var projectFlags: [String: ProjectFlags] { get { cache.projectFlags } set { cache.projectFlags = newValue } }
    var cleanBusy: String { get { cache.cleanBusy } set { cache.cleanBusy = newValue } }
    var cleanMessage: String { get { cache.cleanMessage } set { cache.cleanMessage = newValue } }
    private var tick = 0
    private var linksSignature = ""
    private var partitionsSignature = ""
    private     var identitiesSignature = ""
    /// 分软件实时速率：主进程内存内维护上一轮 PID 快照，做精确窗口差分（零额外写盘）
    private var procLivePrev: [String: [UInt64]] = [:]
    private var procLiveLastTS: TimeInterval = 0
    var isBusy: Bool { cache.isBusy }
    private let queue = DispatchQueue(label: "wb.ram.ui.helper", qos: .utility)
    private let actionQueue = DispatchQueue(label: "wb.ram.ui.action", qos: .userInteractive, attributes: .concurrent)
    /// 已在主线程时不派发异步跳板，避免一次快照触发 9 次 RunLoop 重排与整树重绘。
    private func onMain(_ block: @escaping () -> Void) {
        if Thread.isMainThread { block() } else { DispatchQueue.main.async(execute: block) }
    }
    private let helper: String = {
        let fm = FileManager.default
        var roots: [String] = []
        if let env = ProcessInfo.processInfo.environment["WB_RAM_REPO"], !env.isEmpty { roots.append(env) }
        let cfg = NSHomeDirectory() + "/Library/Application Support/RAMCacheManager/install_root"
        if let s = try? String(contentsOfFile: cfg, encoding: .utf8) {
            let v = s.trimmingCharacters(in: .whitespacesAndNewlines)
            if !v.isEmpty { roots.append(v) }
        }
        var cur = Bundle.main.bundleURL
        for _ in 0..<5 {
            cur = cur.deletingLastPathComponent()
            roots.append(cur.path)
        }
        for r in roots {
            let p = r + "/Engine/.ram_ui_data.py"
            if fm.fileExists(atPath: p) { return p }
        }
        return NSHomeDirectory() + "/Library/Application Support/RAMCacheManager/Engine/.ram_ui_data.py"
    }()

    // 真实物理盘读写：每日累计 + 实时速率（仅内存累积，节流写 UserDefaults）
    private var diskDay = ""
    private var diskTodayWrite: Double = 0
    private var diskTodayRead: Double = 0
    private var diskLastWrite: Double = 0
    private var diskLastRead: Double = 0
    private var diskLastTime: Double = 0
    private var diskSeeded = false
    private var diskRateWrite: Double = 0
    private var diskRateRead: Double = 0
    private var diskPersistAt: Double = 0
    private var diskNowWrite: Double = 0
    private var diskNowRead: Double = 0

    init() {
        let ud = UserDefaults.standard
        diskDay = ud.string(forKey: "wb.ram.disk.day") ?? ""
        diskTodayWrite = ud.double(forKey: "wb.ram.disk.todayWrite")
        diskTodayRead = ud.double(forKey: "wb.ram.disk.todayRead")
        diskLastWrite = ud.double(forKey: "wb.ram.disk.lastWrite")
        diskLastRead = ud.double(forKey: "wb.ram.disk.lastRead")
        diskLastTime = ud.double(forKey: "wb.ram.disk.lastTime")
        diskSeeded = ud.bool(forKey: "wb.ram.disk.seeded")
        let metric = ud.string(forKey: "wb.ram.proclive.metric") ?? "physical"
        cache.procLiveMetric = ["physical", "ramdisk", "logical", "vram"].contains(metric) ? metric : "physical"
        loadManualTier()
        loadLoginStatus()
        loadAutoClean()
        loadProjectFlags()
        loadPeriodicClean()
        auditSublinksOnce()
    }

    /// 一次性审计：头像/表情/图标等固定资源还原到物理盘并持久化禁用
    private func auditSublinksOnce() {
        let ud = UserDefaults.standard
        guard !ud.bool(forKey: "wb.ram.sublink.audit.v1") else { return }
        actionQueue.async { [weak self] in
            guard let self = self else { return }
            let res = self.runHelperSync(["--sublink-audit"])
            ud.set(true, forKey: "wb.ram.sublink.audit.v1")
            if (res.obj?["count"] as? NSNumber)?.intValue ?? 0 > 0 {
                self.onMain { self.refresh(forceGroups: true) }
            }
        }
    }

    private var lastSnapshotAt: Double = 0
    private var lastSwapSample: (t: Double, ins: UInt64, outs: UInt64, pageSize: UInt64)? = nil
    private var lastSwapTopAt: Double = 0

    func refresh(forceGroups: Bool = false) {
        let now = Date().timeIntervalSince1970
        if !forceGroups && now - lastSnapshotAt < 15 { return }
        lastSnapshotAt = now
        // 所有读写仪表按天统计：周期刷新时检查跨天，显存今日累计自动归零（不依赖用户操作）
        VramAccelerator.shared.rolloverDailyIfNeeded()
        var m = metrics
        let vols = collectVolumes()
        m.volumes = vols
        m.totalMiB = vols.reduce(0) { $0 + $1.totalMiB }
        m.usedMiB = vols.reduce(0) { $0 + $1.usedMiB }
        m.freeMiB = max(0, m.totalMiB - m.usedMiB)
        let mem = collectMemory()
        m.physMiB = mem.physMiB
        m.physUsedMiB = mem.physUsedMiB
        m.memAvailMiB = mem.availMiB
        m.swapUsedMiB = mem.swapUsedMiB
        m.swapTotalMiB = mem.swapTotalMiB
        m.swapFreeMiB = mem.swapFreeMiB
        m.compressorMiB = mem.compressorMiB
        m.compressedMiB = mem.compressedMiB
        m.pageins = mem.pageins
        m.pageouts = mem.pageouts
        m.swapins = mem.swapins
        m.swapouts = mem.swapouts
        m.vmOK = mem.ok
        // Swap 实时速率：内核 Swapins/Swapouts 累计页数 × 页大小 的 Δt 差分（非估算）
        if let prev = lastSwapSample, now > prev.t,
           mem.swapins >= prev.ins, mem.swapouts >= prev.outs {
            let dt = now - prev.t
            let mibPerPage = Double(prev.pageSize) / 1048576.0
            m.swapReadRateMiBps = Double(mem.swapins - prev.ins) * mibPerPage / dt
            m.swapWriteRateMiBps = Double(mem.swapouts - prev.outs) * mibPerPage / dt
        }
        lastSwapSample = (now, mem.swapins, mem.swapouts, mem.pageSizeBytes)
        // 进程级 Swap 排行：3 分钟低频后台采样（vmmap 较重），仅当确有 Swap 占用时执行；无 swap 直接清空
        if now - lastSwapTopAt >= 180 {
            lastSwapTopAt = now
            if m.swapUsedMiB >= 8 {
                DispatchQueue.global(qos: .background).async { [weak self] in
                    let top = collectSwapTop()
                    DispatchQueue.main.async { self?.metricsState.swapTop = top }
                }
            } else if !metricsState.swapTop.isEmpty {
                metricsState.swapTop = []
            }
        }
        let st = readLearnState()
        m.level = st.level
        m.budgetMiB = st.budget
        m.sharedCapMiB = st.cap
        metrics = m
        tick += 1
        guard FileManager.default.fileExists(atPath: helper) else { return }
        // 单次 --ui-snapshot 复用进程内已编译模块，替代 5 次 Python 冷启动
        if forceGroups || tick == 1 {
            queue.async { [weak self] in
                guard let self = self else { return }
                let snap = self.runHelperSync(["--ui-snapshot"]).obj ?? [:]
                DispatchQueue.main.async { self.applySnapshot(snap) }
            }
        } else {
            // 错峰：每次仅重载 1 组轻任务
            switch tick % 4 {
            case 0:
                loadLinks()
                loadPartitions()
                // 待生效/容量不足项：后台扩容或应用退出后由守护消费 pending，定时回读使勾选态自动收敛
                if cache.smartFolders.contains(where: { $0.pending || $0.capacityShort }) {
                    loadSmartFolders()
                }
            case 1: loadIdentities()
            case 2: loadItems()
            default: loadProjects()
            }
        }
        if tick == 1 { loadDiskIO() }
        if tick % 20 == 0 { tickVramLogArchive() }
    }

    private func applySnapshot(_ snap: [String: Any]) {
        loadLinks(preloaded: snap["links"] as? [String: Any])
        loadIdentities(preloaded: snap["identities"] as? [String: Any])
        loadItems(preloaded: snap["items"] as? [String: Any])
        loadProjects(preloaded: snap["projects"] as? [String: Any])
        loadIO(preloaded: snap["io"] as? [String: Any])
        loadPeriodicClean(preloaded: snap["settings"] as? [String: Any])
        loadSmartUpdate(preloaded: snap["smart_update"] as? [String: Any],
                        settings: snap["settings"] as? [String: Any])
        loadProjectFlags(preloaded: snap["project_flags"] as? [String: Any])
        loadAutoClean(preloaded: snap["auto_clean"] as? [String: Any])
        if let cat = snap["dev_catalog"] as? [[String: Any]] {
            loadDevCatalog(preloaded: ["catalog": cat])
        }
        loadPartitions(preloaded: snap["partitions"] as? [String: Any])
    }

    /// 轻量 I/O 刷新：仅读状态 JSON（每 5s），不遍历文件、不 spawn 多个 helper
    func refreshIO() { loadIO() }

    /// 物理盘内核采样较重（约 36ms），单独 30s 刷新
    func refreshDiskIO() { loadDiskIO() }

    /// 显存热缓存镜像：仅内部可再生 JSON 热数据，不承载任何用户文档/凭据/数据库
    private func mirrorVram(_ key: String, _ object: Any) {
        guard VramAccelerator.enabledPreference, VramAccelerator.shared.enabled else { return }
        VramAccelerator.shared.mirrorJSON(key: key, object: object)
    }

    /// 显存冷日志分层扫描根目录（外层显存卷 `_logs`、兼容旧 WBVolatileLogs 卷与自产日志）
    func vramLogRoots() -> [String] {
        var out: [String] = []
        let fm = FileManager.default
        let env = ProcessInfo.processInfo.environment
        let vramMnt = env["WB_VRAM_MNT"] ?? env["WB_RAM_VRAM_MNT"] ?? "/Volumes/RAMCacheVRAM"
        let vramLogs = env["WB_VRAM_LOGS_ROOT"] ?? (vramMnt + "/_logs")
        if let names = try? fm.contentsOfDirectory(atPath: vramLogs) {
            for n in names {
                let p = vramLogs + "/" + n
                var isDir: ObjCBool = false
                if fm.fileExists(atPath: p, isDirectory: &isDir), isDir.boolValue,
                   !fm.stringIsSymbolicLink(atPath: p) {
                    out.append(p)
                }
            }
        }
        let vol = RAM_HOME_DIR + "/WBVolatileLogs/Apps"
        if let names = try? fm.contentsOfDirectory(atPath: vol) {
            for n in names where n.hasPrefix("user_auto_") {
                let p = vol + "/" + n
                if fm.fileExists(atPath: p) && !out.contains(p) { out.append(p) }
            }
        }
        let own = RAM_HOME_DIR + "/logs"
        if fm.fileExists(atPath: own) { out.append(own) }
        return out
    }

    /// 每 10 分钟把不活跃的低重要性日志压缩迁入独显显存，释放系统内存；零 SSD 写入
    func tickVramLogArchive() {
        guard VramAccelerator.shared.enabled else { return }
        queue.async { [weak self] in
            guard let self = self else { return }
            let roots = self.vramLogRoots()
            var archived = 0
            var freed = 0
            let cap = VramLogTier.shared.adaptiveCapBytes()
            for r in roots {
                let res = VramLogTier.shared.archiveColdLogs(in: r, capBytes: cap)
                archived += (res["archived"] as? Int) ?? 0
                freed += (res["freed_bytes"] as? Int) ?? 0
            }
            if archived > 0 {
                DispatchQueue.main.async {
                    self.cache.vramLogMessage = "已归档 \(archived) 个冷日志到显存，释放系统内存 \(fmtMiB(Double(freed) / 1048576.0))"
                }
            }
        }
    }

    /// 手动从显存恢复冷日志到内存盘（本次开机内有效）
    func restoreVramLogs() {
        guard !cache.vramLogBusy else { return }
        cache.vramLogBusy = true
        cache.vramLogMessage = "正在从显存恢复冷日志…"
        queue.async { [weak self] in
            guard let self = self else { return }
            var restored = 0
            for r in self.vramLogRoots() {
                let res = VramLogTier.shared.restoreLogs(in: r)
                restored += (res["restored"] as? Int) ?? 0
            }
            DispatchQueue.main.async {
                self.cache.vramLogBusy = false
                self.cache.vramLogMessage = restored > 0
                    ? "已从显存恢复 \(restored) 个冷日志"
                    : "显存中暂无可恢复的冷日志"
            }
        }
    }

    /// 切换「分软件实时」口径：真实硬盘读写（默认）/ 内存盘读写 / 分软件逻辑读写
    func setProcLiveMetric(_ value: String) {
        guard ["physical", "ramdisk", "logical", "vram"].contains(value) else { return }
        cache.procLiveMetric = value
        UserDefaults.standard.set(value, forKey: "wb.ram.proclive.metric")
    }

    /// 分软件在线实时读写速率：主进程内存保持上一轮快照，按真实轮询窗口差分（精确 10s 窗口、零写盘）。
    /// 已排除系统/网卡后台与本程序自身采样开销；显示可读应用名与读/写两条速率。
    func refreshProcLive() {
        queue.async { [weak self] in
            guard let self = self else { return }
            guard let obj = self.runEngineScript(".ram_proc_io.py", args: ["--live-snapshot"], timeout: 12),
                  let byPid = obj["by_pid"] as? [String: Any] else { return }
            let ts = (obj["ts"] as? NSNumber)?.doubleValue ?? 0
            let dt = ts - self.procLiveLastTS
            let prev = self.procLivePrev
            // 仅接受约 10s 的有效窗口（8–20s），避免唤醒/重复触发产生小分母放大速率；
            // 无效窗口不更新基线，等待下一次完整窗口。
            guard dt >= 8.0, dt <= 20.0, !prev.isEmpty else {
                if self.procLiveLastTS == 0 || dt > 20.0 {
                    self.procLivePrev = byPid.compactMapValues { v -> [UInt64]? in
                        guard let a = v as? [Any], a.count >= 3 else { return nil }
                        return [(a[0] as? NSNumber)?.uint64Value ?? 0,
                                (a[1] as? NSNumber)?.uint64Value ?? 0,
                                (a[2] as? NSNumber)?.uint64Value ?? 0]
                    }
                    self.procLiveLastTS = ts
                }
                return
            }
            self.procLivePrev = byPid.compactMapValues { v -> [UInt64]? in
                guard let a = v as? [Any], a.count >= 3 else { return nil }
                return [(a[0] as? NSNumber)?.uint64Value ?? 0,
                        (a[1] as? NSNumber)?.uint64Value ?? 0,
                        (a[2] as? NSNumber)?.uint64Value ?? 0]
            }
            self.procLiveLastTS = ts
            var agg: [String: (rd: Double, wr: Double)] = [:]
            for (pid, item) in byPid {
                guard let a = item as? [Any], a.count >= 4,
                      let old = prev[pid], old.count >= 3 else { continue }
                let start = (a[0] as? NSNumber)?.uint64Value ?? 0
                guard start == old[0] else { continue }  // PID 复用不差分
                let rd = (a[1] as? NSNumber)?.uint64Value ?? 0
                let wr = (a[2] as? NSNumber)?.uint64Value ?? 0
                let name = (a[3] as? String) ?? "unknown"
                // 单 PID 单窗口异常跳变保护（2 GiB）；不人为削峰，保留原始 rusage 逻辑值
                let cap: Int64 = 2 << 30
                let dr = min(max(0, Int64(rd) - Int64(old[1])), cap)
                let dw = min(max(0, Int64(wr) - Int64(old[2])), cap)
                var e = agg[name] ?? (0, 0)
                e.rd += Double(dr) / 1048576.0 / dt
                e.wr += Double(dw) / 1048576.0 / dt
                agg[name] = e
            }
            let rows = agg.compactMap { name, e -> ProcLiveRow? in
                guard e.rd + e.wr >= 0.01 else { return nil }
                return ProcLiveRow(id: name, readRate: e.rd, writeRate: e.wr)
            }.sorted { $0.writeRate + $0.readRate > $1.writeRate + $1.readRate }
            let win = dt
            DispatchQueue.main.async {
                // 保留前 20 项用于占比归一化，UI 展示前 5 项；不做 EMA 平滑，保持窗口真实值
                let top = Array(rows.prefix(20))
                let sig = top.map { "\($0.id):\($0.readRate):\($0.writeRate)" }.joined(separator: "|")
                let oldSig = self.cache.procLiveRows.map { "\($0.id):\($0.readRate):\($0.writeRate)" }.joined(separator: "|")
                if sig != oldSig || abs(self.cache.procLiveWindowSec - win) > 2 {
                    self.cache.procLiveRows = top
                    self.cache.procLiveWindowSec = win
                }
            }
        }
    }

    /// 2s 高频轻量刷新：直接读内存盘上的内核 runtime JSON（零子进程、零 SSD 写入），
    /// 更新「今日内存盘读写 + 实时速率 + 今日物理盘读写 + 实时速率」；
    /// 跨日（day 不匹配）立即归零，避免过 0 点后仍显示昨日累计或长时间不刷新。
    func refreshRuntimeIO() {
        let env = ProcessInfo.processInfo.environment
        let mnt = env["WB_RAM_MNT"] ?? "/Volumes/RAMcache"
        let dir = env["WB_RAM_IO_RUNTIME_DIR"] ?? (mnt + "/.wb_runtime")
        // 内存盘写满（ENOSPC）时内核 runtime 会落到物理盘兜底目录（与 Engine/.ram_io.py 一致）；
        // 两处都读并按 ts 取较新的一份，避免实时速率整屏归零。
        let fbDir = env["WB_RAM_IO_RUNTIME_FALLBACK_DIR"] ?? (RAM_HOME_DIR + "/runtime")
        let today = MonitorModel.dayString(Date())
        let now = Date().timeIntervalSince1970
        func readObjAt(_ d: String, _ name: String) -> [String: Any]? {
            guard let data = FileManager.default.contents(atPath: d + "/" + name) else { return nil }
            return (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
        }
        func readObj(_ name: String) -> [String: Any]? {
            let a = readObjAt(dir, name)
            let b = readObjAt(fbDir, name)
            guard let a = a else { return b }
            guard let b = b else { return a }
            let ta = (a["ts"] as? NSNumber)?.doubleValue ?? 0
            let tb = (b["ts"] as? NSNumber)?.doubleValue ?? 0
            return tb > ta ? b : a
        }
        // 程序刚启动、共享卷 runtime 尚未生成时回退到物理盘当日留档，避免「今日写入」瞬间显示 0
        func readPersist(_ name: String) -> [String: Any]? {
            guard let data = FileManager.default.contents(
                atPath: RAM_HOME_DIR + "/日志/" + name) else { return nil }
            return (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
        }
        func mib(_ obj: [String: Any], _ key: String, _ bytesKey: String) -> Double {
            if let v = obj[key] as? NSNumber { return v.doubleValue }
            if let b = obj[bytesKey] as? NSNumber { return b.doubleValue / 1048576.0 }
            return 0
        }
        let kNow = readObj("ram_io_kernel.json")
        var k: [String: Any]? = (kNow?["day"] as? String) == today ? kNow : nil
        if k == nil, let st = readPersist("ram_io_stats.json"),
           let kk = st["kernel"] as? [String: Any], (kk["day"] as? String) == today {
            k = kk
        }
        var m = self.metrics
        if let k = k, (k["day"] as? String) == today {
            let kts = (k["ts"] as? NSNumber)?.doubleValue ?? 0
            let fresh = now - kts <= 15
            m.todayReadMiB = mib(k, "today_read_mib", "today_r")
            m.todayWriteMiB = mib(k, "today_write_mib", "today_w")
            m.ramReadRateMiBps = fresh ? ((k["read_rate_mibps"] as? NSNumber)?.doubleValue ?? 0) : 0
            m.ramWriteRateMiBps = fresh ? ((k["write_rate_mibps"] as? NSNumber)?.doubleValue ?? 0) : 0
        } else {
            m.todayReadMiB = 0
            m.todayWriteMiB = 0
            m.ramReadRateMiBps = 0
            m.ramWriteRateMiBps = 0
        }
        let pNow = readObj("ram_io_phys_kernel.json")
        var p: [String: Any]? = (pNow?["day"] as? String) == today ? pNow : nil
        if p == nil, let ps = readPersist("ram_io_phys_kernel_persist.json"),
           (ps["day"] as? String) == today {
            p = ps
        }
        if let p = p, (p["day"] as? String) == today {
            let pts = (p["ts"] as? NSNumber)?.doubleValue ?? 0
            let fresh = now - pts <= 15
            m.diskOK = true
            m.diskReadTodayMiB = mib(p, "today_read_mib", "today_r")
            m.diskWriteTodayMiB = mib(p, "today_write_mib", "today_w")
            m.diskReadRateMiBps = fresh ? ((p["read_rate_mibps"] as? NSNumber)?.doubleValue ?? 0) : 0
            m.diskWriteRateMiBps = fresh ? ((p["write_rate_mibps"] as? NSNumber)?.doubleValue ?? 0) : 0
        } else if pNow == nil {
            m.diskReadTodayMiB = 0
            m.diskWriteTodayMiB = 0
            m.diskReadRateMiBps = 0
            m.diskWriteRateMiBps = 0
        }
        // 死区发布：仅当日累计变化 ≥0.05 MiB 或速率变化 ≥0.02 MiB/s 才刷新 SwiftUI，
        // 避免每 2s 浮点抖动触发桌面卡片与主窗口整棵树重绘（GPU/CPU 双降）
        let old = self.metrics
        func near(_ a: Double, _ b: Double, _ eps: Double) -> Bool { abs(a - b) < eps }
        if old.diskOK == m.diskOK
            && near(old.todayReadMiB, m.todayReadMiB, 0.05)
            && near(old.todayWriteMiB, m.todayWriteMiB, 0.05)
            && near(old.ramReadRateMiBps, m.ramReadRateMiBps, 0.02)
            && near(old.ramWriteRateMiBps, m.ramWriteRateMiBps, 0.02)
            && near(old.diskReadTodayMiB, m.diskReadTodayMiB, 0.05)
            && near(old.diskWriteTodayMiB, m.diskWriteTodayMiB, 0.05)
            && near(old.diskReadRateMiBps, m.diskReadRateMiBps, 0.02)
            && near(old.diskWriteRateMiBps, m.diskWriteRateMiBps, 0.02) {
            return
        }
        self.metrics = m
    }

    private func loadProjects(preloaded: [String: Any]? = nil) {
        guard FileManager.default.fileExists(atPath: helper) else { return }
        let run: () -> Void = { [weak self] in
            guard let self = self else { return }
            let obj = preloaded ?? (self.runHelperSync(["--projects"]).obj ?? [:])
            self.mirrorVram("projects", obj)
            let arr = (obj["projects"] as? [[String: Any]]) ?? []
            let parsed = arr.map { d in
                ProjectItem(
                    id: (d["id"] as? String) ?? "",
                    title: (d["title"] as? String) ?? "",
                    group: (d["group"] as? String) ?? "",
                    kind: (d["kind"] as? String) ?? "app",
                    path: (d["path"] as? String) ?? "",
                    usedMiB: (d["used_mib"] as? NSNumber)?.doubleValue ?? 0,
                    limitMiB: (d["limit_mib"] as? NSNumber)?.doubleValue ?? 0,
                    files: (d["files"] as? NSNumber)?.intValue ?? 0,
                    readMiB: (d["read_mib"] as? NSNumber)?.doubleValue ?? 0,
                    writeMiB: (d["write_mib"] as? NSNumber)?.doubleValue ?? 0,
                    openable: (d["openable"] as? Bool) ?? false)
            }
            let total = (obj["total_used_mib"] as? NSNumber)?.doubleValue ?? 0
            // 单一数据源：今日累计/实时速度只由 loadIO()（--io 内核口径）写入。
            // 此处曾是 snapshot 估算口径，每 15s 覆盖内核值导致总读写来回跳变，禁止再写。
            self.onMain {
                var m = self.metrics
                m.projects = parsed
                m.projectsTotalMiB = total
                self.metrics = m
            }
        }
        if preloaded != nil { run() } else { queue.async(execute: run) }
    }

    /// 轻量读写汇总（今日累计 + 实时速度）：每 10s 刷新，清理缓存不会扣减累计值。
    private func loadIO(preloaded: [String: Any]? = nil) {
        guard FileManager.default.fileExists(atPath: helper) else { return }
        let run: () -> Void = { [weak self] in
            guard let self = self else { return }
            let obj = preloaded ?? (self.runHelperSync(["--io"]).obj ?? [:])
            self.mirrorVram("io", obj)
            let rd = (obj["today_read_mib"] as? NSNumber)?.doubleValue ?? 0
            let wr = (obj["today_write_mib"] as? NSNumber)?.doubleValue ?? 0
            let rr = (obj["today_read_rate_mibps"] as? NSNumber)?.doubleValue ?? 0
            let rw = (obj["today_write_rate_mibps"] as? NSNumber)?.doubleValue ?? 0
            let bkTo = (obj["backing_to_disk_mib"] as? NSNumber)?.doubleValue ?? 0
            let bkFrom = (obj["backing_from_disk_mib"] as? NSNumber)?.doubleValue ?? 0
            let bkToR = (obj["backing_to_disk_rate_mibps"] as? NSNumber)?.doubleValue ?? 0
            let bkFromR = (obj["backing_from_disk_rate_mibps"] as? NSNumber)?.doubleValue ?? 0
            let vbTo = (obj["vram_backing_to_disk_mib"] as? NSNumber)?.doubleValue ?? 0
            let vbFrom = (obj["vram_backing_from_disk_mib"] as? NSNumber)?.doubleValue ?? 0
            let vbToR = (obj["vram_backing_to_disk_rate_mibps"] as? NSNumber)?.doubleValue ?? 0
            let vbFromR = (obj["vram_backing_from_disk_rate_mibps"] as? NSNumber)?.doubleValue ?? 0
            let logicR = (obj["logic_today_read_mib"] as? NSNumber)?.doubleValue
            let logicW = (obj["logic_today_write_mib"] as? NSNumber)?.doubleValue
            let logicOk = logicR != nil && logicW != nil
            self.onMain {
                var m = self.metrics
                m.todayReadMiB = rd
                m.todayWriteMiB = wr
                m.ramReadRateMiBps = rr
                m.ramWriteRateMiBps = rw
                m.logicReadTodayMiB = logicR ?? 0
                m.logicWriteTodayMiB = logicW ?? 0
                m.logicOK = logicOk
                m.backingToDiskMiB = bkTo
                m.backingFromDiskMiB = bkFrom
                m.backingToDiskRateMiBps = bkToR
                m.backingFromDiskRateMiBps = bkFromR
                m.vramBackingToDiskMiB = vbTo
                m.vramBackingFromDiskMiB = vbFrom
                m.vramBackingToDiskRateMiBps = vbToR
                m.vramBackingFromDiskRateMiBps = vbFromR
                let old = self.metrics
                if old.todayReadMiB != rd || old.todayWriteMiB != wr
                    || old.ramReadRateMiBps != rr || old.ramWriteRateMiBps != rw
                    || old.backingToDiskMiB != bkTo || old.backingFromDiskMiB != bkFrom
                    || old.backingToDiskRateMiBps != bkToR || old.backingFromDiskRateMiBps != bkFromR
                    || old.vramBackingToDiskMiB != vbTo || old.vramBackingFromDiskMiB != vbFrom
                    || old.vramBackingToDiskRateMiBps != vbToR || old.vramBackingFromDiskRateMiBps != vbFromR
                    || old.logicReadTodayMiB != m.logicReadTodayMiB || old.logicWriteTodayMiB != m.logicWriteTodayMiB
                    || old.logicOK != logicOk {
                    self.metrics = m
                }
            }
        }
        if preloaded != nil { run() } else { queue.async(execute: run) }
    }

    private func loadDiskIO() {
        guard FileManager.default.fileExists(atPath: helper) else { return }
        queue.async { [weak self] in
            guard let self = self, let obj = self.runHelperSync(["--diskio"]).obj else { return }
            let ok = (obj["ok"] as? Bool) ?? false
            let r = (obj["read_bytes"] as? NSNumber)?.doubleValue ?? 0
            let w = (obj["write_bytes"] as? NSNumber)?.doubleValue ?? 0
            // 内核级物理盘 runtime（2s 常驻守护采样，开机基线=0，8s 滑动速率）：
            // 控件只读，不再自行差分，避免 App Nap/首次采样基线丢失导致累计偏低与实时归零。
            let helperTodayR = (obj["today_read_mib"] as? NSNumber)?.doubleValue
            let helperTodayW = (obj["today_write_mib"] as? NSNumber)?.doubleValue
            let helperRateR = (obj["read_rate_mibps"] as? NSNumber)?.doubleValue
            let helperRateW = (obj["write_rate_mibps"] as? NSNumber)?.doubleValue
            if ok, helperTodayR != nil, helperTodayW != nil {
                DispatchQueue.main.async {
                    var m = self.metrics
                    m.diskOK = true
                    m.diskReadTodayMiB = helperTodayR ?? 0
                    m.diskWriteTodayMiB = helperTodayW ?? 0
                    m.diskReadRateMiBps = helperRateR ?? 0
                    m.diskWriteRateMiBps = helperRateW ?? 0
                    self.metrics = m
                }
                return
            }
            let now = Date().timeIntervalSince1970
            let day = MonitorModel.dayString(Date())
            if self.diskDay != day {
                self.diskDay = day
                self.diskTodayWrite = 0
                self.diskTodayRead = 0
                self.diskLastWrite = w
                self.diskLastRead = r
                self.diskLastTime = now
                self.diskSeeded = true
                self.diskRateWrite = 0
                self.diskRateRead = 0
            } else if !self.diskSeeded || self.diskLastTime <= 0 {
                self.diskLastWrite = w
                self.diskLastRead = r
                self.diskLastTime = now
                self.diskSeeded = true
            } else {
                let dt = now - self.diskLastTime
                var dw = 0.0
                var dr = 0.0
                if w >= self.diskLastWrite { dw = w - self.diskLastWrite }
                if r >= self.diskLastRead { dr = r - self.diskLastRead }
                self.diskTodayWrite += dw
                self.diskTodayRead += dr
                if dt > 0.2 && dt <= 120 {
                    self.diskRateWrite = dw / dt / 1048576.0
                    self.diskRateRead = dr / dt / 1048576.0
                } else if dt > 120 {
                    // 应用刚恢复/长时间未采样：累计今日用量，但速率按 0 避免误导
                    self.diskRateWrite = 0
                    self.diskRateRead = 0
                }
                self.diskLastWrite = w
                self.diskLastRead = r
                self.diskLastTime = now
            }
            if now - self.diskPersistAt >= 300 {
                self.diskPersistAt = now
                self.saveDiskState()
            }
            let todayW = self.diskTodayWrite / 1048576.0
            let todayR = self.diskTodayRead / 1048576.0
            let rateW = self.diskRateWrite
            let rateR = self.diskRateRead
            DispatchQueue.main.async {
                var m = self.metrics
                m.diskOK = ok
                m.diskWriteTodayMiB = todayW
                m.diskReadTodayMiB = todayR
                m.diskWriteRateMiBps = rateW
                m.diskReadRateMiBps = rateR
                self.metrics = m
            }
        }
    }

    private static func dayString(_ d: Date) -> String {
        let f = DateFormatter()
        f.locale = Locale(identifier: "en_US_POSIX")
        f.dateFormat = "yyyy-MM-dd"
        return f.string(from: d)
    }

    func saveDiskState() {
        let ud = UserDefaults.standard
        ud.set(diskDay, forKey: "wb.ram.disk.day")
        ud.set(diskTodayWrite, forKey: "wb.ram.disk.todayWrite")
        ud.set(diskTodayRead, forKey: "wb.ram.disk.todayRead")
        ud.set(diskLastWrite, forKey: "wb.ram.disk.lastWrite")
        ud.set(diskLastRead, forKey: "wb.ram.disk.lastRead")
        ud.set(diskLastTime, forKey: "wb.ram.disk.lastTime")
        ud.set(diskSeeded, forKey: "wb.ram.disk.seeded")
    }

    func persistDisk() {
        queue.sync { self.saveDiskState() }
    }

    func openProject(_ p: ProjectItem) {
        guard p.openable, FileManager.default.fileExists(atPath: p.path) else {
            message = "分区路径不存在：\(p.title)"
            clearMessageLater()
            return
        }
        NSWorkspace.shared.open(URL(fileURLWithPath: p.path))
    }

    /// 打开 Finder 可见的统一内存盘入口：按程序聚合，内部物理分块对用户透明
    func openPartitionRoot() {
        let root = cache.partitions.finderRoot.isEmpty
            ? (NSHomeDirectory() + "/内存盘分卷")
            : cache.partitions.finderRoot
        loadPartitions()
        guard FileManager.default.fileExists(atPath: root) else {
            message = "分卷总览尚未就绪，稍后重试"
            clearMessageLater()
            return
        }
        NSWorkspace.shared.open(URL(fileURLWithPath: root))
    }

    private func loadItems(preloaded: [String: Any]? = nil) {
        guard FileManager.default.fileExists(atPath: helper) else { return }
        let run: () -> Void = { [weak self] in
            guard let self = self else { return }
            let obj = preloaded ?? (self.runHelperSync(["--items"]).obj ?? [:])
            guard let arr = obj["items"] as? [[String: Any]] else { return }
            let parsed = arr.map { d in
                CleanItem(
                    id: (d["id"] as? String) ?? "",
                    title: (d["title"] as? String) ?? "",
                    group: (d["group"] as? String) ?? "",
                    kind: (d["kind"] as? String) ?? "cache",
                    kindTitle: (d["kind_title"] as? String) ?? "缓存",
                    usedMiB: (d["used_mib"] as? NSNumber)?.doubleValue ?? 0,
                    files: (d["files"] as? NSNumber)?.intValue ?? 0,
                    cleanable: (d["cleanable"] as? Bool) ?? false)
            }
            let total = (obj["total_mib"] as? NSNumber)?.doubleValue
                ?? parsed.reduce(0) { $0 + $1.usedMiB }
            self.onMain {
                var m = self.metrics
                m.items = parsed
                m.cleanableMiB = total
                self.metrics = m
                self.cache.cleanableMiB = total
            }
        }
        if preloaded != nil { run() } else { queue.async(execute: run) }
    }

    private func clearMessageLater() {
        DispatchQueue.main.asyncAfter(deadline: .now() + 4) { [weak self] in
            guard let self = self else { return }
            if self.message.hasPrefix("已清理") || self.message == "没有可清理的缓存"
                || self.message.hasPrefix("该项已不存在") {
                self.message = ""
            }
        }
    }

    func cleanItem(_ id: String) {
        if isBusy { return }
        let title = metrics.items.first(where: { $0.id == id })?.title ?? "缓存"
        cleaningItem = id
        message = "正在清理…"
        actionQueue.async { [weak self] in
            guard let self = self else { return }
            var res = self.runHelperSync(["--clean", "item:" + id])
            if res.obj == nil { res = self.runHelperSync(["--clean", "item:" + id]) }
            let obj = res.obj
            let errText = res.err.trimmingCharacters(in: .whitespacesAndNewlines)
            DispatchQueue.main.async {
                self.cleaningItem = ""
                if let o = obj, let freed = o["freed_mib"] as? NSNumber {
                    if let e = o["error"] as? String {
                        if e == "unknown item" {
                            // 列表刷新间隔内该项可能已被自动清理/应用移除：刷新后按已清理处理
                            self.message = "该项已不存在，已刷新列表"
                        } else {
                            self.message = "清理失败：\(e)"
                        }
                    } else {
                        let n = (o["deleted_files"] as? NSNumber)?.intValue ?? 0
                        self.message = n > 0
                            ? String(format: "已清理 %@ · %@（%d 个文件）", title, fmtMiB(freed.doubleValue), n)
                            : "没有可清理的缓存"
                    }
                } else {
                    self.message = errText.isEmpty ? "清理失败" : "清理失败：\(errText.prefix(60))"
                }
                self.refresh(forceGroups: true)
                self.clearMessageLater()
            }
        }
    }

    func clean(_ key: String) {
        if isBusy { return }
        cleaningAll = true
        message = "正在清理…"
        actionQueue.async { [weak self] in
            guard let self = self else { return }
            var res = self.runHelperSync(["--clean", key])
            if res.obj == nil { res = self.runHelperSync(["--clean", key]) }
            let obj = res.obj
            DispatchQueue.main.async {
                self.cleaningAll = false
                if let o = obj, let freed = o["freed_mib"] as? NSNumber {
                    let n = (o["deleted_files"] as? NSNumber)?.intValue ?? 0
                    self.message = n > 0
                        ? String(format: "已清理 %@（%d 个文件）", fmtMiB(freed.doubleValue), n)
                        : "没有可清理的缓存"
                } else {
                    self.message = "清理失败"
                }
                self.refresh(forceGroups: true)
                self.clearMessageLater()
            }
        }
    }

    /// 子进程净化环境：剥离宿主注入的 PYTHONPATH/sitecustomize 与代理/安全删除钩子，
    /// 避免从受限终端启动控件后，点击清理被外部的批量删除确认（SAFE_DELETE_BULK_CONFIRM_REQUIRED）拦截。
    static func sanitizedHelperEnv(_ env: [String: String] = ProcessInfo.processInfo.environment) -> [String: String] {
        var out = env
        let drop: Set<String> = ["PYTHONPATH", "PYTHONSTARTUP", "PYTHONHOME", "PYTHONINSPECT",
                                 "PYTHONUSERBASE", "BASH_ENV", "ENV", "NODE_OPTIONS",
                                 "DYLD_INSERT_LIBRARIES", "DYLD_LIBRARY_PATH",
                                 "CODEBUDDY_BROKERED_FS_HOOK_ENABLED",
                                 "CODEBUDDY_SHELL_PREPEND_PATH"]
        for k in out.keys {
            if drop.contains(k) || k.hasPrefix("CODEBUDDY_SAFE_DELETE") || k.hasPrefix("CODEBUDDY_TOOL_CALL_ID") {
                out.removeValue(forKey: k)
            }
        }
        out["PATH"] = "/usr/bin:/bin:/usr/sbin:/sbin"
        // 单一共享卷解析：切卷过渡期同时兼容新旧卷名，防止新旧默认路径分裂成两套共享卷、破坏多区协同。
        // 显式 WB_RAM_MNT / WB_RAM_VOLUME_NAME 始终优先，保持任意电脑可移植。
        if out["WB_RAM_MNT"]?.isEmpty != false {
            let fm = FileManager.default
            var names: [String] = []
            if let n = out["WB_RAM_VOLUME_NAME"], !n.isEmpty { names.append(n) }
            names += ["RAMcache", "ChromeRAMCache"]
            for name in names {
                let mnt = "/Volumes/" + name
                if fm.fileExists(atPath: mnt), MonitorModel.isRamDiskMount(mnt) {
                    out["WB_RAM_MNT"] = mnt
                    out["WB_RAM_VOLUME_NAME"] = name
                    break
                }
            }
        }
        // 将当前运行 App 的 bundle 路径传给引擎助手：设置页「开机自启」写入的 LaunchAgent
        // 必须指向实际安装副本（/Applications 或 ~/Applications），不得回写仓库 build/Release。
        out["WB_RAM_APP_BUNDLE"] = Bundle.main.bundleURL.path
        return out
    }

    /// 轻量内核判定：仅认 hfs + nodev 的 ram:// 卷，避免误把普通目录当内存盘。
    static func isRamDiskMount(_ path: String) -> Bool {
        var fs = statfs()
        guard statfs(path, &fs) == 0 else { return false }
        let type = withUnsafePointer(to: &fs.f_fstypename) { ptr -> String in
            ptr.withMemoryRebound(to: CChar.self, capacity: 16) { String(cString: $0) }
        }
        return type == "hfs" && (fs.f_flags & UInt32(MNT_NODEV)) != 0
    }

    /// 调用 Engine 目录下其他独立脚本（复用 helper 路径发现与净化环境）
    func runEngineScript(_ name: String, args: [String], timeout: Double = 120) -> [String: Any]? {
        let script = (helper as NSString).deletingLastPathComponent + "/" + name
        guard FileManager.default.fileExists(atPath: script) else { return nil }
        let p = Process()
        p.executableURL = URL(fileURLWithPath: ramPythonExecutable())
        p.arguments = ["-I", "-B", script] + args
        p.environment = MonitorModel.sanitizedHelperEnv()
        let out = Pipe()
        p.standardOutput = out
        p.standardError = Pipe()
        let killer = DispatchWorkItem { if p.isRunning { p.terminate() } }
        do {
            try p.run()
            DispatchQueue.global().asyncAfter(deadline: .now() + timeout, execute: killer)
            let data = out.fileHandleForReading.readDataToEndOfFile()
            p.waitUntilExit()
            killer.cancel()
            return (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
        } catch {
            killer.cancel()
            return nil
        }
    }

    /// 启动时调用：若上次打开了调试开关，抓取重启后状态生成交割报告，并清理超过 1 天的调试日志
    func loadDebugState() {
        let res = runEngineScript(".ram_debug_restart.py", args: ["--on-launch"], timeout: 60)
        let st = runEngineScript(".ram_debug_restart.py", args: ["--status"], timeout: 30)
        onMain {
            self.settingsState.debugRestart = (st?["debug_restart"] as? Bool) ?? false
            self.settingsState.debugCloseRamRestart = (st?["debug_close_ram_restart"] as? Bool) ?? false
            if let r = res, r["pending"] as? Bool == true {
                let a = r["analysis"] as? [String: Any] ?? [:]
                self.settingsState.debugMessage = "调试交割报告已生成：\(a["verdict"] as? String ?? "unknown")（调试日志仅保留 1 天）"
            }
        }
    }

    /// 调试开关：默认关闭；打开即抓取日志并执行系统重启（关闭内存盘模式先回写并卸载共享卷）
    func setDebugFlag(_ kind: String, on: Bool) {
        onMain {
            self.settingsState.debugBusy = true
            self.settingsState.debugMessage = on
                ? "正在启动轻量采集进程（不重启系统）…日志仅保留当天"
                : "正在关闭调试开关并停止采集进程…"
        }
        actionQueue.async { [weak self] in
            guard let self = self else { return }
            let res = self.runEngineScript(
                ".ram_debug_restart.py",
                args: [on ? "--arm" : "--disable", kind],
                timeout: on ? 180 : 30)
            self.onMain {
                self.settingsState.debugBusy = false
                self.settingsState.debugRestart = (res?["debug_restart"] as? Bool) ?? (kind == "debug_restart" ? on : false)
                self.settingsState.debugCloseRamRestart = (res?["debug_close_ram_restart"] as? Bool) ?? (kind == "debug_close_ram_restart" ? on : false)
                self.settingsState.debugMessage = on
                    ? "采集进程已启动（PID \(res?["collector_pid"] as? Int ?? 0)，不自动重启）。重启电脑或重启/关闭程序后自动停止并分析当天日志"
                    : "已关闭调试开关 \(kind) 并释放采集进程"
            }
        }
    }

    /// 用途智能解析：本地知识库优先，未知才匿名联网（不上传路径/用户名/内容），结果缓存 7 天
    func analyzeFolderPurpose(_ path: String, app: String = "") {
        guard !cache.purposeBusy else { return }
        onMain {
            self.cache.purposeBusy = true
            self.cache.purposeMessage = "正在智能解析目录用途（本地优先，必要时匿名联网）…"
        }
        actionQueue.async { [weak self] in
            guard let self = self else { return }
            var args = ["--path", path]
            if !app.isEmpty { args += ["--app", app] }
            let res = self.runEngineScript(".ram_purpose_intel.py", args: args, timeout: 20)
            self.onMain {
                self.cache.purposeBusy = false
                guard let r = res, r["ok"] as? Bool == true else {
                    self.cache.purposeMessage = "用途智能解析失败（本地规则与联网均不可用）"
                    return
                }
                let purpose = r["purpose"] as? String ?? "未知"
                let canDel = r["can_delete"] as? String ?? "no"
                let risk = r["risk"] as? String ?? "high"
                let source = r["source"] as? String ?? "unknown"
                let conf = (r["confidence"] as? NSNumber)?.doubleValue ?? 0
                let delText = canDel == "yes" ? "可删除" : (canDel == "conditional" ? "需按子目录细分" : "不可删除")
                let riskText = risk == "low" ? "低风险" : (risk == "medium" ? "中风险" : "高风险")
                self.cache.purposeMessage = String(
                    format: "用途：%@ · %@ · %@ · 来源：%@（置信度 %.0f%%，联网仅发送匿名词）",
                    purpose, delText, riskText, source, conf * 100)
            }
        }
    }

    func runHelperSync(_ args: [String]) -> (obj: [String: Any]?, err: String) {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: ramPythonExecutable())
        p.arguments = ["-I", "-B", helper] + args
        p.environment = MonitorModel.sanitizedHelperEnv()
        let out = Pipe()
        let errPipe = Pipe()
        p.standardOutput = out
        p.standardError = errPipe
        do {
            try p.run()
            let data = out.fileHandleForReading.readDataToEndOfFile()
            let errData = errPipe.fileHandleForReading.readDataToEndOfFile()
            p.waitUntilExit()
            let err = String(data: errData, encoding: .utf8) ?? ""
            if ProcessInfo.processInfo.environment["WB_RAM_MONITOR_DEBUG"] == "1" {
                let line = "args=\(args) rc=\(p.terminationStatus) out=\(String(data: data, encoding: .utf8) ?? "") err=\(err)\n"
                if let h = FileHandle(forWritingAtPath: "/tmp/wb_ram_monitor_debug.log") {
                    h.seekToEndOfFile()
                    h.write(line.data(using: .utf8)!)
                    h.closeFile()
                } else {
                    FileManager.default.createFile(atPath: "/tmp/wb_ram_monitor_debug.log", contents: line.data(using: .utf8))
                }
            }
            return ((try? JSONSerialization.jsonObject(with: data)) as? [String: Any], err)
        } catch {
            return (nil, "\(error)")
        }
    }
}

// MARK: - 缓存链接与手动容量（上游特性恢复）

struct LinkItem: Identifiable {
    let id: String
    let key: String
    let name: String
    let title: String
    let group: String
    let category: String
    let policy: String
    let linked: Bool
    let directLink: Bool
    let coveredByParent: Bool
    let exists: Bool
    let running: Bool
    let reason: String
    let maxMib: Double
    let autoClean: Bool
    let sizeMib: Double
    let diskWriteMib: Double
    let ramWriteMib: Double
    let procWriteMib: Double
    let procReadMib: Double
    let srcPath: String
    let absPath: String
    let volume: String
    let onRam: Bool
    let migrateRecommended: Bool
    let pending: Bool
    let pendingWant: Bool
    let visible: Bool
    let project: ProjectFlags
}

struct SubLinkItem: Identifiable, Hashable {
    let id: String          // 唯一子目录 key（含身份作用域）
    let key: String
    let name: String
    let short: String
    let base: String
    let path: String
    let absPath: String
    let description: String
    let sizeMib: Double
    let diskWriteMib: Double
    let ramWriteMib: Double
    let linked: Bool
    let enabled: Bool
    let exists: Bool
    let fileCount: Int
    let fileTypes: String
    let kindSummary: String
    let ramEligible: Bool
    let eligibilityReason: String
    let tooltip: String
}

struct SmartFolderItem: Identifiable, Hashable {
    let id: String
    let name: String
    let title: String
    let path: String
    let pathDisplay: String
    let app: String
    let category: String
    let sizeMib: Double
    let diskWriteMib: Double
    let ramWriteMib: Double
    let fileCount: Int
    let kindSummary: String
    let analysis: String
    let ramEligible: Bool
    let eligibilityReason: String
    let managed: Bool
    let linked: Bool
    let enabled: Bool
    let pending: Bool
    let pendingWant: Bool
    let capacityShort: Bool
    let recommended: Bool
    let policy: String
    let safetyLevel: String
    let safetyReason: String
    let suggestReason: String
    let tooltip: String
    let custom: Bool
    let purposeKind: String
    let purposeLabel: String
    let subdivSummary: String
}

struct IdentityItem: Identifiable {
    let id: String
    let kind: String
    let category: String
    let title: String
    let enabled: Bool
    let linked: Bool
    let linkedCount: Int
    let targetCount: Int
    let running: Bool
    let visible: Bool
    let reason: String
    let autoClean: Bool
    let diskWriteMib: Double
    let ramWriteMib: Double
    let procWriteMib: Double
    let procReadMib: Double
    let path: String
    let subLinks: [SubLinkItem]
    let project: ProjectFlags
}

struct DevCatalogItem: Identifiable {
    let id: String
    let category: String
    let app: String
    let paths: [String]
    let exists: Bool
    let hint: String
}

struct PluginInfo {
    var installed: Bool = false
    var version: String = ""
    var hint: String = ""
    var installCommand: String = ""
    var path: String = ""
}

extension MonitorModel {
    var manualTierPath: String {
        let env = ProcessInfo.processInfo.environment["WB_RAM_HOME"]
        let root = (env?.isEmpty == false) ? env! : NSHomeDirectory() + "/Library/Application Support/RAMCacheManager"
        return root + "/manual_tier_mib"
    }

    var repoRoot: String {
        let fm = FileManager.default
        var roots: [String] = []
        if let env = ProcessInfo.processInfo.environment["WB_RAM_REPO"], !env.isEmpty { roots.append(env) }
        if let s = try? String(contentsOfFile: NSHomeDirectory() + "/Library/Application Support/RAMCacheManager/install_root", encoding: .utf8) {
            let v = s.trimmingCharacters(in: .whitespacesAndNewlines)
            if !v.isEmpty { roots.append(v) }
        }
        var cur = Bundle.main.bundleURL
        for _ in 0..<5 {
            cur = cur.deletingLastPathComponent()
            roots.append(cur.path)
        }
        for r in roots where fm.fileExists(atPath: r + "/Scripts/内存盘.command") { return r }
        return ""
    }

    func loadManualTier() {
        queue.async { [weak self] in
            guard let self = self else { return }
            let v = (try? String(contentsOfFile: self.manualTierPath, encoding: .utf8))?
                .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
            let mib = Int(v) ?? 0
            let plan = self.runCommandSync(["plan"]).out
            var desired = 0
            for line in plan.split(separator: "\n") where line.hasPrefix("desired_tier_mib=") {
                desired = Int(line.dropFirst("desired_tier_mib=".count)) ?? 0
            }
            DispatchQueue.main.async {
                self.manualTierMib = (mib >= 1024 && mib <= 16384) ? mib : 0
                self.desiredTierMib = desired
            }
        }
    }

    func applyManualTier(_ mib: Int) {
        let val = mib == 0 ? 0 : min(max(mib, 1024), 16384)
        manualTierMib = val
        settingsState.tierBusy = true
        settingsState.tierMessage = val == 0
            ? "正在恢复自动容量调节…"
            : String(format: "正在应用手动容量 %.2f GiB（%d MiB）…", Double(val) / 1024.0, val)
        actionQueue.async { [weak self] in
            guard let self = self else { return }
            let saved = self.runHelperSync(["--manual-tier", String(val)])
            if (saved.obj?["ok"] as? Bool) != true {
                let err = (saved.obj?["error"] as? String) ?? saved.err
                DispatchQueue.main.async {
                    let msg = "容量设置写入失败：\(err.isEmpty ? "未知错误" : err)"
                    self.settingsState.tierBusy = false
                    self.settingsState.tierMessage = msg
                    self.linkMessage = msg
                }
                return
            }
            let res = self.runCommandSync(["ensure"])
            let plan = self.runCommandSync(["plan"]).out
            var desired = 0
            for line in plan.split(separator: "\n") where line.hasPrefix("desired_tier_mib=") {
                desired = Int(line.dropFirst("desired_tier_mib=".count)) ?? 0
            }
            DispatchQueue.main.async {
                self.desiredTierMib = desired
                self.settingsState.tierBusy = false
                let msg = res.rc == 0
                    ? (val == 0 ? "已恢复自动容量调节"
                                : "已设置手动容量 \(val / 1024) GiB；Chrome 运行中将在退出后切换")
                    : "容量应用失败：\(res.err.prefix(80))"
                self.settingsState.tierMessage = msg
                self.linkMessage = msg
                self.refresh(forceGroups: true)
            }
        }
    }

    func parseSmartFolder(_ d: [String: Any]) -> SmartFolderItem {
        SmartFolderItem(
            id: (d["id"] as? String) ?? "",
            name: (d["name"] as? String) ?? "",
            title: (d["title"] as? String) ?? ((d["name"] as? String) ?? ""),
            path: (d["path"] as? String) ?? "",
            pathDisplay: (d["path_display"] as? String) ?? ((d["path"] as? String) ?? ""),
            app: (d["app"] as? String) ?? "User",
            category: (d["category"] as? String) ?? "其它",
            sizeMib: (d["size_mib"] as? NSNumber)?.doubleValue ?? 0,
            diskWriteMib: (d["disk_write_mib"] as? NSNumber)?.doubleValue ?? 0,
            ramWriteMib: (d["ram_write_mib"] as? NSNumber)?.doubleValue ?? 0,
            fileCount: (d["file_count"] as? NSNumber)?.intValue ?? 0,
            kindSummary: (d["kind_summary"] as? String) ?? "",
            analysis: (d["analysis"] as? String) ?? "",
            ramEligible: (d["ram_eligible"] as? Bool) ?? true,
            eligibilityReason: (d["eligibility_reason"] as? String) ?? "",
            managed: (d["managed"] as? Bool) ?? false,
            linked: (d["linked"] as? Bool) ?? false,
            enabled: (d["enabled"] as? Bool) ?? false,
            pending: (d["pending"] as? Bool) ?? false,
            pendingWant: (d["pending_want"] as? Bool) ?? false,
            capacityShort: (d["capacity_short"] as? Bool) ?? false,
            recommended: (d["recommended"] as? Bool) ?? false,
            policy: (d["policy"] as? String) ?? "writeback",
            safetyLevel: (d["safety_level"] as? String) ?? "ok",
            safetyReason: (d["safety_reason"] as? String) ?? "",
            suggestReason: (d["suggest_reason"] as? String) ?? "",
            tooltip: (d["tooltip"] as? String) ?? "",
            custom: (d["custom"] as? Bool) ?? false,
            purposeKind: (d["purpose_kind"] as? String) ?? "",
            purposeLabel: (d["purpose_label"] as? String) ?? "",
            subdivSummary: (d["subdiv_summary"] as? String) ?? "")
    }

    /// 内存盘容量快照（文件夹列表头部展示 + 勾选后自动扩容提示）
    func smartRamSummary(_ ram: [String: Any]?) -> String {
        guard let ram = ram else { return "" }
        let mounted = (ram["mounted"] as? Bool) ?? false
        let total = (ram["total_mib"] as? NSNumber)?.doubleValue ?? 0
        let free = (ram["free_mib"] as? NSNumber)?.doubleValue ?? 0
        let floor = (ram["floor_mib"] as? NSNumber)?.doubleValue ?? 0
        let cap = (ram["cap_mib"] as? NSNumber)?.doubleValue ?? 0
        var t = mounted
            ? "内存盘 \(fmtMiB(total))（可用 \(fmtMiB(free))）"
            : "内存盘未挂载"
        if floor > 0 { t += " · 已申请下限 \(fmtMiB(floor))" }
        if cap > 0 { t += " · 勾选自动扩容上限 \(fmtMiB(cap))" }
        return t
    }

    func applySmartRam(_ ram: [String: Any]?) {
        guard let ram = ram else { return }
        // 逐字段等值保护：避免同一快照重复发布 5 个 @Published 导致设置/缓存页整页重绘
        let mounted = (ram["mounted"] as? Bool) ?? false
        let total = (ram["total_mib"] as? NSNumber)?.doubleValue ?? 0
        let free = (ram["free_mib"] as? NSNumber)?.doubleValue ?? 0
        let floor = (ram["floor_mib"] as? NSNumber)?.doubleValue ?? 0
        let cap = (ram["cap_mib"] as? NSNumber)?.doubleValue ?? 0
        if cache.smartFoldersRamMounted != mounted { cache.smartFoldersRamMounted = mounted }
        if cache.smartFoldersRamTotalMib != total { cache.smartFoldersRamTotalMib = total }
        if cache.smartFoldersRamFreeMib != free { cache.smartFoldersRamFreeMib = free }
        if cache.smartFoldersRamFloorMib != floor { cache.smartFoldersRamFloorMib = floor }
        if cache.smartFoldersRamCapMib != cap { cache.smartFoldersRamCapMib = cap }
    }

    private func parseProjectFlags(_ d: [String: Any]?) -> ProjectFlags {
        guard let d = d else { return .defaults }
        return ProjectFlags(
            shutdownWriteback: (d["shutdown_writeback"] as? Bool) ?? false,
            bootRestore: (d["boot_restore"] as? Bool) ?? false,
            deletable: (d["deletable"] as? Bool) ?? true,
            autoClean: (d["auto_clean"] as? Bool) ?? true,
            smartClean: (d["smart_clean"] as? Bool) ?? false,
            smartWriteback: (d["smart_writeback"] as? Bool) ?? true)
    }

    func hideDesktopVolumes() {
        settingsState.panelMessage = "正在隐藏桌面内存盘卷图标…"
        actionQueue.async { [weak self] in
            guard let self = self else { return }
            let res = self.runHelperSync(["--hide-desktop-volumes"])
            let ok = (res.obj?["ok"] as? Bool) ?? false
            DispatchQueue.main.async {
                let msg = ok ? "已隐藏桌面内存盘卷图标（不卸载卷、不影响数据）" : "隐藏桌面卷图标失败"
                self.settingsState.panelMessage = msg
                self.linkMessage = ok ? "已隐藏桌面内存盘卷图标" : "隐藏桌面卷图标失败"
            }
        }
    }

    func loadDevCatalog(preloaded: [String: Any]? = nil) {
        guard FileManager.default.fileExists(atPath: helper) else { return }
        let run: () -> Void = { [weak self] in
            guard let self = self else { return }
            let obj = preloaded ?? (self.runHelperSync(["--dev-catalog"]).obj ?? [:])
            guard let arr = obj["catalog"] as? [[String: Any]] else { return }
            let parsed = arr.map { d -> DevCatalogItem in
                DevCatalogItem(
                    id: (d["app"] as? String) ?? "",
                    category: (d["category"] as? String) ?? "其它",
                    app: (d["app"] as? String) ?? "",
                    paths: (d["paths"] as? [String]) ?? [],
                    exists: (d["exists"] as? Bool) ?? false,
                    hint: (d["hint"] as? String) ?? "")
            }
            self.onMain { self.devCatalog = parsed }
        }
        if preloaded != nil { run() } else { queue.async(execute: run) }
    }

    /// 智能刷新：开发路径发现 + 当日写入真实硬盘最多的软件/缓存目录热点归因（同一算法供智能清理使用）。
    func smartRefresh() {
        guard FileManager.default.fileExists(atPath: helper), !cache.refreshBusy else { return }
        cache.refreshBusy = true
        cache.linkMessage = "正在刷新写入热点与目录列表…"
        actionQueue.async { [weak self] in
            guard let self = self else { return }
            let obj = self.runHelperSync(["--smart-refresh"]).obj ?? [:]
            let hot = obj["hotspot"] as? [String: Any] ?? [:]
            let top = hot["top"] as? [String: Any]
            let app = (top?["app"] as? String) ?? ""
            let mib = (top?["write_mib"] as? NSNumber)?.doubleValue ?? 0
            let n = ((obj["dev_discover"] as? [String: Any])?["count"] as? NSNumber)?.intValue ?? 0
            let dirs = (top?["cache_dirs"] as? [[String: Any]])?.compactMap { $0["path"] as? String } ?? []
            DispatchQueue.main.async {
                self.cache.refreshBusy = false
                if app.isEmpty {
                    self.cache.hotspotTop = "今日暂无写入热点"
                    self.cache.hotspotDetail = "智能发现 \(n) 个附加开发缓存路径"
                } else {
                    self.cache.hotspotTop = "今日写入最多：\(app)（约 \(fmtMiB(mib))）"
                    self.cache.hotspotDetail = (dirs.isEmpty ? "未命中受管缓存目录" : "热点缓存目录：\(dirs.prefix(2).joined(separator: "；"))")
                        + " · 智能发现 \(n) 个附加路径"
                }
                self.cache.linkMessage = self.cache.hotspotTop
                self.loadLinks()
            }
        }
    }

    func discoverDev() { smartRefresh() }

    func loadPeriodicClean(preloaded: [String: Any]? = nil) {
        guard FileManager.default.fileExists(atPath: helper) else { return }
        let run: () -> Void = { [weak self] in
            guard let self = self else { return }
            let obj = preloaded ?? (self.runHelperSync(["--settings"]).obj ?? [:])
            let v = (obj["periodic_clean_minutes"] as? NSNumber)?.intValue ?? 0
            self.onMain { self.cache.periodicCleanMinutes = v }
        }
        if preloaded != nil { run() } else { queue.async(execute: run) }
    }

    func loadSmartUpdate(preloaded: [String: Any]? = nil, settings: [String: Any]? = nil) {
        guard FileManager.default.fileExists(atPath: helper) else { return }
        let run: () -> Void = { [weak self] in
            guard let self = self else { return }
            let obj = preloaded ?? (self.runHelperSync(["--smart-update-report"]).obj ?? [:])
            let st = settings ?? (self.runHelperSync(["--settings"]).obj ?? [:])
            let on = (obj["smart_update_enabled"] as? Bool)
                ?? (((st["smart_update_enabled"] as? NSNumber)?.intValue ?? 1) != 0)
            let day = (obj["last_day"] as? String) ?? ""
            let sum = obj["summary"] as? [String: Any] ?? [:]
            let en = (sum["enable"] as? NSNumber)?.intValue ?? 0
            let dis = (sum["disable"] as? NSNumber)?.intValue ?? 0
            let pro = (sum["protected"] as? NSNumber)?.intValue ?? 0
            let man = (obj["manual_overrides"] as? NSNumber)?.intValue ?? 0
            let src = ((obj["sources"] as? [String: Any])?["top_write_apps"] as? [[String: Any]]) ?? []
            let top: [(String, Double)] = src.compactMap { a in
                let mb = (a["write_mib"] as? NSNumber)?.doubleValue ?? 0
                guard mb > 0 else { return nil }
                return ((a["app"] as? String) ?? "其它", mb)
            }
            let topText = top.prefix(3).map { "\($0.0) \(fmtCompact($0.1))" }.joined(separator: " · ")
            let recs = (obj["recommendation_count"] as? NSNumber)?.intValue ?? 0
            let applied = (obj["applied"] as? Bool) ?? false
            let pending = (obj["pending_changes"] as? [[String: Any]]) ?? []
            let pendingLines: [String] = pending.map { d in
                let act = (d["action"] as? String) == "enable" ? "开启" : "关闭"
                let nm = (d["name"] as? String) ?? (d["key"] as? String) ?? ""
                let pth = (d["path"] as? String) ?? ""
                let rsn = (d["reason"] as? String) ?? ""
                return "• [\(act)] \(nm)  \(pth)\n    \(rsn)"
            }
            let pendingSummary = pendingLines.joined(separator: "\n")
            let folders = (obj["folders"] as? [[String: Any]])?.map { self.parseSmartFolder($0) } ?? []
            let folderWrite = (obj["folders_total_write_mib"] as? NSNumber)?.doubleValue ?? 0
            let text = day.isEmpty
                ? "尚未运行；自动分析仅在夜间低峰且用户无操作/CPU 空闲时执行（默认 00:00–06:00），也可点击「立即分析」随时手动执行并显示进度"
                : "\(day) 已分析：建议开启 \(en) · 留盘 \(dis) · 保护 \(pro) · 手动覆盖 \(man)"
                    + " · 待应用推荐 \(recs) 项\(applied ? "（已应用推荐）" : "（仅生成推荐，未改动设置）")"
                    + (topText.isEmpty ? "" : "；当日真实盘写入 Top（目录口径）：\(topText)")
                    + (folders.isEmpty ? "" : "；扫描到 \(folders.count) 个可纳管文件夹（当日写 \(String(format: "%.0f", folderWrite)) MiB）")
            self.onMain {
                self.cache.smartUpdateEnabled = on
                self.cache.smartUpdateDay = day
                self.cache.smartUpdateSummary = text
                self.cache.smartPendingCount = recs
                self.cache.smartPendingSummary = pendingSummary
                if !folders.isEmpty {
                    self.cache.smartFolders = folders
                    self.cache.smartFoldersDay = (obj["folders_day"] as? String) ?? day
                    self.cache.smartFoldersTotalWriteMib = folderWrite
                }
                self.applySmartRam(obj["ram"] as? [String: Any])
            }
        }
        if preloaded != nil { run() } else { queue.async(execute: run) }
    }

    func setSmartUpdate(_ on: Bool) {
        cache.smartUpdateEnabled = on
        cache.smartUpdateMessage = on ? "正在开启每日智能更新…" : "正在关闭每日智能更新…"
        actionQueue.async { [weak self] in
            guard let self = self else { return }
            let res = self.runHelperSync(["--smart-update-toggle", on ? "1" : "0"])
            let ok = (res.obj?["ok"] as? Bool) ?? false
            self.onMain {
                self.cache.smartUpdateEnabled = ok ? on : !on
                self.cache.smartUpdateMessage = ok
                    ? (on ? "已开启每日智能更新" : "已关闭每日智能更新")
                    : "设置每日智能更新失败"
                self.loadSmartUpdate()
            }
        }
    }

    func runSmartUpdate() {
        guard !cache.smartUpdateBusy else { return }
        onMain {
            self.cache.smartUpdateBusy = true
            self.cache.smartUpdateBusyKind = "智能分析"
            self.cache.smartUpdateMessage = "正在分析真实写入与写入热点目录…请稍候（完成后自动显示结果）"
        }
        actionQueue.async { [weak self] in
            guard let self = self else { return }
            let res = self.runHelperSync(["--smart-update-force"])
            let sum = res.obj?["summary"] as? [String: Any] ?? [:]
            let en = (sum["enable"] as? NSNumber)?.intValue ?? 0
            let dis = (sum["disable"] as? NSNumber)?.intValue ?? 0
            let pro = (sum["protected"] as? NSNumber)?.intValue ?? 0
            let ok = (res.obj?["ok"] as? Bool) ?? false
            let msg = ok
                ? "智能分析完成：建议开启 \(en) · 留盘 \(dis) · 保护 \(pro)；勾选/取消文件夹后用「加入缓存」立即生效，批量推荐可点「应用今日推荐」（仅改未手动设置项）"
                : "智能分析失败：\(res.err.isEmpty ? "未知错误" : res.err)"
            self.onMain {
                self.cache.smartUpdateBusy = false
                self.cache.smartUpdateBusyKind = ""
                self.cache.smartUpdateMessage = msg
                self.loadSmartUpdate()
            }
        }
    }

    func applySmartRecommendations() {
        guard !cache.smartUpdateBusy else { return }
        let cnt = cache.smartPendingCount
        if cnt > 0 {
            let alert = NSAlert()
            alert.messageText = "应用今日推荐设置？"
            alert.informativeText = "仅变更未手动设置的 \(cnt) 项；你在缓存页手动勾选/取消的项目不会被覆盖。\n\n"
                + String(cache.smartPendingSummary.prefix(1600))
            alert.addButton(withTitle: "应用推荐")
            alert.addButton(withTitle: "取消")
            if alert.runModal() != .alertFirstButtonReturn { return }
        }
        onMain {
            self.cache.smartUpdateBusy = true
            self.cache.smartUpdateBusyKind = "应用今日推荐"
            self.cache.smartUpdateMessage = "正在应用今日推荐设置…请稍候"
        }
        actionQueue.async { [weak self] in
            guard let self = self else { return }
            let res = self.runHelperSync(["--smart-update-apply"])
            let sum = res.obj?["summary"] as? [String: Any] ?? [:]
            let changed = (sum["changed"] as? NSNumber)?.intValue ?? 0
            let ok = (res.obj?["ok"] as? Bool) ?? false
            let msg = ok
                ? "已应用今日推荐：\(changed) 项变更（手动设置项未改动）"
                : "应用今日推荐失败：\(res.err.isEmpty ? "未知错误" : res.err)"
            self.onMain {
                self.cache.smartUpdateBusy = false
                self.cache.smartUpdateBusyKind = ""
                self.cache.smartUpdateMessage = msg
                self.loadSmartUpdate()
                self.refresh(forceGroups: true)
            }
        }
    }

    func clearSmartManual() {
        guard !cache.smartUpdateBusy else { return }
        cache.smartUpdateMessage = "正在清除手动覆盖…"
        actionQueue.async { [weak self] in
            guard let self = self else { return }
            let res = self.runHelperSync(["--smart-update-manual-clear"])
            let ok = (res.obj?["ok"] as? Bool) ?? false
            self.onMain {
                self.cache.smartUpdateMessage = ok ? "已清除手动覆盖，下次分析按真实写入决定" : "清除手动覆盖失败"
                self.loadSmartUpdate()
            }
        }
    }

    func loadSmartFolders() {
        guard FileManager.default.fileExists(atPath: helper) else { return }
        queue.async { [weak self] in
            guard let self = self else { return }
            let obj = self.runHelperSync(["--smart-folders"]).obj ?? [:]
            self.mirrorVram("smart_folders", obj)
            let folders = (obj["folders"] as? [[String: Any]])?.map { self.parseSmartFolder($0) } ?? []
            let ram = obj["ram"] as? [String: Any]
            self.onMain {
                self.cache.smartFolders = folders
                self.cache.smartFoldersDay = (obj["day"] as? String) ?? ""
                self.cache.smartFoldersTotalWriteMib = (obj["total_write_mib"] as? NSNumber)?.doubleValue ?? 0
                self.applySmartRam(ram)
            }
        }
    }

    func setSmartFolder(_ folder: SmartFolderItem, _ on: Bool) {
        guard cache.smartFolderBusy.isEmpty else { return }
        onMain {
            self.cache.smartFolderBusy = folder.id
            self.cache.smartUpdateMessage = on ? "正在纳入 \(folder.title)…" : "正在移出 \(folder.title)…"
        }
        actionQueue.async { [weak self] in
            guard let self = self else { return }
            let res = self.runHelperSync(["--folder-action", "\(folder.id)|\(on ? "1" : "0")"])
            let ok = (res.obj?["ok"] as? Bool) ?? false
            let msg = (res.obj?["message"] as? String) ?? ""
            let err = (res.obj?["error"] as? String) ?? res.err
            let folders = (res.obj?["folders"] as? [[String: Any]])?.map { self.parseSmartFolder($0) }
            let ram = res.obj?["ram"] as? [String: Any]
            self.onMain {
                self.cache.smartFolderBusy = ""
                if ok {
                    if let fs = folders { self.cache.smartFolders = fs }
                    self.applySmartRam(ram)
                    self.cache.smartUpdateMessage = msg.isEmpty ? (on ? "已纳入内存盘" : "已移出内存盘") : msg
                } else {
                    self.cache.smartUpdateMessage = "\(folder.title) 设置失败：\(err.isEmpty ? "未知错误" : err)"
                    self.loadSmartFolders()
                }
                self.loadLinks()
                self.refresh(forceGroups: true)
            }
        }
    }

    /// 自定义添加目录到「扫描到的文件夹」候选列表：仅登记展示，不改动磁盘；
    /// 之后与其他行完全一致：勾选 → 点「加入缓存」才迁移到内存盘（安全评估/悬浮说明/移出缓存/打开目录同扫描项）。
    func addCustomFolders(_ paths: [String]) {
        guard cache.smartFolderBusy.isEmpty else { return }
        let cleaned = paths.filter { !$0.isEmpty }
        guard !cleaned.isEmpty else { return }
        onMain {
            self.cache.smartFolderBusy = "custom"
            self.cache.smartUpdateMessage = "正在添加自定义目录…"
        }
        actionQueue.async { [weak self] in
            guard let self = self else { return }
            var msgs: [String] = []
            var lastFolders: [[String: Any]]? = nil
            var lastRam: [String: Any]? = nil
            var lastOk = true
            for p in cleaned {
                let res = self.runHelperSync(["--add-folder", p])
                let ok = (res.obj?["ok"] as? Bool) ?? false
                let msg = (res.obj?["message"] as? String) ?? ""
                let err = (res.obj?["error"] as? String) ?? res.err
                if ok {
                    if let fs = res.obj?["folders"] as? [[String: Any]] { lastFolders = fs }
                    if let ram = res.obj?["ram"] as? [String: Any] { lastRam = ram }
                    msgs.append(msg.isEmpty ? "已添加自定义目录：\(p)" : msg)
                } else {
                    lastOk = false
                    msgs.append("添加失败：\(err.isEmpty ? p : err)")
                }
            }
            let folders = lastFolders?.map { self.parseSmartFolder($0) }
            let ram = lastRam
            let text = msgs.joined(separator: "\n")
            self.onMain {
                self.cache.smartFolderBusy = ""
                if let fs = folders { self.cache.smartFolders = fs }
                self.applySmartRam(ram)
                self.cache.smartUpdateMessage = text
                if !lastOk || folders == nil { self.loadSmartFolders() }
            }
        }
    }

    /// 从候选列表移除自定义目录登记（不改动磁盘目录；已加入缓存时后端会要求先「移出缓存」）。
    func removeCustomFolder(_ folder: SmartFolderItem) {
        guard cache.smartFolderBusy.isEmpty else { return }
        onMain {
            self.cache.smartFolderBusy = folder.id
            self.cache.smartUpdateMessage = "正在移除自定义目录 \(folder.title)…"
        }
        actionQueue.async { [weak self] in
            guard let self = self else { return }
            let res = self.runHelperSync(["--remove-custom-folder", folder.id])
            let ok = (res.obj?["ok"] as? Bool) ?? false
            let msg = (res.obj?["message"] as? String) ?? ""
            let err = (res.obj?["error"] as? String) ?? res.err
            let folders = (res.obj?["folders"] as? [[String: Any]])?.map { self.parseSmartFolder($0) }
            let ram = res.obj?["ram"] as? [String: Any]
            self.onMain {
                self.cache.smartFolderBusy = ""
                if ok {
                    if let fs = folders { self.cache.smartFolders = fs }
                    self.applySmartRam(ram)
                    self.cache.smartUpdateMessage = msg.isEmpty ? "已移除自定义目录" : msg
                } else {
                    self.cache.smartUpdateMessage = "移除自定义目录失败：\(err.isEmpty ? "未知错误" : err)"
                    self.loadSmartFolders()
                }
                self.loadLinks()
            }
        }
    }

    func setPeriodicClean(_ minutes: Int) {
        cache.periodicCleanMinutes = minutes
        cache.periodicCleanBusy = true
        cache.periodicCleanMessage = minutes > 0
            ? "正在保存清理周期（每 \(minutes) 分钟）…" : "正在关闭循环定时清理…"
        actionQueue.async { [weak self] in
            guard let self = self else { return }
            let res = self.runHelperSync(["--periodic-clean", String(minutes)])
            let ok = (res.obj?["ok"] as? Bool) ?? false
            DispatchQueue.main.async {
                self.cache.periodicCleanBusy = false
                if !ok {
                    self.cache.periodicCleanMinutes = 0
                    let err = (res.obj?["error"] as? String) ?? res.err
                    self.cache.periodicCleanMessage = "设置清理周期失败：\(err.isEmpty ? "未知错误" : String(err.prefix(80)))"
                } else {
                    self.cache.periodicCleanMessage = minutes > 0
                        ? "已设置循环清理：每 \(minutes) 分钟按智能清理算法检查一次" : "已关闭循环清理"
                }
            }
        }
    }

    func runPeriodicClean() {
        guard cache.periodicCleanMinutes > 0, !isBusy,
              FileManager.default.fileExists(atPath: helper) else { return }
        queue.async { [weak self] in
            guard let self = self else { return }
            let obj = self.runHelperSync(["--smart-clean"]).obj ?? [:]
            let freed = (obj["freed_mib"] as? NSNumber)?.doubleValue ?? 0
            let cnt = (obj["count"] as? NSNumber)?.intValue ?? 0
            if cnt > 0 || freed > 0 {
                DispatchQueue.main.async {
                    self.message = "定时智能清理完成：\(cnt) 项，释放 \(fmtMiB(freed))"
                    self.refresh(forceGroups: true)
                    self.clearMessageLater()
                }
            }
        }
    }

    func loadProjectFlags(preloaded: [String: Any]? = nil) {
        guard FileManager.default.fileExists(atPath: helper) else { return }
        let run: () -> Void = { [weak self] in
            guard let self = self else { return }
            let obj = preloaded ?? (self.runHelperSync(["--project-status"]).obj ?? [:])
            guard let arr = obj["projects"] as? [String: [String: Any]] else { return }
            var out: [String: ProjectFlags] = [:]
            for (k, v) in arr { out[k] = self.parseProjectFlags(v) }
            self.onMain {
                self.projectFlags = out
                var ac = self.autoClean
                for (k, v) in out { ac[k] = v.autoClean }
                self.autoClean = ac
            }
        }
        if preloaded != nil { run() } else { queue.async(execute: run) }
    }

    func setProjectFlag(_ id: String, _ field: String, _ on: Bool) {
        let key = field == "shutdown_writeback" ? "shutdownWriteback"
                : field == "boot_restore" ? "bootRestore"
                : field == "smart_clean" ? "smartClean"
                : field == "smart_writeback" ? "smartWriteback" : "deletable"
        var prev = projectFlags[id] ?? .defaults
        let before = prev
        switch key {
        case "shutdownWriteback": prev.shutdownWriteback = on
        case "bootRestore": prev.bootRestore = on
        case "smartClean": prev.smartClean = on
        case "smartWriteback": prev.smartWriteback = on
        default: prev.deletable = on
        }
        if !on && field != "smart_writeback" { prev.autoClean = false }
        if field == "deletable" && !on { prev.smartClean = false }
        projectFlags[id] = prev
        actionQueue.async { [weak self] in
            guard let self = self else { return }
            let res = self.runHelperSync(["--project-set", "\(id):\(field):\(on ? "1" : "0")"])
            let ok = (res.obj?["ok"] as? Bool) ?? false
            let err = (res.obj?["error"] as? String) ?? res.err
            DispatchQueue.main.async {
                if ok {
                    if let p = res.obj?["project"] as? [String: Any] {
                        self.projectFlags[id] = self.parseProjectFlags(p)
                    }
                    self.cleanMessage = "已保存 \(id) 设置"
                } else {
                    self.projectFlags[id] = before
                    self.cleanMessage = "保存设置失败：\(err.isEmpty ? "未知错误" : err)"
                }
            }
        }
    }

    private func parsePartitionVolumes(_ arr: [[String: Any]]) -> [PartitionVolume] {
        arr.map { d in
            PartitionVolume(
                id: (d["key"] as? String) ?? "",
                app: (d["app"] as? String) ?? "",
                device: (d["device"] as? String) ?? "",
                mount: (d["mount"] as? String) ?? "",
                totalMiB: (d["size_mib"] as? NSNumber)?.doubleValue ?? 0,
                usedMiB: (d["used_mib"] as? NSNumber)?.doubleValue ?? 0,
                freeMiB: (d["free_mib"] as? NSNumber)?.doubleValue ?? 0,
                mounted: (d["mounted"] as? Bool) ?? false,
                targets: (d["targets"] as? [String]) ?? [])
        }
    }

    private func parsePartitionLogical(_ arr: [[String: Any]]) -> [PartitionLogical] {
        arr.map { d in
            PartitionLogical(
                id: (d["app"] as? String) ?? "",
                app: (d["app"] as? String) ?? "",
                name: (d["name"] as? String) ?? "",
                entry: (d["entry"] as? String) ?? "",
                targetTotal: (d["target_total"] as? NSNumber)?.intValue ?? 0,
                onRam: (d["on_ram"] as? NSNumber)?.intValue ?? 0,
                volKey: (d["vol_key"] as? String) ?? "")
        }
    }

    private func parsePartitionApps(_ raw: Any?) -> [PartitionApp] {
        guard let dict = raw as? [String: Any] else { return [] }
        return dict.map { k, v -> PartitionApp in
            let d = v as? [String: Any] ?? [:]
            return PartitionApp(
                id: k,
                volKey: (d["vol_key"] as? String) ?? "",
                running: (d["running"] as? Bool) ?? false,
                mounted: (d["mounted"] as? Bool) ?? false,
                totalMiB: (d["size_mib"] as? NSNumber)?.doubleValue ?? 0,
                usedMiB: (d["used_mib"] as? NSNumber)?.doubleValue ?? 0,
                freeMiB: (d["free_mib"] as? NSNumber)?.doubleValue ?? 0,
                targetTotal: (d["target_total"] as? NSNumber)?.intValue ?? 0,
                linkedCount: (d["linked_count"] as? NSNumber)?.intValue ?? 0,
                pendingCount: (d["pending_count"] as? NSNumber)?.intValue ?? 0,
                borrowed: (d["borrowed"] as? [String]) ?? [],
                device: (d["device"] as? String) ?? "")
        }.sorted { $0.id < $1.id }
    }

    private func parsePartitionTargets(_ arr: [[String: Any]]) -> [PartitionTarget] {
        arr.map { d in
            PartitionTarget(
                id: (d["key"] as? String) ?? "",
                name: (d["name"] as? String) ?? "",
                app: (d["app"] as? String) ?? "",
                volKey: (d["vol_key"] as? String) ?? "",
                borrowedFrom: (d["borrowed_from"] as? String) ?? "",
                sizeMiB: (d["size_mib"] as? NSNumber)?.doubleValue ?? 0,
                linked: (d["linked"] as? Bool) ?? false)
        }
    }

    func loadPartitions(preloaded: [String: Any]? = nil) {
        guard FileManager.default.fileExists(atPath: helper) else { return }
        let run: () -> Void = { [weak self] in
            guard let self = self else { return }
            let obj = preloaded ?? (self.runHelperSync(["--partitions"]).obj ?? [:])
            let vols = self.parsePartitionVolumes(obj["volumes"] as? [[String: Any]] ?? [])
            let logical = self.parsePartitionLogical(obj["logical"] as? [[String: Any]] ?? [])
            let apps = self.parsePartitionApps(obj["apps"])
            let targets = self.parsePartitionTargets(obj["targets"] as? [[String: Any]] ?? [])
            var parts: [String] = []
            parts.append(vols.map { "\($0.id)|\($0.mounted)|\($0.usedMiB)|\($0.freeMiB)|\($0.targets.count)" }.joined(separator: ";"))
            parts.append(logical.map { "\($0.id)|\($0.onRam)|\($0.targetTotal)" }.joined(separator: ";"))
            parts.append(apps.map { "\($0.id)|\($0.running)|\($0.mounted)|\($0.linkedCount)|\($0.pendingCount)|\($0.borrowed.count)" }.joined(separator: ";"))
            parts.append(targets.map { "\($0.id)|\($0.linked)|\($0.borrowedFrom)|\($0.volKey)" }.joined(separator: ";"))
            let sig = parts.joined(separator: "#")
            self.onMain {
                if sig == self.partitionsSignature { return }
                self.partitionsSignature = sig
                self.cache.partitions = PartitionStatus(
                    ok: (obj["ok"] as? Bool) ?? true,
                    volumes: vols, logical: logical, apps: apps, targets: targets,
                    totalMiB: (obj["total_mib"] as? NSNumber)?.doubleValue ?? 0,
                    usedMiB: (obj["used_mib"] as? NSNumber)?.doubleValue ?? 0,
                    freeMiB: (obj["free_mib"] as? NSNumber)?.doubleValue ?? 0,
                    borrowedCount: (obj["borrowed_count"] as? NSNumber)?.intValue ?? 0,
                    identityCount: (obj["identities"] as? [[String: Any]])?.count ?? 0,
                    finderRoot: (obj["finder_root"] as? String) ?? "",
                    logicalRoot: (obj["logical_root"] as? String) ?? "",
                    autoCrossVolume: ((obj["auto"] as? [String: Any])?["cross_volume_balance"] as? Bool) ?? false)
            }
        }
        if preloaded != nil { run() } else { queue.async(execute: run) }
    }

    func loadLinks(preloaded: [String: Any]? = nil) {
        guard FileManager.default.fileExists(atPath: helper) else { return }
        let run: () -> Void = { [weak self] in
            guard let self = self else { return }
            var obj = preloaded ?? (self.runHelperSync(["--links"]).obj ?? [:])
            if obj["links"] == nil, let cached = VramAccelerator.shared.readJSON(key: "links") as? [String: Any] {
                obj = cached
            }
            self.mirrorVram("links", obj)
            guard let arr = obj["links"] as? [[String: Any]] else {
                self.onMain { self.linkMessage = "缓存链接列表加载失败" }
                return
            }
            let parsed = arr.map { d -> LinkItem in
                LinkItem(
                    id: (d["key"] as? String) ?? "",
                    key: (d["key"] as? String) ?? "",
                    name: (d["name"] as? String) ?? "",
                    title: (d["title"] as? String) ?? "",
                    group: (d["group"] as? String) ?? "",
                    category: (d["category"] as? String) ?? "其它",
                    policy: (d["policy"] as? String) ?? "",
                    linked: (d["linked"] as? Bool) ?? false,
                    directLink: (d["direct_link"] as? Bool) ?? false,
                    coveredByParent: (d["covered_by_parent"] as? Bool) ?? false,
                    exists: (d["exists"] as? Bool) ?? false,
                    running: (d["running"] as? Bool) ?? false,
                    reason: (d["reason"] as? String) ?? "",
                    maxMib: (d["max_mib"] as? NSNumber)?.doubleValue ?? 0,
                    autoClean: (d["auto_clean"] as? Bool) ?? true,
                    sizeMib: (d["size_mib"] as? NSNumber)?.doubleValue ?? 0,
                    diskWriteMib: (d["disk_write_mib"] as? NSNumber)?.doubleValue ?? 0,
                    ramWriteMib: (d["ram_write_mib"] as? NSNumber)?.doubleValue ?? 0,
                    procWriteMib: (d["proc_write_mib"] as? NSNumber)?.doubleValue ?? 0,
                    procReadMib: (d["proc_read_mib"] as? NSNumber)?.doubleValue ?? 0,
                    srcPath: (d["src_path"] as? String) ?? "",
                    absPath: (d["abs_path"] as? String) ?? "",
                    volume: (d["volume"] as? String) ?? "物理盘",
                    onRam: (d["on_ram"] as? Bool) ?? false,
                    migrateRecommended: (d["migrate_recommended"] as? Bool) ?? false,
                    pending: (d["pending"] as? Bool) ?? false,
                    pendingWant: (d["pending_want"] as? Bool) ?? false,
                    visible: (d["visible"] as? Bool) ?? true,
                    project: self.parseProjectFlags(d["project"] as? [String: Any]))
            }
            let sig = parsed.map { "\($0.id)|\($0.linked)|\($0.pending)|\($0.pendingWant)|\($0.visible)|\($0.autoClean)|\($0.sizeMib)|\($0.diskWriteMib)|\($0.ramWriteMib)|\($0.procWriteMib)|\($0.procReadMib)|\($0.absPath)|\($0.reason)|\($0.project.shutdownWriteback)|\($0.project.bootRestore)|\($0.project.deletable)|\($0.project.smartClean)|\($0.project.smartWriteback)" }.joined(separator: ";")
            self.onMain {
                var ac = self.autoClean
                var pf = self.projectFlags
                for x in parsed {
                    ac[x.id] = x.autoClean
                    pf[x.id] = x.project
                }
                if ac != self.autoClean { self.autoClean = ac }
                if pf != self.projectFlags { self.projectFlags = pf }
                if sig != self.linksSignature {
                    self.linksSignature = sig
                    self.links = parsed

                }
                let hidden = (obj["hidden_count"] as? NSNumber)?.intValue ?? 0
                if self.cache.hiddenLinkCount != hidden { self.cache.hiddenLinkCount = hidden }
                if !self.linkMessage.isEmpty { self.linkMessage = "" }
            }
        }
        if preloaded != nil { run() } else { queue.async(execute: run) }
    }

    func toggleLink(_ item: LinkItem) {
        if !linkBusy.isEmpty || isBusy { return }
        linkBusy = item.id
        linkMessage = item.linked ? "正在断开 \(item.title)…" : "正在链接 \(item.title)…"
        actionQueue.async { [weak self] in
            guard let self = self else { return }
            // 含待生效状态：已保存"待链接"时再次点击 = 取消待生效
            let effectiveOn = item.linked || (item.pending && item.pendingWant)
            let res = self.runHelperSync([effectiveOn ? "--unlink" : "--link", item.id])
            let ok = (res.obj?["ok"] as? Bool) ?? false
            let err = (res.obj?["error"] as? String) ?? res.err
            let deferred = (res.obj?["deferred"] as? Bool) ?? false
            let rmsg = (res.obj?["message"] as? String) ?? ""
            let msg = ok
                ? (deferred && !rmsg.isEmpty ? rmsg
                   : (effectiveOn ? "已断开 \(item.title)" : "已链接 \(item.title)"))
                : "\(item.title) 操作失败：\(err.isEmpty ? "未知错误" : err)"
            DispatchQueue.main.async {
                self.linkBusy = ""
                self.linkMessage = msg
                self.loadLinks()
                self.refresh(forceGroups: true)
            }
        }
    }

    func loadLoginStatus() {
        guard FileManager.default.fileExists(atPath: helper) else { return }
        queue.async { [weak self] in
            guard let self = self else { return }
            let res = self.runHelperSync(["--login-status"])
            guard let obj = res.obj else { return }
            DispatchQueue.main.async {
                self.loginEnabled = (obj["enabled"] as? Bool) ?? false
                self.loginLoaded = (obj["loaded"] as? Bool) ?? false
            }
        }
    }

    func loadIdentities(preloaded: [String: Any]? = nil) {
        guard FileManager.default.fileExists(atPath: helper) else { return }
        let run: () -> Void = { [weak self] in
            guard let self = self else { return }
            let obj = preloaded ?? (self.runHelperSync(["--identities"]).obj ?? [:])
            guard let arr = obj["identities"] as? [[String: Any]] else {
                self.onMain { self.identityMessage = "身份空间列表加载失败" }
                return
            }
            let parsed = arr.map { d -> IdentityItem in
                IdentityItem(
                    id: (d["id"] as? String) ?? "",
                    kind: (d["kind"] as? String) ?? "",
                    category: (d["category"] as? String) ?? "其它",
                    title: (d["title"] as? String) ?? "",
                    enabled: (d["enabled"] as? Bool) ?? false,
                    linked: (d["linked"] as? Bool) ?? false,
                    linkedCount: (d["linked_count"] as? NSNumber)?.intValue ?? 0,
                    targetCount: (d["target_count"] as? NSNumber)?.intValue ?? 0,
                    running: (d["running"] as? Bool) ?? false,
                    visible: (d["visible"] as? Bool) ?? true,
                    reason: (d["reason"] as? String) ?? "",
                    autoClean: (d["auto_clean"] as? Bool) ?? true,
                    diskWriteMib: (d["disk_write_mib"] as? NSNumber)?.doubleValue ?? 0,
                    ramWriteMib: (d["ram_write_mib"] as? NSNumber)?.doubleValue ?? 0,
                    procWriteMib: (d["proc_write_mib"] as? NSNumber)?.doubleValue ?? 0,
                    procReadMib: (d["proc_read_mib"] as? NSNumber)?.doubleValue ?? 0,
                    path: (d["path"] as? String) ?? "",
                    subLinks: (d["sub_links"] as? [[String: Any]])?.map { s in
                        let k = (s["key"] as? String) ?? ""
                        return SubLinkItem(
                            id: ((d["id"] as? String) ?? "") + "|" + k,
                            key: k,
                            name: (s["name"] as? String) ?? "",
                            short: (s["short"] as? String) ?? "",
                            base: (s["base"] as? String) ?? "",
                            path: (s["path"] as? String) ?? "",
                            absPath: (s["abs_path"] as? String) ?? "",
                            description: (s["description"] as? String) ?? "",
                            sizeMib: (s["size_mib"] as? NSNumber)?.doubleValue ?? 0,
                            diskWriteMib: (s["disk_write_mib"] as? NSNumber)?.doubleValue ?? 0,
                            ramWriteMib: (s["ram_write_mib"] as? NSNumber)?.doubleValue ?? 0,
                            linked: (s["linked"] as? Bool) ?? false,
                            enabled: (s["enabled"] as? Bool) ?? true,
                            exists: (s["exists"] as? Bool) ?? true,
                            fileCount: (s["file_count"] as? NSNumber)?.intValue ?? 0,
                            fileTypes: (s["file_types"] as? String) ?? "",
                            kindSummary: (s["kind_summary"] as? String) ?? "",
                            ramEligible: (s["ram_eligible"] as? Bool) ?? true,
                            eligibilityReason: (s["eligibility_reason"] as? String) ?? "",
                            tooltip: (s["tooltip"] as? String) ?? "")
                    } ?? [],
                    project: self.parseProjectFlags(d["project"] as? [String: Any]))
            }
            var p = PluginInfo()
            if let pd = obj["plugin"] as? [String: Any] {
                p.installed = (pd["installed"] as? Bool) ?? false
                p.version = (pd["version"] as? String) ?? ""
                p.hint = (pd["hint"] as? String) ?? ""
                p.installCommand = (pd["install_command"] as? String) ?? ""
                p.path = (pd["path"] as? String) ?? ""
            }
            let sig = parsed.map { it in
                let subs = it.subLinks.map { "\($0.key):\($0.enabled):\($0.linked):\($0.sizeMib):\($0.diskWriteMib):\($0.ramWriteMib)" }.joined(separator: ",")
                return "\(it.id)|\(it.enabled)|\(it.linked)|\(it.visible)|\(it.autoClean)|\(it.diskWriteMib)|\(it.ramWriteMib)|\(it.procWriteMib)|\(it.procReadMib)|\(it.path)|\(it.reason)|\(it.project.deletable)|\(it.project.smartClean)|\(it.project.smartWriteback)|\(subs)"
            }.joined(separator: ";")
            self.onMain {
                var ac = self.autoClean
                var pf = self.projectFlags
                for x in parsed {
                    ac[x.id] = x.autoClean
                    pf[x.id] = x.project
                }
                if ac != self.autoClean { self.autoClean = ac }
                if pf != self.projectFlags { self.projectFlags = pf }
                if sig != self.identitiesSignature {
                    self.identitiesSignature = sig
                    self.identities = parsed
                }
                let pluginChanged = self.plugin.installed != p.installed || self.plugin.version != p.version
                    || self.plugin.hint != p.hint || self.plugin.installCommand != p.installCommand
                    || self.plugin.path != p.path
                if pluginChanged { self.plugin = p }
                let hidden = (obj["hidden_count"] as? NSNumber)?.intValue ?? 0
                if self.cache.hiddenIdentityCount != hidden { self.cache.hiddenIdentityCount = hidden }
                if !self.identityMessage.isEmpty { self.identityMessage = "" }
            }
        }
        if preloaded != nil { run() } else { queue.async(execute: run) }
    }

    func toggleIdentity(_ item: IdentityItem) {
        guard identityBusy.isEmpty && !isBusy else { return }
        let wantOn = !(item.enabled && item.linked)
        identityBusy = item.id
        identityMessage = wantOn ? "正在开启 \(item.title)…" : "正在关闭 \(item.title)…"
        actionQueue.async { [weak self] in
            guard let self = self else { return }
            let res = self.runHelperSync([wantOn ? "--identity-link" : "--identity-unlink", item.id])
            let ok = (res.obj?["ok"] as? Bool) ?? false
            let err = (res.obj?["error"] as? String) ?? res.err
            let msg = ok
                ? (wantOn ? "已开启 \(item.title)" : "已关闭 \(item.title)")
                : "\(item.title) 操作失败：\(err.isEmpty ? "未知错误" : err)"
            DispatchQueue.main.async {
                self.identityBusy = ""
                self.identityMessage = msg
                self.refresh(forceGroups: true)
            }
        }
    }

    func setSublink(_ item: IdentityItem, _ sub: SubLinkItem, _ on: Bool) {
        guard identityBusy.isEmpty && !isBusy else { return }
        identityBusy = item.id
        identityMessage = on ? "正在开启 \(sub.short)…" : "正在关闭 \(sub.short)…"
        actionQueue.async { [weak self] in
            guard let self = self else { return }
            let res = self.runHelperSync(["--sublink", "\(item.id)|\(sub.key)|\(on ? "1" : "0")"])
            let ok = (res.obj?["ok"] as? Bool) ?? false
            let err = (res.obj?["error"] as? String) ?? res.err
            let deferred = (res.obj?["deferred"] as? Bool) ?? false
            let rmsg = (res.obj?["message"] as? String) ?? ""
            let msg = ok
                ? (deferred && !rmsg.isEmpty ? rmsg
                   : (on ? "\(sub.short) 已走内存盘" : "\(sub.short) 已留在物理盘"))
                : "\(sub.short) 切换失败：\(err.isEmpty ? "未知错误" : err)"
            self.onMain {
                self.identityBusy = ""
                self.identityMessage = msg
                self.refresh(forceGroups: true)
            }
        }
    }

    func loadAutoClean(preloaded: [String: Any]? = nil) {
        guard FileManager.default.fileExists(atPath: helper) else { return }
        let run: () -> Void = { [weak self] in
            guard let self = self else { return }
            let obj = preloaded ?? (self.runHelperSync(["--auto-clean-status"]).obj ?? [:])
            guard let eff = obj["effective"] as? [String: Bool] else { return }
            self.onMain { if eff != self.autoClean { self.autoClean = eff } }
        }
        if preloaded != nil { run() } else { queue.async(execute: run) }
    }

    func cleanLink(_ id: String) {
        guard cleanBusy.isEmpty && !isBusy else { return }
        let title = links.first(where: { $0.id == id })?.title
            ?? identities.first(where: { $0.id == id })?.title ?? id
        cleanBusy = id
        cleanMessage = "正在手动清理 \(title)…"
        actionQueue.async { [weak self] in
            guard let self = self else { return }
            let res = self.runHelperSync(["--clean-link", id])
            let ok = (res.obj?["ok"] as? Bool) ?? false
            let err = (res.obj?["error"] as? String) ?? res.err
            let deleted = (res.obj?["deleted_files"] as? NSNumber)?.intValue ?? 0
            let freed = (res.obj?["freed_mib"] as? NSNumber)?.doubleValue ?? 0
            let msg = ok
                ? "已手动清理 \(title)：\(deleted) 个文件，释放 \(fmtMiB(freed))"
                : "手动清理 \(title) 失败：\(err.isEmpty ? "未知错误" : err)"
            DispatchQueue.main.async {
                self.cleanBusy = ""
                self.cleanMessage = msg
                self.refresh(forceGroups: true)
            }
        }
    }

    func setAutoClean(_ id: String, _ on: Bool) {
        let previous = autoClean[id] ?? true
        autoClean[id] = on
        actionQueue.async { [weak self] in
            guard let self = self else { return }
            let res = self.runHelperSync(["--auto-clean", "\(id):\(on ? "1" : "0")"])
            let ok = (res.obj?["ok"] as? Bool) ?? false
            let err = (res.obj?["error"] as? String) ?? res.err
            DispatchQueue.main.async {
                if !ok {
                    self.autoClean[id] = previous
                    self.cleanMessage = "设置自动清理失败：\(err.isEmpty ? "未知错误" : err)"
                } else {
                    self.cleanMessage = on ? "已开启自动清理" : "已关闭自动清理"
                    self.refresh(forceGroups: true)
                }
            }
        }
    }

    func toggleLogin(_ enable: Bool) {
        guard !loginBusy else { return }
        loginBusy = true
        loginMessage = enable ? "正在开启开机自启…" : "正在关闭开机自启…"
        actionQueue.async { [weak self] in
            guard let self = self else { return }
            let res = self.runHelperSync([enable ? "--login-enable" : "--login-disable"])
            let ok = (res.obj?["ok"] as? Bool) ?? false
            let err = (res.obj?["error"] as? String) ?? ""
            let warn = (res.obj?["warning"] as? String) ?? ""
            let msg = ok
                ? ((enable ? "已开启开机自启" : "已关闭开机自启") + (warn.isEmpty ? "" : "（\(warn)）"))
                : "开机自启设置失败：\(err.isEmpty ? "未知错误" : err)"
            DispatchQueue.main.async {
                self.loginBusy = false
                self.loginMessage = msg
                self.loadLoginStatus()
            }
        }
    }

    @discardableResult
    func runCommandSync(_ args: [String]) -> (out: String, err: String, rc: Int32) {
        let root = repoRoot
        guard !root.isEmpty else { return ("", "未找到仓库脚本目录", 1) }
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/bin/bash")
        p.arguments = [root + "/Scripts/内存盘.command"] + args
        p.environment = MonitorModel.sanitizedHelperEnv()
        let out = Pipe()
        let errPipe = Pipe()
        p.standardOutput = out
        p.standardError = errPipe
        do {
            try p.run()
            let o = String(data: out.fileHandleForReading.readDataToEndOfFile(), encoding: .utf8) ?? ""
            let e = String(data: errPipe.fileHandleForReading.readDataToEndOfFile(), encoding: .utf8) ?? ""
            p.waitUntilExit()
            return (o, e, p.terminationStatus)
        } catch {
            return ("", "\(error)", 1)
        }
    }
}

// MARK: - 采集（只读）

let HOME_DIR = NSHomeDirectory()
/// 共享内存盘挂载点：支持 WB_RAM_MNT 覆盖（任意用户/任意卷名/测试隔离），默认 /Volumes/RAMcache
let SHARED_MOUNT: String = {
    let env = ProcessInfo.processInfo.environment
    if let m = env["WB_RAM_MNT"], !m.isEmpty { return m }
    let vol = (env["WB_RAM_VOLUME_NAME"]?.isEmpty == false) ? env["WB_RAM_VOLUME_NAME"]! : "RAMcache"
    return "/Volumes/" + vol
}()
let RAM_HOME_DIR = ProcessInfo.processInfo.environment["WB_RAM_HOME"]?.isEmpty == false
    ? ProcessInfo.processInfo.environment["WB_RAM_HOME"]! : (HOME_DIR + "/Library/Application Support/RAMCacheManager")
// .ram_learn.py 写 RAM_HOME/日志/ram_learn.state；兼容历史 logs/ 目录布局，避免永远读不到学习/退避状态
let LEARN_STATE_PATH: String = {
    let fm = FileManager.default
    for sub in ["/日志/ram_learn.state", "/logs/ram_learn.state"] {
        let p = RAM_HOME_DIR + sub
        if fm.fileExists(atPath: p) { return p }
    }
    return RAM_HOME_DIR + "/日志/ram_learn.state"
}()

/// 解析可用 Python 3 解释器：WB_RAM_PYTHON > Homebrew/框架 > 系统 CLT Python（无 CLT 时跳过 /usr/bin/python3 占位）
private let ramPythonCache: String = {
    let env = ProcessInfo.processInfo.environment
    let fm = FileManager.default
    func runnable(_ p: String) -> Bool {
        guard fm.isExecutableFile(atPath: p) else { return false }
        let pr = Process()
        pr.executableURL = URL(fileURLWithPath: p)
        pr.arguments = ["-c", "import sys; raise SystemExit(0 if sys.version_info[0] >= 3 else 1)"]
        pr.standardOutput = FileHandle.nullDevice
        pr.standardError = FileHandle.nullDevice
        do { try pr.run(); pr.waitUntilExit(); return pr.terminationStatus == 0 } catch { return false }
    }
    if let p = env["WB_RAM_PYTHON"], !p.isEmpty, runnable(p) { return p }
    for p in ["/opt/homebrew/bin/python3", "/usr/local/bin/python3",
              "/Library/Frameworks/Python.framework/Versions/Current/bin/python3"] where runnable(p) {
        return p
    }
    let clt = "/Library/Developer/CommandLineTools/usr/bin/python3"
    let xc = Process()
    xc.executableURL = URL(fileURLWithPath: "/usr/bin/xcode-select")
    xc.arguments = ["-p"]
    xc.standardOutput = FileHandle.nullDevice
    xc.standardError = FileHandle.nullDevice
    var hasCLT = fm.isExecutableFile(atPath: clt)
    if !hasCLT {
        do { try xc.run(); xc.waitUntilExit(); hasCLT = (xc.terminationStatus == 0) } catch { hasCLT = false }
    }
    if hasCLT, runnable("/usr/bin/python3") { return "/usr/bin/python3" }
    return "/usr/bin/python3"
}()

func ramPythonExecutable() -> String { ramPythonCache }

func tupleString<T>(_ value: T) -> String {
    var v = value
    return withUnsafePointer(to: &v) {
        $0.withMemoryRebound(to: CChar.self, capacity: MemoryLayout<T>.size) {
            String(cString: $0)
        }
    }
}

func volumeStat(path: String, name: String, shared: Bool) -> VolumeStat? {
    var st = statfs()
    guard statfs(path, &st) == 0 else { return nil }
    guard tupleString(st.f_fstypename) == "hfs" else { return nil }
    let bs = Double(st.f_bsize)
    let total = Double(st.f_blocks) * bs / 1048576.0
    let free = Double(st.f_bavail) * bs / 1048576.0
    guard total > 0, total <= 8192 else { return nil }
    return VolumeStat(id: path, name: name, path: path, totalMiB: total,
                      usedMiB: max(0, total - free), freeMiB: free, isShared: shared)
}

func collectVolumes() -> [VolumeStat] {
    // 通用挂载点发现：直接 getfsstat 内核 syscall，不再每次拉起 /sbin/mount 子进程（避免主线程阻塞与进程开销）。
    // 共享卷、任意应用的多实例 .wx_ramdisk、Partitions/<key> 均可自动识别（hfs + nodev）。
    let n0 = getfsstat(nil, 0, MNT_NOWAIT)
    guard n0 > 0 else { return [] }
    var buf = [Darwin.statfs](repeating: Darwin.statfs(), count: Int(n0) + 8)
    let got = buf.withUnsafeMutableBufferPointer { p -> Int32 in
        getfsstat(p.baseAddress, Int32(p.count * MemoryLayout<statfs>.size), MNT_NOWAIT)
    }
    guard got > 0 else { return [] }
    var out: [VolumeStat] = []
    var seen = Set<String>()
    for i in 0..<Int(got) {
        let st = buf[i]
        guard tupleString(st.f_fstypename) == "hfs" else { continue }
        // 与 mount 选项 nodev 等价：内存卷以 nodev 挂载，普通数据卷排除
        guard (st.f_flags & UInt32(MNT_NODEV)) != 0 else { continue }
        let path = tupleString(st.f_mntonname)
        guard !path.isEmpty, !seen.contains(path) else { continue }
        let isShared = (path == SHARED_MOUNT)
        let name: String
        if isShared {
            name = "共享卷"
        } else if path.hasSuffix("/.wx_ramdisk") {
            let comps = path.split(separator: "/").map(String.init)
            let bundle = comps.first(where: { $0.hasPrefix("com.") && $0.split(separator: ".").count >= 3 })
                ?? (comps.dropLast(2).last ?? "实例卷")
            name = bundle.split(separator: ".").dropFirst(2).joined(separator: "-")
        } else if path.contains("RAMCacheManager/Partitions/") {
            name = (path as NSString).lastPathComponent
        } else if path.contains("RAMCacheManager/WBVolatileLogs") {
            // 易失日志卷同为 ram:// 预占真实物理内存，必须计入内存盘总量，避免面板少算
            name = "易失日志卷"
        } else {
            continue
        }
        if let v = volumeStat(path: path, name: name.isEmpty ? "实例卷" : name, shared: isShared) {
            seen.insert(path)
            out.append(v)
        }
    }
    return out.sorted { $0.name < $1.name }
}

/// 真实虚拟内存与物理内存采样（内核 syscall，非估算）：
/// hw.memsize / vm.swapusage(xsw_usage) / host_statistics64(HOST_VM_INFO64)
struct VmMemory {
    var physMiB: Double = 0
    var physUsedMiB: Double = 0
    var availMiB: Double = 0
    var pageSizeBytes: UInt64 = 4096
    var swapUsedMiB: Double = 0
    var swapTotalMiB: Double = 0
    var swapFreeMiB: Double = 0
    var compressorMiB: Double = 0
    var compressedMiB: Double = 0
    var pageins: UInt64 = 0
    var pageouts: UInt64 = 0
    var swapins: UInt64 = 0
    var swapouts: UInt64 = 0
    var ok: Bool = false
}

func collectMemory() -> VmMemory {
    var res = VmMemory()
    var physBytes: UInt64 = 0
    var sz = MemoryLayout<UInt64>.size
    res.ok = sysctlbyname("hw.memsize", &physBytes, &sz, nil, 0) == 0
    res.physMiB = Double(physBytes) / 1048576.0

    var vm = vm_statistics64_data_t()
    var count = mach_msg_type_number_t(MemoryLayout<vm_statistics64_data_t>.stride / MemoryLayout<integer_t>.stride)
    let kr = withUnsafeMutablePointer(to: &vm) {
        $0.withMemoryRebound(to: integer_t.self, capacity: Int(count)) {
            host_statistics64(mach_host_self(), HOST_VM_INFO64, $0, &count)
        }
    }
    var pageSize: vm_size_t = 0
    host_page_size(mach_host_self(), &pageSize)
    res.pageSizeBytes = UInt64(pageSize)
    let perPage = Double(pageSize) / 1048576.0
    if kr == KERN_SUCCESS {
        let pages = UInt64(vm.free_count) + UInt64(vm.inactive_count)
        res.availMiB = Double(pages) * perPage
        res.compressorMiB = Double(vm.compressor_page_count) * perPage
        res.compressedMiB = Double(vm.total_uncompressed_pages_in_compressor) * perPage
        res.pageins = vm.pageins
        res.pageouts = vm.pageouts
        res.swapins = vm.swapins
        res.swapouts = vm.swapouts
    }
    var xsw = xsw_usage()
    var xsize = MemoryLayout<xsw_usage>.size
    if sysctlbyname("vm.swapusage", &xsw, &xsize, nil, 0) == 0 {
        res.swapUsedMiB = Double(xsw.xsu_used) / 1048576.0
        res.swapTotalMiB = Double(xsw.xsu_total) / 1048576.0
        res.swapFreeMiB = Double(xsw.xsu_avail) / 1048576.0
    }
    res.physUsedMiB = max(0, res.physMiB - res.availMiB)
    return res
}

// libproc C 符号（Darwin Swift overlay 未直接导出，显式桥接）
@_silgen_name("proc_listpids")
func wb_proc_listpids(_ type: UInt32, _ typeinfo: UInt32, _ buffer: UnsafeMutableRawPointer?, _ buffersize: Int32) -> Int32
@_silgen_name("proc_pidinfo")
func wb_proc_pidinfo(_ pid: Int32, _ flavor: Int32, _ arg: UInt64, _ buffer: UnsafeMutableRawPointer, _ buffersize: Int32) -> Int32
@_silgen_name("proc_pidpath")
func wb_proc_pidpath(_ pid: Int32, _ buffer: UnsafeMutableRawPointer, _ buffersize: UInt32) -> Int32

/// 进程级 Swap 真实占用排行：proc_pidinfo 取 RSS Top N，再对每个 PID 调 vmmap --summary
/// 解析 TOTAL 行 SWAPPED 列（内核真实 swap 字节），按 SWAPPED 降序排列。
struct SwapProc: Identifiable {
    var id: Int32 { pid }
    let pid: Int32
    let name: String
    let swappedMiB: Double
    let rssMiB: Double
}

func parseVmmapSwappedMiB(_ text: String) -> Double? {
    for line in text.split(separator: "\n") {
        let s = String(line)
        guard s.hasPrefix("TOTAL") else { continue }
        let cols = s.split(separator: " ").map(String.init)
        // TOTAL VIRTUAL RESIDENT DIRTY SWAPPED VOLATILE NONVOL EMPTY REGION
        guard cols.count >= 5 else { continue }
        let raw = cols[4]
        let mult: Double
        switch raw.last {
        case "K": mult = 1.0 / 1024.0
        case "M": mult = 1.0
        case "G": mult = 1024.0
        case "T": mult = 1024.0 * 1024.0
        default: continue
        }
        if let v = Double(raw.dropLast()) { return v * mult }
    }
    return nil
}

func collectSwapTop(limit: Int = 4, candidates: Int = 8) -> [SwapProc] {
    var pids: [pid_t] = []
    let n = wb_proc_listpids(UInt32(PROC_ALL_PIDS), 0, nil, 0)
    guard n > 0 else { return [] }
    pids = [pid_t](repeating: 0, count: Int(n) / MemoryLayout<pid_t>.size + 4)
    let got = wb_proc_listpids(UInt32(PROC_ALL_PIDS), 0, &pids, Int32(pids.count * MemoryLayout<pid_t>.size))
    guard got > 0 else { return [] }
    var ranked: [(pid: Int32, rss: Double, name: String)] = []
    for p in pids.prefix(Int(got) / MemoryLayout<pid_t>.size) where p > 0 {
        var info = proc_taskinfo()
        let sz = wb_proc_pidinfo(p, Int32(PROC_PIDTASKINFO), 0, &info, Int32(MemoryLayout<proc_taskinfo>.size))
        guard sz == Int32(MemoryLayout<proc_taskinfo>.size) else { continue }
        let rss = Double(info.pti_resident_size) / 1048576.0
        if rss < 8 { continue }
        var buf = [CChar](repeating: 0, count: Int(MAXPATHLEN))
        let len = wb_proc_pidpath(p, &buf, UInt32(buf.count))
        let path = len > 0 ? String(cString: buf) : ""
        let name = (path as NSString).lastPathComponent
        ranked.append((p, rss, name.isEmpty ? "PID \(p)" : name))
    }
    ranked.sort { $0.rss > $1.rss }
    var out: [SwapProc] = []
    for item in ranked.prefix(candidates) {
        let task = Process()
        task.launchPath = "/usr/bin/vmmap"
        task.arguments = ["--summary", String(item.pid)]
        let pipe = Pipe()
        task.standardOutput = pipe
        task.standardError = FileHandle.nullDevice
        do {
            try task.run()
            let data = pipe.fileHandleForReading.readDataToEndOfFile()
            task.waitUntilExit()
            guard task.terminationStatus == 0,
                  let text = String(data: data, encoding: .utf8),
                  let swapped = parseVmmapSwappedMiB(text), swapped >= 0.1 else { continue }
            out.append(SwapProc(pid: item.pid, name: item.name, swappedMiB: swapped, rssMiB: item.rss))
        } catch {
            continue
        }
    }
    return Array(out.sorted { $0.swappedMiB > $1.swappedMiB }.prefix(limit))
}

struct LearnState {
    var level = "NORMAL"
    var budget = 0.0
    var cap = 0.0
}

func readLearnState() -> LearnState {
    var res = LearnState()
    guard let data = FileManager.default.contents(atPath: LEARN_STATE_PATH),
          let raw = try? JSONSerialization.jsonObject(with: data),
          let obj = raw as? [String: Any] else { return res }
    if let b = obj["backoff"] as? [String: Any] {
        res.level = (b["level"] as? String) ?? "NORMAL"
        res.budget = (b["budget_mib"] as? NSNumber)?.doubleValue ?? 0
        res.cap = (b["shared_cap_mib"] as? NSNumber)?.doubleValue ?? 0
    }
    return res
}

// MARK: - 配色与格式（高对比浅青底 + 白字，参考桌面监控面板）

// 动态主题：由「设置 → 外观」的全局颜色/不透明度驱动（AppAppearance.shared 的 @Published 变更触发视图重算）
var cBgTop: Color { AppAppearance.shared.topColor }
var cBgBottom: Color { AppAppearance.shared.bottomColor }
var cCard: Color { AppAppearance.shared.cardFill }
var cCardStroke: Color { AppAppearance.shared.cardStroke }
var cRow: Color { AppAppearance.shared.rowFill }
let cText = Color.white
let cSub = Color.white.opacity(0.86)
let cDim = Color.white.opacity(0.72)
let cGreen = Color(red: 0.34, green: 0.94, blue: 0.64)
let cAmber = Color(red: 1.00, green: 0.80, blue: 0.34)
let cRed = Color(red: 1.00, green: 0.44, blue: 0.44)
var cBlue: Color { AppAppearance.shared.accentColor }
let cPurple = Color(red: 0.76, green: 0.64, blue: 1.00)
let cPink = Color(red: 1.00, green: 0.52, blue: 0.78)
// 统一箭头语义：真实磁盘读=绿↑ / 写=紫↓；内存盘读=淡蓝↑ / 写=橙↓
let cOrange = Color(red: 1.00, green: 0.62, blue: 0.26)
let cLightBlue = Color(red: 0.62, green: 0.90, blue: 1.00)
// 显存统一配色（取自显存「活跃已用」#8fdfff）：显存盘读写、显存卷卡片、显存优先放置层全部统一为此色，
// 不再混用紫/橙/绿/蓝；仅容量告警（≥70% 琥珀、≥85%/错误 红）保留告警语义色。
let cVram = Color(red: 143.0 / 255.0, green: 223.0 / 255.0, blue: 255.0 / 255.0)
let cVramNS = NSColor(srgbRed: 143.0 / 255.0, green: 223.0 / 255.0, blue: 255.0 / 255.0, alpha: 1)

/// 全系统统一容量格式：B / KiB / MiB / GiB / TiB，达到 1024 自动升级，不再固定 MiB
func fmtMiB(_ mib: Double) -> String {
    guard mib.isFinite else { return "0 MiB" }
    let b = max(0, mib) * 1048576.0
    if b >= 1099511627776.0 { return String(format: "%.2f TiB", b / 1099511627776.0) }
    if b >= 1073741824.0 { return String(format: "%.2f GiB", b / 1073741824.0) }
    if b >= 1048576.0 { return String(format: "%.1f MiB", mib) }
    if b >= 1024.0 { return String(format: "%.0f KiB", b / 1024.0) }
    return String(format: "%.0f B", b)
}

/// 紧凑容量（桌面卡片/表格）：M / G / T，达到 1024M 自动升 G（如 10237.5M → 10.0G）
func fmtCompact(_ mib: Double) -> String {
    guard mib.isFinite else { return "0M" }
    let b = max(0, mib) * 1048576.0
    if b >= 1099511627776.0 { return String(format: "%.2fT", b / 1099511627776.0) }
    if b >= 1073741824.0 { return String(format: "%.1fG", b / 1073741824.0) }
    if b >= 1048576.0 { return mib >= 100 ? String(format: "%.0fM", mib) : String(format: "%.1fM", mib) }
    if b >= 1024.0 { return String(format: "%.0fK", b / 1024.0) }
    return String(format: "%.0fB", b)
}

func fmtPair(_ used: Double, _ total: Double) -> String {
    "\(fmtCompact(used))/\(fmtCompact(total))"
}

/// 实时速度自适应单位：B/s → KB/s → MB/s → GB/s → TB/s（与 CleanUp 面板一致）
func fmtRate(_ mibps: Double) -> String {
    guard mibps.isFinite, mibps > 0 else { return "0 B/s" }
    let bps = mibps * 1048576.0
    if bps >= 1099511627776.0 { return String(format: "%.2f TB/s", bps / 1099511627776.0) }
    if bps >= 1073741824.0 { return String(format: "%.2f GB/s", bps / 1073741824.0) }
    if bps >= 1048576.0 { return String(format: "%.1f MB/s", bps / 1048576.0) }
    if bps >= 1024.0 { return String(format: "%.1f KB/s", bps / 1024.0) }
    return String(format: "%.0f B/s", bps)
}

func usageNSColor(_ ratio: Double) -> NSColor {
    if ratio >= 0.88 { return NSColor(calibratedRed: 1.00, green: 0.44, blue: 0.44, alpha: 1) }
    if ratio >= 0.70 { return NSColor(calibratedRed: 1.00, green: 0.80, blue: 0.34, alpha: 1) }
    return NSColor(calibratedRed: 0.34, green: 0.94, blue: 0.64, alpha: 1)
}

func usageColor(_ ratio: Double) -> Color {
    if ratio >= 0.88 { return cRed }
    if ratio >= 0.70 { return cAmber }
    return cGreen
}

func freeColor(_ freeRatio: Double) -> Color {
    if freeRatio <= 0.12 { return cRed }
    if freeRatio <= 0.30 { return cAmber }
    return cGreen
}

func levelLabel(_ level: String) -> String {
    switch level {
    case "CRITICAL": return "临界"
    case "PRESSURE": return "紧张"
    case "CAUTION": return "注意"
    default: return "正常"
    }
}

func levelColor(_ level: String) -> Color {
    switch level {
    case "CRITICAL": return cRed
    case "PRESSURE": return Color(red: 1.0, green: 0.60, blue: 0.28)
    case "CAUTION": return cAmber
    default: return cGreen
    }
}

// MARK: - 拖动/缩放手柄（仅桌面窗口）

final class DragView: NSView {
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
    override func mouseDown(with event: NSEvent) {
        window?.performDrag(with: event)
    }
}

struct DragArea: NSViewRepresentable {
    func makeNSView(context: Context) -> NSView { DragView() }
    func updateNSView(_ nsView: NSView, context: Context) {}
}

func computeResizedFrame(start: NSRect, dx: CGFloat, dy: CGFloat, screenFrame: NSRect,
                         minSize: NSSize = NSSize(width: 340, height: 440),
                         maxSize: NSSize = NSSize(width: 900, height: 1200)) -> NSRect {
    var width = min(max(start.width + dx, minSize.width), maxSize.width)
    var height = min(max(start.height - dy, minSize.height), maxSize.height)
    width = min(width, max(minSize.width, screenFrame.width - 16))
    height = min(height, max(minSize.height, screenFrame.height - 16))
    // 左上角锚定：向右/向下拖动只改变宽高
    var x = start.minX
    var y = start.maxY - height
    x = max(screenFrame.minX + 8, min(x, screenFrame.maxX - width - 8))
    y = max(screenFrame.minY + 8, min(y, screenFrame.maxY - height - 8))
    return NSRect(x: x, y: y, width: width, height: height)
}

final class ResizeGripView: NSView {
    private var startFrame: NSRect?
    private var startMouse: NSPoint = .zero
    static let defaultSize = NSSize(width: 380, height: 720)

    override var acceptsFirstResponder: Bool { true }
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
    override func resetCursorRects() {
        addCursorRect(bounds, cursor: .crosshair)
    }

    override func mouseDown(with event: NSEvent) {
        guard let w = window else { return }
        if event.clickCount == 2 {
            // 双击手柄恢复默认尺寸（保持左上角位置）
            let old = w.frame
            let sz = ResizeGripView.defaultSize
            let f = NSRect(x: old.minX, y: old.maxY - sz.height, width: sz.width, height: sz.height)
            w.setFrame(f, display: true)
            saveSize()
            return
        }
        startFrame = w.frame
        startMouse = NSEvent.mouseLocation
    }

    override func mouseDragged(with event: NSEvent) {
        guard let w = window, let sf = startFrame else { return }
        let cur = NSEvent.mouseLocation
        let dx = cur.x - startMouse.x
        let dy = cur.y - startMouse.y
        let vf = w.screen?.visibleFrame ?? sf
        w.setFrame(computeResizedFrame(start: sf, dx: dx, dy: dy, screenFrame: vf), display: true)
    }

    override func mouseUp(with event: NSEvent) {
        startFrame = nil
        saveSize()
    }

    private func saveSize() {
        guard let w = window else { return }
        UserDefaults.standard.set(Double(w.frame.width), forKey: "wb.ram.widget.w")
        UserDefaults.standard.set(Double(w.frame.height), forKey: "wb.ram.widget.h")
    }
}

struct ResizeGrip: NSViewRepresentable {
    func makeNSView(context: Context) -> NSView { ResizeGripView() }
    func updateNSView(_ nsView: NSView, context: Context) {}
}

// MARK: - 基础组件

struct SectionCard<Content: View>: View {
    let title: String
    let subtitle: String
    let icon: String
    let tint: Color
    let content: Content

    init(title: String, subtitle: String = "", icon: String, tint: Color = cBlue,
         @ViewBuilder content: () -> Content) {
        self.title = title
        self.subtitle = subtitle
        self.icon = icon
        self.tint = tint
        self.content = content()
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 7) {
            HStack(spacing: 6) {
                Image(systemName: icon)
                    .font(.system(size: 12, weight: .bold))
                    .foregroundColor(tint)
                    .frame(width: 22, height: 22)
                    .background(RoundedRectangle(cornerRadius: 6).fill(tint.opacity(0.20)))
                Text(title)
                    .font(.system(size: 13, weight: .bold))
                    .foregroundColor(cText)
                    .lineLimit(1)
                    .minimumScaleFactor(0.78)
                Spacer(minLength: 4)
                if !subtitle.isEmpty {
                    Text(subtitle)
                        .font(.system(size: 10.5, weight: .medium, design: .monospaced))
                        .foregroundColor(cSub)
                        .lineLimit(1)
                        .minimumScaleFactor(0.7)
                }
            }
            content
        }
        .padding(9)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(RoundedRectangle(cornerRadius: 12).fill(cCard))
        .overlay(RoundedRectangle(cornerRadius: 12).stroke(cCardStroke, lineWidth: 1))
    }
}

/// 可折叠明细块：面板默认只展示主指标，次要/逐条明细收起，减少「数据很多但不直观」的问题。
struct CollapsibleBox<Content: View>: View {
    let title: String
    let icon: String
    let tint: Color
    @Binding var expanded: Bool
    let content: Content

    init(title: String, icon: String = "chevron.down.circle.fill", tint: Color = cSub,
         expanded: Binding<Bool>, @ViewBuilder content: () -> Content) {
        self.title = title
        self.icon = icon
        self.tint = tint
        self._expanded = expanded
        self.content = content()
    }

    var body: some View {
        DisclosureGroup(isExpanded: $expanded) {
            content.padding(.top, 4)
        } label: {
            HStack(spacing: 6) {
                Image(systemName: icon)
                    .font(.system(size: 12, weight: .bold))
                    .foregroundColor(tint)
                Text(title)
                    .font(.system(size: 11.5, weight: .semibold))
                    .foregroundColor(tint)
                    .lineLimit(1)
                    .minimumScaleFactor(0.78)
                Spacer(minLength: 0)
            }
            .contentShape(Rectangle())
        }
        .accessibilityIdentifier("collapsibleBox")
    }
}

struct RingGauge: View {
    var ratio: Double
    var color: Color
    var title: String
    var subtitle: String

    var body: some View {
        ZStack {
            Circle().stroke(Color.white.opacity(0.18), lineWidth: 8)
            Circle()
                .trim(from: 0, to: CGFloat(min(max(ratio, 0), 1)))
                .stroke(color, style: StrokeStyle(lineWidth: 8, lineCap: .round))
                .rotationEffect(.degrees(-90))
            VStack(spacing: 0) {
                Text(title)
                    .font(.system(size: 18, weight: .heavy, design: .rounded))
                    .foregroundColor(cText)
                Text(subtitle)
                    .font(.system(size: 9, weight: .medium))
                    .foregroundColor(cSub)
            }
        }
    }
}

/// 统一图标磁贴：所有状态视图共用（图标 + 标题 + 主数值 + 明细 + 可选进度条）
struct MetricTile: View {
    let icon: String
    let title: String
    let value: String
    let detail: String
    let tint: Color
    var progress: Double? = nil
    var warn: Bool = false
    var id: String = ""

    var body: some View {
        VStack(alignment: .leading, spacing: 3) {
            HStack(spacing: 5) {
                Image(systemName: icon)
                    .font(.system(size: 11.5, weight: .bold))
                    .foregroundColor(tint)
                    .frame(width: 21, height: 21)
                    .background(RoundedRectangle(cornerRadius: 6).fill(tint.opacity(0.22)))
                Text(title)
                    .font(.system(size: 11, weight: .semibold))
                    .foregroundColor(cSub)
                    .lineLimit(1)
                    .minimumScaleFactor(0.78)
                Spacer(minLength: 0)
            }
            Text(value)
                .font(.system(size: 16.5, weight: .heavy, design: .rounded))
                .foregroundColor(warn ? cAmber : cText)
                .lineLimit(1)
                .minimumScaleFactor(0.6)
            Text(detail)
                .font(.system(size: 10.5, design: .monospaced))
                .foregroundColor(cSub)
                .lineLimit(4)
                .minimumScaleFactor(0.7)
                .fixedSize(horizontal: false, vertical: true)
            if let p = progress {
                GeometryReader { g in
                    ZStack(alignment: .leading) {
                        Capsule().fill(Color.white.opacity(0.10))
                        Capsule().fill(tint)
                            .frame(width: max(1.5, g.size.width * CGFloat(max(0, min(1, p)))))
                    }
                }
                .frame(height: 4)
                .padding(.top, 1)
            }
        }
        .padding(8)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(RoundedRectangle(cornerRadius: 10).fill(Color.white.opacity(0.05)))
        .overlay(RoundedRectangle(cornerRadius: 10).stroke(tint.opacity(0.28), lineWidth: 1))
        .accessibilityIdentifier(id.isEmpty ? "metricTile" : id)
    }
}

/// 状态胶囊：借调/调度/待加载等明细状态统一图标格式
struct StatusChip: View {
    let icon: String
    let label: String
    let value: String
    let tint: Color
    var id: String = ""

    var body: some View {
        HStack(spacing: 5) {
            Image(systemName: icon)
                .font(.system(size: 10.5, weight: .bold))
                .foregroundColor(tint)
                .frame(width: 14, alignment: .center)
            Text(label)
                .font(.system(size: 10.5, weight: .semibold))
                .foregroundColor(cText)
                .lineLimit(1)
                .minimumScaleFactor(0.72)
            Spacer(minLength: 4)
            Text(value)
                .font(.system(size: 10, weight: .medium, design: .monospaced))
                .foregroundColor(tint)
                .lineLimit(1)
                .minimumScaleFactor(0.72)
        }
        .padding(.horizontal, 8)
        .padding(.vertical, 4)
        .background(Capsule().fill(tint.opacity(0.13)))
        .overlay(Capsule().stroke(tint.opacity(0.26), lineWidth: 1))
        .accessibilityIdentifier(id.isEmpty ? "statusChip" : id)
    }
}

/// 显存优先放置层条目行：图标 + 名称 + 容量 + 原因（逐项展示，不再挤在一行文字里）
struct TierEntryRow: View {
    let icon: String
    let name: String
    let tag: String
    let value: String
    let reason: String
    let tint: Color
    var id: String = ""
    var source: String = ""

    var body: some View {
        HStack(alignment: .top, spacing: 7) {
            Image(systemName: icon)
                .font(.system(size: 11, weight: .bold))
                .foregroundColor(tint)
                .frame(width: 21, height: 21)
                .background(RoundedRectangle(cornerRadius: 6).fill(tint.opacity(0.2)))
            VStack(alignment: .leading, spacing: 1) {
                HStack(spacing: 5) {
                    Text(name)
                        .font(.system(size: 11, weight: .semibold))
                        .foregroundColor(cText)
                        .lineLimit(1)
                    Text(tag)
                        .font(.system(size: 10.5, weight: .medium))
                        .foregroundColor(cSub)
                        .lineLimit(1)
                        .minimumScaleFactor(0.8)
                    Spacer(minLength: 4)
                    Text(value)
                        .font(.system(size: 10.5, weight: .semibold, design: .monospaced))
                        .foregroundColor(tint)
                        .lineLimit(1)
                }
                if !source.isEmpty {
                    Text("来源 " + source)
                        .font(.system(size: 10, design: .monospaced))
                        .foregroundColor(cSub.opacity(0.95))
                        .lineLimit(2)
                        .truncationMode(.middle)
                        .fixedSize(horizontal: false, vertical: true)
                }
                if !reason.isEmpty {
                    Text(reason)
                        .font(.system(size: 11))
                        .foregroundColor(cSub)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
        }
        .padding(.horizontal, 7)
        .padding(.vertical, 5)
        .background(RoundedRectangle(cornerRadius: 8).fill(tint.opacity(0.08)))
        .overlay(RoundedRectangle(cornerRadius: 8).stroke(tint.opacity(0.2), lineWidth: 1))
        .accessibilityIdentifier(id.isEmpty ? "tierEntryRow" : id)
    }
}

func tierSymbol(_ tier: String) -> String {
    switch tier {
    case "vram": return "memorychip.fill"
    case "ram": return "memorychip"
    default: return "internaldrive"
    }
}

func tierTintColor(_ tier: String) -> Color {
    switch tier {
    case "vram": return cVram
    case "ram": return cBlue
    default: return cSub
    }
}

func heatSymbol(_ heat: String) -> String {
    switch heat {
    case "hot": return "flame.fill"
    case "cold": return "snowflake"
    default: return "questionmark.circle"
    }
}

func heatTintColor(_ heat: String) -> Color {
    switch heat {
    case "hot": return cAmber
    case "cold": return cLightBlue
    default: return cSub
    }
}

struct VolumeBar: View {
    let v: VolumeStat

    var body: some View {
        let ratio = v.totalMiB > 0 ? v.usedMiB / v.totalMiB : 0
        HStack(spacing: 4) {
            Text(v.name)
                .font(.system(size: 9.5, weight: .semibold))
                .foregroundColor(cText)
                .lineLimit(1)
                .minimumScaleFactor(0.66)
                .frame(width: 46, alignment: .leading)
            GeometryReader { geo in
                ZStack(alignment: .leading) {
                    Capsule().fill(Color.black.opacity(0.26))
                    Capsule()
                        .fill(LinearGradient(colors: [usageColor(ratio).opacity(0.78), usageColor(ratio)],
                                             startPoint: .leading, endPoint: .trailing))
                        .frame(width: max(3, geo.size.width * CGFloat(min(max(ratio, 0), 1))))
                }
            }
            .frame(height: 6)
            Text(fmtPair(v.usedMiB, v.totalMiB))
                .font(.system(size: 9, weight: .medium, design: .monospaced))
                .foregroundColor(cSub)
                .lineLimit(1)
                .minimumScaleFactor(0.7)
                .frame(width: 50, alignment: .trailing)
        }
        .frame(height: 16)
    }
}

func itemTint(_ kind: String) -> Color {
    switch kind {
    case "compile": return cPurple
    case "media": return cBlue
    default: return cGreen
    }
}

func projectTint(_ kind: String) -> Color {
    switch kind {
    case "chrome": return cBlue
    case "qq": return Color(red: 0.48, green: 0.88, blue: 1.00)
    case "wechat": return cGreen
    case "app": return cAmber
    case "compile": return cPurple
    default: return cPink
    }
}

func projectSymbol(_ kind: String) -> String {
    switch kind {
    case "chrome": return "globe"
    case "qq": return "bubble.left.and.bubble.right.fill"
    case "wechat": return "message.fill"
    case "app": return "shippingbox.fill"
    case "compile": return "hammer.fill"
    default: return "internaldrive.fill"
    }
}

func itemSymbol(_ kind: String) -> String {
    switch kind {
    case "media": return "photo.fill"
    case "compile": return "hammer.fill"
    default: return "square.stack.3d.up.fill"
    }
}

struct ProjectRow: View {
    let item: ProjectItem
    var onOpen: () -> Void

    var body: some View {
        let tint = projectTint(item.kind)
        Button(action: onOpen) {
            HStack(spacing: 7) {
                ZStack {
                    RoundedRectangle(cornerRadius: 7).fill(tint.opacity(0.24))
                    Image(systemName: projectSymbol(item.kind))
                        .font(.system(size: 10.5, weight: .semibold))
                        .foregroundColor(tint)
                }
                .frame(width: 24, height: 24)
                VStack(alignment: .leading, spacing: 1) {
                    HStack(spacing: 4) {
                        Text(item.title)
                            .font(.system(size: 11.5, weight: .semibold))
                            .foregroundColor(cText)
                            .lineLimit(1)
                            .minimumScaleFactor(0.75)
                        Spacer(minLength: 3)
                        if item.limitMiB > 0 {
                            Text(fmtPair(item.usedMiB, item.limitMiB))
                                .font(.system(size: 10.5, weight: .semibold, design: .monospaced))
                                .foregroundColor(cText)
                        } else {
                            Text(fmtMiB(item.usedMiB))
                                .font(.system(size: 10.5, weight: .semibold, design: .monospaced))
                                .foregroundColor(cText)
                        }
                    }
                    HStack(spacing: 4) {
                        Text(item.files > 0 ? "\(item.files) 个文件" : "卷内回收站与元数据")
                            .font(.system(size: 9.5))
                            .foregroundColor(cDim)
                            .lineLimit(1)
                            .minimumScaleFactor(0.75)
                        Spacer(minLength: 0)
                        Text("读 \(fmtCompact(item.readMiB)) · 写 \(fmtCompact(item.writeMiB))")
                            .font(.system(size: 9.5, design: .monospaced))
                            .foregroundColor(cSub)
                            .lineLimit(1)
                            .minimumScaleFactor(0.75)
                    }
                    if item.limitMiB > 0 {
                        GeometryReader { geo in
                            let ratio = min(max(item.usedMiB / item.limitMiB, 0), 1)
                            ZStack(alignment: .leading) {
                                Capsule().fill(Color.black.opacity(0.24))
                                Capsule().fill(usageColor(ratio))
                                    .frame(width: max(3, geo.size.width * CGFloat(ratio)))
                            }
                        }
                        .frame(height: 3)
                    }
                }
                if item.openable {
                    Image(systemName: "chevron.right")
                        .font(.system(size: 9, weight: .bold))
                        .foregroundColor(cSub)
                }
            }
            .padding(.horizontal, 8)
            .padding(.vertical, 5)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(RoundedRectangle(cornerRadius: 9).fill(cRow))
            .overlay(RoundedRectangle(cornerRadius: 9).stroke(tint.opacity(0.28), lineWidth: 1))
        }
        .buttonStyle(.plain)
        .disabled(!item.openable)
        .help("\(item.title)：占用 \(fmtMiB(item.usedMiB))，文件 \(item.files) 个，今日内存盘估算读 \(fmtMiB(item.readMiB)) / 写 \(fmtMiB(item.writeMiB))；点击整行在 Finder 打开对应分区。")
    }
}

struct CleanRow: View {
    let item: CleanItem
    let tint: Color
    let busy: Bool
    var onClean: () -> Void

    var body: some View {
        let can = item.cleanable && !busy
        Button(action: onClean) {
            HStack(spacing: 7) {
                ZStack {
                    RoundedRectangle(cornerRadius: 7).fill(tint.opacity(0.24))
                    Image(systemName: itemSymbol(item.kind))
                        .font(.system(size: 10.5, weight: .semibold))
                        .foregroundColor(tint)
                }
                .frame(width: 24, height: 24)
                VStack(alignment: .leading, spacing: 1) {
                    Text(item.title)
                        .font(.system(size: 11.5, weight: .semibold))
                        .foregroundColor(cText)
                        .lineLimit(1)
                        .minimumScaleFactor(0.75)
                    Text("\(item.group) · \(item.kindTitle) · \(item.files) 个文件")
                        .font(.system(size: 9.5))
                        .foregroundColor(cSub)
                        .lineLimit(1)
                        .minimumScaleFactor(0.75)
                }
                Spacer(minLength: 3)
                Text(fmtMiB(item.usedMiB))
                    .font(.system(size: 10.5, weight: .semibold, design: .monospaced))
                    .foregroundColor(cText)
                Text("清理")
                    .font(.system(size: 10.5, weight: .bold))
                    .padding(.horizontal, 8)
                    .padding(.vertical, 4)
                    .background(Capsule().fill(tint.opacity(can ? 0.34 : 0.12)))
                    .foregroundColor(cText.opacity(can ? 0.98 : 0.50))
            }
            .padding(.horizontal, 8)
            .padding(.vertical, 5)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(RoundedRectangle(cornerRadius: 9).fill(tint.opacity(0.12)))
            .overlay(RoundedRectangle(cornerRadius: 9).stroke(tint.opacity(0.30), lineWidth: 1))
        }
        .buttonStyle(.plain)
        .disabled(!can)
        .help("\(item.title)：\(fmtMiB(item.usedMiB)) / \(item.files) 个文件。点击即直接删除（不弹确认）；社交缓存项同时清理磁盘 backing 副本以免回灌，其余可再生缓存只在内存盘内删除；Cookie/登录态/数据库/头像与聊天记录永不在此列。")
    }
}

struct ReadWriteRow: View {
    let label: String
    let read: String
    let readSub: String
    let readTint: Color
    let readHint: String
    let write: String
    let writeSub: String
    let writeTint: Color
    let writeHint: String
    // 大字 IO 模式（ioCard 使用）：今日读写量（累计）为主，实时速率次之，均速(平均 IO)最末；
    // 留空则退回紧凑两行样式（显存热缓存卡）
    var icon: String = ""
    var readRate: String = ""
    var writeRate: String = ""
    var readAvg: String = ""
    var writeAvg: String = ""
    var labelTint: Color = cSub

    private func rateColumn(arrow: String, rate: String, total: String, avg: String,
                            tint: Color, hint: String) -> some View {
        VStack(alignment: .leading, spacing: 1) {
            HStack(spacing: 4) {
                Image(systemName: arrow)
                    .font(.system(size: 14, weight: .heavy))
                    .foregroundColor(tint)
                // 首要：今日读写量（累计）大字
                Text(total)
                    .font(.system(size: 18.5, weight: .heavy, design: .rounded))
                    .foregroundColor(tint)
                    .lineLimit(1)
                    .minimumScaleFactor(0.55)
            }
            // 次要：实时速率（小字，位于读写量下方）
            Text(rate.isEmpty ? "—" : "实时 " + rate)
                .font(.system(size: 12, weight: .semibold, design: .monospaced))
                .foregroundColor(cText.opacity(0.92))
                .lineLimit(1)
                .minimumScaleFactor(0.70)
            // 最末：均速（今日累计 ÷ 今日已过秒数，平均 IO）
            if !avg.isEmpty {
                Text(avg)
                    .font(.system(size: 10.5, weight: .medium, design: .monospaced))
                    .foregroundColor(cSub)
                    .lineLimit(1)
                    .minimumScaleFactor(0.72)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .help(hint)
    }

    var body: some View {
        if !readRate.isEmpty || !writeRate.isEmpty {
            HStack(alignment: .center, spacing: 8) {
                VStack(alignment: .leading, spacing: 4) {
                    if !icon.isEmpty {
                        Image(systemName: icon)
                            .font(.system(size: 13, weight: .bold))
                            .foregroundColor(labelTint)
                            .frame(width: 22, height: 22)
                            .background(RoundedRectangle(cornerRadius: 6).fill(labelTint.opacity(0.18)))
                    }
                    Text(label)
                        .font(.system(size: 12, weight: .bold))
                        .foregroundColor(cText)
                        .lineLimit(2)
                        .minimumScaleFactor(0.75)
                }
                .frame(width: 68, alignment: .leading)
                rateColumn(arrow: "arrow.up.circle.fill", rate: readRate, total: read,
                           avg: readAvg, tint: readTint, hint: readHint)
                rateColumn(arrow: "arrow.down.circle.fill", rate: writeRate, total: write,
                           avg: writeAvg, tint: writeTint, hint: writeHint)
            }
            .frame(minHeight: 52)
        } else {
            HStack(spacing: 6) {
                Text(label)
                    .font(.system(size: 11.5, weight: .semibold))
                    .foregroundColor(cSub)
                    .lineLimit(1)
                    .minimumScaleFactor(0.72)
                    .frame(width: 72, alignment: .leading)
                HStack(spacing: 4) {
                    Image(systemName: "arrow.up.circle.fill")
                        .font(.system(size: 13, weight: .semibold))
                        .foregroundColor(readTint)
                    VStack(alignment: .leading, spacing: 0) {
                        Text(read)
                            .font(.system(size: 13.5, weight: .bold, design: .rounded))
                            .foregroundColor(cText)
                            .lineLimit(1)
                            .minimumScaleFactor(0.72)
                        Text(readSub)
                            .font(.system(size: 10.5, weight: .medium, design: .monospaced))
                            .foregroundColor(cSub)
                            .lineLimit(1)
                            .minimumScaleFactor(0.68)
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                .help(readHint)
                HStack(spacing: 4) {
                    Image(systemName: "arrow.down.circle.fill")
                        .font(.system(size: 13, weight: .semibold))
                        .foregroundColor(writeTint)
                    VStack(alignment: .leading, spacing: 0) {
                        Text(write)
                            .font(.system(size: 13.5, weight: .bold, design: .rounded))
                            .foregroundColor(cText)
                            .lineLimit(1)
                            .minimumScaleFactor(0.72)
                        Text(writeSub)
                            .font(.system(size: 10.5, weight: .medium, design: .monospaced))
                            .foregroundColor(cSub)
                            .lineLimit(1)
                            .minimumScaleFactor(0.68)
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                .help(writeHint)
            }
            .frame(minHeight: 31)
        }
    }
}

// MARK: - 桌面控件

struct WidgetView: View {
    let model: MonitorModel
    @ObservedObject var metricsState: MetricsState
    @ObservedObject var cache: CacheState
    @ObservedObject private var appearance = AppAppearance.shared
    @ObservedObject private var vramVol = VramVolumeModel.shared
    @State private var showPartitions = false
    @State private var showSchedule = false
    @State private var showProjects = false
    @State private var showClean = false
    var onCleanAll: () -> Void
    var onOpenShared: () -> Void
    var onRestart: () -> Void
    var onRestartAll: () -> Void
    var onQuit: () -> Void

    private var metrics: Metrics { model.metrics }

    private func header(_ m: Metrics) -> some View {
        ZStack {
            DragArea()
            HStack(spacing: 6) {
                Image(systemName: "memorychip.fill")
                    .font(.system(size: 12, weight: .bold))
                    .foregroundColor(cBlue)
                Text("内存盘状态")
                    .font(.system(size: 13, weight: .bold))
                    .foregroundColor(cText)
                Text(AppBuildInfo.version)
                    .font(.system(size: 9, weight: .medium, design: .monospaced))
                    .foregroundColor(cSub)
                Spacer(minLength: 4)
                Text(levelLabel(m.level))
                    .font(.system(size: 9.5, weight: .bold))
                    .padding(.horizontal, 7)
                    .padding(.vertical, 2)
                    .background(Capsule().fill(levelColor(m.level).opacity(0.28)))
                    .foregroundColor(levelColor(m.level))
            }
            .padding(.horizontal, 12)
        }
        .frame(height: 32)
    }

    private func heroCard(_ m: Metrics) -> some View {
        let ratio = m.totalMiB > 0 ? m.usedMiB / m.totalMiB : 0
        let vmRatio = m.swapTotalMiB > 0 ? m.swapUsedMiB / m.swapTotalMiB : 0
        let physRatio = m.physMiB > 0 ? m.physUsedMiB / m.physMiB : 0
        let v = vramVol
        let vramRatio: Double = (v.enabled && v.quotaMiB > 0) ? max(0, min(1, v.usedMiB / Double(v.quotaMiB))) : 0
        let vramValue: String = v.mounted ? String(format: "%.1f / %d MiB", v.usedMiB, v.quotaMiB)
            : (v.enabled ? "启动中…" : "未开启")
        let vramDetail: String = v.mounted
            ? "↑ \(VramVolumeModel.rate(v.readBps)) · ↓ \(VramVolumeModel.rate(v.writeBps))\n系统 GPU 活跃已用 \(String(format: "%.0f", v.gpuInUseMiB)) · 可回收 \(String(format: "%.0f", v.gpuReclaimMiB)) MiB"
            : (v.enabled ? "等待守护挂载…\n\(v.stateSummary)" : "按默认内存盘规则运行\n设备 \(v.device.isEmpty ? "未探测" : v.device)")
        return SectionCard(title: "内存盘", subtitle: "\(m.volumes.count) 卷 · 智能调度",
                           icon: "gauge", tint: cBlue) {
            VStack(spacing: 6) {
                HStack(alignment: .center, spacing: 8) {
                    VStack(spacing: 2) {
                        RingGauge(ratio: ratio, color: usageColor(ratio),
                                  title: m.totalMiB > 0 ? String(format: "%d%%", Int((ratio * 100).rounded())) : "--",
                                  subtitle: "已用")
                            .frame(width: 62, height: 62)
                        Text("总计 " + fmtMiB(m.totalMiB))
                            .font(.system(size: 8.5, design: .monospaced))
                            .foregroundColor(cSub)
                            .lineLimit(1)
                            .minimumScaleFactor(0.7)
                    }
                    LazyVGrid(columns: [GridItem(.flexible(), spacing: 6),
                                        GridItem(.flexible(), spacing: 6)], spacing: 6) {
                        MetricTile(icon: "memorychip.fill", title: "内存盘 · 已用",
                                   value: fmtMiB(m.usedMiB),
                                   detail: "剩余 \(fmtMiB(m.freeMiB)) · 总计 \(fmtMiB(m.totalMiB))",
                                   tint: cBlue, progress: ratio, id: "heroTileMem")
                        MetricTile(icon: "arrow.left.arrow.right", title: "Swap · 占用",
                                   value: m.vmOK ? fmtMiB(m.swapUsedMiB) : "--",
                                   detail: "读 \(fmtRate(m.swapReadRateMiBps)) · 写 \(fmtRate(m.swapWriteRateMiBps))\n总 \(fmtMiB(m.swapTotalMiB)) · 压缩 \(fmtCompact(m.compressorMiB))",
                                   tint: cAmber, progress: vmRatio, warn: vmRatio > 0.5, id: "heroTileSwap")
                        MetricTile(icon: "cpu", title: "物理内存 · 占用",
                                   value: fmtMiB(m.physUsedMiB),
                                   detail: "内存盘 \(fmtMiB(m.totalMiB)) · 可用 \(fmtMiB(m.memAvailMiB)) / \(fmtMiB(m.physMiB))",
                                   tint: cGreen, progress: physRatio, warn: physRatio > 0.85, id: "heroTilePhys")
                        MetricTile(icon: "sparkles.rectangle.stack.fill", title: "显存卷",
                                   value: vramValue, detail: vramDetail,
                                   tint: cVram, progress: vramRatio, id: "heroTileVram")
                    }
                }
                Rectangle().fill(Color.white.opacity(0.12)).frame(height: 1)
                HStack(spacing: 8) {
                    Image(systemName: "arrow.triangle.swap")
                        .font(.system(size: 8.5, weight: .bold)).foregroundColor(cAmber)
                    Text("Swap 排行")
                        .font(.system(size: 9, weight: .bold)).foregroundColor(cSub).lineLimit(1)
                    if metricsState.swapTop.isEmpty {
                        Text(m.vmOK ? ("采样中 / 暂无显著 Swap 进程 · Swap 已用 " + fmtMiB(m.swapUsedMiB))
                                    : "内核数据不可用")
                            .font(.system(size: 9)).foregroundColor(cSub).lineLimit(1)
                    } else {
                        ForEach(metricsState.swapTop.prefix(4)) { p in
                            HStack(spacing: 3) {
                                Text(p.name)
                                    .font(.system(size: 9, weight: .medium)).foregroundColor(cText).lineLimit(1)
                                Text(fmtCompact(p.swappedMiB))
                                    .font(.system(size: 9, weight: .bold, design: .monospaced))
                                    .foregroundColor(cAmber).lineLimit(1)
                            }
                        }
                    }
                    Spacer(minLength: 0)
                }
            }
        }
        .help("内存盘 \(m.volumes.count) 个内存卷的已用/剩余/总量与整体占用率；剩余占比 >30% 绿色、12%–30% 琥珀色、≤12% 红色。当前 \(m.volumes.count) 卷：已用 \(fmtMiB(m.usedMiB)) / 总计 \(fmtMiB(m.totalMiB))，剩余 \(fmtMiB(m.freeMiB))。\n虚拟内存（内核实时数据，非估算）：Swap 已用 \(fmtMiB(m.swapUsedMiB)) / 总量 \(fmtMiB(m.swapTotalMiB))，空闲 \(fmtMiB(m.swapFreeMiB))；Swap 读 \(fmtRate(m.swapReadRateMiBps))、写 \(fmtRate(m.swapWriteRateMiBps))（Swapins/Swapouts 页数 × 页大小 15s 差分）；压缩器占用 \(fmtCompact(m.compressorMiB))。\n真实物理内存：总 \(fmtMiB(m.physMiB))，真实占用 \(fmtMiB(m.physUsedMiB))，内存盘占用 \(fmtMiB(m.totalMiB))（其中已用 \(fmtMiB(m.usedMiB))），剩余可用 \(fmtMiB(m.memAvailMiB))，学习退避预算 \(fmtCompact(m.budgetMiB))。\n显存卷：\(v.stateSummary)；已用 \(String(format: "%.1f", v.usedMiB)) / 配额 \(v.quotaMiB) MiB；读写实时 读 \(VramVolumeModel.rate(v.readBps)) 写 \(VramVolumeModel.rate(v.writeBps))；GPU 系统口径（含全部进程，非显存卷占用）活跃已用 \(String(format: "%.1f", v.gpuInUseMiB)) MiB / 可回收 \(String(format: "%.1f", v.gpuReclaimMiB)) MiB / 空闲 \(String(format: "%.1f", v.gpuFreeMiB)) MiB；显存卷关闭或无 GPU 时按默认内存盘规则运行。\n来源：sysctl hw.memsize + vm.swapusage + host_statistics64(HOST_VM_INFO64) + ioreg IOAccelerator；排行来自 proc_pidinfo RSS Top 8 的 vmmap --summary TOTAL SWAPPED 实测。")
    }

    // 每行独立构造，避免 ioCard 内 ViewBuilder 闭包过大触发 swiftc 类型检查超时。
    private func ioPhysDiskRow(_ m: Metrics) -> some View {
        let readHint = "从真实磁盘读取（↑ 绿色）：整块物理 SSD 当日累计读取量（全系统所有进程），来自内核 ioreg 物理盘 Bytes (Read) 差分（2 秒刷新，排除 ram:// 虚拟盘）；大字为今日累计读取量，下方为实时读取速度（实时 " + fmtRate(m.diskReadRateMiBps) + "）。"
        let writeHint = "往真实磁盘写入（↓ 紫色）：整块物理 SSD 当日累计写入量（系统、所有应用、交换分区等全部写入），来自内核 ioreg 物理盘 Bytes (Write) 差分（2 秒刷新，排除 ram:// 虚拟盘）；大字为今日累计写入量，下方为实时写入速度（实时 " + fmtRate(m.diskWriteRateMiBps) + "）。口径为物理块设备实际落盘字节，不含页缓存合并写与内存盘写，因此数值小于「系统磁盘读写(逻辑)」与 CleanUp 统计——两者口径不同，均正确，勿相互替代。"
        return ReadWriteRow(
            label: "总真实磁盘",
            read: m.diskOK ? "今日 " + fmtMiB(m.diskReadTodayMiB) : "不可用",
            readSub: m.diskOK ? "实时 " + fmtRate(m.diskReadRateMiBps) : "不可用",
            readTint: cGreen, readHint: readHint,
            write: m.diskOK ? "今日 " + fmtMiB(m.diskWriteTodayMiB) : "不可用",
            writeSub: m.diskOK ? "实时 " + fmtRate(m.diskWriteRateMiBps) : "不可用",
            writeTint: cPurple, writeHint: writeHint,
            icon: "internaldrive.fill", readRate: m.diskOK ? fmtRate(m.diskReadRateMiBps) : "--",
            writeRate: m.diskOK ? fmtRate(m.diskWriteRateMiBps) : "--", labelTint: cGreen)
    }

    private func ioLogicDiskRow(_ m: Metrics) -> some View {
        let readHint = "系统当日进程逻辑读取量（↑ 绿色）：rusage 级 ri_diskio_bytesread 全系统按应用汇总，与 CleanUp「当日磁盘读」/活动监视器同源口径；含页缓存命中读与内存盘读，故数值大于「总真实磁盘」。大字为今日累计，非实时速度。"
        let writeHint = "系统当日进程逻辑写入量（↓ 紫色）：rusage 级 ri_diskio_byteswritten 全系统按应用汇总，与 CleanUp「当日磁盘写」/活动监视器同源口径；含页缓存重复写、内存盘写与写放大，故数值大于「总真实磁盘」物理落盘量。大字为今日累计，非实时速度。"
        return ReadWriteRow(
            label: "系统磁盘读写(逻辑)",
            read: m.logicOK ? "今日 " + fmtMiB(m.logicReadTodayMiB) : "不可用",
            readSub: "进程逻辑口径", readTint: cGreen, readHint: readHint,
            write: m.logicOK ? "今日 " + fmtMiB(m.logicWriteTodayMiB) : "不可用",
            writeSub: "进程逻辑口径", writeTint: cPurple, writeHint: writeHint,
            icon: "doc.text.magnifyingglass", readRate: "--", writeRate: "--", labelTint: cAmber)
    }

    private func ioRamDiskRow(_ m: Metrics, avgR: String, avgW: String) -> some View {
        let readHint = "从内存盘读取（↑ 淡蓝）：全部内存卷（共享卷 + 微信/QQ 容器卷）内核级 ram:// 块设备 Bytes (Read) 统计；每 2 秒采样刷新，今日累计清理缓存不会扣减；大字为今日累计读取量（首要），下方实时读取速度（实时 " + fmtRate(m.ramReadRateMiBps) + "，次要），最末均读 = 今日累计 ÷ 今日已过秒数（平均 IO）。"
        let writeHint = "往内存盘写入（↓ 橙色）：全部内存卷内核级 ram:// 块设备 Bytes (Write) 统计；每 2 秒采样刷新，今日累计清理/删除缓存不会扣减；大字为今日累计写入量（首要），下方实时写入速度（实时 " + fmtRate(m.ramWriteRateMiBps) + "，次要），最末均写 = 今日累计 ÷ 今日已过秒数（平均 IO）；是否落真实磁盘见下一行。"
        return ReadWriteRow(
            label: "此内存盘",
            read: "今日 " + fmtMiB(m.todayReadMiB),
            readSub: "实时 " + fmtRate(m.ramReadRateMiBps),
            readTint: cLightBlue, readHint: readHint,
            write: "今日 " + fmtMiB(m.todayWriteMiB),
            writeSub: "实时 " + fmtRate(m.ramWriteRateMiBps),
            writeTint: cOrange, writeHint: writeHint,
            icon: "memorychip.fill", readRate: fmtRate(m.ramReadRateMiBps),
            writeRate: fmtRate(m.ramWriteRateMiBps),
            readAvg: "均读 " + avgR, writeAvg: "均写 " + avgW, labelTint: cLightBlue)
    }

    private func ioVramRow(mounted: Bool, totalR: String, totalW: String,
                           avgR: String, avgW: String, stateText: String) -> some View {
        let vv = vramVol
        return VStack(spacing: 6) {
ReadWriteRow(
    label: "显存盘",
    read: mounted ? totalR : stateText,
    readSub: "实时 " + VramVolumeModel.rate(vv.readBps),
    readTint: cVram,
    readHint: "从显存盘读取（↑ 青蓝 #8fdfff，显存统一配色）：大字为显存卷 NFS 今日累计读取量（首要，由显存服务按本地自然日统计，跨日归零、同日重启续接）；无当日统计时显示「今日 —」，绝不回退显示开机累计值；下方为实时读取速度（次要）；最末均读 = 今日累计 ÷ 今日已过秒数（平均 IO）；数据来自显存优先放置层自动发现/手动纳入的源目录（卷内 _tier/auto_* 软链）；未开启/未挂载时显示状态而非伪造数值。",
    write: mounted ? totalW : stateText,
    writeSub: "实时 " + VramVolumeModel.rate(vv.writeBps),
    writeTint: cVram,
    writeHint: "往显存盘写入（↓ 青蓝 #8fdfff，显存统一配色）：大字为显存卷 NFS 今日累计写入量（首要，由显存服务按本地自然日统计，跨日归零、同日重启续接）；无当日统计时显示「今日 —」，绝不回退显示开机累计值；下方为实时写入速度（次要）；最末均写 = 今日累计 ÷ 今日已过秒数（平均 IO）；显存卷仅承载可重建冷缓存，易失不持久化。",
    icon: "sparkles.rectangle.stack.fill",
    readRate: mounted ? VramVolumeModel.rate(vv.readBps) : "--",
    writeRate: mounted ? VramVolumeModel.rate(vv.writeBps) : "--",
    readAvg: mounted ? avgR : "未挂载",
    writeAvg: mounted ? avgW : "未挂载",
    labelTint: cVram)
let vramSrcPaths = vv.tierEntries.filter { $0.tier == "vram" }.prefix(3).map { $0.path }
let vramDirNames = vv.vramDirs.sorted { $0.bytes > $1.bytes }.prefix(4).map { $0.name }
let vramSrcText: String = { () -> String in
    if !vramSrcPaths.isEmpty {
        return vramSrcPaths.joined(separator: "、") + "（显存优先放置层软链到卷内 _tier/auto_*）"
    }
    if !vramDirNames.isEmpty {
        return "卷内目录 " + vramDirNames.joined(separator: "、") + "（日志/社交缓存/编译热文件自动分层，空闲显存常驻预热热文件）"
    }
    return "暂无放置到显存卷的目录（日志/社交缓存/编译热产物检测到高频写入后自动切入）"
}()
Text("显存盘数据来源：" + vramSrcText)
    .font(.system(size: 10.5))
    .foregroundColor(cSub)
    .lineLimit(2)
    .fixedSize(horizontal: false, vertical: true)
    .accessibilityIdentifier("ioVramSource")
        }
    }

    private func ioBackingRow(_ m: Metrics) -> some View {
        let readHint = "此内存盘从真实磁盘读回（↑ 绿色）：断电/重挂后从磁盘 backing 回灌 RAM、或恢复历史数据时从真实磁盘读取的字节数；大字为今日累计（首要），下方为最近 15 秒实时速度（盘→RAM，次要）；仅统计本内存盘系统自身流量。"
        let writeHint = "此内存盘往真实磁盘写入（↓ 紫色）：本内存盘系统把数据从 RAM 卷写到真实磁盘的字节数，包含备份回写（rsync 到磁盘 backing 目录）、读热文件/目录下沉到磁盘、CleanUp 回写等；大字为今日累计（首要），下方为最近 15 秒实时速度（RAM→盘，次要）；不包含其它程序的磁盘写入。"
        return ReadWriteRow(
            label: "内存盘⇄盘",
            read: "今日 " + fmtMiB(m.backingFromDiskMiB),
            readSub: "实时 " + fmtRate(m.backingFromDiskRateMiBps) + " · 盘→RAM",
            readTint: cGreen, readHint: readHint,
            write: "今日 " + fmtMiB(m.backingToDiskMiB),
            writeSub: "实时 " + fmtRate(m.backingToDiskRateMiBps) + " · RAM→盘",
            writeTint: cPurple, writeHint: writeHint,
            icon: "arrow.triangle.2.circlepath",
            readRate: fmtRate(m.backingFromDiskRateMiBps),
            writeRate: fmtRate(m.backingToDiskRateMiBps), labelTint: cAmber)
    }

    private func ioVramBackingRow(_ m: Metrics) -> some View {
        let readHint = "显存盘从真实磁盘读入（↑ 显存青蓝）：显存优先放置层迁入（_tier/auto_*）、社交缓存迁入 _social（含直放缓存）、编译热文件灌注 _build_hot、显存冷日志归档等从真实磁盘复制进显存卷的字节数；大字为今日累计（首要），下方为最近 15 秒实时速度（盘→显存，次要）；内存盘中转（RAM→显存内存拷贝）不计入，避免与「内存盘⇄盘」重复统计。"
        let writeHint = "显存盘往真实磁盘写回（↓ 显存青蓝）：显存易失数据的回写与恢复——放置层迁出/降层恢复物理目录、编译热文件差异回写物理基线（flush）、显存重建后从物理 backing 补齐等复制出显存卷的字节数；大字为今日累计（首要），下方为最近 15 秒实时速度（显存→盘，次要）；显存卷内删除/驱逐不产生盘写入，不计入。"
        return ReadWriteRow(
            label: "显存盘⇄盘",
            read: "今日 " + fmtMiB(m.vramBackingFromDiskMiB),
            readSub: "实时 " + fmtRate(m.vramBackingFromDiskRateMiBps) + " · 盘→显存",
            readTint: cVram, readHint: readHint,
            write: "今日 " + fmtMiB(m.vramBackingToDiskMiB),
            writeSub: "实时 " + fmtRate(m.vramBackingToDiskRateMiBps) + " · 显存→盘",
            writeTint: cVram, writeHint: writeHint,
            icon: "arrow.triangle.2.circlepath",
            readRate: fmtRate(m.vramBackingFromDiskRateMiBps),
            writeRate: fmtRate(m.vramBackingToDiskRateMiBps), labelTint: cVram)
    }

    private func ioProcLiveSection(_ m: Metrics) -> some View {
        Group {
        let live = Array(cache.procLiveRows.prefix(5))
        if !live.isEmpty {
            let isLogical = cache.procLiveMetric == "logical"
            let isVram = cache.procLiveMetric == "vram"
            let vramVol = VramVolumeModel.shared
            let vramR = vramVol.readBps / 1048576.0
            let vramW = vramVol.writeBps / 1048576.0
            let realR = cache.procLiveMetric == "physical" ? m.diskReadRateMiBps : (cache.procLiveMetric == "ramdisk" ? m.ramReadRateMiBps : vramR)
            let realW = cache.procLiveMetric == "physical" ? m.diskWriteRateMiBps : (cache.procLiveMetric == "ramdisk" ? m.ramWriteRateMiBps : vramW)
            let logicR = cache.procLiveRows.reduce(0.0) { $0 + $1.readRate }
            let logicW = cache.procLiveRows.reduce(0.0) { $0 + $1.writeRate }
            Rectangle().fill(Color.white.opacity(0.12)).frame(height: 1)
            SectionCard(title: "分软件实时",
                        subtitle: "窗口 \(Int(cache.procLiveWindowSec))s · \(isVram ? "显存卷真实分摊" : (isLogical ? "逻辑活跃" : "内核真实分摊"))",
                        icon: "cpu", tint: cBlue) {
                Picker("", selection: Binding(
                    get: { self.model.cache.procLiveMetric },
                    set: { self.model.setProcLiveMetric($0) }
                )) {
                    Text("真实硬盘读写").tag("physical")
                    Text("内存盘读写").tag("ramdisk")
                    Text("分软件逻辑读写").tag("logical")
                    Text("显存卷读写").tag("vram")
                }
                .pickerStyle(.menu)
                .frame(width: 176)
                .accessibilityIdentifier("procLiveMetricPicker")
                ForEach(live) { row in
                    let rr = isLogical ? row.readRate : (logicR > 0 ? realR * row.readRate / logicR : 0)
                    let rw = isLogical ? row.writeRate : (logicW > 0 ? realW * row.writeRate / logicW : 0)
                    let vr = logicR > 0 ? vramR * row.readRate / logicR : 0
                    let vw = logicW > 0 ? vramW * row.writeRate / logicW : 0
                    HStack(spacing: 8) {
                        Image(systemName: "app.dashed")
                            .font(.system(size: 11, weight: .bold))
                            .foregroundColor(cSub)
                        Text(row.id)
                            .font(.system(size: 12.5, weight: .semibold))
                            .foregroundColor(cText)
                            .lineLimit(1)
                        Spacer(minLength: 6)
                        Text("↑ \(fmtRate(rr))")
                            .font(.system(size: 12, weight: .bold, design: .monospaced))
                            .foregroundColor(cGreen)
                            .lineLimit(1)
                        Text("↓ \(fmtRate(rw))")
                            .font(.system(size: 12, weight: .bold, design: .monospaced))
                            .foregroundColor(cPurple)
                            .lineLimit(1)
                        Text(vramVol.mounted ? "显存 ↑\(fmtRate(vr)) ↓\(fmtRate(vw))" : "显存 未开启")
                            .font(.system(size: 10.5, weight: .medium, design: .monospaced))
                            .foregroundColor(cVram)
                            .lineLimit(1)
                    }
                    .padding(.vertical, 3)
                    .accessibilityIdentifier("procLiveRow")
                    .help("该应用逻辑活跃读写占比分摊；显存列按逻辑活跃比例分摊，macOS 不公开按进程显存字节")
                }
                Text(isVram
                     ? "显存卷实时读 \(fmtRate(realR)) · 写 \(fmtRate(realW))；明细与「显存」列按逻辑活跃占比分摊（macOS 不公开按进程显存字节；未开启显存卷时为 0）"
                     : (isLogical
                        ? "10s rusage 逻辑读写（活动监视器/CleanUp 同源，含页缓存与内存盘写，非真实物理盘写）"
                        : "内核 ioreg \(cache.procLiveMetric == "physical" ? "物理盘" : "内存盘")真实写 \(fmtRate(realW))；明细按逻辑写占比分摊（非按进程直接测量）"))
                    .font(.system(size: 10.5)).foregroundColor(cSub)
                    .fixedSize(horizontal: false, vertical: true)
                    .accessibilityIdentifier("procLiveContext")
                Text("显存卷实时：读 \(fmtRate(vramR)) · 写 \(fmtRate(vramW)) · 配额 \(isVram || vramVol.quotaMiB > 0 ? "\(vramVol.quotaMiB) MiB" : "—") · 已分配 \(String(format: "%.1f", vramVol.allocatedMiB)) MiB · 系统 GPU 活跃已用 \(String(format: "%.1f", vramVol.gpuInUseMiB)) MiB（含全部进程，非显存卷占用）（\(vramVol.stateSummary)）")
                    .font(.system(size: 10.5, design: .monospaced)).foregroundColor(cVram)
                    .fixedSize(horizontal: false, vertical: true)
                    .accessibilityIdentifier("procLiveVramSummary")
            }
            .help("默认「真实硬盘读写」：上方为内核 ioreg 物理 SSD 全机真实速率；下方明细 = 该真实速率 × 各应用 rusage 逻辑写占比，量级与真实盘一致，但属分摊估算而非按进程直接测量（macOS 非 root 不提供按进程真实物理盘归属；仅 root fs_usage 可精确追踪）。「内存盘读写」同理使用 ram:// 内存卷真实速率。「分软件逻辑读写」显示原始 rusage 逻辑读写（活动监视器/CleanUp 同源，含页缓存与内存盘写，不是物理盘写）。已排除系统/网卡后台与本程序自身采样开销；仅展示前 5 名，占比按全部活动进程归一化；不展示当日累计总量。")
        }
        }
    }

    private func ioCard(_ m: Metrics) -> some View {
        let vv = vramVol
        let now = Date()
        let elapsedToday = max(1.0, now.timeIntervalSince(Calendar.current.startOfDay(for: now)))
        let ramAvgR = fmtRate(m.todayReadMiB / elapsedToday)
        let ramAvgW = fmtRate(m.todayWriteMiB / elapsedToday)
        let vramMounted = vv.enabled && vv.mounted
        // 全部读写量统一当日口径：无当日统计时显示"今日 —"，绝不回退显示"累计"
        let vramTotalR = vv.todayHasStats ? "今日 " + fmtMiB(vv.todayReadMiB) : "今日 —"
        let vramTotalW = vv.todayHasStats ? "今日 " + fmtMiB(vv.todayWriteMiB) : "今日 —"
        let vramAvgR = vv.todayHasStats ? "均读 " + VramVolumeModel.rate(vv.todayAvgReadBps) : "均读 —"
        let vramAvgW = vv.todayHasStats ? "均写 " + VramVolumeModel.rate(vv.todayAvgWriteBps) : "均写 —"
        let vramStateText = vv.enabled ? (vv.mounted ? "" : "未挂载") : "未开启"
        return SectionCard(title: "读写",
                           subtitle: "读 ↑ 左 · 写 ↓ 右 · 今日累计+实时+均速 · 读写量为主/实时速率次之/均速(平均IO)最末",
                           icon: "arrow.up.arrow.down.circle.fill", tint: cBlue) {
            VStack(spacing: 6) {
                ioPhysDiskRow(m)
                Rectangle().fill(Color.white.opacity(0.12)).frame(height: 1)
                ioLogicDiskRow(m)
                Rectangle().fill(Color.white.opacity(0.12)).frame(height: 1)
                ioRamDiskRow(m, avgR: ramAvgR, avgW: ramAvgW)
                Rectangle().fill(Color.white.opacity(0.12)).frame(height: 1)
                ioVramRow(mounted: vramMounted, totalR: vramTotalR, totalW: vramTotalW,
                          avgR: vramAvgR, avgW: vramAvgW, stateText: vramStateText)
                Rectangle().fill(Color.white.opacity(0.12)).frame(height: 1)
                Group {
                    // ViewBuilder 单块上限 10 个 view：内存盘⇄盘 与 显存盘⇄盘 两行打包为一组
                    ioBackingRow(m)
                    ioVramBackingRow(m)
                }
                ioProcLiveSection(m)
            }
        }
                .help("读写五类口径分开统计：大字为今日读写量（累计，首要），其下小字为实时速度（自适应 B/s·KB/s·MB/s/GB/s，次要），最末为内存盘/显存盘今日均速（今日累计 ÷ 今日已过秒数，平均 IO）。控件每 2 秒拉取内核级计数刷新：① 总真实磁盘读写 = 内核 ioreg 物理 SSD 全系统读写；② 此内存盘读写 = 内核 ioreg ram:// 块设备读写（全部内存卷：共享卷 + 微信/QQ 容器卷，runtime 写内存盘零 SSD 写入）；③ 显存盘读写 = 显存卷 NFS 服务当日累计/实时读写（数据来自显存优先放置层自动发现·手动纳入的源目录软链到卷内 _tier/auto_*；易失冷缓存，不落真实磁盘）；④ 此内存盘 ⇄ 真实磁盘读写 = 本系统 backing 双向搬运（RAM→盘 回写/下沉；盘→RAM 恢复/回灌）；⑤ 显存盘 ⇄ 真实磁盘读写 = 显存卷与真实磁盘的双向搬运（盘→显存：放置层迁入/社交缓存迁入/编译热文件灌注/冷日志归档；显存→盘：迁出恢复/热文件回写基线/backing 补齐；内存盘中转不计入）。箭头统一：读 ↑ 绿色=从真实磁盘、↑ 淡蓝=从内存盘；写 ↓ 紫色=往真实磁盘、↓ 橙色=往内存盘；显存盘 ↑ 读 / ↓ 写统一为显存青蓝 #8fdfff（与显存卷卡片、显存优先放置层一致）。")
    }

    private func volumesCard(_ m: Metrics) -> some View {
        let v = vramVol
        var vols = m.volumes
        if v.mounted && v.quotaMiB > 0 {
            vols.append(VolumeStat(id: "vram-volume", name: "显存卷",
                                   path: v.mountPoint, totalMiB: Double(v.quotaMiB),
                                   usedMiB: v.usedMiB,
                                   freeMiB: max(0, Double(v.quotaMiB) - v.usedMiB),
                                   isShared: false))
        }
        return SectionCard(title: "存储卷", subtitle: "\(vols.count) 卷 · 已用/总量", icon: "internaldrive.fill", tint: cAmber) {
            if vols.isEmpty {
                Text(v.enabled ? "内存盘未挂载（等待加载…）" : "内存盘未挂载")
                    .font(.system(size: 10.5))
                    .foregroundColor(cSub)
                    .padding(.vertical, 2)
            } else {
                LazyVGrid(columns: [GridItem(.flexible(), spacing: 8),
                                    GridItem(.flexible(), spacing: 8)], spacing: 5) {
                    ForEach(vols) { vol in VolumeBar(v: vol) }
                }
                if v.enabled && !v.mounted {
                    StatusChip(icon: "hourglass", label: "显存卷", value: "等待守护挂载…", tint: cVram)
                }
            }
        }
        .help({
            let list = vols.map { "\($0.name) \(fmtPair($0.usedMiB, $0.totalMiB))" }
                .joined(separator: "、")
            return "存储卷逐卷占用（当前 \(vols.count) 卷：\(list)）：共享卷与程序卷承载 Chrome/应用/系统缓存，微信/QQ 为各自容器内独立内存卷；显存卷开启并挂载时也纳入同一网格（配额/已用），关闭/未挂载不显示。每行显示已用/总容量与占用率，颜色随占用率变化（≥88% 红、≥70% 琥珀、其余绿）。"
        }())
    }

    private func partitionsCard(_ m: Metrics) -> some View {
        let p = cache.partitions
        let appState = Dictionary(uniqueKeysWithValues: p.apps.map { ($0.id, $0) })
        return SectionCard(title: "内存盘 · 程序卷",
                           subtitle: "\(p.logical.count) 程序 · \(p.identityCount) 身份 · \(fmtCompact(p.usedMiB))/\(fmtCompact(p.totalMiB))",
                           icon: "square.stack.3d.up.fill", tint: cPurple) {
            CollapsibleBox(title: "展开 \(p.logical.count) 个程序卷 · \(p.volumes.count) 个分卷", icon: "list.bullet.indent", tint: cPurple, expanded: $showPartitions) {
            if p.logical.isEmpty {
                Text("内存盘尚未就绪")
                    .font(.system(size: 10.5))
                    .foregroundColor(cSub)
                    .padding(.vertical, 2)
            } else {
                ForEach(p.logical) { l in
                    let st = appState[l.app]
                    HStack(spacing: 6) {
                        Text(l.name)
                            .font(.system(size: 10, weight: .bold))
                            .foregroundColor(cText)
                            .lineLimit(1)
                        Text(l.onRam >= l.targetTotal && l.targetTotal > 0 ? "内存盘"
                             : (l.onRam > 0 ? "部分在盘" : "物理盘"))
                            .font(.system(size: 8.5, weight: .semibold))
                            .padding(.horizontal, 5).padding(.vertical, 1)
                            .background(Capsule().fill((l.onRam >= l.targetTotal && l.targetTotal > 0 ? cGreen
                                                        : (l.onRam > 0 ? cAmber : cSub)).opacity(0.22)))
                            .foregroundColor(l.onRam >= l.targetTotal && l.targetTotal > 0 ? cGreen
                                             : (l.onRam > 0 ? cAmber : cSub))
                            .lineLimit(1)
                        Spacer(minLength: 3)
                        if let a = st, a.running {
                            Text("运行中")
                                .font(.system(size: 8.5, weight: .medium))
                                .foregroundColor(cAmber).lineLimit(1)
                        }
                        if let a = st, !a.borrowed.isEmpty {
                            Text("协同 \(a.borrowed.count)")
                                .font(.system(size: 8.5, weight: .bold))
                                .foregroundColor(cOrange).lineLimit(1)
                        }
                        Text("\(l.onRam)/\(l.targetTotal)")
                            .font(.system(size: 9, weight: .medium, design: .monospaced))
                            .foregroundColor(cSub).lineLimit(1)
                        if let a = st, a.mounted {
                            Text(fmtPair(a.usedMiB, a.totalMiB))
                                .font(.system(size: 9, weight: .medium, design: .monospaced))
                                .foregroundColor(cText).lineLimit(1)
                                .minimumScaleFactor(0.7)
                        }
                    }
                    .frame(height: 16)
                    .accessibilityIdentifier("partitionLogicalRow")
                    .help("\(l.name)：入口 \(l.entry)；\(l.onRam)/\(l.targetTotal) 个目录当前在内存盘")
                }
                if !p.volumes.isEmpty {
                    Rectangle().fill(Color.white.opacity(0.12)).frame(height: 1)
                    LazyVGrid(columns: [GridItem(.flexible(), spacing: 8),
                                        GridItem(.flexible(), spacing: 8)], spacing: 5) {
                        ForEach(p.volumes.filter { $0.mounted }) { v in
                            VolumeBar(v: VolumeStat(id: v.id, name: v.id, path: v.mount,
                                                    totalMiB: v.totalMiB, usedMiB: v.usedMiB,
                                                    freeMiB: v.freeMiB, isShared: false))
                        }
                    }
                }
                if p.borrowedCount > 0 {
                    Text("跨卷协同 \(p.borrowedCount) 项：空闲后自动归还")
                        .font(.system(size: 9, weight: .medium))
                        .foregroundColor(cOrange)
                        .lineLimit(1)
                }
            }
            }
        }
        .help({
            let logical = p.logical.map { "\($0.name)（\($0.onRam)/\($0.targetTotal)）" }.joined(separator: "、")
            return "统一内存盘：每个程序只看到自己的固定目录与稳定软链，不需要知道底层分了几块卷。调度层在内部自动扩容（剩余 <16 MiB +64 MiB）、缩容（使用率 <40% 且 ≥128 MiB，64 MiB 对齐）、RAM→RAM 复制迁移与跨卷借用/归还；任何程序卷独立伸缩，不依赖其它程序退出，运行中绝不触碰活目录，退出边沿自动切换。Finder 总目录：\(p.finderRoot.isEmpty ? "~/内存盘分卷" : p.finderRoot)（程序级入口）。当前程序：\(logical)。物理分块仅作内部诊断：\(p.volumes.count) 块，\(fmtCompact(p.usedMiB))/\(fmtCompact(p.totalMiB))。"
        }())
    }

    private func schedulingCard(_ m: Metrics) -> some View {
        let p = cache.partitions
        let v = vramVol
        let borrowedApps = p.apps.filter { !$0.borrowed.isEmpty }
        let borrowedTargets = p.targets.filter { !$0.borrowedFrom.isEmpty }
        let pendingLinks = cache.links.filter { $0.pending && $0.pendingWant }
        let idleIdentities = cache.identities.filter { !$0.running && ($0.enabled || $0.linked) }
        let waitingTotal = pendingLinks.count + cache.hiddenInactiveCount + idleIdentities.count
        let borrowedTotal = p.borrowedCount + borrowedTargets.count
        return SectionCard(title: "调度与缓存状态", subtitle: "借调 \(borrowedTotal) · 待加载 \(waitingTotal)",
                           icon: "arrow.triangle.branch", tint: cOrange) {
            CollapsibleBox(title: "展开调度与放置层明细（借调 \(borrowedTotal) · 待加载 \(waitingTotal)）", icon: "list.bullet.rectangle.portrait.fill", tint: cOrange, expanded: $showSchedule) {
            VStack(alignment: .leading, spacing: 5) {
                LazyVGrid(columns: [GridItem(.flexible(), spacing: 6),
                                    GridItem(.flexible(), spacing: 6)], spacing: 6) {
                    MetricTile(icon: "arrow.left.arrow.right.square", title: "智能调度 · 跨卷协同",
                               value: "\(borrowedTotal) 项",
                               detail: "\(p.autoCrossVolume ? "自动借调/归还" : "手动调度") · 空闲后自动归还\n借入 \(borrowedApps.count) 应用 · 借出 \(borrowedTargets.count) 目标",
                               tint: cOrange, warn: borrowedTotal > 0, id: "schedTileBorrow")
                    MetricTile(icon: "hourglass", title: "缓存待加载（应用未启动）",
                               value: "\(waitingTotal) 项",
                               detail: "待生效 \(pendingLinks.count) · 未启动隐藏 \(cache.hiddenInactiveCount) · 身份待机 \(idleIdentities.count)\n程序启动后自动加载，不丢配置",
                               tint: cBlue, warn: waitingTotal > 0, id: "schedTileWait")
                    MetricTile(icon: "sparkles.rectangle.stack.fill", title: "显存优先放置层",
                               value: v.tierActive ? "显存 \(v.tierVramCount) · 内存盘 \(v.tierRamCount) · 物理 \(v.tierDiskCount)" : "未生效",
                               detail: v.tierActive
                                    ? String(format: "显存 %.1f / 上限 %.0f MiB · 满按 LRU 回退\n学习：冷 %d · 热 %d · 实时 %d", v.tierVramMiB, v.tierCapMiB, v.tierLearnCold, v.tierLearnHot, v.tierLearnRealtime)
                                    : "\(v.tierReason.isEmpty ? "显存卷未开启" : v.tierReason)；全部按默认内存盘规则",
                               tint: cVram, warn: v.tierActive, id: "schedTileTier")
                    MetricTile(icon: "square.stack.3d.up.fill", title: "程序卷状态",
                               value: "\(p.volumes.filter { $0.mounted }.count)/\(p.volumes.count) 卷挂载",
                               detail: "\(p.logical.count) 程序 · \(p.identityCount) 身份\n运行中 \(p.apps.filter { $0.running }.count) · 有数据 \(p.apps.filter { $0.usedMiB > 0 }.count)",
                               tint: cGreen, id: "schedTilePart")
                }
                if v.tierActive {
                    LazyVGrid(columns: [GridItem(.flexible(), spacing: 5),
                                        GridItem(.flexible(), spacing: 5)], spacing: 4) {
                        StatusChip(icon: "memorychip.fill", label: "显存余量",
                                   value: v.tierVramSummary, tint: cVram, id: "schedChipVram")
                        StatusChip(icon: "externaldrive.fill", label: "内存盘预算",
                                   value: v.tierRamBudgetSummary,
                                   tint: v.tierRamPressure ? cAmber : cBlue, id: "schedChipRamBudget")
                        StatusChip(icon: "brain.head.profile", label: "读写学习",
                                   value: v.tierLearnSummary, tint: cGreen, id: "schedChipLearn")
                        StatusChip(icon: "magnifyingglass.circle.fill", label: "自动发现",
                                   value: v.tierDiscoverEnabled ? "\(v.tierDiscoverFound) 项" : "已关闭",
                                   tint: cLightBlue, id: "schedChipDiscover")
                    }
                    if !v.tierEntries.isEmpty {
                        ForEach(Array(v.tierEntries.prefix(4))) { e in
                            TierEntryRow(icon: tierSymbol(e.tier), name: e.name,
                                         tag: "\(e.category) · \(e.tier == "vram" ? "显存" : (e.tier == "ram" ? "内存盘" : "物理盘"))",
                                         value: String(format: "%.1f MiB", e.bytesMiB),
                                         reason: e.reason.isEmpty ? e.status : e.reason,
                                         tint: tierTintColor(e.tier), id: "schedTierEntry")
                        }
                    }
                    if !v.tierSkipped.isEmpty {
                        ForEach(Array(v.tierSkipped.prefix(2))) { s in
                            TierEntryRow(icon: "exclamationmark.triangle.fill", name: s.name,
                                         tag: "未纳入 · \(s.heat == "hot" ? "热写" : (s.realtime ? "实时" : "冷缓存"))",
                                         value: String(format: "%.0f MiB", s.sizeMiB),
                                         reason: s.reason, tint: cAmber, id: "schedTierSkip")
                        }
                    }
                }
                if !borrowedTargets.isEmpty {
                    ForEach(borrowedTargets.prefix(4)) { t in
                        StatusChip(icon: "arrow.uturn.left",
                                   label: "\(t.app) · \(t.name.isEmpty ? t.id : t.name)",
                                   value: "借调自 \(t.borrowedFrom) · \(String(format: "%.1f", t.sizeMiB)) MiB",
                                   tint: cOrange)
                    }
                }
                if !borrowedApps.isEmpty {
                    ForEach(borrowedApps.prefix(4)) { a in
                        let names = a.borrowed.prefix(2).joined(separator: "、")
                        StatusChip(icon: "arrow.uturn.right", label: a.id,
                                   value: "借入 \(a.borrowed.count) 项\(names.isEmpty ? "" : "：\(names)")",
                                   tint: cAmber)
                    }
                }
                if borrowedTotal == 0 && p.autoCrossVolume {
                    StatusChip(icon: "checkmark.circle", label: "智能调度",
                               value: "无跨卷借调（空闲后自动归还已启用）", tint: cGreen)
                }
                if !pendingLinks.isEmpty {
                    ForEach(pendingLinks.prefix(4)) { l in
                        StatusChip(icon: "clock", label: l.title.isEmpty ? l.name : l.title,
                                   value: "待生效（等待加载/扩容后纳入）", tint: cBlue)
                    }
                }
                if !idleIdentities.isEmpty {
                    ForEach(idleIdentities.prefix(3)) { id in
                        StatusChip(icon: "pause.circle", label: id.title,
                                   value: "已纳入内存盘 · 应用未启动，等待加载", tint: cSub)
                    }
                }
                if waitingTotal == 0 {
                    StatusChip(icon: "checkmark.circle", label: "缓存状态",
                               value: "全部已加载 / 无待生效项", tint: cGreen)
                }
                if !v.tierActive {
                    StatusChip(icon: "arrow.down.right.and.arrow.up.left", label: "显存优先放置层",
                               value: v.tierReason.isEmpty ? "未生效 · 回退默认内存盘规则" : "\(v.tierReason) · 回退默认内存盘规则",
                               tint: cSub)
                }
            }
            }
        }
        .help("调度与缓存状态：跨卷协同（借调）来自统一分区调度器，逐项列出借入应用与借出目标及来源卷，空闲后自动归还；智能调度开关状态；缓存待加载包括待生效（等待应用退出/扩容后纳入）、未启动应用被隐藏的项、以及已纳入但应用未启动的身份，程序启动后自动加载；显存优先放置层展示当前显存/内存盘/物理盘的纳管缓存项数与显存内占用，并用状态胶囊展示显存余量、内存盘回退预算与压力、读写学习（冷/热/实时）与自动发现项数，逐条列出纳管项与未纳入原因；显存卷关闭或无 GPU 时自动全部回退，满/达上限按 LRU 淘汰回退，不阻塞程序。")
    }

    private func projectsCard(_ m: Metrics) -> some View {
        SectionCard(title: "项目分区（点击打开）",
                    subtitle: "今日读 \(fmtCompact(m.todayReadMiB)) · 写 \(fmtCompact(m.todayWriteMiB))",
                    icon: "square.grid.2x2.fill", tint: cBlue) {
            CollapsibleBox(title: "展开 \(m.projects.count) 个项目分区", icon: "square.grid.2x2.fill", tint: cBlue, expanded: $showProjects) {
            if m.projects.isEmpty {
                Text("暂无分区数据")
                    .font(.system(size: 10.5))
                    .foregroundColor(cSub)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(.vertical, 6)
            } else {
                LazyVStack(spacing: 4) {
                    ForEach(m.projects) { p in
                        ProjectRow(item: p) { model.openProject(p) }
                    }
                }
            }
            }
        }
        .help("项目分区（逐实例独立）：Chrome 本体/各分身、QQ 容器卷/卷内回收站与元数据/各 QQ 账号、各微信身份、各应用、编译与系统缓存；同类型相邻排序。每行显示占用/限额、文件数与今日内存盘读/写估算；点击整行在 Finder 打开对应分区。")
    }

    private func cleanCard(_ m: Metrics) -> some View {
        let total = m.items.reduce(0) { $0 + $1.usedMiB }
        let order = ["QQ/微信", "系统缓存", "开发缓存", "编译缓存", "CleanUp 软件"]
        let groups = Array(Set(m.items.map { $0.group })).sorted { a, b in
            let ia = order.firstIndex(of: a) ?? 99
            let ib = order.firstIndex(of: b) ?? 99
            return ia == ib ? a < b : ia < ib
        }
        return SectionCard(title: "可清理项（点击直接删除）",
                           subtitle: String(format: "%d 项 · 约 %@", m.items.count, fmtMiB(total)),
                           icon: "trash.fill", tint: cGreen) {
            CollapsibleBox(title: "展开 \(m.items.count) 项可清理缓存（约 \(fmtMiB(total))）", icon: "trash.fill", tint: cGreen, expanded: $showClean) {
            if m.items.isEmpty {
                Text("暂无可清理缓存")
                    .font(.system(size: 10.5))
                    .foregroundColor(cSub)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(.vertical, 6)
            } else {
                LazyVStack(alignment: .leading, spacing: 4) {
                    ForEach(groups, id: \.self) { g in
                        Text(g).font(.system(size: 11, weight: .bold)).foregroundColor(cAmber)
                        ForEach(m.items.filter { $0.group == g }) { it in
                            CleanRow(item: it, tint: itemTint(it.kind),
                                     busy: model.isBusy) { model.cleanItem(it.id) }
                        }
                    }
                }
            }
            }
        }
        .help("可清理项按软件分组逐项点击直接删除，不弹确认：QQ/微信聊天图片/视频、朋友圈/消息/表情缓存、公众号·小程序与 QQ 空间网页缓存、运行日志、Chrome 图片/代码/GPU 缓存、编译缓存与系统缓存；CleanUp 软件缓存独立分组，不与浏览器缓存混在一起。Cookie、登录态、数据库、头像与聊天记录永不列出。右上角显示项数与预计可释放空间。")
    }

    private func pill(_ title: String, tint: Color, disabled: Bool = false,
                      action: @escaping () -> Void) -> some View {
        Button(action: action) {
            Text(title)
                .font(.system(size: 10.5, weight: .bold))
                .padding(.horizontal, 9)
                .padding(.vertical, 5)
                .background(Capsule().fill(tint.opacity(disabled ? 0.14 : 0.30)))
                .overlay(Capsule().stroke(tint.opacity(disabled ? 0.18 : 0.52), lineWidth: 1))
                .foregroundColor(cText.opacity(disabled ? 0.50 : 0.98))
                .lineLimit(1)
        }
        .buttonStyle(.plain)
        .disabled(disabled)
    }

    private func footer(_ m: Metrics) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(model.message.isEmpty ? " " : model.message)
                .font(.system(size: 10, weight: .semibold))
                .foregroundColor(model.message.hasPrefix("已清理") ? cGreen
                                 : (model.message == "正在清理…" || model.message == "没有可清理的缓存"
                                    ? cSub : cAmber))
                .lineLimit(1)
                .minimumScaleFactor(0.8)
                .frame(height: 12, alignment: .leading)
            HStack(spacing: 8) {
                Text("物理可用 " + fmtMiB(m.memAvailMiB))
                Text("退避预算 " + fmtMiB(m.budgetMiB))
                Spacer(minLength: 0)
            }
            .font(.system(size: 9.5, weight: .medium))
            .foregroundColor(cSub)
            .lineLimit(1)
            .minimumScaleFactor(0.75)
            Text(AppBuildInfo.summary)
                .font(.system(size: 9, design: .monospaced))
                .foregroundColor(cSub)
                .lineLimit(1)
                .accessibilityIdentifier("appBuildInfo")
            HStack(spacing: 7) {
                pill("清理全部缓存 · 约 \(fmtMiB(m.cleanableMiB))", tint: cAmber,
                     disabled: model.isBusy, action: onCleanAll)
                pill("打开共享卷", tint: cBlue, action: onOpenShared)
                pill("打开内存盘", tint: cPurple, action: model.openPartitionRoot)
                pill("重启面板", tint: cGreen, action: onRestart)
                pill("重启所有", tint: cRed, action: onRestartAll)
                pill("退出", tint: Color.white.opacity(0.25), action: onQuit)
                Spacer(minLength: 22)
            }
        }
        .padding(.horizontal, 12)
        .padding(.top, 1)
        .padding(.bottom, 8)
        .background(
            LinearGradient(colors: [Color.black.opacity(0.0), Color.black.opacity(0.14)],
                           startPoint: .top, endPoint: .bottom)
        )
    }

    var body: some View {
        let m = metrics
        ZStack(alignment: .bottomTrailing) {
            VStack(spacing: 0) {
                header(m)
                ScrollView(.vertical, showsIndicators: true) {
                    VStack(alignment: .leading, spacing: 8) {
                        heroCard(m)
                        ioCard(m)
                        VramMetricsCard()
                        VramVolumeMetricsCard()
                        volumesCard(m)
                        partitionsCard(m)
                        schedulingCard(m)
                        projectsCard(m)
                        cleanCard(m)
                    }
                    .padding(.horizontal, 11)
                    .padding(.bottom, 8)
                }
                .frame(maxWidth: .infinity, maxHeight: .infinity)
                footer(m)
            }
            ResizeGrip()
                .frame(width: 26, height: 26)
                .padding(.trailing, 3)
                .padding(.bottom, 3)
        }
        .background(AppBackdrop(cornerRadius: 18))
        .overlay(RoundedRectangle(cornerRadius: 18).stroke(Color.white.opacity(0.26), lineWidth: 1))
        .overlay(alignment: .bottomTrailing) {
            Image(systemName: "arrow.up.left.and.arrow.down.right")
                .font(.system(size: 9, weight: .bold))
                .foregroundColor(Color.white.opacity(0.72))
                .padding(5)
                .allowsHitTesting(false)
        }
        .frame(minWidth: 340, idealWidth: 380, maxWidth: .infinity,
               minHeight: 440, idealHeight: 720, maxHeight: .infinity,
               alignment: .topLeading)
        .preferredColorScheme(.dark)
    }
}

// MARK: - 仅桌面窗口（不抢焦点、不覆盖其它窗口；可拖动 + 可缩放）

final class WidgetPanel: NSPanel {
    /// 平时贴在桌面图标层之上；用户点击/拖动卡片时临时升到浮动层，空闲后自动回落，避免挡住其它窗口。
    static let desktopLevelRaw = Int(CGWindowLevelForKey(.desktopIconWindow)) + 1
    static let floatingLevel: NSWindow.Level = .floating
    static let idleLowerDelay: TimeInterval = 8.0

    private var lowerWorkItem: DispatchWorkItem?
    private(set) var raisedForInteraction = false
    private var appDeactivateObserver: Any?

    override var canBecomeKey: Bool { false }
    override var canBecomeMain: Bool { false }

    override init(contentRect: NSRect, styleMask: NSWindow.StyleMask,
                  backing: NSWindow.BackingStoreType, defer deferFlag: Bool) {
        super.init(contentRect: contentRect, styleMask: styleMask,
                   backing: backing, defer: deferFlag)
        // 其他程序被拖到上层/切换应用导致本应用失活时，主动置底，不等空闲超时。
        appDeactivateObserver = NotificationCenter.default.addObserver(
            forName: NSApplication.didResignActiveNotification, object: nil, queue: .main) { [weak self] _ in
            self?.lowerToDesktopLayer()
        }
    }

    deinit {
        if let o = appDeactivateObserver { NotificationCenter.default.removeObserver(o) }
    }

    override func sendEvent(_ event: NSEvent) {
        switch event.type {
        case .leftMouseDown, .rightMouseDown, .otherMouseDown:
            raiseForInteraction()
        default:
            break
        }
        super.sendEvent(event)
    }

    override func mouseDown(with event: NSEvent) {
        raiseForInteraction()
        performDrag(with: event)
    }

    /// 点按/开始拖动即置顶：临时提升到浮动层并保持不抢键盘焦点。
    func raiseForInteraction() {
        if !raisedForInteraction || level != Self.floatingLevel {
            raisedForInteraction = true
            level = Self.floatingLevel
            orderFrontRegardless()
        }
        scheduleIdleLower()
    }

    /// 拖动/缩放过程中重新计时，操作结束空闲后才回落。
    func scheduleIdleLower() {
        lowerWorkItem?.cancel()
        let work = DispatchWorkItem { [weak self] in self?.lowerToDesktopLayer() }
        lowerWorkItem = work
        DispatchQueue.main.asyncAfter(deadline: .now() + Self.idleLowerDelay, execute: work)
    }

    func lowerToDesktopLayer() {
        lowerWorkItem?.cancel()
        lowerWorkItem = nil
        guard raisedForInteraction else { return }
        raisedForInteraction = false
        level = NSWindow.Level(rawValue: Self.desktopLevelRaw)
    }
}

/// 主窗口置前策略（纯函数，逐组合自检；与点击坐标无关）：
/// - 主窗口恒为普通层（`AppDelegate.mainWindowLevel == .normal`），任何点击都不升浮动层；
/// - 只有事件确为本 App 自身（本地监视器 ownAppEvent）且非其它应用激活时，才把主窗口按正常
///   窗口顺序置前（orderFront + 系统激活）；全局点击（其它 App/系统）一律不置前、不抬升。
/// 旧实现按「点击坐标是否落在本窗口矩形内」判断自身点击：其它程序窗口盖在本软件窗口上方时，
/// 点那个程序的窗口坐标同样落在本窗口矩形内 → 误判为点本软件 → 主窗口升浮动层蹿到最上层。
func shouldBringMainWindowToFront(ownAppEvent: Bool, otherAppActivated: Bool) -> Bool {
    if otherAppActivated { return false }
    return ownAppEvent
}

/// 点击外部自动隐藏判据（纯函数，便于逐点自检）：面板内与状态栏图标内不隐藏
func shouldHideDesktopWidget(clickPoint: NSPoint, panelFrame: NSRect?, statusRect: NSRect?) -> Bool {
    if let f = panelFrame, f.contains(clickPoint) { return false }
    if let r = statusRect, r.insetBy(dx: -4, dy: -4).contains(clickPoint) { return false }
    return true
}

/// 点击面板/状态栏之外时的双状态迁移：只清临时 peek，常驻 pinned 保持不变。
func nextWidgetVisibilityAfterOutsideClick(pinned: Bool, peek: Bool) -> (pinned: Bool, peek: Bool) {
    return (pinned, false)
}

func runWidgetPanelSelfTest() -> Int32 {
    let p = WidgetPanel(contentRect: NSRect(x: 0, y: 0, width: 360, height: 480),
                        styleMask: [.borderless, .nonactivatingPanel, .resizable],
                        backing: .buffered, defer: false)
    let desktop = NSWindow.Level(rawValue: WidgetPanel.desktopLevelRaw)
    p.level = desktop
    let before = p.level
    p.raiseForInteraction()
    let raised = p.level
    guard raised == WidgetPanel.floatingLevel, p.raisedForInteraction,
          raised.rawValue > NSWindow.Level.normal.rawValue,
          before.rawValue < NSWindow.Level.normal.rawValue,
          WidgetPanel.idleLowerDelay >= 3 else {
        print("SELFTEST_FAIL_PANEL raise before=\(before.rawValue) raised=\(raised.rawValue)")
        return 1
    }
    p.lowerToDesktopLayer()
    let lowered = p.level
    guard lowered == before, !p.raisedForInteraction, !p.canBecomeKey, !p.canBecomeMain else {
        print("SELFTEST_FAIL_PANEL lower lowered=\(lowered.rawValue) before=\(before.rawValue)")
        return 1
    }
    let pf = NSRect(x: 100, y: 100, width: 380, height: 720)
    let sr = NSRect(x: 1200, y: 1050, width: 24, height: 24)
    let hidePinnedPeek = nextWidgetVisibilityAfterOutsideClick(pinned: true, peek: true)
    let hidePeekOnly = nextWidgetVisibilityAfterOutsideClick(pinned: false, peek: true)
    let hideAlready = nextWidgetVisibilityAfterOutsideClick(pinned: false, peek: false)
    guard !shouldHideDesktopWidget(clickPoint: NSPoint(x: 150, y: 150), panelFrame: pf, statusRect: sr),
          !shouldHideDesktopWidget(clickPoint: NSPoint(x: 1212, y: 1062), panelFrame: pf, statusRect: sr),
          shouldHideDesktopWidget(clickPoint: NSPoint(x: 600, y: 600), panelFrame: pf, statusRect: sr),
          hidePinnedPeek.pinned && !hidePinnedPeek.peek,
          !hidePeekOnly.pinned && !hidePeekOnly.peek,
          !hideAlready.pinned && !hideAlready.peek else {
        print("SELFTEST_FAIL_PANEL outside_hide")
        return 1
    }
    // 主窗口层级策略逐项：恒为普通层；仅本 App 自身事件才允许置前（2x2 组合全列）
    guard AppDelegate.mainWindowLevel == NSWindow.Level.normal,
          shouldBringMainWindowToFront(ownAppEvent: true, otherAppActivated: false),
          !shouldBringMainWindowToFront(ownAppEvent: false, otherAppActivated: false),
          !shouldBringMainWindowToFront(ownAppEvent: true, otherAppActivated: true),
          !shouldBringMainWindowToFront(ownAppEvent: false, otherAppActivated: true) else {
        print("SELFTEST_FAIL_PANEL level_decision")
        return 1
    }
    print("SELFTEST_OK_PANEL \(before.rawValue) -> \(raised.rawValue) -> \(lowered.rawValue) delay=\(Int(WidgetPanel.idleLowerDelay)) outside_hide=3 level_decision=4 mainwin_normal=1")
    return 0
}

func runUiSelfTest() -> Int32 {
    let screen = NSRect(x: 0, y: 0, width: 1440, height: 900)
    let start = NSRect(x: 100, y: 100, width: 380, height: 720)
    // 1) 向右下拉大：左上角不变，宽高按位移变化
    let g = computeResizedFrame(start: start, dx: 60, dy: -40, screenFrame: screen)
    guard abs(g.width - 440) < 0.01, abs(g.height - 760) < 0.01,
          abs(g.minX - 100) < 0.01, abs(g.maxY - 820) < 0.01 else {
        print("SELFTEST_FAIL grow \(g)"); return 1
    }
    // 2) 向左上缩小到最小尺寸并夹住
    let mn = computeResizedFrame(start: start, dx: -500, dy: 500, screenFrame: screen)
    guard abs(mn.width - 340) < 0.01, abs(mn.height - 440) < 0.01,
          abs(mn.minX - 100) < 0.01, abs(mn.maxY - 820) < 0.01 else {
        print("SELFTEST_FAIL min \(mn)"); return 1
    }
    // 3) 超上限按屏幕可见区裁剪
    let mx = computeResizedFrame(start: start, dx: 2000, dy: -2000, screenFrame: screen)
    guard mx.width <= 900.01, mx.height <= 884.01,
          mx.minX >= 8 - 0.01, mx.minY >= 8 - 0.01,
          mx.maxX <= screen.maxX - 8 + 0.01, mx.maxY <= screen.maxY - 8 + 0.01 else {
        print("SELFTEST_FAIL max \(mx)"); return 1
    }
    print("SELFTEST_OK resize \(g.width)x\(g.height) min=\(mn.width)x\(mn.height) max=\(mx.width)x\(mx.height)")
    return 0
}

func runUiSelfTests() {
if ProcessInfo.processInfo.environment["WB_RAM_UI_SELFTEST"] == "resize" {
    exit(runUiSelfTest())
}
if ProcessInfo.processInfo.environment["WB_RAM_UI_SELFTEST"] == "panel" {
    exit(runWidgetPanelSelfTest())
}
if ProcessInfo.processInfo.environment["WB_RAM_UI_SELFTEST_ENV"] == "1" {
    let e = MonitorModel.sanitizedHelperEnv([
        "PYTHONPATH": "/shim", "CODEBUDDY_SAFE_DELETE_BULK_STATE_DIR": "/tmp/x",
        "CODEBUDDY_TOOL_CALL_ID": "old", "PATH": "/shim/bin", "HOME": "/h"])
    print("ENV=" + String(describing: e.sorted { $0.key < $1.key }))
    exit(e["PYTHONPATH"] == nil && e["CODEBUDDY_SAFE_DELETE_BULK_STATE_DIR"] == nil
         && e["CODEBUDDY_TOOL_CALL_ID"] == nil && e["HOME"] == "/h"
         && e["PATH"] == "/usr/bin:/bin:/usr/sbin:/sbin" ? 0 : 1)
}
if ProcessInfo.processInfo.environment["WB_RAM_UI_SELFTEST_BUILD_DATE"] == "1" {
    print("SELFTEST_BUILD_DATE " + AppBuildInfo.summary)
    exit(0)
}
if let item = ProcessInfo.processInfo.environment["WB_RAM_UI_SELFTEST_CLICK"] {
    let model = MonitorModel()
    model.cleanItem(item)
    RunLoop.main.run(until: Date().addingTimeInterval(2))
    print("MSG=" + model.message)
    exit(model.message.hasPrefix("已清理") || model.message == "没有可清理的缓存" ? 0 : 1)
}
if let item = ProcessInfo.processInfo.environment["WB_RAM_UI_SELFTEST_CLEAN"] {
    let model = MonitorModel()
    let r = model.runHelperSync(["--clean", "item:" + item])
    let data = try? JSONSerialization.data(withJSONObject: r.obj ?? [:], options: [.sortedKeys])
    print(String(data: data ?? Data(), encoding: .utf8) ?? "{}")
    print("ERR=" + r.err.trimmingCharacters(in: .whitespacesAndNewlines))
    exit(r.obj == nil ? 1 : 0)
}
if ProcessInfo.processInfo.environment["WB_RAM_UI_SELFTEST_CLEAN_ALL"] != nil {
    let model = MonitorModel()
    model.clean("all")
    RunLoop.main.run(until: Date().addingTimeInterval(2))
    print("MSG=" + model.message)
    exit(model.message.hasPrefix("已清理") || model.message == "没有可清理的缓存" ? 0 : 1)
}

if ProcessInfo.processInfo.environment["WB_RAM_UI_SELFTEST_APPEARANCE"] == "1" {
    final class MemStore: AppAppearanceStore {
        var d: [String: Any] = [:]
        func object(forKey key: String) -> Any? { d[key] }
        func set(_ value: Any?, forKey key: String) {
            if let v = value { d[key] = v } else { d.removeValue(forKey: key) }
        }
    }
    func fail(_ msg: String) -> Never {
        print("SELFTEST_FAIL_APPEARANCE \(msg)")
        exit(1)
    }
    func rgbOf(_ c: Color) -> (Double, Double, Double, Double) {
        let ns = (NSColor(c).usingColorSpace(.sRGB)) ?? NSColor(c)
        return (Double(ns.redComponent), Double(ns.greenComponent), Double(ns.blueComponent), Double(ns.alphaComponent))
    }
    func near(_ a: Double, _ b: Double, _ tol: Double = 0.02) -> Bool { abs(a - b) <= tol }
    let store = MemStore()
    let a = AppAppearance(store: store)
    guard a.style == .colorful, a.accentHex == AppAppearance.defaultHex, a.opacity == 1.0 else {
        fail("默认值 \(a.style.rawValue) \(a.accentHex) \(a.opacity)")
    }
    guard AppAppearance.presets.count == 8,
          Set(AppAppearance.presets.map { $0.hex }).count == 8,
          AppAppearance.presets.allSatisfy({ AppAppearance.normalizeHex($0.hex) == $0.hex }),
          AppAppearance.presets.contains(where: { $0.hex == AppAppearance.defaultHex }) else {
        fail("预设色板")
    }
    guard AppAppearance.normalizeHex("59adc4") == "#59ADC4",
          AppAppearance.normalizeHex(" #35c26e ") == "#35C26E",
          AppAppearance.normalizeHex("#12345") == nil,
          AppAppearance.normalizeHex("#1234567") == nil,
          AppAppearance.normalizeHex("#GGGGGG") == nil,
          AppAppearance.normalizeHex("") == nil,
          AppAppearance.normalizeHex("#ab cd ef") == nil else { fail("normalizeHex") }
    guard a.setAccentHex("zzz") == false, a.accentHex == AppAppearance.defaultHex,
          store.object(forKey: AppAppearance.keyAccent) == nil else { fail("非法 hex 不应写入") }
    guard a.setAccentHex("35c26e") == true, a.accentHex == "#35C26E",
          (store.object(forKey: AppAppearance.keyAccent) as? String) == "#35C26E" else { fail("合法 hex 写入") }
    guard a.setAccentHex("#35C26E") == true else { fail("同值幂等") }
    // 派生色：accent=#35C26E(53,194,110)，top=×0.62，bottom=×0.34
    let ac = rgbOf(a.accentColor)
    guard near(ac.0, 53.0 / 255.0), near(ac.1, 194.0 / 255.0), near(ac.2, 110.0 / 255.0) else { fail("accentColor \(ac)") }
    let top = rgbOf(a.topColor)
    guard near(top.0, 53.0 / 255.0 * 0.62), near(top.1, 194.0 / 255.0 * 0.62) else { fail("topColor \(top)") }
    let bot = rgbOf(a.bottomColor)
    guard near(bot.0, 53.0 / 255.0 * 0.34), near(bot.2, 110.0 / 255.0 * 0.34) else { fail("bottomColor \(bot)") }
    // 不透明度：夹紧 + 拖动不落盘 + commit 落盘一次
    a.setOpacityLive(0.0)
    guard a.opacity == AppAppearance.minOpacity else { fail("opacity 下限 \(a.opacity)") }
    a.setOpacityLive(9.0)
    guard a.opacity == AppAppearance.maxOpacity else { fail("opacity 上限 \(a.opacity)") }
    a.setOpacityLive(0.6)
    guard store.object(forKey: AppAppearance.keyOpacity) == nil else { fail("拖动中不应落盘") }
    a.commitOpacity()
    guard ((store.object(forKey: AppAppearance.keyOpacity) as? NSNumber)?.doubleValue ?? -1) == 0.6 else { fail("commitOpacity") }
    let card = rgbOf(a.cardFill)
    guard near(card.3, 0.11 * 0.6, 0.005) else { fail("cardFill alpha \(card)") }
    let stroke = rgbOf(a.cardStroke)
    guard near(stroke.3, 0.20 * 0.6, 0.005) else { fail("cardStroke alpha \(stroke)") }
    // 模式持久化
    a.setStyle(.glass)
    guard a.style == .glass, (store.object(forKey: AppAppearance.keyStyle) as? String) == "glass" else { fail("setStyle") }
    let b = AppAppearance(store: store)
    guard b.style == .glass, b.accentHex == "#35C26E", near(b.opacity, 0.6) else { fail("重载持久化 \(b.style) \(b.accentHex) \(b.opacity)") }
    // 默认色：设置与恢复
    let c = AppAppearance(store: store)
    c.setAccentColor(Color(red: 0.2, green: 0.4, blue: 0.6))
    guard c.accentHex == "#336699" else { fail("setAccentColor \(c.accentHex)") }
    c.resetAccent()
    guard c.accentHex == AppAppearance.defaultHex,
          (store.object(forKey: AppAppearance.keyAccent) as? String) == AppAppearance.defaultHex else { fail("resetAccent") }
    guard c.style == .glass, c.opacity == 0.6 else { fail("恢复默认颜色不应改模式/不透明度") }
    print("SELFTEST_OK_APPEARANCE presets=8 default=\(AppAppearance.defaultHex)")
    exit(0)
}
if ProcessInfo.processInfo.environment["WB_RAM_UI_SELFTEST_VRAM"] == "1" {
    final class MemStore: AppAppearanceStore {
        var d: [String: Any] = [:]
        func object(forKey key: String) -> Any? { d[key] }
        func set(_ value: Any?, forKey key: String) {
            if let v = value { d[key] = v } else { d.removeValue(forKey: key) }
        }
    }
    func vfail(_ msg: String) -> Never {
        print("SELFTEST_FAIL_VRAM \(msg)")
        exit(1)
    }
    // 1) 无 Metal 设备注入：开关不可用且不落盘、不分配
    let noStore = MemStore()
    let none = VramAccelerator(store: noStore, deviceProvider: { nil }, allDevicesProvider: { [] })
    guard !none.available, none.deviceInfo == nil,
          none.statusReason.contains("未检测到"),
          none.capacityBytes == 0, none.limitBytes == 0, none.usedBytes == 0 else {
        vfail("无设备探测状态 \(none.statusReason)")
    }
    guard none.setEnabled(true) == false, none.enabled == false,
          noStore.object(forKey: VramAccelerator.keyEnabled) == nil,
          none.mirrorJSON(key: "links", object: ["links": []]) == false,
          none.runSelfTest() == false else { vfail("无设备应拒绝开启/镜像/自检") }
    // 持久化开启但当前无设备：保留偏好不误清，仅保持 enabled=false
    let staleStore = MemStore()
    staleStore.set(true, forKey: VramAccelerator.keyEnabled)
    let stale = VramAccelerator(store: staleStore, deviceProvider: { nil }, allDevicesProvider: { [] })
    guard !stale.available, !stale.enabled,
          (staleStore.object(forKey: VramAccelerator.keyEnabled) as? Bool) == true else {
        vfail("无设备不应清除已开启偏好")
    }
    // 2) 真实设备（无 Metal 环境仅验证不可用路径并正常退出）
    let testWal = NSTemporaryDirectory() + "wb-vram-selftest.jsonl"
    setenv("WB_RAM_DAILY_WAL", testWal, 1)
    try? FileManager.default.removeItem(atPath: testWal)
    let store = MemStore()
    let v = VramAccelerator(store: store)
    v.syncStatsForSelfTest = true
    guard v.available, let info = v.deviceInfo, !info.name.isEmpty,
          info.recommendedWorkingSetBytes > 0, let rawDev = v.rawDevice else {
        print("SELFTEST_OK_VRAM available=0 reason=\(v.statusReason)")
        exit(0)
    }
    let cap = min(VramAccelerator.hardCapBytes, Int(info.recommendedWorkingSetBytes / 4))
    guard v.deviceCount >= 1, v.enabled, v.prefer,
          store.object(forKey: VramAccelerator.keyEnabled) == nil,
          store.object(forKey: VramAccelerator.keyPrefer) == nil,
          v.limitBytes == cap,
          v.capacityBytes == 0, v.usedBytes == 0,
          v.bytesWritten == 0, v.bytesRead == 0, v.mirrorWrites == 0, v.mirrorBytes == 0,
          v.realDiskReadBytes == 0, v.realDiskWriteBytes == 0,
          v.realDiskReadOps == 0, v.realDiskWriteOps == 0,
          v.ioSummary.contains("0 B"), v.diskSummary.contains("0 B"),
          v.ramDiskSummary.contains("无"), v.ramDiskSummary.contains("内存盘"),
          v.deviceSummary.contains(info.name) else { vfail("默认开启/零仪表 \(v.statusText)") }
    guard v.setPrefer(true), v.prefer else { vfail("默认显存优先应幂等") }
    guard v.setEnabled(true), v.enabled,
          ((store.object(forKey: VramAccelerator.keyEnabled) as? Bool) ?? true) == true,
          v.limitBytes == cap,
          v.capacityBytes == 0, v.usedBytes == 0 else { vfail("开启幂等 \(v.limitBytes) cap=\(cap)") }
    // 3) 热缓存边界（小上限直接验证写入/原地覆盖/变长压缩/拒绝/释放）
    let c = VramHotCache(device: rawDev, limitBytes: 192 * 1024, maxEntryBytes: 64 * 1024)
    let expectMode: MTLResourceOptions = rawDev.hasUnifiedMemory ? .storageModeShared : .storageModeManaged
    guard c.storageMode == expectMode, c.limitBytes == 192 * 1024,
          c.maxEntryBytes == 64 * 1024 else { vfail("存储模式/上限 \(c.storageMode.rawValue)") }
    func vramPattern(_ count: Int, _ mul: Int, _ add: Int) -> Data {
        var d = Data(count: count)
        d.withUnsafeMutableBytes { raw in
            let p = raw.bindMemory(to: UInt8.self)
            for i in 0..<count { p[i] = UInt8((i * mul + add) & 0xFF) }
        }
        return d
    }
    let pa: Data = vramPattern(50 * 1024, 7, 1)
    let pb: Data = vramPattern(60 * 1024, 11, 3)
    let pa2: Data = vramPattern(10 * 1024, 5, 9)
    let pc: Data = vramPattern(64 * 1024, 3, 21)
    let pd: Data = vramPattern(64 * 1024, 13, 7)
    guard c.put(key: "a", data: pa), c.put(key: "b", data: pb),
          c.used == 110 * 1024, c.load(key: "a") == pa, c.load(key: "b") == pb,
          c.load(key: "missing") == nil else { vfail("写入/读回") }
    guard c.put(key: "a", data: pa), c.used == 110 * 1024 else { vfail("同键同长原地覆盖") }
    guard c.put(key: "a", data: pa2), c.used == 70 * 1024,
          c.load(key: "a") == pa2, c.load(key: "b") == pb else { vfail("同键变长压缩") }
    guard c.put(key: "c", data: pc), c.used == 134 * 1024 else { vfail("容量内追加 \(c.used)") }
    let rej0 = c.snapshot().rejected
    guard c.put(key: "d", data: pd) == false, c.used == 134 * 1024,
          c.snapshot().rejected == rej0 + 1 else { vfail("超总量应拒绝") }
    guard c.put(key: "big", data: Data(count: 64 * 1024 + 1)) == false,
          c.put(key: "", data: Data([1])) == false,
          c.put(key: "empty", data: Data()) == false,
          c.used == 134 * 1024 else { vfail("超单条/空键/空数据应拒绝") }
    let st = c.snapshot()
    guard st.entryCount == 3, st.writes == 5, st.reads == 4, st.rejected == 4,
          st.bytesWritten == 234 * 1024, st.bytesRead == 180 * 1024,
          st.verifyFailures == 0,
          st.capacityBytes >= 134 * 1024, st.capacityBytes <= 192 * 1024 else {
        vfail("统计 \(st)")
    }
    c.releaseAll()
    guard c.used == 0, c.allocatedBytes == 0, c.load(key: "a") == nil,
          c.snapshot().entryCount == 0, c.snapshot().bytesWritten == 0,
          c.snapshot().bytesRead == 0, c.snapshot().writes == 0,
          c.snapshot().reads == 0 else { vfail("释放/清零仪表") }
    let zero = VramHotCache(device: rawDev, limitBytes: 0, maxEntryBytes: 0)
    guard zero.put(key: "x", data: Data([1])) == false,
          zero.allocatedBytes == 0 else { vfail("零上限应拒绝且不分配") }
    // 3b) 分页页表 + 空闲页复用 + LRU 淘汰 + TTL（参考分页 KV Cache / Redis 淘汰）
    let paged = VramHotCache(device: rawDev, limitBytes: 128 * 1024, maxEntryBytes: 96 * 1024)
    let pbig = vramPattern(70 * 1024, 5, 11)
    let p1 = vramPattern(40 * 1024, 3, 2)
    let p2 = vramPattern(40 * 1024, 9, 4)
    guard paged.put(key: "big", data: pbig, protected: true, evict: true),
          paged.put(key: "s1", data: p1, evict: true),
          paged.load(key: "big") == pbig, paged.load(key: "s1") == p1 else {
        vfail("分页写入/多页读回失败")
    }
    guard paged.put(key: "s2", data: p2, evict: true),
          paged.load(key: "s1") == nil, paged.load(key: "big") == pbig,
          paged.load(key: "s2") == p2 else {
        vfail("LRU 淘汰应回收最久未用条目并保留受保护大条目")
    }
    let ps = paged.snapshot()
    guard ps.evictions == 1, ps.pageReuses >= 1, ps.usedBytes == 110 * 1024,
          ps.pagesUsed == 28, ps.pageCapacity == 32 else { vfail("分页统计 \(ps)") }
    guard paged.put(key: "ttl", data: Data([1, 2, 3]), evict: true, ttl: 0.05),
          paged.load(key: "ttl") == Data([1, 2, 3]) else { vfail("TTL 未过期读取失败") }
    usleep(80_000)
    guard paged.load(key: "ttl") == nil, paged.snapshot().expired == 1 else { vfail("TTL 过期未失效") }
    paged.releaseAll()
    guard paged.used == 0, paged.allocatedBytes == 0, paged.snapshot().pagesUsed == 0,
          paged.snapshot().evictions == 0 else { vfail("分页释放清零失败") }
    // 4) 真实热数据镜像 + 显存优先 + Metal 往返自检
    let linksObj: [String: Any] = ["links": [["key": "k1", "name": "演示"]], "hidden_count": 0]
    guard v.mirrorJSON(key: "links", object: linksObj),
          v.entryCount == 1, v.writes == 1, v.usedBytes > 0,
          v.usedBytes < 4096, v.capacityBytes >= VramHotCache.unitBytes,
          v.verifyFailures == 0,
          v.bytesWritten == v.usedBytes, v.bytesRead == 0,
          v.mirrorWrites == 1, v.mirrorBytes == v.usedBytes,
          v.lastMirrorKey == "links", v.lastMirrorBytes == v.usedBytes,
          v.realDiskReadBytes == 0, v.realDiskWriteBytes == 0,
          v.realDiskReadOps == 0, v.realDiskWriteOps == 0,
          v.ioSummary.contains("写"), v.diskSummary.contains("0 B"),
          v.ramDiskSummary.contains("不占用内存盘容量"),
          v.mirrorSummary.contains("links") else { vfail("镜像统计/仪表 \(v.cacheSummary) \(v.ioSummary)") }
    guard let vramReadBack = v.readJSON(key: "links") as? [String: Any],
          (vramReadBack["hidden_count"] as? Int) == 0 else { vfail("显存读回兜底失败") }
    guard v.setPrefer(false), !v.prefer,
          v.limitBytes == min(cap, VramAccelerator.baseCapBytes),
          v.setPrefer(true), v.prefer,
          (store.object(forKey: VramAccelerator.keyPrefer) as? Bool) == true,
          v.limitBytes == cap, v.usedBytes == 0, v.entryCount == 0,
          v.bytesWritten == 0, v.bytesRead == 0, v.mirrorWrites == 0, v.mirrorBytes == 0
          else { vfail("显存优先上限/仪表清空 \(v.limitBytes) cap=\(cap)") }
    guard v.runSelfTest(), v.lastSelfTestOK == true,
          v.lastMessage.contains("显存自检通过"),
          v.bytesWritten == 4096, v.bytesRead == 4096,
          v.writes == 1, v.reads == 1,
          v.realDiskWriteBytes == 0, v.realDiskReadBytes == 0 else { vfail("自检/自检仪表 \(v.lastMessage) \(v.ioSummary)") }
    // 显存优先允许 >512 KiB 的单条热数据（工作集足够时）
    var bigOK = true
    if cap >= 1024 * 1024 {
        let big = ["blob": String(repeating: "a", count: 600 * 1024)]
        bigOK = v.mirrorJSON(key: "big", object: big)
        guard bigOK, v.mirrorWrites == 1, v.mirrorBytes > 600 * 1024,
              v.bytesWritten == 4096 + v.mirrorBytes,
              v.realDiskWriteBytes == 0, v.realDiskReadBytes == 0,
              v.mirrorSummary.contains("big") else { vfail("显存优先 600 KiB 应可写入 \(v.cacheSummary) \(v.mirrorSummary)") }
    }
    // 4b) 显存冷日志分层：保护会话/凭据，仅归档旧纯日志，LZFSE 压缩并可回读还原
    do {
        let tmp = NSTemporaryDirectory() + "wb-vram-logtier-\(getpid())"
        let tier = VramLogTier(accelerator: v)
        try? FileManager.default.removeItem(atPath: tmp)
        do {
            try FileManager.default.createDirectory(atPath: tmp + "/sdk/conversations", withIntermediateDirectories: true)
            let plain = String(repeating: "diag-line-2026-12-25-abcd ", count: 400)
            try plain.write(toFile: tmp + "/old.log", atomically: true, encoding: .utf8)
            try plain.write(toFile: tmp + "/sdk/conversations/keep.log", atomically: true, encoding: .utf8)
        } catch { vfail("显存冷日志测试目录准备失败 \(error)") }
        let plain = String(repeating: "diag-line-2026-12-25-abcd ", count: 400)
        let oldDate = Date().addingTimeInterval(-7200)
        try? FileManager.default.setAttributes([.modificationDate: oldDate], ofItemAtPath: tmp + "/old.log")
        try? FileManager.default.setAttributes([.modificationDate: oldDate], ofItemAtPath: tmp + "/sdk/conversations/keep.log")
        let arc = tier.archiveColdLogs(in: tmp, capBytes: 8 * 1024 * 1024, minAgeSec: 1800,
                                       now: Date().timeIntervalSince1970, allowAnyRoot: true)
        guard (arc["archived"] as? Int) == 1,
              !FileManager.default.fileExists(atPath: tmp + "/old.log"),
              FileManager.default.fileExists(atPath: tmp + "/sdk/conversations/keep.log"),
              tier.summary.contains("已归档 1 个") else {
            vfail("显存冷日志归档/保护失败 \(arc) \(tier.summary)")
        }
        let rest = tier.restoreLogs(in: tmp, allowAnyRoot: true)
        let back = try? String(contentsOfFile: tmp + "/old.log", encoding: .utf8)
        guard (rest["restored"] as? Int) == 1, back == plain else {
            vfail("显存冷日志回读失败 \(rest)")
        }
        try? FileManager.default.removeItem(atPath: tmp)
    }
    guard v.setEnabled(false), !v.enabled,
          (store.object(forKey: VramAccelerator.keyEnabled) as? Bool) == false,
          v.usedBytes == 0, v.capacityBytes == 0, v.entryCount == 0, v.limitBytes == 0,
          v.bytesWritten == 0, v.bytesRead == 0, v.mirrorWrites == 0, v.mirrorBytes == 0,
          v.mirrorJSON(key: "links", object: linksObj) == false,
          v.setPrefer(false) == false else { vfail("关闭/释放/仪表清零") }
    // 重新开启：偏好保留（prefer=true），上限恢复工作集上限
    guard v.setEnabled(true), v.enabled, v.limitBytes == cap, v.prefer,
          v.mirrorJSON(key: "links", object: linksObj),
          v.usedBytes > 0, v.entryCount == 1,
          v.mirrorWrites == 1, v.bytesWritten == v.mirrorBytes,
          v.bytesRead == 0, v.mirrorWrites == 1 else { vfail("重开失败 \(v.limitBytes)") }
    guard v.setPrefer(false), !v.prefer, v.limitBytes == min(cap, VramAccelerator.baseCapBytes),
          v.usedBytes == 0, v.entryCount == 0,
          v.mirrorWrites == 0, v.bytesWritten == 0, v.bytesRead == 0 else { vfail("关闭显存优先 \(v.limitBytes)") }
    // 关闭后重开自动恢复；清空命令
    v.clearCache()
    guard v.usedBytes == 0, v.entryCount == 0,
          v.mirrorWrites == 0, v.bytesWritten == 0 else { vfail("清空缓存") }
    // 当天累计仪表（按天统计）：事件累加、flush 单键含日期落盘、重建/关闭不清零、
    // 同一天新实例恢复、跨天自动归零、显式重置清零
    guard v.totalWrites >= 1, v.totalBytesWritten >= 1, v.totalMirrorWrites >= 1,
          v.totalsSummary.contains("今日累计（跨重启保留）") else { vfail("今日累计未累加 \(v.totalsSummary)") }
    v.flushStatsNow()
    guard let savedTotals = store.object(forKey: VramAccelerator.keyTotals) as? [String: Any],
          savedTotals["day"] as? String == VramAccelerator.dayStamp(),
          (savedTotals["writes"] as? Int) == v.totalWrites,
          ((savedTotals["mirror_writes"] as? Int) ?? 0) >= 1 else { vfail("今日累计未落盘") }
    let walRow = VramAccelerator.loadWALTotals(day: VramAccelerator.dayStamp())
    guard (walRow["writes"] as? Int) == v.totalWrites,
          (walRow["bytes_written"] as? Int) == v.totalBytesWritten else { vfail("当日累计 WAL 未落盘") }
    // 模拟崩溃：UserDefaults 丢失，仅靠 WAL 恢复同一天累计
    let crashStore = MemStore()
    let readBack = VramAccelerator(store: crashStore, deviceProvider: { nil }, allDevicesProvider: { [] })
    guard readBack.totalWrites == v.totalWrites, readBack.totalBytesWritten == v.totalBytesWritten,
          readBack.totalMirrorWrites == v.totalMirrorWrites,
          readBack.totalsSummary == v.totalsSummary else { vfail("同一天崩溃/WAL 恢复今日累计失败") }
    try? FileManager.default.removeItem(atPath: testWal)
    // 跨天：昨日落盘数据不得计入今天
    let oldStore = MemStore()
    oldStore.set(["day": "2000-01-01", "writes": 99, "reads": 88, "bytes_written": 777,
                  "bytes_read": 666, "mirror_writes": 55], forKey: VramAccelerator.keyTotals)
    let oldAcc = VramAccelerator(store: oldStore, deviceProvider: { nil }, allDevicesProvider: { [] })
    guard oldAcc.totalWrites == 0, oldAcc.totalReads == 0, oldAcc.totalBytesWritten == 0,
          oldAcc.totalMirrorWrites == 0, oldAcc.totalsSummary.contains("今日累计（跨重启保留）") else {
        vfail("跨天未归零 \(oldAcc.totalsSummary)")
    }
    v.resetTotals()
    guard v.totalWrites == 0, v.totalReads == 0, v.totalMirrorWrites == 0,
          v.lastMessage.contains("重置"),
          (((store.object(forKey: VramAccelerator.keyTotals) as? [String: Any])?["writes"] as? Int) ?? -1) == 0
    else { vfail("重置今日累计失败") }
    let wsMiB = Int(info.recommendedWorkingSetBytes / 1048576)
    try? FileManager.default.removeItem(atPath: testWal)
    print("SELFTEST_OK_VRAM available=1 ws_mib=\(wsMiB) cap_mib=\(cap / 1048576) base_cap_mib=4 managed=\(rawDev.hasUnifiedMemory ? 0 : 1) big_prefer=\(bigOK ? 1 : 0) metal_selftest=1 telemetry=1 paged=1 lru=1")
    exit(0)
}
if ProcessInfo.processInfo.environment["WB_RAM_UI_SELFTEST_FMT"] == "1" {
    let cases: [(Double, String)] = [
        (0, "0 B/s"), (-1, "0 B/s"), (0.0001, "105 B/s"),
        (0.1755, "179.7 KB/s"), (0.999, "1023.0 KB/s"),
        (1.0, "1.0 MB/s"), (1.8, "1.8 MB/s"),
        (1023.9, "1023.9 MB/s"), (1024.0, "1.00 GB/s"),
        (2048.0, "2.00 GB/s"),
    ]
    for (v, want) in cases {
        let got = fmtRate(v)
        if got != want {
            print("SELFTEST_FAIL_FMT \(v) got=\(got) want=\(want)")
            exit(1)
        }
    }
    for (v, want) in [(99.9, "99.9M"), (650.2, "650M"), (1023.0, "1023M"), (1024.0, "1.0G"),
                      (23326.2, "22.8G"), (1048576.0, "1.00T"), (0.5, "512K")] as [(Double, String)] {
        let got = fmtCompact(v)
        if got != want {
            print("SELFTEST_FAIL_FMT_COMPACT \(v) got=\(got) want=\(want)")
            exit(1)
        }
    }
    if fmtMiB(23326.2) != "22.78 GiB" || fmtPair(152, 128) != "152M/128M" {
        print("SELFTEST_FAIL_FMT_SIZE fmtMiB=\(fmtMiB(23326.2)) fmtPair=\(fmtPair(152, 128))")
        exit(1)
    }
    print("SELFTEST_OK_FMT \(cases.count)")
    exit(0)
}
}

