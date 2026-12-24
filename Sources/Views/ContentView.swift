import SwiftUI

struct ContentView: View {
    @ObservedObject var model: MonitorModel
    @State private var showDesktopWidget: Bool
    var onCleanAll: () -> Void
    var onOpenShared: () -> Void
    var onRestart: () -> Void
    var onQuit: () -> Void

    init(model: MonitorModel, showDesktopWidget: Bool,
         onCleanAll: @escaping () -> Void, onOpenShared: @escaping () -> Void,
         onRestart: @escaping () -> Void, onQuit: @escaping () -> Void) {
        self.model = model
        self._showDesktopWidget = State(initialValue: showDesktopWidget)
        self.onCleanAll = onCleanAll
        self.onOpenShared = onOpenShared
        self.onRestart = onRestart
        self.onQuit = onQuit
    }

    var body: some View {
        TabView {
            WidgetView(
                model: model,
                onCleanAll: onCleanAll,
                onOpenShared: onOpenShared,
                onRestart: onRestart,
                onQuit: onQuit
            )
            .tabItem { Label("状态", systemImage: "gauge.with.dots.needle.67percent") }

            SettingsView(
                showDesktopWidget: $showDesktopWidget,
                onRestart: onRestart,
                onOpenShared: onOpenShared
            )
            .tabItem { Label("设置", systemImage: "gearshape") }
        }
        .frame(width: 480, height: 740)
        .onChange(of: showDesktopWidget) { visible in
            AppDelegate.shared?.setDesktopWidgetVisible(visible)
        }
    }
}

struct SettingsView: View {
    @Binding var showDesktopWidget: Bool
    var onRestart: () -> Void
    var onOpenShared: () -> Void

    private var daemonCount: Int {
        let dir = NSHomeDirectory() + "/Library/LaunchAgents"
        let names = ["local.wb.chrome-ram-disk", "local.wb.ram-apps", "local.wb.ram-hud",
                     "local.wb.ram-shutdown-guard", "local.wb.ram-write-trace",
                     "local.wb.ram-writeback", "local.wb.social-ram"]
        return names.filter { FileManager.default.fileExists(atPath: dir + "/" + $0 + ".plist") }.count
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text("设置")
                .font(.title2).fontWeight(.semibold)
            GroupBox("桌面空间控件") {
                VStack(alignment: .leading, spacing: 8) {
                    Toggle("显示桌面空间", isOn: $showDesktopWidget)
                    Text("开启后桌面显示可拖动、可缩放的实时空间面板；关闭即隐藏，不影响内存盘与守护运行。")
                        .font(.caption).foregroundColor(.secondary)
                }
                .padding(6)
            }
            GroupBox("面板与守护") {
                VStack(alignment: .leading, spacing: 8) {
                    Text("已安装守护：\(daemonCount) / 7 个（安装脚本：Scripts/安装.command）")
                        .font(.caption).foregroundColor(.secondary)
                    HStack {
                        Button("重启面板", action: onRestart)
                        Button("打开共享卷", action: onOpenShared)
                    }
                }
                .padding(6)
            }
            GroupBox("关于与署名") {
                VStack(alignment: .leading, spacing: 6) {
                    Text("RAMCacheManager · 个人二改独立版")
                        .font(.headline)
                    Text("基于 TalkCozy 的 RAMCacheManager（MIT License）二次开发：将内存盘能力从账户登录与浏览器拦截中独立，扩展微信/QQ 社交缓存、Chrome 缓存软链、物理盘内核读写指标、TTL 自动清理与可开关桌面空间控件。")
                        .font(.caption).foregroundColor(.secondary)
                    Text("上游：https://github.com/talkcozy/RAMCacheManager")
                        .font(.caption2).foregroundColor(.blue)
                    Text("原作者 Copyright (c) 2024 TalkCozy；个人二改 Copyright (c) 2026 zhq1。")
                        .font(.caption2).foregroundColor(.secondary)
                }
                .padding(6)
            }
            Spacer()
        }
        .padding(16)
    }
}
