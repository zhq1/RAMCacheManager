import Foundation
import Combine
import Metal
import Darwin

// MARK: - 显存加速（阶段 0 能力探测 + 阶段 1 有界热缓存原型）
//
// 约束：
// - 不映射任何目录/文件，不保存用户文档、登录态、数据库；仅保存本程序小型可再生热索引。
// - 默认开启（Metal 可用时）；关闭或 Metal 不可用时零分配，关闭即释放全部显存缓冲。
// - 上限 = min(显存工作集 25%, 512 MiB)；「显存优先」把按需上限从 4 MiB 提升到该上限。
// - 双显卡 Mac 优先选择独立显存；承载可再生热索引与低重要性冷日志分层（见 VramLogTier）。

struct VramDeviceInfo: Equatable {
    let name: String
    let recommendedWorkingSetBytes: UInt64
    let maxBufferLength: UInt64
    let hasUnifiedMemory: Bool
    let isLowPower: Bool
}

/// 分页显存热缓存（参考大模型分页 KV Cache + Redis 淘汰策略）：
/// - 固定 4 KiB 页 + 页表：每条目由若干页组成，按需从空闲页表 / 新页分配，删除/变长不整段搬移；
/// - 缓冲区仍按 64 KiB 步进懒扩容（几何增长，受总上限与 maxEntry 约束）；
/// - 写满时仅对非保护条目按 LRU 淘汰并回收页，受保护热索引永不被日志淘汰；
/// - 每条目 FNV-1a 校验，可选 TTL 过期自动失效。
final class VramHotCache {
    struct Stats: Equatable {
        var capacityBytes = 0
        var usedBytes = 0
        var entryCount = 0
        var writes = 0
        var reads = 0
        var verifyFailures = 0
        var rejected = 0
        var bytesWritten = 0
        var bytesRead = 0
        var evictions = 0
        var expired = 0
        var pageAllocs = 0
        var pageReuses = 0
        var pagesUsed = 0
        var pageCapacity = 0
    }

    private struct Slot {
        var pages: [Int]
        var length: Int
        var hash: UInt64
        var lastUse: UInt64
        var protected: Bool
        var expiresAt: TimeInterval
    }

    static let unitBytes = 64 * 1024
    static let pageBytes = 4 * 1024
    let limitBytes: Int
    let maxEntryBytes: Int
    let storageMode: MTLResourceOptions
    private let device: MTLDevice
    private let lock = NSLock()
    private var buffer: MTLBuffer?
    private var slots: [String: Slot] = [:]
    private var freePages: [Int] = []
    private var nextPage = 0
    private var capacityBytes = 0
    private var usedBytes = 0
    private var clock: UInt64 = 0
    private var writes = 0
    private var reads = 0
    private var verifyFailures = 0
    private var rejected = 0
    private var bytesWritten = 0
    private var bytesRead = 0
    private var evictions = 0
    private var expired = 0
    private var pageAllocs = 0
    private var pageReuses = 0

    init(device: MTLDevice, limitBytes: Int, maxEntryBytes: Int) {
        self.device = device
        self.limitBytes = max(0, limitBytes)
        self.maxEntryBytes = max(0, min(maxEntryBytes, max(0, limitBytes)))
        self.storageMode = device.hasUnifiedMemory ? .storageModeShared : .storageModeManaged
    }

    static func fnv1a(_ data: Data) -> UInt64 {
        var h: UInt64 = 0xcbf29ce484222325
        data.withUnsafeBytes { raw in
            let p = raw.bindMemory(to: UInt8.self)
            for i in 0..<p.count {
                h ^= UInt64(p[i])
                h = h &* 0x100000001b3
            }
        }
        return h
    }

    private static func fnv1a(_ ptr: UnsafeRawPointer, _ count: Int) -> UInt64 {
        var h: UInt64 = 0xcbf29ce484222325
        let p = ptr.assumingMemoryBound(to: UInt8.self)
        for i in 0..<count {
            h ^= UInt64(p[i])
            h = h &* 0x100000001b3
        }
        return h
    }

    /// 已分配容量（按需扩容，未写入前为 0）
    var allocatedBytes: Int { lock.lock(); defer { lock.unlock() }; return capacityBytes }
    /// 当前有效数据占用
    var used: Int { lock.lock(); defer { lock.unlock() }; return usedBytes }

    private var maxPages: Int { max(0, limitBytes / Self.pageBytes) }
    private var bufferPages: Int { capacityBytes / Self.pageBytes }

    private func touchLocked() -> UInt64 {
        clock &+= 1
        return clock
    }

    private func ensureCapacityLocked(_ needPages: Int) -> Bool {
        guard needPages > 0, needPages <= maxPages else { return false }
        if needPages <= bufferPages { return true }
        var target = max(Self.unitBytes, capacityBytes)
        while target < needPages * Self.pageBytes { target *= 2 }
        target = min(target, maxPages * Self.pageBytes)
        guard target >= needPages * Self.pageBytes,
              let nb = device.makeBuffer(length: target, options: storageMode) else { return false }
        nb.label = "wb.ram.vram.hot"
        let oldCapacity = capacityBytes
        if let ob = buffer, oldCapacity > 0 {
            memcpy(nb.contents(), ob.contents(), oldCapacity)
            if storageMode == .storageModeManaged { nb.didModifyRange(0..<oldCapacity) }
        }
        buffer = nb
        capacityBytes = target
        return true
    }

    private func freeSlotLocked(_ slot: Slot) {
        freePages.append(contentsOf: slot.pages)
        usedBytes = max(0, usedBytes - slot.length)
    }

    private func purgeExpiredLocked(_ now: TimeInterval) {
        for (k, s) in slots where s.expiresAt > 0 && s.expiresAt <= now {
            freeSlotLocked(s)
            slots.removeValue(forKey: k)
            expired += 1
        }
    }

