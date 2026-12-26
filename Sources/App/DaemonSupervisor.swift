import AppKit
import Foundation

/// 全部常驻守护的唯一托管点。
/// 清单来自 Resources/daemon_manifest.json；主 App 保活即全部守护保活，
/// 仅用户手动「退出」时级联停止，禁止散落在 shell 各处的重复拉起逻辑。
final class DaemonSupervisor: ObservableObject {
    static let shared = DaemonSupervisor()

    struct Entry: Decodable {
        let id: String
        let label: String?
        let program: String
        let args: [String]
        let restart_delay: Double?
    }
    struct Command: Decodable {
        let id: String
        let args: [String]
    }
    struct Periodic: Decodable {
        let id: String
        let interval: Double
        let args: [String]
    }
    struct Manifest: Decodable {
        let startup: [Command]
        let daemons: [Entry]
        let periodic: [Periodic]
        let shutdown: [Command]
    }

    @Published private(set) var runningIDs: [String] = []
    @Published private(set) var totalCount: Int = 0
    @Published private(set) var lastMessage: String = ""

    private var manifest: Manifest?
    private var procs: [String: Process] = [:]
    private var retryAt: [String: Date] = [:]
    private var monitorTimer: Timer?
    private var periodicTimers: [Timer] = []
    private let syncQueue = DispatchQueue(label: "wb.ram.supervisor.sync", qos: .utility)
    private var stopping = false
    private let lock = NSLock()

    lazy var repoRoot: String = {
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
        for r in roots where FileManager.default.fileExists(atPath: r + "/Scripts/内存盘.command") {
            return r
        }
        return NSHomeDirectory() + "/Library/Application Support/RAMCacheManager"
    }()

    lazy var ramHome: String = {
        ProcessInfo.processInfo.environment["WB_RAM_HOME"]
            ?? NSHomeDirectory() + "/Library/Application Support/RAMCacheManager"
    }()

    private func loadManifest() -> Manifest? {
        if let url = Bundle.main.url(forResource: "daemon_manifest", withExtension: "json"),
           let data = try? Data(contentsOf: url),
           let m = try? JSONDecoder().decode(Manifest.self, from: data) {
            return m
        }
        let p = repoRoot + "/Resources/daemon_manifest.json"
        if let data = try? Data(contentsOf: URL(fileURLWithPath: p)),
           let m = try? JSONDecoder().decode(Manifest.self, from: data) {
            return m
        }
        return nil
    }

    func start() {
        lock.lock()
        if stopping || manifest != nil { lock.unlock(); return }
        manifest = loadManifest()
        totalCount = manifest?.daemons.count ?? 0
        stopping = false
        lock.unlock()
        guard let m = manifest else {
            lastMessage = "守护清单缺失"
            return
        }
        // startup 含 hdiutil 挂载/目录迁移，同步执行会阻塞主线程数十秒，
        // 导致开机后状态栏延迟出现与界面卡死；改为后台串行执行，主线程立即完成 UI 与守护托管。
        let startup = m.startup
        syncQueue.async { [weak self] in
            guard let self = self, !self.stopping else { return }
            for cmd in startup { _ = self.runSync(cmd.args, timeout: 25) }
        }
        for d in m.daemons { launch(d) }
        let mon = Timer(timeInterval: 10.0, repeats: true) { [weak self] _ in self?.monitor() }
        RunLoop.main.add(mon, forMode: .common)
        monitorTimer = mon
        for p in m.periodic {
            let t = Timer(timeInterval: max(5, p.interval), repeats: true) { [weak self] _ in
                guard let self = self else { return }
                self.syncQueue.async { _ = self.runSync(p.args, timeout: 120) }
            }
            RunLoop.main.add(t, forMode: .common)
            periodicTimers.append(t)
        }
        NotificationCenter.default.addObserver(self, selector: #selector(willSleep),
                                               name: NSWorkspace.willSleepNotification, object: nil)
        refreshStatus()
    }

    @objc private func willSleep() {
        _ = runSync(["--flush-shutdown"], timeout: 45)
    }

    private func substitute(_ s: String) -> String {
        s.replacingOccurrences(of: "__REPO__", with: repoRoot)
            .replacingOccurrences(of: "__HOME__", with: NSHomeDirectory())
            .replacingOccurrences(of: "__APP__", with: Bundle.main.bundleURL.path)
    }

    private func helperArgs(_ args: [String]) -> [String] {
        let helper = repoRoot + "/Engine/.ram_ui_data.py"
        return [ramPythonExecutable(), "-I", "-B", helper] + args
    }

