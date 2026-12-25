#!/usr/bin/env python3
"""隐私保护的目录/文件用途智能分析：本地知识库优先 + 匿名化联网搜索。

针对「写入多但用途不明」的目录/文件：
  1) 本地知识库（.ram_dir_kb.py）+ 用途分类（.ram_smart_update.py）+ 启发式规则优先；
     置信度 >= 0.85 时直接返回，不联网、零额外开销。
  2) 本地不确定时，仅构造匿名查询词（应用名 + 目录语义段），绝不上传绝对路径、
     用户名、文件名中的 UUID/hash/数字、文件或会话内容。
     查询模板：「<应用> 的 <目录语义> 是存放什么文件的？可以删除吗？会影响用户重要数据吗？」
  3) 百度/必应摘要抓取（3s 超时、失败静默降级），关键词打分给出可删性/风险/置信度；
     结果按匿名查询词缓存 7 天，避免重复联网与磁盘写入。
"""
import hashlib
import html
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
HOME = os.path.expanduser("~")
USER = os.path.basename(HOME)
RAM_HOME = os.environ.get("WB_RAM_HOME",
                          os.path.join(HOME, "Library", "Application Support", "RAMCacheManager"))
CACHE_PATH = os.environ.get("WB_RAM_INTEL_CACHE",
                            os.path.join(RAM_HOME, "logs", "purpose_intel_cache.json"))
CACHE_TTL = int(os.environ.get("WB_RAM_INTEL_CACHE_TTL", str(7 * 86400)))
WEB_TIMEOUT = float(os.environ.get("WB_RAM_INTEL_TIMEOUT", "3"))
WEB_ENABLED = os.environ.get("WB_RAM_INTEL_WEB", "1") != "0"
LOCAL_CONFIDENT = 0.85

# 用途语义段：仅这些中性词可进入匿名查询词
SEMANTIC_TOKENS = (
    "cache", "caches", "logs", "log", "sessions", "session", "conversations", "conversation",
    "projects", "workspace", "history", "memory", "auth", "storage", "config", "settings",
    "binaries", "models", "runtime", "extensions", "plugins", "tasks", "todos", "skills",
    "clipboard-images", "file-history", "tmp", "temp", "downloads", "blobs", "index",
    "data", "database", "db", "records", "profiles", "crash", "traces", "telemetry",
)
# 查询词禁止出现的敏感片段（防御性断言）
_FORBIDDEN = (
    "/Users/", HOME, USER, "@", "\\\\", ":", "token", "password", "cookie", "keychain",
)

KIND_META = {
    "protect": ("登录态/凭据/密钥/配置", "no", "high", 0.98),
    "db": ("本地数据库/持久化数据", "no", "high", 0.96),
    "session": ("会话/工作区用户数据", "no", "high", 0.95),
    "log": ("运行日志", "conditional", "low", 0.90),
    "cache": ("缓存/索引/可再生临时文件", "yes", "low", 0.92),
    "runtime": ("运行时/模型/二进制", "conditional", "medium", 0.90),
    "media": ("图片/视频/媒体缓存", "conditional", "low", 0.88),
    "backup": ("备份/归档", "no", "medium", 0.90),
}


def _load(name, fname):
    path = os.path.join(HERE, fname)
    if not os.path.isfile(path):
        return None
    import importlib.util
    spec = importlib.util.spec_from_file_location(name, path)
    if not spec:
        return None
    try:
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        return m
    except Exception:
        return None


def _read_cache():
    try:
        with open(CACHE_PATH, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_cache(d):
    try:
        os.makedirs(os.path.dirname(CACHE_PATH), exist_ok=True)
        tmp = CACHE_PATH + ".tmp.%d" % os.getpid()
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, CACHE_PATH)
        return True
    except OSError:
        return False


def prune_cache():
    d = _read_cache()
    now = time.time()
    entries = d.get("q") if isinstance(d.get("q"), dict) else {}
    fresh = {k: v for k, v in entries.items()
             if isinstance(v, dict) and now - float(v.get("ts", 0) or 0) <= CACHE_TTL}
    removed = len(entries) - len(fresh)
    _write_cache({"q": fresh, "ts": now})
    return removed


def sanitize_terms(path, app=""):
    """从路径提取匿名语义词：只保留应用名 + 中性目录语义段；绝不产生隐私泄露。"""
    rel = os.path.relpath(os.path.abspath(os.path.expanduser(path)), HOME)
    segs = [s.lower() for s in re.split(r"[/\\]+", rel) if s]
    terms = []
    for s in segs:
        if s in SEMANTIC_TOKENS and s not in terms:
            terms.append(s)
    if not terms:
        # 从末级目录名提取已知语义词（如 logs-workbuddy、cache_data）
        base = (segs[-1] if segs else os.path.basename(path)).lower()
        for tok in SEMANTIC_TOKENS:
            if tok in base and tok not in terms:
                terms.append(tok)
    app_clean = re.sub(r"[^A-Za-z0-9 _-]", "", str(app or ""))[:32].strip()
    if not app_clean:
        for cand in ("workbuddy", "claude", "cursor", "codex", "trae", "chrome", "qq", "wechat"):
            if any(cand in s for s in segs):
                app_clean = cand.capitalize()
                break
    return app_clean, terms


