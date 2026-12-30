#!/usr/bin/env python3
"""开发缓存智能搜索（补充静态预设）。

静态 TARGETS 保证迁移引擎稳定；本模块按「工具自报路径 + 应用内置目录扫描」
动态发现真实开发缓存位置，避免 WorkBuddy 等应用使用内置/自定义路径时漏管。
结果缓存 1 小时（$RAM_HOME/logs/dev_discovered.json），只读不修改任何目录。
"""
import argparse
import json
import os
import plistlib
import re
import sys
import time

HOME = os.path.expanduser("~")
RAM_HOME = os.environ.get("WB_RAM_HOME",
                          os.path.join(HOME, "Library", "Application Support", "RAMCacheManager"))
CACHE_FILE = os.environ.get("WB_RAM_DEV_DISCOVER_CACHE",
                            os.path.join(RAM_HOME, "logs", "dev_discovered.json"))
TTL = int(os.environ.get("WB_RAM_DEV_DISCOVER_TTL", "300"))
APP_SCAN_ROOTS = ("/Applications", os.path.join(HOME, "Applications"))
DEV_APP_HINTS = ("workbuddy", "xcode", "cargo", "rust", "node", "python", "flutter",
                 "dart", "docker", "jetbrains", "pycharm", "vscode", "cursor", "trae",
                 "android", "gradle", "cocoapods", "pnpm", "npm", "bun")
CACHE_DIR_NAMES = {"cache", "caches", "_cacache", "store", "deriveddata", "puppeteer", "uv", "pub-cache"}
EXCLUDE_TOKENS = ("shared dictionary", "partitions", "guest profile", "system profile",
                  "google/chrome", "qq/", "wechat", "safari", "cookies", "local storage")


