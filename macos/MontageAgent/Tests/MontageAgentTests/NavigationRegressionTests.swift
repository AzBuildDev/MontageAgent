import XCTest
import Foundation
import SwiftUI
import AppKit
@testable import MontageAgent

/// 根侧边栏导航回归。
///
/// 修复前：根路由使用 `@State var selection: AppSection?` + `List(selection:)`，
/// 首次点击已选中的“仪表盘”会走 optional selection 的 nil/deselect 反馈路径，
/// 可能把根路由卡死在不确定状态。
///
/// 修复后：路由收敛到非可空、显式的纯状态 `AppNavigationState`，所有选择
/// 经 `select(_:)` 同步、幂等、无副作用地提交；根容器为固定双栏 HStack
/// （无 NavigationSplitView/NavigationStack/List(selection:)/sidebar toggle）。
/// 首项与启动默认均为“对话”（Claude Code 聊天入口）。本文件覆盖首标签
/// 重复点击与快速切换循环，并证明只有 `section` 状态改变，且真实挂载
/// 绘制时左侧栏与右侧 detail 都各自渲染出可见内容（默认聊天的标题与
/// 输入区均非空白）。渲染测试只使用 `ClaudeChatModel()` 默认实例，
/// 不依赖真实 Claude CLI 或任何脆弱 AX 断言。
final class NavigationRegressionTests: XCTestCase {

    // MARK: - 首标签（对话）重复点击

    /// 启动默认落在对话；重复点击对话必须幂等（不报告变化、不改状态）。
    func testRepeatedChatSelectionIsIdempotent() {
        var state = AppNavigationState()
        XCTAssertEqual(state.section, .chat, "启动时必须落在对话")

        XCTAssertFalse(state.select(.chat), "重复点击当前 section 不得报告变化")
        XCTAssertEqual(state.section, .chat)

        XCTAssertFalse(state.select(.chat))
        XCTAssertEqual(state.section, .chat)
    }

    /// 从 newRun 切回 chat 后再重复点击：切换生效一次，重复点击无变化。
    func testNewRunToChatThenRepeatIsIdempotent() {
        var state = AppNavigationState()
        XCTAssertTrue(state.select(.newRun))
        XCTAssertTrue(state.select(.chat), "跨 section 切换必须生效")

        let before = state
        XCTAssertFalse(state.select(.chat), "重复点击对话不得产生任何变化")
        XCTAssertEqual(state, before, "重复选择不得改变任何状态")
    }

    // MARK: - 快速切换循环

    /// 快速 chat/dashboard/runs/newRun/settings 循环：每次切换同步生效并收敛到末态。
    func testRapidSectionCycleIsSynchronousAndConverges() {
        var state = AppNavigationState()
        let sequence: [AppSection] = [.chat, .openMontage, .chat, .dashboard, .runs, .newRun, .settings]
        let changed = sequence.map { state.select($0) }

        XCTAssertEqual(state.section, .settings, "循环必须收敛到最后一个 section")
        XCTAssertEqual(changed, [false, true, true, true, true, true, true],
                       "首项是启动默认 section（对话）的重复点击，必须幂等；其余切换必须生效")
    }

    /// 快速循环中混入重复点击：重复项必须被去重，最终状态仍然收敛。
    func testRapidCycleWithRepeatsIsIdempotentAndConverges() {
        var state = AppNavigationState()
        let sequence: [AppSection] = [.newRun, .chat, .chat, .runs, .newRun, .settings, .settings, .chat]
        let changed = sequence.map { state.select($0) }

        XCTAssertEqual(changed, [true, true, false, true, true, true, false, true],
                       "重复点击必须被去重，切换必须逐次生效")
        XCTAssertEqual(state.section, .chat)

        XCTAssertFalse(state.select(.chat))
        XCTAssertEqual(state.section, .chat)
    }

    // MARK: - 只有 section 状态改变（无副作用）

    /// select 只改变 section 字段；重复选择保持整个状态完全相等。
    func testSelectOnlyMutatesSection() {
        let initial = AppNavigationState()
        var state = initial

        XCTAssertTrue(state.select(.runs))
        XCTAssertEqual(state.section, .runs)
        XCTAssertNotEqual(state, initial, "切换后只有 section 发生变化")
        XCTAssertEqual(state.section, .runs, "除 section 外没有其他状态可被改动")

        XCTAssertFalse(state.select(.runs))
        XCTAssertEqual(state.section, .runs)
    }

    // MARK: - AppSection 元数据（UI 与测试的唯一事实来源）