def build_query(path, app=""):
    """生成脱敏后的搜索问句，并做防御性校验。"""
    app_clean, terms = sanitize_terms(path, app)
    subject = ("%s 的 %s 目录/文件" % (app_clean, "/".join(terms))) if terms else (
        "%s 相关目录" % app_clean if app_clean else "该应用目录")
    query = "%s 是存放什么文件的？可以删除吗？会影响用户重要数据吗？" % subject
    low = query.lower()
    for bad in _FORBIDDEN:
        if bad and bad.lower() in low:
            raise ValueError("查询词未通过匿名化校验：" + bad)
    return query


def local_classify(path, app=""):
    """本地知识库 + 分类规则优先；无需联网。"""
    name = os.path.basename(os.path.abspath(os.path.expanduser(path)))
    kb = _load("wb_dir_kb_intel", ".ram_dir_kb.py")
    sm = _load("wb_smart_intel", ".ram_smart_update.py")
    kb_hit = ""
    if kb and hasattr(kb, "lookup"):
        try:
            r = kb.lookup(path)
            if isinstance(r, dict):
                kb_hit = str(r.get("purpose") or r.get("reason") or "")
        except Exception:
            pass
    kind = ""
    if sm and hasattr(sm, "classify_subdir"):
        try:
            r = sm.classify_subdir(name, path)
            if isinstance(r, dict):
                kind = str(r.get("kind") or "")
        except Exception:
            pass
    low = (name + " " + os.path.dirname(path)).lower()
    if not kind:
        if any(t in low for t in ("auth", "security", "keychain", "credential", "cookie", "token", "config", "settings", "local storage")):
            kind = "protect"
        elif any(t in low for t in (".db", ".sqlite", "database", "localstorage", "storage")):
            kind = "db"
        elif any(t in low for t in ("conversation", "session", "project", "workspace", "history", "file-history", "memory", "tasks", "todos", "skills")):
            kind = "session"
        elif any(t in low for t in ("cache", "blobs", "tmp", "temp", "downloads", "index")):
            kind = "cache"
        elif any(t in low for t in ("log", "trace", "telemetry", "audit")):
            kind = "log"
        elif any(t in low for t in ("binaries", "runtime", "models", "node_modules", "vendor")):
            kind = "runtime"
    if not kind and kb_hit:
        if "凭据" in kb_hit or "登录态" in kb_hit or "密钥" in kb_hit:
            kind = "protect"
        elif "会话" in kb_hit or "用户数据" in kb_hit:
            kind = "session"
        elif "缓存" in kb_hit or "索引" in kb_hit:
            kind = "cache"
        elif "日志" in kb_hit:
            kind = "log"
    if kind not in KIND_META:
        return {"ok": True, "source": "unknown", "confidence": 0.0,
                "purpose": "本地规则未识别", "can_delete": "no", "risk": "high",
                "kb_note": kb_hit[:200]}
    purpose, can_delete, risk, conf = KIND_META[kind]
    # 泛化知识库条目与细分规则冲突时（如 logs/conversations 被泛化为运行日志），以细分规则为准
    conflict = (kind == "session" and ("运行日志" in kb_hit or "缓存" in kb_hit)) or \
               (kind == "cache" and ("会话" in kb_hit or "凭据" in kb_hit)) or \
               (kind == "protect" and ("缓存" in kb_hit or "日志" in kb_hit))
    note = "细分规则优先（已抑制泛化知识库条目）" if conflict else kb_hit[:200]
    return {"ok": True, "source": "local_kb", "kind": kind, "confidence": conf,
            "purpose": purpose, "can_delete": can_delete, "risk": risk,
            "kb_note": note}


def _strip_html(s):
    s = re.sub(r"<script[\s\S]*?</script>", " ", s, flags=re.I)
    s = re.sub(r"<style[\s\S]*?</style>", " ", s, flags=re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


def _fetch(query, engine="baidu"):
    if engine == "baidu":
        url = "https://www.baidu.com/s?wd=" + urllib.parse.quote(query)
    elif engine == "duckduckgo":
        url = "https://html.duckduckgo.com/html/?q=" + urllib.parse.quote(query)
    else:
        url = "https://www.bing.com/search?q=" + urllib.parse.quote(query)
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/120 Safari/537.36",
        "Accept-Language": "zh-CN,zh;q=0.9"})
    with urllib.request.urlopen(req, timeout=WEB_TIMEOUT) as r:
        raw = r.read(262144).decode("utf-8", errors="replace")
    text = _strip_html(raw)
    # 仅保留摘要片段，避免整页存储
    return text[:4000]


