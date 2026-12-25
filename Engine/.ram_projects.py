#!/usr/bin/env python3
"""项目分区枚举 + 每日读写统计（供桌面控件逐项展示、点击打开分区）。

用法：
  .ram_projects.py --projects     输出全部项目分区 JSON（含今日读/写 MiB）
  .ram_projects.py --list         文本清单
  .ram_projects.py --open <id>    在 Finder 中打开对应分区

项目粒度：
  - Chrome 身份：共享卷 Default/<profile> 各自独立（本体/分身）
  - 社交卷：QQ 容器卷 + 每个 QQ 账号；每个微信身份卷（各账号独立挂载）
  - 应用目标：共享卷 Apps/<key>（每个纳管应用独立）
  - 编译/系统缓存：Go 编译缓存、CleanUp 缓存
"""
import argparse
import importlib.util
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
HOME = os.path.expanduser("~")
RAM_HOME = os.environ.get("WB_RAM_HOME", os.path.join(HOME, "Library", "Application Support", "RAMCacheManager"))
MNT = os.environ.get("WB_RAM_MNT", "/Volumes/ChromeRAMCache")
MAX_WALK_FILES = 30000
GROUP_ORDER = ("Chrome 身份", "QQ/微信", "应用", "编译缓存", "系统缓存")


def _load(name, filename):
    p = os.path.join(HERE, filename)
    if not os.path.isfile(p):
        return None
    spec = importlib.util.spec_from_file_location(name, p)
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    except Exception:
        return None
    return mod


def _learn():
    return _load("wb_proj_learn", ".ram_learn.py")


def _apps():
    return _load("wb_proj_apps", ".ram_apps.py")


def _social():
    return _load("wb_proj_social", ".ram_social.py")


def _ui_data():
    return _load("wb_proj_uidata", ".ram_ui_data.py")


def _io():
    return _load("wb_proj_io", ".ram_io.py")


def _walk(root):
    """返回 (files, bytes)；跳过 symlink，不跟随目录链接。"""
    files = 0
    size = 0
    if not root or os.path.islink(root) or not os.path.isdir(root):
        return 0, 0
    for dp, _, fns in os.walk(root, followlinks=False):
        for fn in fns:
            p = os.path.join(dp, fn)
            if os.path.islink(p) or not os.path.isfile(p):
                continue
            try:
                st = os.lstat(p)
            except OSError:
                continue
            files += 1
            size += st.st_size
            if files >= MAX_WALK_FILES:
                return files, size
    return files, size


def _mib(b):
    return round(b / 1048576.0, 2)


def _quota_state():
    learn = _learn()
    if not learn:
        return {}
    try:
        st = learn._json(learn.STATE, {})
        q = st.get("quota") if isinstance(st.get("quota"), dict) else {}
        sp = q.get("spaces") if isinstance(q.get("spaces"), dict) else {}
        return sp
    except Exception:
        return {}


def _profile_limit(spaces, prof):
    q = spaces.get("profile:" + prof)
    if isinstance(q, dict):
        for k in ("target_mib", "current_mib"):
            try:
                v = int(q.get(k, 0) or 0)
            except (TypeError, ValueError):
                v = 0
            if v > 0:
                return v
    return 0


def _project(pid, title, group, kind, path, used_mib, limit_mib, files,
             leaf=True, openable=True):
    return {
        "id": pid,
        "title": title,
        "group": group,
        "kind": kind,
        "path": path,
        "used_mib": round(float(used_mib), 2),
        "limit_mib": round(float(limit_mib or 0), 2),
        "files": int(files),
        "leaf": bool(leaf),
        "openable": bool(openable and os.path.isdir(path)),
    }


def _app_family(pid, title):
    low = (pid + " " + title).lower()
    if "qq" in low:
        return 0
    if "workbuddy" in low or "wb_" in low or "wb " in low:
        return 1
    if ("system" in pid or "帮助" in title or "微信输入法" in title or "地理" in title
            or "siri" in low or "pip" in low or "node" in low or "flutter" in low):
        return 2
    if "safari" in low or "webkit" in low:
        return 3
    if ("dev" in pid or "npm" in low or "gradle" in low or "xcode" in low
            or "adobe" in low or "wps" in low or "cargo" in low or "homebrew" in low
            or "pnpm" in low or "dotcache" in low):
        return 4
    return 5


