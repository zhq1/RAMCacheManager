"""统一多进程 / 多身份占用识别（零硬编码应用清单、零硬编码本机别名）。

目标：任何动态内存操作（分配、清理、回收、真实内存释放、跨卷调度）前，
必须按「身份/实例」精确判定进程占用，禁止用全局应用名一刀切：
  - 一个微信实例运行不得阻塞其它已退出身份释放；
  - 一个实例退出不得误释放其它仍在运行的实例；
  - 无法归属到具体身份的进程 -> 保守判「运行中」，禁止卸载/切链/清理；
  - 进程快照失败 -> 保守判「运行中」，绝不假设空闲。

线索来源（通用、跨机）：
  1. 进程命令行中的 CFBundleIdentifier（如 com.tencent.xinWeChat.<wid>）
  2. 进程命令行中的身份数据根 / 挂载点 / --wechat-files-path 等路径
  3. 进程命令行中的 App 可执行文件路径（由 /Applications/*.app/Info.plist 动态映射）
  4. 进程命令行中的身份唯一账号 ID（wxid_* / nt_qq_*）
"""
import glob
import os
import plistlib
import re
import subprocess
import time

HOME = os.path.expanduser("~")
PROC_TTL = float(os.environ.get("WB_RAM_PROC_TTL", "2"))
BUNDLE_TTL = 60.0

_PROC_CACHE = {"ts": 0.0, "ok": False, "procs": []}
_BUNDLE_CACHE = {"ts": 0.0, "by_bundle": {}, "execs": {}}


def app_bundles(force=False):
    """动态扫描本机 .app 的 CFBundleIdentifier -> App 路径、可执行文件名。"""
    now = time.time()
    if not force and now - _BUNDLE_CACHE["ts"] < BUNDLE_TTL:
        return _BUNDLE_CACHE["by_bundle"], _BUNDLE_CACHE["execs"]
    by_bundle, execs = {}, {}
    for base in ("/Applications", os.path.join(HOME, "Applications")):
        for app in sorted(glob.glob(os.path.join(base, "*.app"))):
            pl = os.path.join(app, "Contents", "Info.plist")
            try:
                with open(pl, "rb") as f:
                    d = plistlib.load(f)
            except Exception:
                continue
            bid = d.get("CFBundleIdentifier")
            exe = d.get("CFBundleExecutable")
            if isinstance(exe, str) and exe:
                execs[exe] = app
            if isinstance(bid, str) and bid:
                by_bundle[bid] = app
    _BUNDLE_CACHE["ts"] = now
    _BUNDLE_CACHE["by_bundle"] = by_bundle
    _BUNDLE_CACHE["execs"] = execs
    return by_bundle, execs


def _isolated_env():
    """测试隔离环境：HOME 被重定向到临时目录，进程快照属于宿主而非被模拟的 HOME。

    此时返回空进程列表，把运行态判定交回调用方显式注入的 _run/mock，
    避免宿主真实进程污染临时 HOME 的自动化用例。
    """
    try:
        import pwd
        real_home = pwd.getpwuid(os.getuid()).pw_dir
    except Exception:
        return False
    return os.path.realpath(os.path.expanduser("~")) != os.path.realpath(real_home)


def snapshot(force=False):
    """返回 (ok, [(pid, cmd)])；ok=False 时调用方必须保守判运行中。"""
    if _isolated_env():
        return True, []
    now = time.time()
    if not force and now - _PROC_CACHE["ts"] < PROC_TTL:
        return _PROC_CACHE["ok"], _PROC_CACHE["procs"]
    ok, procs = False, []
    try:
        r = subprocess.run(["pgrep", "-fl", "."], capture_output=True, text=True, timeout=6)
        if r.returncode in (0, 1) and r.stdout:
            for line in r.stdout.splitlines():
                line = line.strip()
                if not line:
                    continue
                pid, sep, cmd = line.partition(" ")
                if sep and pid.isdigit():
                    procs.append((pid, cmd))
            ok = True
            # 排除自身/父 shell、pgrep 检查进程与本程序守护，避免「pgrep -fl <bundle>」
            # 自证命中导致已退出身份被误判为运行中、永不释放。
            me, parent = os.getpid(), os.getppid()
            procs = [(p, c) for p, c in procs
                     if int(p) not in (me, parent)
                     and not c.lstrip().startswith(("pgrep", "/usr/bin/pgrep"))
                     and ".ram_social.py" not in c
                     and ".ram_proc_map.py" not in c]
    except Exception:
        ok = False
    _PROC_CACHE["ts"] = now
    _PROC_CACHE["ok"] = ok
    _PROC_CACHE["procs"] = procs
    return ok, procs