def infer_from_snippets(text):
    """从搜索摘要中按加权关键词推断用途、可删性与风险。"""
    low = text.lower()
    # 否定短语先剔除，避免「不影响重要数据」被误计为保护类证据
    for neg in ("不影响重要数据", "不影响用户数据", "不会删除重要数据", "不会丢失重要数据",
                "不影响用户的重要数据", "does not affect user data"):
        low = low.replace(neg, " ")
    protect_w = sum(low.count(k) for k in ("不可删除", "不要删除", "重要数据", "用户数据",
                                          "会话", "凭据", "登录", "配置", "数据库", "聊天记录", "do not delete"))
    deletable_w = sum(low.count(k) for k in ("缓存", "临时", "可再生", "可删除", "可以清理",
                                             "日志", "cache", "temp", "safe to delete"))
    total = protect_w + deletable_w
    if total == 0:
        return {"can_delete": "no", "risk": "high", "confidence": 0.25,
                "purpose": "联网结果不足以判断（保守按不可删除处理）"}
    confidence = min(0.82, 0.35 + 0.45 * (abs(protect_w - deletable_w) / float(total)))
    if protect_w > deletable_w:
        return {"can_delete": "no", "risk": "high", "confidence": confidence,
                "purpose": "搜索结果指向用户/状态数据（会话、凭据、配置或数据库）"}
    if protect_w and deletable_w:
        return {"can_delete": "conditional", "risk": "medium", "confidence": confidence,
                "purpose": "搜索结果混合：含可再生缓存/日志与用户数据，需按子目录细分"}
    return {"can_delete": "yes", "risk": "low", "confidence": confidence,
            "purpose": "搜索结果指向可再生缓存/日志/临时文件"}


def analyze(path, app="", allow_web=True):
    """主入口：本地优先，未知才匿名联网；全程不上传路径/用户名/文件内容。"""
    local = local_classify(path, app)
    out = dict(local)
    out["path"] = os.path.abspath(os.path.expanduser(path))
    out["app"] = app
    out["privacy_safe"] = True
    if local.get("confidence", 0) >= LOCAL_CONFIDENT or not allow_web or not WEB_ENABLED:
        out["web_queried"] = False
        out["query_anonymized"] = ""
        return out
    try:
        query = build_query(path, app)
    except ValueError:
        out["web_queried"] = False
        out["query_anonymized"] = ""
        return out
    out["query_anonymized"] = query
    key = hashlib.sha256(query.encode("utf-8")).hexdigest()[:24]
    d = _read_cache()
    entries = d.get("q") if isinstance(d.get("q"), dict) else {}
    hit = entries.get(key)
    if isinstance(hit, dict) and time.time() - float(hit.get("ts", 0) or 0) <= CACHE_TTL:
        out.update({k: v for k, v in hit.items() if k != "ts"})
        out["web_queried"] = False
        out["cache_hit"] = True
        return out
    snippets = ""
    for engine in ("baidu", "bing", "duckduckgo"):
        try:
            text = _fetch(query, engine)
            # 反爬验证码/空页视为该引擎不可用，继续下一引擎
            if len(text) >= 80 and "验证码" not in text and "captcha" not in text.lower():
                snippets = text
                break
        except Exception:
            continue
    out["web_queried"] = bool(snippets)
    if snippets:
        guess = infer_from_snippets(snippets)
        out.update(guess)
        out["source"] = "web"
        entries[key] = {"ts": time.time(), "purpose": guess["purpose"],
                        "can_delete": guess["can_delete"], "risk": guess["risk"],
                        "confidence": guess["confidence"], "query_anonymized": query}
        _write_cache({"q": entries, "ts": time.time()})
    else:
        out["source"] = "web_unavailable"
    return out


def main():
    if len(sys.argv) < 2:
        print(json.dumps({"ok": False, "error": "need --path/--batch/--status/--prune"}, ensure_ascii=False))
        return 2
    cmd = sys.argv[1]
    if cmd == "--status":
        d = _read_cache()
        entries = d.get("q") or {}
        print(json.dumps({"ok": True, "cached_queries": len(entries), "ttl_days": CACHE_TTL / 86400.0,
                          "web_enabled": WEB_ENABLED}, ensure_ascii=False))
        return 0
    if cmd == "--prune":
        print(json.dumps({"ok": True, "pruned": prune_cache()}, ensure_ascii=False))
        return 0
    if cmd == "--path":
        p = sys.argv[2] if len(sys.argv) > 2 else ""
        app = ""
        if "--app" in sys.argv:
            i = sys.argv.index("--app")
            app = sys.argv[i + 1] if i + 1 < len(sys.argv) else ""
        allow_web = "--no-web" not in sys.argv
        print(json.dumps(analyze(p, app, allow_web=allow_web), ensure_ascii=False))
        return 0
    if cmd == "--batch":
        try:
            items = json.loads(sys.argv[2] if len(sys.argv) > 2 else "[]")
        except ValueError:
            print(json.dumps({"ok": False, "error": "invalid json"}, ensure_ascii=False))
            return 2
        results = [analyze(str(x.get("path") or ""), str(x.get("app") or ""),
                           allow_web=("--no-web" not in sys.argv)) for x in items[:20]]
        print(json.dumps({"ok": True, "results": results}, ensure_ascii=False))
        return 0
    print(json.dumps({"ok": False, "error": "unknown command"}, ensure_ascii=False))
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