CATALOG = (
    # (分类, 软件, 常见候选目录, 验证命令/环境变量)
    ("浏览器", "Google Chrome", ("~/Library/Caches/Google/Chrome/Default/Cache",), ""),
    ("浏览器", "Chromium", ("~/Library/Caches/Chromium/Default/Cache",), ""),
    ("浏览器", "Microsoft Edge", ("~/Library/Caches/Microsoft Edge/Default/Cache",), ""),
    ("浏览器", "Mozilla Firefox", ("~/Library/Caches/Firefox/Profiles", "~/Library/Application Support/Firefox/Profiles"), ""),
    ("浏览器", "Brave", ("~/Library/Caches/BraveSoftware/Brave-Browser/Default/Cache",), ""),
    ("浏览器", "Arc", ("~/Library/Caches/Arc/Default/Cache",), ""),
    ("社交", "微信", ("~/Library/Containers/com.tencent.xinWeChat/Data/Library/Caches",), ""),
    ("社交", "QQ", ("~/Library/Containers/com.tencent.qq/Data/Library/Caches",), ""),
    ("社交", "Telegram", ("~/Library/Caches/TelegramDesktop", "~/Library/Group Containers/6N38VWS5BX.ru.keepcoder.Telegram"), ""),
    ("社交", "Discord", ("~/Library/Caches/com.discordapp.Discord",), ""),
    ("社交", "Slack", ("~/Library/Caches/com.tinyspeck.slackmacgap",), ""),
    ("社交", "飞书", ("~/Library/Containers/com.ss.lark.desktop.mac/Data/Library/Caches",), ""),
    ("社交", "钉钉", ("~/Library/Containers/com.dingtalk.mac/Data/Library/Caches",), ""),
    ("开发", "npm", ("~/.npm/_cacache",), "npm config get cache"),
    ("开发", "pnpm", ("~/Library/pnpm/store", "~/Library/Caches/pnpm"), "pnpm store path"),
    ("开发", "Yarn", ("~/Library/Caches/Yarn", "~/.yarn/cache"), "yarn cache dir"),
    ("开发", "Cargo", ("~/.cargo/registry",), ""),
    ("开发", "Go", ("~/go/pkg/mod/cache", "~/Library/Caches/go-build"), "go env GOMODCACHE"),
    ("开发", "Gradle", ("~/.gradle/caches",), "GRADLE_USER_HOME"),
    ("开发", "Maven", ("~/.m2/repository",), ""),
    ("开发", "CocoaPods", ("~/.cocoapods/repos", "~/Library/Caches/CocoaPods"), ""),
    ("开发", "uv", ("~/.cache/uv",), "uv cache dir"),
    ("开发", "pip", ("~/Library/Caches/pip",), "pip3 cache dir"),
    ("开发", "Poetry", ("~/Library/Caches/pypoetry",), ""),
    ("开发", "Dart / Flutter", ("~/.pub-cache", "~/Library/Caches/flutter_engine"), ""),
    ("开发", "Puppeteer", ("~/.cache/puppeteer",), "PUPPETEER_CACHE_DIR"),
    ("开发", "Playwright", ("~/Library/Caches/ms-playwright",), "PLAYWRIGHT_BROWSERS_PATH"),
    ("开发", "Homebrew", ("~/Library/Caches/Homebrew",), "HOMEBREW_CACHE"),
    ("开发", "Xcode", ("~/Library/Developer/Xcode/DerivedData",), ""),
    ("开发", "SwiftPM", ("~/Library/Caches/org.swift.swiftpm",), ""),
    ("开发", "Docker", ("~/Library/Containers/com.docker.docker/Data/vms",), ""),
    ("开发", "Bun", ("~/.bun/install/cache",), "BUN_INSTALL_CACHE_DIR"),
    ("开发", "CMake", ("~/Library/Caches/CMake",), ""),
    ("办公与媒体", "Adobe", ("~/Library/Application Support/Adobe/Common/Media Cache",), ""),
    ("办公与媒体", "WPS", ("~/Library/Caches/WPS Office",), ""),
    ("办公与媒体", "VS Code", ("~/Library/Caches/com.microsoft.VSCode",), ""),
    ("办公与媒体", "JetBrains", ("~/Library/Caches/JetBrains",), ""),
    ("办公与媒体", "Figma", ("~/Library/Caches/com.figma.Desktop",), ""),
    ("浏览器", "360极速浏览器", ("~/Library/Containers/com.qihoo.litebrowserx/Data/Library/Caches",), ""),
    ("浏览器", "360安全浏览器", ("~/Library/Application Support/360se/Cache",), ""),
    ("浏览器", "QQ浏览器", ("~/Library/Containers/com.tencent.qqbrowser/Data/Library/Caches",), ""),
    ("浏览器", "搜狗浏览器", ("~/Library/Application Support/Sogou/Cache",), ""),
    ("浏览器", "Opera", ("~/Library/Caches/com.operasoftware.Opera",), ""),
    ("浏览器", "Vivaldi", ("~/Library/Caches/com.vivaldi.Vivaldi",), ""),
    ("浏览器", "Yandex", ("~/Library/Caches/Yandex",), ""),
    ("浏览器", "DuckDuckGo", ("~/Library/Containers/com.duckduckgo.macos.browser/Data/Library/Caches",), ""),
    ("开发", "Android Studio", ("~/Library/Caches/Google/AndroidStudio",), ""),
    ("开发", "Raycast", ("~/Library/Caches/com.raycast.macos",), ""),
    ("办公与媒体", "CleanUp", ("~/Library/Caches/com.macpaw.CleanMyMac4",), ""),
    ("系统", "系统/输入法", ("~/Library/Caches/WeType", "~/Library/Caches/com.apple.helpd", "~/Library/Caches/GeoServices"), ""),
)

# 已安装应用缓存候选的通用语义提示（不绑定具体账号、厂商或本机应用清单）
BROWSER_HINTS = ("browser", "chrome", "firefox", "edge", "safari", "opera", "vivaldi",
                 "brave", "arc", "360", "sogou", "maxthon", "duckduckgo", "chromium", "浏览器")
CACHE_APP_HINTS = BROWSER_HINTS + (
    "jetbrains", "android studio", "xcode", "docker", "node", "python", "flutter",
    "dart", "cargo", "rust", "gradle", "maven", "cocoapods", "pnpm", "npm", "bun",
    "yarn", "uv", "pip", "vscode", "cursor", "trae", "figma", "wps", "adobe",
    "wetype", "cleanup", "cleanmymac", "workbuddy", "electron",
)
CANDIDATE_PROTECTED = ("cookie", "login", "keychain", "credential", "password",
                       "session", "preference", "account", "database", "wallet", "records")