    @discardableResult
    private func runSync(_ args: [String], timeout: Double) -> (out: String, rc: Int32) {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: ramPythonExecutable())
        p.arguments = ["-I", "-B", repoRoot + "/Engine/.ram_ui_data.py"] + args.map(substitute)
        var env = MonitorModel.sanitizedHelperEnv()
        env["WB_RAM_SUPERVISED"] = "1"
        p.environment = env
        let pipe = Pipe()
        p.standardOutput = pipe
        p.standardError = pipe
        do {
            try p.run()
            let out = String(data: pipe.fileHandleForReading.readDataToEndOfFile(), encoding: .utf8) ?? ""
            let deadline = Date().addingTimeInterval(timeout)
            while p.isRunning && Date() < deadline {
                Thread.sleep(forTimeInterval: 0.1)
            }
            if p.isRunning { p.terminate(); Thread.sleep(forTimeInterval: 0.2) }
            if p.isRunning { kill(p.processIdentifier, SIGKILL) }
            p.waitUntilExit()
            return (out, p.terminationStatus)
        } catch {
            return ("\(error)", 1)
        }
    }

    private func launch(_ d: Entry) {
        guard !stopping else { return }
        lock.lock()
        if let p = procs[d.id], p.isRunning { lock.unlock(); return }
        lock.unlock()
        let p = Process()
        p.executableURL = URL(fileURLWithPath: substitute(d.program))
        p.arguments = d.args.map(substitute)
        var env = MonitorModel.sanitizedHelperEnv()
        env["WB_RAM_SUPERVISED"] = "1"
        p.environment = env
        // 默认不落盘：守护 stdout/stderr 直接丢弃，避免常驻进程日志产生大量真实磁盘写入。
        // 需要排障时显式设置 WB_RAM_SUPERVISED_LOG=1（日志追加并限制在 1MiB 内）。
        if ProcessInfo.processInfo.environment["WB_RAM_SUPERVISED_LOG"] == "1" {
            let logDir = ramHome + "/logs"
            try? FileManager.default.createDirectory(atPath: logDir, withIntermediateDirectories: true)
            let logPath = logDir + "/supervised_\(d.id).log"
            if let attrs = try? FileManager.default.attributesOfItem(atPath: logPath),
               let sz = attrs[.size] as? NSNumber, sz.intValue > 1024 * 1024 {
                try? FileManager.default.removeItem(atPath: logPath)
            }
            if !FileManager.default.fileExists(atPath: logPath) {
                FileManager.default.createFile(atPath: logPath, contents: nil)
            }
            if let fh = FileHandle(forWritingAtPath: logPath) {
                fh.seekToEndOfFile()
                p.standardOutput = fh
                p.standardError = fh
            } else {
                p.standardOutput = FileHandle.nullDevice
                p.standardError = FileHandle.nullDevice
            }
        } else {
            p.standardOutput = FileHandle.nullDevice
            p.standardError = FileHandle.nullDevice
        }
        do {
            try p.run()
            lock.lock()
            procs[d.id] = p
            retryAt.removeValue(forKey: d.id)
            lock.unlock()
        } catch {
            lock.lock()
            retryAt[d.id] = Date().addingTimeInterval(d.restart_delay ?? 2)
            lock.unlock()
            lastMessage = "守护 \(d.id) 启动失败：\(error.localizedDescription)"
        }
    }

    private func monitor() {
        guard !stopping, let m = manifest else { return }
        let now = Date()
        for d in m.daemons {
            lock.lock()
            let alive = procs[d.id]?.isRunning ?? false
            let due = (retryAt[d.id] ?? now) <= now
            lock.unlock()
            if !alive && due { launch(d) }
        }
        refreshStatus()
    }

    private func refreshStatus() {
        guard let m = manifest else { return }
        lock.lock()
        let ids = m.daemons.filter { procs[$0.id]?.isRunning == true }.map { $0.id }
        lock.unlock()
        if ids != runningIDs { runningIDs = ids }
    }

    /// 仅由用户手动「退出」调用：先停子守护，再执行关机写盘，不留下孤儿进程。
    func stopAll() {
        lock.lock()
        if stopping { lock.unlock(); return }
        stopping = true
        let all = procs
        procs.removeAll()
        monitorTimer?.invalidate()
        monitorTimer = nil
        for t in periodicTimers { t.invalidate() }
        periodicTimers.removeAll()
        lock.unlock()
        NotificationCenter.default.removeObserver(self)

        for (_, p) in all where p.isRunning { p.terminate() }
        let deadline = Date().addingTimeInterval(1.5)
        while Date() < deadline && all.values.contains(where: { $0.isRunning }) {
            Thread.sleep(forTimeInterval: 0.1)
        }
        for (_, p) in all where p.isRunning { kill(p.processIdentifier, SIGKILL) }
        for cmd in (manifest?.shutdown ?? []) { _ = runSync(cmd.args, timeout: 45) }
    }

    func statusSummary() -> [String: Any] {
        refreshStatus()
        return ["running": runningIDs.count, "total": totalCount,
                "ids": runningIDs, "managed": true]
    }
}
