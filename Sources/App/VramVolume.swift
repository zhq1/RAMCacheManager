import Foundation
import Combine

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
    @Published private(set) var fileCount: Int = 0
    @Published private(set) var serverPid: Int = 0
    @Published private(set) var lastError: String = ""

    // 系统口径 GPU 显存（ioreg IOAccelerator）
    @Published private(set) var gpuInUseMiB: Double = 0
    @Published private(set) var gpuFreeMiB: Double = 0

    @Published private(set) var busy: Bool = false
    @Published private(set) var installing: Bool = false
    @Published private(set) var message: String = ""

    private var timer: Timer?
    private var gpuTimer: Timer?
    private var manualWork: DispatchWorkItem?
    private var lastSignature: String = ""
    private var lastGpuFetch: TimeInterval = 0

    init() {
        loadDesired()
        let t = Timer(timeInterval: 1.0, repeats: true) { [weak self] _ in self?.refresh() }
        RunLoop.main.add(t, forMode: .common)
        timer = t
        // 立即读一次，避免面板首次显示为空
        refresh()
        refreshGpu()
        let g = Timer(timeInterval: 3.0, repeats: true) { [weak self] _ in self?.refreshGpu() }
        RunLoop.main.add(g, forMode: .common)
        gpuTimer = g
    }

    deinit {
        timer?.invalidate()
        gpuTimer?.invalidate()
    }

    // MARK: - Desired 读写

    private func loadDesired() {
        guard let data = FileManager.default.contents(atPath: Self.desiredPath),
              let j = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else { return }
        enabled = (j["enabled"] as? Bool) ?? false
        auto = (j["auto"] as? Bool) ?? true
        manualMib = max(64, min(1024, (j["size_mib"] as? NSNumber)?.intValue ?? 256))
    }

    private func writeDesired() {
        let obj: [String: Any] = ["enabled": enabled, "auto": auto, "size_mib": manualMib,
                                  "updated": Date().timeIntervalSince1970]
        guard let data = try? JSONSerialization.data(withJSONObject: obj, options: [.prettyPrinted, .sortedKeys]) else { return }
        try? FileManager.default.createDirectory(atPath: Self.stateDir, withIntermediateDirectories: true)
        try? data.write(to: URL(fileURLWithPath: Self.desiredPath), options: .atomic)
    }

    // MARK: - 用户操作

    func setEnabled(_ on: Bool) {
        enabled = on
        writeDesired()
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
        auto = on
        writeDesired()
        message = on ? "已切换为自动调节容量（按占用学习扩缩）" : "已切换为手动容量"
    }

    func setManualMib(_ mib: Int) {
        manualMib = max(64, min(1024, mib))
        message = String(format: "手动容量 %d MiB（超过设备上限会自动截断）", manualMib)
        manualWork?.cancel()
        let w = DispatchWorkItem { [weak self] in
            guard let self = self else { return }
            self.writeDesired()
        }
        manualWork = w
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.4, execute: w)
    }

    /// 通过一次管理员授权安装/更新 root 守护（之后开关不再弹密码）。
    func installDaemon() {
        guard !installing else { return }
        let repo = DaemonSupervisor.shared.repoRoot
        let script = repo + "/Scripts/安装显存卷.command"
        guard FileManager.default.fileExists(atPath: script) else {
            message = "缺少安装脚本：\(script)"
            return
        }
        installing = true
        message = "正在请求管理员授权安装显存卷守护（仅一次）…"
        let apple = "on run argv\n"
            + "set p to item 1 of argv\n"
            + "do shell script \"/usr/bin/env WB_INSTALL_ALREADY_ROOT=1 /bin/bash \" & quoted form of p with administrator privileges\n"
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
                    self?.message = "显存卷守护已安装，可用开关直接启动（不再需要密码）"
                } else {
                    let t = outText.trimmingCharacters(in: .whitespacesAndNewlines)
                    self?.message = "安装未完成：\(t.isEmpty ? "已取消或授权失败" : String(t.prefix(120)))"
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

    func refresh() {
        let now = Date().timeIntervalSince1970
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
        let sDrv = (j["device"] as? String) ?? ""
        let sGpuGlob = Self.intv(j, "gpu_global_mib")
        let sKind = (j["kind"] as? String) ?? ""
        let dev = sDevice.isEmpty ? sDrv : (sKind == "host" ? "主机内存（无 GPU 回退）" : sDevice)
        let sig = [String(alive), String(sEnabled), String(sMounted), sErr, dev,
                   String(sQuota), String(sHard), String(format: "%.3f", sUsed),
                   String(format: "%.3f", sAlloc), String(sReads), String(sWrites),
                   String(format: "%.0f", sRB), String(format: "%.0f", sWB),
                   String(format: "%.0f", sRBps), String(format: "%.0f", sWBps),
                   String(sFiles), String(sPid), sMount, String(sGpuGlob)].joined(separator: "|")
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
        if now - lastGpuFetch < 2.0 { return }
        lastGpuFetch = now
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
            // 只取含 vramFreeBytes 的独显加速器条目，避免混入核显/其它条目
            var used = 0.0, free = 0.0
            for block in text.components(separatedBy: "+-o ") where block.contains("\"vramFreeBytes\"") {
                if let u = val("\"inUseVidMemoryBytes\"=(\\d+)", in: block) { used = u / 1048576.0 }
                if let f = val("\"vramFreeBytes\"=(\\d+)", in: block) { free = f / 1048576.0 }
                break
            }
            DispatchQueue.main.async {
                self?.gpuInUseMiB = used
                self?.gpuFreeMiB = free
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
        if !enabled { return "未开启" }
        if mounted { return "已挂载" }
        return busy ? "启动中…" : "未挂载"
    }

    var usageSummary: String {
        guard enabled && installed else { return "显存卷未开启" }
        let q = quotaMiB > 0 ? "\(quotaMiB) MiB" : "—"
        return String(format: "已用 %.1f MiB / 配额 %@ / 已分配显存 %.1f MiB", usedMiB, q, allocatedMiB)
    }

    var gpuSummary: String {
        let total = gpuGlobalMiB > 0 ? gpuGlobalMiB : Int((gpuInUseMiB + gpuFreeMiB).rounded())
        if total <= 0 { return "显卡显存读取中…" }
        return String(format: "显卡显存：已用 %.1f MiB / 空闲 %.1f MiB / 总量约 %d MiB（ioreg 系统口径）",
                      gpuInUseMiB, gpuFreeMiB, total)
    }
}
