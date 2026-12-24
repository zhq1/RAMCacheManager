# RAMCacheManager · 个人二改独立版

将内存盘能力从「WorkBuddy 多账户自动登录 / 浏览器链接拦截」中完全剥离，形成独立运行的 macOS 菜单栏软件。

## 上游署名与许可

- 基座项目：[talkcozy/RAMCacheManager](https://github.com/talkcozy/RAMCacheManager)（SwiftUI + XcodeGen，MIT License）
- 原作者：**TalkCozy**，Copyright (c) 2024 TalkCozy
- 许可证：`LICENSE`（保留原 MIT 声明，追加个人二改版权行）
- 上游原始文档：`UPSTREAM_README.md`、`UPSTREAM_README_CN.md`
- 个人二改：**zhq1**，Copyright (c) 2026 zhq1

## 二改定位

| 维度 | 上游基座 | 本独立版 |
|---|---|---|
| 定位 | 开发者构建缓存（npm/Cargo/Go） | 全应用写入降 SSD + 社交缓存/日志生命周期管理 |
| 卷 | 单卷 `/Volumes/RAMCache`，HFS+ 桌面可见 | 共享卷 + 5 个社交独立卷，按设备号 nobrowse/detach，无桌面孤儿图标 |
| 缓存 | 9 个预设，`.backup` 备份 | 微信/QQ 图片、视频、朋友圈、公众号、QQ 空间、Chrome 双树软链、编译/系统缓存；超限直删原缓存 |
| 生命周期 | 重启清空 | 日志 1h / 缓存 24h / 磁盘兜底 1 天 TTL；仅关机或手动回写 media |
| 指标 | 容量 + 已链数 | 物理盘 `ioreg` 内核累计读写、自适应速率、跨同日重启续接、EMA 平滑不闪 0 |
| 界面 | 独立 SwiftUI 窗口 | 桌面可拖动可缩放空间控件 + 设置页开关「显示桌面空间」+「重启面板」；合并进 SwiftUI 主 App |
| 解耦 | 不涉及账户 | 无账户登录、无默认浏览器拦截、无 Chrome 启动器；状态根目录独立 |

## 功能清单

1. 共享内存盘动态右调：`Scripts/chrome_ram_disk.sh` 按实时占用/峰值/可用内存与余量目标调档，扩容立即执行、收缩迟滞防抖，运行中跳过切盘并记录 `pending_resize`，退出边沿换链。
2. 社交卷与自愈：`Engine/.ram_social.py` 管理 5 个社交卷（`plan_targets` / `@appdata/` 映射 / `_ensure_cache_dirs` 断链自愈 / `rebalance` 只比 media 字节），空盘起步、直删原目录、不写 backing。
3. 多应用纳管与学习：`Engine/.ram_apps.py`、`Engine/.ram_learn.py`、`Engine/.ram_projects.py`、`Engine/.ram_blocks.py` 逐目标纳管可再生物理写入，Cookie/登录态/数据库/头像/聊天记录永不迁移。
4. Chrome 缓存：Application Support 侧与 `~/Library/Caches/Google/Chrome/Default` 双树软链；HUD/apps 退出边沿兜底 `ensure`；Chrome 扩展 1.3.1 读取 `127.0.0.1:18923/metrics`。
5. 指标与清理：`Engine/.ram_io.py` 物理盘内核口径与跨重启续接；`Engine/.ram_ui_data.py` 分组输出 26 项 / 约 186 MiB 可清理项，逐项点击直删并同步清理 backing。
6. 桌面空间控件合并进 SwiftUI 主 App：`Sources/App/RamMonitorCore.swift`（桌面面板、可拖动可缩放、同一指标源）+ `Sources/App/AppDelegate.swift`（菜单栏 + 主窗口 + 面板开关）+ `Sources/Views/ContentView.swift`（「状态」/「设置」页，设置页可开关「显示桌面空间」）。面板提供「清理全部缓存」按钮（带确认）与逐项点击直接删除，Cookie/登录态/数据库/头像与聊天记录永不列出。
7. 对照同类方案：`mount_tmpfs`（Linux tmpfs）、`SoftPerfect RAM Disk`、`TmpDisk`；本项目的动态右调与 `rebalance` 面向 macOS 应用缓存写入特征，保留磁盘兜底与关机回写。

## 目录结构

```
RAMCacheManager/
├─ Sources/                  # SwiftUI 主 App（桌面控件已合并）
│  ├─ App/{main,AppDelegate,RamMonitorCore}.swift
│  └─ Views/ContentView.swift
├─ Engine/                   # Python 引擎与 .test_*.py 回归套件
├─ Scripts/                  # 内存盘.command / chrome_ram_disk.sh / 安装.command / 桌面控件源码 / Chrome 扩展
├─ LaunchAgents/             # 8 个 launchd 模板（安装时替换 __REPO__/__HOME__/__APP__）
├─ Resources/                # 上游 AppIcon 资源
├─ LICENSE / UPSTREAM_*.md   # 上游许可与原始文档
└─ .github/workflows/        # CI 构建与 DMG 发布
```

## 安装与使用

1. `bash Scripts/安装.command`：构建 `RAMCacheManager.app`、写入 `~/Library/Application Support/RAMCacheManager/install_root`、安装 8 个 LaunchAgent、启动主 App。
2. 主 App 设置页开关「显示桌面空间」控制桌面控件显示/隐藏；菜单栏 `D` 快捷键同样可切换；「重启面板」一键恢复。
3. 命令行入口：`Scripts/内存盘.command`（`status|plan|ensure|clear|port|agent|ext|cleanup|apps|social|learn|ui|nettop`）。
4. 环境变量：`WB_RAM_HOME`（默认 `~/Library/Application Support/RAMCacheManager`）覆盖全部状态/日志/归档路径；`WB_RAM_REPO` 覆盖引擎定位。
5. 同机若仍运行旧账户登录项目的 `local.wb.*` 守护，须先停用，避免两套守护同时操作同一内存盘。

## 回归与未覆盖

- `Engine/.test_*.py` 共 10 套，覆盖引擎契约、编辑器/守护接线、容量决策、社交卷、UI 清理与 SwiftUI 编译自测。
- 未覆盖：真实重启后跨日续接、launchd 沙箱 bootstrap rc=5 环境下的登录自启、Chrome 重开后 `lsof` 复验、DMG 公证签名。