def _safe_key(s):
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", str(s)).strip("._") or "app"


def installed_app_candidates(home=None, app_roots=None):
    """按已安装 .app 的 CFBundleIdentifier 推导标准缓存候选（含尚未产生缓存的观测项）。

    不创建任何目录、不修改系统、不绑定特定账号或应用；已存在目录标记 ready，
    尚未产生缓存的标记 observed，供 UI 展示与学习样本持续观察。
    """
    home = home or os.path.expanduser("~")
    roots = list(app_roots) if app_roots is not None else [
        "/Applications", os.path.join(home, "Applications")]
    out, seen = [], set()
    for root in roots:
        if not os.path.isdir(root):
            continue
        try:
            entries = sorted(os.listdir(root))
        except OSError:
            continue
        for entry in entries:
            if not entry.endswith(".app") or os.path.islink(os.path.join(root, entry)):
                continue
            plist = os.path.join(root, entry, "Contents", "Info.plist")
            try:
                with open(plist, "rb") as f:
                    meta = plistlib.load(f)
            except (OSError, ValueError, TypeError, plistlib.InvalidFileException):
                continue
            bid = str(meta.get("CFBundleIdentifier") or "")
            name = str(meta.get("CFBundleDisplayName") or meta.get("CFBundleName") or entry[:-4])
            low = (bid + " " + name + " " + entry).lower()
            interesting = any(h in low for h in CACHE_APP_HINTS)
            if not interesting:
                continue
            bare = _safe_key(bid.split(".")[-1] if bid else entry[:-4])
            rels = (
                "Library/Containers/%s/Data/Library/Caches" % bid,
                "Library/Containers/%s/Data/Library/Application Support/%s/Cache" % (bid, bid),
                "Library/Caches/%s" % bid,
                "Library/Caches/%s" % bare,
                "Library/Application Support/%s/Cache" % bid,
                "Library/Application Support/%s" % bid,
            )
            first_for_bid = True
            for rel in rels:
                if not bid or any(tok in rel.lower() for tok in CANDIDATE_PROTECTED):
                    continue
                p = os.path.join(home, rel)
                rp = os.path.realpath(p)
                if rp in seen:
                    first_for_bid = False
                    continue
                seen.add(rp)
                if not any(k in rel.lower() for k in ("cache", "store", "deriveddata", "_cacache")):
                    continue
                ready = os.path.isdir(p) and not os.path.islink(p)
                is_browser = any(h in low for h in BROWSER_HINTS)
                out.append({
                    "name": "dev/auto_app_" + _safe_key(bid or entry),
                    "title": name + " 缓存（已安装应用）",
                    "path": p, "source": "installed_app:" + bid,
                    "category": "浏览器" if is_browser else "开发",
                    "verified_by": ["installed_app"], "observed": True,
                    "ready": ready, "primary": first_for_bid, "size_mib": 0.0,
                })
                first_for_bid = False
    return out


def catalog():
    """只读输出常见软件缓存目录清单（本地不存在也列出，绝不创建目录/安装软件）。"""
    out = []
    for category, app, paths, hint in CATALOG:
        existing = [os.path.expanduser(p) for p in paths if os.path.exists(os.path.expanduser(p))]
        out.append({"category": category, "app": app, "paths": list(paths),
                    "exists": bool(existing), "present_paths": existing, "hint": hint})
    return out