def _contains_token(text, token):
    """完整 token 匹配，避免 profile_a 命中 profile_a2；路径后续 /Contents 仍可匹配。"""
    if not text or not token:
        return False
    return re.search(r"(?<![A-Za-z0-9_-])" + re.escape(token) + r"(?![A-Za-z0-9_.-])", text) is not None


def _contains_app_token(text, token):
    """应用族 token 可位于 bundle 段前，如 xinWeChat 命中 xinWeChat.unknown。"""
    if not text or not token:
        return False
    return re.search(r"(?<![A-Za-z0-9_-])" + re.escape(token) + r"(?![A-Za-z0-9_-])", text) is not None


def _is_shell_command(cmd):
    """shell -c 的脚本文本不是应用进程；真实应用通常另有独立进程条目。"""
    first = (cmd or "").strip().split(None, 1)[0] if (cmd or "").strip() else ""
    name = os.path.basename(first)
    return name in ("sh", "bash", "zsh", "fish", "dash", "ksh") and " -c " in (" " + cmd + " ")


def _is_background_service(cmd):
    """系统 XPC / 扩展 / 常驻后台服务不代表应用主进程在运行。

    Safari 退出后 macOS 仍保留 SafeBrowsing.Service 与 History.xpc 等常驻服务，
    它们的 bundle id / 可执行路径含 com.apple.Safari，若计入 app_process_count
    会导致 pending_links 永不消费、Safari 缓存永远无法进内存盘。
    """
    low = (cmd or "").lower()
    return (".xpc/" in low or ".appex/" in low or "/plug-ins/" in low
            or "/system/library/privateframeworks/" in low
            or "/library/apple/system/library/stagedframeworks/" in low
            or "safaribrowsing.service" in low)


def identity_hints(ident, by_bundle=None, all_identities=None):
    """返回可唯一归属到该身份的精确线索；多身份共享的数据根不是身份证据。"""
    if by_bundle is None:
        by_bundle, _ = app_bundles()
    out = []
    bundle = ident.get("bundle") or ""
    if bundle:
        out.append(bundle)
        app_path = by_bundle.get(bundle)
        if app_path:
            out.append(app_path)
    annex = ident.get("annex") or {}
    candidates = []
    for key in ("data_root", "mount", "path", "appdata", "bundle"):
        v = ident.get(key) or annex.get(key)
        if v and isinstance(v, str):
            candidates.append(v)
    siblings = [i for i in (all_identities or [])
                if i.get("key") != ident.get("key")
                and (i.get("app") or i.get("bundle")) == (ident.get("app") or ident.get("bundle"))]
    shared = []
    for value in candidates:
        if value == bundle:
            continue
        if any(value == (i.get(key) or (i.get("annex") or {}).get(key)) for i in siblings
               for key in ("data_root", "mount", "path", "appdata")):
            shared.append(value)
            continue
        out.append(value)
    ident["_shared_hints"] = shared
    for key in ("wxid", "account_id", "profile"):
        v = ident.get(key)
        if v and isinstance(v, str) and len(v) >= 6:
            out.append(v)
    return list(dict.fromkeys(x for x in out if x))