    /// 确保有 count 个可用页；不足时先清过期，再按 LRU 淘汰非保护条目（仅 evict=true）。
    private func ensurePagesLocked(_ count: Int, evict: Bool, excluding: String) -> Bool {
        guard count > 0, count <= maxPages else { return false }
        let now = Date().timeIntervalSince1970
        purgeExpiredLocked(now)
        var avail = freePages.count + max(0, bufferPages - nextPage)
        if avail < count {
            let needSlots = nextPage + (count - freePages.count)
            _ = ensureCapacityLocked(max(needSlots, 1))
            avail = freePages.count + max(0, bufferPages - nextPage)
        }
        if avail >= count { return true }
        guard evict else { return false }
        while freePages.count + max(0, bufferPages - nextPage) < count {
            var victimKey: String?
            var victimUse: UInt64 = UInt64.max
            for (k, s) in slots where k != excluding && !s.protected {
                if s.lastUse < victimUse {
                    victimUse = s.lastUse
                    victimKey = k
                }
            }
            guard let vk = victimKey, let vs = slots.removeValue(forKey: vk) else { break }
            freePages.append(contentsOf: vs.pages)
            usedBytes = max(0, usedBytes - vs.length)
            evictions += 1
        }
        return freePages.count + max(0, bufferPages - nextPage) >= count
    }

    private func allocatePagesLocked(_ count: Int) -> [Int] {
        var out: [Int] = []
        out.reserveCapacity(count)
        while out.count < count, let p = freePages.popLast() {
            out.append(p)
            pageReuses += 1
        }
        while out.count < count, nextPage < bufferPages {
            out.append(nextPage)
            nextPage += 1
            pageAllocs += 1
        }
        return out
    }

    private func writePagesLocked(_ buf: MTLBuffer, pages: [Int], data: Data) {
        let total = data.count
        data.withUnsafeBytes { raw in
            guard let base = raw.baseAddress else { return }
            let src = base.assumingMemoryBound(to: UInt8.self)
            var off = 0
            for p in pages {
                let chunk = min(Self.pageBytes, total - off)
                if chunk <= 0 { break }
                let dst = buf.contents().advanced(by: p * Self.pageBytes)
                memcpy(dst, src.advanced(by: off), chunk)
                if storageMode == .storageModeManaged {
                    buf.didModifyRange((p * Self.pageBytes)..<(p * Self.pageBytes + chunk))
                }
                off += chunk
            }
        }
    }

    private func hashPagesLocked(_ buf: MTLBuffer, pages: [Int], length: Int) -> UInt64 {
        var h: UInt64 = 0xcbf29ce484222325
        let base = buf.contents()
        var off = 0
        for p in pages {
            let chunk = min(Self.pageBytes, length - off)
            if chunk <= 0 { break }
            let ptr = base.advanced(by: p * Self.pageBytes).assumingMemoryBound(to: UInt8.self)
            for i in 0..<chunk {
                h ^= UInt64(ptr[i])
                h = h &* 0x100000001b3
            }
            off += chunk
        }
        return h
    }

    private func readPagesLocked(_ buf: MTLBuffer, pages: [Int], length: Int) -> Data {
        var data = Data(count: length)
        data.withUnsafeMutableBytes { raw in
            guard let base = raw.baseAddress else { return }
            let dst = base.assumingMemoryBound(to: UInt8.self)
            var off = 0
            for p in pages {
                let chunk = min(Self.pageBytes, length - off)
                if chunk <= 0 { break }
                let src = buf.contents().advanced(by: p * Self.pageBytes)
                memcpy(dst.advanced(by: off), src, chunk)
                off += chunk
            }
        }
        return data
    }

    @discardableResult
    func put(key: String, data: Data, protected: Bool = false, evict: Bool = false,
             ttl: TimeInterval? = nil) -> Bool {
        lock.lock()
        defer { lock.unlock() }
        let len = data.count
        guard !key.isEmpty, len > 0, len <= maxEntryBytes, len <= limitBytes else {
            rejected += 1
            return false
        }
        let pagesNeeded = (len + Self.pageBytes - 1) / Self.pageBytes
        guard pagesNeeded <= maxPages else {
            rejected += 1
            return false
        }
        let existing = slots[key]
        let now = Date().timeIntervalSince1970
        let expiry: TimeInterval = ttl.map { now + max(0, $0) } ?? 0
        // 严格模式（默认）：保留“逻辑总量超限即拒绝”语义；淘汰模式允许先回收再写入
        if !evict {
            let baseUsed = usedBytes - (existing?.length ?? 0)
            guard baseUsed + len <= limitBytes,
                  ensurePagesLocked(pagesNeeded, evict: false, excluding: key),
                  let buf = buffer else {
                rejected += 1
                return false
            }
            return writeSlotLocked(key: key, data: data, existing: existing, pagesNeeded: pagesNeeded,
                                   protected: protected, expiresAt: expiry, buf: buf)
        }
        guard ensurePagesLocked(pagesNeeded, evict: true, excluding: key), let buf = buffer else {
            rejected += 1
            return false
        }
        return writeSlotLocked(key: key, data: data, existing: existing, pagesNeeded: pagesNeeded,
                               protected: protected, expiresAt: expiry, buf: buf)
    }

    private func writeSlotLocked(key: String, data: Data, existing: Slot?, pagesNeeded: Int,
                                 protected: Bool, expiresAt: TimeInterval, buf: MTLBuffer) -> Bool {
        let len = data.count
        // 同键同长：原地覆盖现有页，不分配/不搬移
        if let ex = existing, ex.length == len {
            writePagesLocked(buf, pages: ex.pages, data: data)
            let h = Self.fnv1a(data)
            let back = hashPagesLocked(buf, pages: ex.pages, length: len)
            guard back == h else {
                verifyFailures += 1
                return false
            }
            slots[key] = Slot(pages: ex.pages, length: len, hash: h, lastUse: touchLocked(),
                              protected: protected || ex.protected, expiresAt: expiresAt)
            writes += 1
            bytesWritten += len
            return true
        }
        // 先写新页并校验，成功后才释放旧页，避免变长/失败时破坏旧数据
        let newPages = allocatePagesLocked(pagesNeeded)
        guard newPages.count == pagesNeeded else {
            freePages.append(contentsOf: newPages)
            rejected += 1
            return false
        }
        writePagesLocked(buf, pages: newPages, data: data)
        let h = Self.fnv1a(data)
        guard hashPagesLocked(buf, pages: newPages, length: len) == h else {
            freePages.append(contentsOf: newPages)
            verifyFailures += 1
            return false
        }
        if let ex = existing {
            freePages.append(contentsOf: ex.pages)
            usedBytes = max(0, usedBytes - ex.length)
        }
        slots[key] = Slot(pages: newPages, length: len, hash: h, lastUse: touchLocked(),
                          protected: protected, expiresAt: expiresAt)
        usedBytes += len
        writes += 1
        bytesWritten += len
        return true
    }