def _config_paths():
    """只读解析工具配置文件与 go env，绝不执行工具命令（避免 npm 生成 _logs 等垃圾）。"""
    out = []
    specs = (
        ("npm", "~/.npmrc", "cache", "_cacache"),
        ("pnpm", "~/.npmrc", "store-dir", ""),
        ("pnpm", "~/.config/pnpm/rc", "store-dir", ""),
        ("uv", "~/.config/uv/uv.toml", "cache-dir", ""),
        ("go-mod", "~/Library/Application Support/go/env", "GOMODCACHE", ""),
        ("go-build", "~/Library/Application Support/go/env", "GOCACHE", ""),
        ("yarn", "~/.yarnrc", "cache-folder", ""),
    )
    for name, cfg_rel, key, sub in specs:
        cfg = os.path.expanduser(cfg_rel)
        if not os.path.isfile(cfg):
            continue
        try:
            for line in open(cfg, encoding="utf-8", errors="replace"):
                line = line.strip()
                if line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                if k.strip().lower() != key.lower():
                    continue
                p = os.path.normpath(os.path.expanduser(v.strip().strip('"\'')))
                if sub:
                    p = os.path.join(p, sub)
                if os.path.isdir(p) and p.startswith(HOME + os.sep):
                    out.append({"name": "dev/auto_" + name,
                                "title": name + " 缓存（配置发现）", "path": p,
                                "source": "config:" + cfg_rel, "category": "开发",
                                "verified_by": ["config:" + key]})
                break
        except OSError:
            continue
    return out


def _env_paths():
    out = []
    for category, app, paths, hint in CATALOG:
        if hint and not hint.startswith(("npm ", "pnpm ", "uv ", "pip3 ", "go ", "yarn ")):
            val = os.environ.get(hint)
            if val and os.path.isdir(val) and val.startswith(HOME + os.sep):
                out.append({"name": "dev/auto_env_" + app.lower().replace(" ", "_"),
                            "title": app + " 缓存（环境变量）", "path": val,
                            "source": "env:" + hint, "category": category,
                            "verified_by": ["env:" + hint]})
    return out


def _catalog_paths():
    out = []
    for category, app, paths, _ in CATALOG:
        if category not in ("开发", "办公与媒体"):
            continue
        for p in paths:
            full = os.path.expanduser(p)
            if os.path.isdir(full) and full.startswith(HOME + os.sep):
                out.append({"name": "dev/auto_known_" + app.lower().replace(" ", "_").replace("/", "_"),
                            "title": app + " 缓存（标准目录）", "path": full,
                            "source": "catalog:" + app, "category": category,
                            "verified_by": ["known_path"]})
    return out


def _app_internal_paths(limit=12):
    """扫描应用包/内置目录下的缓存子目录（限深 4，跳过敏感与系统目录）。"""
    out = []
    seen = set()
    skip = {"cookies", "local storage", "indexeddb", "preferences", "databases",
            "login data", "keychains", "node_modules"}
    scan_bases = list(APP_SCAN_ROOTS)
    support = os.path.join(HOME, "Library", "Application Support")
    if os.path.isdir(support):
        try:
            scan_bases.append([(os.path.join(support, d), d) for d in sorted(os.listdir(support))
                               if any(h in d.lower() for h in DEV_APP_HINTS)])
        except OSError:
            pass
    for base in scan_bases:
        if not isinstance(base, list) and not os.path.isdir(base):
            continue
        try:
            apps = (base if isinstance(base, list) else
                    [(os.path.join(base, d), d) for d in sorted(os.listdir(base))])
        except OSError:
            continue
        for root, app in apps:
            if len(out) >= limit:
                return out
            if not os.path.isdir(root) or os.path.islink(root):
                continue
            lowroot = root.lower()
            stack = [(root, 0)]
            while stack and len(out) < limit:
                cur, depth = stack.pop()
                if depth >= 4:
                    continue
                try:
                    entries = os.listdir(cur)
                except OSError:
                    continue
                for d in entries:
                    p = os.path.join(cur, d)
                    low = d.lower()
                    if low in skip or low.startswith("."):
                        continue
                    if any(tok in p.lower() for tok in EXCLUDE_TOKENS):
                        continue
                    if low in CACHE_DIR_NAMES and os.path.isdir(p) and not os.path.islink(p):
                        if p not in seen and p.startswith(HOME + os.sep):
                            seen.add(p)
                            out.append({"name": "dev/auto_app_" + app.replace(" ", "_").lower(),
                                        "title": app + " 内置缓存（智能发现）",
                                        "path": p, "source": "app:" + app,
                                        "category": "开发", "verified_by": ["app_bundle"]})
                    elif os.path.isdir(p) and not os.path.islink(p):
                        stack.append((p, depth + 1))
    return out


