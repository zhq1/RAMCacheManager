#!/usr/bin/env python3
"""目录用途知识库：内置常见 macOS/开发/应用目录语义与缓存建议，可选联网补充。

默认完全离线（规则命中即返回）；仅当显式传入 online=True 且内置规则未命中/置信度低时，
才通过 DuckDuckGo Instant Answer API 做一次短超时查询，失败静默回退，绝不阻塞守护。
所有结果仅用于说明与推荐，不直接改动用户设置。
"""
import json
import os
import re
import sys
import urllib.parse
import urllib.request

# (正则, 用途, 建议, 置信度) —— 匹配对象为小写路径 + 名称 + 文件类型
RULES = [
    # —— WorkBuddy / AI 应用目录细分：先按子目录用途区分会话数据、日志、缓存索引与凭据 ——
    (r"\.workbuddy/(auth|security|storage|local_storage|localstorage|config|settings)\b|\.workbuddy/[^/]*\.(db|sqlite|sqlite3)\b",
     "AI 登录态/密钥/凭据/本地数据库/持久化状态：用户与安全关键数据",
     "禁止纳入内存盘/禁止自动清理，保留物理盘", "high"),
    (r"\.workbuddy/(projects|workspace|file-history|clipboard-images|skills|tasks|extensions|deleted-sessions[^/]*)\b",
     "AI 会话/工作区数据：对话 .jsonl、工作区文件、文件历史、剪贴板图片、已装技能/任务（用户数据）",
     "写多读少但不可再生：纳入需写回模式（退出/关机回写），禁止自动清理", "high"),
    (r"\.workbuddy/(logs|audit-log|traces?|output-logs)\b",
     "AI 运行日志/审计追踪：追加写入 .log/.jsonl，读取少",
     "可再生：推荐按需纳入内存盘（缓存策略，可按时间清理）", "high"),
    (r"\.workbuddy/(cache|caches|blobs|artifact-index|changes-index|changes-detail|file-tree-manifests|connectors-marketplace-sources|external-packages|computer-use|ima-file-viewer|ai-doc-paper|tencent-docx|plugins|tmp|temp)\b",
     "AI 缓存/索引/插件/下载包：可重新下载或重建",
     "可再生、写多读少：推荐纳入内存盘（缓存策略，可智能清理）", "high"),
    (r"\.workbuddy/(binaries|native-runtimes|remote|remote-package|app|models)\b",
     "AI 运行时/模型/二进制：体积大、读取多、写入少",
     "读多写少：不建议自动纳入内存盘（可重新下载），确需再手动勾选", "high"),
    (r"\.(claude|cursor|codex|trae|gemini)/(projects?|workspace|history|todos|shell-snapshots|memory|conversations?|sessions?)\b",
     "AI 编程助手会话/工作区数据：对话历史、临时快照、待办与记忆（用户数据）",
     "不可再生：纳入需写回模式，禁止自动清理", "high"),
    (r"\.(claude|cursor|codex|trae|gemini)/(auth|security|config|settings|credentials?|keys?|cookies?)\b|\.(claude|cursor|codex|trae|gemini)/[^/]*\.(db|sqlite|sqlite3)\b",
     "AI 编程助手登录态/配置/数据库：凭据与关键状态",
     "禁止纳入内存盘，保留物理盘", "high"),
    (r"\.(claude|cursor|codex|trae|gemini)/(logs?|audit|traces?|statsig|telemetry)\b",
     "AI 编程助手运行日志/遥测：追加写入，可再生",
     "可再生：推荐纳入内存盘并按时间清理", "high"),
    (r"\.(claude|cursor|codex|trae|gemini)/(cache|caches|projects?/.*/cache|extensions|plugins|downloads|tmp|temp|node_modules)\b",
     "AI 编程助手缓存/扩展/下载包：可重新下载或重建",
     "可再生：推荐纳入内存盘（缓存策略）", "high"),
    (r"\.workbuddy/logs\b|/logs/?$|/library/logs/", 
     "运行日志目录：程序追加写入 .log/.jsonl，读取很少，可按时间轮转",
     "写多读少且可再生：推荐纳入内存盘（缓存策略，可按过期时间清理）", "high"),
    (r"\.workbuddy/projects\b",
     "AI 会话项目记录：保存对话历史 .jsonl，属于用户数据",
     "写多读少但不可再生：推荐纳入内存盘并开启关机回写，禁止自动清理", "high"),
    (r"/library/caches/",
     "应用缓存目录：系统/应用自动生成，可重新下载或重建",
     "可再生、写多读少：推荐纳入内存盘（缓存策略，可智能清理）", "high"),
    (r"/library/application support/",
     "应用持久数据：配置、数据库、登录态等，非缓存",
     "读写混合且不可再生：默认不建议整目录迁入；仅明确可再生的子目录才纳入并写回", "high"),
    (r"/library/containers/",
     "沙盒应用容器：包含应用数据、缓存与偏好，常含 SQLite 数据库",
     "不建议整目录迁移；仅可对容器内 Cache/tmp 子目录做软链，避免数据库损坏", "high"),
    (r"/library/developer/|deriveddata|xcode",
     "Xcode/开发构建缓存：编译中间产物与索引，可自动重建",
     "可再生编译缓存：推荐纳入内存盘，并允许按过期时间清理", "high"),
    (r"\.npm/|\.pnpm-store|pnpm/store|yarn/cache|node_modules/\.cache|\.next/cache",
     "Node.js 包管理器/构建缓存：下载包与编译缓存",
     "可再生、写入频繁：推荐纳入内存盘（缓存策略）", "high"),
    (r"pip/cache|\.cache/pip|uv/cache|conda/pkgs",
     "Python 包下载缓存：wheel/sdist 缓存，可重新下载",
     "可再生：推荐纳入内存盘，可按时间清理", "high"),
    (r"go-build|go/pkg/mod/cache|golang",
     "Go 构建/模块缓存：编译对象与模块下载缓存",
     "可再生编译缓存：推荐纳入内存盘", "high"),
    (r"rustup|cargo/registry|cargo/git|target/",
     "Rust 工具链/依赖/构建产物缓存",
     "可再生编译缓存：推荐纳入内存盘，注意构建产物需最终落盘", "high"),
    (r"huggingface|torch|modelscope|\.ollama/models|whisper|checkpoints?",
     "AI 模型权重目录：体积大、读取多、写入少",
     "读多写少的大文件：不建议用 RAM 盘长期占用，除非内存充裕且只做临时训练缓存", "high"),
    (r"\.git/objects|/\.git/?$",
     "Git 仓库对象库：版本控制数据，写入即重要",
     "不可再生且写入关键：禁止纳入易失内存盘，避免崩溃丢提交", "high"),
    (r"\.sqlite|\.db\b|\.sqlite3|/database/|sqlite",
     "数据库/SQLite 文件：事务型写入，要求强一致落盘",
     "不建议纳入普通内存盘：崩溃/断电易损坏数据库，建议保留真实盘或仅内存盘+强制回写", "high"),
    (r"/downloads/?$|/desktop/?$|/documents/?$",
     "用户个人文件目录：下载/桌面/文稿，属于用户资产",
     "不可再生：不建议纳入内存盘；如纳入必须开启关机回写且禁止自动清理", "high"),
    (r"/movies/?$|/music/?$|/pictures/?$",
     "用户媒体库：照片/音乐/视频",
     "大文件读多写少：不建议占用内存盘", "high"),
    (r"google/chrome|chromium|safari|firefox|edge/",
     "浏览器缓存/配置目录：Cache、Code Cache、GPUCache 等可重建",
     "浏览器 Cache 类推荐纳入内存盘；Profile 数据库/登录态不纳入", "high"),
    (r"wechat|weixin|qq/|tencent",
     "即时通讯应用数据：图片/视频/emoji 缓存可重建，聊天数据库不可迁",
     "仅缓存子目录可纳入；数据库与消息文件保留真实盘（跨容器软链曾致崩溃）", "high"),
    (r"workbuddy",
     "WorkBuddy 应用数据/缓存/日志",
     "Cache 与日志可纳入内存盘；项目会话数据建议写回模式", "medium"),
    (r"code cache|gpucache|shadercache|dawncache|graphite",
     "GPU/着色器/代码缓存：可自动重建",
     "可再生、写多读少：推荐纳入内存盘", "high"),
    (r"temp\b|/tmp/?$|/var/folders/|/private/var/folders/",
     "临时文件目录：进程/系统临时数据，可随时删除",
     "可再生：推荐纳入内存盘，允许过期清理", "high"),
    (r"crashpad|crash|logs?/crash",
     "崩溃报告/诊断目录",
     "写入少、体积小：无需迁入内存盘", "medium"),
    (r"spotlight|metadata|corespotlight|mds",
     "系统索引/元数据缓存",
     "系统管理：不建议手动迁移，交给系统自动维护", "medium"),
]

