import Foundation
import Combine

/// 显存卷内顶层目录占用（按第一级目录聚合，用于展示哪些内容在占用显存）
struct VramDirUsage: Identifiable, Equatable {
    let name: String
    let bytes: Double
    let files: Int
    var id: String { name }
}

struct VramFileUsage: Identifiable, Equatable {
    let path: String
    let bytes: Double
    var id: String { path }
}

/// GPU 客户端进程（ioreg IOUserClientCreator 聚合；系统不公开按进程显存字节）
struct GpuClientUsage: Identifiable, Equatable {
    let pid: Int
    let name: String
    let clients: Int
    var id: String { "\(pid)-\(name)" }
}

/// 显存优先放置层条目（来自 vram_tier_status.json entries）
struct TierEntry: Identifiable, Equatable {
    let key: String
    let path: String
    let name: String
    let category: String
    let tier: String        // vram / ram / disk
    let status: String
    let reason: String
    let bytesMiB: Double
    let heat: String        // cold / hot / unknown
    let realtime: Bool
    let vramFit: Double
    let auto: Bool
    let dominant: String
    var id: String { key }
}

/// 显存优先放置层未纳入/跳过原因（来自 vram_tier_status.json skipped）
struct TierSkipNote: Identifiable, Equatable {
    let key: String
    let name: String
    let path: String
    let sizeMiB: Double
    let reason: String
    let heat: String
    let realtime: Bool
    var id: String { key + "|" + reason }
}

/// 显存卷（VRAM NFS）App 侧模型：
/// - 读取后台 root 守护（local.wb.ram-vramfs）写入的 vramfs_status.json / vramfs_stats.json；
/// - 把开关与容量写入 vramfs_desired.json（守护轮询执行，App 不再弹密码）；
/// - 额外通过 ioreg 读取独显真实显存占用/空闲，直观显示系统口径显存情况。
final class VramVolumeModel: ObservableObject {
    static let shared = VramVolumeModel()

    static let stateDir: String = {
        if let e = ProcessInfo.processInfo.environment["WB_RAM_HOME"], !e.isEmpty { return e }
        return NSHomeDirectory() + "/Library/Application Support/RAMCacheManager"
    }()
    static let desiredPath = stateDir + "/vramfs_desired.json"
    static let statusPath = stateDir + "/vramfs_status.json"
    static let statsPath = stateDir + "/vramfs_stats.json"

    // 用户期望（desired.json，App 独占写入）
    @Published private(set) var enabled: Bool = false
    @Published private(set) var auto: Bool = true
    @Published private(set) var manualMib: Int = 256

    // 运行状态（status.json，由守护写入）
    @Published private(set) var installed: Bool = false
    @Published private(set) var daemonAlive: Bool = false
    @Published private(set) var mounted: Bool = false
    @Published private(set) var mountPoint: String = "/Volumes/RAMCacheVRAM"
    @Published private(set) var quotaMiB: Int = 0
    @Published private(set) var hardLimitMiB: Int = 0
    @Published private(set) var usedMiB: Double = 0
    @Published private(set) var allocatedMiB: Double = 0
    @Published private(set) var device: String = ""
    @Published private(set) var gpuGlobalMiB: Int = 0
    @Published private(set) var reads: Int = 0
    @Published private(set) var writes: Int = 0
    @Published private(set) var readBytes: Double = 0
    @Published private(set) var writeBytes: Double = 0
    @Published private(set) var readBps: Double = 0
    @Published private(set) var writeBps: Double = 0
    // 当日累计（来自 vramfs_stats.json 的 today_* 字段；同日重启续接、跨日归零）
    @Published private(set) var todayReadBytes: Double = 0
    @Published private(set) var todayWriteBytes: Double = 0
    @Published private(set) var todayHasStats: Bool = false
    // 卷内有效数据（文件大小之和；区别于按 1MiB 块分配的 usedMiB/allocatedMiB）
    @Published private(set) var dataMiB: Double = 0
    @Published private(set) var fileCount: Int = 0
    @Published private(set) var serverPid: Int = 0
    @Published private(set) var lastError: String = ""
    @Published private(set) var uptimeS: Double = 0
    @Published private(set) var statusEnabled: Bool = false
    @Published private(set) var statusUpdatedAt: Double = 0
    @Published private(set) var desiredChangedAt: TimeInterval = 0
    @Published private(set) var desiredError: String = ""

    // 显存内容明细：显存卷顶层目录/文件 + GPU 调用进程
    @Published private(set) var vramDirs: [VramDirUsage] = []
    @Published private(set) var vramTopFiles: [VramFileUsage] = []
    @Published private(set) var gpuClients: [GpuClientUsage] = []

    // 系统口径 GPU 显存（ioreg IOAccelerator · PerformanceStatistics，含全部进程）
    // 总量 ≈ 活跃已用 + 系统可回收缓存 + 空闲；与显存卷自身占用（usedMiB）是两套口径。
    @Published private(set) var gpuInUseMiB: Double = 0
    @Published private(set) var gpuReclaimMiB: Double = 0
    @Published private(set) var gpuFreeMiB: Double = 0