    func load(key: String) -> Data? {
        lock.lock()
        defer { lock.unlock() }
        guard let s = slots[key] else { return nil }
        if s.expiresAt > 0 && s.expiresAt <= Date().timeIntervalSince1970 {
            freeSlotLocked(s)
            slots.removeValue(forKey: key)
            expired += 1
            return nil
        }
        guard let buf = buffer, !s.pages.isEmpty, s.pages.count * Self.pageBytes >= s.length else {
            return nil
        }
        guard hashPagesLocked(buf, pages: s.pages, length: s.length) == s.hash else {
            verifyFailures += 1
            return nil
        }
        reads += 1
        bytesRead += s.length
        slots[key]?.lastUse = touchLocked()
        return readPagesLocked(buf, pages: s.pages, length: s.length)
    }

    @discardableResult
    func remove(key: String) -> Bool {
        lock.lock()
        defer { lock.unlock() }
        guard let s = slots.removeValue(forKey: key) else { return false }
        freePages.append(contentsOf: s.pages)
        usedBytes = max(0, usedBytes - s.length)
        return true
    }

    func releaseAll() {
        lock.lock()
        defer { lock.unlock() }
        buffer = nil
        slots.removeAll()
        freePages.removeAll()
        nextPage = 0
        clock = 0
        capacityBytes = 0
        usedBytes = 0
        writes = 0
        reads = 0
        verifyFailures = 0
        rejected = 0
        bytesWritten = 0
        bytesRead = 0
        evictions = 0
        expired = 0
        pageAllocs = 0
        pageReuses = 0
    }

    func snapshot() -> Stats {
        lock.lock()
        defer { lock.unlock() }
        let pagesUsed = slots.values.reduce(0) { $0 + $1.pages.count }
        return Stats(capacityBytes: capacityBytes, usedBytes: usedBytes,
                     entryCount: slots.count, writes: writes, reads: reads,
                     verifyFailures: verifyFailures, rejected: rejected,
                     bytesWritten: bytesWritten, bytesRead: bytesRead,
                     evictions: evictions, expired: expired,
                     pageAllocs: pageAllocs, pageReuses: pageReuses,
                     pagesUsed: pagesUsed, pageCapacity: bufferPages)
    }
}

/// 显存加速总控：能力探测、两个独立持久化开关、缓存生命周期、GPU 往返自检。
/// 说明：开关与统计发布在主线程调用（设置页/自检）；热数据写入可在主线程的 onMain 回调内调用。
final class VramAccelerator: ObservableObject {
    static let shared = VramAccelerator()

    static let keyEnabled = "wb.ram.vram.enabled"
    static let keyPrefer = "wb.ram.vram.prefer"
    /// 按当天统计的跨重启累计仪表（单键字典，含日期，低频节流落盘，跨天自动归零）
    static let keyTotals = "wb.ram.vram.totals"
    /// 不初始化 Metal 设备即可判断持久化开关（默认开启；仅 Metal 可用时才真正分配显存）
    static var enabledPreference: Bool {
        (UserDefaults.standard.object(forKey: keyEnabled) as? Bool) ?? true
    }
    static let hardCapBytes = 512 * 1024 * 1024
    static let baseCapBytes = 4 * 1024 * 1024
    static let baseMaxEntryBytes = 512 * 1024
    static let preferMaxEntryBytes = 4 * 1024 * 1024
    static let selfTestBytes = 256 * 1024

    private let store: AppAppearanceStore
    private let deviceProvider: () -> MTLDevice?
    private let allDevicesProvider: () -> [MTLDevice]
    private let device: MTLDevice?
    private let queue: MTLCommandQueue?
    private let allDeviceNames: [String]
    private var cache: VramHotCache?

    @Published private(set) var available: Bool = false
    @Published private(set) var deviceInfo: VramDeviceInfo?
    @Published private(set) var deviceCount: Int = 0
    @Published private(set) var enabled: Bool = false
    @Published private(set) var prefer: Bool = false
    @Published private(set) var capacityBytes: Int = 0
    @Published private(set) var limitBytes: Int = 0
    @Published private(set) var usedBytes: Int = 0
    @Published private(set) var entryCount: Int = 0
    @Published private(set) var writes: Int = 0
    @Published private(set) var reads: Int = 0
    @Published private(set) var verifyFailures: Int = 0
    @Published private(set) var rejected: Int = 0
    @Published private(set) var bytesWritten: Int = 0
    @Published private(set) var bytesRead: Int = 0
    @Published private(set) var evictions: Int = 0
    @Published private(set) var expired: Int = 0
    @Published private(set) var pageReuses: Int = 0
    @Published private(set) var mirrorWrites: Int = 0
    @Published private(set) var mirrorBytes: Int = 0
    @Published private(set) var lastMirrorKey: String = ""
    @Published private(set) var lastMirrorBytes: Int = 0
    // 当天累计（与本次会话统计分开；按日期落盘，同一天重启后仍保留，跨天自动归零）
    @Published private(set) var totalWrites: Int = 0
    @Published private(set) var totalReads: Int = 0
    @Published private(set) var totalBytesWritten: Int = 0
    @Published private(set) var totalBytesRead: Int = 0
    @Published private(set) var totalVerifyFailures: Int = 0
    @Published private(set) var totalRejected: Int = 0
    @Published private(set) var totalMirrorWrites: Int = 0
    @Published private(set) var totalMirrorBytes: Int = 0