    /// 每个页面有明确的标题和图标，侧栏分组覆盖所有路由。
    /// 侧栏 UI 文案从这里派生，测试断言不得与之分叉。
    func testAppSectionMetadataIsCompleteAndUnique() {
        let sections = AppSection.allCases

        XCTAssertEqual(sections.count, 7, "侧栏包括 OpenMontage 工作台")
        XCTAssertEqual(sections, AppSection.allCases, "allCases 顺序必须确定（声明顺序）")

        XCTAssertEqual(
            sections.map(\.title),
            ["新片制作", "找素材", "制作项目", "运行状态", "任务记录", "手动建任务", "设置"],
            "title 元数据必须与 UI 文案一致"
        )
        XCTAssertEqual(Set(sections.map(\.title)).count, 7, "title 必须唯一")
        XCTAssertTrue(sections.allSatisfy { !$0.title.isEmpty }, "title 不得为空")

        XCTAssertEqual(
            sections.map(\.systemImage),
            ["bubble.left.and.bubble.right", "magnifyingglass", "rectangle.stack.badge.play", "rectangle.grid.2x2", "film.stack", "plus.circle", "gearshape"]
        )
        XCTAssertEqual(Set(sections.map(\.systemImage)).count, 7, "systemImage 必须唯一")
        XCTAssertTrue(sections.allSatisfy { !$0.systemImage.isEmpty }, "systemImage 不得为空")

        XCTAssertEqual(Set(sections.map(\.id)).count, 7, "Identifiable id 必须唯一")
        XCTAssertEqual(sections.first, .chat, "路由元数据的声明顺序必须稳定")
        let visibleSections = AppSection.creation + AppSection.tools + [.settings]
        XCTAssertEqual(visibleSections.count, sections.count)
        XCTAssertEqual(Set(visibleSections), Set(sections))
        XCTAssertEqual(AppSection.creation, [.chat, .openMontage, .retrieval])
    }

    // MARK: - 真实挂载与绘制（回归：根容器空白 bug）

    /// 在 MainActor 下真实创建 NSHostingView 并强制布局：
    /// 必须得到非零 frame，且 bitmap 的左侧栏区域与右侧 detail 区域
    /// 都各自包含非透明、非纯背景的内容（文本/图标/卡片），而不是只有
    /// 一侧贡献、另一侧空白/纯色。这是对“窗口/标题渲染但侧栏或
    /// 详情全空”的回归防护——纯状态测试无法覆盖真实渲染路径。
    /// 单独挂载制作项目页，验证顶部工具区和底部镜头区都绘制了内容。
    /// 使用 `ClaudeChatModel()` 与 `ClaudeAppRuntime()` 默认实例注入；不发送
    /// 消息，因此不会启动任何真实 Claude 进程。
    @MainActor
    func testContentViewMountsAndDrawsSidebarAndDetailContent() throws {
        let model = AppModel()
        let chatModel = ClaudeChatModel()
        let runtime = ClaudeAppRuntime()
        let hostingView = NSHostingView(rootView: ContentView(initialSection: .openMontage)
            .environmentObject(model)
            .environmentObject(chatModel)
            .environmentObject(runtime))
        let frame = NSRect(x: 0, y: 0, width: 1200, height: 800)
        let window = NSWindow(
            contentRect: frame,
            styleMask: [.titled, .closable, .resizable],
            backing: .buffered,
            defer: false
        )
        // 用用户报错截图中的深色外观验收；根容器必须自己
        // 绘制动态 window background，不能依赖测试宿主的透明底色。
        window.appearance = NSAppearance(named: .darkAqua)
        // hostingView 作为窗口内容容器的手动子视图：固定 frame 不受
        // 窗口服务器几何约束（headless/CI 下窗口可能被钳到最小尺寸），
        // 同时仍继承窗口的 darkAqua appearance；位图验收走离屏渲染，
        // 不依赖真实可见窗口或脆弱 AX。
        let container = NSView(frame: frame)
        window.contentView = container
        container.addSubview(hostingView)
        hostingView.autoresizingMask = []
        hostingView.frame = frame
        hostingView.needsLayout = true
        hostingView.layoutSubtreeIfNeeded()
        hostingView.needsDisplay = true
        hostingView.displayIfNeeded()
        RunLoop.current.run(until: Date().addingTimeInterval(0.05))
        defer {
            window.orderOut(nil)
            window.contentView = nil
        }

        XCTAssertFalse(hostingView.frame.isEmpty, "hosting view 必须被挂载并具有非零 frame")
        XCTAssertGreaterThan(hostingView.bounds.width, 600, "布局后的可见宽度必须非零且足以容纳双栏")
        XCTAssertGreaterThan(hostingView.bounds.height, 600, "布局后的可见高度必须非零且足以容纳双栏")
        XCTAssertFalse(hostingView.isHidden)

        guard let rep = hostingView.bitmapImageRepForCachingDisplay(in: hostingView.bounds) else {
            return XCTFail("无法为 hosting view 创建缓存 bitmap")
        }
        XCTAssertGreaterThan(rep.pixelsWide, 0, "bitmap 必须非空")
        XCTAssertGreaterThan(rep.pixelsHigh, 0, "bitmap 必须非空")

        hostingView.cacheDisplay(in: hostingView.bounds, to: rep)

        if let capturePath = ProcessInfo.processInfo.environment["MONTAGE_RENDER_CAPTURE_PATH"] {
            guard let png = rep.representation(using: .png, properties: [:]) else {
                return XCTFail("无法编码挂载视图的 PNG 验收图")
            }
            try png.write(to: URL(fileURLWithPath: capturePath), options: .atomic)
        }

        // 左侧项目区至少 188pt，采样避开分割线。
        let left = Self.analyzeRegion(in: rep, xRange: 0..<(rep.pixelsWide / 7), stride: 4)
        let right = Self.analyzeRegion(in: rep, xRange: (rep.pixelsWide * 2 / 5)..<rep.pixelsWide, stride: 4)

        XCTAssertGreaterThan(left.sampled, 0, "左侧栏采样网格必须覆盖到像素")
        XCTAssertGreaterThan(left.nonTransparent, 0, "左侧栏必须绘制出非全透明内容（标题/图标/按钮）")
        XCTAssertGreaterThan(left.nonBackground, 0, "左侧栏必须包含与背景不同的像素（标题/图标/按钮文本）")
        XCTAssertGreaterThan(left.distinctColors, 2, "左侧栏颜色必须具有多样性，而不是整块纯背景")

        XCTAssertGreaterThan(right.sampled, 0, "右侧 detail 采样网格必须覆盖到像素")
        XCTAssertGreaterThan(right.nonTransparent, 0, "右侧 detail 必须绘制出非全透明内容")
        XCTAssertGreaterThan(
            right.nonBackground,
            0,
            "右侧 detail 必须包含与背景不同的像素（聊天标题/状态/消息区/输入区），而不是空白"
        )
        XCTAssertGreaterThan(
            right.distinctColors,
            2,
            "右侧 detail 颜色必须具有多样性（标题 + 输入区/按钮），而不是整块纯色"
        )

        // 剪辑台的工具区和镜头顺序区必须有内容。
        let rightX = (rep.pixelsWide * 2 / 5)..<rep.pixelsWide
        let titleBand = Self.analyzeRegion(in: rep, xRange: rightX, yRange: 0..<(rep.pixelsHigh / 6), stride: 4)
        let inputBand = Self.analyzeRegion(in: rep, xRange: rightX, yRange: (rep.pixelsHigh * 3 / 4)..<rep.pixelsHigh, stride: 4)

        XCTAssertGreaterThan(titleBand.sampled, 0, "聊天标题条带采样网格必须覆盖到像素")
        XCTAssertGreaterThan(
            titleBand.nonBackground,
            0,
            "剪辑台顶部工具区必须有内容"
        )
        XCTAssertGreaterThan(inputBand.sampled, 0, "输入区条带采样网格必须覆盖到像素")
        XCTAssertGreaterThan(
            inputBand.nonBackground,
            0,
            "剪辑台底部镜头区必须有内容"
        )
    }

