import Foundation
import Combine

/// 显存冷日志分层：把本程序管理的、已不活跃的、低重要性纯文本日志压缩后迁入独显 Metal 缓冲，
/// 从内存盘删除原文件以释放系统内存；本次开机内可一键回读，重启随显存缓存自动丢弃。
///
/// 安全边界：
/// - 只处理 .log / .old.log，且 mtime 早于 minAgeSec（默认 30 分钟，避开正在写入的活跃日志）；
/// - 路径含会话/工作区/凭据/数据库/配置等保护段一律跳过；
/// - 仅当 LZFSE 压缩后至少缩小 10% 才归档；上限默认 32 MiB 且不超过显存热缓存上限；
/// - 不触碰系统统一日志或其它应用自行管理的日志目录。
final class VramLogTier: ObservableObject {
    static let shared = VramLogTier()

    static let manifestKey = "vlog_manifest"
    static let keyPrefix = "vlog:"
    static let defaultCapBytes = 32 * 1024 * 1024
    static let maxAdaptiveCapBytes = 128 * 1024 * 1024
    static let defaultMinAgeSec: TimeInterval = 1800
    static let protectParts: Set<String> = [
        "conversations", "sessions", "projects", "workspace", "file-history",
        "memory", "tasks", "skills", "extensions", "deleted-sessions",
        "auth", "security", "storage", "local_storage", "localstorage",
        "config", "settings", "credentials", "keys", "keychain", "cookies",
        "databases", "db", "sqlite", "indexeddb", "local storage", "login data"
    ]

    @Published private(set) var revision = 0
    private let accelerator: VramAccelerator
    private let lock = NSLock()

    init(accelerator: VramAccelerator = .shared) {
        self.accelerator = accelerator
    }

    private func allowedRoot(_ root: String, allowAnyRoot: Bool) -> Bool {
        if allowAnyRoot { return true }
        let fm = FileManager.default
        let real = (root as NSString).resolvingSymlinksInPath
        let home = NSHomeDirectory()
        let env = ProcessInfo.processInfo.environment
        let ramHome = env["WB_RAM_HOME"]
            ?? (home + "/Library/Application Support/RAMCacheManager")
        let vramMnt = env["WB_VRAM_MNT"] ?? env["WB_RAM_VRAM_MNT"] ?? "/Volumes/RAMCacheVRAM"
        let vramLogs = env["WB_VRAM_LOGS_ROOT"] ?? (vramMnt + "/_logs")
        let allowed = [ramHome, home + "/Library/Application Support/RAMCacheManager/WBVolatileLogs",
                       vramLogs]
        return allowed.contains { base in
            let b = (base as NSString).resolvingSymlinksInPath
            return real == b || real.hasPrefix(b + "/")
        } && !fm.stringIsSymbolicLink(atPath: root)
    }

    private func readManifest() -> [[String: Any]] {
        guard let data = accelerator.peekRaw(key: Self.manifestKey),
              let arr = try? JSONSerialization.jsonObject(with: data) as? [[String: Any]] else { return [] }
        return arr
    }

    private func writeManifest(_ arr: [[String: Any]]) {
        guard let data = try? JSONSerialization.data(withJSONObject: arr) else { return }
        _ = accelerator.putRaw(key: Self.manifestKey, data: data)
    }

    /// 显存宽裕时自适应上限：取工作集上限的 1/4，夹在 [32 MiB, 128 MiB]，
    /// 让更多冷日志离开内存盘进入显存；不可用时回退默认 32 MiB。
    func adaptiveCapBytes() -> Int {
        let active = accelerator.enabled ? accelerator.activeLimitBytes : 0
        guard active > 1024 * 1024 else { return Self.defaultCapBytes }
        let want = min(Self.maxAdaptiveCapBytes, max(Self.defaultCapBytes, active / 4))
        return min(want, max(Self.defaultCapBytes, active - 1024 * 1024))
    }

    var summary: String {
        let arr = readManifest()
        let orig = arr.reduce(0) { $0 + (($1["orig"] as? NSNumber)?.intValue ?? 0) }
        let comp = arr.reduce(0) { $0 + (($1["comp"] as? NSNumber)?.intValue ?? 0) }
        return "显存冷日志：已归档 \(arr.count) 个 · 释放系统内存 \(VramAccelerator.byteText(orig)) · 占显存 \(VramAccelerator.byteText(comp))（上限 \(VramAccelerator.mibText(adaptiveCapBytes())) 随显存自适应，本次开机内可回读）"
    }