    private var prevWrites = 0
    private var prevReads = 0
    private var prevBytesWritten = 0
    private var prevBytesRead = 0
    private var prevVerifyFailures = 0
    private var prevRejected = 0
    private var totalsDay = ""
    private var totalsDirty = false
    private var totalsPersistWork: DispatchWorkItem?
    static let totalsPersistDelay: TimeInterval = 0.5
    @Published private(set) var statusReason: String = ""
    @Published private(set) var lastMessage: String = ""
    @Published private(set) var lastSelfTestOK: Bool?

    /// 统计发布串行化：@Published 写入必须回到主线程合并执行，
    /// 禁止在 SwiftUI body 求值或后台 helper 线程中同步触发 Combine/SwiftUI 锁。
    private let statsPublishLock = NSRecursiveLock()
    private var pendingStats: VramHotCache.Stats?
    private var pendingLimitBytes: Int = 0
    private var pendingStatsReset = false
    private var statsFlushScheduled = false
    /// 镜像发布聚合：mirrorJSON 可能在后台 helper 队列调用（wb.ram.ui.helper），
    /// 绝不能在该线程直接写 @Published 触发 ObservableObjectPublisher.send()——
    /// 会与主线程 SwiftUI AsyncRendering 的 _MovableLock 竞争并引发野指针崩溃（2027-01-01 19:41 SIGSEGV）。
    private struct MirrorPublish {
        var successCount: Int = 0
        var successBytes: Int = 0
        var lastKey: String = ""
        var lastBytes: Int = 0
        var failureKey: String = ""
        var failureBytes: Int = 0
        var failureSerialize: Bool = false
    }
    private var pendingMirror: MirrorPublish?
    private var mirrorFlushScheduled = false
    /// 仅启动自检实例置 true（NSApplication.run 前、无 SwiftUI 订阅者）：同步合并统计发布
    var syncStatsForSelfTest = false

    init(store: AppAppearanceStore = UserDefaults.standard,
         deviceProvider: @escaping () -> MTLDevice? = { MTLCreateSystemDefaultDevice() },
         allDevicesProvider: @escaping () -> [MTLDevice] = { MTLCopyAllDevices() }) {
        self.store = store
        self.deviceProvider = deviceProvider
        self.allDevicesProvider = allDevicesProvider
        let all = allDevicesProvider()
        // 双显卡 Mac 优先选择独立显存（非统一内存、非低功耗）承载热缓存，真正利用独显显存、节省系统内存
        let dev = all.first { !$0.hasUnifiedMemory && !$0.isLowPower } ?? deviceProvider()
        self.device = dev
        self.queue = dev?.makeCommandQueue()
        self.allDeviceNames = all.map { $0.name }
        self.deviceCount = all.count
        if let d = dev {
            self.available = true
            self.deviceInfo = VramDeviceInfo(
                name: d.name,
                recommendedWorkingSetBytes: UInt64(max(0, d.recommendedMaxWorkingSetSize)),
                maxBufferLength: UInt64(max(0, d.maxBufferLength)),
                hasUnifiedMemory: d.hasUnifiedMemory,
                isLowPower: d.isLowPower)
            self.statusReason = "已检测到 Metal 显卡：\(d.name)"
        } else {
            self.available = false
            self.deviceInfo = nil
            self.statusReason = "未检测到支持 Metal 的显卡，显存加速不可用"
        }
        self.totalsDay = Self.dayStamp()
        var saved: [String: Any] = [:]
        if let d = store.object(forKey: Self.keyTotals) as? [String: Any],
           (d["day"] as? String) == self.totalsDay {
            saved = d
        }
        // 崩溃安全恢复：同一天 WAL 中更大的单调计数优先，避免重启后当日累计回退
        let wal = Self.loadWALTotals(day: self.totalsDay)
        func iv(_ k: String) -> Int {
            let a = max(0, (saved[k] as? NSNumber)?.intValue ?? 0)
            let b = max(0, (wal[k] as? NSNumber)?.intValue ?? 0)
            return max(a, b)
        }
        self.totalWrites = iv("writes")
        self.totalReads = iv("reads")
        self.totalBytesWritten = iv("bytes_written")
        self.totalBytesRead = iv("bytes_read")
        self.totalVerifyFailures = iv("verify_failures")
        self.totalRejected = iv("rejected")
        self.totalMirrorWrites = iv("mirror_writes")
        self.totalMirrorBytes = iv("mirror_bytes")
        // 默认开启显存加速与显存优先：尊重用户既有偏好，Metal 不可用时不清除偏好键，
        // 仅保持 enabled=false，待可用设备出现后可自动生效
        let wantEnabled = (store.object(forKey: Self.keyEnabled) as? Bool) ?? true
        let wantPrefer = (store.object(forKey: Self.keyPrefer) as? Bool) ?? true
        self.prefer = wantPrefer
        if wantEnabled && available {
            self.enabled = true
            self.rebuildCache()
        } else {
            self.enabled = false
            if wantEnabled && !available {
                self.lastMessage = statusReason
            }
        }
    }

    /// 仅用于同模块自检直接构造验证用缓存（不对外暴露）
    var rawDevice: MTLDevice? { device }

    // MARK: 只读派生文本

    static func mibText(_ bytes: Int) -> String {
        let b = max(0, bytes)
        if b >= 1024 * 1024 {
            return String(format: "%.1f MiB", Double(b) / 1048576.0)
        }
        return String(format: "%.0f KiB", Double(b) / 1024.0)
    }

    /// 仪表用字节格式（B / KiB / MiB / GiB）
    static func byteText(_ bytes: Int) -> String {
        let b = max(0, bytes)
        if b >= 1024 * 1024 * 1024 * 1024 { return String(format: "%.2f TiB", Double(b) / 1099511627776.0) }
        if b >= 1024 * 1024 * 1024 { return String(format: "%.2f GiB", Double(b) / 1073741824.0) }
        if b >= 1024 * 1024 { return String(format: "%.2f MiB", Double(b) / 1048576.0) }
        if b >= 1024 { return String(format: "%.1f KiB", Double(b) / 1024.0) }
        return "\(b) B"
    }

