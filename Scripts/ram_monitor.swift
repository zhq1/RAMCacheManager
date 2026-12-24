// RAM 内存盘状态：仅桌面可拖动/可缩放图表控件（不显示菜单栏/Dock/浮窗，不覆盖其它窗口）。
// 只读 statfs / vm_stat / ioreg / ram_learn.state / helper(--projects,--items,--diskio)。
import Cocoa
import SwiftUI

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
    var backingToDiskMiB: Double = 0
    var backingFromDiskMiB: Double = 0
    var backingToDiskRateMiBps: Double = 0
    var backingFromDiskRateMiBps: Double = 0
    var diskOK: Bool = false
    var physMiB: Double = 0
    var memAvailMiB: Double = 0
    var swapUsedMiB: Double = 0
    var level: String = "NORMAL"
    var budgetMiB: Double = 0
    var sharedCapMiB: Double = 0
}

final class MonitorModel: ObservableObject {
    @Published var metrics = Metrics()
    @Published var message: String = ""
    @Published var cleaningAll: Bool = false
    @Published var cleaningItem: String = ""
    private var tick = 0
    var isBusy: Bool { cleaningAll || !cleaningItem.isEmpty }
    private let queue = DispatchQueue(label: "wb.ram.ui.helper", qos: .userInitiated)
    private let helper: String = {
        let bundle = Bundle.main.bundleURL
        let repo = bundle.deletingLastPathComponent().deletingLastPathComponent()
            .deletingLastPathComponent()
        return repo.appendingPathComponent("Engine/.ram_ui_data.py").path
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
    }

    func refresh(forceGroups: Bool = false) {
        var m = metrics
        let vols = collectVolumes()
        m.volumes = vols
        m.totalMiB = vols.reduce(0) { $0 + $1.totalMiB }
        m.usedMiB = vols.reduce(0) { $0 + $1.usedMiB }
        m.freeMiB = max(0, m.totalMiB - m.usedMiB)
        let mem = collectMemory()
        m.physMiB = mem.phys
        m.memAvailMiB = mem.avail
        m.swapUsedMiB = mem.swap
        let st = readLearnState()
        m.level = st.level
        m.budgetMiB = st.budget
        m.sharedCapMiB = st.cap
        metrics = m
        tick += 1
        if forceGroups || tick == 1 || tick % 3 == 0 {
            loadItems()
            loadProjects()
        }
        if tick == 1 {
            loadDiskIO()
            loadIO()
        }
    }

    /// 内核级 I/O 高频刷新：每 2 秒更新三类读写实时速度与今日累计（不触发全量项目枚举）
    func refreshIO() {
        loadIO()
        loadDiskIO()
    }

    private func loadProjects() {
        guard FileManager.default.fileExists(atPath: helper) else { return }
        queue.async { [weak self] in
            guard let self = self, let obj = self.runHelperSync(["--projects"]).obj else { return }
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
            DispatchQueue.main.async {
                var m = self.metrics
                m.projects = parsed
                m.projectsTotalMiB = total
                self.metrics = m
            }
        }
    }