    // 显存优先智能缓存放置层状态（Engine/.ram_vram_tier.py 写入 vram_tier_status.json）
    @Published private(set) var tierActive: Bool = false
    @Published private(set) var tierReason: String = ""
    @Published private(set) var tierVramCount: Int = 0
    @Published private(set) var tierRamCount: Int = 0
    @Published private(set) var tierDiskCount: Int = 0
    @Published private(set) var tierVramMiB: Double = 0
    @Published private(set) var tierRamMiB: Double = 0
    @Published private(set) var tierDiskMiB: Double = 0
    @Published private(set) var tierNames: [String] = []
    @Published private(set) var tierEntries: [TierEntry] = []
    @Published private(set) var tierSkipped: [TierSkipNote] = []
    @Published private(set) var tierCapMiB: Double = 0
    @Published private(set) var tierVramFreeMiB: Double = 0
    @Published private(set) var tierRamBudgetMiB: Double = 0
    @Published private(set) var tierRamUsedMiB: Double = 0
    @Published private(set) var tierMemAvailMiB: Double = 0
    @Published private(set) var tierRamPressure: Bool = false
    @Published private(set) var tierLearnCold: Int = 0
    @Published private(set) var tierLearnHot: Int = 0
    @Published private(set) var tierLearnRealtime: Int = 0
    @Published private(set) var tierLearnUnknown: Int = 0
    @Published private(set) var tierDiscoverEnabled: Bool = false
    @Published private(set) var tierDiscoverFound: Int = 0
    @Published private(set) var tierUpdatedAt: Double = 0

    @Published private(set) var busy: Bool = false
    @Published private(set) var installing: Bool = false
    @Published private(set) var message: String = ""

    private var timer: Timer?
    private var gpuTimer: Timer?
    private var manualWork: DispatchWorkItem?
    private var lastSignature: String = ""
    private var lastTierSig: String = ""
    private var lastStatsSig: String = ""
    private var lastGpuFetch: TimeInterval = 0
    private var lastClientsFetch: TimeInterval = 0
    private var lastContentScan: TimeInterval = 0
    private var lastContentKey: String = ""
    private var lastDesiredRaw: String = ""

    init() {
        loadDesired()
        // 2s 轮询状态文件（降频减少 SwiftUI 重算与主线程抖动）；变更由 sig 去重，不重复发布
        let t = Timer(timeInterval: 2.0, repeats: true) { [weak self] _ in self?.refresh() }
        RunLoop.main.add(t, forMode: .common)
        timer = t
        // 立即读一次，避免面板首次显示为空
        refresh()
        refreshGpu()
        // GPU ioreg 5s 一次（原 3s），内部仍限流 4s
        let g = Timer(timeInterval: 5.0, repeats: true) { [weak self] _ in self?.refreshGpu() }
        RunLoop.main.add(g, forMode: .common)
        gpuTimer = g
    }

    deinit {
        timer?.invalidate()
        gpuTimer?.invalidate()
    }

    // MARK: - Desired 读写

    private func loadDesired() {
        guard let data = FileManager.default.contents(atPath: Self.desiredPath) else { return }
        lastDesiredRaw = String(data: data, encoding: .utf8) ?? ""
        guard let j = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else { return }
        enabled = (j["enabled"] as? Bool) ?? false
        auto = (j["auto"] as? Bool) ?? true
        manualMib = max(64, min(1024, (j["size_mib"] as? NSNumber)?.intValue ?? 256))
        desiredChangedAt = (j["updated"] as? NSNumber)?.doubleValue ?? Date().timeIntervalSince1970
    }

    /// 外部修改 desired（或 App 内存与文件不一致）时同步，避免界面显示与守护执行状态脱节。
    private func syncDesiredFromDisk() {
        guard let data = FileManager.default.contents(atPath: Self.desiredPath) else { return }
        let raw = String(data: data, encoding: .utf8) ?? ""
        if raw == lastDesiredRaw { return }
        lastDesiredRaw = raw
        guard let j = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else { return }
        let e = (j["enabled"] as? Bool) ?? false
        let a = (j["auto"] as? Bool) ?? true
        let m = max(64, min(1024, (j["size_mib"] as? NSNumber)?.intValue ?? 256))
        if e != enabled {
            enabled = e
            desiredChangedAt = Date().timeIntervalSince1970
            if e { busy = installed; message = installed ? "正在启动显存卷…" : "未安装显存卷守护" }
            else { busy = installed; message = installed ? "正在卸载并释放显存…" : "已关闭" }
        }
        auto = a
        manualMib = m
    }

    @discardableResult
    private func writeDesired() -> Bool {
        let obj: [String: Any] = ["enabled": enabled, "auto": auto, "size_mib": manualMib,
                                  "updated": Date().timeIntervalSince1970]
        do {
            let data = try JSONSerialization.data(withJSONObject: obj, options: [.prettyPrinted, .sortedKeys])
            try FileManager.default.createDirectory(atPath: Self.stateDir, withIntermediateDirectories: true)
            try data.write(to: URL(fileURLWithPath: Self.desiredPath), options: .atomic)
            lastDesiredRaw = String(data: data, encoding: .utf8) ?? ""
            desiredError = ""
            return true
        } catch {
            desiredError = error.localizedDescription
            return false
        }
    }

    // MARK: - 用户操作

