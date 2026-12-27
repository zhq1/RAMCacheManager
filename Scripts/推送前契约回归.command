#!/bin/bash
# 推送前轻量回归：只跑源码契约子集。
# 特点：只读源码/只读断言，不编译 Swift、不创建临时目录、不挂载内存盘、不写仓库文件。
# 用法：Scripts/推送前契约回归.command
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
export WB_RAM_CONTRACT_ONLY=1
export PYTHONDONTWRITEBYTECODE=1

echo "[1/3] Python 语法（内存编译，不落 __pycache__）"
python3 -B -W ignore - <<'PY'
from pathlib import Path
import sys

files = sorted(Path("Engine").glob(".ram_*.py")) + sorted(Path("Engine").glob(".test_*.py"))
if not files:
    raise SystemExit("未找到 Engine/.ram_*.py")
for p in files:
    compile(p.read_text(encoding="utf-8"), str(p), "exec")
print(f"PY_SYNTAX_OK files={len(files)}")
PY

echo "[2/3] Shell 语法（bash -n）"
for f in Scripts/*.sh Scripts/*.command; do
    [ -e "$f" ] || continue
    bash -n "$f"
done
echo "SH_SYNTAX_OK"

echo "[3/3] CI 合约自检 + UI 源码契约只读子集（Engine/.test_ram_ui.py）"
python3 -B -W ignore Engine/.test_ram_ci.py
python3 -B -W ignore - "$ROOT" <<'PY'
import importlib.util
import os
import sys
import unittest

root = sys.argv[1]
path = os.path.join(root, "Engine", ".test_ram_ui.py")
spec = importlib.util.spec_from_file_location("ram_ui_source_contract", path)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

# 仅包含：只读 read()/read_app() 与源码断言，无 Swift 编译、无子进程、无临时文件。
TESTS = [
    "TestRamUiContracts.test_u04_source_desktop_only_draggable_colorful",
    "TestRamUiContracts.test_u05_launchagent_plist",
    "TestRamUiContracts.test_u07_readme_documents_ui_and_research",
    "TestRamUiContracts.test_u14_theme_high_contrast_teal_cards",
    "TestIdentitySpaceContracts.test_u35_identity_and_plugin_ui_wiring",
    "TestAutoCleanContracts.test_u39_manual_and_auto_clean_ui_every_row",
    "TestPersistenceAndKeepAliveContracts.test_u40_window_close_reopen_and_manual_quit_only",
    "TestPersistenceAndKeepAliveContracts.test_u47_ui_wires_occupancy_three_flags_and_supervisor",
    "TestPersistenceAndKeepAliveContracts.test_u49_performance_wiring",
    "TestSmartCleanAndPerfContracts.test_u55_clean_all_estimate_shown",
    "TestSmartCleanAndPerfContracts.test_u67_daemon_cpu_throttling",
    "TestSmartCleanAndPerfContracts.test_u68_ui_cache_state_isolated_from_metrics",
    "TestUiResponsivenessContracts.test_u69_contentview_does_not_subscribe_model",
    "TestUiResponsivenessContracts.test_u70_cache_links_view_subscribes_only_cache",
    "TestUiResponsivenessContracts.test_u71_widget_subscribes_metrics_and_cache",
    "TestUiResponsivenessContracts.test_u72_settings_view_subscribes_settings_state",
    "TestUiResponsivenessContracts.test_u73_user_actions_use_separate_queue",
    "TestUiResponsivenessContracts.test_u74_optimistic_updates_before_helper",
    "TestUiResponsivenessContracts.test_u76_single_snapshot_refresh_deduplicated",
    "TestUiResponsivenessContracts.test_u77_module_cache_avoids_recompile",
    "TestScrollAndCleanupContracts.test_u78_row_views_do_not_subscribe_cache_state",
    "TestScrollAndCleanupContracts.test_u79_cache_scroll_uses_nstableview_virtual_list",
    "TestScrollAndCleanupContracts.test_u80_snapshot_preloaded_applies_synchronously",
    "TestScrollAndCleanupContracts.test_u81_project_flag_no_duplicate_reload",
    "TestVirtualTableAndDailyWrites.test_u90_virtual_table_datasource_covers_all_groups_and_rows",
    "TestVirtualTableAndDailyWrites.test_u91_every_row_displays_both_today_write_metrics",
    "TestVirtualTableAndDailyWrites.test_u92_table_row_controls_wired_every_action",
    "TestVirtualTableAndDailyWrites.test_u93_empty_loading_long_text_and_busy_guards",
    "TestVirtualTableAndDailyWrites.test_u94_all_pages_share_status_palette",
    "TestVirtualTableAndDailyWrites.test_u95_text_wrapping_and_window_size",
    "TestVirtualTableAndDailyWrites.test_u96_row_spacing_and_card_separation",
    "TestVirtualTableAndDailyWrites.test_u97_switch_vs_checkbox_distinction",
    "TestVirtualTableAndDailyWrites.test_u98_settings_and_cache_cards_all_styled",
    "TestSubfolderControlAndStatsAudit.test_u99_missing_source_dirs_hidden_by_default",
    "TestSubfolderControlAndStatsAudit.test_u100_high_contrast_custom_switch",
    "TestSubfolderControlAndStatsAudit.test_u101_purple_disk_orange_ram_and_mtime_disclosure",
    "TestSubfolderControlAndStatsAudit.test_u106_stats_sources_are_distinct_and_disclosed",
    "TestSubfolderControlAndStatsAudit.test_u109_click_project_or_subdir_opens_directory",
    "TestSubfolderControlAndStatsAudit.test_u110_every_existing_project_can_toggle_ram",
    "TestSubfolderControlAndStatsAudit.test_u111_ui_redesign_no_clipping_and_clear_hierarchy",
    "TestSubfolderControlAndStatsAudit.test_u112_partial_identity_shows_partial_badge_and_active_switch",
    "TestDailySmartUpdate.test_u125_all_visible_items_settable_and_restore_button_wired",
    "TestFolderDiscoveryAndRealMetrics.test_u130_settings_folder_list_ui_click_and_toggle",
    "TestFolderDiscoveryAndRealMetrics.test_u135_ui_explicit_directory_and_auto_grow_contract",
    "TestFolderDiscoveryAndRealMetrics.test_u139_cache_migration_skips_archive_copy_and_has_fail_backoff",
    "TestWriteAttributionSafetyAndLearning.test_u150_custom_folder_ui_controls_match_existing_row",
    "TestAppearanceCustomizationAndPerf.test_u153_appearance_settings_source_contract",
    "TestVramAcceleration.test_u155_vram_probe_switch_ui_and_hook_contracts",
    "TestVramAcceleration.test_u157_vram_telemetry_and_ramdisk_independence",
    "TestWidgetTopAndCopyAudit.test_u159_switch_on_off_distinguishable",
    "TestNightlySmartSubdivPortability.test_u161_vram_cross_restart_totals_and_progress_feedback",
    "TestNightlySmartSubdivPortability.test_u166_debug_switches_and_conversation_protection_contracts",
    "TestNightlySmartSubdivPortability.test_u174_proc_live_metric_picker_default_physical",
    "TestNightlySmartSubdivPortability.test_u175_detail_rows_are_realtime_rates_for_all_metrics",
    "TestNightlySmartSubdivPortability.test_u176_proc_live_window_guard_and_vram_totals_persistence",
    "TestNightlySmartSubdivPortability.test_u177_proc_live_calibrated_by_kernel_real_io",
    "TestNightlySmartSubdivPortability.test_u179_volatile_volume_mounted_on_first_ram_attach",
    "TestVirtualMemoryCards.test_v01_kernel_sources",
    "TestVirtualMemoryCards.test_v02_metrics_fields_assigned",
    "TestVirtualMemoryCards.test_v03_hero_card_display",
    "TestVirtualMemoryCards.test_v05_swap_rate_diff",
    "TestVirtualMemoryCards.test_v06_swap_top_real_source",
    "TestVirtualMemoryCards.test_v08_daily_stats_crash_safe_wal",
    "TestVirtualMemoryCards.test_v09_collect_volumes_parses_mount_paths_with_spaces",
]

suite = unittest.defaultTestLoader.loadTestsFromNames(TESTS, mod)
result = unittest.TextTestRunner(verbosity=2).run(suite)
print(f"SOURCE_CONTRACT_SUBSET total={result.testsRun} failures={len(result.failures)} errors={len(result.errors)}")
sys.exit(0 if result.wasSuccessful() else 1)
PY
