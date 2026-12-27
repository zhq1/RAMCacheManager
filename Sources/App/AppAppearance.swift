import Foundation
import SwiftUI
import AppKit

// MARK: - 外观设置（参考 CleanUp：液态玻璃 / 多彩 + 全局颜色色板 + 自定义颜色 + 全局不透明度）

enum AppAppearanceStyle: String, CaseIterable, Identifiable {
    case glass = "glass"
    case colorful = "colorful"
    var id: String { rawValue }
    var title: String { self == .glass ? "液态玻璃" : "多彩" }
    var detail: String {
        self == .glass
            ? "液态玻璃：系统毛玻璃材质叠加当前主题色调，窗口透出桌面模糊"
            : "多彩：主题颜色渐变背景（默认）"
    }
}

struct AppAppearanceSwatch: Identifiable, Equatable {
    let name: String
    let hex: String
    var id: String { hex }
}

/// 可注入的偏好存储（App 使用 UserDefaults.standard；自测用内存存储，零磁盘写入）
protocol AppAppearanceStore: AnyObject {
    func object(forKey defaultName: String) -> Any?
    func set(_ value: Any?, forKey defaultName: String)
}

extension UserDefaults: AppAppearanceStore {}

extension Notification.Name {
    static let wbGPUAccelChanged = Notification.Name("wb.ram.ui.gpu.accel.changed")
    static let wbDesktopWidgetVisibilityChanged = Notification.Name("wb.ram.ui.desktop.widget.visibility")
}

final class AppAppearance: ObservableObject {
    static let shared = AppAppearance()

    static let defaultHex = "#59ADC4"
    static let minOpacity = 0.35
    static let maxOpacity = 1.0
    static let keyStyle = "wb.ram.ui.appearance.style"
    static let keyAccent = "wb.ram.ui.appearance.accent"
    static let keyOpacity = "wb.ram.ui.appearance.opacity"
    static let keyGPUAccel = "wb.ram.ui.gpu.accel"

    /// 全局颜色色板（8 色，与 CleanUp 设置面板同序：深梅/湖蓝/亮蓝/翠绿/橙/红/紫/靛）
    static let presets: [AppAppearanceSwatch] = [
        AppAppearanceSwatch(name: "深梅", hex: "#7A2E5C"),
        AppAppearanceSwatch(name: "湖蓝", hex: "#2C8FD6"),
        AppAppearanceSwatch(name: "亮蓝", hex: "#59ADC4"),
        AppAppearanceSwatch(name: "翠绿", hex: "#35C26E"),
        AppAppearanceSwatch(name: "橙", hex: "#F59E0B"),
        AppAppearanceSwatch(name: "红", hex: "#EF4444"),
        AppAppearanceSwatch(name: "紫", hex: "#8B5CF6"),
        AppAppearanceSwatch(name: "靛", hex: "#4F5BD5"),
    ]

    @Published var style: AppAppearanceStyle
    @Published var accentHex: String
    @Published var opacity: Double
    /// GPU 图像加速：默认开启。开启时启用 CoreAnimation/Metal 层异步合成与高 DPI 栅格化提示，
    /// 并保留系统毛玻璃的 GPU 合成；关闭时禁用层异步绘制并停用桌面卡片外阴影以节省 GPU 占用。
    @Published var gpuAccel: Bool
    private let store: AppAppearanceStore

    init(store: AppAppearanceStore = UserDefaults.standard) {
        self.store = store
        let rawStyle = (store.object(forKey: Self.keyStyle) as? String) ?? ""
        self.style = AppAppearanceStyle(rawValue: rawStyle) ?? .colorful
        let rawHex = (store.object(forKey: Self.keyAccent) as? String) ?? Self.defaultHex
        self.accentHex = AppAppearance.normalizeHex(rawHex) ?? Self.defaultHex
        let rawOp = (store.object(forKey: Self.keyOpacity) as? NSNumber)?.doubleValue ?? Self.maxOpacity
        self.opacity = AppAppearance.clampOpacity(rawOp)
        self.gpuAccel = (store.object(forKey: Self.keyGPUAccel) as? Bool) ?? true
    }

    func setGPUAccel(_ on: Bool) {
        guard gpuAccel != on else { return }
        gpuAccel = on
        store.set(on, forKey: Self.keyGPUAccel)
    }

    static func clampOpacity(_ v: Double) -> Double {
        guard v.isFinite else { return maxOpacity }
        return min(maxOpacity, max(minOpacity, v))
    }

    /// 接受 #RRGGBB / RRGGBB（忽略大小写与首尾空白），返回规范大写 #RRGGBB；非法返回 nil
    static func normalizeHex(_ raw: String) -> String? {
        var s = raw.trimmingCharacters(in: .whitespacesAndNewlines).uppercased()
        if s.hasPrefix("#") { s.removeFirst() }
        guard s.count == 6 else { return nil }
        let ok = s.unicodeScalars.allSatisfy { u in
            (u.value >= 48 && u.value <= 57) || (u.value >= 65 && u.value <= 70)
        }
        return ok ? "#" + s : nil
    }

    static func rgb(_ hex: String) -> (r: Double, g: Double, b: Double)? {
        guard let norm = normalizeHex(hex) else { return nil }
        let s = String(norm.dropFirst())
        guard let v = UInt32(s, radix: 16) else { return nil }
        return (Double((v >> 16) & 0xFF) / 255.0,
                Double((v >> 8) & 0xFF) / 255.0,
                Double(v & 0xFF) / 255.0)
    }

    private func shade(_ hex: String, _ factor: Double) -> Color {
        guard let c = Self.rgb(hex) else { return Color.white }
        return Color(red: c.r * factor, green: c.g * factor, blue: c.b * factor)
    }