def _project_sort_key(p):
    pid, group, title = p["id"], p["group"], p["title"]
    if group == "Chrome 身份":
        # 本体（Default）在前，其余分身按标题排序并相邻
        return (0, 0, 0 if pid == "chrome:Default" else 1, title)
    if group == "QQ/微信":
        if p.get("kind") == "qq":
            if pid.count(":") == 1:
                return (1, 0, 0, "")          # QQ 容器卷
            if pid.endswith(":_other"):
                return (1, 0, 1, "")          # 其后的卷内回收站/元数据
            return (1, 0, 2, title)           # 各 QQ 账号相邻
        return (1, 1, 0, title)               # 各微信身份卷相邻
    if group == "应用":
        return (2, _app_family(pid, title), title)
    if group == "编译缓存":
        return (3, 0, title)
    if group == "CleanUp 软件":
        return (5, 0, title)
    return (4, 0, title)


def projects(include_io=True):
    """枚举全部项目分区；leaf=False 的父级（容器卷）不参与 IO 统计，避免重复计数。"""
    out = []
    spaces = _quota_state()

    # 1) Chrome 身份（共享卷 Default/<profile>）
    base = os.path.join(MNT, "Default")
    profiles = []
    if os.path.isdir(base) and not os.path.islink(base):
        try:
            profiles = sorted(
                d for d in os.listdir(base)
                if not d.startswith(".") and os.path.isdir(os.path.join(base, d))
                and not os.path.islink(os.path.join(base, d)))
        except OSError:
            profiles = []
    for prof in profiles:
        # 身份分身数据一律留真实磁盘，不进内存盘、不展示到项目分区（防点击/清理误删）
        if prof.startswith("Ident-"):
            continue
        p = os.path.join(base, prof)
        files, size = _walk(p)
        title = "Chrome 本体" if prof == "Default" else "Chrome 分身 · " + prof
        out.append(_project("chrome:" + prof, title, "Chrome 身份", "chrome", p,
                            _mib(size), _profile_limit(spaces, prof), files))

    # 2) 社交卷：QQ 容器卷 + 账号；各微信身份卷
    social = _social()
    if social:
        try:
            for r in social.roots():
                mp = r["mount"]
                if not social.mounted(mp):
                    continue
                total, used = social.mounted_stats(mp)
                vol_files, _ = _walk(mp)
                accounts = []
                try:
                    for name in sorted(os.listdir(mp)):
                        if name.startswith("."):
                            continue
                        p = os.path.join(mp, name)
                        if os.path.isdir(p) and not os.path.islink(p):
                            accounts.append(name)
                except OSError:
                    accounts = []
                # 仅当存在多个账号时拆分子行；单账号卷本身即最细粒度
                split = len(accounts) > 1
                if r["kind"] == "qq":
                    vtitle = "QQ 容器卷"
                else:
                    suffix = r["key"].split("-", 1)[-1]
                    vtitle = "微信 · " + suffix
                out.append(_project("social:" + r["key"], vtitle, "QQ/微信",
                                    "qq" if r["kind"] == "qq" else "wechat",
                                    mp, used, total, vol_files, leaf=not split))
                if split:
                    acc_used = 0.0
                    for acc in accounts:
                        ap = os.path.join(mp, acc)
                        files, size = _walk(ap)
                        acc_used += _mib(size)
                        short = acc[-8:] if len(acc) > 8 else acc
                        atitle = ("QQ 账号 · " if r["kind"] == "qq" else "微信账号 · ") + short
                        out.append(_project("social:%s:%s" % (r["key"], acc), atitle,
                                            "QQ/微信",
                                            "qq" if r["kind"] == "qq" else "wechat",
                                            ap, _mib(size), 0, files, leaf=True))
                    residual = round(used - acc_used, 1)
                    if residual >= 1.0:
                        # 卷已用与账号目录合计的差值：卷内回收站 .Trashes（Finder 移入、
                        # 普通用户不可读）占大头，另含 HFS 元数据/已删仍打开文件等
                        out.append(_project("social:%s:_other" % r["key"],
                                            vtitle + " · 卷内回收站/元数据", "QQ/微信",
                                            "qq" if r["kind"] == "qq" else "wechat",
                                            mp, residual, 0, 0, leaf=False, openable=False))
        except Exception:
            pass

    # 3) 应用目标（共享卷 Apps/<key>）
    apps = _apps()
    ui = _ui_data()
    titles = getattr(ui, "TARGET_TITLES", {}) if ui else {}
    if apps:
        try:
            for t in apps.TARGETS:
                try:
                    if not apps.linked(t["src"], t["ram"]):
                        continue
                except Exception:
                    continue
                if not os.path.isdir(t["ram"]):
                    continue
                files, size = _walk(t["ram"])
                if files == 0:
                    continue
                title = titles.get(t["name"], t["name"])
                out.append(_project("app:" + t["key"], title, "应用", "app",
                                    t["ram"], _mib(size), int(t.get("max_mib") or 0),
                                    files))
            if os.path.isdir(apps.GO_CACHE_RAM):
                files, size = _walk(apps.GO_CACHE_RAM)
                if files > 0:
                    out.append(_project("gocache", "Go 编译缓存", "编译缓存", "compile",
                                        apps.GO_CACHE_RAM, _mib(size), 384, files))
        except Exception:
            pass

    # 4) CleanUp 缓存
    cup = os.path.join(MNT, "CleanUp", "Caches")
    if os.path.isdir(cup) and not os.path.islink(cup):
        files, size = _walk(cup)
        if files > 0:
            out.append(_project("cleanup", "CleanUp 缓存", "CleanUp 软件", "cache",
                                cup, _mib(size), 0, files))

    # 排序：同类型相邻（QQ 挨着 QQ、微信挨着微信、Chrome 各分身相邻、
    # 应用按 QQ/WorkBuddy/系统/浏览器/开发聚类），组内再按标题/占用排序
    out.sort(key=_project_sort_key)

    if include_io:
        io = _io()
        stats = {}
        if io:
            try:
                stats = io.today_all()
            except Exception:
                stats = {}
        for p in out:
            s = stats.get(p["id"], {}) if isinstance(stats, dict) else {}
            p["read_mib"] = round(float(s.get("read_mib", 0) or 0), 2)
            p["write_mib"] = round(float(s.get("write_mib", 0) or 0), 2)
    else:
        for p in out:
            p["read_mib"] = 0.0
            p["write_mib"] = 0.0
    return out