    // MARK: - 辅助

    /// 单个渲染区域的统计。
    private struct RenderRegionStats {
        var sampled = 0
        var nonTransparent = 0
        var nonBackground = 0
        var distinctColors = 0
    }

    /// 按网格采样指定 x/y 区域的全部行，统计：
    /// 非透明像素、非背景像素（与主背景色差异明显的像素）、以及颜色多样性。
    /// 主背景色取该区域出现最多的颜色；窗口背景/空白区域会收敛为单一主色，
    /// 文本、图标与卡片会贡献大量差异像素和额外颜色。
    private static func analyzeRegion(
        in rep: NSBitmapImageRep,
        xRange: Range<Int>,
        yRange: Range<Int>? = nil,
        stride: Int
    ) -> RenderRegionStats {
        var histogram: [UInt32: Int] = [:]
        var stats = RenderRegionStats()

        let yBounds = yRange ?? 0..<rep.pixelsHigh
        var x = max(0, xRange.lowerBound)
        while x < min(xRange.upperBound, rep.pixelsWide) {
            var y = max(0, yBounds.lowerBound)
            while y < min(yBounds.upperBound, rep.pixelsHigh) {
                guard let color = rep.colorAt(x: x, y: y)?.usingColorSpace(.deviceRGB) else {
                    y += stride
                    continue
                }
                let r = UInt8((color.redComponent * 255).rounded())
                let g = UInt8((color.greenComponent * 255).rounded())
                let b = UInt8((color.blueComponent * 255).rounded())
                let key = (UInt32(r) << 16) | (UInt32(g) << 8) | UInt32(b)
                histogram[key, default: 0] += 1
                stats.sampled += 1
                if color.alphaComponent > 0.02 {
                    stats.nonTransparent += 1
                }
                y += stride
            }
            x += stride
        }

        stats.distinctColors = histogram.count
        if let background = histogram.max(by: { $0.value < $1.value })?.key {
            let bgR = Int((background >> 16) & 0xFF)
            let bgG = Int((background >> 8) & 0xFF)
            let bgB = Int(background & 0xFF)
            for (key, count) in histogram {
                guard key != background else { continue }
                let r = Int((key >> 16) & 0xFF)
                let g = Int((key >> 8) & 0xFF)
                let b = Int(key & 0xFF)
                let delta = abs(r - bgR) + abs(g - bgG) + abs(b - bgB)
                if delta >= 12 {
                    stats.nonBackground += count
                }
            }
        }
        return stats
    }

}