GENERIC = {
    "cache": ("缓存目录（按名称判断）：可再生的临时数据",
              "名称含 cache：倾向推荐纳入内存盘，但需结合文件类型确认", "medium"),
    "tmp": ("临时目录（按名称判断）：进程临时文件",
            "名称含 tmp/temp：可纳入内存盘并允许清理", "medium"),
    "log": ("日志目录（按名称判断）：追加写入的运行记录",
            "名称含 log：写入频繁、读取少，推荐纳入内存盘", "medium"),
    "build": ("构建产物/缓存目录（按名称判断）",
              "可重建：可纳入内存盘，最终产物需另存", "low"),
}


def _as_text(v):
    return "" if v is None else str(v)


def lookup(path, name="", file_types="", kind_summary="", online=False, timeout=2.5):
    """返回 {purpose, recommendation, confidence, source, rule}；未知返回 confidence=low。"""
    path = _as_text(path)
    low = path.lower()
    name = _as_text(name) or os.path.basename(path.rstrip("/"))
    extra = (" " + _as_text(file_types) + " " + _as_text(kind_summary)).lower()
    hay = low + " " + name.lower() + extra
    # 具体应用/风险规则优先于泛化的 Application Support/Containers 规则
    def prio(rule):
        pat = rule[0]
        if any(k in pat for k in ("google/chrome", "wechat", "workbuddy", "code cache",
                                  ".git", "sqlite", "downloads", "library/caches")):
            return 0
        if "application support" in pat or "containers" in pat:
            return 2
        return 1
    for pat, purpose, rec, conf in sorted(RULES, key=prio):
        if re.search(pat, hay):
            return {"purpose": purpose, "recommendation": rec,
                    "confidence": conf, "source": "builtin", "rule": pat}
    low_name = name.lower()
    for key, (purpose, rec, conf) in GENERIC.items():
        if key in low_name or key in low:
            return {"purpose": purpose, "recommendation": rec,
                    "confidence": conf, "source": "builtin-name", "rule": key}
    info = {"purpose": "未识别目录：暂按扫描到的文件类型判断（%s）"
                       % (_as_text(kind_summary) or "未知类型"),
            "recommendation": "未命中内置知识库：默认不自动推荐，需人工确认用途后再加入",
            "confidence": "low", "source": "none", "rule": ""}
    if online:
        q = name or os.path.basename(path.rstrip("/")) or path
        web = online_lookup("%s macOS folder what is it used for cache" % q, timeout=timeout)
        if web:
            info.update({"purpose": web["text"][:400], "recommendation":
                         "来自联网检索，仅供参考：确认可再生后再加入内存盘；不可再生数据请保留真实盘",
                         "confidence": "low", "source": "online"})
    return info