    func setEnabled(_ on: Bool) {
        let prev = enabled
        enabled = on
        desiredChangedAt = Date().timeIntervalSince1970
        guard writeDesired() else {
            enabled = prev
            message = "写入显存卷设置失败：\(desiredError)"
            return
        }
        if on {
            if installed {
                busy = true
                message = "正在启动显存卷…"
            } else {
                message = "未安装显存卷守护：请先点「安装显存卷守护」（仅一次管理员授权）"
            }
        } else {
            busy = installed
            message = installed ? "正在卸载并释放显存…" : "已关闭"
        }
        refresh()
    }

    func setAuto(_ on: Bool) {
        let prev = auto
        auto = on
        guard writeDesired() else {
            auto = prev
            message = "写入容量模式失败：\(desiredError)"
            return
        }
        message = on ? "已切换为自动调节容量（按占用学习扩缩）" : "已切换为手动容量"
    }

    func setManualMib(_ mib: Int) {
        manualMib = max(64, min(1024, mib))
        message = String(format: "手动容量 %d MiB（超过设备上限会自动截断）", manualMib)
        manualWork?.cancel()
        let w = DispatchWorkItem { [weak self] in
            guard let self = self else { return }
            if !self.writeDesired() { self.message = "写入手动容量失败：\(self.desiredError)" }
        }
        manualWork = w
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.4, execute: w)
    }

    /// 通过一次管理员授权安装/更新 root 守护（之后开关不再弹密码）。
    func installDaemon() {
        guard !installing else { return }
        let repo = DaemonSupervisor.shared.repoRoot
        let script = repo + "/Scripts/安装.command"
        guard FileManager.default.fileExists(atPath: script) else {
            message = "缺少安装脚本：\(script)"
            return
        }
        installing = true
        message = "正在请求管理员授权安装显存卷守护（仅一次）…"
        func shQuote(_ v: String) -> String { "'" + v.replacingOccurrences(of: "'", with: "'\\''") + "'" }
        let apple = "on run argv\n"
            + "set p to item 1 of argv\n"
            + "do shell script \"/usr/bin/env WB_INSTALL_ALREADY_ROOT=1 WB_INSTALL_VRAM_ONLY=1 WB_RAM_HOME=\(shQuote(Self.stateDir)) /bin/bash \" & quoted form of p with administrator privileges\n"
            + "end run"
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let p = Process()
            p.executableURL = URL(fileURLWithPath: "/usr/bin/osascript")
            p.arguments = ["-e", apple, script]
            let pipe = Pipe()
            p.standardError = pipe
            p.standardOutput = pipe
            var ok = false
            var outText = ""
            do {
                try p.run()
                p.waitUntilExit()
                ok = p.terminationStatus == 0
                let d = pipe.fileHandleForReading.readDataToEndOfFile()
                outText = String(data: d, encoding: .utf8) ?? ""
            } catch {
                outText = "\(error)"
            }
            DispatchQueue.main.async {
                self?.installing = false
                if ok {
                    if outText.contains("未检测到可用 GPU") {
                        self?.message = "本机未检测到可用 GPU：显存卷不可用，已按默认内存盘规则运行"
                    } else {
                        self?.message = "显存卷守护已安装，可用开关直接启动（不再需要密码）"
                    }
                } else {
                    // osascript 授权失败时输出常含多行重复 policy 报错；按行去重再截断，避免重复拼接。
                    let seen = NSMutableSet()
                    let lines = outText.split(separator: "\n").compactMap { line -> String? in
                        let s = line.trimmingCharacters(in: .whitespaces)
                        guard !s.isEmpty else { return nil }
                        if seen.contains(s) { return nil }
                        seen.add(s)
                        return s
                    }
                    let t = lines.joined(separator: "；")
                    if outText.contains("Brokered program policy check") || outText.contains("policy check unavailable") {
                        // App 由受限会话启动时 AppleScript 授权代理不可用：给出可直接执行的终端命令，
                        // 不再把重复 policy 报错截断后当作安装失败原因展示。
                        self?.message = "授权代理不可用：请在终端执行 sudo launchctl kickstart -k system/local.wb.ram-vramfs 加载最新守护"
                    } else {
                        self?.message = "安装未完成：\(t.isEmpty ? "已取消或授权失败" : String(t.prefix(120)))"
                    }
                }
                self?.lastSignature = ""
                self?.refresh()
            }
        }
    }

    /// 重启所有（含显存盘）：以一次管理员授权 `launchctl kickstart -k system/local.wb.ram-vramfs`
    /// 重启显存卷 root 守护（服务进程用最新二进制重建 + 重新挂载卷，清空卷内易失缓存）。
    /// 完成后主线程回调 (ok, 说明)；失败不改动显存盘状态。
    func restartDaemon(completion: @escaping (Bool, String) -> Void) {
        guard !installing else {
            completion(false, "显存卷守护正在更新中，请稍候")
            return
        }
        installing = true
        message = "正在请求管理员授权重启显存卷守护…"
        let apple = "do shell script \"/bin/launchctl kickstart -k system/local.wb.ram-vramfs\" with administrator privileges"
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let p = Process()
            p.executableURL = URL(fileURLWithPath: "/usr/bin/osascript")
            p.arguments = ["-e", apple]
            let pipe = Pipe()
            p.standardError = pipe
            p.standardOutput = pipe
            var ok = false
            var outText = ""
            do {
                try p.run()
                p.waitUntilExit()
                ok = p.terminationStatus == 0
                let d = pipe.fileHandleForReading.readDataToEndOfFile()
                outText = String(data: d, encoding: .utf8) ?? ""
            } catch {
                outText = "\(error)"
            }
            DispatchQueue.main.async {
                self?.installing = false
                let t = outText.trimmingCharacters(in: .whitespacesAndNewlines)
                if ok {
                    self?.message = "显存卷守护已重启"
                    completion(true, "显存卷守护已重启")
                } else {
                    let msg: String
                    if t.contains("User canceled") || t.contains("用户取消") || t.contains("-128") {
                        msg = "已取消授权：未重启显存卷守护"
                    } else if t.contains("Brokered program policy check") || t.contains("policy check unavailable") {
                        msg = "授权代理不可用：请在终端执行 sudo launchctl kickstart -k system/local.wb.ram-vramfs"
                    } else {
                        msg = "显存卷守护重启未完成：\(t.isEmpty ? "未知错误" : String(t.prefix(120)))"
                    }
                    self?.message = msg
                    completion(false, msg)
                }
                self?.lastSignature = ""
                self?.refresh()
            }
        }
    }

    // MARK: - 状态读取

    private static func num(_ j: [String: Any], _ k: String) -> Double {
        (j[k] as? NSNumber)?.doubleValue ?? 0
    }
    private static func intv(_ j: [String: Any], _ k: String) -> Int {
        (j[k] as? NSNumber)?.intValue ?? 0
    }

    /// 读取显存优先放置层报告（不存在则显示未生效；解析失败保持默认不阻塞界面）
    private func loadTierStatus() {
        let path = Self.stateDir + "/vram_tier_status.json"
        guard let data = FileManager.default.contents(atPath: path),
              let j = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else {
            if lastTierSig != "none" {
                lastTierSig = "none"
                tierActive = false; tierReason = ""; tierVramCount = 0
                tierRamCount = 0; tierDiskCount = 0; tierVramMiB = 0; tierRamMiB = 0; tierDiskMiB = 0
                tierNames = []; tierEntries = []; tierSkipped = []
                tierCapMiB = 0; tierVramFreeMiB = 0; tierRamBudgetMiB = 0; tierRamUsedMiB = 0
                tierMemAvailMiB = 0; tierRamPressure = false
                tierLearnCold = 0; tierLearnHot = 0; tierLearnRealtime = 0; tierLearnUnknown = 0
                tierDiscoverEnabled = false; tierDiscoverFound = 0; tierUpdatedAt = 0
            }
            return
        }
        let active = (j["vram_active"] as? Bool) ?? false
        let reason = (j["reason"] as? String) ?? ""
        let counts = (j["counts"] as? [String: Any]) ?? [:]
        let vc = (counts["vram"] as? NSNumber)?.intValue ?? 0
        let rc = (counts["ram"] as? NSNumber)?.intValue ?? 0
        let dc = (counts["disk"] as? NSNumber)?.intValue ?? 0
        let budgets = (j["budgets"] as? [String: Any]) ?? [:]
        let cap = (budgets["vram_cap_mib"] as? NSNumber)?.doubleValue ?? 0
        let vfree = (budgets["vram_free_mib"] as? NSNumber)?.doubleValue
            ?? (j["vram_free_mib"] as? NSNumber)?.doubleValue ?? 0
        let rbud = (budgets["ram_budget_mib"] as? NSNumber)?.doubleValue ?? 0
        let rused = (budgets["ram_used_mib"] as? NSNumber)?.doubleValue ?? 0
        let mavail = (budgets["mem_avail_mib"] as? NSNumber)?.doubleValue ?? 0
        let pres = (budgets["ram_pressure"] as? Bool) ?? false
        let learn = (j["learn"] as? [String: Any]) ?? [:]
        let lCold = (learn["cold"] as? NSNumber)?.intValue ?? 0
        let lHot = (learn["hot"] as? NSNumber)?.intValue ?? 0
        let lRt = (learn["realtime"] as? NSNumber)?.intValue ?? 0
        let lUnk = (learn["unknown"] as? NSNumber)?.intValue ?? 0
        let disc = (j["discover"] as? [String: Any]) ?? [:]
        let dEn = (disc["enabled"] as? Bool) ?? false
        let dFound = (disc["found"] as? NSNumber)?.intValue ?? 0
        let ts = (j["ts"] as? NSNumber)?.doubleValue ?? 0

        var items: [TierEntry] = []
        var sumV = 0.0, sumR = 0.0, sumD = 0.0
        let entries = (j["entries"] as? [String: Any]) ?? [:]
        for (k, v) in entries {
            guard let e = v as? [String: Any] else { continue }
            let p = (e["path"] as? String) ?? k
            let tier = (e["tier"] as? String) ?? ""
            let b = (e["bytes"] as? NSNumber)?.doubleValue ?? 0
            let mib = b / 1048576.0
            if tier == "vram" { sumV += mib } else if tier == "ram" { sumR += mib } else { sumD += mib }
            let base = URL(fileURLWithPath: p).lastPathComponent
            items.append(TierEntry(
                key: k, path: p, name: base.isEmpty ? k : base,
                category: (e["category"] as? String) ?? "缓存",
                tier: tier, status: (e["status"] as? String) ?? "",
                reason: (e["reason"] as? String) ?? "",
                bytesMiB: mib,
                heat: (e["heat"] as? String) ?? "unknown",
                realtime: (e["realtime"] as? Bool) ?? false,
                vramFit: (e["vram_fit"] as? NSNumber)?.doubleValue ?? 0,
                auto: (e["auto"] as? Bool) ?? false,
                dominant: (e["dominant"] as? String) ?? ""))
        }
        items.sort { $0.bytesMiB > $1.bytesMiB }
        var skips: [TierSkipNote] = []
        if let arr = j["skipped"] as? [[String: Any]] {
            for s in arr {
                let p = (s["path"] as? String) ?? ""
                let base = URL(fileURLWithPath: p).lastPathComponent
                skips.append(TierSkipNote(
                    key: (s["key"] as? String) ?? base,
                    name: base.isEmpty ? ((s["key"] as? String) ?? "—") : base,
                    path: p,
                    sizeMiB: (s["size_mib"] as? NSNumber)?.doubleValue ?? 0,
                    reason: (s["reason"] as? String) ?? "",
                    heat: (s["heat"] as? String) ?? "",
                    realtime: (s["realtime"] as? Bool) ?? false))
            }
        }
        let names = items.prefix(4).map { $0.name }
        let detailSig = items.map { "\($0.key):\($0.tier):\($0.status):\($0.heat):\($0.reason)" }.joined(separator: "|")
        let skipSig = skips.map { "\($0.key):\($0.reason)" }.joined(separator: "|")
        let sig = "\(active)|\(reason)|\(vc)|\(rc)|\(dc)|\(String(format: "%.2f", sumV))|\(names.joined(separator: ","))|\(cap)|\(rbud)|\(rused)|\(pres)|\(lCold)|\(lHot)|\(lRt)|\(lUnk)|\(dEn)|\(dFound)|\(detailSig)|\(skipSig)"
        if sig == lastTierSig { return }
        lastTierSig = sig
        tierActive = active
        tierReason = reason
        tierVramCount = vc
        tierRamCount = rc
        tierDiskCount = dc
        tierVramMiB = sumV
        tierRamMiB = sumR
        tierDiskMiB = sumD
        tierNames = names
        tierEntries = items
        tierSkipped = skips
        tierCapMiB = cap
        tierVramFreeMiB = vfree
        tierRamBudgetMiB = rbud
        tierRamUsedMiB = rused
        tierMemAvailMiB = mavail
        tierRamPressure = pres
        tierLearnCold = lCold
        tierLearnHot = lHot
        tierLearnRealtime = lRt
        tierLearnUnknown = lUnk
        tierDiscoverEnabled = dEn
        tierDiscoverFound = dFound
        tierUpdatedAt = ts
    }

    private static func dayString(_ d: Date = Date()) -> String {
        let f = DateFormatter()
        f.locale = Locale(identifier: "en_US_POSIX")
        f.dateFormat = "yyyy-MM-dd"
        return f.string(from: d)
    }

    /// 读取显存服务每秒写入的统计快照：当日累计读写与有效数据量。
    /// 旧版服务无 today_* 字段时：若服务是今天启动的，则本次挂载累计即今日累计。
    private func loadVramStats() {
        var tr = 0.0, tw = 0.0, dm = 0.0
        var has = false
        let today = Self.dayString()
        if let data = FileManager.default.contents(atPath: Self.statsPath),
           let j = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] {
            dm = Self.num(j, "data_mib")
            if let day = j["day"] as? String, !day.isEmpty {
                if day == today {
                    tr = Self.num(j, "today_read_bytes")
                    tw = Self.num(j, "today_write_bytes")
                    has = true
                }
            } else if j["today_read_bytes"] != nil {
                tr = Self.num(j, "today_read_bytes")
                tw = Self.num(j, "today_write_bytes")
                has = true
            }
        }
        if !has && mounted && uptimeS > 0 {
            let started = Date().timeIntervalSince1970 - uptimeS
            if Self.dayString(Date(timeIntervalSince1970: started)) == today {
                tr = readBytes
                tw = writeBytes
                has = true
            }
        }
        if !mounted && !statusEnabled {
            tr = 0; tw = 0; has = false; dm = 0
        }
        let sig = "\(has)|\(Int(tr))|\(Int(tw))|\(String(format: "%.2f", dm))|\(mounted)|\(statusEnabled)"
        if sig == lastStatsSig { return }
        lastStatsSig = sig
        todayReadBytes = tr
        todayWriteBytes = tw
        todayHasStats = has
        dataMiB = dm
    }

    func refresh() {
        let now = Date().timeIntervalSince1970
        loadTierStatus()
        loadVramStats()
        syncDesiredFromDisk()
        guard let data = FileManager.default.contents(atPath: Self.statusPath),
              let j = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else {
            let sig = "no-status|\(installed)|\(enabled)"
            if sig != lastSignature {
                lastSignature = sig
                installed = false
                daemonAlive = false
                mounted = false
            }
            if enabled { message = "未安装显存卷守护：请点「安装显存卷守护」（仅一次管理员授权）" }
            return
        }
        let hb = Self.num(j, "heartbeat")
        let alive = now - hb < 15
        let sEnabled = (j["enabled"] as? Bool) ?? false
        let sMounted = (j["mounted"] as? Bool) ?? false
        let sErr = (j["last_error"] as? String) ?? ""
        let sDevice = (j["device"] as? String) ?? ""
        let sMount = (j["mount_point"] as? String) ?? "/Volumes/RAMCacheVRAM"
        let sQuota = Self.intv(j, "quota_mib")
        let sHard = Self.intv(j, "hard_limit_mib")
        let sUsed = Self.num(j, "used_mib")
        let sAlloc = Self.num(j, "allocated_mib")
        let sReads = Self.intv(j, "reads")
        let sWrites = Self.intv(j, "writes")
        let sRB = Self.num(j, "read_bytes")
        let sWB = Self.num(j, "write_bytes")
        let sRBps = Self.num(j, "read_bps")
        let sWBps = Self.num(j, "write_bps")
        let sFiles = Self.intv(j, "files")
        let sPid = Self.intv(j, "server_pid")
        let sUptime = Self.num(j, "uptime_s")
        let sDrv = (j["device"] as? String) ?? ""
        let sGpuGlob = Self.intv(j, "gpu_global_mib")
        let sKind = (j["kind"] as? String) ?? ""
        let dev = sDevice.isEmpty ? sDrv : (sKind == "host" ? "主机内存（无 GPU 回退）" : sDevice)
        let sig = [String(alive), String(sEnabled), String(sMounted), sErr, dev,
                   String(sQuota), String(sHard), String(format: "%.3f", sUsed),
                   String(format: "%.3f", sAlloc), String(sReads), String(sWrites),
                   String(format: "%.0f", sRB), String(format: "%.0f", sWB),
                   String(format: "%.0f", sRBps), String(format: "%.0f", sWBps),
                   String(sFiles), String(sPid), sMount, String(sGpuGlob),
                   String(Int(sUptime / 60))].joined(separator: "|")
        if sig == lastSignature { return }
        lastSignature = sig

        installed = (j["daemon"] as? Bool) ?? false
        daemonAlive = alive
        mounted = sMounted
        mountPoint = sMount
        quotaMiB = sQuota
        hardLimitMiB = sHard
        usedMiB = sUsed
        allocatedMiB = sAlloc
        device = dev
        gpuGlobalMiB = sGpuGlob
        reads = sReads
        writes = sWrites
        readBytes = sRB
        writeBytes = sWB
        readBps = sRBps
        writeBps = sWBps
        fileCount = sFiles
        serverPid = sPid
        lastError = sErr
        uptimeS = sUptime
        statusEnabled = sEnabled
        statusUpdatedAt = Self.num(j, "updated")
        if !sMounted { vramDirs = []; vramTopFiles = [] }

        // 收敛 busy 与提示
        if busy {
            if enabled {
                if alive && sEnabled && sMounted { busy = false; message = "" }
                else if !alive { busy = false; message = "显存卷守护未运行，请重新安装或检查 launchctl print system/local.wb.ram-vramfs" }
            } else {
                if !sEnabled && !sMounted { busy = false; message = "已关闭显存卷并释放显存" }
            }
        }
        if enabled && !alive {
            message = "显存卷守护未运行：launchctl print system/local.wb.ram-vramfs"
        } else if enabled && alive && !sEnabled && Date().timeIntervalSince1970 - desiredChangedAt > 5 {
            message = "显存卷守护未响应开关：请重启守护（重新安装）或重启电脑"
        } else if enabled && !sErr.isEmpty {
            message = sErr
        } else if !enabled && !sEnabled && !sMounted && !busy && message.hasPrefix("正在") {
            message = "已关闭显存卷并释放显存"
        } else if enabled && sEnabled && sMounted && !busy && message.hasPrefix("正在启动") {
            message = "显存卷已挂载：\(sMount)"
        }
    }

    // MARK: - 系统 GPU 显存（ioreg）

    private func refreshGpu() {
        let now = Date().timeIntervalSince1970
        if now - lastGpuFetch < 4.0 { return }
        lastGpuFetch = now
        let mp = mountPoint
        let mountedNow = mounted
        // 内容明细仅按固定 60s 周期（或挂载状态切换）扫描。
        // 不能随 usedMiB/allocatedMiB 变化触发：构建写入期间每 4s 会全卷枚举最多 6000 项，
        // 经 NFS 产生大量 LOOKUP/GETATTR RPC 反过来拖慢编译与显存卷服务。
        let contentKey = "\(mountedNow)"
        let nowMain = Date().timeIntervalSince1970
        let scanContent = mountedNow && (nowMain - lastContentScan >= 60.0 || contentKey != lastContentKey)
        if scanContent {
            lastContentScan = nowMain
            lastContentKey = contentKey
        }
        DispatchQueue.global(qos: .utility).async { [weak self] in
            let p = Process()
            p.executableURL = URL(fileURLWithPath: "/usr/sbin/ioreg")
            p.arguments = ["-r", "-d", "1", "-c", "IOAccelerator"]
            let pipe = Pipe()
            p.standardOutput = pipe
            p.standardError = Pipe()
            var text = ""
            do {
                try p.run()
                let d = pipe.fileHandleForReading.readDataToEndOfFile()
                p.waitUntilExit()
                text = String(data: d, encoding: .utf8) ?? ""
            } catch {
                return
            }
            func val(_ pat: String, in s: String) -> Double? {
                guard let re = try? NSRegularExpression(pattern: pat) else { return nil }
                let ns = s as NSString
                guard let m = re.firstMatch(in: s, range: NSRange(location: 0, length: ns.length)),
                      m.numberOfRanges >= 2 else { return nil }
                return Double(ns.substring(with: m.range(at: 1)))
            }
            // 只取含 vramFreeBytes 的独显加速器条目（避免混入核显/其它条目）；
            // 数值来自顶层 PerformanceStatistics 行（整机口径，含全部进程；不是显存卷自身占用）。
            var used = 0.0, free = 0.0, reclaim = 0.0
            for block in text.components(separatedBy: "+-o ") where block.contains("\"vramFreeBytes\"") {
                let lines = block.components(separatedBy: "\n")
                let statsLine = lines.first { $0.contains("\"PerformanceStatistics\" = {") } ?? block
                if let u = val("\"inUseVidMemoryBytes\"=(\\d+)", in: statsLine) { used = u / 1048576.0 }
                if let r = val("\"orphanedReusableVidMemoryBytes\"=(\\d+)", in: statsLine) { reclaim = r / 1048576.0 }
                if let f = val("\"vramFreeBytes\"=(\\d+)", in: statsLine) { free = f / 1048576.0 }
                break
            }
            // 显存卷内容明细（按需扫描；跳过隐藏文件，最多 6000 项）
            var dirsOut: [VramDirUsage]? = nil
            var topOut: [VramFileUsage]? = nil
            if scanContent {
                var dirBytes: [String: (Double, Int)] = [:]
                var fileList: [(String, Double)] = []
                if let en = FileManager.default.enumerator(at: URL(fileURLWithPath: mp, isDirectory: true),
                                                          includingPropertiesForKeys: [.isRegularFileKey, .fileSizeKey],
                                                          options: [.skipsHiddenFiles]) {
                    var n = 0
                    for case let u as URL in en {
                        n += 1
                        if n > 6000 { break }
                        guard let v = try? u.resourceValues(forKeys: [.isRegularFileKey, .fileSizeKey]),
                              v.isRegularFile == true else { continue }
                        let size = Double(v.fileSize ?? 0)
                        let rel = u.path.hasPrefix(mp) ? String(u.path.dropFirst(mp.count)).trimmingCharacters(in: CharacterSet(charactersIn: "/")) : u.lastPathComponent
                        let top = rel.split(separator: "/").first.map(String.init) ?? "(root)"
                        var e = dirBytes[top] ?? (0, 0)
                        e.0 += size; e.1 += 1
                        dirBytes[top] = e
                        fileList.append((rel, size))
                    }
                }
                dirsOut = dirBytes.map { VramDirUsage(name: $0.key, bytes: $0.value.0, files: $0.value.1) }
                    .sorted { $0.bytes > $1.bytes }
                topOut = Array(fileList.sorted { $0.1 > $1.1 }.prefix(4)
                    .map { VramFileUsage(path: $0.0, bytes: $0.1) })
            }

            // GPU 调用进程（每 60s 拉一次：ioreg -l -w 0 输出很大，降低频率减少 CPU/IO 开销）
            var clients: [GpuClientUsage]? = nil
            let nowT = Date().timeIntervalSince1970
            if nowT - (self?.lastClientsFetch ?? 0) >= 60.0 {
                self?.lastClientsFetch = nowT
                let p2 = Process()
                p2.executableURL = URL(fileURLWithPath: "/usr/sbin/ioreg")
                p2.arguments = ["-r", "-c", "IOAccelerator", "-l", "-w", "0"]
                let pipe2 = Pipe()
                p2.standardOutput = pipe2
                p2.standardError = Pipe()
                if (try? p2.run()) != nil {
                    let d2 = pipe2.fileHandleForReading.readDataToEndOfFile()
                    p2.waitUntilExit()
                    let t2 = String(data: d2, encoding: .utf8) ?? ""
                    if let re = try? NSRegularExpression(pattern: "\"IOUserClientCreator\" = \"pid (\\d+), ([^\"]+)\"") {
                        var agg: [String: GpuClientUsage] = [:]
                        let ns = t2 as NSString
                        for m in re.matches(in: t2, range: NSRange(location: 0, length: ns.length)) {
                            guard m.numberOfRanges >= 3 else { continue }
                            let pid = Int(ns.substring(with: m.range(at: 1))) ?? 0
                            let name = ns.substring(with: m.range(at: 2))
                            let key = "\(pid)-\(name)"
                            let old = agg[key]
                            agg[key] = GpuClientUsage(pid: pid, name: name, clients: (old?.clients ?? 0) + 1)
                        }
                        clients = agg.values.sorted { ($0.clients, $0.name) > ($1.clients, $1.name) }
                    }
                }
            }
            DispatchQueue.main.async {
                self?.gpuInUseMiB = used
                self?.gpuReclaimMiB = reclaim
                self?.gpuFreeMiB = free
                if let d = dirsOut { self?.vramDirs = d }
                if let t = topOut { self?.vramTopFiles = t }
                if let c = clients { self?.gpuClients = c }
            }
        }
    }

    // MARK: - 文本派生

    static func mib(_ bytes: Double) -> String {
        let b = max(0, bytes)
        if b >= 1024 * 1024 * 1024 { return String(format: "%.2f GiB", b / 1073741824.0) }
        if b >= 1024 * 1024 { return String(format: "%.1f MiB", b / 1048576.0) }
        if b >= 1024 { return String(format: "%.0f KiB", b / 1024.0) }
        return "\(Int(b)) B"
    }

    static func rate(_ bps: Double) -> String {
        let b = max(0, bps)
        if b >= 1024 * 1024 * 1024 { return String(format: "%.2f GiB/s", b / 1073741824.0) }
        if b >= 1024 * 1024 { return String(format: "%.1f MiB/s", b / 1048576.0) }
        if b >= 1024 { return String(format: "%.0f KiB/s", b / 1024.0) }
        return "\(Int(b)) B/s"
    }

    var stateSummary: String {
        if !installed { return "守护未安装" }
        if !daemonAlive { return "守护未运行" }
        if enabled {
            if mounted && statusEnabled { return "已挂载" }
            let waited = Date().timeIntervalSince1970 - desiredChangedAt
            if waited < 4 { return "启动中…" }
            if !statusEnabled { return "守护未响应" }
            return "启动中…"
        }
        if statusEnabled || mounted { return "正在关闭…" }
        return "未开启"
    }

    var usageSummary: String {
        guard enabled && (installed || mounted) else { return "显存卷未开启" }
        let q = quotaMiB > 0 ? "\(quotaMiB) MiB" : "—"
        return String(format: "已用 %.1f MiB / 配额 %@ / 已分配显存 %.1f MiB / 文件 %d 个", usedMiB, q, allocatedMiB, fileCount)
    }

    var uptimeText: String {
        let s = Int(max(0, uptimeS))
        if s < 60 { return "\(s) 秒" }
        if s < 3600 { return "\(s / 60) 分 \(s % 60) 秒" }
        return "\(s / 3600) 时 \((s % 3600) / 60) 分"
    }

    /// 今日已过秒数（用于今日平均 IO 速度 = 今日累计字节 / 今日已过秒数）
    private var secondsSinceDayStart: Double {
        let now = Date()
        let start = Calendar.current.startOfDay(for: now)
        return max(1.0, now.timeIntervalSince(start))
    }

    var todayReadMiB: Double { todayReadBytes / 1048576.0 }
    var todayWriteMiB: Double { todayWriteBytes / 1048576.0 }

    /// 今日平均读/写速度（字节/秒）：今日累计 / 今日已过秒数；无今日数据时为 0
    var todayAvgReadBps: Double { todayHasStats ? todayReadBytes / secondsSinceDayStart : 0 }
    var todayAvgWriteBps: Double { todayHasStats ? todayWriteBytes / secondsSinceDayStart : 0 }

    /// 系统口径 GPU 显存总量 = 活跃已用 + 系统可回收缓存 + 空闲（设备总量近似）
    var gpuTotalMiB: Double { gpuInUseMiB + gpuReclaimMiB + gpuFreeMiB }

    /// 系统口径 GPU 显存说明：明确“含全部进程，不是显存卷自身占用”
    var gpuSummary: String {
        let total = gpuTotalMiB
        if total <= 0 { return "显卡显存读取中…" }
        let devTag = gpuGlobalMiB > 0 ? " · 设备标记 \(gpuGlobalMiB) MiB" : ""
        return String(format: "显卡显存（系统口径 · 全部进程合计，非显存卷占用）：活跃已用 %.1f · 系统可回收 %.1f · 空闲 %.1f / 合计 %.0f MiB%@；显存卷自身占用 %.1f MiB",
                      gpuInUseMiB, gpuReclaimMiB, gpuFreeMiB, total, devTag, usedMiB)
    }

    var tierLearnSummary: String {
        "冷缓存 \(tierLearnCold) · 热写 \(tierLearnHot) · 实时 \(tierLearnRealtime) · 未知 \(tierLearnUnknown)"
    }

    /// 内存盘回退预算（用于平衡展示）：预算为 0 或压力状态时明确提示，不再把回退项堆进内存盘
    var tierRamBudgetSummary: String {
        if tierRamPressure { return String(format: "压力 · 预算 %.0f MiB（余量不足不占真实内存）", tierRamBudgetMiB) }
        let room = max(0, tierRamBudgetMiB - tierRamUsedMiB)
        return String(format: "预算 %.0f MiB · 已用 %.0f · 余 %.0f", tierRamBudgetMiB, tierRamUsedMiB, room)
    }

    var tierVramSummary: String {
        String(format: "可用 %.0f / 上限 %.0f MiB", tierVramFreeMiB, tierCapMiB)
    }

    var gpuClientSummary: String {
        if gpuClients.isEmpty { return "GPU 调用进程：读取中…" }
        return "GPU 调用进程（ioreg 客户端数 × 进程，共 \(gpuClients.reduce(0) { $0 + $1.clients }) 个客户端；macOS 不公开按进程显存字节）"
    }

    var vramContentSummary: String {
        if !mounted { return "显存卷未挂载：暂无内容" }
        let total = vramDirs.reduce(0.0) { $0 + $1.bytes }
        if vramDirs.isEmpty { return "显存卷内暂无文件（已分配 \(String(format: "%.1f", allocatedMiB)) MiB）" }
        return String(format: "显存卷内占用 %.1f MiB（%d 个文件，按顶层目录）", total / 1048576.0, vramDirs.reduce(0) { $0 + $1.files })
    }
}
