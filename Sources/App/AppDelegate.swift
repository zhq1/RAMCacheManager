import AppKit
import SwiftUI

private var wbRamSignalQuit = false

/// 菜单栏常驻主 App：统一承载 SwiftUI 主窗口与可开关的桌面空间控件。
/// 指标与清理全部复用 RamMonitorCore.swift 的 MonitorModel（单一数据源）。
final class AppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate {
    static var shared: AppDelegate?

    /// 主窗口唯一层级：恒为普通层（.normal）。不升浮动层，任何其它软件窗口都能正常盖住本软件；
    /// 只有点按本软件自己的窗口时，才由系统激活把主窗口带到正常窗口前；
    /// 点击其它软件绝不抬升本软件窗口（详见 handleExternalClick / handleOwnClick）。
    static let mainWindowLevel: NSWindow.Level = .normal

    let model = MonitorModel()
    var window: NSWindow?
    var statusItem: NSStatusItem?
    var statusMenu: NSMenu?
    var panel: WidgetPanel?
    private var globalClickMonitor: Any?
    private var localClickMonitor: Any?
    private var otherAppActivateObserver: Any?
    private var desktopWidgetPinned = false
    private var statusPeekVisible = false
    private var timer: Timer?
    private var ioTimer: Timer?
    private var runtimeIOTimer: Timer?
    private var diskTimer: Timer?
    private var periodicCleanTimer: Timer?
    private var procLiveTimer: Timer?
    private var lastPeriodicClean: Date = Date()
    private var activity: NSObjectProtocol?
    private var userQuitRequested = false
    private var panelFramePersistWork: DispatchWorkItem?

    private let showKey = "wb.ram.showDesktopWidget"
    private let posXKey = "wb.ram.widget.x"
    private let posYKey = "wb.ram.widget.y"
    private let sizeWKey = "wb.ram.widget.w"
    private let sizeHKey = "wb.ram.widget.h"
    private let defaultSize = NSSize(width: 380, height: 720)
    private let minSize = NSSize(width: 340, height: 440)
    private let maxSize = NSSize(width: 900, height: 1200)

    /// 双状态独立：pinned=设置页/菜单常驻开关（持久化，点外不隐藏）；
    /// peek=状态栏图标临时悬浮（会话态，点外自动隐藏，零偏好写盘）。
    var isDesktopWidgetVisible: Bool { desktopWidgetPinned || statusPeekVisible }

    func applicationDidFinishLaunching(_ notification: Notification) {
        Self.shared = self
        NSApp.setActivationPolicy(.accessory)
        desktopWidgetPinned = UserDefaults.standard.object(forKey: showKey) as? Bool ?? false
        setupMenuBar()
        setupMainWindow()
        installOutsideClickMonitors()
        installOtherAppActivateObserver()
        startTimers()
        DaemonSupervisor.shared.start()
        NotificationCenter.default.addObserver(
            forName: .wbGPUAccelChanged, object: nil, queue: .main) { [weak self] _ in
                guard let self = self else { return }
                let accel = AppAppearance.shared.gpuAccel
                for w in NSApp.windows {
                    applyGpuAccel(to: w.contentView, gpuAccel: accel)
                    if w === self.panel { w.hasShadow = accel }
                }
            }
        // 调试交割日志：仅当上次主动打开过调试开关才生成报告，并清理超过 1 天的调试日志
        DispatchQueue.global(qos: .utility).async { [weak self] in
            self?.model.loadDebugState()
        }
        // 外部脚本/测试可用 SIGUSR1 触发与点击「退出」完全相同的优雅退出路径
        signal(SIGUSR1) { _ in
            wbRamSignalQuit = true
            DispatchQueue.main.async { NSApp.terminate(nil) }
        }
        // SIGTERM（安装脚本 pkill / 系统注销）：走与「退出」相同的优雅退出，停止全部守护，避免旧守护残留后再起一套重复进程
        signal(SIGTERM) { _ in
            wbRamSignalQuit = true
            DispatchQueue.main.async { NSApp.terminate(nil) }
        }
        if ProcessInfo.processInfo.environment["WB_RAM_TEST_CLOSE_WINDOW"] == "1" {
            Timer.scheduledTimer(withTimeInterval: 1.0, repeats: false) { [weak self] _ in
                self?.window?.close()
                Timer.scheduledTimer(withTimeInterval: 0.5, repeats: false) { [weak self] _ in
                    self?.showWindow()
                    print("WINDOW_REOPEN_OK")
                    fflush(stdout)
                    self?.userQuit()
                }
            }
        }
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { false }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        (userQuitRequested || wbRamSignalQuit) ? .terminateNow : .terminateCancel
    }