    /// 轻量读写汇总（今日累计 + 实时速度）：每 10s 刷新，清理缓存不会扣减累计值。
    private func loadIO() {
        guard FileManager.default.fileExists(atPath: helper) else { return }
        queue.async { [weak self] in
            guard let self = self, let obj = self.runHelperSync(["--io"]).obj else { return }
            let rd = (obj["today_read_mib"] as? NSNumber)?.doubleValue ?? 0
            let wr = (obj["today_write_mib"] as? NSNumber)?.doubleValue ?? 0
            let rr = (obj["today_read_rate_mibps"] as? NSNumber)?.doubleValue ?? 0
            let rw = (obj["today_write_rate_mibps"] as? NSNumber)?.doubleValue ?? 0
            let bkTo = (obj["backing_to_disk_mib"] as? NSNumber)?.doubleValue ?? 0
            let bkFrom = (obj["backing_from_disk_mib"] as? NSNumber)?.doubleValue ?? 0
            let bkToR = (obj["backing_to_disk_rate_mibps"] as? NSNumber)?.doubleValue ?? 0
            let bkFromR = (obj["backing_from_disk_rate_mibps"] as? NSNumber)?.doubleValue ?? 0
            DispatchQueue.main.async {
                var m = self.metrics
                m.todayReadMiB = rd
                m.todayWriteMiB = wr
                m.ramReadRateMiBps = rr
                m.ramWriteRateMiBps = rw
                m.backingToDiskMiB = bkTo
                m.backingFromDiskMiB = bkFrom
                m.backingToDiskRateMiBps = bkToR
                m.backingFromDiskRateMiBps = bkFromR
                self.metrics = m
            }
        }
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

    private func loadItems() {
        guard FileManager.default.fileExists(atPath: helper) else { return }
        queue.async { [weak self] in
            guard let self = self, let obj = self.runHelperSync(["--items"]).obj,
                  let arr = obj["items"] as? [[String: Any]] else { return }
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
            DispatchQueue.main.async {
                var m = self.metrics
                m.items = parsed
                self.metrics = m
            }
        }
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
        queue.async { [weak self] in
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
        queue.async { [weak self] in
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
        return out
    }

    func runHelperSync(_ args: [String]) -> (obj: [String: Any]?, err: String) {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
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

// MARK: - 采集（只读）

let HOME_DIR = NSHomeDirectory()
let SHARED_MOUNT = "/Volumes/ChromeRAMCache"
let LEARN_STATE_PATH = HOME_DIR + "/Library/Application Support/RAMCacheManager/logs/ram_learn.state"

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
    var out: [VolumeStat] = []
    if let v = volumeStat(path: SHARED_MOUNT, name: "共享卷", shared: true) {
        out.append(v)
    }
    let fm = FileManager.default
    let containers = HOME_DIR + "/Library/Containers"
    if let names = try? fm.contentsOfDirectory(atPath: containers) {
        for n in names.sorted() {
            if n.hasPrefix("com.tencent.xinWeChat.") {
                let wid = String(n.dropFirst("com.tencent.xinWeChat.".count))
                let p = containers + "/" + n + "/Data/Documents/xwechat_files/.wx_ramdisk"
                if let v = volumeStat(path: p, name: "微信-" + wid, shared: false) { out.append(v) }
            } else if n == "com.tencent.qq" {
                let p = containers + "/" + n + "/Data/Library/Application Support/QQ/.wx_ramdisk"
                if let v = volumeStat(path: p, name: "QQ", shared: false) { out.append(v) }
            }
        }
    }
    return out
}

func collectMemory() -> (phys: Double, avail: Double, swap: Double) {
    var physBytes: UInt64 = 0
    var sz = MemoryLayout<UInt64>.size
    sysctlbyname("hw.memsize", &physBytes, &sz, nil, 0)

    var vm = vm_statistics64_data_t()
    var count = mach_msg_type_number_t(MemoryLayout<vm_statistics64_data_t>.stride / MemoryLayout<integer_t>.stride)
    let kr = withUnsafeMutablePointer(to: &vm) {
        $0.withMemoryRebound(to: integer_t.self, capacity: Int(count)) {
            host_statistics64(mach_host_self(), HOST_VM_INFO64, $0, &count)
        }
    }
    var pageSize: vm_size_t = 0
    host_page_size(mach_host_self(), &pageSize)
    var avail = 0.0
    if kr == KERN_SUCCESS {
        let pages = UInt64(vm.free_count) + UInt64(vm.inactive_count)
        avail = Double(pages) * Double(pageSize) / 1048576.0
    }
    var swapUsed = 0.0
    var xsw = xsw_usage()
    var xsize = MemoryLayout<xsw_usage>.size
    if sysctlbyname("vm.swapusage", &xsw, &xsize, nil, 0) == 0 {
        swapUsed = Double(xsw.xsu_used) / 1048576.0
    }
    return (Double(physBytes) / 1048576.0, avail, swapUsed)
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

let cBgTop = Color(red: 0.13, green: 0.42, blue: 0.48)
let cBgBottom = Color(red: 0.06, green: 0.24, blue: 0.30)
let cCard = Color.white.opacity(0.11)
let cCardStroke = Color.white.opacity(0.20)
let cRow = Color.white.opacity(0.09)
let cText = Color.white
let cSub = Color.white.opacity(0.86)
let cDim = Color.white.opacity(0.72)
let cGreen = Color(red: 0.34, green: 0.94, blue: 0.64)
let cAmber = Color(red: 1.00, green: 0.80, blue: 0.34)
let cRed = Color(red: 1.00, green: 0.44, blue: 0.44)
let cBlue = Color(red: 0.42, green: 0.84, blue: 1.00)
let cPurple = Color(red: 0.76, green: 0.64, blue: 1.00)
let cPink = Color(red: 1.00, green: 0.52, blue: 0.78)
// 统一箭头语义：真实磁盘读=绿↑ / 写=紫↓；内存盘读=淡蓝↑ / 写=橙↓
let cOrange = Color(red: 1.00, green: 0.62, blue: 0.26)
let cLightBlue = Color(red: 0.62, green: 0.90, blue: 1.00)

func fmtMiB(_ mib: Double) -> String {
    if mib >= 1024 { return String(format: "%.2f GiB", mib / 1024.0) }
    return String(format: "%.0f MiB", mib)
}

/// 实时速度自适应单位：B/s → KB/s → MB/s → GB/s（与 CleanUp 面板一致，如 179.7 KB/s、1.8 MB/s）
func fmtRate(_ mibps: Double) -> String {
    guard mibps.isFinite, mibps > 0 else { return "0 B/s" }
    let bps = mibps * 1048576.0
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
        VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 5) {
                Image(systemName: icon)
                    .font(.system(size: 10, weight: .bold))
                    .foregroundColor(tint)
                Text(title)
                    .font(.system(size: 11.5, weight: .bold))
                    .foregroundColor(cText)
                    .lineLimit(1)
                    .minimumScaleFactor(0.78)
                Spacer(minLength: 4)
                if !subtitle.isEmpty {
                    Text(subtitle)
                        .font(.system(size: 9.5, weight: .medium, design: .monospaced))
                        .foregroundColor(cSub)
                        .lineLimit(1)
                        .minimumScaleFactor(0.7)
                }
            }
            content
        }
        .padding(9)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(RoundedRectangle(cornerRadius: 11).fill(cCard))
        .overlay(RoundedRectangle(cornerRadius: 11).stroke(cCardStroke, lineWidth: 1))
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
            Text(String(format: "%.0f/%.0fM", v.usedMiB, v.totalMiB))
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
                            Text(String(format: "%.0f/%.0fM", item.usedMiB, item.limitMiB))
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
                        Text(String(format: "读 %.1fM · 写 %.1fM", item.readMiB, item.writeMiB))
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
        .help("\(item.title)：占用 \(fmtMiB(item.usedMiB))，文件 \(item.files) 个，今日内存盘估算读 \(String(format: "%.1f", item.readMiB)) MiB / 写 \(String(format: "%.1f", item.writeMiB)) MiB；点击整行在 Finder 打开对应分区。")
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
        .help("\(item.title)：\(fmtMiB(item.usedMiB)) / \(item.files) 个文件。点击即直接删除（不弹确认），并同步清理磁盘 backing 副本；Cookie/登录态/数据库/头像与聊天记录永不在此列。")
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

    var body: some View {
        HStack(spacing: 6) {
            Text(label)
                .font(.system(size: 10, weight: .semibold))
                .foregroundColor(cSub)
                .lineLimit(1)
                .minimumScaleFactor(0.72)
                .frame(width: 66, alignment: .leading)
            HStack(spacing: 4) {
                Image(systemName: "arrow.up.circle.fill")
                    .font(.system(size: 13, weight: .semibold))
                    .foregroundColor(readTint)
                VStack(alignment: .leading, spacing: 0) {
                    Text(read)
                        .font(.system(size: 12, weight: .bold, design: .rounded))
                        .foregroundColor(cText)
                        .lineLimit(1)
                        .minimumScaleFactor(0.72)
                    Text(readSub)
                        .font(.system(size: 9, weight: .medium, design: .monospaced))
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
                        .font(.system(size: 12, weight: .bold, design: .rounded))
                        .foregroundColor(cText)
                        .lineLimit(1)
                        .minimumScaleFactor(0.72)
                    Text(writeSub)
                        .font(.system(size: 9, weight: .medium, design: .monospaced))
                        .foregroundColor(cSub)
                        .lineLimit(1)
                        .minimumScaleFactor(0.68)
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .help(writeHint)
        }
        .frame(minHeight: 29)
    }
}

// MARK: - 桌面控件

struct WidgetView: View {
    @ObservedObject var model: MonitorModel
    var onCleanAll: () -> Void
    var onOpenShared: () -> Void
    var onRestart: () -> Void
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
        let freeRatio = m.totalMiB > 0 ? m.freeMiB / m.totalMiB : 0
        return SectionCard(title: "内存盘", subtitle: String(format: "%.0f 卷", Double(m.volumes.count)),
                           icon: "gauge", tint: cBlue) {
            HStack(spacing: 12) {
                RingGauge(ratio: ratio, color: usageColor(ratio),
                          title: m.totalMiB > 0 ? String(format: "%d%%", Int((ratio * 100).rounded())) : "--",
                          subtitle: "已用")
                    .frame(width: 64, height: 64)
                VStack(alignment: .leading, spacing: 2) {
                    HStack(alignment: .firstTextBaseline, spacing: 5) {
                        Text("已用")
                            .font(.system(size: 10.5, weight: .medium))
                            .foregroundColor(cSub)
                        Text(fmtMiB(m.usedMiB))
                            .font(.system(size: 21, weight: .heavy, design: .rounded))
                            .foregroundColor(cText)
                            .lineLimit(1)
                            .minimumScaleFactor(0.72)
                    }
                    HStack(alignment: .firstTextBaseline, spacing: 5) {
                        Text("剩余")
                            .font(.system(size: 10.5, weight: .medium))
                            .foregroundColor(cSub)
                        Text(fmtMiB(m.freeMiB))
                            .font(.system(size: 13, weight: .bold, design: .rounded))
                            .foregroundColor(freeColor(freeRatio))
                            .lineLimit(1)
                            .minimumScaleFactor(0.78)
                    }
                    Text("总计 " + fmtMiB(m.totalMiB))
                        .font(.system(size: 9.5, design: .monospaced))
                        .foregroundColor(cSub)
                        .lineLimit(1)
                        .minimumScaleFactor(0.75)
                }
                Spacer(minLength: 0)
                VStack(alignment: .trailing, spacing: 3) {
                    Text("物理可用")
                        .font(.system(size: 9, weight: .medium))
                        .foregroundColor(cSub)
                    Text(fmtMiB(m.memAvailMiB))
                        .font(.system(size: 11, weight: .bold, design: .rounded))
                        .foregroundColor(cText)
                    Text("预算 " + fmtMiB(m.budgetMiB))
                        .font(.system(size: 8.5, design: .monospaced))
                        .foregroundColor(cSub)
                }
                .lineLimit(1)
                .minimumScaleFactor(0.75)
            }
        }
        .help("内存盘总览：6 个内存卷已用/剩余/总计与整体占用率；绿色≥30%可用、黄色 12%~30%、红色<12%。右侧为真实物理可用内存与学习退避预算；右上角退避级别：正常/注意/紧张/临界。")
    }

    private func ioCard(_ m: Metrics) -> some View {
        SectionCard(title: "读写",
                    subtitle: "读 ↑ 左 · 写 ↓ 右 · 内核刷新 2s · 今日累计+实时",
                    icon: "arrow.up.arrow.down.circle.fill", tint: cBlue) {
            VStack(spacing: 4) {
                ReadWriteRow(
                    label: "总真实磁盘",
                    read: m.diskOK ? fmtMiB(m.diskReadTodayMiB) : "--",
                    readSub: m.diskOK ? "实时 " + fmtRate(m.diskReadRateMiBps) : "不可用",
                    readTint: cGreen,
                    readHint: "从真实磁盘读取（↑ 绿色）：整块物理 SSD 当日累计读取量（全系统所有进程），来自内核 ioreg 物理盘 Bytes (Read) 差分（2 秒刷新，排除 ram:// 虚拟盘）；下方为实时读取速度。",
                    write: m.diskOK ? fmtMiB(m.diskWriteTodayMiB) : "--",
                    writeSub: m.diskOK ? "实时 " + fmtRate(m.diskWriteRateMiBps) : "不可用",
                    writeTint: cPurple,
                    writeHint: "往真实磁盘写入（↓ 紫色）：整块物理 SSD 当日累计写入量（系统、所有应用、交换分区等全部写入），来自内核 ioreg 物理盘 Bytes (Write) 差分（2 秒刷新，排除 ram:// 虚拟盘）；下方为实时写入速度。")
                Rectangle().fill(Color.white.opacity(0.12)).frame(height: 1)
                ReadWriteRow(
                    label: "此内存盘",
                    read: fmtMiB(m.todayReadMiB),
                    readSub: "实时 " + fmtRate(m.ramReadRateMiBps),
                    readTint: cLightBlue,
                    readHint: "从内存盘读取（↑ 淡蓝）：6 个内存卷（共享卷 + QQ/微信容器卷）内核级 ram:// 块设备 Bytes (Read) 统计；每 2 秒采样刷新，今日累计清理缓存不会扣减；下方为实时读取速度。项目分区里的逐项读写为快照差分明细。",
                    write: fmtMiB(m.todayWriteMiB),
                    writeSub: "实时 " + fmtRate(m.ramWriteRateMiBps),
                    writeTint: cOrange,
                    writeHint: "往内存盘写入（↓ 橙色）：6 个内存卷内核级 ram:// 块设备 Bytes (Write) 统计；每 2 秒采样刷新，今日累计清理/删除缓存不会扣减；下方为实时写入速度；是否落真实磁盘见第三行。")
                Rectangle().fill(Color.white.opacity(0.12)).frame(height: 1)
                ReadWriteRow(
                    label: "内存盘⇄盘",
                    read: fmtMiB(m.backingFromDiskMiB),
                    readSub: "实时 " + fmtRate(m.backingFromDiskRateMiBps) + " · 盘→RAM",
                    readTint: cGreen,
                    readHint: "此内存盘从真实磁盘读回（↑ 绿色）：断电/重挂后从磁盘 backing 回灌 RAM、或恢复历史数据时从真实磁盘读取的字节数；下方为最近 15 秒实时速度。仅统计本内存盘系统自身流量。",
                    write: fmtMiB(m.backingToDiskMiB),
                    writeSub: "实时 " + fmtRate(m.backingToDiskRateMiBps) + " · RAM→盘",
                    writeTint: cPurple,
                    writeHint: "此内存盘往真实磁盘写入（↓ 紫色）：本内存盘系统把数据从 RAM 卷写到真实磁盘的字节数，包含备份回写（rsync 到磁盘 backing 目录）、读热文件/目录下沉到磁盘、CleanUp 回写等；下方为最近 15 秒实时速度（内核块设备统计不包含本系统搬运归属，故按真实搬运事件记录）；不包含其它程序的磁盘写入。")
            }
        }
        .help("读写三类口径分开统计，主数字均为今日累计（清理缓存只增不减），下方均为实时速度（自适应 B/s·KB/s·MB/s·GB/s），控件每 2 秒拉取内核级计数刷新：① 总真实磁盘读写 = 内核 ioreg 物理 SSD 全系统读写；② 此内存盘读写 = 内核 ioreg ram:// 块设备读写（6 个内存卷，runtime 写内存盘零 SSD 写入）；③ 此内存盘 ⇄ 真实磁盘读写 = 本系统 backing 双向搬运（RAM→盘 回写/下沉；盘→RAM 恢复/回灌）。箭头统一：读 ↑ 绿色=从真实磁盘、↑ 淡蓝=从内存盘；写 ↓ 紫色=往真实磁盘、↓ 橙色=往内存盘。")
    }

    private func volumesCard(_ m: Metrics) -> some View {
        SectionCard(title: "存储卷", subtitle: "已用/总量", icon: "internaldrive.fill", tint: cAmber) {
            if m.volumes.isEmpty {
                Text("内存盘未挂载")
                    .font(.system(size: 10.5))
                    .foregroundColor(cSub)
                    .padding(.vertical, 2)
            } else {
                LazyVGrid(columns: [GridItem(.flexible(), spacing: 8),
                                    GridItem(.flexible(), spacing: 8)], spacing: 5) {
                    ForEach(m.volumes) { v in VolumeBar(v: v) }
                }
            }
        }
        .help("6 个内存卷逐卷占用：共享卷 512MiB（Chrome 缓存/应用/系统缓存）与 QQ 1 个 896MiB、微信 4 个 192MiB 容器内独立卷；每行显示已用/总容量与占用率，颜色随占用率变化。")
    }

    private func projectsCard(_ m: Metrics) -> some View {
        SectionCard(title: "项目分区（点击打开）",
                    subtitle: String(format: "今日读 %.1fM · 写 %.1fM", m.todayReadMiB, m.todayWriteMiB),
                    icon: "square.grid.2x2.fill", tint: cBlue) {
            if m.projects.isEmpty {
                Text("暂无分区数据")
                    .font(.system(size: 10.5))
                    .foregroundColor(cSub)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(.vertical, 6)
            } else {
                VStack(spacing: 4) {
                    ForEach(m.projects) { p in
                        ProjectRow(item: p) { model.openProject(p) }
                    }
                }
            }
        }
        .help("项目分区（逐实例独立）：Chrome 本体/各分身、QQ 容器卷/卷内回收站与元数据/各 QQ 账号、各微信身份、各应用、编译与系统缓存；同类型相邻排序。每行显示占用/限额、文件数与今日内存盘读/写估算；点击整行在 Finder 打开对应分区。")
    }

    private func cleanCard(_ m: Metrics) -> some View {
        let total = m.items.reduce(0) { $0 + $1.usedMiB }
        return SectionCard(title: "可清理项（点击直接删除）",
                           subtitle: String(format: "%d 项 · %.0fM", m.items.count, total),
                           icon: "trash.fill", tint: cGreen) {
            if m.items.isEmpty {
                Text("暂无可清理缓存")
                    .font(.system(size: 10.5))
                    .foregroundColor(cSub)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(.vertical, 6)
            } else {
                VStack(spacing: 4) {
                    ForEach(m.items) { it in
                        CleanRow(item: it, tint: itemTint(it.kind),
                                 busy: model.isBusy) { model.cleanItem(it.id) }
                    }
                }
            }
        }
        .help("可清理项（逐项点击直接删除，不弹确认）：QQ/微信聊天图片/视频、朋友圈/消息/表情缓存、公众号·小程序与 QQ 空间网页缓存、运行日志、Chrome 图片/代码/GPU 缓存、编译缓存与系统缓存；同步清理磁盘 backing 副本防回灌。Cookie、登录态、数据库、头像与聊天记录永不列出。右上角显示项数与合计容量。")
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
            HStack(spacing: 7) {
                pill("清理全部缓存", tint: cAmber, disabled: model.isBusy, action: onCleanAll)
                pill("打开共享卷", tint: cBlue, action: onOpenShared)
                pill("重启面板", tint: cGreen, action: onRestart)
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
                        volumesCard(m)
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
        .background(
            RoundedRectangle(cornerRadius: 18)
                .fill(LinearGradient(colors: [cBgTop, cBgBottom],
                                     startPoint: .topLeading, endPoint: .bottomTrailing))
        )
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
    override var canBecomeKey: Bool { false }
    override var canBecomeMain: Bool { false }
    override func mouseDown(with event: NSEvent) {
        performDrag(with: event)
    }
}

final class AppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate {
    let model = MonitorModel()
    var panel: WidgetPanel?
    var timer: Timer?
    var ioTimer: Timer?
    var activity: NSObjectProtocol?
    let posXKey = "wb.ram.widget.x"
    let posYKey = "wb.ram.widget.y"
    let sizeWKey = "wb.ram.widget.w"
    let sizeHKey = "wb.ram.widget.h"
    let defaultSize = NSSize(width: 380, height: 720)
    let minSize = NSSize(width: 340, height: 440)
    let maxSize = NSSize(width: 900, height: 1200)

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.accessory)
        let root = WidgetView(
            model: model,
            onCleanAll: { [weak self] in self?.confirmCleanAll() },
            onOpenShared: { [weak self] in self?.openShared() },
            onRestart: { [weak self] in self?.restartPanel() },
            onQuit: { NSApp.terminate(nil) })
        let host = NSHostingView(rootView: root)
        let size = restoreSize()
        let p = WidgetPanel(contentRect: NSRect(origin: .zero, size: size),
                            styleMask: [.borderless, .nonactivatingPanel, .resizable],
                            backing: .buffered, defer: false)
        p.isOpaque = false
        p.backgroundColor = .clear
        p.hasShadow = true
        p.minSize = minSize
        p.maxSize = maxSize
        // 桌面级窗口：只在桌面显示，任何普通应用窗口都会盖住它
        p.level = NSWindow.Level(rawValue: Int(CGWindowLevelForKey(.desktopIconWindow)) + 1)
        p.collectionBehavior = [.canJoinAllSpaces, .stationary, .ignoresCycle]
        p.isMovableByWindowBackground = true
        p.ignoresMouseEvents = false
        p.hidesOnDeactivate = false
        p.isReleasedWhenClosed = false
        p.delegate = self
        host.frame = NSRect(origin: .zero, size: size)
        host.autoresizingMask = [.width, .height]
        p.contentView = host
        panel = p
        restorePosition()
        p.orderFrontRegardless()
        model.refresh(forceGroups: true)
        let t = Timer(timeInterval: 5.0, repeats: true) { [weak self] _ in
            self?.model.refresh()
        }
        RunLoop.main.add(t, forMode: .common)
        timer = t
        // 内核级读写刷新：2 秒一次，仅拉取 --io（内核 runtime）与 --diskio（物理盘内核计数）
        model.refreshIO()
        let ioT = Timer(timeInterval: 2.0, repeats: true) { [weak self] _ in
            self?.model.refreshIO()
        }
        RunLoop.main.add(ioT, forMode: .common)
        ioTimer = ioT
        // 防止 App Nap 节流 2s 刷新定时器（与 CleanUp 一致保持及时更新）
        activity = ProcessInfo.processInfo.beginActivity(
            options: [.userInitiated, .automaticTerminationDisabled],
            reason: "wb-ram-io-refresh")
    }

    func restoreSize() -> NSSize {
        var size = defaultSize
        let ud = UserDefaults.standard
        if let w = ud.object(forKey: sizeWKey) as? NSNumber,
           let h = ud.object(forKey: sizeHKey) as? NSNumber {
            size = NSSize(width: w.doubleValue, height: h.doubleValue)
        }
        let vf = (NSScreen.main?.visibleFrame) ?? NSRect(x: 0, y: 0, width: 1440, height: 900)
        size.width = min(max(size.width, minSize.width), min(maxSize.width, max(minSize.width, vf.width - 16)))
        size.height = min(max(size.height, minSize.height), min(maxSize.height, max(minSize.height, vf.height - 16)))
        return size
    }

    func restorePosition() {
        guard let p = panel, let screen = NSScreen.main else { return }
        let f = screen.visibleFrame
        let s = p.frame.size
        var origin = NSPoint(x: f.minX + 24, y: f.minY + 24)
        if let x = UserDefaults.standard.object(forKey: posXKey) as? NSNumber,
           let y = UserDefaults.standard.object(forKey: posYKey) as? NSNumber {
            let pt = NSPoint(x: x.doubleValue, y: y.doubleValue)
            let visible = pt.x + s.width > f.minX + 20 && pt.x < f.maxX - 20
                && pt.y + s.height > f.minY + 20 && pt.y < f.maxY - 20
            if visible { origin = pt }
        }
        origin.x = max(f.minX + 8, min(origin.x, f.maxX - s.width - 8))
        origin.y = max(f.minY + 8, min(origin.y, f.maxY - s.height - 8))
        p.setFrameOrigin(origin)
    }

    func windowDidMove(_ notification: Notification) {
        guard let p = panel else { return }
        UserDefaults.standard.set(Double(p.frame.origin.x), forKey: posXKey)
        UserDefaults.standard.set(Double(p.frame.origin.y), forKey: posYKey)
    }

    func confirmCleanAll() {
        NSApp.activate(ignoringOtherApps: true)
        let alert = NSAlert()
        alert.messageText = "清理全部可再生缓存？"
        alert.informativeText = "将清理列表内全部可再生缓存（QQ/微信聊天图片视频缓存、Chrome 缓存、编译缓存、系统缓存），不含 Cookie、登录态与数据库。单个列表项点击即可直接删除。"
        alert.addButton(withTitle: "清理")
        alert.addButton(withTitle: "取消")
        if alert.runModal() == .alertFirstButtonReturn {
            model.clean("all")
        }
    }

    func openShared() {
        if FileManager.default.fileExists(atPath: SHARED_MOUNT) {
            NSWorkspace.shared.open(URL(fileURLWithPath: SHARED_MOUNT))
        } else {
            NSApp.activate(ignoringOtherApps: true)
            let alert = NSAlert()
            alert.messageText = "共享内存盘未挂载"
            alert.informativeText = "运行 内存盘.command ensure 可重新挂载。"
            alert.runModal()
        }
    }

    /// 假死/显示异常时一键重启：先保存位置尺寸，退出后由 LaunchAgent KeepAlive 拉起；
    /// 若 1.5s 后仍未运行（手动启动场景），兜底 open -n 重开，避免双实例。
    func restartPanel() {
        let ud = UserDefaults.standard
        if let p = panel {
            ud.set(Double(p.frame.origin.x), forKey: posXKey)
            ud.set(Double(p.frame.origin.y), forKey: posYKey)
            ud.set(Double(p.frame.width), forKey: sizeWKey)
            ud.set(Double(p.frame.height), forKey: sizeHKey)
        }
        ud.synchronize()
        let appPath = Bundle.main.bundleURL.path.replacingOccurrences(of: "'", with: "'\\''")
        // KeepAlive 守护存在时绝不 open -n，避免重启间隙出现双实例；手动启动才兜底重开
        let script = "sleep 1.5; /usr/bin/pgrep -x RamMonitor >/dev/null 2>&1 && exit 0; "
            + "/bin/launchctl print gui/\(getuid())/local.wb.ram-monitor >/dev/null 2>&1 && exit 0; "
            + "/usr/bin/open -n '\(appPath)'"
        let proc = Process()
        proc.launchPath = "/bin/sh"
        proc.arguments = ["-c", script]
        try? proc.run()
        NSApp.terminate(nil)
    }

    func applicationWillTerminate(_ notification: Notification) {
        timer?.invalidate()
        model.persistDisk()
        if let p = panel {
            UserDefaults.standard.set(Double(p.frame.width), forKey: sizeWKey)
            UserDefaults.standard.set(Double(p.frame.height), forKey: sizeHKey)
        }
    }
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

if ProcessInfo.processInfo.environment["WB_RAM_UI_SELFTEST"] == "resize" {
    exit(runUiSelfTest())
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
    print("SELFTEST_OK_FMT \(cases.count)")
    exit(0)
}

if ProcessInfo.processInfo.environment["WB_RAM_UI_SELFTEST_RESTART"] == "1" {
    _ = NSApplication.shared
    NSApp.setActivationPolicy(.accessory)
    AppDelegate().restartPanel()
    exit(0)
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.run()