def discover(force=False, include_apps=True):
    now = time.time()
    if not force and os.path.isfile(CACHE_FILE):
        try:
            d = json.load(open(CACHE_FILE, encoding="utf-8"))
            if now - d.get("ts", 0) < TTL:
                return d.get("found", [])
        except Exception:
            pass
    found = []
    rp_index = {}      # realpath -> found 下标（按路径去重）
    name_index = {}    # name -> found 下标（按生成 key 去重，避免同 key 多次迁移）
    static = set()
    apps_py = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".ram_apps.py")
    if os.path.isfile(apps_py):
        import importlib.util
        try:
            sp = importlib.util.spec_from_file_location("wb_disc_apps", apps_py)
            m = importlib.util.module_from_spec(sp)
            sp.loader.exec_module(m)
            static = {os.path.realpath(t["src"]) for t in m.TARGETS}
        except Exception:
            pass
    observations = installed_app_candidates() if include_apps else []
    probes = _config_paths() + _env_paths() + _catalog_paths()
    if include_apps:
        probes += _app_internal_paths()
        probes += [x for x in observations if x.get("ready")]
    for item in probes:
        rp = os.path.realpath(item["path"])
        if rp in static or any(rp.startswith(s + os.sep) for s in static):
            continue
        name = item.get("name", "")
        evid = list(item.get("verified_by") or ["known_path"])
        conf = int(item.get("confidence") or len(evid))
        if rp in rp_index:
            prev = found[rp_index[rp]]
            merged = list(prev.get("verified_by") or [])
            for v in evid:
                if v not in merged:
                    merged.append(v)
            prev["verified_by"] = merged
            prev["confidence"] = max(int(prev.get("confidence") or 0), len(merged))
            continue
        if name in name_index:
            # 同 name 会生成同一迁移 key/dest：保留 confidence 更高者（相等保留先出现者），合并证据
            i = name_index[name]
            prev = found[i]
            merged = list(prev.get("verified_by") or [])
            for v in evid:
                if v not in merged:
                    merged.append(v)
            prev_conf = int(prev.get("confidence") or len(prev.get("verified_by") or []))
            if conf > prev_conf:
                new_item = dict(item)
                new_item["verified_by"] = merged
                new_item["confidence"] = max(conf, len(merged))
                found[i] = new_item
                rp_index.pop(os.path.realpath(prev["path"]), None)
                rp_index[rp] = i
            else:
                prev["verified_by"] = merged
                prev["confidence"] = max(prev_conf, len(merged))
            continue
        item["verified_by"] = evid
        item["confidence"] = max(conf, len(evid))
        rp_index[rp] = len(found)
        name_index[name] = len(found)
        found.append(item)
    try:
        os.makedirs(os.path.dirname(CACHE_FILE), exist_ok=True)
        tmp = CACHE_FILE + ".tmp.%d" % os.getpid()
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"ts": now, "found": found, "observations": observations},
                  f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, CACHE_FILE)
    except OSError:
        pass
    return found


def load_cached():
    """只读返回缓存的 found 列表（供 UI 与迁移引擎使用）。"""
    try:
        with open(CACHE_FILE, encoding="utf-8") as f:
            d = json.load(f)
        return d.get("found", []) if isinstance(d, dict) else []
    except (OSError, ValueError):
        return []


def load_observations():
    """只读返回已安装应用缓存候选观测（含未生成目录）。"""
    try:
        with open(CACHE_FILE, encoding="utf-8") as f:
            d = json.load(f)
        return d.get("observations", []) if isinstance(d, dict) else []
    except (OSError, ValueError):
        return []


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--refresh", action="store_true")
    p.add_argument("--no-apps", action="store_true")
    p.add_argument("--catalog", action="store_true")
    a = p.parse_args()
    print(json.dumps({"ok": True, "cache": CACHE_FILE,
                      "found": [] if a.catalog else discover(force=a.refresh, include_apps=not a.no_apps),
                      "catalog": catalog()},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