    var ceilingBytes: Int {
        guard let info = deviceInfo else { return 0 }
        // 任意 Metal 显卡可移植：部分驱动/虚拟 GPU 上报工作集为 0，回退为 min(最大单缓冲, 1 GiB) 再取 25%
        var ws = info.recommendedWorkingSetBytes
        if ws == 0 {
            ws = min(info.maxBufferLength, UInt64(1) << 30)
        }
        ws = min(ws, UInt64(Int.max))
        return max(0, min(Self.hardCapBytes, Int(ws / 4)))
    }

    var activeLimitBytes: Int {
        guard enabled else { return 0 }
        let c = ceilingBytes
        return prefer ? c : min(c, Self.baseCapBytes)
    }

    var activeMaxEntryBytes: Int {
        let cap = activeLimitBytes
        guard cap > 0 else { return 0 }
        return min(prefer ? Self.preferMaxEntryBytes : Self.baseMaxEntryBytes, cap)
    }

    var deviceSummary: String {
        guard let d = deviceInfo else { return "未检测到 Metal 显卡（无法使用显存加速）" }
        let ws = Double(d.recommendedWorkingSetBytes) / 1048576.0
        let kind = d.hasUnifiedMemory ? "统一内存" : "独立显存"
        let wsText = d.recommendedWorkingSetBytes > 0 ? String(format: "工作集 %.0f MiB", ws) : "工作集未上报（已回退）"
        let multi = allDeviceNames.count > 1
            ? " · 共 \(allDeviceNames.count) 个 Metal 设备（\(allDeviceNames.prefix(4).joined(separator: "、"))）"
            : ""
        return String(format: "显卡：%@ · %@ · %@（显存缓存硬上限 %@）%@",
                      d.name, kind, wsText, Self.mibText(ceilingBytes), multi)
    }

    var cacheSummary: String {
        "显存分页缓存：已用 \(Self.mibText(usedBytes)) / 已分配 \(Self.mibText(capacityBytes)) / 上限 \(Self.mibText(limitBytes)) · \(entryCount) 项 · 写入 \(writes) 次 · 读取 \(reads) 次 · 页复用 \(pageReuses) · LRU淘汰 \(evictions) · 过期 \(expired) · 校验失败 \(verifyFailures) 次 · 拒绝 \(rejected) 次"
    }

    var statusText: String {
        if !available { return "不可用：\(statusReason)" }
        if !enabled { return "已关闭（默认开启；当前手动关闭，不分配显存）" }
        return "已开启 · \(prefer ? "显存优先" : "按需少量") · 上限 \(Self.mibText(limitBytes))"
    }

    /// 热缓存自身不读/写真实硬盘：仅内存镜像对象进出显存（开关偏好另由系统偏好写入）。
    var realDiskReadBytes: Int { 0 }
    var realDiskWriteBytes: Int { 0 }
    var realDiskReadOps: Int { 0 }
    var realDiskWriteOps: Int { 0 }

    /// 显存读写仪表：读/写字节与操作次数（含镜像与自检）
    var ioSummary: String {
        "显存读写：读 \(Self.byteText(bytesRead))（\(reads) 次） · 写 \(Self.byteText(bytesWritten))（\(writes) 次）"
    }

    /// 真实硬盘读写仪表：恒为 0，明确不落盘
    var diskSummary: String {
        "真实硬盘读写：读 \(Self.byteText(realDiskReadBytes))（\(realDiskReadOps) 次） · 写 \(Self.byteText(realDiskWriteBytes))（\(realDiskWriteOps) 次） · 热数据不落盘、不回写 SSD"
    }

    /// 与内存盘关系：独立缓存，不承载内存盘文件、不参与回写
    var ramDiskSummary: String {
        "与内存盘交互：无（独立缓存；不占用内存盘容量，不承载内存盘文件，不作为内存盘回写/后端）"
    }

    var mirrorSummary: String {
        if mirrorWrites == 0 {
            return "热数据镜像：尚无（开启后缓存链接清单变化时镜像）"
        }
        return "热数据镜像：\(mirrorWrites) 次 · 累计 \(Self.byteText(mirrorBytes)) · 最近 \(lastMirrorKey) \(Self.byteText(lastMirrorBytes))"
    }

    /// 当天日期键（本地时区 yyyy-MM-dd）：所有读写统计按天计，跨天归零
    static func dayStamp(_ date: Date = Date()) -> String {
        let c = Calendar.current.dateComponents([.year, .month, .day], from: date)
        return String(format: "%04d-%02d-%02d", c.year ?? 0, c.month ?? 0, c.day ?? 0)
    }

    /// 周期检查跨天：日期变化则把当天累计归零并等待节流落盘
    func rolloverDailyIfNeeded() {
        let d = Self.dayStamp()
        guard totalsDay != d else { return }
        totalsDay = d
        totalWrites = 0
        totalReads = 0
        totalBytesWritten = 0
        totalBytesRead = 0
        totalVerifyFailures = 0
        totalRejected = 0
        totalMirrorWrites = 0
        totalMirrorBytes = 0
        totalsDirty = true
        scheduleTotalsPersist()
    }

    /// 当天累计仪表摘要（按日期持久，同一天重启后仍保留；跨天自动归零，可用「重置今日仪表」清零）
    var totalsSummary: String {
        "今日累计（跨重启保留）：显存读 \(Self.byteText(totalBytesRead))（\(totalReads) 次） · 写 \(Self.byteText(totalBytesWritten))（\(totalWrites) 次） · 镜像 \(totalMirrorWrites) 次 \(Self.byteText(totalMirrorBytes)) · 校验失败 \(totalVerifyFailures) 次 · 拒绝 \(totalRejected) 次"
    }

    // MARK: 生命周期