    /// 全局颜色（主强调色 + 背景渐变基色）
    var accentColor: Color {
        guard let c = Self.rgb(accentHex) else { return Color.white }
        return Color(red: c.r, green: c.g, blue: c.b)
    }
    /// 渐变顶色：默认 #59ADC4 × 0.62 对齐旧版青蓝主题（原 cBgTop ≈ (0.13,0.42,0.48)）
    var topColor: Color { shade(accentHex, 0.62) }
    /// 渐变底色：默认 #59ADC4 × 0.34 对齐旧版深青底
    var bottomColor: Color { shade(accentHex, 0.34) }

    var cardFill: Color { Color.white.opacity(0.11 * opacity) }
    var cardStroke: Color { Color.white.opacity(0.20 * opacity) }
    var rowFill: Color { Color.white.opacity(0.09 * opacity) }

    func setStyle(_ s: AppAppearanceStyle) {
        guard style != s else { return }
        style = s
        store.set(s.rawValue, forKey: Self.keyStyle)
    }

    @discardableResult
    func setAccentHex(_ raw: String) -> Bool {
        guard let hex = Self.normalizeHex(raw) else { return false }
        guard accentHex != hex else { return true }
        accentHex = hex
        store.set(hex, forKey: Self.keyAccent)
        return true
    }

    /// 系统取色器返回的 Color → sRGB hex 并保存
    func setAccentColor(_ color: Color) {
        let ns = NSColor(color).usingColorSpace(.sRGB) ?? NSColor(color)
        guard let rgb = ns.usingColorSpace(.sRGB) else { return }
        let r = Int((min(1, max(0, rgb.redComponent)) * 255).rounded())
        let g = Int((min(1, max(0, rgb.greenComponent)) * 255).rounded())
        let b = Int((min(1, max(0, rgb.blueComponent)) * 255).rounded())
        setAccentHex(String(format: "#%02X%02X%02X", r, g, b))
    }

    /// 恢复默认颜色（不改模式与不透明度）
    func resetAccent() {
        if accentHex != Self.defaultHex {
            accentHex = Self.defaultHex
            store.set(Self.defaultHex, forKey: Self.keyAccent)
        }
    }

    /// 拖动中只更新内存，不写偏好（减少磁盘写入）
    func setOpacityLive(_ v: Double) {
        let c = Self.clampOpacity(v)
        if opacity != c { opacity = c }
    }

    /// 松手/提交时落盘一次
    func commitOpacity() {
        store.set(opacity, forKey: Self.keyOpacity)
    }
}

// MARK: - 背景视图（主窗口与桌面卡片共用）

/// 系统毛玻璃层；NSVisualEffectView 自身圆角，避免包层 opacity/clip 破坏 behindWindow 合成
struct GlassBackdrop: NSViewRepresentable {
    var cornerRadius: CGFloat = 0
    var alpha: CGFloat = 1

    func makeNSView(context: Context) -> NSVisualEffectView {
        let v = NSVisualEffectView()
        configure(v)
        return v
    }

    func updateNSView(_ v: NSVisualEffectView, context: Context) {
        configure(v)
    }

    private func configure(_ v: NSVisualEffectView) {
        v.material = .hudWindow
        v.blendingMode = .behindWindow
        v.state = .active
        v.isEmphasized = false
        v.appearance = NSAppearance(named: .darkAqua)
        v.wantsLayer = true
        v.alphaValue = alpha
        v.layer?.cornerRadius = cornerRadius
        v.layer?.masksToBounds = cornerRadius > 0
        let accel = AppAppearance.shared.gpuAccel
        v.layer?.drawsAsynchronously = accel
        v.layer?.contentsScale = NSScreen.main?.backingScaleFactor ?? 2.0
        v.autoresizingMask = [.width, .height]
    }
}

/// 统一给 SwiftUI 宿主视图设置 Metal/CoreAnimation 层加速提示；避免每帧重复栅格化。
func applyGpuAccel(to view: NSView?, gpuAccel: Bool) {
    guard let v = view else { return }
    v.wantsLayer = true
    let scale = NSScreen.main?.backingScaleFactor ?? 2.0
    v.layer?.contentsScale = scale
    v.layer?.drawsAsynchronously = gpuAccel
    v.layer?.rasterizationScale = scale
    // 实时数据视图不应缓存为静态位图，shouldRasterize 保持 false，由 GPU 合成层直接绘制
    v.layer?.shouldRasterize = false
}

func configureGpuHosting<V: View>(_ host: NSHostingView<V>, gpuAccel: Bool) {
    applyGpuAccel(to: host, gpuAccel: gpuAccel)
}

/// 外观背景：多彩=主题渐变；液态玻璃=系统毛玻璃+主题色调叠加；不透明度作用于背景层，不降低文字可读性
struct AppBackdrop: View {
    @ObservedObject private var appearance = AppAppearance.shared
    var cornerRadius: CGFloat = 18

    var body: some View {
        Group {
            if appearance.style == .glass {
                ZStack {
                    GlassBackdrop(cornerRadius: cornerRadius, alpha: CGFloat(appearance.opacity))
                    LinearGradient(colors: [appearance.topColor.opacity(0.55),
                                            appearance.bottomColor.opacity(0.72)],
                                   startPoint: .topLeading, endPoint: .bottomTrailing)
                        .opacity(appearance.opacity)
                        .clipShape(RoundedRectangle(cornerRadius: cornerRadius, style: .continuous))
                }
            } else {
                LinearGradient(colors: [appearance.topColor, appearance.bottomColor],
                               startPoint: .topLeading, endPoint: .bottomTrailing)
                    .opacity(appearance.opacity)
                    .clipShape(RoundedRectangle(cornerRadius: cornerRadius, style: .continuous))
            }
        }
        .allowsHitTesting(false)
    }
}
