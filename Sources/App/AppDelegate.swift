import AppKit
import SwiftUI

/// 菜单栏常驻主 App：统一承载 SwiftUI 主窗口与可开关的桌面空间控件。
/// 指标与清理全部复用 RamMonitorCore.swift 的 MonitorModel（单一数据源）。
final class AppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate {
    static var shared: AppDelegate?

    let model = MonitorModel()
    var window: NSWindow?
    var statusItem: NSStatusItem?
    var panel: WidgetPanel?
    private var timer: Timer?
    private var ioTimer: Timer?
    private var activity: NSObjectProtocol?

    private let showKey = "wb.ram.showDesktopWidget"
    private let posXKey = "wb.ram.widget.x"
    private let posYKey = "wb.ram.widget.y"
    private let sizeWKey = "wb.ram.widget.w"
    private let sizeHKey = "wb.ram.widget.h"
    private let defaultSize = NSSize(width: 380, height: 720)
    private let minSize = NSSize(width: 340, height: 440)
    private let maxSize = NSSize(width: 900, height: 1200)

    var isDesktopWidgetVisible: Bool {
        UserDefaults.standard.object(forKey: showKey) as? Bool ?? true
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        Self.shared = self
        NSApp.setActivationPolicy(.accessory)
        setupMenuBar()
        setupMainWindow()
        setDesktopWidgetVisible(isDesktopWidgetVisible)
        startTimers()
    }

