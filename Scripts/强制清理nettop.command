#!/bin/bash
# 兼容入口：功能已合并到 Scripts/内存盘.command nettop（保留桌面已有快捷方式可用）
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
exec "$REPO/Scripts/内存盘.command" nettop "$@"
