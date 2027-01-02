import Cocoa
import SwiftUI

// MARK: - 主视图

struct ContentView: View {
    let model: MonitorModel
    @State private var showDesktopWidget: Bool
    @State private var tab: String = ContentView.initialTab()
    var onCleanAll: () -> Void
    var onOpenShared: () -> Void
    var onRestart: () -> Void
    var onRestartAll: () -> Void
    var onQuit: () -> Void

    init(model: MonitorModel, showDesktopWidget: Bool,
         onCleanAll: @escaping () -> Void, onOpenShared: @escaping () -> Void,
         onRestart: @escaping () -> Void, onRestartAll: @escaping () -> Void,
         onQuit: @escaping () -> Void) {
        self.model = model
        self._showDesktopWidget = State(initialValue: showDesktopWidget)
        self.onCleanAll = onCleanAll
        self.onOpenShared = onOpenShared
        self.onRestart = onRestart
        self.onRestartAll = onRestartAll
        self.onQuit = onQuit
    }

    private static func initialTab() -> String {
        switch ProcessInfo.processInfo.environment["WB_RAM_UI_TAB"] {
        case "cache": return "cache"
        case "settings": return "settings"
        default: return "status"
        }
    }

    var body: some View {
        TabView(selection: $tab) {
            WidgetView(
                model: model,
                metricsState: model.metricsState,
                cache: model.cache,
                onCleanAll: onCleanAll,
                onOpenShared: onOpenShared,
                onRestart: onRestart,
                onRestartAll: onRestartAll,
                onQuit: onQuit
            )
            .tabItem { Label("状态", systemImage: "gauge.with.dots.needle.67percent") }
            .tag("status")

            CacheLinksView(model: model, cache: model.cache)
                .tabItem { Label("缓存", systemImage: "folder.badge.gearshape") }
                .tag("cache")

            SettingsView(
                model: model,
                settingsState: model.settingsState,
                cache: model.cache,
                showDesktopWidget: $showDesktopWidget,
                onRestart: onRestart,
                onRestartAll: onRestartAll,
                onOpenShared: onOpenShared
            )
            .tabItem { Label("设置", systemImage: "gearshape") }
            .tag("settings")
        }
        .frame(width: 820, height: 900)
        .background(AppBackdrop(cornerRadius: 0))
        .preferredColorScheme(.dark)
        .onChange(of: showDesktopWidget) { visible in
            AppDelegate.shared?.setDesktopWidgetVisible(visible)
        }
        .onReceive(NotificationCenter.default.publisher(for: .wbDesktopWidgetVisibilityChanged)) { note in
            if let visible = note.object as? Bool { showDesktopWidget = visible }
        }
    }
}

// MARK: - 统一卡片

private struct CacheCard<Content: View>: View {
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
        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 8) {
                Image(systemName: icon)
                    .font(.system(size: 12, weight: .bold)).foregroundColor(tint)
                Text(title)
                    .font(.system(size: 13, weight: .bold)).foregroundColor(cText)
                Spacer(minLength: 8)
                if !subtitle.isEmpty {
                    Text(subtitle)
                        .font(.system(size: 10.5, weight: .medium, design: .monospaced))
                        .foregroundColor(cSub)
                }
            }
            content
        }
        .padding(14)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(RoundedRectangle(cornerRadius: 12).fill(cCard))
        .overlay(RoundedRectangle(cornerRadius: 12).stroke(cCardStroke, lineWidth: 1))
    }
}

// MARK: - 高对比自绘开关（macOS 12 NSSwitch 无 onTintColor）

private final class AccentSwitch: NSButton {
    /// 关闭态统一中灰：与深色卡片背景、开启态高饱和主题色都保持明显亮度差
    static let offColor = NSColor(srgbRed: 0.40, green: 0.45, blue: 0.52, alpha: 1)
    var onColor: NSColor = NSColor(srgbRed: 0.12, green: 0.90, blue: 0.62, alpha: 1)
    var offColor: NSColor = AccentSwitch.offColor
    var isOn: Bool {
        get { state == .on }
        set { state = newValue ? .on : .off; needsDisplay = true }
    }

    override init(frame frameRect: NSRect) {
        super.init(frame: frameRect)
        bezelStyle = .regularSquare
        isBordered = false
        title = ""
        wantsLayer = false
    }
    required init?(coder: NSCoder) { super.init(coder: coder) }

    override func draw(_ dirtyRect: NSRect) {
        let r = bounds.insetBy(dx: 1.5, dy: 3.5)
        let track = NSBezierPath(roundedRect: r, xRadius: r.height / 2, yRadius: r.height / 2)
        (isOn ? onColor : offColor).withAlphaComponent(isEnabled ? 1.0 : 0.40).setFill()
        track.fill()
        // 轨道描边：开启亮色描边、关闭亮灰描边，深色底上轮廓都清晰
        (isOn ? NSColor.white.withAlphaComponent(0.62) : NSColor.white.withAlphaComponent(0.42)).setStroke()
        track.lineWidth = 1
        track.stroke()
        let knob = r.height - 5
        let kx = isOn ? r.maxX - knob - 2.5 : r.minX + 2.5
        let kr = NSRect(x: kx, y: r.minY + 2.5, width: knob, height: knob)
        (isOn ? NSColor.white : NSColor.white.withAlphaComponent(0.84)).setFill()
        NSBezierPath(ovalIn: kr).fill()
        if !isOn {
            // 关闭态：滑块中心加一个深色小圆点，形成空心/停用语义，颜色不敏感也能分辨
            let dot = knob * 0.34
            let dr = NSRect(x: kr.midX - dot / 2, y: kr.midY - dot / 2, width: dot, height: dot)
            AccentSwitch.offColor.withAlphaComponent(0.95).setFill()
            NSBezierPath(ovalIn: dr).fill()
        }
    }
}

private struct AccentSwitchView: NSViewRepresentable {
    @Binding var isOn: Bool
    let color: NSColor

    func makeNSView(context: Context) -> AccentSwitch {
        let sw = AccentSwitch(frame: NSRect(x: 0, y: 0, width: 44, height: 24))
        sw.onColor = color
        sw.target = context.coordinator
        sw.action = #selector(Coordinator.changed(_:))
        return sw
    }
    func updateNSView(_ sw: AccentSwitch, context: Context) {
        sw.onColor = color
        sw.isOn = isOn
    }
    func makeCoordinator() -> Coordinator { Coordinator(binding: $isOn) }
    final class Coordinator {
        var binding: Binding<Bool>
        init(binding: Binding<Bool>) { self.binding = binding }
        @objc func changed(_ sender: AccentSwitch) { binding.wrappedValue = sender.isOn }
    }
}

private struct AccentToggle: View {
    let label: String
    @Binding var isOn: Bool
    let color: NSColor
    var disabled: Bool = false

    var body: some View {
        HStack(spacing: 10) {
            Text(label).font(.system(size: 12.5, weight: .medium)).foregroundColor(cText)
            Spacer(minLength: 12)
            Text(isOn ? "开" : "关")
                .font(.system(size: 10, weight: .bold))
                .foregroundColor(isOn ? Color(nsColor: color) : cSub)
                .frame(width: 12, alignment: .trailing)
                .allowsHitTesting(false)
            AccentSwitchView(isOn: $isOn, color: color)
                .frame(width: 44, height: 24)
                .disabled(disabled)
        }
        .frame(minHeight: 26)
    }
}

// MARK: - 设置页 · 外观

/// 参考 CleanUp 的外观设置：液态玻璃/多彩、全局颜色色板、自定义颜色（取色器 + hex + 吸管）、全局不透明度、恢复默认颜色。
/// 同时作用于设置所在主窗口与桌面空间卡片（共享 AppAppearance.shared）。
struct AppearanceSettingsCard: View {
    @ObservedObject var appearance = AppAppearance.shared
    @State private var hexDraft: String = AppAppearance.shared.accentHex
    @State private var colorSampler: NSColorSampler?

    private func swatchColor(_ hex: String) -> Color {
        guard let c = AppAppearance.rgb(hex) else { return Color.white }
        return Color(red: c.r, green: c.g, blue: c.b)
    }

    private func applyHexDraft() {
        if !appearance.setAccentHex(hexDraft) {
            hexDraft = appearance.accentHex
        } else {
            hexDraft = appearance.accentHex
        }
    }

    private var opacityBinding: Binding<Double> {
        Binding(get: { appearance.opacity },
                set: { appearance.setOpacityLive($0) })
    }

    private var accentBinding: Binding<Color> {
        Binding(get: { appearance.accentColor },
                set: { appearance.setAccentColor($0) })
    }

    var body: some View {
        CacheCard(title: "外观", subtitle: "液态玻璃 / 多彩", icon: "paintpalette.fill", tint: appearance.accentColor) {
            HStack(spacing: 8) {
                ForEach(AppAppearanceStyle.allCases) { style in
                    let active = appearance.style == style
                    Button {
                        appearance.setStyle(style)
                    } label: {
                        Text(style.title)
                            .font(.system(size: 12, weight: .semibold))
                            .foregroundColor(active ? Color.white : cText.opacity(0.9))
                            .padding(.horizontal, 16)
                            .padding(.vertical, 7)
                            .background(
                                Capsule().fill(active ? appearance.accentColor : Color.white.opacity(0.10))
                            )
                            .overlay(
                                Capsule().stroke(active ? Color.white.opacity(0.35) : cCardStroke, lineWidth: 1)
                            )
                    }
                    .buttonStyle(.plain)
                    .accessibilityIdentifier("appearanceStyle_" + style.rawValue)
                    .help(style.detail)
                }
                Spacer(minLength: 8)
            }
            Divider().background(cCardStroke)
            HStack(spacing: 9) {
                Text("全局颜色")
                    .font(.system(size: 12.5, weight: .medium))
                    .foregroundColor(cText)
                    .fixedSize()
                ForEach(AppAppearance.presets) { preset in
                    let selected = appearance.accentHex == preset.hex
                    Button {
                        appearance.setAccentHex(preset.hex)
                    } label: {
                        ZStack {
                            Circle().fill(swatchColor(preset.hex))
                            if selected {
                                Circle().stroke(Color.white.opacity(0.9), lineWidth: 2)
                                Image(systemName: "checkmark")
                                    .font(.system(size: 9, weight: .heavy))
                                    .foregroundColor(Color.white)
                            }
                        }
                        .frame(width: 21, height: 21)
                    }
                    .buttonStyle(.plain)
                    .accessibilityIdentifier("appearanceSwatch_" + preset.hex.replacingOccurrences(of: "#", with: ""))
                    .help("\(preset.name) \(preset.hex)（点击设为全局颜色）")
                }
                Spacer(minLength: 10)
                Text(String(format: "全局不透明度 %d%%", Int((appearance.opacity * 100).rounded())))
                    .font(.system(size: 11.5, weight: .medium))
                    .foregroundColor(cText)
                    .fixedSize()
                    .frame(minWidth: 118, alignment: .trailing)
                Slider(value: opacityBinding, in: AppAppearance.minOpacity...AppAppearance.maxOpacity,
                       step: 0.05, onEditingChanged: { editing in
                           if !editing { appearance.commitOpacity() }
                       })
                    .frame(width: 140)
                    .tint(appearance.accentColor)
                    .accessibilityIdentifier("appearanceOpacity")
                    .help("全局不透明度 35%–100%：仅调整窗口/桌面卡片背景与卡片底色的透明程度，文字保持不透明；拖动时只在内存中预览，松手后保存")
            }
            HStack(spacing: 9) {
                Text("自定义颜色")
                    .font(.system(size: 12.5, weight: .medium))
                    .foregroundColor(cText)
                    .fixedSize()
                ColorPicker("", selection: accentBinding, supportsOpacity: false)
                    .labelsHidden()
                    .frame(width: 46)
                    .accessibilityIdentifier("appearanceCustomColor")
                    .help("打开系统取色器选择任意自定义颜色")
                TextField("#59ADC4", text: $hexDraft)
                    .textFieldStyle(.roundedBorder)
                    .font(.system(size: 12, design: .monospaced))
                    .frame(width: 96)
                    .onSubmit { applyHexDraft() }
                    .accessibilityIdentifier("appearanceHexField")
                    .help("输入 #RRGGBB 十六进制颜色后回车应用；非法输入回车会恢复为当前颜色")
                Button {
                    let sampler = NSColorSampler()
                    colorSampler = sampler
                    sampler.show { picked in
                        DispatchQueue.main.async {
                            colorSampler = nil
                            guard let picked = picked else { return }
                            appearance.setAccentColor(Color(nsColor: picked))
                        }
                    }
                } label: {
                    Image(systemName: "eyedropper")
                }
                .buttonStyle(.bordered)
                .accessibilityIdentifier("appearanceEyedropper")
                .help("从屏幕任意位置吸取颜色作为全局颜色")
                Button("恢复默认颜色") {
                    appearance.resetAccent()
                }
                .buttonStyle(.bordered)
                .accessibilityIdentifier("appearanceReset")
                .help("恢复默认主题色 \(AppAppearance.defaultHex)（不改变模式与全局不透明度）")
                Spacer(minLength: 0)
            }
            Text("外观即时生效并保存到本机偏好设置：主窗口与桌面空间卡片共用当前模式、全局颜色与不透明度。「多彩」为当前主题色渐变背景；「液态玻璃」为系统毛玻璃材质叠加主题色调，可透出桌面模糊。全局不透明度只作用于背景与卡片底色，不降低文字可读性；「恢复默认颜色」只还原颜色为 \(AppAppearance.defaultHex)。")
                .font(.caption2).foregroundColor(cSub)
                .fixedSize(horizontal: false, vertical: true)
        }
        .onReceive(appearance.$accentHex) { hex in
            if hexDraft != hex { hexDraft = hex }
        }
    }
}

// MARK: - 设置页 · 显存加速（预研）

/// 阶段 0/1：Metal 能力探测 + 独立开关 + 显存优先 + 有界热缓存（仅本程序小型可再生热数据）。
struct VramSettingsCard: View {
    let model: MonitorModel
    @ObservedObject var cache: CacheState
    @ObservedObject var vram = VramAccelerator.shared
    @ObservedObject private var logTier = VramLogTier.shared

