import Foundation
import AppKit
import Darwin

// 关机/重启/睡眠/终止前，强制把 CleanUp 内存盘主副本回写到磁盘。
// 作为 LaunchAgent 常驻；仅在事件发生时写一行日志，平时零磁盘写入。

func resolveRepo() -> String {
    let fm = FileManager.default
    var candidates: [String] = []
    if CommandLine.arguments.count > 1 { candidates.append(CommandLine.arguments[1]) }
    if let env = ProcessInfo.processInfo.environment["WB_REPO"], !env.isEmpty { candidates.append(env) }
    let cfg = NSHomeDirectory() + "/Library/Application Support/RAMCacheManager/install_root"
    if let saved = try? String(contentsOfFile: cfg, encoding: .utf8) {
        let v = saved.trimmingCharacters(in: .whitespacesAndNewlines)
        if !v.isEmpty { candidates.append(v) }
    }
    let home = NSHomeDirectory()
    if let items = try? fm.contentsOfDirectory(atPath: home + "/WorkBuddy") {
        for name in items { candidates.append(home + "/WorkBuddy/" + name) }
    }
    for c in candidates {
        let root = (c as NSString).standardizingPath
        if fm.fileExists(atPath: root + "/Engine/.ram_io.py") { return root }
    }
    return ""
}
let repo = resolveRepo()
if repo.isEmpty {
    FileHandle.standardError.write(Data("ram_shutdown_guard: 未找到仓库根目录（请设置 WB_REPO 或重新运行安装.command）\n".utf8))
    exit(1)
}
let script = repo + "/Engine/.ram_writeback.py"
let appsScript = repo + "/Engine/.ram_apps.py"
let socialScript = repo + "/Engine/.ram_social.py"
let hotfilesScript = repo + "/Engine/.ram_build_hotfiles.py"
let logPath = NSHomeDirectory() + "/Library/Application Support/RAMCacheManager/logs/ram_writeback_shutdown.log"

func log(_ msg: String) {
    let line = String(format: "%@ %@\n", Date().description(with: .current), msg)
    guard let data = line.data(using: .utf8) else { return }
    let fm = FileManager.default
    let dir = (logPath as NSString).deletingLastPathComponent
    try? fm.createDirectory(atPath: dir, withIntermediateDirectories: true)
    if let fh = FileHandle(forWritingAtPath: logPath) {
        fh.seekToEndOfFile()
        fh.write(data)
        fh.closeFile()
    } else {
        fm.createFile(atPath: logPath, contents: data, attributes: nil)
    }
}

func resolvePython() -> String {
    let fm = FileManager.default
    let env = ProcessInfo.processInfo.environment
    if let p = env["WB_RAM_PYTHON"], !p.isEmpty, fm.isExecutableFile(atPath: p) { return p }
    for p in ["/opt/homebrew/bin/python3", "/usr/local/bin/python3",
              "/Library/Frameworks/Python.framework/Versions/Current/bin/python3"]
    where fm.isExecutableFile(atPath: p) {
        return p
    }
    let hasCLT = fm.isExecutableFile(atPath: "/Library/Developer/CommandLineTools/usr/bin/python3")
    if hasCLT, fm.isExecutableFile(atPath: "/usr/bin/python3") { return "/usr/bin/python3" }
    return "/usr/bin/python3"
}
let pyExec = resolvePython()

func flushOne(_ reason: String, _ path: String, _ tag: String) {
    guard FileManager.default.fileExists(atPath: path) else { return }
    let p = Process()
    p.executableURL = URL(fileURLWithPath: pyExec)
    p.arguments = ["-B", path, "--flush"]
    p.standardOutput = FileHandle.nullDevice
    p.standardError = FileHandle.nullDevice
    do {
        try p.run()
        p.waitUntilExit()
        log("\(reason) \(tag) flush rc=\(p.terminationStatus)")
    } catch {
        log("\(reason) \(tag) flush_err=\(error)")
    }
}

func flush(_ reason: String) {
    // 编译热文件的差异数据先回写物理基线，保证下次编译增量可用
    flushOne(reason, hotfilesScript, "build_hotfiles")
    flushOne(reason, script, "cleanup")
    flushOne(reason, appsScript, "apps")
    flushOne(reason, socialScript, "social")
}

let center = NSWorkspace.shared.notificationCenter
center.addObserver(forName: NSWorkspace.willPowerOffNotification, object: nil, queue: nil) { _ in
    flush("willPowerOff")
}
center.addObserver(forName: NSWorkspace.willSleepNotification, object: nil, queue: nil) { _ in
    flush("willSleep")
}

for sig in [SIGTERM, SIGINT, SIGHUP] {
    signal(sig) { s in
        flush("signal_\(s)")
        exit(0)
    }
}

log("guard_started repo=\(repo)")
RunLoop.current.run()