    private func rebuildCache() {
        guard let dev = device else {
            cache = nil
            resetStats()
            return
        }
        let limit = activeLimitBytes
        let maxEntry = activeMaxEntryBytes
        guard limit > 0, maxEntry > 0 else {
            cache = nil
            resetStats()
            limitBytes = 0
            return
        }
        let c = VramHotCache(device: dev, limitBytes: limit, maxEntryBytes: maxEntry)
        cache = c
        capacityBytes = 0
        usedBytes = 0
        entryCount = 0
        writes = 0
        reads = 0
        verifyFailures = 0
        rejected = 0
        bytesWritten = 0
        bytesRead = 0
        evictions = 0
        expired = 0
        pageReuses = 0
        mirrorWrites = 0
        mirrorBytes = 0
        lastMirrorKey = ""
        lastMirrorBytes = 0
        limitBytes = limit
        resetSessionTrackers()
    }

    private func resetStats() {
        capacityBytes = 0
        usedBytes = 0
        entryCount = 0
        writes = 0
        reads = 0
        verifyFailures = 0
        rejected = 0
        bytesWritten = 0
        bytesRead = 0
        evictions = 0
        expired = 0
        pageReuses = 0
        mirrorWrites = 0
        mirrorBytes = 0
        lastMirrorKey = ""
        lastMirrorBytes = 0
        resetSessionTrackers()
    }

    /// 会话统计被清零/重建后，累计增量基线同步归零（累计值本身保留）
    private func resetSessionTrackers() {
        prevWrites = 0
        prevReads = 0
        prevBytesWritten = 0
        prevBytesRead = 0
        prevVerifyFailures = 0
        prevRejected = 0
    }

    /// 把会话统计的新增差值累加到当天累计；跨天先归零，落盘由 scheduleTotalsPersist 节流
    private func accumulateTotals(writes w: Int, reads r: Int, bw: Int, br: Int, vf: Int, rj: Int) {
        rolloverDailyIfNeeded()
        var changed = false
        if w > prevWrites { totalWrites += w - prevWrites; changed = true }
        if r > prevReads { totalReads += r - prevReads; changed = true }
        if bw > prevBytesWritten { totalBytesWritten += bw - prevBytesWritten; changed = true }
        if br > prevBytesRead { totalBytesRead += br - prevBytesRead; changed = true }
        if vf > prevVerifyFailures { totalVerifyFailures += vf - prevVerifyFailures; changed = true }
        if rj > prevRejected { totalRejected += rj - prevRejected; changed = true }
        prevWrites = w; prevReads = r; prevBytesWritten = bw; prevBytesRead = br
        prevVerifyFailures = vf; prevRejected = rj
        if changed {
            totalsDirty = true
            scheduleTotalsPersist()
        }
    }

    private func scheduleTotalsPersist() {
        totalsPersistWork?.cancel()
        let work = DispatchWorkItem { [weak self] in self?.flushStatsNow() }
        totalsPersistWork = work
        DispatchQueue.main.asyncAfter(deadline: .now() + Self.totalsPersistDelay, execute: work)
    }

    /// 立即把当天累计仪表写为一个偏好键（含日期，仅在有变化时写；退出/跨天/重建前调用）
    func flushStatsNow() {
        totalsPersistWork?.cancel()
        totalsPersistWork = nil
        rolloverDailyIfNeeded()
        guard totalsDirty else { return }
        let d: [String: Any] = ["day": totalsDay, "writes": totalWrites, "reads": totalReads,
                                "bytes_written": totalBytesWritten, "bytes_read": totalBytesRead,
                                "verify_failures": totalVerifyFailures, "rejected": totalRejected,
                                "mirror_writes": totalMirrorWrites, "mirror_bytes": totalMirrorBytes]
        store.set(d, forKey: Self.keyTotals)
        (store as? UserDefaults)?.synchronize()
        Self.appendWALTotals(d)
        totalsDirty = false
    }

    /// 当日统计 WAL 路径：与 Python 引擎共享同一崩溃安全日志
    static var walPath: String {
        if let p = ProcessInfo.processInfo.environment["WB_RAM_DAILY_WAL"], !p.isEmpty { return p }
        return RAM_HOME_DIR + "/日志/daily_stats.jsonl"
    }

    /// 逐行解析当天 vram 来源的最后一条计数器快照
    static func loadWALTotals(day: String) -> [String: Any] {
        guard let data = FileManager.default.contents(atPath: walPath),
              let text = String(data: data, encoding: .utf8) else { return [:] }
        var latest: [String: Any] = [:]
        for line in text.split(separator: "\n") {
            guard let obj = try? JSONSerialization.jsonObject(with: Data(line.utf8)) as? [String: Any],
                  (obj["source"] as? String) == "vram",
                  (obj["day"] as? String) == day else { continue }
            latest = obj
        }
        return latest
    }

    /// 单行 append + fsync：崩溃/强杀时当日累计不回退
    static func appendWALTotals(_ d: [String: Any]) {
        let fm = FileManager.default
        let path = walPath
        let dir = (path as NSString).deletingLastPathComponent
        try? fm.createDirectory(atPath: dir, withIntermediateDirectories: true)
        let lockPath = path + ".lock"
        let lockFD = open(lockPath, O_WRONLY | O_CREAT, 0o644)
        if lockFD >= 0 {
            _ = flock(lockFD, LOCK_EX)
        }
        defer {
            if lockFD >= 0 {
                _ = flock(lockFD, LOCK_UN)
                close(lockFD)
            }
        }
        if let data = fm.contents(atPath: path), let text = String(data: data, encoding: .utf8),
           let first = text.split(separator: "\n").first,
           let obj = try? JSONSerialization.jsonObject(with: Data(first.utf8)) as? [String: Any],
           let oldDay = obj["day"] as? String, oldDay != (d["day"] as? String) {
            let rotated = (dir as NSString).appendingPathComponent("daily_stats.\(oldDay).jsonl")
            try? fm.removeItem(atPath: rotated)
            try? fm.moveItem(atPath: path, toPath: rotated)
        }
        var row: [String: Any] = ["day": d["day"] ?? "", "source": "vram",
                                  "ts": Date().timeIntervalSince1970]
        for k in ["writes", "reads", "bytes_written", "bytes_read",
                  "verify_failures", "rejected", "mirror_writes", "mirror_bytes"] {
            row[k] = max(0, (d[k] as? NSNumber)?.intValue ?? 0)
        }
        guard let json = try? JSONSerialization.data(withJSONObject: row, options: [.sortedKeys]),
              let line = String(data: json, encoding: .utf8) else { return }
        let fd = open(path, O_WRONLY | O_CREAT | O_APPEND, 0o644)
        guard fd >= 0 else { return }
        let bytes = Array((line + "\n").utf8)
        bytes.withUnsafeBufferPointer { buf in
            var offset = 0
            while offset < buf.count {
                let n = write(fd, buf.baseAddress?.advanced(by: offset), buf.count - offset)
                if n <= 0 { break }
                offset += n
            }
        }
        fsync(fd)
        close(fd)
    }