def online_lookup(query, timeout=2.5):
    """DuckDuckGo Instant Answer API 查询；失败/超时返回 None（不抛异常）。"""
    try:
        url = "https://api.duckduckgo.com/?" + urllib.parse.urlencode({
            "q": query, "format": "json", "no_html": 1, "skip_disambig": 1})
        req = urllib.request.Request(url, headers={"User-Agent": "RAMCacheManager/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            d = json.loads(r.read(262144).decode("utf-8", "replace"))
        text = (d.get("AbstractText") or d.get("Answer") or "").strip()
        if not text:
            for t in d.get("RelatedTopics") or []:
                if isinstance(t, dict) and t.get("Text"):
                    text = str(t["Text"]).strip()
                    break
        if not text:
            return None
        return {"text": text, "source": "duckduckgo"}
    except Exception:
        return None


def explain_with_online(path, name="", file_types="", kind_summary="", forced=False):
    """先查内置库；未命中且 forced 时联网；结果带 source 便于 UI 显示依据。"""
    info = lookup(path, name, file_types, kind_summary, online=False)
    if info.get("confidence") == "low" and (forced or os.environ.get("WB_RAM_KB_ONLINE") == "1"):
        info = lookup(path, name, file_types, kind_summary, online=True)
    return info


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description="目录用途知识库（内置规则 + 可选联网）")
    ap.add_argument("--path", required=True)
    ap.add_argument("--name", default="")
    ap.add_argument("--types", default="")
    ap.add_argument("--kinds", default="")
    ap.add_argument("--online", action="store_true")
    a = ap.parse_args(argv)
    info = explain_with_online(a.path, a.name, a.types, a.kinds, forced=a.online)
    print(json.dumps(info, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