    var body: some View {
        CacheCard(title: "显存加速（预研）", subtitle: vram.available ? "Metal · 独立开关" : "不可用",
                  icon: "cpu", tint: cVram) {
            AccentToggle(label: "启用显存加速", isOn: Binding(
                get: { vram.enabled },
                set: { on in _ = vram.setEnabled(on) }
            ), color: cVramNS,
               disabled: !vram.available)
            .accessibilityIdentifier("vramEnable")
            .help("独立开关：默认开启（Metal 不可用时自动跳过且不清除偏好）；仅用 Metal 缓冲保存本程序可再生热索引（链接清单/项目分区/读写仪表/智能目录），并支持 helper 短暂不可用时的显存读回兜底；关闭即释放；不承载日志/图片/浏览器缓存目录")
            AccentToggle(label: "显存优先", isOn: Binding(
                get: { vram.prefer },
                set: { on in _ = vram.setPrefer(on) }
            ), color: cVramNS,
               disabled: !vram.enabled || !vram.available)
            .accessibilityIdentifier("vramPrefer")
            .help("需先启用显存加速：把按需上限从 4 MiB 提升到工作集 25%（最高 512 MiB），允许更大单条热数据；切换会清空旧显存缓存")
            Group {
                Text(vram.deviceSummary)
                    .font(.caption2).foregroundColor(cText)
                    .fixedSize(horizontal: false, vertical: true)
                Text(vram.cacheSummary)
                    .font(.system(size: 10.5, design: .monospaced)).foregroundColor(cSub)
                    .fixedSize(horizontal: false, vertical: true)
                Text("状态：\(vram.statusText)")
                    .font(.caption2).foregroundColor(vram.available ? cSub : cAmber)
                    .fixedSize(horizontal: false, vertical: true)
                Text(vram.ioSummary)
                    .font(.system(size: 10.5, design: .monospaced)).foregroundColor(cText)
                    .fixedSize(horizontal: false, vertical: true)
                Text(vram.diskSummary)
                    .font(.system(size: 10.5, design: .monospaced)).foregroundColor(cSub)
                    .fixedSize(horizontal: false, vertical: true)
                Text(vram.ramDiskSummary)
                    .font(.caption2).foregroundColor(cSub)
                    .fixedSize(horizontal: false, vertical: true)
                if vram.mirrorWrites > 0 {
                    Text(vram.mirrorSummary)
                        .font(.caption2).foregroundColor(cSub)
                        .fixedSize(horizontal: false, vertical: true)
                }
                Text(vram.totalsSummary)
                    .font(.system(size: 10, design: .monospaced)).foregroundColor(cSub)
                    .fixedSize(horizontal: false, vertical: true)
                    .help("按当天统计的显存仪表：同一天重启后保留，跨天自动归零；清空缓存/关闭显存不会清零；清空按钮只清当前缓存内容")
            }
            HStack(spacing: 10) {
                Button("写入/读回自检") { _ = vram.runSelfTest() }
                    .buttonStyle(.bordered).tint(cVram)
                    .disabled(!vram.enabled)
                    .accessibilityIdentifier("vramSelfTest")
                    .help("用 Metal 命令队列执行一次 256 KiB 缓冲拷贝并在显存热缓存写入/读回校验，结果写入下方消息")
                Button("清空显存缓存") { vram.clearCache() }
                    .buttonStyle(.bordered).tint(cBlue)
                    .disabled(!vram.enabled || vram.usedBytes == 0)
                    .accessibilityIdentifier("vramClear")
                Button("重置今日仪表") { vram.resetTotals() }
                    .buttonStyle(.bordered).tint(cAmber)
                    .disabled(vram.totalWrites == 0 && vram.totalReads == 0 && vram.totalMirrorWrites == 0)
                    .accessibilityIdentifier("vramResetTotals")
                    .help("清零当天累计读数（只影响今日仪表显示，不清空显存热缓存，不影响真实磁盘）")
            }
            let _ = logTier.revision
            Text(logTier.summary)
                .font(.system(size: 10, design: .monospaced)).foregroundColor(cSub)
                .fixedSize(horizontal: false, vertical: true)
                .accessibilityIdentifier("vramLogSummary")
                .help("仅归档本程序管理的、30 分钟以上未改动的 .log/.old.log；LZFSE 压缩后迁入独显显存并从内存盘删除原文件，释放系统内存；上限 32 MiB，会话/凭据/数据库/活跃日志永不归档；本次开机内可一键回读，重启随显存缓存自动丢弃")
            HStack(spacing: 10) {
                Button(cache.vramLogBusy ? "处理中…" : "归档冷日志到显存") {
                    cache.vramLogBusy = true
                    cache.vramLogMessage = "正在压缩并归档低重要性冷日志到显存…"
                    DispatchQueue.global(qos: .utility).async {
                        var n = 0
                        var freed = 0
                        let cap = VramLogTier.shared.adaptiveCapBytes()
                        for r in model.vramLogRoots() {
                            let res = VramLogTier.shared.archiveColdLogs(in: r, capBytes: cap)
                            n += (res["archived"] as? Int) ?? 0
                            freed += (res["freed_bytes"] as? Int) ?? 0
                        }
                        DispatchQueue.main.async {
                            cache.vramLogBusy = false
                            cache.vramLogMessage = "已归档 \(n) 个冷日志，释放系统内存 \(fmtMiB(Double(freed) / 1048576.0))"
                        }
                    }
                }
                .buttonStyle(.bordered).tint(cVram)
                .disabled(!vram.enabled || cache.vramLogBusy)
                .accessibilityIdentifier("vramLogArchive")
                Button("从显存恢复日志") { model.restoreVramLogs() }
                    .buttonStyle(.bordered).tint(cBlue)
                    .disabled(!vram.enabled || cache.vramLogBusy)
                    .accessibilityIdentifier("vramLogRestore")
            }
            if cache.vramLogBusy {
                HStack(spacing: 6) {
                    ProgressView().controlSize(.small)
                    Text(cache.vramLogMessage).font(.caption2).foregroundColor(cVram)
                }
                .accessibilityIdentifier("vramLogProgress")
            } else if !cache.vramLogMessage.isEmpty {
                Text(cache.vramLogMessage)
                    .font(.caption2).foregroundColor(cSub)
                    .fixedSize(horizontal: false, vertical: true)
                    .accessibilityIdentifier("vramLogMessage")
            }
            if !vram.lastMessage.isEmpty {
                Text(vram.lastMessage)
                    .font(.caption2)
                    .foregroundColor(vram.verifyFailures > 0 ? cRed : cSub)
                    .fixedSize(horizontal: false, vertical: true)
            }
            Text("显存加速与显存优先默认开启（Metal 不可用时自动跳过、保留偏好不误清）。显存独立于内存盘与真实磁盘：用 Metal 缓冲保存本程序可再生热索引（链接清单、项目分区、读写仪表、智能目录），并在 helper 短暂失效时从显存读回；不映射任何目录、不保存文档/登录态/数据库，不占用内存盘容量也不作为回写后端。上限受显存工作集 25%（最高 512 MiB）约束，关闭即释放；「显存优先」把按需上限从 4 MiB 提升到工作集上限并允许单条 4 MiB（切换会清空旧显存缓存）。热数据只在显存与系统内存间流转、不回写真实硬盘（真实硬盘读写恒为 0）。为何不把日志/图片/浏览器缓存直接塞进显存：CPU 读写显存需经总线，实测小文件 Metal 同步往返 0.5–1 ms（4 KiB 约 478 µs），显著慢于系统内存；无 GPU 直接消费方时把随机读写迁往显存反而拖慢程序并增加总内存拷贝。因此本程序把独显显存用于零磁盘写入的可再生热缓存与读回兜底，并提供「冷日志分层」：把本程序管理的、30 分钟以上未改动的低重要性 .log/.old.log 用 LZFSE 压缩迁入独显显存、从内存盘删除原文件以释放系统内存，上限 32 MiB，本次开机内可一键回读，重启自动丢弃；会话/凭据/数据库/活跃日志永不归档。系统统一日志（logd）及其它应用自行管理的日志不能由第三方进程直接重定向到显存（macOS 无用户态显存文件系统，且 Apple Silicon 统一内存迁往显存并不省内存），故不越权接管。")
                .font(.caption2).foregroundColor(cSub)
                .fixedSize(horizontal: false, vertical: true)
        }
    }
}

// MARK: - 状态页 · 显存加速数据仪表

/// 与内存盘「读写」面板同层级展示显存热缓存仪表：显存读/写、真实硬盘读/写（恒为 0）、与内存盘交互说明。
struct VramMetricsCard: View {
    @ObservedObject var vram = VramAccelerator.shared
    @State private var showNotes = false