    /// 重置当天累计仪表（显式用户操作）
    func resetTotals() {
        totalsDay = Self.dayStamp()
        totalWrites = 0; totalReads = 0; totalBytesWritten = 0; totalBytesRead = 0
        totalVerifyFailures = 0; totalRejected = 0; totalMirrorWrites = 0; totalMirrorBytes = 0
        totalsDirty = true
        flushStatsNow()
        lastMessage = "已重置今日累计仪表"
    }

    /// 仅采集快照并投递到主线程合并发布；绝不在调用线程同步写 @Published。
    private func refreshStats() {
        if let c = cache {
            let s = c.snapshot()
            enqueueStatsPublish(snapshot: s, limit: c.limitBytes, reset: false)
        } else {
            enqueueStatsPublish(snapshot: nil, limit: 0, reset: true)
        }
    }

    private func enqueueStatsPublish(snapshot: VramHotCache.Stats?, limit: Int, reset: Bool) {
        statsPublishLock.lock()
        pendingStats = snapshot
        pendingLimitBytes = limit
        pendingStatsReset = reset
        let shouldSchedule = !statsFlushScheduled
        statsFlushScheduled = true
        let sync = syncStatsForSelfTest && Thread.isMainThread
        statsPublishLock.unlock()
        if sync {
            flushStatsOnMain()
        } else if shouldSchedule {
            DispatchQueue.main.async { [weak self] in self?.flushStatsOnMain() }
        }
    }

    private func flushStatsOnMain() {
        statsPublishLock.lock()
        let s = pendingStats
        let lim = pendingLimitBytes
        let needReset = pendingStatsReset
        pendingStats = nil
        pendingStatsReset = false
        statsFlushScheduled = false
        statsPublishLock.unlock()
        if needReset {
            resetStats()
            limitBytes = 0
            return
        }
        guard let st = s else { return }
        capacityBytes = st.capacityBytes
        usedBytes = st.usedBytes
        entryCount = st.entryCount
        writes = st.writes
        reads = st.reads
        verifyFailures = st.verifyFailures
        rejected = st.rejected
        bytesWritten = st.bytesWritten
        bytesRead = st.bytesRead
        evictions = st.evictions
        expired = st.expired
        pageReuses = st.pageReuses
        limitBytes = lim
        accumulateTotals(writes: st.writes, reads: st.reads, bw: st.bytesWritten,
                         br: st.bytesRead, vf: st.verifyFailures, rj: st.rejected)
    }

    @discardableResult
    func setEnabled(_ on: Bool) -> Bool {
        guard !on || available else {
            lastMessage = statusReason
            return false
        }
        guard enabled != on else { return true }
        if on {
            guard ceilingBytes > 0 else {
                lastMessage = "显存容量不足，无法开启显存加速"
                return false
            }
        }
        enabled = on
        store.set(on, forKey: Self.keyEnabled)
        if on {
            rebuildCache()
            lastMessage = cache == nil
                ? "显存缓存初始化失败"
                : "已开启显存加速（\(prefer ? "显存优先" : "按需少量")，上限 \(Self.mibText(limitBytes))）"
        } else {
            cache?.releaseAll()
            cache = nil
            resetStats()
            limitBytes = 0
            lastSelfTestOK = nil
            lastMessage = "已关闭显存加速并释放显存缓存"
        }
        return true
    }

    @discardableResult
    func setPrefer(_ on: Bool) -> Bool {
        guard available, enabled else {
            lastMessage = "请先开启显存加速再切换「显存优先」"
            return false
        }
        guard prefer != on else { return true }
        prefer = on
        store.set(on, forKey: Self.keyPrefer)
        // 切换上限时重建缓存并清空旧显存数据，避免超限
        rebuildCache()
        lastMessage = on
            ? "已启用显存优先：上限提升至 \(Self.mibText(limitBytes))，单条热数据上限 \(Self.mibText(activeMaxEntryBytes))（已清空旧显存缓存）"
            : "已关闭显存优先：上限收回 \(Self.mibText(limitBytes))，单条热数据上限 \(Self.mibText(activeMaxEntryBytes))（已清空旧显存缓存）"
        return true
    }

    func clearCache() {
        guard let c = cache else { return }
        c.releaseAll()
        refreshStats()
        mirrorWrites = 0
        mirrorBytes = 0
        lastMirrorKey = ""
        lastMirrorBytes = 0
        lastMessage = "已清空显存热缓存"
    }

    /// 将真实内部热数据（JSON 可序列化对象）镜像进显存热缓存。未开启时零开销直接返回。
    /// 线程安全：可在后台 helper 队列调用；本函数绝不直接写 @Published，
    /// 成功/失败结果聚合后统一投递主线程 flushMirrorOnMain() 发布。
    @discardableResult
    func mirrorJSON(key: String, object: Any) -> Bool {
        guard enabled, let c = cache else { return false }
        guard JSONSerialization.isValidJSONObject(object),
              let data = try? JSONSerialization.data(withJSONObject: object, options: []) else {
            enqueueMirrorPublish(ok: false, key: key, bytes: 0, serializeFailed: true)
            return false
        }
        let ok = c.put(key: key, data: data, protected: true, evict: true)
        refreshStats()
        enqueueMirrorPublish(ok: ok, key: key, bytes: data.count, serializeFailed: false)
        return ok
    }