    private func setupMainWindow() {
        let root = ContentView(
            model: model,
            showDesktopWidget: isDesktopWidgetVisible,
            onCleanAll: { [weak self] in self?.confirmCleanAll() },
            onOpenShared: { [weak self] in self?.openShared() },
            onRestart: { [weak self] in self?.restartPanel() },
            onRestartAll: { [weak self] in self?.restartAll() },
            onQuit: { [weak self] in self?.userQuit() }
        )
        let w = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 820, height: 900),
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered, defer: false
        )
        w.center()
        w.minSize = NSSize(width: 740, height: 620)
        w.setFrameAutosaveName("RAMCacheManagerMainWindowV6")
        w.title = "RAMCacheManager"
        w.appearance = NSAppearance(named: .darkAqua)
        // 主窗口恒为普通层：其它软件窗口可正常盖住本软件，不再永久置顶干扰其它应用。
        // 只有点按本软件自己的窗口才由系统激活带到前面，任何点击都不把主窗口升到浮动层。
        w.level = Self.mainWindowLevel
        // 透明内容区：多彩/液态玻璃背景与「全局不透明度」可透出桌面（标题栏仍由系统绘制）
        w.isOpaque = false
        w.backgroundColor = .clear
        w.isReleasedWhenClosed = false
        let host = NSHostingView(rootView: root)
        configureGpuHosting(host, gpuAccel: AppAppearance.shared.gpuAccel)
        w.contentView = host
        w.setContentSize(NSSize(width: 820, height: 900))
        w.delegate = self
        w.makeKeyAndOrderFront(nil)
        window = w
    }

    func windowWillClose(_ notification: Notification) {
        if notification.object as? NSWindow === window { window = nil }
    }

    private func userQuit() {
        userQuitRequested = true
        NSApp.terminate(nil)
    }

    private func setupMenuBar() {
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        if let button = statusItem?.button {
            button.image = NSImage(systemSymbolName: "externaldrive.fill.badge.plus",
                                   accessibilityDescription: "内存盘")
            button.sendAction(on: [.leftMouseDown, .rightMouseDown])
            button.target = self
            button.action = #selector(statusIconClicked)
        }
        let menu = NSMenu()
        menu.addItem(NSMenuItem(title: "显示主窗口", action: #selector(showWindow), keyEquivalent: ""))
        let toggle = NSMenuItem(title: desktopWidgetPinned ? "关闭常驻桌面空间" : "开启常驻桌面空间",
                                action: #selector(toggleDesktopWidget), keyEquivalent: "d")
        toggle.target = self
        menu.addItem(toggle)
        let peek = NSMenuItem(title: "状态栏悬浮显示/隐藏",
                              action: #selector(toggleStatusPeek), keyEquivalent: "p")
        peek.target = self
        menu.addItem(peek)
        menu.addItem(NSMenuItem.separator())
        let restart = NSMenuItem(title: "重启面板", action: #selector(restartPanel), keyEquivalent: "r")
        restart.target = self
        menu.addItem(restart)
        let restartAll = NSMenuItem(title: "重启所有（含显存盘）", action: #selector(restartAll), keyEquivalent: "")
        restartAll.target = self
        menu.addItem(restartAll)
        menu.addItem(NSMenuItem.separator())
        menu.addItem(NSMenuItem(title: "退出（停止全部守护）", action: #selector(quitApp), keyEquivalent: "q"))
        // 不赋给 statusItem.menu：否则左键会被系统菜单吞掉，无法触发图标点击
        statusMenu = menu
    }

    /// 左键点状态栏图标：只切换临时悬浮 peek，不影响常驻 pinned；右键：保留原菜单入口
    @objc private func statusIconClicked() {
        if NSApp.currentEvent?.type == .rightMouseDown,
           let button = statusItem?.button, let menu = statusMenu {
            menu.popUp(positioning: nil, at: NSPoint(x: 0, y: button.bounds.height + 4), in: button)
            return
        }
        setStatusPeekVisible(!statusPeekVisible)
    }

    /// CleanUp 式交互：点击状态栏图标展示桌面控件，点击图标与面板之外任意位置自动隐藏。
    /// 同时承担窗口层级仲裁：按事件派发目标区分「本软件自身点击 / 其它软件点击」，
    /// 不再按点击坐标是否落在本窗口矩形内猜测——其它软件窗口盖在本软件上方时，
    /// 点那个软件的窗口坐标同样落在本窗口矩形内，旧实现会误判成点本软件而把主窗口升到最上层。
    private func installOutsideClickMonitors() {
        let mask: NSEvent.EventTypeMask = [.leftMouseDown, .rightMouseDown, .otherMouseDown]
        // 全局监视器只收到派发给其它 App/系统的点击 ⇒ 一律按外部交互处理。
        globalClickMonitor = NSEvent.addGlobalMonitorForEvents(matching: mask) { [weak self] _ in
            self?.handleExternalClick(clickPoint: NSEvent.mouseLocation)
        }
        // 本地监视器只收到派发给本 App 的点击 ⇒ 按事件所属窗口判定是否本软件自身交互。
        localClickMonitor = NSEvent.addLocalMonitorForEvents(matching: mask) { [weak self] event in
            self?.handleOwnClick(event)
            return event
        }
    }

    /// 其它应用被激活（含 Cmd+Tab / 点击其它窗口 / Dock 切换）时立即置底，不依赖本应用失活通知。
    private func installOtherAppActivateObserver() {
        otherAppActivateObserver = NSWorkspace.shared.notificationCenter.addObserver(
            forName: NSWorkspace.didActivateApplicationNotification, object: nil, queue: .main) { [weak self] note in
            guard let self = self else { return }
            guard let app = note.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication,
                  app.processIdentifier != ProcessInfo.processInfo.processIdentifier else { return }
            self.lowerOwnWindowsForOtherApp()
        }
    }

    /// 其它 App/系统点击（全局监视器）：永远按外部交互处理，绝不抬升本软件窗口。
    /// 即使点击点坐标落在本软件窗口矩形内（该窗口此刻其实被其它软件盖住），
    /// 也只做置底与临时悬浮自动隐藏，不会把本软件顶到前面。
    private func handleExternalClick(clickPoint pt: NSPoint) {
        lowerOwnWindowsForOtherApp()
        handlePeekAutoHide(clickPoint: pt)
    }

    /// 本 App 自身点击（本地监视器）：仅当事件所属窗口确为本软件主窗口/桌面控件
    /// 或落在状态栏图标上，才算自身交互；主窗口保持普通层（不升浮动层），
    /// 仅将其按正常窗口顺序置前（系统同时激活本应用）。
    private func handleOwnClick(_ event: NSEvent) {
        let pt = NSEvent.mouseLocation
        let onMain = event.window != nil && event.window === window
        let onPanel = event.window != nil && event.window === panel
        if onMain {
            if shouldBringMainWindowToFront(ownAppEvent: true, otherAppActivated: false) {
                window?.orderFront(nil)
            }
        } else if !onPanel && !isPointOnStatusItem(pt) {
            // 本 App 的其它窗口（弹窗/菜单/跟踪事件）：不抬升主窗口
            lowerOwnWindowsForOtherApp()
        }
        handlePeekAutoHide(clickPoint: pt)
    }

    private func isPointOnStatusItem(_ pt: NSPoint) -> Bool {
        guard let button = statusItem?.button, let win = button.window else { return false }
        let r = win.convertToScreen(button.convert(button.bounds, to: nil))
        return r.insetBy(dx: -4, dy: -4).contains(pt)
    }

    /// 临时悬浮 peek 的点外自动隐藏（常驻 pinned 与 peek 相互独立，点外不得关闭常驻卡片）。
    private func handlePeekAutoHide(clickPoint pt: NSPoint) {
        guard statusPeekVisible else { return }
        let panelFrame = panel?.frame
        var statusRect: NSRect?
        if let button = statusItem?.button, let win = button.window {
            statusRect = win.convertToScreen(button.convert(button.bounds, to: nil))
        }
        guard shouldHideDesktopWidget(clickPoint: pt, panelFrame: panelFrame,
                                      statusRect: statusRect) else { return }
        let next = nextWidgetVisibilityAfterOutsideClick(
            pinned: desktopWidgetPinned, peek: statusPeekVisible)
        desktopWidgetPinned = next.pinned
        if next.peek != statusPeekVisible { setStatusPeekVisible(next.peek) }
    }

    /// 其它软件获得焦点/被点击：主窗口回落普通层（恒为普通层，此处为幂等兜底），桌面控件回落桌面层。
    private func lowerOwnWindowsForOtherApp() {
        if let w = window, w.level != Self.mainWindowLevel { w.level = Self.mainWindowLevel }
        panel?.lowerToDesktopLayer()
    }

    func setDesktopWidgetPinned(_ visible: Bool) {
        desktopWidgetPinned = visible
        UserDefaults.standard.set(visible, forKey: showKey)
        applyDesktopWidgetVisibility()
    }

    func setStatusPeekVisible(_ visible: Bool) {
        statusPeekVisible = visible
        applyDesktopWidgetVisibility()
    }

    /// 兼容旧调用：等价于设置页常驻开关
    func setDesktopWidgetVisible(_ visible: Bool) { setDesktopWidgetPinned(visible) }

    private func applyDesktopWidgetVisibility() {
        let visible = isDesktopWidgetVisible
        if visible {
            ensurePanel()
        } else {
            persistPanelFrameNow()
            panel?.orderOut(nil)
            panel = nil
        }
        statusMenu?.items.first(where: { $0.action == #selector(toggleDesktopWidget) })?.title =
            desktopWidgetPinned ? "关闭常驻桌面空间" : "开启常驻桌面空间"
        // 只广播 pinned：设置页开关不受临时悬浮影响
        NotificationCenter.default.post(name: .wbDesktopWidgetVisibilityChanged, object: desktopWidgetPinned)
    }

    private func ensurePanel() {
        guard panel == nil else { panel?.orderFrontRegardless(); return }
        let root = WidgetView(
            model: model,
            metricsState: model.metricsState,
            cache: model.cache,
            onCleanAll: { [weak self] in self?.confirmCleanAll() },
            onOpenShared: { [weak self] in self?.openShared() },
            onRestart: { [weak self] in self?.restartPanel() },
            onRestartAll: { [weak self] in self?.restartAll() },
            onQuit: { [weak self] in self?.userQuit() }
        )
        let size = restoreSize()
        let p = WidgetPanel(contentRect: NSRect(origin: .zero, size: size),
                            styleMask: [.borderless, .nonactivatingPanel, .resizable],
                            backing: .buffered, defer: false)
        p.isOpaque = false
        p.backgroundColor = .clear
        p.hasShadow = AppAppearance.shared.gpuAccel
        p.minSize = minSize
        p.maxSize = maxSize
        p.level = NSWindow.Level(rawValue: WidgetPanel.desktopLevelRaw)
        p.collectionBehavior = [.canJoinAllSpaces, .stationary, .ignoresCycle]
        p.isMovableByWindowBackground = true
        p.ignoresMouseEvents = false
        p.hidesOnDeactivate = false
        p.isReleasedWhenClosed = false
        p.delegate = self
        let host = NSHostingView(rootView: root)
        host.frame = NSRect(origin: .zero, size: size)
        host.autoresizingMask = [.width, .height]
        configureGpuHosting(host, gpuAccel: AppAppearance.shared.gpuAccel)
        p.contentView = host
        panel = p
        restorePosition()
        p.orderFrontRegardless()
    }

    private func startTimers() {
        model.refresh(forceGroups: true)
        let t = Timer(timeInterval: 30.0, repeats: true) { [weak self] _ in self?.model.refresh() }
        RunLoop.main.add(t, forMode: .common)
        timer = t
        model.refreshIO()
        // 2s 高频：直接读内存盘 runtime JSON（零子进程、零 SSD 写），过 0 点立即归零刷新
        model.refreshRuntimeIO()
        let rtT = Timer(timeInterval: 2.0, repeats: true) { [weak self] _ in self?.model.refreshRuntimeIO() }
        RunLoop.main.add(rtT, forMode: .common)
        runtimeIOTimer = rtT
        let ioT = Timer(timeInterval: 30.0, repeats: true) { [weak self] _ in self?.model.refreshIO() }
        RunLoop.main.add(ioT, forMode: .common)
        ioTimer = ioT
        // 物理盘兜底：主路径已由 2s runtime 刷新覆盖，这里仅兜底旧 helper 缺少 phys_* 时的采样
        let diskT = Timer(timeInterval: 60.0, repeats: true) { [weak self] _ in self?.model.refreshDiskIO() }
        RunLoop.main.add(diskT, forMode: .common)
        diskTimer = diskT
        let cleanT = Timer(timeInterval: 60.0, repeats: true) { [weak self] _ in self?.tickPeriodicClean() }
        RunLoop.main.add(cleanT, forMode: .common)
        periodicCleanTimer = cleanT
        let procT = Timer(timeInterval: 15.0, repeats: true) { [weak self] _ in self?.model.refreshProcLive() }
        RunLoop.main.add(procT, forMode: .common)
        procLiveTimer = procT
        activity = ProcessInfo.processInfo.beginActivity(
            options: [.userInitiated, .automaticTerminationDisabled],
            reason: "wb-ram-io-refresh")
    }

    private func tickPeriodicClean() {
        let minutes = model.cache.periodicCleanMinutes
        guard minutes > 0 else { return }
        if Date().timeIntervalSince(lastPeriodicClean) >= Double(minutes) * 60.0 {
            lastPeriodicClean = Date()
            model.runPeriodicClean()
        }
    }

    private func restoreSize() -> NSSize {
        var size = defaultSize
        let ud = UserDefaults.standard
        if let w = ud.object(forKey: sizeWKey) as? NSNumber,
           let h = ud.object(forKey: sizeHKey) as? NSNumber {
            size = NSSize(width: w.doubleValue, height: h.doubleValue)
        }
        let vf = NSScreen.main?.visibleFrame ?? NSRect(x: 0, y: 0, width: 1440, height: 900)
        size.width = min(max(size.width, minSize.width), min(maxSize.width, max(minSize.width, vf.width - 16)))
        size.height = min(max(size.height, minSize.height), min(maxSize.height, max(minSize.height, vf.height - 16)))
        return size
    }

    private func restorePosition() {
        guard let p = panel, let screen = NSScreen.main else { return }
        let f = screen.visibleFrame
        let s = p.frame.size
        var origin = NSPoint(x: f.minX + 24, y: f.minY + 24)
        if let x = UserDefaults.standard.object(forKey: posXKey) as? NSNumber,
           let y = UserDefaults.standard.object(forKey: posYKey) as? NSNumber {
            let pt = NSPoint(x: x.doubleValue, y: y.doubleValue)
            if pt.x + s.width > f.minX + 20 && pt.x < f.maxX - 20
                && pt.y + s.height > f.minY + 20 && pt.y < f.maxY - 20 {
                origin = pt
            }
        }
        origin.x = max(f.minX + 8, min(origin.x, f.maxX - s.width - 8))
        origin.y = max(f.minY + 8, min(origin.y, f.maxY - s.height - 8))
        p.setFrameOrigin(origin)
    }

    /// 仅桌面卡片自身的移动/缩放才记录位置尺寸；主窗口事件不再误写卡片偏好，且拖动过程合并为落稳后写一次（减少自产磁盘写入）
    private func isPanelEvent(_ notification: Notification) -> Bool {
        guard let p = panel, let w = notification.object as? NSWindow else { return false }
        return w === p
    }

    func windowDidMove(_ notification: Notification) {
        guard isPanelEvent(notification), let p = panel else { return }
        p.scheduleIdleLower()
        schedulePanelFramePersist()
    }

    func windowDidResize(_ notification: Notification) {
        guard isPanelEvent(notification), let p = panel else { return }
        p.scheduleIdleLower()
        schedulePanelFramePersist()
    }

    private func schedulePanelFramePersist() {
        panelFramePersistWork?.cancel()
        let work = DispatchWorkItem { [weak self] in self?.persistPanelFrameNow() }
        panelFramePersistWork = work
        DispatchQueue.main.asyncAfter(deadline: .now() + 1.2, execute: work)
    }

    /// 把桌面卡片当前位置与尺寸写入偏好；拖动中由 schedulePanelFramePersist 合并，仅在停止 1.2 秒后落盘一次
    func persistPanelFrameNow() {
        panelFramePersistWork?.cancel()
        panelFramePersistWork = nil
        guard let p = panel else { return }
        let ud = UserDefaults.standard
        let x = Double(p.frame.origin.x), y = Double(p.frame.origin.y)
        let w = Double(p.frame.width), h = Double(p.frame.height)
        // 自动隐藏频繁触发；位置尺寸未变则不写偏好（减少磁盘写入）
        if (ud.object(forKey: posXKey) as? NSNumber)?.doubleValue == x,
           (ud.object(forKey: posYKey) as? NSNumber)?.doubleValue == y,
           (ud.object(forKey: sizeWKey) as? NSNumber)?.doubleValue == w,
           (ud.object(forKey: sizeHKey) as? NSNumber)?.doubleValue == h {
            return
        }
        ud.set(x, forKey: posXKey)
        ud.set(y, forKey: posYKey)
        ud.set(w, forKey: sizeWKey)
        ud.set(h, forKey: sizeHKey)
    }

    func confirmCleanAll() {
        NSApp.activate(ignoringOtherApps: true)
        let alert = NSAlert()
        alert.messageText = "清理全部可再生缓存？"
        alert.informativeText = "仅清理 QQ/微信图片视频缓存、朋友圈/公众号/QQ空间缓存、Chrome 缓存、编译缓存与系统缓存；不含 Cookie、登录态、数据库、头像与聊天记录。"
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
            alert.informativeText = "执行 Scripts/内存盘.command ensure 或打开「RAMCacheManager」主窗口后重试。"
            alert.runModal()
        }
    }

    /// 重启脚本：轮询等待旧 App 进程完全退出后再 `open -n` 拉起（最多等 60 秒）。
    /// 旧实现固定等待 1.5 秒后检查旧进程，若退出流程里 stopAll/flush 耗时超过 1.5 秒，
    /// 脚本会误判旧进程仍在并直接放弃重开，App 退出后不再回来。
    static let relaunchScript = "n=0; while [ \"$n\" -lt 120 ] && /usr/bin/pgrep -f 'RAMCacheManager.app/Contents/MacOS/RAMCacheManager' >/dev/null 2>&1; do n=$((n+1)); sleep 0.5; done; /usr/bin/open -n \"$1\""

    /// 启动等待旧进程退出后重新打开 App 的守护脚本（参数：App 路径）。
    private func spawnRelaunchAfterExit() {
        let appPath = Bundle.main.bundleURL.path
        let proc = Process()
        proc.launchPath = "/bin/sh"
        proc.arguments = ["-c", Self.relaunchScript, "wb-relaunch", appPath]
        try? proc.run()
    }

    /// 假死/显示异常时一键重启：保存位置尺寸后退出，等待旧进程完全退出后由延迟脚本重新 open -n。
    @objc func restartPanel() {
        let ud = UserDefaults.standard
        persistPanelFrameNow()
        ud.synchronize()
        spawnRelaunchAfterExit()
        userQuit()
    }

    /// 重启所有（含显存盘）：先以管理员权限重启显存卷 root 守护（服务进程与挂载重建，
    /// 清空显存卷易失缓存并短暂中断占用显存卷的程序），成功后重启面板与全部托管守护。
    @objc func restartAll() {
        let alert = NSAlert()
        alert.messageText = "重启所有（含显存盘）？"
        alert.informativeText = "将请求一次管理员授权重启显存卷守护：清空显存卷内易失缓存并短暂中断占用显存卷的程序，随后重启面板与全部托管守护。"
        alert.addButton(withTitle: "重启所有")
        alert.addButton(withTitle: "取消")
        guard alert.runModal() == .alertFirstButtonReturn else { return }
        VramVolumeModel.shared.restartDaemon { [weak self] ok, msg in
            if ok {
                self?.restartPanel()
            } else {
                let a = NSAlert()
                a.messageText = "显存卷未重启"
                a.informativeText = msg
                a.runModal()
            }
        }
    }

    @objc private func showWindow() {
        if window == nil || !(window?.isVisible ?? false) {
            setupMainWindow()
        }
        // 用户显式唤起（菜单/状态栏/启动）：保持普通层，激活并置前；
        // 不升浮动层，之后其它软件仍可正常盖住，点其它软件也不会把本窗口顶到最前。
        if let w = window, w.level != Self.mainWindowLevel { w.level = Self.mainWindowLevel }
        window?.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    @objc private func toggleDesktopWidget() {
        setDesktopWidgetPinned(!desktopWidgetPinned)
    }

    @objc private func toggleStatusPeek() {
        setStatusPeekVisible(!statusPeekVisible)
    }

    @objc private func quitApp() {
        userQuit()
    }

    func applicationWillTerminate(_ notification: Notification) {
        if let m = globalClickMonitor { NSEvent.removeMonitor(m); globalClickMonitor = nil }
        if let m = localClickMonitor { NSEvent.removeMonitor(m); localClickMonitor = nil }
        if let o = otherAppActivateObserver { NSWorkspace.shared.notificationCenter.removeObserver(o); otherAppActivateObserver = nil }
        timer?.invalidate()
        runtimeIOTimer?.invalidate()
        ioTimer?.invalidate()
        diskTimer?.invalidate()
        periodicCleanTimer?.invalidate()
        procLiveTimer?.invalidate()
        model.persistDisk()
        _ = model.runHelperSync(["--clean-on-quit"])
        DaemonSupervisor.shared.stopAll()
        VramAccelerator.shared.flushStatsNow()
        persistPanelFrameNow()
    }
}
