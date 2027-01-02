#!/usr/bin/env python3
"""路径守卫：自动识别并修复指向已不存在卷的 /Volumes 死路径引用。

背景：RAM 盘/显存卷是易失挂载点，历史卷名（如 ChromeRAMCache）消失后，
shell rc / Go env 文件里残留的 `export GOCACHE=/Volumes/.../go-build` 会变成
"死路径"——IDE、后台进程读 Go env 文件时拿到不存在的缓存目录。

策略（保守优先，防止误伤）：
1. 扫描固定清单的 shell 配置 + Go env 文件，找出指向"未挂载卷"的路径型环境变量；
2. 白名单变量（GOCACHE/GOMODCACHE/GOTMPDIR，可用 WB_PATH_GUARD_AUTO_VARS 覆盖）
   自动改写到当前活着的托管卷目标（改前备份、原子替换、幂等）；
3. 白名单外的死路径只记录报告（path_guard.json），绝不自动改写；
4. 非 /Volumes 路径一律不碰。
"""
import glob
import json
import os
import re
import time

HOME = os.environ.get("WB_PATH_GUARD_HOME") or os.path.expanduser("~")
VRAM_MNT = (os.environ.get("WB_VRAM_MNT") or os.environ.get("WB_RAM_VRAM_MNT")
            or "/Volumes/RAMCacheVRAM")
RAM_MNT = os.environ.get("WB_RAM_MNT") or "/Volumes/RAMcache"
RAM_HOME = os.environ.get("WB_RAM_HOME",
                          os.path.join(HOME, "Library", "Application Support",
                                       "RAMCacheManager"))
STATUS_PATH = os.environ.get("WB_PATH_GUARD_STATUS",
                             os.path.join(RAM_HOME, "logs", "path_guard.json"))
GO_ENV_FILE = os.environ.get("WB_GO_ENV_FILE",
                             os.path.join(HOME, "Library", "Application Support",
                                          "go", "env"))
AUTO_VARS = set(filter(None, os.environ.get(
    "WB_PATH_GUARD_AUTO_VARS", "GOCACHE,GOMODCACHE,GOTMPDIR").split(",")))
BACKUP_KEEP = 3

# 匹配：[export ]VAR="path" / VAR='path' / VAR=path（覆盖 shell rc 与 go env 文件两种形态）
LINE_RE = re.compile(
    r'^(\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=)(["\']?)(/Volumes/[^\s"\']+)\3(\s*#.*)?$')


def shell_files(home=None):
    """按固定清单收集存在且为普通文件的 shell 配置 + Go env 文件。"""
    h = home or HOME
    names = (".zshrc", ".zprofile", ".zshenv", ".bashrc", ".bash_profile", ".profile")
    out = []
    for n in names:
        p = os.path.join(h, n)
        if os.path.isfile(p):
            out.append(p)
    if os.path.isfile(GO_ENV_FILE):
        out.append(GO_ENV_FILE)
    return out


def _mounted(vol):
    return os.path.ismount(os.path.join("/Volumes", vol))


def path_alive(path):
    """/Volumes/<卷>/... 是否指向已挂载卷；非 /Volumes 路径视为活（不归守卫管）。"""
    m = re.match(r"^/Volumes/([^/]+)(/.*)?$", path)
    if not m:
        return True
    return _mounted(m.group(1))


def _pick(cands):
    """从候选目标里挑第一个卷已挂载的；无则 None。"""
    for c in cands:
        if c and path_alive(c):
            return c
    return None


def managed_target(var):
    """按变量名给出当前活着的托管目标路径；找不到活着的目标返回 None。"""
    ov = os.environ.get("WB_RAM_" + var)
    if ov and path_alive(ov):
        return ov
    if var == "GOCACHE":
        return _pick([os.path.join(VRAM_MNT, "gocache-local"),
                      os.path.join(RAM_MNT, "Dev", "go-build")])
    if var == "GOMODCACHE":
        return _pick([os.path.join(VRAM_MNT, "gomod"),
                      os.path.join(RAM_MNT, "Dev", "gomod")])
    if var == "GOTMPDIR":
        return _pick([os.path.join(RAM_MNT, "Dev", "gotmp")])
    return None


def scan(paths=None):
    """返回死路径清单：[{file, lineno, var, path, auto}]；auto=是否可自动迁移。"""
    out = []
    for p in (paths if paths is not None else shell_files()):
        try:
            with open(p, encoding="utf-8", errors="replace") as f:
                lines = f.read().splitlines()
        except OSError:
            continue
        for i, line in enumerate(lines, 1):
            m = LINE_RE.match(line)
            if not m:
                continue
            var, path = m.group(2), m.group(4)
            if path_alive(path):
                continue
            out.append({"file": p, "lineno": i, "var": var, "path": path,
                        "auto": var in AUTO_VARS and managed_target(var) is not None})
    return out