    /// 镜像结果聚合入队：同一发布窗口内多次成功合并计数，避免后台直接触碰 SwiftUI 状态。
    private func enqueueMirrorPublish(ok: Bool, key: String, bytes: Int, serializeFailed: Bool) {
        statsPublishLock.lock()
        var p = pendingMirror ?? MirrorPublish()
        if ok {
            p.successCount += 1
            p.successBytes += bytes
            p.lastKey = key
            p.lastBytes = bytes
        } else {
            p.failureKey = key
            p.failureBytes = bytes
            p.failureSerialize = serializeFailed
        }
        pendingMirror = p
        let shouldSchedule = !mirrorFlushScheduled
        mirrorFlushScheduled = true
        let onMain = Thread.isMainThread
        statsPublishLock.unlock()
        if onMain {
            flushMirrorOnMain()
        } else if shouldSchedule {
            DispatchQueue.main.async { [weak self] in self?.flushMirrorOnMain() }
        }
    }

    /// 主线程发布镜像聚合结果：所有 @Published 写入只在此处发生。
    private func flushMirrorOnMain() {
        statsPublishLock.lock()
        let p = pendingMirror
        pendingMirror = nil
        mirrorFlushScheduled = false
        statsPublishLock.unlock()
        guard let p = p, enabled else { return }
        if p.successCount > 0 {
            mirrorWrites += p.successCount
            mirrorBytes += p.successBytes
            lastMirrorKey = p.lastKey
            lastMirrorBytes = p.lastBytes
            totalMirrorWrites += p.successCount
            totalMirrorBytes += p.successBytes
            totalsDirty = true
            scheduleTotalsPersist()
        }
        if !p.failureKey.isEmpty {
            if p.failureSerialize {
                lastMessage = "显存镜像失败：无法序列化 \(p.failureKey)"
            } else {
                lastMessage = "显存镜像未写入：\(p.failureKey)（\(p.failureBytes) 字节，超出单条上限 \(activeMaxEntryBytes) 或总上限 \(limitBytes)）"
            }
        }
    }

    /// 从显存热缓存读回 JSON 可序列化热数据；用于 helper 短暂不可用时的零磁盘读回兜底。
    func readJSON(key: String) -> Any? {
        guard enabled, let c = cache, let data = c.load(key: key) else { return nil }
        refreshStats()
        return try? JSONSerialization.jsonObject(with: data)
    }

    /// 原始字节写入显存热缓存（供显存冷日志分层使用，带 FNV-1a 校验与容量上限）。
    /// 日志层使用 LRU 可淘汰模式：写满时回收最久未用日志页，不挤占受保护热索引。
    @discardableResult
    func putRaw(key: String, data: Data, ttl: TimeInterval? = nil) -> Bool {
        guard enabled, let c = cache else { return false }
        let ok = c.put(key: key, data: data, protected: false, evict: true, ttl: ttl)
        refreshStats()
        return ok
    }

    /// 只读读回显存热缓存，不触发统计发布（供 SwiftUI body 求值期间读取清单使用）。
    func peekRaw(key: String) -> Data? {
        guard enabled, let c = cache else { return nil }
        return c.load(key: key)
    }

    /// 原始字节读回显存热缓存。
    func readRaw(key: String) -> Data? {
        guard enabled, let c = cache else { return nil }
        let data = c.load(key: key)
        refreshStats()
        return data
    }

    /// 释放显存热缓存中的单条（冷日志恢复后回收显存）。
    @discardableResult
    func removeRaw(key: String) -> Bool {
        guard enabled, let c = cache else { return false }
        let ok = c.remove(key: key)
        refreshStats()
        return ok
    }

    // MARK: 自检

    /// Metal 命令队列 blit 往返校验（256 KiB）+ 热缓存写入/读回校验。不触碰任何磁盘数据。
    @discardableResult
    func runSelfTest() -> Bool {
        guard available, let dev = device, let q = queue else {
            lastSelfTestOK = false
            lastMessage = "显存自检不可用：\(statusReason)"
            return false
        }
        let len = Self.selfTestBytes
        guard let src = dev.makeBuffer(length: len, options: .storageModeShared),
              let dst = dev.makeBuffer(length: len, options: .storageModeShared),
              let cb = q.makeCommandBuffer(),
              let blit = cb.makeBlitCommandEncoder() else {
            lastSelfTestOK = false
            lastMessage = "显存自检失败：创建 Metal 缓冲或命令队列失败"
            return false
        }
        let sp = src.contents().bindMemory(to: UInt8.self, capacity: len)
        for i in 0..<len { sp[i] = UInt8((i &* 31 &+ 7) & 0xFF) }
        memset(dst.contents(), 0, len)
        blit.copy(from: src, sourceOffset: 0, to: dst, destinationOffset: 0, size: len)
        blit.endEncoding()
        let t0 = CFAbsoluteTimeGetCurrent()
        cb.commit()
        cb.waitUntilCompleted()
        let ms = (CFAbsoluteTimeGetCurrent() - t0) * 1000.0
        guard cb.status == .completed else {
            lastSelfTestOK = false
            lastMessage = "显存自检失败：Metal 缓冲拷贝未完成（status=\(cb.status.rawValue)）"
            return false
        }
        let dp = dst.contents().bindMemory(to: UInt8.self, capacity: len)
        for i in 0..<len where dp[i] != UInt8((i &* 31 &+ 7) & 0xFF) {
            lastSelfTestOK = false
            lastMessage = "显存自检失败：Metal 缓冲读回不一致（偏移 \(i)）"
            return false
        }
        var cacheText = "未开启热缓存"
        if enabled, let c = cache {
            let payload = Data((0..<4096).map { UInt8(($0 &* 17 &+ 3) & 0xFF) })
            let putOK = c.put(key: "__selftest__", data: payload)
            let got = c.load(key: "__selftest__")
            refreshStats()
            guard putOK, got == payload else {
                lastSelfTestOK = false
                lastMessage = "显存自检失败：热缓存写入/读回不一致"
                return false
            }
            cacheText = "热缓存写读一致 4 KiB"
        }
        lastSelfTestOK = true
        lastMessage = String(format: "显存自检通过：Metal 缓冲拷贝 %d KiB 往返一致 · %.2f ms · %@",
                             len / 1024, ms, cacheText)
        return true
    }
}
