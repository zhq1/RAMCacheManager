#!/bin/bash
# CI 完整回归脚本
# 默认：运行推送前只读子集未覆盖、需要真实子进程/Swift 编译/临时目录的三个完整契约用例：
#       u119（CLI+UI 每日智能更新设置）、u154（外观自检+列表惰性化）、u162（夜间门控+手动绕过）
# --full：按 GitHub Actions build.yml 约定运行 Engine/.test_*.py 全量回归 + 静态语法检查
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
unset WB_RAM_CONTRACT_ONLY || true
export PYTHONDONTWRITEBYTECODE=1

MODE="targeted"
case "${1:-}" in
    "") ;;
    --full) MODE="full" ;;
    -h|--help)
        sed -n '2,5p' "$0"
        exit 0
        ;;
    *)
        echo "未知参数: $1（支持 --full / --help）" >&2
        exit 2
        ;;
esac

run_syntax() {
    echo "[syntax] Python 内存编译 + Shell bash -n"
    python3 -B -W ignore - <<'PY'
from pathlib import Path
files = sorted(Path("Engine").glob(".ram_*.py")) + sorted(Path("Engine").glob(".test_*.py"))
if not files:
    raise SystemExit("未找到 Engine/.ram_*.py")
for p in files:
    compile(p.read_text(encoding="utf-8"), str(p), "exec")
print(f"PY_SYNTAX_OK files={len(files)}")
PY
    for f in Scripts/*.sh Scripts/*.command; do
        [ -e "$f" ] || continue
        bash -n "$f"
    done
    echo "SH_SYNTAX_OK"
}

if [ "$MODE" = "full" ]; then
    run_syntax
    echo "[full] Engine/.test_*.py 全量回归（等同 build.yml Run Python regression suite）"
    for f in Engine/.test_*.py; do
        echo "== $(basename "$f") =="
        (cd "$ROOT/Engine" && python3 -B "$(basename "$f")") || exit 1
    done
    echo "CI_FULL_REGRESSION_OK"
else
    run_syntax
    echo "[complete] u119 / u154 / u162 完整版（真实子进程、Swift 编译、临时目录，不跳过）"
    python3 -B -W ignore - "$ROOT" <<'PY'
import importlib.util
import os
import sys
import unittest

root = sys.argv[1]
path = os.path.join(root, "Engine", ".test_ram_ui.py")
spec = importlib.util.spec_from_file_location("ram_ui_complete_contract", path)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

TESTS = [
    "TestDailySmartUpdate.test_u119_cli_and_ui_settings_for_daily_smart_update",
    "TestAppearanceCustomizationAndPerf.test_u154_tab_switch_repaint_and_lazy_list_optimizations",
    "TestNightlySmartSubdivPortability.test_u162_nightly_smart_update_gate_and_manual_bypass",
]
suite = unittest.defaultTestLoader.loadTestsFromNames(TESTS, mod)
result = unittest.TextTestRunner(verbosity=2).run(suite)
print(f"CI_COMPLETE_CONTRACT_SUBSET total={result.testsRun} failures={len(result.failures)} errors={len(result.errors)}")
sys.exit(0 if result.wasSuccessful() else 1)
PY
fi