def _backup(path):
    """带时间戳备份，保留最近 BACKUP_KEEP 份；失败返回 None（不阻塞修复）。"""
    try:
        bk = "%s.wb_pathbak.%s" % (path, time.strftime("%Y%m%d-%H%M%S"))
        with open(path, "rb") as src, open(bk, "wb") as dst:
            dst.write(src.read())
        olds = sorted(glob.glob(glob.escape(path) + ".wb_pathbak.*"))
        for old in olds[:-BACKUP_KEEP]:
            try:
                os.unlink(old)
            except OSError:
                pass
        return bk
    except OSError:
        return None


def _ensure_dir(path):
    """尽力创建目标目录（含叶子，如 gocache-local；目标卷活着才有意义）。"""
    try:
        if path and not os.path.isdir(path):
            os.makedirs(path, exist_ok=True)
        return True
    except OSError:
        return False


def fix(findings, dry_run=False):
    """按文件分组修复 auto 项；返回 (fixed, skipped, backups)。"""
    fixed, skipped, backups = [], [], []
    by_file = {}
    for fnd in findings:
        if not fnd.get("auto"):
            skipped.append(fnd)  # 白名单外：只报告，绝不改写
            continue
        by_file.setdefault(fnd["file"], []).append(fnd)
    for path, items in by_file.items():
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                lines = f.read().splitlines()
        except OSError:
            continue
        changed = False
        for fnd in items:
            tgt = managed_target(fnd["var"])
            if not tgt:
                skipped.append(fnd)
                continue
            idx = fnd["lineno"] - 1
            if idx >= len(lines) or fnd["path"] not in lines[idx]:
                skipped.append(fnd)
                continue
            if not dry_run:
                _ensure_dir(tgt)
            lines[idx] = lines[idx].replace(fnd["path"], tgt, 1)
            fixed.append({"file": path, "lineno": fnd["lineno"], "var": fnd["var"],
                          "old": fnd["path"], "new": tgt})
            changed = True
        if changed and not dry_run:
            bk = _backup(path)
            if bk:
                backups.append(bk)
            tmp = path + ".tmp.%d" % os.getpid()
            with open(tmp, "w", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
            os.replace(tmp, path)
    return fixed, skipped, backups


def _apps_go_cache_cleanup():
    """迁移到内存盘回退目标后立即收紧清理一次（延迟导入 apps，best-effort）。"""
    try:
        import importlib.util as _ilu
        p = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".ram_apps.py")
        sp = _ilu.spec_from_file_location("wb_apps_guardclean", p)
        m = _ilu.module_from_spec(sp)
        sp.loader.exec_module(m)
        return m._go_cache_cleanup()
    except Exception as e:
        return {"error": repr(e)}


def run_once(dry_run=False, home=None, apps_clean=None):
    """扫描+修复+回退清理+写状态，返回报告 dict。幂等：修复后重复运行为零动作。"""
    paths = shell_files(home)
    findings = scan(paths)
    fixed, skipped, backups = fix(findings, dry_run=dry_run) if findings else ([], [], [])
    rep = {"ts": time.time(), "dry_run": bool(dry_run),
           "scanned": paths, "dead": findings,
           "fixed": fixed, "skipped": skipped, "backups": backups}
    # 显存卷离线、GOCACHE 迁到内存盘回退目录时，立即做一次收紧清理，
    # 避免下次编译直接写爆共享内存盘（120s 守护快检接棒后续清理）。
    if not dry_run and fixed and any(
            f["var"] == "GOCACHE" and f["new"].startswith(RAM_MNT.rstrip("/") + "/")
            for f in fixed):
        cb = apps_clean if apps_clean is not None else _apps_go_cache_cleanup
        try:
            rep["fallback_clean"] = cb()
        except Exception as e:
            rep["fallback_clean"] = {"error": repr(e)}
    if not dry_run:
        try:
            os.makedirs(os.path.dirname(STATUS_PATH), exist_ok=True)
            tmp = STATUS_PATH + ".tmp.%d" % os.getpid()
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(rep, f, ensure_ascii=False)
            os.replace(tmp, STATUS_PATH)
        except OSError:
            pass
    return rep


def main():
    rep = run_once(dry_run=os.environ.get("WB_PATH_GUARD_DRY_RUN") == "1")
    print(json.dumps(rep, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main())
