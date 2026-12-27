# RAMCacheManager · 个人二改独立版（2.2.0）

面向 macOS 的**低真实磁盘写入 + 系统内存动态化 + 独显显存协同**管理软件：把可再生的应用缓存、社交缓存与低重要性日志迁入内存盘与独显显存，最大化减少物理 SSD 写入，同时保护会话、凭据、数据库与聊天记录等用户关键数据。

## 上游署名与许可

- 基座项目：[talkcozy/RAMCacheManager](https://github.com/talkcozy/RAMCacheManager)（SwiftUI + XcodeGen，MIT License）
- 原作者：**TalkCozy**，Copyright (c) 2024 TalkCozy
- 许可证：`LICENSE`（保留原 MIT 声明，追加个人二改版权行）
- 上游原始文档：`UPSTREAM_README.md`、`UPSTREAM_README_CN.md`
- 个人二改：**zhq1**，Copyright (c) 2026 zhq1

## 核心设计原则

1. **真实口径优先**：UI 主数字来自内核 `ioreg IOBlockStorageDriver` 的真实物理盘/内存盘块设备字节差分（排除 ram:// 虚拟盘，兼容中英文系统）；进程 `rusage` 逻辑写只作为「分软件活跃度/排名」参考，明确标注不冒充真实磁盘写。
2. **按当天统计**：显存仪表、内核读写累计、分软件归属、每日自动分析、调试日志都以本地日期为界；同一天重启保留、跨天自动归零。
3. **数据安全红线**：会话主体（如 `~/.workbuddy/projects`）、登录态/密钥/凭据/数据库、聊天记录、Cookie、头像与用户文档永不迁移、永不自动清理；日志轮转排除 `conversations/sessions/projects/workspace/auth/storage/...` 等保护段。
4. **低资源占用**：指标按 `MetricsState` / `SettingsState` / `CacheState` 三个独立发布源拆分；2s 内核刷新带死区发布；`.ram_apps.py` 与 `.ram_hud.py` 共用 `.ram_shared_metrics.py` 单次 statvfs/vm_stat/pgrep 采样（内存盘 runtime 交接，HUD 不再重复启动 df/vm_stat/pgrep，du 10s 缓存）；后台 helper 单次 `--ui-snapshot` 聚合；自产日志 3 天/16 MiB 上限与临时文件每小时自动清理。
5. **任意电脑可移植**：Python 解释器动态解析（`WB_RAM_PYTHON` > Homebrew/`/usr/local`/framework > 存在 CommandLineTools 时才用 `/usr/bin/python3`）；挂载点/状态目录均可通过 `WB_RAM_MNT`、`WB_RAM_VOLUME_NAME`、`WB_RAM_HOME` 覆盖；关机守卫为 x86_64+arm64 通用二进制。

## 功能总览

### 1. 内存盘与动态容量
- 共享卷（`/Volumes/ChromeRAMCache`）已登记进 `partition_index.json`（`kind=shared`），与程序卷同一套索引调度；动态右调/缩容由卷内实际数据量与文件 mtime 静默度决定（连续低占用 + 120s 无写入即内部复制降档），**不绑定 Chrome 或其它程序退出**。扩容即时执行，缩容迟滞防抖。
- 程序卷（QQ / WorkBuddy / Safari / System / Dev 等）各自独立 `ram://` 小卷，不足自动 +64 MiB、低载 64 MiB 对齐缩容、退出或持续空闲则落 backing 后卸载整卷释放真实内存；`System`/`Dev` 等无可靠进程判据的应用改用文件 mtime 活跃度 + 签名稳定判定，不依赖任何其它程序。`reconcile_links()` 以真实软链为准回写索引，防止外部重建造成索引漂移。
- 高频可变日志**独立卷** `WBVolatileLogs`（挂载到 `$RAM_HOME/WBVolatileLogs`，无需 `/Volumes` 写权限或 sudo）：`user_auto_*` 日志从共享卷迁出并原子切换软链，不纳入程序卷索引。
- 社交独立卷（微信多账户 / QQ）按设备号 `nobrowse`，按实际挂载容量计算高水位；按身份精确判定进程（一个微信在运行不阻塞其它已退出身份），已退出身份连续 3 轮低占用则回写 media 到 backing 并卸载整卷释放真实内存，再次运行自动恢复挂载。新挂载卷采用紧凑分配：`实际占用 + max(16 MiB, 25%)`，按 32 MiB 向上取整，下限 32 MiB（原为 64 MiB / 35% / 最小余量 32 MiB）；旧的大标称卷只在 0 活跃引用或身份退出后右调，绝不为省内存强行换运行中卷。
- 块分区智能调度（`Engine/.ram_blocks.py`）：`hdiutil` 设备号动态解析，不硬编码 `disk1`。
- 社交卷加载一致性修复：`is_linked` 同时认可相对与绝对 `.wx_ramdisk` 软链（修复状态/UI 显示 linked=0、关机回写与重挂回灌跳过全部已挂载目标）；`relink_ram_links` 统一写相对规范目标；`ram_settings._apply_manual_sub_precedence` 让手动子目录开关优先并归一跨月键，消除「UI 已开启、守护仍禁用」；UI 身份 `linked` 只统计实际存在且已启用的子目录、多微信身份运行态按身份精确判定；身份退出后 `relink_backing_targets` 把指向 backing 的托管软链安全回切内存盘；安装/启动/自动更新统一停用遗留独立 `local.wb.*` 守护（`retire_independent_agents`），保持主程序单一托管。
- **通用多分身/多账号智能发现与常驻加入（2026-12-27 11:54）**：`roots()` 改为「结构布局 + 应用家族」混合发现——扫描 `~/Library/Containers/*` 中任意拥有真实 `Data/Documents/xwechat_files` / `Data/Library/Application Support/QQ` 布局的容器（不要求标准 bundle 前缀，排除 `.share/.Extension/.Helper` 等辅助角色），并兼容官方/分身容器新装尚无数据的场景；实例 key 从真实 bundle 稳定派生，新增分身/账号无需改代码。`user_dirs()` 按目录结构识别账号（`wxid_*`/`nt_qq_*` 前缀 + `db_storage/msg/config` 或 `nt_data/nt_db` 结构），不绑定本机既有账号或固定账号前缀；`identity_running()` 只用动态 `bundle/data_root/mount` 做精确归属，移除硬编码 `com.tencent.xinWeChat`。生命周期改为「空闲常驻最小卷 + 内存感知预热」：`reclaim_idle_roots()` 退出后 3 轮低载默认缩到最小常驻（`WB_SOCIAL_IDLE_KEEP_MOUNTED=1`），不再反复整卷卸载导致卡片「0/2 未挂载」；仅内存门控不允许最小常驻时才卸载挂起（`WB_SOCIAL_IDLE_KEEP_MOUNTED=0` 恢复旧释放行为）。新增 `premount_roots()` 每 60s 对已启用但未运行的分身按最小容量预热挂载（受 `WB_SOCIAL_PREMOUNT_BUDGET_MIB` 与内存门控约束），内存恢复/应用启动自动重挂。托管软链修复扩展为全量扫描（含已关闭子目录）：`heal_dangling_links()`/`restore_disabled_targets()` 把残留 `.wx_ramdisk` 链还原为真实物理目录（0 悬空、开关真实生效、数据先复制后删链）；`prune_suspended()` 清理遗留/未知挂起键；UI 未挂载账户提示改为「待机（启动后自动挂载）」。
- **微块池化分片（DB sharding 思路，`Engine/.ram_partitions.py`）**：新增固定容量微块卷（`kind=micro`，默认 32 MiB，`WB_RAM_MICRO_BLOCK_MIB` 可调），按需创建且必须通过 `_growth_gate` 内存压力门控（活跃 swap/低可用内存拒绝建块）。大目录（默认 ≥32 MiB，`switch_app_volume` 超阈值自动走此路径，`--micro` 守护周期也会接管非共享卷上的静默大目标；任意目录可用 `pool-target --key --src` 显式分片）按 **Best-Fit Decreasing** 拆成多个分片散放到不同微块：目标原路径仅是一个指向“可见目录”的软链（位于锚点微块的 `_pool/<key>/_view`），可见目录里每个条目再软链到各自微块 `_store/<rel>` 的真实存储；单条目超过单块容量时自动降级为真实子目录容器并继续向下分层软链，应用始终通过原路径透明读取。复制后逐字节/逐条目校验，任一步失败完整回滚（原目录保留、新建微块卸载）；应用经可见路径删除文件后 `micro_balance` 自动 GC 孤立分片，高水位（默认 85%）把静默分片迁往其它微块或按门控建新块，低水位（默认 25%）/空块清空后整卷卸载归还物理内存；微块不参与整目录 `pool_rebalance`/`auto_scale`/`auto_balance`，避免破坏分片软链。`micro` / `micro-status` / `pool-target` 子命令可查看与手动触发。

### 2. 显存加速与独显冷日志分层（默认开启）
- **默认开启**「启用显存加速」与「显存优先」；双显卡 Mac 优先选择独立 GPU（非统一内存、非低功耗）缓冲；Metal 不可用时跳过分配且**不清空用户偏好**。
- 有界 Metal 热缓存（`VramAccelerator.swift`）：采用**分页 KV Cache 式页表**——固定 4 KiB 页、按需从空闲页表/新页分配、条目跨页由页表引用，删除/变长不再整段 `memmove`；缓冲区仍以 64 KiB 步进几何扩容。**Redis 式淘汰/TTL**：受保护热索引不可被淘汰，日志等可再生条目在页满时按 LRU 回收并复用空闲页，可选 TTL 过期自动失效；统计含页复用、LRU 淘汰、过期、页占用。上限 `min(显存工作集 25%, 512 MiB)`，单条默认 4 MiB，FNV-1a 校验，关闭即释放；零真实硬盘读写。今日累计 0.5s 节流落盘并 `synchronize`，异常强杀最多损失 0.5s；Swift/Python 共用文件锁，WAL 超过 1 MiB 原子压缩为每来源最新快照，避免全天追加到数十 MB。
- 缓存本程序可再生热索引（链接清单、项目分区、读写仪表、智能目录），并在 helper 短暂失效时从显存读回；每日累计读写按当天统计，跨重启与同开机内存盘重建均从 SSD 留档续接（单调保护，不因 runtime 丢失覆盖成小值）、跨天归零，可「重置今日仪表」。
- **用户历史数据保护**：CleanUp 的 `records`/`Menu`/`HTTPStorages` 含年度读写热力图与历史统计，属不可再生用户数据，**留在物理盘**；只有可再生的 `Caches` 软链到内存盘。Chrome 缓存空卷挂载时自动预建 `Default/Default` 并在 Chrome 退出边沿切回内存盘；`hdiutil attach` 偶发失败自动重试一次。主 App 启动时的 `ensure` 异步执行，不阻塞主线程与状态栏。
- **Chrome 缓存状态真实性与重复挂载防护（2026-12-27）**：`.ram_hud.py:_profile_ram_cache_dir()` 除校验软链目标落在内存盘外，还要求目标目录真实存在（`os.path.isdir`），卷被重建/遮蔽产生悬空链时如实报「磁盘缓存（未启用内存盘）」，不再假阳性；`Scripts/chrome_ram_disk.sh` 新增 `duplicate_mount_count`/`guard_duplicate_mounts`，在 `mount_ram`/`resize_ram` 入口检测同路径重复挂载并拒绝继续换卷/扩容（避免上层卷遮蔽下层缓存），不自动强拆被活跃进程引用的卷。
- **显存冷日志分层（`VramLogTier.swift`）**：把本程序管理的、30 分钟以上未改动的低重要性 `.log/.old.log` 用 LZFSE 压缩迁入独显显存，从内存盘删除原文件以释放系统内存；上限按显存余量自适应（32–128 MiB，默认 32 MiB，自动归档取 min(128 MiB, 工作集上限/4)），本次开机内可一键回读，重启随显存缓存自动丢弃；会话/凭据/数据库/活跃日志永不归档。
- 技术边界：macOS 无用户态显存文件系统，系统统一日志（`logd`）和其它应用自行写入的日志无法由第三方进程安全重定向；Apple Silicon 统一内存迁往显存也不省内存。CPU 读写显存经总线，实测小文件 Metal 往返 0.5–1 ms，故不把浏览器缓存或活跃日志塞进显存。

### 3. GPU 图像加速（默认开启）
- 「GPU 图像加速」开关启用 CoreAnimation/Metal 层异步合成（`drawsAsynchronously`）、高 DPI `contentsScale` 与桌面卡片阴影；关闭后改用轻量合成并移除阴影，适合 GPU 紧张场景，立即生效。
- 2s 内核刷新仅当累计变化 ≥0.05 MiB 或速率变化 ≥0.02 MiB/s 才发布，避免浮点抖动触发整棵 SwiftUI 树重绘。

### 4. 全系统单位自动升级
- 所有容量、读写量、速率统一 1024 进制自动升级：`B / KiB / MiB / GiB / TiB` 与 `B/s / KB/s / MB/s / GB/s / TB/s`；桌面卡片紧凑格式 `M / G / T`（如 `10237.5M → 10.0G`、`135/128M`）。Swift 与 Python 规则一致。

### 5. 读写计量、在线速率与兜底
- 状态页「读写」区分三类**真实块设备口径**：全机真实物理盘、全部内存卷、本系统内存盘⇄真实盘搬运，均显示今日累计 + 实时速率。
- 内核统计的跨日重启接续：`physical_kernel_sample` 在同日重启后按 SSD 15s 留档 + WAL `merge_max` 接续重启前当日累计（仅计 1 块真实物理 SSD，排除全部 `ram://` 媒体）；`kernel_sample` 跨日在 STATE 滞后时同样接续当日 WAL，且 `STATE.kernel.today_mib_r/w` 与 `today_r/w` 保持一致。与 CleanUp 的差异边界：CleanUp 的 `transfer` 是自有 2s 采样差分，遇采样缺口（如休眠）与重启时可能按自己的基线补算，而面板按内核累计 + 同日重启 carry；两者实时速率同源一致，今日累计允许因采样缺口/基线策略出现偏差。
- 高频日志降噪：`CACHE_HIGH_WATER` 仅释放 ≥0.1 MiB 时记录并按身份 600s 去抖；`LIVE_RESIZE_SKIP` 按身份 1800s 去抖；`PARTITION_SWITCH_FAIL` 连续失败按 300→600→1200→1800s 指数退避、成功清零；所有生产 `shutil.copytree` 逐实例跳过 `.TemporaryItems/.Trashes/.fseventsd`，避免 HFS 隐藏目录 `PermissionError`。
- 「分软件实时」卡片带下拉切换口径，**默认「真实硬盘读写」**（`ioreg` 物理 SSD 全机真实速率）。macOS 非 root 不提供按进程真实物理盘归属（`fs_usage -f diskio` 需 root），因此真实分类下分软件明细 = **内核 ioreg 真实总量 × 各应用 rusage 逻辑写占比**（按全部活动进程归一化，展示前 5 名），量级与真实盘一致、总和受内核真实总量约束，界面明确标注「按占比分摊，非按进程直接测量」；可切「内存盘读写」（使用 `ioreg ram://` 内存卷真实速率分摊）或「分软件逻辑读写」（原始 rusage 逻辑读写，活动监视器/CleanUp 同源，含页缓存与内存盘写，非真实物理盘写）。10s 精确窗口差分、零额外写盘、已排除系统/网卡后台守护与本程序自身采样开销，不做 EMA 平滑或人为削峰；选择持久化。`.ram_proc_io.py --live` 在无内存基线时继承当日持久快照并标注离线缺口。
- 程序关闭期间已退出进程无法由 `rusage` 归属：采样间隔 ≥600s 时以内核 `ioreg` 物理盘差分写入 `offline_unattributed` 作为**物理写兜底参考**，并输出 `gap_sec`/`coverage`，绝不伪造分软件归属。

### 6. 智能分析、目录细分与隐私搜索
- 每日自动统计：**00:00–01:00** 固定窗口优先；夜间关机/错过时改为全天「HID 空闲 ≥600s + load1 ≤max(0.6, 0.3×核数)」补执行；`smart_auto_state.json` 限制**每天最多自动 1 次**，手动「立即分析」不占配额且全程显示进度。
- WorkBuddy / Claude / Cursor / Codex / Trae / Gemini 等 AI 目录按 protect / session / log / cache / runtime / media / db 细分；凭据与数据库拒绝，会话只写回不自动清理不推荐，日志与缓存可轮转，运行时读多写少；非 AI 混合目录自动生成「子目录细分建议」。
- 「用途智能解析」（`Engine/.ram_purpose_intel.py`）：本地知识库与分类启发式优先（置信度 ≥0.85 不联网）；不确定时构造**匿名查询词**（仅应用名 + 中性目录语义 + 「是存放什么文件的？可以删除吗？会影响用户重要数据吗？」），断言禁止 HOME/用户名/绝对路径/UUID/hash；百度 / Bing / DuckDuckGo 三引擎降级、3s 超时、匿名查询词缓存 7 天，输出用途、可删性、风险与置信度。

### 7. 调试采集与残留清理
- 设置页「调试」卡片：`调试-系统重启`、`调试-关闭内存盘`，**默认关闭**，**不会自动重启系统**。打开后只留一个轻量采集进程（10s/次、1h 硬超时自动释放）；「关闭内存盘」模式先回写并卸载共享卷、停止其余守护只留采集；用户自行重启电脑或重启/关闭程序后停止采集并分析，生成当天追加报告，调试日志仅保留当天。
- 自产残留兜底（`Engine/.ram_self_clean.py`）：每小时检查，仅清理 `$RAM_HOME/logs`、`日志`、`调试日志` 中超过 3 天的普通日志、超过 1 天的 `.lock`、临时文件与 `Engine/__pycache__/*.pyc`，单目录上限 16 MiB；保护今日统计与交割状态文件；**绝不触碰用户数据**。

## 目录结构

```
RAMCacheManager/
├─ Sources/
│  ├─ App/{main,AppDelegate,RamMonitorCore,DaemonSupervisor,AppAppearance,VramAccelerator,VramLogTier}.swift
│  └─ Views/ContentView.swift
├─ Engine/                   # Python 引擎与 .test_*.py 回归套件（含 .ram_settings.py 配置中心）
├─ Scripts/                  # 内存盘.command / chrome_ram_disk.sh / 安装.command / 关机守卫 / Chrome 扩展
├─ LaunchAgents/             # 主程序保活与守护模板（__PY__ 解释器占位）
├─ Resources/                # AppIcon 资源 + daemon_manifest.json 守护清单
├─ LICENSE / UPSTREAM_*.md   # 上游许可与原始文档
└─ .github/workflows/        # CI 构建与 DMG 发布
```

## 安装与使用

1. `bash Scripts/安装.command`：通用二进制构建 `RAMCacheManager.app`、写入 `install_root`、停用旧独立守护（改名备份不删除）、仅安装主程序 LaunchAgent、启动主 App；7 个子守护由主程序统一托管。
2. 主 App 设置页开关「显示桌面空间」控制桌面控件显示/隐藏；菜单栏 `D` 快捷键同样可切换；「重启面板」一键恢复。桌面空间面板**可拖动、可缩放**，点击临时置顶、空闲约 8 秒回落；状态页提供「清理全部缓存」按钮。状态页顶部/底部与「设置 → 关于与署名」显示版本号与编译日期（构建时写入 `Info.plist` 的 `WBBuildDate`）。
3. 命令行入口：`Scripts/内存盘.command`（`status|plan|ensure|trim|volatile-switch|clear|port|agent|ext|cleanup|apps|social|learn|ui|nettop`）；`social rebalance` / `learn rebalance` 只读评估各卷目标容量与可回收物理内存。
4. 技术选型说明：macOS 无原生 `mount_tmpfs` 等价于 Linux tmpfs 的用户态命令；本程序用 `hdiutil` + `diskutil` 挂载 `ram://` 卷，不依赖 `SoftPerfect TmpDisk` 等第三方驱动。
5. 主要环境变量：`WB_RAM_HOME`（状态/日志/归档根）、`WB_RAM_MNT`、`WB_RAM_VOLUME_NAME`、`WB_RAM_PYTHON`、`WB_RAM_VOLATILE_MNT`、`WB_RAM_VOLATILE_LOG_MAX_MIB`、`WB_RAM_VOLATILE_LOG_MAX_AGE_HOURS`；微块池：`WB_RAM_MICRO_POOL=0|1`、`WB_RAM_MICRO_BLOCK_MIB`（默认 32）、`WB_RAM_MICRO_POOL_THRESHOLD_MIB`（默认 32）、`WB_RAM_MICRO_HIGH_WATER`（默认 0.85）、`WB_RAM_MICRO_LOW_WATER`（默认 0.25）、`WB_RAM_MICRO_MAX_BLOCKS`（默认 64）。
6. 同机若仍运行旧账户登录项目的 `local.wb.*` 守护，须先停用，避免两套守护操作同一内存盘；主程序 `DaemonSupervisor` 启动时按 `supervised_pids.json` 校验命令行后清理上次崩溃/更新遗留的子守护，防止重启后出现双份守护。

## 回归验证

- `Engine/.test_ram_ui.py`：191 个用例（含 U182 社交身份 linked 只统计实际存在且启用目录、安装脚本单一托管契约；含 Swift 编译自检、真实 Metal 往返、显存冷日志归档/回读、版本/编译日期、单位升级、显存统计主线程合并发布防死锁、GPU 开关、分软件实时口径下拉与精确窗口可读应用名、共享采样去重、调试采集、隐私搜索、可移植性契约、虚拟内存横排大字与真实内核数据展示 V01–V09）。
- 其余套件全量通过：`.test_ram_apps.py`(30)、`.test_ram_hud.py`(42)、`.test_ram_learn.py`(34)、`.test_ram_projects.py`(28，新增 P22b：STATE.kernel 的 today_mib_* 与 today_* 一致、跨日 0 点后当日 WAL 高点不回落)、`.test_ram_social.py`(62，按身份释放、0 悬空、在线换卷、复制失败保护与扫描截断保守判活跃；C36 社交卷创建/在线扩容内存门控与缩容/回滚放行；C37/C38 绝对 .wx_ramdisk 软链兼容及回写/回灌不跳过；C39 手动子目录开关优先于旧禁用表并归一跨月键；C40 身份退出后安全回切 backing 软链到内存盘；C41 任意容器/分身/新账号结构发现；C42/C43 禁用子目录悬空链还原物理目录与内存内容不丢；C44 空闲分身内存感知预热/预算门控；C45 未知挂起键清理与真实状态隔离；C14 动态身份识别不硬编码容器前缀；C15 空闲缩容常驻/内存紧张才卸载)、`.test_ram_writeback.py`(15)、`.test_ram_smart.py`(10)、`.test_ram_blocks.py`(8)、`.test_ram_new_features.py`(7)、`.test_ram_write_scan.py`(4)、`.test_ram_partitions.py`(73，统一索引调度、池化单次搬运防回迁振荡、活跃换页压力口径、重启自愈、借用归还、resize 复制/重挂失败回滚、创建阶段多区借调/静默 donor/小块合并活跃卷富余空间/紧凑归还/多目标借用安全/共享卷目标借用防振荡、创建/扩容内存压力门控 P01–P93；微块池化 P94–P103：大目录跨块分片与层层软链透明可读、门控拒建块、复制失败完整回滚、高水位迁出建新块、活跃分片不搬动、孤立分片 GC 与低水位整卷卸载、锚点卷重建按索引恢复可见软链、超阈值自动池化且幂等、超微块单文件拒绝/空目录池化、微块排除出通用整卷调度)、`.test_ram_discover.py`(6)、`.test_ram_proc_map.py`(9，完整 token、共享根、单身份未知进程与脚本误匹配 D01–D09；夹具统一使用 alpha/beta/bravo/gamma 占位身份)、`.test_ram_daily_stats.py`(8，WAL 短写、并发锁与有界压缩 S01–S08)、`.test_ram_self_clean.py`(6，根目录 tmp/compact、flock 未占用过期锁、未挂载 `__resize` 目录、符号链接越界保护、干跑/状态 S01–S06)。
- **统一多进程/多身份占用识别与 0 悬空不变量（`Engine/.ram_proc_map.py`）**：所有动态内存操作（分配、清理、回收、真实内存释放、跨卷调度）前按「身份/实例」精确判定进程归属。线索来自 `CFBundleIdentifier`、身份数据根、`.app` 可执行路径与账号 ID，动态扫描本机 `.app` 的 `Info.plist`，零硬编码本机别名；快照失败或存在未归属的同应用进程一律保守判运行中，禁止释放/卸载/切链。社交卷卸载/恢复严格执行 0 悬空不变量：卸载后托管软链回退物理 backing（无 backing 的 cache/log 建真实空目录），再次运行精确识别后重新挂载并切回内存盘；`suspended` 状态跨进程持久化，避免 CLI 与守护相互打架。
- **虚拟内存真实数据（横排大字三分组 + Swap 排行）**：内存盘卡片与左侧同规格横排展示三组——内存盘（已用/剩余/总计）、虚拟内存（Swap 已用、实时读/写速率、总量与压缩器占用）、真实物理内存（真实占用 `phys-avail`、内存盘占用、剩余可用）；底部横排为进程级 Swap 排行。Swap 速率来自 `host_statistics64(HOST_VM_INFO64)` 的 `Swapins/Swapouts` 累计页数 × 页大小 Δt 差分；排行来自 `proc_listpids`/`proc_pidinfo` 取 RSS Top 10 后逐个 `vmmap --summary` 解析 `TOTAL` 行 `SWAPPED` 实测（60s 低频后台采样），全部为真实内核值，非估算。
- 统一内存盘（程序只见固定路径，物理分块透明）：`Engine/.ram_partitions.py` 以 `partition_index.json` 为索引管理多块 `ram://` 分块，提供创建/卸载/在线扩容与缩容（`resize_volume` 新建→迁移→接管原挂载点）、RAM→RAM 复制迁移、跨卷借用与 `reconcile` 自动归还、自扩容（剩余 <16 MiB +64 MiB）与低负载缩容（使用率 <40% 且 ≥128 MiB，64 MiB 对齐）、`auto_balance` 跨区文件索引调度。**创建阶段多区借调**：`plan_creation_placement` 在新建/扩容前先填本卷余量，再借「自身目标静默且空闲」的其它卷（`_donor_candidates`），全借时不创建空卷；donor 余量紧张时 `reconcile` 为借用方按需创建紧凑自有卷并归还；`return_borrowed` 仅删除空壳目录，修复同应用多借用目标归还其一时误删兄弟目标的数据风险。自有卷新建按真实体积+预留向上 32 MiB 对齐，不再预占策略标称上限。所有 `.ram_apps.py` 托管应用分组（QQ / WorkBuddy / Safari / System / Dev）均自动生成独立卷策略；运行中绝不触碰活目录，退出边沿自动切至程序卷并刷新 Finder 逻辑入口，任何程序卷独立伸缩、不依赖其它程序退出。独立可变日志卷（如 `~/.workbuddy/logs`）自带轮转，不参与程序卷切换。
- **重启自愈与空闲彻底回收**：`heal_missing_volumes` + `ensure_target_dirs` 在开机后自动按索引重建所有 active 卷并补建卷内目录，消除悬空软链（writeback 目标从 backing 回灌）；`auto_reclaim` 在应用退出且连续 3 轮（90s）使用率 <5% 时把目标落回 backing 并卸载整卷，真正释放真实内存，下次该应用运行并退出时自动扩回（防振荡）。
- Finder 统一入口 `~/内存盘分卷`：按程序聚合（Chrome / CleanUp / Dev / QQ / Safari / System / WorkBuddy 等）并递归展开发现到的多身份（如 `wxid_*` / `nt_qq_*` / Chrome profile），每个程序目录内逐项软链指向当前真实落点；物理块变化对用户透明，状态页「内存盘 · 程序卷」同步展示逻辑入口、身份数与内部物理分块诊断。
- **通用识别判断引擎（`Engine/.ram_discover.py`）**：不绑定本机、不硬编码应用清单。扫描 `~/Library/Containers` / `Application Support` / `Caches` / `HTTPStorages` / `Documents` / `~/.config` 等标准根，递归识别任意层级账号目录与 profile 索引（`Local State` / `profiles.json`），0/1/N 个安装与多身份自动适配；`classify_path()` 以通用保护语义（凭据/会话/数据库/历史）优先 + 缓存/日志语义判定可纳管目录，语义不明一律保守留物理盘。CLI：`python3 -B Engine/.ram_discover.py --scan|--plan|--classify <path>`。
- **身份匹配与换卷安全加固**：进程线索按完整 token 匹配，`tang` 不命中 `tang2`；多身份共享数据根只作为保守阻塞证据，不冒充身份归属；单身份遇到未归属同应用进程同样禁止释放；`shell -c` 脚本文本不冒充应用进程。分区与社交卷换卷均严格传播复制错误，任何文件复制失败都不得卸载旧卷；新卷重挂失败优先回挂旧卷，社交 media 回写逐目标校验，禁止用总字节相等掩盖单目录缺失。
- `swiftc -typecheck -framework Cocoa -framework SwiftUI Sources/App/*.swift Sources/Views/*.swift` 与 `bash -n Scripts/chrome_ram_disk.sh` 通过。
- GitHub Actions：`.github/workflows/build.yml` 使用同账号可用的 `macos-latest` 跑全量回归+通用 App 构建/DMG/产物上传（原 `macos-14` 被 GitHub 标注 `configuration 'macos-14-arm64-us-default' is not supported`，导致所有推送运行 1 秒内零步骤 cancelled）；另设 `ubuntu-latest` 契约任务执行 Python 语法编译与脚本 `bash -n`；`retry-macos.yml` 严格按作业注解判定，仅重试「未获取运行器/容量不足」且无步骤、无 runner 的失败作业（拒绝手动取消、配置不支持、已执行失败），最多 4 次。推送前可跑 `Scripts/推送前契约回归.command`（只读源码契约子集 64 项 + Python 内存编译 + 脚本 `bash -n` + CI 合约自检，不编译 Swift/不写仓库），本机约 2 秒；完整回归可跑 `Scripts/CI完整回归.command`（默认完整执行 u119/u154/u162 真实子进程/临时目录/Swift 自检三条，`--full` 按 build.yml 跑全部 `Engine/.test_*.py`）；RamUiTestBase 每个测试类独立编译 Swift 并在该类结束时清理临时目录（无残留）；`.test_ram_ci.py`(7) 守卫重试规则与两个脚本不被放宽。
- 未覆盖/环境限制：第二台 Mac 与英文系统实机安装、真实整夜跨午夜运行、真实系统重启交割（按新设计不自动重启，需用户自行触发后查看当天调试报告）、DMG 公证签名；预热挂载会使每个空闲且已启用的社交身份常驻最小 32MiB 卷（4 微信 + QQ 约 160MiB），默认受内存门控与每轮预算限制，内存紧张时自动跳过/卸载；真正多账户并发大媒体写入下的自动扩容仍受 0 活跃引用在线换卷条件限制（运行中主要依靠高水位清理与退出后缩容/回灌）；当前 WorkBuddy 运行环境的 `launchctl bootstrap gui/<uid>` 对最小探针也返回 EIO 5，无法在本会话验证登录项真正由 launchd 拉起（`~/Library/LaunchAgents/local.wb.ram-monitor.plist` 已生成且 `plutil -lint` 通过、未禁用，正常登录会话会由 launchd 加载；当前用 `open -g` 启动主 App）。