    private func setupMainWindow() {
        let root = ContentView(
            model: model,
            showDesktopWidget: isDesktopWidgetVisible,
            onCleanAll: { [weak self] in self?.confirmCleanAll() },
            onOpenShared: { [weak self] in self?.openShared() },
            onRestart: { [weak self] in self?.restartPanel() },
            onQuit: { NSApp.terminate(nil) }
        )
        let w = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 480, height: 740),
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered, defer: false
        )
        w.center()
        w.setFrameAutosaveName("RAMCacheManagerMainWindow")
        w.title = "RAMCacheManager"
        w.contentView = NSHostingView(rootView: root)
        w.delegate = self
        w.makeKeyAndOrderFront(nil)
        window = w
    }

    private func setupMenuBar() {
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        if let button = statusItem?.button {
            button.image = NSImage(systemSymbolName: "externaldrive.fill.badge.plus",
                                   accessibilityDescription: "RAM Cache")
        }
        let menu = NSMenu()
        menu.addItem(NSMenuItem(title: "显示主窗口", action: #selector(showWindow), keyEquivalent: ""))
        let toggle = NSMenuItem(title: isDesktopWidgetVisible ? "隐藏桌面空间" : "显示桌面空间",
                                action: #selector(toggleDesktopWidget), keyEquivalent: "d")
        toggle.target = self
        menu.addItem(toggle)
        menu.addItem(NSMenuItem.separator())
        let restart = NSMenuItem(title: "重启面板", action: #selector(restartPanel), keyEquivalent: "r")
        restart.target = self
        menu.addItem(restart)
        menu.addItem(NSMenuItem.separator())
        menu.addItem(NSMenuItem(title: "退出", action: #selector(quitApp), keyEquivalent: "q"))
        statusItem?.menu = menu
    }

    func setDesktopWidgetVisible(_ visible: Bool) {
        UserDefaults.standard.set(visible, forKey: showKey)
        if visible {
            ensurePanel()
        } else {
            panel?.orderOut(nil)
            panel = nil
        }
        statusItem?.menu?.items.first(where: { $0.action == #selector(toggleDesktopWidget) })?.title =
            visible ? "隐藏桌面空间" : "显示桌面空间"
    }

    private func ensurePanel() {
        guard panel == nil else { panel?.orderFrontRegardless(); return }
        let root = WidgetView(
            model: model,
            onCleanAll: { [weak self] in self?.confirmCleanAll() },
            onOpenShared: { [weak self] in self?.openShared() },
            onRestart: { [weak self] in self?.restartPanel() },
            onQuit: { NSApp.terminate(nil) }
        )
        let size = restoreSize()
        let p = WidgetPanel(contentRect: NSRect(origin: .zero, size: size),
                            styleMask: [.borderless, .nonactivatingPanel, .resizable],
                            backing: .buffered, defer: false)
        p.isOpaque = false
        p.backgroundColor = .clear
        p.hasShadow = true
        p.minSize = minSize
        p.maxSize = maxSize
        p.level = NSWindow.Level(rawValue: Int(CGWindowLevelForKey(.desktopIconWindow)) + 1)
        p.collectionBehavior = [.canJoinAllSpaces, .stationary, .ignoresCycle]
        p.isMovableByWindowBackground = true
        p.ignoresMouseEvents = false
        p.hidesOnDeactivate = false
        p.isReleasedWhenClosed = false
        p.delegate = self
        let host = NSHostingView(rootView: root)
        host.frame = NSRect(origin: .zero, size: size)
        host.autoresizingMask = [.width, .height]
        p.contentView = host
        panel = p
        restorePosition()
        p.orderFrontRegardless()
    }

    private func startTimers() {
        model.refresh(forceGroups: true)
        let t = Timer(timeInterval: 5.0, repeats: true) { [weak self] _ in self?.model.refresh() }
        RunLoop.main.add(t, forMode: .common)
        timer = t
        model.refreshIO()
        let ioT = Timer(timeInterval: 2.0, repeats: true) { [weak self] _ in self?.model.refreshIO() }
        RunLoop.main.add(ioT, forMode: .common)
        ioTimer = ioT
        activity = ProcessInfo.processInfo.beginActivity(
            options: [.userInitiated, .automaticTerminationDisabled],
            reason: "wb-ram-io-refresh")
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

    func windowDidMove(_ notification: Notification) {
        guard let p = panel else { return }
        UserDefaults.standard.set(Double(p.frame.origin.x), forKey: posXKey)
        UserDefaults.standard.set(Double(p.frame.origin.y), forKey: posYKey)
    }

    func windowDidResize(_ notification: Notification) {
        guard let p = panel else { return }
        UserDefaults.standard.set(Double(p.frame.width), forKey: sizeWKey)
        UserDefaults.standard.set(Double(p.frame.height), forKey: sizeHKey)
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

    /// 假死/显示异常时一键重启：保存位置尺寸后退出；手动启动场景由 open -n 兜底。
    @objc func restartPanel() {
        let ud = UserDefaults.standard
        if let p = panel {
            ud.set(Double(p.frame.origin.x), forKey: posXKey)
            ud.set(Double(p.frame.origin.y), forKey: posYKey)
            ud.set(Double(p.frame.width), forKey: sizeWKey)
            ud.set(Double(p.frame.height), forKey: sizeHKey)
        }
        ud.synchronize()
        let appPath = Bundle.main.bundleURL.path.replacingOccurrences(of: "'", with: "'\\''")
        let script = "sleep 1.5; /usr/bin/pgrep -f 'RAMCacheManager.app/Contents/MacOS/RAMCacheManager' >/dev/null 2>&1 && exit 0; "
            + "/usr/bin/open -n '\(appPath)'"
        let proc = Process()
        proc.launchPath = "/bin/sh"
        proc.arguments = ["-c", script]
        try? proc.run()
        NSApp.terminate(nil)
    }

    @objc private func showWindow() {
        window?.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    @objc private func toggleDesktopWidget() {
        setDesktopWidgetVisible(!isDesktopWidgetVisible)
    }

    @objc private func quitApp() {
        NSApp.terminate(nil)
    }

    func applicationWillTerminate(_ notification: Notification) {
        timer?.invalidate()
        ioTimer?.invalidate()
        model.persistDisk()
        if let p = panel {
            UserDefaults.standard.set(Double(p.frame.width), forKey: sizeWKey)
            UserDefaults.standard.set(Double(p.frame.height), forKey: sizeHKey)
        }
    }
}