    /// 扫描并归档低重要性冷日志；返回归档数量、释放系统内存字节与显存占用字节。
    @discardableResult
    func archiveColdLogs(in root: String,
                         capBytes: Int = VramLogTier.defaultCapBytes,
                         minAgeSec: TimeInterval = VramLogTier.defaultMinAgeSec,
                         now: TimeInterval = Date().timeIntervalSince1970,
                         dryRun: Bool = false,
                         allowAnyRoot: Bool = false) -> [String: Any] {
        guard accelerator.enabled, allowedRoot(root, allowAnyRoot: allowAnyRoot),
              FileManager.default.fileExists(atPath: root) else {
            return ["ok": false, "archived": 0, "freed_bytes": 0, "vram_bytes": 0]
        }
        lock.lock()
        defer { lock.unlock() }
        let fm = FileManager.default
        let limit = min(capBytes, max(0, accelerator.activeLimitBytes - 64 * 1024))
        var manifest = readManifest()
        var used = manifest.reduce(0) { $0 + (($1["comp"] as? NSNumber)?.intValue ?? 0) }
        let known = Set(manifest.compactMap { $0["key"] as? String })
        var candidates: [(String, String, Int, TimeInterval)] = []  // (rel, path, size, mtime)
        let enumerator = fm.enumerator(atPath: root)
        while let item = enumerator?.nextObject() as? String {
            let p = root + "/" + item
            var isDir: ObjCBool = false
            guard fm.fileExists(atPath: p, isDirectory: &isDir), !isDir.boolValue else { continue }
            guard fm.stringIsSymbolicLink(atPath: p) == false else { continue }
            let name = (item as NSString).lastPathComponent.lowercased()
            guard name.hasSuffix(".log") || name.hasSuffix(".old.log") else { continue }
            let parts = item.lowercased().split(separator: "/").map(String.init)
            guard parts.allSatisfy({ !Self.protectParts.contains($0) }) else { continue }
            let key = Self.keyPrefix + item
            if known.contains(key) { continue }
            guard let st = try? fm.attributesOfItem(atPath: p),
                  let size = (st[.size] as? NSNumber)?.intValue,
                  let mtime = (st[.modificationDate] as? Date)?.timeIntervalSince1970 else { continue }
            guard size > 0, now - mtime >= minAgeSec else { continue }
            candidates.append((item, p, size, mtime))
        }
        candidates.sort { $0.3 < $1.3 }
        var archived = 0
        var freed = 0
        var vram = 0
        for c in candidates {
            if used + c.2 > limit { break }
            guard let raw = fm.contents(atPath: c.1),
                  let comp = (try? (raw as NSData).compressed(using: .lzfse)) as Data?,
                  comp.count < raw.count * 9 / 10,
                  used + comp.count <= limit else { continue }
            let key = Self.keyPrefix + c.0
            if !dryRun {
                guard accelerator.putRaw(key: key, data: comp) else { continue }
                do {
                    try fm.removeItem(atPath: c.1)
                } catch {
                    _ = accelerator.removeRaw(key: key)  // 原文件删除失败则回收显存副本，避免重复占用
                    continue
                }
                manifest.append(["key": key, "rel": c.0, "orig": raw.count,
                                 "comp": comp.count, "ts": now])
                writeManifest(manifest)
            }
            archived += 1
            freed += c.2
            vram += comp.count
            used += comp.count
        }
        revision += 1
        return ["ok": true, "archived": archived, "freed_bytes": freed,
                "vram_bytes": vram, "candidates": candidates.count,
                "used_bytes": used, "dry_run": dryRun]
    }

    /// 将已归档冷日志从显存解压回内存盘；不传 keys 则全部恢复。
    @discardableResult
    func restoreLogs(in root: String, keys: [String]? = nil, allowAnyRoot: Bool = false) -> [String: Any] {
        guard accelerator.enabled, allowedRoot(root, allowAnyRoot: allowAnyRoot) else {
            return ["ok": false, "restored": 0, "bytes": 0]
        }
        lock.lock()
        defer { lock.unlock() }
        let fm = FileManager.default
        var manifest = readManifest()
        let want = keys.map(Set.init)
        var restored = 0
        var bytes = 0
        var remaining: [[String: Any]] = []
        for entry in manifest {
            guard let key = entry["key"] as? String, let rel = entry["rel"] as? String else { continue }
            if let want = want, !want.contains(key) {
                remaining.append(entry)
                continue
            }
            guard !rel.contains(".."), let comp = accelerator.readRaw(key: key),
                  let raw = (try? (comp as NSData).decompressed(using: .lzfse)) as Data? else {
                remaining.append(entry)
                continue
            }
            let dst = root + "/" + rel
            let parent = (dst as NSString).deletingLastPathComponent
            do {
                try fm.createDirectory(atPath: parent, withIntermediateDirectories: true)
                if fm.fileExists(atPath: dst) { try fm.removeItem(atPath: dst) }
                try raw.write(to: URL(fileURLWithPath: dst), options: .atomic)
                restored += 1
                bytes += raw.count
                _ = accelerator.removeRaw(key: key)
            } catch {
                remaining.append(entry)
            }
        }
        manifest = remaining
        if keys == nil || restored > 0 { writeManifest(manifest) }
        revision += 1
        return ["ok": true, "restored": restored, "bytes": bytes]
    }
}

extension FileManager {
    func stringIsSymbolicLink(atPath path: String) -> Bool {
        (try? attributesOfItem(atPath: path)[.type] as? String) == FileAttributeType.typeSymbolicLink.rawValue
    }
}