def io_roots():
    """仅返回 IO 统计需要的 leaf 根目录（不遍历文件、不算占用，供高频快照采样）。"""
    out = []
    base = os.path.join(MNT, "Default")
    if os.path.isdir(base) and not os.path.islink(base):
        try:
            profiles = sorted(
                d for d in os.listdir(base)
                if not d.startswith(".") and os.path.isdir(os.path.join(base, d))
                and not os.path.islink(os.path.join(base, d)))
        except OSError:
            profiles = []
        for prof in profiles:
            out.append({"id": "chrome:" + prof, "path": os.path.join(base, prof), "leaf": True})
    social = _social()
    if social:
        try:
            for r in social.roots():
                mp = r["mount"]
                if not social.mounted(mp):
                    continue
                try:
                    accounts = []
                    for name in sorted(os.listdir(mp)):
                        if name.startswith("."):
                            continue
                        p = os.path.join(mp, name)
                        if os.path.isdir(p) and not os.path.islink(p):
                            accounts.append(name)
                except OSError:
                    accounts = []
                if len(accounts) > 1:
                    for acc in accounts:
                        out.append({"id": "social:%s:%s" % (r["key"], acc),
                                    "path": os.path.join(mp, acc), "leaf": True})
                else:
                    out.append({"id": "social:" + r["key"], "path": mp, "leaf": True})
        except Exception:
            pass
    apps = _apps()
    if apps:
        try:
            for t in apps.TARGETS:
                try:
                    if not apps.linked(t["src"], t["ram"]):
                        continue
                except Exception:
                    continue
                if os.path.isdir(t["ram"]) and not os.path.islink(t["ram"]):
                    out.append({"id": "app:" + t["key"], "path": t["ram"], "leaf": True})
            if os.path.isdir(apps.GO_CACHE_RAM):
                out.append({"id": "gocache", "path": apps.GO_CACHE_RAM, "leaf": True})
        except Exception:
            pass
    cup = os.path.join(MNT, "CleanUp", "Caches")
    if os.path.isdir(cup) and not os.path.islink(cup):
        out.append({"id": "cleanup", "path": cup, "leaf": True})
    return out