    var body: some View {
        SectionCard(title: "显存加速（预研）",
                    subtitle: vram.enabled ? (vram.prefer ? "显存优先" : "按需少量")
                                           : (vram.available ? "未开启" : "不可用"),
                    icon: "cpu", tint: cVram) {
            VStack(alignment: .leading, spacing: 4) {
                ReadWriteRow(
                    label: "显存热缓存",
                    read: VramAccelerator.byteText(vram.totalBytesRead),
                    readSub: "读 \(vram.totalReads) 次",
                    readTint: cVram,
                    readHint: "当天从显存热缓存读取并校验的累计字节数（含写入/读回自检；同一天重启保留、跨天归零）；不是真实硬盘读取。",
                    write: VramAccelerator.byteText(vram.totalBytesWritten),
                    writeSub: "写 \(vram.totalWrites) 次",
                    writeTint: cVram,
                    writeHint: "写入显存热缓存的字节数（热数据镜像 + 写入/读回自检）；不是真实硬盘写入。")
                Rectangle().fill(Color.white.opacity(0.12)).frame(height: 1)
                ReadWriteRow(
                    label: "真实硬盘",
                    read: VramAccelerator.byteText(vram.realDiskReadBytes),
                    readSub: "读 \(vram.realDiskReadOps) 次",
                    readTint: cVram,
                    readHint: "显存热缓存回读真实硬盘的字节数：恒为 0。热数据来自系统内存中已有的镜像对象，不读取 SSD。",
                    write: VramAccelerator.byteText(vram.realDiskWriteBytes),
                    writeSub: "写 \(vram.realDiskWriteOps) 次",
                    writeTint: cVram,
                    writeHint: "显存热缓存写入真实硬盘的字节数：恒为 0。不落盘、不回写 SSD；关闭只释放显存，仅两个开关偏好写系统偏好。")
                CollapsibleBox(title: "展开口径与诊断明细",
                               icon: "info.circle.fill", tint: cVram,
                               expanded: $showNotes) {
                    VStack(alignment: .leading, spacing: 4) {
                        Text(vram.cacheSummary)
                            .font(.system(size: 10.5, design: .monospaced)).foregroundColor(cSub)
                            .fixedSize(horizontal: false, vertical: true)
                        Text(vram.mirrorSummary)
                            .font(.system(size: 11)).foregroundColor(cSub)
                            .fixedSize(horizontal: false, vertical: true)
                        Text(vram.totalsSummary)
                            .font(.system(size: 10.5, design: .monospaced)).foregroundColor(cSub)
                            .fixedSize(horizontal: false, vertical: true)
                        Text(vram.ramDiskSummary)
                            .font(.system(size: 11)).foregroundColor(cSub)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                }
                if !vram.enabled {
                    Text(vram.available ? "已手动关闭：不分配显存；默认开启，重新打开即可恢复热索引镜像。"
                                        : vram.statusReason)
                        .font(.system(size: 11)).foregroundColor(vram.available ? cSub : cAmber)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
        }
        .help("显存加速（预研）数据仪表：按当天统计（同一天重启保留、跨天归零）；显存热缓存读/写字节与次数；真实硬盘读/写恒为 0（热数据不落盘、不回写）；与内存盘相互独立：不占用内存盘容量、不承载浏览器缓存/日志/图片目录、不作为内存盘回写后端。显存仅缓存本程序小型可再生热索引；实测 Metal 同步往返约 0.5–1 ms，不用于日志/图片/浏览器缓存等随机读写。")
    }
}


// MARK: - 显存卷（VRAM NFS）设置卡

/// 显存卷独立开关 + 自动/手动容量：守护以 root 运行（安装时授权一次），之后开关直接生效不再弹密码。
struct VramVolumeSettingsCard: View {
    @ObservedObject var vol = VramVolumeModel.shared

    var body: some View {
        CacheCard(title: "显存卷（VRAM NFS · 易失缓存）", subtitle: vol.stateSummary,
                  icon: "externaldrive.connected.to.line.below.fill", tint: cVram) {
            AccentToggle(label: "启用显存卷", isOn: Binding(
                get: { vol.enabled },
                set: { vol.setEnabled($0) }
            ), color: cVramNS,
               disabled: !vol.installed || vol.installing)
            .accessibilityIdentifier("vramVolEnable")
            .help("打开开关即启动显存 NFS 卷并挂载到 /Volumes/RAMCacheVRAM；关闭即卸载并用 clReleaseMemObject 归还显存。开关不弹密码：安装时已授权一次 root 守护。")

            if !vol.installed {
                Text("尚未安装显存卷后台守护。点下方按钮授权一次管理员权限，之后 App 内开关与容量调节直接生效。")
                    .font(.caption2).foregroundColor(cAmber)
                    .fixedSize(horizontal: false, vertical: true)
                Button(vol.installing ? "正在安装…" : "安装显存卷守护（仅一次管理员授权）") { vol.installDaemon() }
                    .buttonStyle(.bordered).tint(cVram)
                    .disabled(vol.installing)
                    .accessibilityIdentifier("vramVolInstall")
                    .help("把 local.wb.ram-vramfs LaunchDaemon 安装到 /Library/LaunchDaemons 并启动；之后无需再输入密码")
            } else {
                Button(vol.installing ? "正在更新显存卷守护…" : "更新显存卷守护（升级/修复时使用，需一次授权）") { vol.installDaemon() }
                    .buttonStyle(.bordered).tint(cVram)
                    .disabled(vol.installing)
                    .accessibilityIdentifier("vramVolReinstall")
                    .help("仅更新守护程序本身时需要：会请求一次管理员授权并重启守护；日常开关、自动/手动容量调节不再输入密码。")
                if vol.installing {
                    Text("等待管理员授权并重启守护…")
                        .font(.caption2).foregroundColor(cSub)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }

            AccentToggle(label: "自动调节容量（推荐）", isOn: Binding(
                get: { vol.auto },
                set: { vol.setAuto($0) }
            ), color: cVramNS,
               disabled: !vol.installed)
            .accessibilityIdentifier("vramVolAuto")
            .help("默认开启：后台按显存卷实际占用峰值学习 p90，持续高占用自动扩大配额、低占用 30 秒后自动缩回，文件系统热更新不卸载；关掉后使用手动档位。")

            if !vol.enabled {
                Text(vol.installed
                     ? "显存卷未开启：打开上方「启用显存卷」后由后台守护自动挂载（约 1–4 秒）；默认不影响内存盘与系统规则。"
                     : "显存卷默认关闭且未安装守护：未安装/未开启时全部按默认内存盘规则运行。")
                    .font(.caption).foregroundColor(cSub)
                    .fixedSize(horizontal: false, vertical: true)
                    .accessibilityIdentifier("vramVolOffHint")
            } else if vol.auto {
                Text("当前配额：\(vol.quotaMiB > 0 ? "\(vol.quotaMiB) MiB" : "启动后按占用自动学习")\(vol.hardLimitMiB > 0 ? "（设备上限 \(vol.hardLimitMiB) MiB）" : "")（按实际占用 ≥85% 扩容、<25% 持续 30 秒缩容；热更新不卸载）")
                    .font(.caption).foregroundColor(cText)
                    .fixedSize(horizontal: false, vertical: true)
                    .accessibilityIdentifier("vramVolAutoQuota")
            } else {
                Slider(value: Binding(
                    get: { Double(vol.manualMib) },
                    set: { vol.setManualMib(Int($0.rounded())) }
                ), in: 64...1024, step: 64)
                .tint(cVram)
                .accessibilityIdentifier("vramVolSlider")
                Text("手动容量：\(vol.manualMib) MiB\(vol.hardLimitMiB > 0 ? "（设备上限 \(vol.hardLimitMiB) MiB，超出自动截断）" : "")")
                    .font(.caption).foregroundColor(cText)
                    .accessibilityIdentifier("vramVolManualText")
            }

            Divider().background(cCardStroke)

            Group {
                Text("设备：\(vol.device.isEmpty ? "未探测到 GPU" : vol.device)\(vol.gpuGlobalMiB > 0 ? " · 显存 \(vol.gpuGlobalMiB) MiB" : "")")
                    .font(.caption2).foregroundColor(cText)
                    .fixedSize(horizontal: false, vertical: true)
                Text(vol.usageSummary)
                    .font(.system(size: 10.5, design: .monospaced)).foregroundColor(cSub)
                    .fixedSize(horizontal: false, vertical: true)
                    .accessibilityIdentifier("vramVolUsage")
                Text("今日读写量：↑ \(vol.todayHasStats ? VramAccelerator.byteText(Int(vol.todayReadBytes)) : VramAccelerator.byteText(Int(vol.readBytes))) · ↓ \(vol.todayHasStats ? VramAccelerator.byteText(Int(vol.todayWriteBytes)) : VramAccelerator.byteText(Int(vol.writeBytes)))（实时速率 读 \(VramVolumeModel.rate(vol.readBps)) · 写 \(VramVolumeModel.rate(vol.writeBps))；累计读 \(VramAccelerator.byteText(Int(vol.readBytes))) · 写 \(VramAccelerator.byteText(Int(vol.writeBytes)))）")
                    .font(.system(size: 10.5, design: .monospaced)).foregroundColor(cText)
                    .fixedSize(horizontal: false, vertical: true)
                    .accessibilityIdentifier("vramVolRates")
                Text("挂载：\(vol.mounted ? vol.mountPoint : "未挂载") · 文件 \(vol.fileCount) 个")
                    .font(.caption2).foregroundColor(cSub)
                    .fixedSize(horizontal: false, vertical: true)
                Text(vol.gpuSummary)
                    .font(.caption2).foregroundColor(cSub)
                    .fixedSize(horizontal: false, vertical: true)
                    .accessibilityIdentifier("vramVolGpu")
            }

            if vol.installing || vol.busy {
                HStack(spacing: 6) {
                    ProgressView().controlSize(.small)
                    Text(vol.message.isEmpty ? "正在处理…" : vol.message)
                        .font(.caption2).foregroundColor(cAmber)
                }
                .accessibilityIdentifier("vramVolProgress")
            } else if !vol.message.isEmpty {
                Text(vol.message)
                    .font(.caption2).foregroundColor(vol.lastError.isEmpty ? cGreen : cRed)
                    .fixedSize(horizontal: false, vertical: true)
                    .accessibilityIdentifier("vramVolMessage")
            }
            Text("显存卷把独显显存以用户态 NFSv3（仅 127.0.0.1）挂成透明目录，只适合可重建缓存/编译中间产物，不落 SSD；显存易失，关闭/重启/驱动重置后内容清空（系统与其它程序可立即回收显存）。删除文件或关闭开关立即归还显存；不替换系统 swap，不接管进程匿名内存。自动调节默认开启，按实际占用学习默认容量并动态扩缩。")
                .font(.caption2).foregroundColor(cSub)
                .fixedSize(horizontal: false, vertical: true)
        }
    }
}

// MARK: - 状态页 · 显存卷数据仪表

/// 显存卷占用与读写速率直观展示（与显存加速热缓存卡分开：这是真实的 NFS 显存卷）。
struct VramVolumeMetricsCard: View {
    @ObservedObject var vol = VramVolumeModel.shared
    @State private var showTierRows = false
    @State private var showClients = false

    /// 有效数据量（dataMiB，文件内容合计）与 1 MiB 块占用（allocatedMiB）分开显示；旧服务未上报 data_mib 时只显示块占用。
    private var usageDataText: String {
        vol.dataMiB > 0
            ? String(format: "有效数据 %.1f MiB · 块占用 %.1f MiB", vol.dataMiB, vol.allocatedMiB)
            : String(format: "块占用 %.1f MiB", vol.allocatedMiB)
    }
    /// 读写量首要（大字 value）；其后依次为实时速率、均速、累计与本次计数（detail ≤4 行）。
    private var vramVolumeReadWriteText: String {
        let r = vol.todayHasStats ? vol.todayReadBytes : vol.readBytes
        let w = vol.todayHasStats ? vol.todayWriteBytes : vol.writeBytes
        return "↑ \(VramAccelerator.byteText(Int(r))) · ↓ \(VramAccelerator.byteText(Int(w)))"
    }
    private var ratesDetail: String {
        let live = "实时 ↑ \(VramVolumeModel.rate(vol.readBps)) · ↓ \(VramVolumeModel.rate(vol.writeBps))"
        let avg = vol.todayHasStats
            ? "今日均速 ↑ \(VramVolumeModel.rate(vol.todayAvgReadBps)) · ↓ \(VramVolumeModel.rate(vol.todayAvgWriteBps))"
            : "今日累计 读取中…（服务未上报当日统计）"
        return "\(live)\n\(avg)\n累计读 \(VramAccelerator.byteText(Int(vol.readBytes))) · 写 \(VramAccelerator.byteText(Int(vol.writeBytes)))\n本次读 \(vol.reads) 次 · 写 \(vol.writes) 次"
    }

    private var ratio: Double {
        guard vol.enabled, vol.quotaMiB > 0 else { return 0 }
        return max(0, min(1, vol.usedMiB / Double(vol.quotaMiB)))
    }
    private var gpuTotal: Double { vol.gpuTotalMiB }
    private var gpuInRatio: Double { gpuTotal > 0 ? max(0, min(1, vol.gpuInUseMiB / gpuTotal)) : 0 }
    private var gpuReclaimRatio: Double { gpuTotal > 0 ? max(0, min(1, vol.gpuReclaimMiB / gpuTotal)) : 0 }
    private var tierDiscoverText: String { vol.tierDiscoverEnabled ? "\(vol.tierDiscoverFound) 项" : "关闭" }

    var body: some View {
        SectionCard(title: "显存卷（VRAM NFS）", subtitle: vol.stateSummary,
                    icon: "externaldrive.connected.to.line.below.fill", tint: cVram) {
            VStack(alignment: .leading, spacing: 6) {
                LazyVGrid(columns: [GridItem(.flexible(), spacing: 6),
                                    GridItem(.flexible(), spacing: 6)], spacing: 6) {
                    MetricTile(icon: "externaldrive.connected.to.line.below.fill",
                               title: "显存卷 · 已用 / 配额",
                               value: vol.enabled && vol.quotaMiB > 0
                                    ? String(format: "%.1f / %d MiB", vol.usedMiB, vol.quotaMiB)
                                    : (vol.enabled ? "启动中…" : "未开启"),
                               detail: vol.enabled
                                    ? String(format: "%@ · 文件 %d 个\n%@", usageDataText, vol.fileCount, vol.stateSummary)
                                    : "打开开关后自动挂载\n按默认内存盘规则运行",
                               tint: cVram, progress: ratio, id: "vramTileUsage")
                    MetricTile(icon: "arrow.up.arrow.down", title: "显存卷读写量（今日）",
                               value: vramVolumeReadWriteText,
                               detail: ratesDetail,
                               tint: cVram, id: "vramTileRates")
                    MetricTile(icon: "display", title: "GPU 显存 · 系统口径",
                               value: gpuTotal > 0
                                    ? String(format: "活跃 %.0f · 可回收 %.0f MiB", vol.gpuInUseMiB, vol.gpuReclaimMiB)
                                    : "读取中…",
                               detail: gpuTotal > 0
                                    ? String(format: "空闲 %.1f · 合计 %.0f MiB\n含全部进程（非显存卷占用）\n显存卷自身 %.1f MiB", vol.gpuFreeMiB, gpuTotal, vol.usedMiB)
                                    : "\(vol.device.isEmpty ? "未探测到 GPU" : vol.device)\n设备标记 \(vol.gpuGlobalMiB) MiB",
                               tint: cVram, warn: gpuInRatio > 0.85, id: "vramTileGpu")
                    MetricTile(icon: "sparkles.rectangle.stack.fill", title: "显存优先放置层",
                               value: vol.tierActive
                                    ? "显存 \(vol.tierVramCount) · 内存盘 \(vol.tierRamCount) · 物理 \(vol.tierDiskCount)"
                                    : "未生效",
                               detail: vol.tierActive
                                    ? String(format: "显存 %.1f / 上限 %.0f MiB · 满按 LRU 回退\n冷 %d · 热 %d · 实时 %d · 自动发现 %@", vol.tierVramMiB, vol.tierCapMiB, vol.tierLearnCold, vol.tierLearnHot, vol.tierLearnRealtime, tierDiscoverText)
                                    : "\(vol.tierReason.isEmpty ? "显存卷未开启" : vol.tierReason)；全部按默认内存盘规则",
                               tint: cVram, id: "vramTileTier")
                }

                // GPU 显存构成（系统口径）：活跃 / 可回收 / 空闲 三段条 + 图标胶囊
                Group {
                    HStack(spacing: 4) {
                        Image(systemName: "chart.bar.fill")
                            .font(.system(size: 11.5, weight: .bold)).foregroundColor(cVram)
                        Text("GPU 显存构成").font(.system(size: 11.5, weight: .semibold)).foregroundColor(cSub)
                        Spacer(minLength: 4)
                        Text(String(format: "活跃 %.0f + 可回收 %.0f + 空闲 %.0f = %.0f MiB", vol.gpuInUseMiB, vol.gpuReclaimMiB, vol.gpuFreeMiB, gpuTotal))
                            .font(.system(size: 10.5, design: .monospaced)).foregroundColor(cText)
                            .lineLimit(1).minimumScaleFactor(0.65)
                    }
                    GeometryReader { g in
                        HStack(spacing: 1) {
                            RoundedRectangle(cornerRadius: 2).fill(cVram)
                                .frame(width: max(1, g.size.width * CGFloat(gpuInRatio)))
                            RoundedRectangle(cornerRadius: 2).fill(cVram.opacity(0.55))
                                .frame(width: max(1, g.size.width * CGFloat(gpuReclaimRatio)))
                            RoundedRectangle(cornerRadius: 2).fill(cVram.opacity(0.25))
                        }
                        .clipShape(Capsule())
                    }
                    .frame(height: 7)
                    .accessibilityIdentifier("vramVolGpuBar")
                    HStack(spacing: 5) {
                        StatusChip(icon: "flame.fill", label: "活跃已用",
                                   value: String(format: "%.1f MiB", vol.gpuInUseMiB), tint: cVram, id: "vramChipGpuIn")
                        StatusChip(icon: "arrow.clockwise.circle.fill", label: "可回收",
                                   value: String(format: "%.1f MiB", vol.gpuReclaimMiB), tint: cVram, id: "vramChipGpuReclaim")
                        StatusChip(icon: "checkmark.circle.fill", label: "空闲",
                                   value: String(format: "%.1f MiB", vol.gpuFreeMiB), tint: cVram, id: "vramChipGpuFree")
                    }
                    Text("口径说明：系统 GPU 显存为全部进程合计（活跃 + 系统可回收纹理缓存 + 空闲），不是显存卷自身占用；显存卷自身占用见下方「显存卷占用」。")
                        .font(.system(size: 11)).foregroundColor(cSub)
                        .fixedSize(horizontal: false, vertical: true)
                        .accessibilityIdentifier("vramVolGpuScope")
                }

                // 显存优先放置层：预算 / 学习 / 自动发现状态胶囊
                if vol.tierActive {
                    LazyVGrid(columns: [GridItem(.flexible(), spacing: 5),
                                        GridItem(.flexible(), spacing: 5)], spacing: 5) {
                        StatusChip(icon: "memorychip.fill", label: "显存余量",
                                   value: vol.tierVramSummary, tint: cVram, id: "vramChipVramRoom")
                        StatusChip(icon: "externaldrive.fill", label: "内存盘预算",
                                   value: vol.tierRamBudgetSummary,
                                   tint: vol.tierRamPressure ? cAmber : cVram, id: "vramChipRamBudget")
                        StatusChip(icon: "brain.head.profile", label: "读写学习",
                                   value: vol.tierLearnSummary, tint: cVram, id: "vramChipLearn")
                        StatusChip(icon: "magnifyingglass.circle.fill", label: "自动发现",
                                   value: tierDiscoverText, tint: cVram, id: "vramChipDiscover")
                    }
                    // 显存卷数据来源：明确列出哪些源目录被放置层放进显存卷（路径 → 卷内 _tier/auto_* 软链）
                    let vramPlaced = vol.tierEntries.filter { $0.tier == "vram" }
                    VStack(alignment: .leading, spacing: 3) {
                        HStack(spacing: 4) {
                            Image(systemName: "arrow.down.doc.fill")
                                .font(.system(size: 11, weight: .bold)).foregroundColor(cVram)
                            Text("数据来源：显存优先放置层（自动发现/手动纳入的源目录 → 软链到卷内 _tier/auto_*，共 \(vramPlaced.count) 项目前在显存）")
                                .font(.system(size: 11, weight: .semibold)).foregroundColor(cSub)
                                .fixedSize(horizontal: false, vertical: true)
                        }
                        if vramPlaced.isEmpty {
                            Text("• 当前无目录放入显存卷；下方「放置明细」列出每项源路径与去留原因")
                                .font(.system(size: 10.5)).foregroundColor(cSub)
                                .fixedSize(horizontal: false, vertical: true)
                        } else {
                            ForEach(Array(vramPlaced.prefix(4))) { e in
                                Text("• \(e.path) → \(e.category) · \(String(format: "%.1f", e.bytesMiB)) MiB")
                                    .font(.system(size: 10.5, design: .monospaced)).foregroundColor(cText)
                                    .lineLimit(2).truncationMode(.middle)
                                    .fixedSize(horizontal: false, vertical: true)
                            }
                            if vramPlaced.count > 4 {
                                Text("• 其余 \(vramPlaced.count - 4) 项见下方放置明细（展开可查看全部源路径）")
                                    .font(.system(size: 10.5)).foregroundColor(cSub)
                            }
                        }
                    }
                    .accessibilityIdentifier("vramVolTierSource")
                    if !vol.tierEntries.isEmpty || !vol.tierSkipped.isEmpty {
                        let skippedNote = vol.tierSkipped.isEmpty ? "" : " · 未纳入 \(vol.tierSkipped.count) 项"
                        CollapsibleBox(title: "展开 \(vol.tierEntries.count) 项放置明细\(skippedNote)",
                                       icon: "list.bullet.rectangle.portrait.fill", tint: cVram,
                                       expanded: $showTierRows) {
                            VStack(alignment: .leading, spacing: 4) {
                                ForEach(Array(vol.tierEntries.prefix(6))) { e in
                                    TierEntryRow(icon: tierSymbol(e.tier), name: e.name,
                                                 tag: "\(e.category) · \(e.tier == "vram" ? "显存" : (e.tier == "ram" ? "内存盘" : "物理盘"))",
                                                 value: String(format: "%.1f MiB", e.bytesMiB),
                                                 reason: e.reason.isEmpty ? e.status : e.reason,
                                                 tint: tierTintColor(e.tier), id: "vramVolTierRow",
                                                 source: e.path)
                                }
                                ForEach(Array(vol.tierSkipped.prefix(4))) { s in
                                    TierEntryRow(icon: "exclamationmark.triangle.fill", name: s.name,
                                                 tag: "未纳入 · \(s.heat == "hot" ? "热写" : (s.realtime ? "实时" : "冷缓存"))",
                                                 value: String(format: "%.0f MiB", s.sizeMiB),
                                                 reason: s.reason, tint: cAmber, id: "vramVolSkipRow",
                                                 source: s.path)
                                }
                            }
                        }
                    }
                }

                HStack(spacing: 4) {
                    Text("显存卷占用").font(.system(size: 11.5, weight: .semibold)).foregroundColor(cSub)
                    Spacer(minLength: 4)
                    Text(vol.enabled && vol.quotaMiB > 0
                         ? String(format: "已用 %.1f / 配额 %d MiB · 块占用 %.1f MiB", vol.usedMiB, vol.quotaMiB, vol.allocatedMiB)
                         : "未开启")
                        .font(.system(size: 10.5, design: .monospaced)).foregroundColor(cText)
                        .lineLimit(1).minimumScaleFactor(0.7)
                }
                GeometryReader { g in
                    ZStack(alignment: .leading) {
                        Capsule().fill(Color.white.opacity(0.10))
                        Capsule().fill(ratio >= 0.85 ? cRed : (ratio >= 0.70 ? cAmber : cVram))
                            .frame(width: max(2, g.size.width * CGFloat(ratio)))
                    }
                }
                .frame(height: 6)
                .accessibilityIdentifier("vramVolUsageBar")
                Text(vol.gpuSummary)
                    .font(.system(size: 10.5, design: .monospaced)).foregroundColor(cSub)
                    .fixedSize(horizontal: false, vertical: true)
                    .accessibilityIdentifier("vramVolGpuMetric")
                if vol.enabled {
                    Text("本次挂载：读 \(vol.reads) 次 · 写 \(vol.writes) 次 · 文件 \(vol.fileCount) 个 · 已运行 \(vol.uptimeText)")
                        .font(.system(size: 10.5, design: .monospaced)).foregroundColor(cSub)
                        .fixedSize(horizontal: false, vertical: true)
                        .accessibilityIdentifier("vramVolCounters")
                }
                CollapsibleBox(title: "展开 GPU 调用进程（\(vol.gpuClients.count)）与卷内容（\(vol.vramDirs.count) 个目录）明细",
                               icon: "list.bullet.indent", tint: cVram,
                               expanded: $showClients) {
                    VStack(alignment: .leading, spacing: 4) {
                        HStack(spacing: 4) {
                            Image(systemName: "app.connected.to.app.below.fill")
                                .font(.system(size: 11.5, weight: .bold)).foregroundColor(cVram)
                            Text(vol.gpuClientSummary)
                                .font(.system(size: 11.5, weight: .semibold)).foregroundColor(cSub)
                                .fixedSize(horizontal: false, vertical: true)
                        }
                        .accessibilityIdentifier("vramVolGpuClientsTitle")
                        if !vol.gpuClients.isEmpty {
                            ForEach(Array(vol.gpuClients.prefix(6))) { c in
                                HStack(spacing: 6) {
                                    Image(systemName: "gearshape.2.fill")
                                        .font(.system(size: 11)).foregroundColor(cVram.opacity(0.9))
                                    Text(c.name).font(.system(size: 11.5, weight: .medium)).foregroundColor(cText).lineLimit(1)
                                    Text("pid \(c.pid)").font(.system(size: 10.5, design: .monospaced)).foregroundColor(cSub)
                                    Spacer(minLength: 4)
                                    Text("×\(c.clients) 客户端").font(.system(size: 11, design: .monospaced)).foregroundColor(cVram)
                                }
                                .accessibilityIdentifier("vramVolGpuClientRow")
                            }
                        }
                        HStack(spacing: 4) {
                            Image(systemName: "folder.fill")
                                .font(.system(size: 11.5, weight: .bold)).foregroundColor(cVram)
                            Text(vol.vramContentSummary)
                                .font(.system(size: 11.5, weight: .semibold)).foregroundColor(cSub)
                                .fixedSize(horizontal: false, vertical: true)
                        }
                        .accessibilityIdentifier("vramVolContentTitle")
                        if vol.mounted && !vol.vramDirs.isEmpty {
                            ForEach(Array(vol.vramDirs.prefix(5))) { d in
                                HStack(spacing: 6) {
                                    Image(systemName: "folder")
                                        .font(.system(size: 11)).foregroundColor(cSub)
                                    Text(d.name).font(.system(size: 11.5, design: .monospaced)).foregroundColor(cText).lineLimit(1)
                                    Spacer(minLength: 4)
                                    Text(String(format: "%.1f MiB · %d 文件", d.bytes / 1048576.0, d.files))
                                        .font(.system(size: 10.5, design: .monospaced)).foregroundColor(cSub)
                                }
                                .accessibilityIdentifier("vramVolContentRow")
                            }
                        }
                    }
                }
                if !vol.lastError.isEmpty {
                    Text(vol.lastError)
                        .font(.system(size: 11)).foregroundColor(cRed)
                        .fixedSize(horizontal: false, vertical: true)
                } else if !vol.enabled {
                    Text(vol.installed ? "显存卷未开启：在「设置 → 显存卷」打开开关即可挂载（无需密码）。"
                                       : "显存卷守护未安装：在「设置 → 显存卷」授权一次即可。")
                        .font(.system(size: 11)).foregroundColor(cSub)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
        }
        .help("显存卷（VRAM NFS）：显存卷占用=按 1 MiB 块实际分配在 GPU 的容量；已用/配额/已分配均实时刷新；读写为服务端统计的累计字节与每秒速率。GPU 显存来自 ioreg IOAccelerator 的顶层 PerformanceStatistics：活跃已用=inUseVidMemoryBytes（全部进程）、可回收=orphanedReusableVidMemoryBytes（系统可回收纹理缓存）、空闲=vramFreeBytes、合计=三者之和；这是整机口径，不是显存卷自身占用。显存优先放置层：按文件类型/读写学习/内存盘预算决定 显存→内存盘→物理盘，逐条给出原因与未纳入原因；满/超上限按 LRU 回退；内存盘压力或预算为 0 时保持物理盘，不挤占真实内存。GPU 调用进程来自 ioreg IOUserClientCreator（客户端数，非按进程显存字节）；卷内占用按顶层目录聚合。显存易失，仅用于可重建缓存；关闭即卸载并归还显存。")
    }
}

// MARK: - 设置页

struct SettingsView: View {
    let model: MonitorModel
    @ObservedObject var settingsState: SettingsState
    @ObservedObject var cache: CacheState
    @ObservedObject var supervisor = DaemonSupervisor.shared
    @ObservedObject private var appearance = AppAppearance.shared
    @Binding var showDesktopWidget: Bool
    @AppStorage("WBShowMissingDirs") private var showMissingDirs: Bool = false
    @AppStorage("WBShowInactiveApps") private var showInactiveApps: Bool = false
    @State private var sliderGiB: Double = 4.0
    @State private var tierDebounce: DispatchWorkItem?
    var onRestart: () -> Void
    var onRestartAll: () -> Void
    var onOpenShared: () -> Void

    private var smartRamSummaryText: String {
        let mounted = cache.smartFoldersRamMounted
        let total = cache.smartFoldersRamTotalMib
        let free = cache.smartFoldersRamFreeMib
        let floor = cache.smartFoldersRamFloorMib
        let cap = cache.smartFoldersRamCapMib
        var t = mounted ? "内存盘 \(fmtMiB(total))（可用 \(fmtMiB(free))）" : "内存盘未挂载"
        if floor > 0 { t += " · 已申请扩容下限 \(fmtMiB(floor))" }
        if cap > 0 { t += " · 勾选后自动扩容上限 \(fmtMiB(cap))" }
        return t
    }

    var body: some View {
        ScrollView(.vertical, showsIndicators: true) {
            VStack(alignment: .leading, spacing: 14) {
                HStack(spacing: 8) {
                    Image(systemName: "gearshape.2.fill")
                        .font(.system(size: 18, weight: .bold)).foregroundColor(cBlue)
                    Text("设置")
                        .font(.system(size: 20, weight: .bold)).foregroundColor(cText)
                    Spacer()
                }

                Group {
                    AppearanceSettingsCard()
                    VramSettingsCard(model: model, cache: cache)
                    VramVolumeSettingsCard()
                }

                CacheCard(title: "界面与显示", icon: "rectangle.on.rectangle.angled", tint: cBlue) {
                    AccentToggle(label: "显示桌面空间", isOn: $showDesktopWidget,
                                 color: NSColor(srgbRed: 0.20, green: 0.82, blue: 1.00, alpha: 1))
                    .accessibilityIdentifier("showDesktopWidget")
                    .help("常驻桌面空间（设置页/菜单 D 控制、点外不隐藏）与状态栏悬浮（左键图标显示、点外自动隐藏）相互独立。面板可拖动/缩放；主窗口恒为普通层：只有点按本软件主窗口才由系统激活带到前面；点按其它软件绝不把本软件顶到上层（其它软件窗口被激活/拖到前方时本软件保持回落，桌面控件回桌面层），不遮挡其它软件；点按桌面卡片临时置顶，空闲约 8 秒回落桌面层")
                    AccentToggle(label: "GPU 图像加速",
                                 isOn: Binding(get: { appearance.gpuAccel },
                                               set: { on in
                                                 appearance.setGPUAccel(on)
                                                 NotificationCenter.default.post(name: .wbGPUAccelChanged, object: nil)
                                               }),
                                 color: NSColor(srgbRed: 0.35, green: 0.75, blue: 1.00, alpha: 1))
                    .accessibilityIdentifier("gpuAccelToggle")
                    .help("默认开启：启用 CoreAnimation/Metal 层异步合成与高 DPI 栅格化提示，桌面卡片保留系统毛玻璃 GPU 合成与阴影；关闭后改用轻量合成并移除卡片阴影，适合显存/GPU 紧张时进一步降低资源占用。修改立即生效。")
                    Divider().background(cCardStroke)
                    AccentToggle(label: "显示未检测到目录", isOn: $showMissingDirs,
                                 color: NSColor(srgbRed: 0.73, green: 0.47, blue: 1.00, alpha: 1))
                    .accessibilityIdentifier("showMissingDirs")
                    .help("默认关闭：缓存中源目录不存在的项仅在界面隐藏，不删除配置、不改手动设置；目录恢复后自动重新展示")
                    AccentToggle(label: "显示未运行应用的缓存项", isOn: $showInactiveApps,
                                 color: NSColor(srgbRed: 0.72, green: 0.47, blue: 1.00, alpha: 1))
                    .accessibilityIdentifier("showInactiveApps")
                    .help("默认关闭：对应应用未启动且未纳入内存盘的缓存项仅在界面隐藏，配置与手动设置完整保留；应用启动后自动重新展示")
                    Text("桌面空间面板可拖动、可缩放；主窗口恒为普通层：只有点按本软件主窗口才由系统激活带到前面，点按其它软件绝不把本软件顶到上层，其它软件窗口被激活/拖到前方时本软件保持回落；点按桌面卡片临时置顶，空闲约 8 秒自动回落桌面层。「显示未检测到目录」「显示未运行应用的缓存项」只做显示过滤：隐藏时配置与手动设置完整保留，条件恢复后自动重新展示。")
                        .font(.caption).foregroundColor(cSub)
                        .fixedSize(horizontal: false, vertical: true)
                    Text("当前状态：桌面面板\(showDesktopWidget ? "显示" : "隐藏") · 未检测到目录\(showMissingDirs ? "显示" : "隐藏") · 未运行应用缓存\(showInactiveApps ? "显示" : "隐藏")")
                        .font(.caption2).foregroundColor(cText)
                        .fixedSize(horizontal: false, vertical: true)
                        .accessibilityIdentifier("displayFilterState")
                }

                CacheCard(title: "开机自启", icon: "power", tint: cGreen) {
                    AccentToggle(label: "登录时自动启动", isOn: Binding(
                        get: { settingsState.loginEnabled },
                        set: { enable in model.toggleLogin(enable) }
                    ), color: NSColor(srgbRed: 0.12, green: 0.90, blue: 0.62, alpha: 1),
                       disabled: settingsState.loginBusy)
                    if settingsState.loginBusy {
                        HStack(spacing: 6) {
                            ProgressView().controlSize(.small)
                            Text(settingsState.loginMessage.isEmpty ? "正在处理开机自启…" : settingsState.loginMessage)
                                .font(.caption2).foregroundColor(cAmber)
                        }
                        .accessibilityIdentifier("loginProgress")
                    }
                    Text(settingsState.loginEnabled
                         ? (settingsState.loginLoaded ? "LaunchAgent 已配置且已加载。" : "LaunchAgent 已配置；当前会话未加载，下次登录自动生效。")
                         : "LaunchAgent 未配置，登录时不会自动启动。")
                        .font(.caption).foregroundColor(cSub)
                    if !settingsState.loginMessage.isEmpty {
                        Text(settingsState.loginMessage)
                            .font(.caption2)
                            .foregroundColor(settingsState.loginMessage.contains("失败") ? cRed : cSub)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                }

                CacheCard(title: "RAM 磁盘容量", icon: "memorychip.fill", tint: cPurple) {
                    AccentToggle(label: "自动调节容量（推荐）", isOn: Binding(
                        get: { settingsState.manualTierMib == 0 },
                        set: { auto in
                            model.applyManualTier(auto ? 0 : Int((sliderGiB * 1024).rounded()))
                        }
                    ), color: NSColor(srgbRed: 0.72, green: 0.47, blue: 1.00, alpha: 1))
                    if settingsState.manualTierMib > 0 {
                        Slider(value: $sliderGiB, in: 1...16, step: 0.25)
                            .tint(cPurple)
                        Text(String(format: "手动档位：%.2f GiB（%d MiB）· 期望档位：%d MiB",
                                    sliderGiB, Int((sliderGiB * 1024).rounded()), settingsState.desiredTierMib))
                            .font(.caption).foregroundColor(cText)
                    } else {
                        Text(String(format: "当前期望档位：%d MiB（按占用与可用内存自动调节）", settingsState.desiredTierMib))
                            .font(.caption).foregroundColor(cText)
                    }
                    Text("手动档位 1–16 GiB 优先，受物理内存退避保护；切换需退出 Chrome，待机后生效。")
                        .font(.caption2).foregroundColor(cSub)
                        .fixedSize(horizontal: false, vertical: true)
                    if settingsState.tierBusy {
                        HStack(spacing: 6) {
                            ProgressView().controlSize(.small)
                            Text(settingsState.tierMessage.isEmpty ? "正在应用容量设置…" : settingsState.tierMessage)
                                .font(.caption2).foregroundColor(cAmber)
                        }
                        .accessibilityIdentifier("tierProgress")
                    } else if !settingsState.tierMessage.isEmpty {
                        Text(settingsState.tierMessage)
                            .font(.caption2)
                            .foregroundColor(settingsState.tierMessage.contains("失败") ? cRed : cGreen)
                            .fixedSize(horizontal: false, vertical: true)
                            .accessibilityIdentifier("tierMessage")
                    }
                }
                .onChange(of: sliderGiB) { v in
                    guard settingsState.manualTierMib > 0 else { return }
                    tierDebounce?.cancel()
                    let w = DispatchWorkItem { model.applyManualTier(Int((v * 1024).rounded())) }
                    tierDebounce = w
                    DispatchQueue.main.asyncAfter(deadline: .now() + 0.6, execute: w)
                }
                .onReceive(settingsState.$manualTierMib) { mib in
                    if mib > 0 { sliderGiB = Double(mib) / 1024.0 }
                }

                CacheCard(title: "循环定时清理", subtitle: "智能算法", icon: "clock.arrow.circlepath", tint: cAmber) {
                    HStack(spacing: 12) {
                        Text("清理周期").font(.system(size: 12.5, weight: .medium)).foregroundColor(cText)
                        Spacer()
                        Picker("", selection: Binding(
                            get: { cache.periodicCleanMinutes },
                            set: { model.setPeriodicClean($0) }
                        )) {
                            Text("关闭").tag(0)
                            Text("15 分钟").tag(15)
                            Text("30 分钟").tag(30)
                            Text("1 小时").tag(60)
                            Text("2 小时").tag(120)
                            Text("6 小时").tag(360)
                        }
                        .pickerStyle(.menu)
                        .frame(width: 140)
                    }
                    Text("与「智能清理」共用算法：当日写入最多的软件缓存目录优先，再按内存压力/年龄/上限决策；仅处理已开启智能清理且可删除的项目。")
                        .font(.caption2).foregroundColor(cSub)
                        .fixedSize(horizontal: false, vertical: true)
                    if cache.periodicCleanBusy {
                        HStack(spacing: 6) {
                            ProgressView().controlSize(.small)
                            Text(cache.periodicCleanMessage.isEmpty ? "正在保存清理周期…" : cache.periodicCleanMessage)
                                .font(.caption2).foregroundColor(cAmber)
                        }
                        .accessibilityIdentifier("periodicCleanProgress")
                    } else if !cache.periodicCleanMessage.isEmpty {
                        Text(cache.periodicCleanMessage)
                            .font(.caption2)
                            .foregroundColor(cache.periodicCleanMessage.contains("失败") ? cRed : cGreen)
                            .fixedSize(horizontal: false, vertical: true)
                            .accessibilityIdentifier("periodicCleanMessage")
                    }
                }

                CacheCard(title: "每日智能更新", subtitle: "真实写入分析",
                          icon: "brain", tint: cPurple) {
                    AccentToggle(label: "每日分析真实写入（生成推荐）",
                                 isOn: Binding(
                                    get: { cache.smartUpdateEnabled },
                                    set: { model.setSmartUpdate($0) }
                                 ),
                                 color: NSColor(srgbRed: 0.72, green: 0.47, blue: 1.00, alpha: 1),
                                 disabled: cache.smartUpdateBusy)
                    .help("每日固定午夜窗口执行；若夜间关机或错过，会在用户长时间未操作且系统低负载时补做一次，每天最多自动 1 次。手动点「立即分析」随时执行并显示进度、不占配额；只生成推荐不改写设置")
                    Text("自动统计：每日 00:00–01:00 固定执行；若夜间关机或错过，会在用户长时间未操作（≥600 秒）且系统低负载时补做一次，每天最多自动 1 次避免浪费。随时可点「立即分析」手动执行（显示进度与结果，不占配额）；只生成推荐，不改写手动设置。")
                        .font(.caption2).foregroundColor(cSub)
                        .fixedSize(horizontal: false, vertical: true)
                    Text(cache.smartUpdateSummary)
                        .font(.caption2).foregroundColor(cText)
                        .fixedSize(horizontal: false, vertical: true)
                    if cache.smartUpdateBusy {
                        HStack(spacing: 6) {
                            ProgressView().controlSize(.small)
                            Text("\(cache.smartUpdateBusyKind.isEmpty ? "处理中" : cache.smartUpdateBusyKind)进行中…请稍候")
                                .font(.caption2).foregroundColor(cAmber)
                        }
                        .accessibilityIdentifier("smartUpdateProgress")
                        .help("正在后台执行智能分析/应用推荐，完成后自动更新下方结果与推荐列表")
                    }
                    Text("口径：真实磁盘写入按目录 mtime 估算 + ioreg 块设备总量（与状态页同源）；不使用 rusage 进程逻辑写（其含内存盘/重复写，会虚高）。下方列出扫描到的可纳管文件夹：每一行显示「名称 + 真实目录 ~ 路径」，点击名称或路径进入目录核对内容，按内容简析自行勾选是否纳入内存盘；纳入后立即在「缓存」页新增对应项目并保存设置（应用运行中则退出后自动生效）。内存盘容量不足时不会回弹：勾选会保留为「待生效」，自动申请扩容并在扩容完成后自动纳入。")
                        .font(.caption2).foregroundColor(cSub)
                        .fixedSize(horizontal: false, vertical: true)
                    Text("智能缓写与 IO 自我保护：每个项目默认开启「智能缓写」，仅在物理盘读/写双低 IO、所属应用退出或关机时有序写回；其它程序大规模读写（读 ≥16 MiB/s 或写超阈值）期间本程序暂停回写并复用旧缓存，不叠加磁盘读取。电池安全：电量 ≤20%（临界 ≤10%），或短时间异常快速掉电（≥1%/分钟且掉幅 ≥3%，或速率达历史正常轨迹 3 倍以上）时，不等待低 IO 窗口，自动进入有序低 IO 紧急写回（单轮 1 个目标、冷却缩短至 45s、rsync 限速 4 MiB/s），优先保证数据在断电前落盘；AC 供电不触发。")
                        .font(.caption2).foregroundColor(cAmber)
                        .fixedSize(horizontal: false, vertical: true)
                    if !cache.smartFolders.isEmpty {
                        Text("内存盘容量：\(smartRamSummaryText)")
                            .font(.system(size: 10.5, weight: .medium)).foregroundColor(cSub)
                            .fixedSize(horizontal: false, vertical: true)
                        HStack(spacing: 8) {
                            Text("扫描到的文件夹（可勾选纳入内存盘）")
                                .font(.system(size: 11.5, weight: .semibold)).foregroundColor(cText)
                            Spacer()
                            Text(String(format: "共 %d 个 · 当日真实盘写入 %@",
                                        cache.smartFolders.count, fmtMiB(cache.smartFoldersTotalWriteMib)))
                                .font(.system(size: 10, design: .monospaced)).foregroundColor(cSub)
                        }
                        LazyVStack(alignment: .leading, spacing: 14) {
                            ForEach(cache.smartFolders) { f in
                                SmartFolderRow(folder: f,
                                               busy: cache.smartFolderBusy == f.id || cache.smartFolderBusy == "custom",
                                               onToggle: { on in model.setSmartFolder(f, on) },
                                               onRemoveCustom: { model.removeCustomFolder(f) },
                                               onPurposeIntel: { item in model.analyzeFolderPurpose(item.path, app: item.app) })
                            }
                        }
                    } else {
                        Text("尚未扫描到文件夹；点击「立即分析」或切换到此页自动扫描写入热点，也可点「添加自定义目录…」手动选择。")
                            .font(.caption2).foregroundColor(cSub)
                    }
                    if !cache.smartUpdateMessage.isEmpty {
                        Text(cache.smartUpdateMessage)
                            .font(.caption2)
                            .foregroundColor(cache.smartUpdateMessage.contains("失败") ? cRed : cGreen)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                    Group {
                        if cache.purposeBusy {
                            HStack(spacing: 6) {
                                ProgressView().controlSize(.small)
                                Text("用途智能解析中…").font(.caption2).foregroundColor(cPurple)
                            }
                            .accessibilityIdentifier("purposeIntelProgress")
                        }
                        if !cache.purposeMessage.isEmpty {
                            Text(cache.purposeMessage)
                                .font(.caption2)
                                .foregroundColor(cache.purposeMessage.contains("失败") ? cRed : cPurple)
                                .fixedSize(horizontal: false, vertical: true)
                                .accessibilityIdentifier("purposeIntelMessage")
                        }
                    }
                    HStack(spacing: 10) {
                        Button(cache.smartUpdateBusy ? "处理中…" : "立即分析") {
                            model.runSmartUpdate()
                        }
                        .buttonStyle(.bordered).tint(cPurple)
                        .disabled(cache.smartUpdateBusy)
                        .accessibilityIdentifier("smartUpdateRun")
                        .help("立即手动执行真实写入与热点目录分析（不受夜间窗口限制）；执行中显示进度并禁用重复点击")
                        Button("应用今日推荐…") { model.applySmartRecommendations() }
                            .buttonStyle(.bordered).tint(cGreen)
                            .disabled(cache.smartUpdateBusy)
                            .accessibilityIdentifier("smartUpdateApply")
                            .help("按最近一次分析结果批量应用推荐（仅改动未手动设置的项）；执行中显示进度")
                        Button("添加自定义目录…") { pickCustomFolders() }
                            .buttonStyle(.bordered).tint(cBlue)
                            .disabled(cache.smartUpdateBusy || !cache.smartFolderBusy.isEmpty)
                            .accessibilityIdentifier("customFolderAdd")
                            .help("选择一个或多个目录（仅用户主目录内、非敏感目录）加入上方候选列表；添加后其他按钮与开关同扫描项：安全评估、悬浮说明、打开目录、勾选后点「加入缓存」才会迁移到内存盘")
                        Button("重置手动覆盖") { model.clearSmartManual() }
                            .buttonStyle(.bordered).tint(cBlue)
                            .disabled(cache.smartUpdateBusy)
                            .accessibilityIdentifier("smartUpdateManualClear")
                            .help("清除所有手动覆盖记录，下次分析重新按真实写入决定；执行中禁用并显示状态消息")
                    }
                }

                CacheCard(title: "面板与守护", subtitle: "\(supervisor.runningIDs.count) / \(supervisor.totalCount) 运行中",
                          icon: "shield.checkered", tint: cGreen) {
                    Text("主程序统一托管守护；崩溃自动重启，仅手动「退出」才停止全部守护。")
                        .font(.caption).foregroundColor(cSub)
                    if !supervisor.lastMessage.isEmpty {
                        Text(supervisor.lastMessage).font(.caption2).foregroundColor(cAmber)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                    HStack(spacing: 10) {
                        Button("重启面板") {
                            settingsState.panelMessage = "正在保存桌面卡片位置尺寸并重启面板…"
                            onRestart()
                        }.buttonStyle(.bordered).tint(cGreen)
                            .accessibilityIdentifier("panelRestart")
                            .help("保存桌面卡片位置尺寸后退出，等旧进程完全退出再重新启动应用（用于显示异常/假死时恢复）")
                        Button("重启所有") {
                            settingsState.panelMessage = "正在重启显存盘与全部服务…"
                            onRestartAll()
                        }.buttonStyle(.bordered).tint(cRed)
                            .accessibilityIdentifier("restartAll")
                            .help("重启所有（含显存盘）：请求一次管理员授权重启显存卷守护（清空显存内易失缓存并短暂中断占用显存卷的程序），随后重启面板与全部托管守护")
                        Button("打开共享卷") {
                            settingsState.panelMessage = "正在打开共享内存卷…"
                            onOpenShared()
                        }.buttonStyle(.bordered).tint(cBlue)
                            .accessibilityIdentifier("panelOpenShared")
                            .help("在 Finder 打开共享内存卷挂载点；未挂载时弹窗提示先执行 ensure")
                        Button("隐藏桌面卷图标") { model.hideDesktopVolumes() }
                            .buttonStyle(.bordered).tint(cPurple)
                            .accessibilityIdentifier("panelHideVolumes")
                            .help("隐藏桌面上由内存盘生成的卷图标（不卸载卷、不影响数据）；执行中及完成后显示状态结果")
                    }
                    if !settingsState.panelMessage.isEmpty {
                        Text(settingsState.panelMessage)
                            .font(.caption2)
                            .foregroundColor(settingsState.panelMessage.contains("失败") ? cRed : cGreen)
                            .fixedSize(horizontal: false, vertical: true)
                            .accessibilityIdentifier("panelMessage")
                    }
                }

                Group {
                CacheCard(title: "调试", subtitle: "系统重启 / 关闭内存盘交割分析", icon: "ladybug.fill", tint: cAmber) {
                    Text("两个开关默认关闭，仅用于交割故障排查。打开后不会自动重启系统，只留下一个轻量采集进程（10 秒一次、超时 1 小时自动释放）：「调试-关闭内存盘」先回写并关闭共享内存盘、停止其余守护。等你自己重启电脑或重启/关闭程序后，采集自动停止并分析当天日志（链接/守护/容量/读写交割）；日志只保留当天，当天多次追加。")
                        .font(.caption2).foregroundColor(cSub)
                        .fixedSize(horizontal: false, vertical: true)
                    AccentToggle(
                        label: "调试-系统重启",
                        isOn: Binding<Bool>(get: { settingsState.debugRestart },
                                      set: { on in if on != settingsState.debugRestart { model.setDebugFlag("debug_restart", on: on) } }),
                        color: NSColor(srgbRed: 1.00, green: 0.58, blue: 0.20, alpha: 1),
                        disabled: settingsState.debugBusy)
                        .accessibilityIdentifier("debugSystemRestartToggle")
                        .help("默认关闭。打开后仅留轻量采集进程，不自动重启系统；你重启电脑或重启/关闭程序后自动停止并分析当天日志，日志只保留当天")
                    AccentToggle(
                        label: "调试-关闭内存盘",
                        isOn: Binding<Bool>(get: { settingsState.debugCloseRamRestart },
                                      set: { on in if on != settingsState.debugCloseRamRestart { model.setDebugFlag("debug_close_ram_restart", on: on) } }),
                        color: NSColor(srgbRed: 1.00, green: 0.42, blue: 0.42, alpha: 1),
                        disabled: settingsState.debugBusy)
                        .accessibilityIdentifier("debugCloseRamToggle")
                        .help("默认关闭。打开即回写并关闭共享内存盘、停止本程序其余守护，仅留采集进程；你重启电脑或重启程序后自动分析当天交割日志，日志只保留当天")
                    if settingsState.debugBusy {
                        HStack(spacing: 6) {
                            ProgressView().controlSize(.small)
                            Text("调试操作进行中…请稍候")
                                .font(.caption2).foregroundColor(cAmber)
                        }
                        .accessibilityIdentifier("debugProgress")
                    }
                    if !settingsState.debugMessage.isEmpty {
                        Text(settingsState.debugMessage)
                            .font(.caption2)
                            .foregroundColor(settingsState.debugMessage.contains("失败") ? cRed : cGreen)
                            .fixedSize(horizontal: false, vertical: true)
                            .accessibilityIdentifier("debugMessage")
                    }
                }

                CacheCard(title: "关于与署名", icon: "info.circle.fill", tint: cPink) {
                    Text("RAMCacheManager · 个人二改独立版")
                        .font(.system(size: 13, weight: .bold)).foregroundColor(cText)
                    Text(AppBuildInfo.summary)
                        .font(.system(size: 10.5, weight: .medium, design: .monospaced))
                        .foregroundColor(cBlue)
                        .accessibilityIdentifier("aboutBuildInfo")
                    Text("基于 TalkCozy 的 RAMCacheManager（MIT 开源许可证）二次开发：独立内存盘能力，扩展微信/QQ 社交缓存、Chrome 多空间软链、内核读写指标、TTL 自动清理与桌面空间控件。")
                        .font(.caption).foregroundColor(cSub)
                        .fixedSize(horizontal: false, vertical: true)
                    Text("上游：https://github.com/talkcozy/RAMCacheManager")
                        .font(.caption2).foregroundColor(cBlue)
                    Text("原作者 版权所有 © 2024 TalkCozy；个人二改 版权所有 © 2026 zhq1。")
                        .font(.caption2).foregroundColor(cSub)
                }
                }
                Spacer(minLength: 6)
            }
            .padding(18)
        }
        .onAppear { if cache.smartFolders.isEmpty { model.loadSmartFolders() } }
    }

    /// 选择自定义目录（可多选）：仅加入候选列表；勾选并点「加入缓存」后才迁移到内存盘。
    private func pickCustomFolders() {
        let panel = NSOpenPanel()
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.allowsMultipleSelection = true
        panel.canCreateDirectories = false
        panel.prompt = "添加目录"
        panel.message = "选择要加入内存盘候选列表的文件夹（仅用户主目录内、非敏感目录）；添加后需勾选再点「加入缓存」才会真正纳入，操作与扫描项一致。"
        panel.directoryURL = FileManager.default.homeDirectoryForCurrentUser
        if panel.runModal() == .OK {
            let paths = panel.urls.map { $0.path }
            if !paths.isEmpty { model.addCustomFolders(paths) }
        }
    }
}

struct SmartFolderRow: View {
    let folder: SmartFolderItem
    let busy: Bool
    let onToggle: (Bool) -> Void
    var onRemoveCustom: (() -> Void)? = nil
    var onPurposeIntel: ((SmartFolderItem) -> Void)? = nil
    @State private var picked: Bool = false

    /// 勾选态：已在内存盘；或待生效按用户期望值；已保存启用。容量不足时仍保持勾选（待生效），不回弹
    private var checked: Bool {
        folder.linked || (folder.pending ? folder.pendingWant : folder.enabled)
    }
    private var isManaged: Bool {
        folder.managed || folder.linked || folder.pending || folder.enabled
    }
    private var blocked: Bool { folder.safetyLevel == "block" }

    private var badgeText: String {
        if folder.linked { return "内存盘" }
        if folder.pending {
            return folder.pendingWant ? (folder.capacityShort ? "待生效·扩容中" : "待生效") : "待生效·退出后断开"
        }
        if folder.enabled { return "已保存" }
        return "物理盘"
    }

    private var badgeColor: Color {
        if folder.linked { return cGreen }
        if folder.pending || folder.enabled { return cAmber }
        return cSub
    }

    private var checkState: Bool { isManaged ? checked : picked }

    var body: some View {
        HStack(alignment: .top, spacing: 8) {
            Button(action: {
                if isManaged { onToggle(!checked) } else { picked.toggle() }
            }) {
                Image(systemName: checkState ? "checkmark.square.fill" : "square")
                    .font(.system(size: 15, weight: .semibold))
                    .foregroundColor(checkState ? (blocked ? cRed : cGreen) : cSub)
            }
            .buttonStyle(.plain)
            .disabled(busy)
            .accessibilityIdentifier("folderToggle_" + folder.id)
            .help(isManaged
                  ? "已纳入内存盘，点击或点右侧按钮移出并还原到物理盘"
                  : (blocked
                     ? "安全校验未通过，禁止加入内存盘：\(folder.safetyReason)"
                     : (folder.capacityShort
                        ? "先勾选选中，再点「加入缓存」：将自动申请扩容并在扩容完成后纳入内存盘"
                        : "先勾选选中，再点「加入缓存」才会加入缓存列表")))
            VStack(alignment: .leading, spacing: 2) {
                HStack(spacing: 6) {
                    Button(folder.title) { openDir(folder.path) }
                        .buttonStyle(.plain)
                        .foregroundColor(cBlue)
                        .font(.system(size: 12, weight: .semibold))
                        .help("点击进入目录核对内容：\(folder.path)\n\(folder.tooltip)")
                    Text(badgeText)
                        .font(.system(size: 9.5, weight: .bold))
                        .foregroundColor(badgeColor)
                        .padding(.horizontal, 5).padding(.vertical, 1)
                        .background(RoundedRectangle(cornerRadius: 4).fill(badgeColor.opacity(0.16)))
                    if folder.recommended {
                        Text("推荐").font(.system(size: 9.5, weight: .bold)).foregroundColor(cPurple)
                    }
                    if folder.custom {
                        Text("自定义")
                            .font(.system(size: 9.5, weight: .bold)).foregroundColor(cBlue)
                            .padding(.horizontal, 5).padding(.vertical, 1)
                            .background(RoundedRectangle(cornerRadius: 4).fill(cBlue.opacity(0.14)))
                            .help("用户自定义添加的目录：与扫描项同样执行安全评估、悬浮说明、打开目录、勾选后「加入缓存」/「移出缓存」")
                    }
                    if folder.safetyLevel == "warn" {
                        Text("安全提示").font(.system(size: 9.5, weight: .bold)).foregroundColor(cAmber)
                    }
                    if blocked {
                        Text("禁止加入").font(.system(size: 9.5, weight: .bold)).foregroundColor(cRed)
                    }
                    Spacer(minLength: 4)
                    Text("占用 \(fmtMiB(folder.sizeMib)) · 当日写 \(fmtMiB(folder.diskWriteMib))")
                        .font(.system(size: 10, design: .monospaced)).foregroundColor(cSub)
                }
                // 明确真实目录：路径独立成行且可点击进入
                Button(action: { openDir(folder.path) }) {
                    HStack(spacing: 3) {
                        Image(systemName: "folder").font(.system(size: 9.5))
                        Text(folder.pathDisplay).font(.system(size: 10, design: .monospaced))
                        Image(systemName: "arrow.up.forward.square").font(.system(size: 9))
                    }
                    .foregroundColor(cBlue.opacity(0.92))
                }
                .buttonStyle(.plain)
                .help("点击进入目录：\(folder.path)\n\(folder.tooltip)")
                if !folder.purposeKind.isEmpty {
                    Text("用途细分：\(folder.purposeLabel)（\(folder.purposeKind)）")
                        .font(.system(size: 10)).foregroundColor(cText)
                        .fixedSize(horizontal: false, vertical: true)
                        .accessibilityIdentifier("folderPurpose_" + folder.id)
                }
                Text(folder.analysis)
                    .font(.system(size: 10.5)).foregroundColor(cSub)
                    .fixedSize(horizontal: false, vertical: true)
                if !folder.subdivSummary.isEmpty {
                    Text("子目录细分建议：\(folder.subdivSummary)")
                        .font(.system(size: 10)).foregroundColor(cText)
                        .fixedSize(horizontal: false, vertical: true)
                        .accessibilityIdentifier("folderSubdiv_" + folder.id)
                        .help("该目录混合多种用途；建议仅把日志/缓存类子目录加入内存盘，会话/数据库/运行时保留物理盘或写回模式")
                }
                if !folder.suggestReason.isEmpty {
                    Text(folder.suggestReason)
                        .font(.system(size: 10)).foregroundColor(folder.recommended ? cPurple : cSub)
                        .fixedSize(horizontal: false, vertical: true)
                }
                if folder.safetyLevel != "ok" {
                    Text("安全评估：\(folder.safetyReason)")
                        .font(.system(size: 10)).foregroundColor(blocked ? cRed : cAmber)
                        .fixedSize(horizontal: false, vertical: true)
                }
                if folder.capacityShort && !checked && !blocked {
                    Text("提示：内存盘当前可用不足（该目录 \(fmtMiB(folder.sizeMib))），点「加入缓存」后自动申请扩容，扩容完成后自动纳入")
                        .font(.system(size: 10)).foregroundColor(cAmber)
                        .fixedSize(horizontal: false, vertical: true)
                }
                if !folder.ramEligible {
                    Text("提示：\(folder.eligibilityReason)（勾选并点「加入缓存」仍可手动纳入）")
                        .font(.system(size: 10)).foregroundColor(cAmber)
                        .fixedSize(horizontal: false, vertical: true)
                }
                HStack(spacing: 8) {
                    if isManaged {
                        Button(busy ? "处理中…" : "移出缓存") { onToggle(false) }
                            .buttonStyle(.bordered).tint(cBlue).controlSize(.small)
                            .disabled(busy)
                            .accessibilityIdentifier("folderRemove_" + folder.id)
                            .help("从内存盘/缓存列表移出该文件夹并还原到物理盘")
                    } else {
                        Button(busy ? "处理中…" : "加入缓存") { onToggle(true) }
                            .buttonStyle(.bordered).tint(cGreen).controlSize(.small)
                            .disabled(busy || !picked || blocked)
                            .accessibilityIdentifier("folderAdd_" + folder.id)
                            .help(blocked ? "安全校验未通过：\(folder.safetyReason)"
                                  : "先勾选左侧选择框，再点此按钮才会加入缓存并迁移到内存盘")
                    }
                    Button("打开目录") { openDir(folder.path) }
                        .buttonStyle(.bordered).tint(cBlue).controlSize(.small)
                        .help("进入目录核对内容：\(folder.path)")
                    if onPurposeIntel != nil {
                        Button("用途智能解析") { onPurposeIntel?(folder) }
                            .buttonStyle(.bordered).tint(cPurple).controlSize(.small)
                            .accessibilityIdentifier("folderPurposeIntel_" + folder.id)
                            .help("本地知识库优先；不确定时仅用匿名查询词（应用名+目录语义）联网搜索该目录用途/是否可删/是否影响重要数据，绝不上传路径、用户名或文件内容")
                    }
                    if folder.custom && !isManaged, let rm = onRemoveCustom {
                        Button(busy ? "处理中…" : "移除自定义") { rm() }
                            .buttonStyle(.bordered).tint(cRed).controlSize(.small)
                            .disabled(busy)
                            .accessibilityIdentifier("folderRemoveCustom_" + folder.id)
                            .help("仅从候选列表移除该自定义目录登记，不会改动或删除磁盘上的目录；如已加入缓存请先点「移出缓存」")
                    }
                }
            }
        }
        .padding(7)
        .background(RoundedRectangle(cornerRadius: 8).fill(Color.white.opacity(0.05)))
        .overlay(RoundedRectangle(cornerRadius: 8).stroke(blocked ? cRed.opacity(0.5) : Color.white.opacity(0.10), lineWidth: 1))
        .help(folder.tooltip)
    }
}

// MARK: - 缓存页表格行类型

fileprivate enum CacheTableRow {
    case section(String)
    case identity(IdentityItem)
    case link(LinkItem)

    var itemID: String {
        switch self {
        case .section(let s): return "section:" + s
        case .identity(let i): return i.id
        case .link(let l): return l.id
        }
    }
}

private func openDir(_ path: String) {
    guard !path.isEmpty else { return }
    let p = path.hasPrefix("~") ? NSString(string: path).expandingTildeInPath : path
    let fm = FileManager.default
    if fm.fileExists(atPath: p) {
        NSWorkspace.shared.open(URL(fileURLWithPath: p))
        return
    }
    // 目录不存在时打开最近存在的父目录，避免点击无任何反应
    var cur = (p as NSString).deletingLastPathComponent
    while cur.count > 1 && !fm.fileExists(atPath: cur) {
        cur = (cur as NSString).deletingLastPathComponent
    }
    if fm.fileExists(atPath: cur) {
        NSWorkspace.shared.open(URL(fileURLWithPath: cur))
    }
}

private final class DirectoryButton: NSButton {
    var dirPath: String = ""
    override func mouseDown(with event: NSEvent) {
        // 始终响应点击（即使目录暂不存在也打开最近父目录），不因控件禁用状态吞掉事件
        let p = convert(event.locationInWindow, from: nil)
        guard bounds.contains(p) else { return }
        openDir(dirPath)
    }
}

// MARK: - 分组标题

private final class CacheSectionCell: NSTableCellView {
    override init(frame frameRect: NSRect) {
        super.init(frame: frameRect)
        wantsLayer = true
        layer?.cornerRadius = 8
        layer?.backgroundColor = NSColor(srgbRed: 0.42, green: 0.84, blue: 1.00, alpha: 0.18).cgColor
        let label = NSTextField(labelWithString: "")
        label.font = .systemFont(ofSize: 12.5, weight: .bold)
        label.textColor = .white
        label.translatesAutoresizingMaskIntoConstraints = false
        addSubview(label)
        textField = label
        NSLayoutConstraint.activate([
            label.leadingAnchor.constraint(equalTo: leadingAnchor, constant: 14),
            label.trailingAnchor.constraint(equalTo: trailingAnchor, constant: -10),
            label.centerYAnchor.constraint(equalTo: centerYAnchor),
        ])
    }
    required init?(coder: NSCoder) { super.init(coder: coder) }
}

// MARK: - 子目录胶囊（左侧勾选走盘 / 右侧点击进目录）

private final class FolderChipButton: NSButton {
    var ownerID: String = ""
    var subKey: String = ""
    var checked: Bool = false
    var ramEligible: Bool = true
    var chipTitle: String = ""
    var absPath: String = ""

    override func draw(_ dirtyRect: NSRect) {
        let r = bounds.insetBy(dx: 0.5, dy: 0.5)
        let pill = NSBezierPath(roundedRect: r, xRadius: 6, yRadius: 6)
        NSColor(srgbRed: 0.15, green: 0.22, blue: 0.30, alpha: 0.95).setFill()
        pill.fill()
        NSColor.white.withAlphaComponent(checked ? 0.42 : 0.14).setStroke()
        pill.lineWidth = 1
        pill.stroke()

        let box = NSRect(x: 6, y: (bounds.height - 11) / 2, width: 11, height: 11)
        let cb = NSBezierPath(roundedRect: box, xRadius: 2.5, yRadius: 2.5)
        if checked {
            // 可手动勾选：推荐资源绿色，固定资源手动纳入用琥珀色提示（不推荐但可保存）
            (ramEligible ? NSColor(srgbRed: 0.12, green: 0.90, blue: 0.62, alpha: 1)
                         : NSColor(srgbRed: 1.00, green: 0.72, blue: 0.28, alpha: 1)).setFill()
            cb.fill()
            NSColor.white.setStroke()
            let tick = NSBezierPath()
            tick.move(to: NSPoint(x: box.minX + 2.5, y: box.minY + 5.5))
            tick.line(to: NSPoint(x: box.minX + 4.8, y: box.minY + 3.0))
            tick.line(to: NSPoint(x: box.maxX - 2.5, y: box.maxY - 3.0))
            tick.lineWidth = 1.6
            tick.lineCapStyle = .round
            tick.stroke()
        } else {
            NSColor.white.withAlphaComponent(0.16).setFill()
            cb.fill()
            (ramEligible ? NSColor.white.withAlphaComponent(0.35)
                         : NSColor(srgbRed: 1.00, green: 0.72, blue: 0.28, alpha: 0.55)).setStroke()
            cb.stroke()
        }
        NSColor.white.withAlphaComponent(0.16).setStroke()
        let sep = NSBezierPath()
        sep.move(to: NSPoint(x: 23, y: 4))
        sep.line(to: NSPoint(x: 23, y: bounds.height - 4))
        sep.lineWidth = 1
        sep.stroke()

        let attr = NSAttributedString(string: chipTitle, attributes: [
            .foregroundColor: NSColor.white.withAlphaComponent(checked ? 0.95 : 0.62),
            .font: NSFont.systemFont(ofSize: 10.5, weight: .medium)])
        attr.draw(at: NSPoint(x: 27, y: (bounds.height - attr.size().height) / 2))
        let chev = NSAttributedString(string: "›", attributes: [
            .foregroundColor: NSColor.white.withAlphaComponent(0.40),
            .font: NSFont.systemFont(ofSize: 11, weight: .bold)])
        chev.draw(at: NSPoint(x: bounds.width - 13, y: (bounds.height - chev.size().height) / 2))
    }

    override func mouseDown(with event: NSEvent) {
        // NSButton 自带 mouseDown 会直接 sendAction，不走 mouseUp；必须在此分派左右两区。
        // 固定资源/父身份关闭时也允许点击：左侧始终可勾选/取消（用户手动优先），右侧始终进目录。
        let p = convert(event.locationInWindow, from: nil)
        guard bounds.contains(p) else { return }
        if p.x <= 24 {
            checked = !checked
            needsDisplay = true
            sendAction(action, to: target)
        } else {
            openDir(absPath)
        }
    }
}

private final class FolderChipsView: NSView {
    private var buttons: [String: FolderChipButton] = [:]
    private var order: [String] = []
    weak var target: AnyObject?
    var action: Selector?

    override var bounds: NSRect {
        didSet { if oldValue.width != bounds.width { needsLayout = true } }
    }

    func setSubLinks(_ subs: [SubLinkItem], ownerID: String, enabled: Bool) {
        let want = Set(subs.map { $0.key })
        for key in order where !want.contains(key) {
            buttons[key]?.removeFromSuperview()
            buttons.removeValue(forKey: key)
        }
        order = subs.map { $0.key }
        for sub in subs {
            let btn: FolderChipButton
            if let existing = buttons[sub.key] {
                btn = existing
            } else {
                let b = FolderChipButton(frame: .zero)
                b.identifier = NSUserInterfaceItemIdentifier("sub")
                b.target = target
                b.action = action
                addSubview(b)
                buttons[sub.key] = b
                btn = b
            }
            btn.ownerID = ownerID
            btn.subKey = sub.key
            btn.checked = sub.enabled
            btn.ramEligible = sub.ramEligible
            btn.chipTitle = sub.short
            btn.absPath = sub.absPath
            btn.toolTip = sub.tooltip + (sub.ramEligible
                ? "\n左侧勾选框切换走内存盘（运行中会保存，退出后生效）· 点击名称打开目录"
                : "\n固定资源：默认不推荐纳入，但仍可手动勾选（运行中保存，退出后生效）· 点击名称打开目录")
            btn.isEnabled = enabled
            btn.needsDisplay = true
        }
        needsLayout = true
    }

    override func layout() {
        super.layout()
        var x: CGFloat = 0
        var y: CGFloat = 0
        let rowH: CGFloat = 22
        for key in order {
            guard let btn = buttons[key] else { continue }
            let w = max(74, min(176, btn.chipTitle.size(withAttributes: [
                .font: NSFont.systemFont(ofSize: 10.5, weight: .medium)]).width + 44))
            if x + w > bounds.width && x > 0 {
                x = 0
                y += rowH + 4
            }
            if y + rowH > bounds.height {
                btn.isHidden = true
                continue
            }
            btn.isHidden = false
            btn.frame = NSRect(x: x, y: y, width: w, height: rowH)
            x += w + 5
        }
    }
}

// MARK: - 缓存行卡片

private final class CacheRowCell: NSTableCellView {
    let card = NSView()
    let primary = AccentSwitch()
    let titleButton = DirectoryButton(title: "", target: nil, action: nil)
    let badge = NSTextField(labelWithString: "")
    let detailLabel = NSTextField(labelWithString: "")
    let metricLabel = NSTextField(labelWithString: "")
    let chipsView = FolderChipsView()
    let separator = NSBox()
    let policyTag = NSTextField(labelWithString: "策略")
    let shutdownBox = NSButton(checkboxWithTitle: "关机写盘", target: nil, action: nil)
    let boot = NSButton(checkboxWithTitle: "开机回写", target: nil, action: nil)
    let deletable = NSButton(checkboxWithTitle: "可删除", target: nil, action: nil)
    let smart = NSButton(checkboxWithTitle: "智能清理", target: nil, action: nil)
    let autoClean = NSButton(checkboxWithTitle: "退出后清理", target: nil, action: nil)
    let smartWriteback = NSButton(checkboxWithTitle: "智能缓写", target: nil, action: nil)
    let cleanButton = NSButton(title: "手动清理", target: nil, action: nil)
    let busyIndicator = NSProgressIndicator()
    let cleanBusy = NSProgressIndicator()

    var kind: String = ""
    var itemID: String = ""
    var dirPath: String = ""
    var separatorTop: NSLayoutConstraint!
    var policyTop: NSLayoutConstraint!

    override init(frame frameRect: NSRect) {
        super.init(frame: frameRect)
        card.wantsLayer = true
        card.layer?.cornerRadius = 12
        card.layer?.backgroundColor = NSColor.white.withAlphaComponent(0.08).cgColor
        card.layer?.borderColor = NSColor.white.withAlphaComponent(0.16).cgColor
        card.layer?.borderWidth = 1
        card.translatesAutoresizingMaskIntoConstraints = false
        addSubview(card)

        primary.identifier = NSUserInterfaceItemIdentifier("primary")
        primary.onColor = NSColor(srgbRed: 0.12, green: 0.90, blue: 0.62, alpha: 1)
        primary.offColor = AccentSwitch.offColor
        primary.translatesAutoresizingMaskIntoConstraints = false
        card.addSubview(primary)

        titleButton.identifier = NSUserInterfaceItemIdentifier("openDir")
        titleButton.bezelStyle = .rounded
        titleButton.isBordered = false
        titleButton.alignment = .left
        titleButton.font = .systemFont(ofSize: 13, weight: .semibold)
        titleButton.contentTintColor = .white
        titleButton.lineBreakMode = .byTruncatingTail
        titleButton.translatesAutoresizingMaskIntoConstraints = false
        card.addSubview(titleButton)

        badge.font = .systemFont(ofSize: 10, weight: .bold)
        badge.textColor = NSColor(srgbRed: 0.55, green: 0.90, blue: 1.00, alpha: 1)
        badge.alignment = .center
        badge.wantsLayer = true
        badge.layer?.cornerRadius = 5
        badge.layer?.backgroundColor = NSColor(srgbRed: 0.20, green: 0.82, blue: 1.00, alpha: 0.16).cgColor
        badge.translatesAutoresizingMaskIntoConstraints = false
        card.addSubview(badge)

        detailLabel.font = .systemFont(ofSize: 11)
        detailLabel.textColor = NSColor.white.withAlphaComponent(0.78)
        detailLabel.lineBreakMode = .byWordWrapping
        detailLabel.maximumNumberOfLines = 2
        detailLabel.translatesAutoresizingMaskIntoConstraints = false
        card.addSubview(detailLabel)

        metricLabel.font = .systemFont(ofSize: 11, weight: .medium)
        metricLabel.lineBreakMode = .byWordWrapping
        metricLabel.maximumNumberOfLines = 2
        metricLabel.translatesAutoresizingMaskIntoConstraints = false
        card.addSubview(metricLabel)

        chipsView.translatesAutoresizingMaskIntoConstraints = false
        card.addSubview(chipsView)

        separator.boxType = .separator
        separator.borderColor = NSColor.white.withAlphaComponent(0.14)
        separator.translatesAutoresizingMaskIntoConstraints = false
        card.addSubview(separator)

        policyTag.font = .systemFont(ofSize: 10, weight: .bold)
        policyTag.textColor = NSColor.white.withAlphaComponent(0.60)
        policyTag.translatesAutoresizingMaskIntoConstraints = false
        card.addSubview(policyTag)

        shutdownBox.identifier = NSUserInterfaceItemIdentifier("shutdown")
        boot.identifier = NSUserInterfaceItemIdentifier("boot")
        deletable.identifier = NSUserInterfaceItemIdentifier("deletable")
        smart.identifier = NSUserInterfaceItemIdentifier("smart")
        autoClean.identifier = NSUserInterfaceItemIdentifier("autoClean")
        smartWriteback.identifier = NSUserInterfaceItemIdentifier("smartWriteback")
        cleanButton.identifier = NSUserInterfaceItemIdentifier("clean")
        for b in [shutdownBox, boot, deletable, smart, autoClean, smartWriteback] {
            b.controlSize = .small
            b.font = .systemFont(ofSize: 11)
            b.translatesAutoresizingMaskIntoConstraints = false
            card.addSubview(b)
        }
        cleanButton.bezelStyle = .rounded
        cleanButton.controlSize = .small
        cleanButton.font = .systemFont(ofSize: 11, weight: .medium)
        cleanButton.contentTintColor = NSColor(srgbRed: 1.00, green: 0.80, blue: 0.34, alpha: 1)
        cleanButton.translatesAutoresizingMaskIntoConstraints = false
        card.addSubview(cleanButton)

        for ind in [busyIndicator, cleanBusy] {
            ind.style = .spinning
            ind.controlSize = .small
            ind.isIndeterminate = true
            ind.isHidden = true
            ind.translatesAutoresizingMaskIntoConstraints = false
            card.addSubview(ind)
        }

        separatorTop = separator.topAnchor.constraint(equalTo: card.topAnchor, constant: 104)
        policyTop = shutdownBox.topAnchor.constraint(equalTo: card.topAnchor, constant: 110)
        NSLayoutConstraint.activate([
            card.leadingAnchor.constraint(equalTo: leadingAnchor, constant: 4),
            card.trailingAnchor.constraint(equalTo: trailingAnchor, constant: -4),
            card.topAnchor.constraint(equalTo: topAnchor, constant: 4),
            card.bottomAnchor.constraint(equalTo: bottomAnchor, constant: -4),

            primary.leadingAnchor.constraint(equalTo: card.leadingAnchor, constant: 14),
            primary.topAnchor.constraint(equalTo: card.topAnchor, constant: 12),
            primary.widthAnchor.constraint(equalToConstant: 44),
            primary.heightAnchor.constraint(equalToConstant: 24),

            titleButton.leadingAnchor.constraint(equalTo: primary.trailingAnchor, constant: 12),
            titleButton.topAnchor.constraint(equalTo: card.topAnchor, constant: 10),
            titleButton.heightAnchor.constraint(equalToConstant: 26),
            titleButton.trailingAnchor.constraint(equalTo: badge.leadingAnchor, constant: -8),

            badge.trailingAnchor.constraint(equalTo: busyIndicator.leadingAnchor, constant: -8),
            badge.centerYAnchor.constraint(equalTo: primary.centerYAnchor),
            badge.widthAnchor.constraint(greaterThanOrEqualToConstant: 58),
            badge.heightAnchor.constraint(equalToConstant: 19),

            busyIndicator.trailingAnchor.constraint(equalTo: card.trailingAnchor, constant: -14),
            busyIndicator.centerYAnchor.constraint(equalTo: primary.centerYAnchor),
            busyIndicator.widthAnchor.constraint(equalToConstant: 16),
            busyIndicator.heightAnchor.constraint(equalToConstant: 16),

            detailLabel.leadingAnchor.constraint(equalTo: card.leadingAnchor, constant: 14),
            detailLabel.trailingAnchor.constraint(equalTo: card.trailingAnchor, constant: -14),
            detailLabel.topAnchor.constraint(equalTo: card.topAnchor, constant: 43),
            detailLabel.heightAnchor.constraint(equalToConstant: 28),

            metricLabel.leadingAnchor.constraint(equalTo: card.leadingAnchor, constant: 14),
            metricLabel.trailingAnchor.constraint(equalTo: card.trailingAnchor, constant: -14),
            metricLabel.topAnchor.constraint(equalTo: card.topAnchor, constant: 73),
            metricLabel.heightAnchor.constraint(equalToConstant: 26),

            chipsView.leadingAnchor.constraint(equalTo: card.leadingAnchor, constant: 12),
            chipsView.trailingAnchor.constraint(equalTo: card.trailingAnchor, constant: -12),
            chipsView.topAnchor.constraint(equalTo: card.topAnchor, constant: 102),
            chipsView.heightAnchor.constraint(equalToConstant: 48),

            separator.leadingAnchor.constraint(equalTo: card.leadingAnchor, constant: 12),
            separator.trailingAnchor.constraint(equalTo: card.trailingAnchor, constant: -12),
            separatorTop,
            separator.heightAnchor.constraint(equalToConstant: 1),

            policyTag.leadingAnchor.constraint(equalTo: card.leadingAnchor, constant: 14),
            policyTag.centerYAnchor.constraint(equalTo: shutdownBox.centerYAnchor),
            shutdownBox.leadingAnchor.constraint(equalTo: policyTag.trailingAnchor, constant: 10),
            policyTop,
            boot.leadingAnchor.constraint(equalTo: shutdownBox.trailingAnchor, constant: 12),
            boot.topAnchor.constraint(equalTo: shutdownBox.topAnchor),
            deletable.leadingAnchor.constraint(equalTo: boot.trailingAnchor, constant: 12),
            deletable.topAnchor.constraint(equalTo: shutdownBox.topAnchor),
            smart.leadingAnchor.constraint(equalTo: deletable.trailingAnchor, constant: 12),
            smart.topAnchor.constraint(equalTo: shutdownBox.topAnchor),
            autoClean.leadingAnchor.constraint(equalTo: smart.trailingAnchor, constant: 12),
            autoClean.topAnchor.constraint(equalTo: shutdownBox.topAnchor),
            smartWriteback.leadingAnchor.constraint(equalTo: autoClean.trailingAnchor, constant: 12),
            smartWriteback.topAnchor.constraint(equalTo: shutdownBox.topAnchor),
            cleanBusy.trailingAnchor.constraint(equalTo: cleanButton.leadingAnchor, constant: -6),
            cleanBusy.centerYAnchor.constraint(equalTo: shutdownBox.centerYAnchor),
            cleanBusy.widthAnchor.constraint(equalToConstant: 14),
            cleanBusy.heightAnchor.constraint(equalToConstant: 14),
            cleanButton.trailingAnchor.constraint(equalTo: card.trailingAnchor, constant: -14),
            cleanButton.widthAnchor.constraint(equalToConstant: 78),
            cleanButton.centerYAnchor.constraint(equalTo: shutdownBox.centerYAnchor),
        ])
    }
    required init?(coder: NSCoder) { super.init(coder: coder) }

    override func layout() {
        super.layout()
        chipsView.layout()
    }

    func setBusy(_ indicator: NSProgressIndicator, on: Bool) {
        indicator.isHidden = !on
        if on { indicator.startAnimation(nil) } else { indicator.stopAnimation(nil) }
    }

    func setBadge(_ text: String, color: NSColor) {
        badge.stringValue = text
        badge.textColor = color
        badge.layer?.backgroundColor = color.withAlphaComponent(0.16).cgColor
    }

    func setMetrics(disk: Double, ram: Double, procWrite: Double, procRead: Double,
                    dirHint: String) {
        // 只展示真实口径：真实磁盘 / 内存盘当日写入（mtime 下界估算）。
        // rusage 进程逻辑写（procWrite）含页缓存重复写/写放大，实测可比物理盘写高 3 个数量级，不再展示以免误导。
        _ = procWrite
        _ = procRead
        let font = NSFont.systemFont(ofSize: 11, weight: .medium)
        let purple = NSColor(srgbRed: 0.73, green: 0.47, blue: 1.00, alpha: 1)
        let orange = NSColor(srgbRed: 1.00, green: 0.58, blue: 0.20, alpha: 1)
        let dim = NSColor.white.withAlphaComponent(0.45)
        let attr = NSMutableAttributedString()
        attr.append(NSAttributedString(string: "真实磁盘写 \(fmtMiB(disk))",
                                       attributes: [.foregroundColor: purple, .font: font]))
        attr.append(NSAttributedString(string: "   ·   ",
                                       attributes: [.foregroundColor: dim, .font: font]))
        attr.append(NSAttributedString(string: "内存盘写 \(fmtMiB(ram))",
                                       attributes: [.foregroundColor: orange, .font: font]))
        metricLabel.attributedStringValue = attr
        metricLabel.toolTip =
            "真实磁盘写 \(fmtMiB(disk))（紫） · 内存盘写 \(fmtMiB(ram))（橙）\n"
            + "口径：本地 00:00 起修改且仍存在的普通文件大小之和（mtime 下界估算），"
            + "60s 缓存、4000 文件上限；不含已删除/覆盖写入、页缓存合并写与系统 Journal。\n"
            + "全机真实物理盘写入（ioreg 块设备 Bytes (Write) 差分）见「状态」页与设置页智能更新。\n"
            + "不展示 rusage 进程逻辑写：其包含内存盘/重复写/写放大，与物理盘写不同口径。"
    }
}

// MARK: - 虚拟表格

struct CacheTableView: NSViewRepresentable {
    let model: MonitorModel
    let cache: CacheState
    let showMissingDirs: Bool
    let showInactiveApps: Bool

    func makeCoordinator() -> Coordinator { Coordinator(model: model, cache: cache, showMissingDirs: showMissingDirs, showInactiveApps: showInactiveApps) }

    func makeNSView(context: Context) -> NSScrollView {
        let table = NSTableView()
        table.style = .plain
        table.rowHeight = 146
        table.intercellSpacing = NSSize(width: 0, height: 8)
        table.usesAutomaticRowHeights = false
        table.allowsColumnSelection = false
        table.headerView = nil
        table.backgroundColor = .clear
        table.autoresizingMask = [.width, .height]
        let col = NSTableColumn(identifier: NSUserInterfaceItemIdentifier("CacheRow"))
        col.resizingMask = .autoresizingMask
        table.addTableColumn(col)
        table.dataSource = context.coordinator
        table.delegate = context.coordinator
        let scroll = NSScrollView()
        scroll.documentView = table
        scroll.hasVerticalScroller = true
        scroll.autohidesScrollers = true
        scroll.drawsBackground = false
        context.coordinator.table = table
        context.coordinator.reload()
        return scroll
    }

    func updateNSView(_ nsView: NSScrollView, context: Context) {
        context.coordinator.model = model
        context.coordinator.cache = cache
        context.coordinator.showMissingDirs = showMissingDirs
        context.coordinator.showInactiveApps = showInactiveApps
        context.coordinator.reload()
    }

    final class Coordinator: NSObject, NSTableViewDataSource, NSTableViewDelegate {
        var model: MonitorModel
        var cache: CacheState
        var showMissingDirs: Bool
        var showInactiveApps: Bool
        weak var table: NSTableView?
        fileprivate var rows: [CacheTableRow] = []
        private var lastSignature = ""
        private let categoryOrder = ["社交", "浏览器", "CleanUp 软件", "开发", "系统", "办公与媒体", "应用数据", "其它"]

        init(model: MonitorModel, cache: CacheState, showMissingDirs: Bool, showInactiveApps: Bool = false) {
            self.model = model
            self.cache = cache
            self.showMissingDirs = showMissingDirs
            self.showInactiveApps = showInactiveApps
        }

        private func signature() -> String {
            let ids = cache.identities.map { it in
                let subs = it.subLinks.map { "\($0.key):\($0.enabled):\($0.linked):\($0.ramEligible):\($0.fileCount):\($0.sizeMib):\($0.diskWriteMib):\($0.ramWriteMib)" }.joined(separator: ",")
                return "\(it.id):\(it.enabled):\(it.linked):\(it.linkedCount):\(it.diskWriteMib):\(it.ramWriteMib):\(it.procWriteMib):\(it.procReadMib):\(it.path):\(subs)"
            }.joined(separator: ",")
            let lks = cache.links.map { "\($0.id):\($0.linked):\($0.exists):\($0.coveredByParent):\($0.sizeMib):\($0.diskWriteMib):\($0.ramWriteMib):\($0.procWriteMib):\($0.absPath):\($0.reason)" }.joined(separator: ",")
            let flags = cache.projectFlags.map { "\($0.key):\($0.value.shutdownWriteback):\($0.value.bootRestore):\($0.value.deletable):\($0.value.smartClean):\($0.value.smartWriteback):\($0.value.autoClean)" }.sorted().joined(separator: ",")
            let auto = cache.autoClean.map { "\($0.key):\($0.value)" }.sorted().joined(separator: ",")
            return "\(showMissingDirs)|\(showInactiveApps)|\(ids)|\(lks)|\(flags)|\(auto)|\(cache.linkBusy)|\(cache.identityBusy)|\(cache.cleanBusy)"
        }

        func reload() {
            let sig = signature()
            guard sig != lastSignature else { return }
            lastSignature = sig
            var next: [CacheTableRow] = []
            let visibleLinks = cache.links.filter { (showInactiveApps || $0.visible) && (showMissingDirs || $0.exists || $0.linked) }
            let visibleIds = cache.identities.filter { showInactiveApps || $0.visible }
            for c in categoryOrder {
                let ids = visibleIds.filter { $0.category == c }
                let lks = visibleLinks.filter { $0.category == c }
                if !ids.isEmpty || !lks.isEmpty {
                    next.append(.section(c))
                    next.append(contentsOf: ids.map { .identity($0) })
                    next.append(contentsOf: lks.map { .link($0) })
                }
            }
            // 未归类项目兜底，禁止漏项
            let known = Set(categoryOrder)
            let restIds = visibleIds.filter { !known.contains($0.category) }
            let restLinks = visibleLinks.filter { !known.contains($0.category) }
            if !restIds.isEmpty || !restLinks.isEmpty {
                next.append(.section("其它"))
                next.append(contentsOf: restIds.map { .identity($0) })
                next.append(contentsOf: restLinks.map { .link($0) })
            }
            rows = next
            table?.reloadData()
        }

        func numberOfRows(in tableView: NSTableView) -> Int { rows.count }

        func tableView(_ tableView: NSTableView, heightOfRow row: Int) -> CGFloat {
            guard row < rows.count else { return 146 }
            switch rows[row] {
            case .section: return 36
            case .identity(let it): return it.subLinks.isEmpty ? 146 : 192
            case .link: return 146
            }
        }

        func tableView(_ tableView: NSTableView, shouldSelectRow row: Int) -> Bool { false }

        func tableView(_ tableView: NSTableView, viewFor tableColumn: NSTableColumn?, row: Int) -> NSView? {
            guard row < rows.count else { return nil }
            switch rows[row] {
            case .section(let title):
                let id = NSUserInterfaceItemIdentifier("CacheSectionCell")
                let cell = (tableView.makeView(withIdentifier: id, owner: self) as? CacheSectionCell) ?? {
                    let c = CacheSectionCell(frame: .zero)
                    c.identifier = id
                    return c
                }()
                cell.textField?.stringValue = title
                return cell
            case .identity, .link:
                let id = NSUserInterfaceItemIdentifier("CacheRowCell")
                let cell = (tableView.makeView(withIdentifier: id, owner: self) as? CacheRowCell) ?? {
                    let c = CacheRowCell(frame: .zero)
                    c.identifier = id
                    c.primary.target = self
                    c.primary.action = #selector(controlTapped(_:))
                    c.titleButton.target = self
                    c.titleButton.action = #selector(controlTapped(_:))
                    c.shutdownBox.target = self
                    c.shutdownBox.action = #selector(controlTapped(_:))
                    c.boot.target = self
                    c.boot.action = #selector(controlTapped(_:))
                    c.deletable.target = self
                    c.deletable.action = #selector(controlTapped(_:))
                    c.smart.target = self
                    c.smart.action = #selector(controlTapped(_:))
                    c.autoClean.target = self
                    c.autoClean.action = #selector(controlTapped(_:))
                    c.smartWriteback.target = self
                    c.smartWriteback.action = #selector(controlTapped(_:))
                    c.cleanButton.target = self
                    c.cleanButton.action = #selector(controlTapped(_:))
                    c.chipsView.target = self
                    c.chipsView.action = #selector(controlTapped(_:))
                    return c
                }()
                configure(cell, with: rows[row])
                return cell
            }
        }

        private func configure(_ cell: CacheRowCell, with row: CacheTableRow) {
            switch row {
            case .section: return
            case .identity(let it):
                cell.kind = "identity"
                cell.itemID = it.id
                cell.dirPath = it.path
                cell.titleButton.dirPath = it.path
                cell.primary.isOn = it.linkedCount > 0
                cell.primary.isEnabled = cache.identityBusy.isEmpty && !cache.isBusy
                cell.primary.toolTip = "\(it.linkedCount)/\(it.targetCount) 个文件夹走内存盘；点击整体开启或关闭"
                cell.titleButton.title = it.title
                cell.titleButton.toolTip = "点击打开目录：\(it.path)"
                let partial = it.linkedCount > 0 && !it.linked
                cell.setBadge(it.linked ? "内存盘" : (partial ? "部分内存盘" : "物理盘"),
                              color: it.linked
                                ? NSColor(srgbRed: 0.20, green: 0.90, blue: 0.62, alpha: 1)
                                : (partial
                                    ? NSColor(srgbRed: 1.00, green: 0.80, blue: 0.34, alpha: 1)
                                    : NSColor(srgbRed: 0.65, green: 0.72, blue: 0.80, alpha: 1)))
                cell.detailLabel.stringValue = "\(it.reason) · \(it.linkedCount)/\(it.targetCount) 个文件夹"
                cell.setMetrics(disk: it.diskWriteMib, ram: it.ramWriteMib,
                                procWrite: it.procWriteMib, procRead: it.procReadMib, dirHint: "子目录")
                cell.setBusy(cell.busyIndicator, on: cache.identityBusy == it.id)
                let extra: CGFloat = it.subLinks.isEmpty ? 0 : 46
                cell.separatorTop.constant = 104 + extra
                cell.policyTop.constant = 110 + extra
                cell.chipsView.isHidden = it.subLinks.isEmpty
                // 运行中/父身份关闭时也允许勾选：保存设置，退出后由守护/脚本生效
                cell.chipsView.setSubLinks(it.subLinks, ownerID: it.id,
                                           enabled: cache.identityBusy.isEmpty && !cache.isBusy)
                let flags = cache.projectFlags[it.id] ?? it.project
                let canClean = it.enabled && it.linked && cache.cleanBusy.isEmpty && !cache.isBusy
                applyFlags(cell, flags: flags, canClean: canClean, id: it.id)
            case .link(let it):
                cell.kind = "link"
                cell.itemID = it.id
                // 修复点击错目录：titleButton 自带 dirPath（mouseDown 直接 openDir），
                // 行复用时会残留上一个身份行（如 QQ）的目录；链接行必须同步覆盖。
                let linkDir = it.srcPath.isEmpty ? it.absPath : it.srcPath
                cell.dirPath = linkDir
                cell.titleButton.dirPath = linkDir
                cell.primary.isOn = it.linked || (it.pending && it.pendingWant)
                // 开关不再固定死：运行中/源目录暂缺也允许点击保存期望状态（deferred 由守护在退出后生效）
                cell.primary.isEnabled = cache.linkBusy.isEmpty && !cache.isBusy
                cell.primary.toolTip = it.pending
                    ? "已保存待生效设置：\(it.reason)"
                    : "点击切换走内存盘 / 留在物理盘（运行中会保存设置，仅该应用退出后生效；扩容不依赖 Chrome）"
                cell.titleButton.title = it.title
                cell.titleButton.toolTip = "点击打开目录：\(cell.dirPath)"
                let ramLike = it.linked || (it.pending && it.pendingWant)
                cell.setBadge(it.pending ? "待生效" : (it.linked ? "内存盘" : "物理盘"),
                              color: it.pending
                                ? NSColor(srgbRed: 1.00, green: 0.80, blue: 0.34, alpha: 1)
                                : (it.linked
                                    ? NSColor(srgbRed: 0.20, green: 0.90, blue: 0.62, alpha: 1)
                                    : NSColor(srgbRed: 0.65, green: 0.72, blue: 0.80, alpha: 1)))
                _ = ramLike
                var d = "\(it.reason) · \(fmtMiB(it.sizeMib))"
                if it.migrateRecommended { d += " · 建议迁移" }
                if it.maxMib > 0 { d += " · 上限 \(fmtMiB(it.maxMib))" }
                let rawPath = it.srcPath.isEmpty ? it.absPath : it.srcPath
                let shownPath = rawPath.hasPrefix(NSHomeDirectory())
                    ? "~" + String(rawPath.dropFirst(NSHomeDirectory().count)) : rawPath
                cell.detailLabel.stringValue = shownPath.isEmpty ? d : "\(shownPath) · \(d)" 
                cell.setMetrics(disk: it.diskWriteMib, ram: it.ramWriteMib,
                                procWrite: it.procWriteMib, procRead: it.procReadMib, dirHint: "目录")
                cell.setBusy(cell.busyIndicator, on: cache.linkBusy == it.id)
                cell.separatorTop.constant = 104
                cell.policyTop.constant = 110
                cell.chipsView.isHidden = true
                cell.chipsView.setSubLinks([], ownerID: "", enabled: false)
                let flags = cache.projectFlags[it.id] ?? it.project
                let canClean = it.linked && cache.cleanBusy.isEmpty && !cache.isBusy
                applyFlags(cell, flags: flags, canClean: canClean, id: it.id)
            }
        }

        private func applyFlags(_ cell: CacheRowCell, flags: ProjectFlags, canClean: Bool, id: String) {
            cell.shutdownBox.state = flags.shutdownWriteback ? .on : .off
            cell.boot.state = flags.bootRestore ? .on : .off
            cell.deletable.state = flags.deletable ? .on : .off
            cell.smart.state = flags.smartClean ? .on : .off
            cell.autoClean.state = (cache.autoClean[id] ?? flags.autoClean) ? .on : .off
            cell.smartWriteback.state = flags.smartWriteback ? .on : .off
            cell.smartWriteback.toolTip = "智能缓写（默认开）：仅该项目已纳入内存盘时生效；真实磁盘低 IO、应用关闭或关机时才写回真实磁盘（可再生缓存不写回）"
            for b in [cell.shutdownBox, cell.boot, cell.deletable, cell.smart, cell.autoClean, cell.smartWriteback] {
                b.isEnabled = !cache.isBusy
            }
            cell.cleanButton.isEnabled = canClean && flags.deletable
            cell.setBusy(cell.cleanBusy, on: cache.cleanBusy == id)
        }

        private func ownerCell(of view: NSView) -> CacheRowCell? {
            var cur: NSView? = view
            while let v = cur {
                if let c = v as? CacheRowCell { return c }
                cur = v.superview
            }
            return nil
        }

        private func findRow(_ id: String) -> CacheTableRow? {
            rows.first { $0.itemID == id }
        }

        @objc func controlTapped(_ sender: Any) {
            guard let ctl = sender as? NSControl,
                  let cell = ownerCell(of: ctl),
                  let key = ctl.identifier?.rawValue,
                  let row = findRow(cell.itemID) else { return }
            if let chip = sender as? FolderChipButton {
                guard case .identity(let it) = row, it.id == chip.ownerID,
                      let sub = it.subLinks.first(where: { $0.key == chip.subKey }) else { return }
                model.setSublink(it, sub, !sub.enabled)
                return
            }
            let on: Bool
            if let b = ctl as? NSButton { on = b.state == .on }
            else if let s = ctl as? AccentSwitch { on = s.isOn }
            else { return }
            switch key {
            case "openDir":
                openDir(cell.dirPath)
            case "primary":
                if case .identity(let it) = row { model.toggleIdentity(it) }
                else if case .link(let it) = row { model.toggleLink(it) }
            case "shutdown":
                model.setProjectFlag(cell.itemID, "shutdown_writeback", on)
            case "boot":
                model.setProjectFlag(cell.itemID, "boot_restore", on)
            case "deletable":
                model.setProjectFlag(cell.itemID, "deletable", on)
            case "smart":
                model.setProjectFlag(cell.itemID, "smart_clean", on)
            case "autoClean":
                model.setAutoClean(cell.itemID, on)
            case "smartWriteback":
                model.setProjectFlag(cell.itemID, "smart_writeback", on)
            case "clean":
                model.cleanLink(cell.itemID)
            default:
                break
            }
        }
    }
}

// MARK: - 缓存页

struct CacheLinksView: View {
    let model: MonitorModel
    @ObservedObject var cache: CacheState
    @ObservedObject private var appearance = AppAppearance.shared
    @AppStorage("WBShowMissingDirs") private var showMissingDirs: Bool = false
    @AppStorage("WBShowInactiveApps") private var showInactiveApps: Bool = false

    private var visibleLinkCount: Int {
        cache.links.filter { (showInactiveApps || $0.visible) && (showMissingDirs || $0.exists || $0.linked) }.count
    }
    private var visibleIdentityCount: Int {
        cache.identities.filter { showInactiveApps || $0.visible }.count
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack(spacing: 10) {
                Image(systemName: "folder.badge.gearshape.fill")
                    .font(.system(size: 18, weight: .bold)).foregroundColor(cBlue)
                Text("缓存链接")
                    .font(.system(size: 20, weight: .bold)).foregroundColor(cText)
                Spacer(minLength: 6)
                Text(String(format: "显示 %d 项 · 可释放 %@",
                            visibleLinkCount + visibleIdentityCount,
                            fmtMiB(cache.cleanableMiB)))
                    .font(.system(size: 11, weight: .medium, design: .monospaced)).foregroundColor(cSub)
                Button("应用今日推荐…") { model.applySmartRecommendations() }
                    .buttonStyle(.bordered).tint(cGreen).controlSize(.small)
                    .disabled(cache.smartUpdateBusy)
                    .accessibilityIdentifier("cacheApplySmart")
                    .help("按最近一次分析结果批量应用推荐（仅改动未手动设置的项）；执行中显示进度并禁用")
                Button(cache.refreshBusy ? "刷新中…" : "刷新") { model.smartRefresh() }
                    .buttonStyle(.bordered).tint(cBlue).controlSize(.small)
                    .disabled(cache.refreshBusy)
                    .accessibilityIdentifier("cacheRefresh")
                    .help("重新扫描写入热点与开发缓存路径并刷新列表；执行中按钮显示进度")
                if cache.refreshBusy { ProgressView().controlSize(.small) }
                if cache.smartUpdateBusy { ProgressView().controlSize(.small) }
            }
            HStack(spacing: 12) {
                Text("● 真实磁盘写（mtime 估算）").font(.system(size: 10.5, weight: .medium)).foregroundColor(cPurple)
                Text("● 内存盘写（mtime 估算）").font(.system(size: 10.5, weight: .medium)).foregroundColor(cOrange)
                Text("● 全机真实物理写见「状态」页（ioreg 内核）").font(.system(size: 10.5, weight: .medium)).foregroundColor(cSub)
                Spacer(minLength: 0)
            }
            if !cache.hotspotTop.isEmpty {
                CacheCard(title: "当日写入热点", subtitle: cache.hotspotTop,
                          icon: "flame.fill", tint: cAmber) {
                    Text(cache.hotspotDetail)
                        .font(.caption2).foregroundColor(cSub)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
            Text("逐项开启将备份并软链到内存盘；每行明细首列即真实目录 ~ 路径，点击项目名/子文件夹名称进入对应目录（目录不存在时打开最近父目录）。多文件夹项目每个胶囊左侧勾选框决定是否走内存盘（固定资源也可手动勾选，琥珀色提示），右侧点击进目录；应用运行中也能点击保存，退出后由守护自动生效（显示「待生效」）。内存盘容量不足时不会回弹成未勾选：设置会保留为「待生效」，自动申请扩容（上限物理内存 40%）并在扩容完成后自动纳入。每日分析只生成推荐；点击「应用今日推荐…」会先展示变更清单确认，且只变更未手动设置的项；手动勾选永远优先。扫描到的文件夹需先勾选，再点「加入缓存」才会加入。也可点「添加自定义目录…」选择任意用户目录加入候选列表（仅登记、显示「自定义」徽标），之后的安全评估、悬浮说明、打开目录、勾选→「加入缓存」/「移出缓存」与扫描项完全一致；「移除自定义」只移除列表登记，不改动磁盘目录。")
                .font(.caption2).foregroundColor(cSub)
                .fixedSize(horizontal: false, vertical: true)

            CacheCard(title: cache.plugin.installed ? "Chrome 状态扩展 · 已安装" : "Chrome 状态扩展 · 引导安装",
                      icon: "puzzlepiece.extension.fill", tint: cPurple) {
                if cache.plugin.installed {
                    Text("已加载扩展 v\(cache.plugin.version)，可查看 Chrome 各空间实时缓存指标。")
                        .font(.caption2).foregroundColor(cSub)
                } else {
                    Text("1. 打开扩展页 → 2. 开启开发者模式 → 3. 加载已解压的扩展程序 → 4. 选择扩展目录。")
                        .font(.caption2).foregroundColor(cSub)
                    HStack(spacing: 8) {
                        Button("打开扩展页") {
                            if let u = URL(string: "chrome://extensions") { NSWorkspace.shared.open(u) }
                        }.buttonStyle(.bordered).tint(cPurple).controlSize(.small)
                        Button("复制扩展目录") {
                            NSPasteboard.general.clearContents()
                            NSPasteboard.general.setString(cache.plugin.path, forType: .string)
                        }.buttonStyle(.bordered).tint(cBlue).controlSize(.small)
                        Button("在 Finder 显示") {
                            if !cache.plugin.path.isEmpty {
                                NSWorkspace.shared.activateFileViewerSelecting(
                                    [URL(fileURLWithPath: cache.plugin.path)])
                            }
                        }.buttonStyle(.bordered).tint(cGreen).controlSize(.small)
                    }
                }
            }

            if cache.links.isEmpty && cache.identities.isEmpty {
                Text("正在加载缓存列表…").font(.caption).foregroundColor(cSub)
                    .frame(maxWidth: .infinity, alignment: .center)
                    .padding(.vertical, 40)
            } else {
                if cache.hiddenInactiveCount > 0 && !showInactiveApps {
                    Text("已隐藏 \(cache.hiddenInactiveCount) 项对应应用未启动的缓存项（其配置与手动设置完整保留，应用启动后自动重新展示；可在设置页开启「显示未运行应用的缓存项」）")
                        .font(.caption2).foregroundColor(cSub)
                        .fixedSize(horizontal: false, vertical: true)
                }
                CacheTableView(model: model, cache: cache, showMissingDirs: showMissingDirs,
                               showInactiveApps: showInactiveApps)
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
            }

            CacheCard(title: "常见软件缓存目录参考", subtitle: "只读检测 · 不创建目录",
                      icon: "folder.magnifyingglass", tint: cGreen) {
                DisclosureGroup("仅显示已找到的目录（可在设置页开启显示未检测到项）") {
                    VStack(alignment: .leading, spacing: 3) {
                        ForEach(cache.devCatalog.filter { $0.exists }) { c in
                            Text("● \(c.category) · \(c.app)：\(c.paths.first ?? "")")
                                .font(.caption2).foregroundColor(cText)
                        }
                        if showMissingDirs {
                            ForEach(cache.devCatalog.filter { !$0.exists }) { c in
                                Text("○ \(c.category) · \(c.app)：未检测到")
                                    .font(.caption2).foregroundColor(cSub)
                            }
                        }
                    }
                    .padding(.vertical, 4)
                }
                .font(.caption).foregroundColor(cText)
            }
            if !cache.linkMessage.isEmpty {
                Text(cache.linkMessage)
                    .font(.caption)
                    .foregroundColor(cache.linkMessage.contains("失败") ? cRed : cSub)
                    .fixedSize(horizontal: false, vertical: true)
            }
            if !cache.cleanMessage.isEmpty {
                Text(cache.cleanMessage)
                    .font(.caption)
                    .foregroundColor(cache.cleanMessage.contains("失败") ? cRed : cGreen)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
        .padding(16)
        .onAppear {
            if cache.links.isEmpty { model.loadLinks(); model.loadIdentities() }
            if cache.smartFolders.isEmpty { model.loadSmartFolders() }
        }
    }
}