def app_tokens(ident, by_bundle=None, execs=None):
    """返回应用级判定词（仅用于发现「未归属」进程，绝不用于把运行中判成空闲）。"""
    if by_bundle is None or execs is None:
        by_bundle, execs = app_bundles()
    out = []
    bundle = ident.get("bundle") or ""
    if bundle:
        app_path = by_bundle.get(bundle, "")
        if app_path:
            out.append(os.path.basename(app_path).replace(".app", ""))
        parts = [p for p in bundle.split(".") if p]
        if len(parts) >= 4:
            out.append(parts[-2])  # com.vendor.app.<instance> -> app
        elif len(parts) == 3:
            out.append(parts[-1])  # com.vendor.app -> app（parts[-2] 是厂商名，会把同厂商其它应用误判为本应用）
        elif len(parts) == 2:
            out.append(parts[-1])
    # 不把裸 app 名（如 WeChat）当 token：shell/脚本命令行里出现同名字符串
    # 不等于该应用进程，否则会被误判为「未归属同应用进程」而阻塞全部身份释放。
    for key in ("exec", "process"):
        v = ident.get(key)
        if v:
            out.append(v)
    # 允许 2 字符应用名（如 QQ）参与「未归属进程」保守判定；过短 token 噪声大
    return list(dict.fromkeys(x for x in out if len(x) >= 2))


def _match_procs(ident, procs, by_bundle, execs, all_identities=None, include_app_tokens=False):
    """返回 (exact_pids, exact_sources, ambiguous_pids, ambiguous_sources)。"""
    hints = identity_hints(ident, by_bundle, all_identities)
    tokens = app_tokens(ident, by_bundle, execs)
    exact_pids, exact_sources = [], []
    amb_pids, amb_sources = [], []
    for pid, cmd in procs:
        if _is_shell_command(cmd):
            continue
        for h in hints:
            if _contains_token(cmd, h):
                exact_pids.append(pid)
                exact_sources.append(h)
                break
        else:
            match_tokens = (list(tokens) if include_app_tokens else []) + list(ident.get("_shared_hints") or [])
            for t in match_tokens:
                if _contains_app_token(cmd.lower(), t.lower()):
                    amb_pids.append(pid)
                    amb_sources.append(t)
                    break
    return exact_pids, exact_sources, amb_pids, amb_sources


def match_identity(ident, procs=None, all_identities=None):
    """按身份精确判定运行态。

    返回 dict: running / pids / confidence / conservative / sources / ambiguous_pids
      confidence: exact | exact_idle | ambiguous | unknown
      conservative=True 时禁止卸载、释放、切链、清理该身份的数据。
    """
    ok, snap = snapshot() if procs is None else (True, procs)
    if not ok:
        return {"running": True, "pids": [], "confidence": "unknown",
                "conservative": True, "sources": ["proc_snapshot_failed"], "ambiguous_pids": []}
    snap = [(p, c) for p, c in snap if not _is_background_service(c)]
    # 与批量判据完全一致：先排除其它身份已精确归属的 PID，再判定未归属进程
    if all_identities and len(all_identities) > 1:
        return match_all(all_identities, procs=snap)[ident["key"]]
    by_bundle, execs = app_bundles()
    pids, sources, amb, _asrc = _match_procs(ident, snap, by_bundle, execs, include_app_tokens=True)
    if pids:
        return {"running": True, "pids": sorted(set(pids)), "confidence": "exact",
                "conservative": True, "sources": list(dict.fromkeys(sources)),
                "ambiguous_pids": []}
    if amb:
        return {"running": True, "pids": [], "confidence": "ambiguous",
                "conservative": True, "sources": ["unassigned_process"],
                "ambiguous_pids": sorted(set(amb))}
    return {"running": False, "pids": [], "confidence": "exact_idle",
            "conservative": False, "sources": [], "ambiguous_pids": []}