def collect():
    ps = projects(include_io=True)
    # 卷总量只计每个卷一次：含多账号的父卷（social:key）计入，其账号/元数据子行不重复计入
    top = [p for p in ps if not (p["id"].startswith("social:") and p["id"].count(":") >= 2)]
    backing = {}
    total_io = {"read_mib": 0.0, "write_mib": 0.0}
    rate = {"read_mibps": 0.0, "write_mibps": 0.0}
    backing_rate = {"to_disk_mibps": 0.0, "from_disk_mibps": 0.0}
    io = _io()
    if io:
        # 与 --io 保持同一内核口径，避免控件 --projects 与 --io 交替覆盖导致总读写跳变
        kernel = {}
        if hasattr(io, "kernel_summary"):
            try:
                kernel = io.kernel_summary() or {}
            except Exception:
                kernel = {}
        if kernel.get("available"):
            total_io = {"read_mib": float(kernel.get("today_read_mib", 0) or 0),
                        "write_mib": float(kernel.get("today_write_mib", 0) or 0)}
            rate = {"read_mibps": float(kernel.get("read_rate_mibps", 0) or 0),
                    "write_mibps": float(kernel.get("write_rate_mibps", 0) or 0)}
        else:
            try:
                if hasattr(io, "total_today"):
                    total_io = io.total_today()
                else:
                    total_io = {
                        "read_mib": round(sum(float(p.get("read_mib", 0) or 0) for p in ps), 2),
                        "write_mib": round(sum(float(p.get("write_mib", 0) or 0) for p in ps), 2),
                    }
            except Exception:
                pass
            try:
                if hasattr(io, "rate"):
                    rate = io.rate()
            except Exception:
                pass
        try:
            if hasattr(io, "backing_today"):
                backing = io.backing_today()
            if hasattr(io, "backing_rate"):
                backing_rate = io.backing_rate()
        except Exception:
            backing = {}
    return {
        "updated": time.strftime("%F %T"),
        "projects": ps,
        "count": len(ps),
        "total_used_mib": round(sum(p["used_mib"] for p in top), 2),
        # 今日累计：来自全部项目历史统计（含已清理/已消失项目），清理缓存不会减少总量
        "today_read_mib": float(total_io.get("read_mib", 0.0) or 0.0),
        "today_write_mib": float(total_io.get("write_mib", 0.0) or 0.0),
        "today_read_rate_mibps": float(rate.get("read_mibps", 0.0) or 0.0),
        "today_write_rate_mibps": float(rate.get("write_mibps", 0.0) or 0.0),
        "backing_to_disk_mib": float(backing.get("to_disk_mib", 0.0) or 0.0),
        "backing_from_disk_mib": float(backing.get("from_disk_mib", 0.0) or 0.0),
        "backing_to_disk_rate_mibps": float(backing_rate.get("to_disk_mibps", 0.0) or 0.0),
        "backing_from_disk_rate_mibps": float(backing_rate.get("from_disk_mibps", 0.0) or 0.0),
    }


def find(pid):
    for p in projects(include_io=False):
        if p["id"] == pid:
            return p
    return None


def open_project(pid):
    p = find(pid)
    if not p or not p.get("openable"):
        return 2
    subprocess.run(["/usr/bin/open", p["path"]], check=False)
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--projects", action="store_true")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--open", default="")
    a = ap.parse_args()
    if a.open:
        return open_project(a.open)
    if a.list:
        d = collect()
        for p in d["projects"]:
            lim = ("/%.0fM" % p["limit_mib"]) if p["limit_mib"] > 0 else ""
            print("%-28s %7.1f%-7s 读%6.1fM 写%6.1fM  %s" % (
                p["title"][:28], p["used_mib"], lim, p["read_mib"], p["write_mib"],
                p["path"]))
        print("合计 %.1f MiB · 今日读 %.1f MiB · 今日写 %.1f MiB" % (
            d["total_used_mib"], d["today_read_mib"], d["today_write_mib"]))
        return 0
    print(json.dumps(collect(), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