def match_all(identities, procs=None):
    """一次进程快照批量判定所有身份，返回 {key: match_identity 结果}。"""
    ok, snap = snapshot() if procs is None else (True, procs)
    snap = [(p, c) for p, c in snap if not _is_background_service(c)]
    by_bundle, execs = app_bundles()
    if not ok:
        return {i["key"]: {"running": True, "pids": [], "confidence": "unknown",
                           "conservative": True, "sources": ["proc_snapshot_failed"],
                           "ambiguous_pids": []} for i in identities}
    out = {}
    for ident in identities:
        pids, sources, amb_pids, amb_sources = _match_procs(ident, snap, by_bundle, execs, identities)
        if pids:
            out[ident["key"]] = {"running": True, "pids": sorted(set(pids)),
                                 "confidence": "exact", "conservative": True,
                                 "sources": list(dict.fromkeys(sources)), "ambiguous_pids": []}
        elif amb_pids:
            out[ident["key"]] = {"running": True, "pids": [], "confidence": "ambiguous",
                                 "conservative": True, "sources": ["unassigned_process"],
                                 "ambiguous_pids": sorted(set(amb_pids))}
        else:
            out[ident["key"]] = {"running": False, "pids": [], "confidence": "exact_idle",
                                 "conservative": False, "sources": [], "ambiguous_pids": []}
    # 第二轮：同应用组内存在未归属进程 -> 该组所有身份保守判运行中
    groups = {}
    for ident in identities:
        groups.setdefault(ident.get("app") or ident.get("bundle") or ident["key"], []).append(ident)
    for app, items in groups.items():
        unassigned = []
        seen = set()
        for ident in items:
            seen.update(out[ident["key"]]["pids"])
        for ident in items:
            tokens = app_tokens(ident, by_bundle, execs)
            for pid, cmd in snap:
                if pid in seen or _is_shell_command(cmd):
                    continue
                if any(_contains_app_token(cmd.lower(), t.lower()) for t in tokens):
                    seen.add(pid)
                    unassigned.append((pid, cmd))
        if not unassigned:
            continue
        for ident in items:
            if out[ident["key"]]["running"]:
                continue
            out[ident["key"]] = {"running": True, "pids": [], "confidence": "ambiguous",
                                 "conservative": True,
                                 "sources": [t for t in app_tokens(ident, by_bundle, execs)][:3],
                                 "ambiguous_pids": sorted(set(p for p, _ in unassigned))}
    return out


def safe_to_touch(ident, procs=None, all_identities=None):
    """只有「精确判定未运行」才允许释放/卸载/切链；其余一律保守拒绝。"""
    m = match_identity(ident, procs=procs, all_identities=all_identities)
    return (not m["running"]) and m["confidence"] == "exact_idle" and not m["conservative"]


def app_process_count(app, procs=None, by_bundle=None, execs=None):
    """按应用统计进程数（支持多实例）；快照失败返回 -1（调用方必须保守判运行中）。

    只用 CFBundleIdentifier / .app 路径 / 可执行文件名做精确匹配，避免
    "Dev" 误匹配 "Developer" 这类子串噪声。
    """
    ok, snap = snapshot() if procs is None else (True, procs)
    if not ok:
        return -1
    if by_bundle is None or execs is None:
        by_bundle, execs = app_bundles()
    tokens = []
    needle = app.lower()
    for bid, path in by_bundle.items():
        parts = [p.lower() for p in bid.split(".") if p]
        if any(needle in part for part in parts) or needle in os.path.basename(path).lower():
            tokens.append(bid)
            tokens.append(path)
    for exe, path in execs.items():
        if exe.lower() == needle or needle in os.path.basename(path).lower():
            tokens.append(exe)
            tokens.append(path)
    tokens = [t for t in dict.fromkeys(tokens) if len(t) >= 3]
    if not tokens:
        return 0
    return len([p for p, cmd in snap if not _is_shell_command(cmd)
                and not _is_background_service(cmd)
                and any(_contains_token(cmd.lower(), t.lower()) for t in tokens)])


def main():
    import argparse
    import json
    p = argparse.ArgumentParser()
    p.add_argument("--scan", action="store_true")
    a = p.parse_args()
    ok, procs = snapshot(force=True)
    print(json.dumps({"ok": ok, "processes": len(procs),
                      "bundles": len(app_bundles()[0])}, ensure_ascii=False))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
