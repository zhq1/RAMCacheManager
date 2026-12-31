#!/usr/bin/env python3
"""跨守护进程挂载/换卷互斥锁。

在线换卷（resize / live_resize / slice 增减）都会执行 hdiutil attach/detach 与
umount/mount；多个守护并发执行会争用 DiskArbitration 全局锁并造成整机卡顿。
这里用非阻塞 flock 让后来者直接跳过本轮，保证同一时刻只有一个挂载变更操作。
"""
import fcntl
import os
import time


def lock_path(base_dir=None):
    p = os.environ.get("WB_RAM_MOUNT_LOCK")
    if p:
        return p
    base = base_dir or os.environ.get("WB_RAM_HOME") or os.path.join(
        os.path.expanduser("~"), "Library", "Application Support", "RAMCacheManager")
    return os.path.join(base, ".mount_op.lock")


def try_acquire(reason="", base_dir=None):
    """非阻塞获取锁，成功返回 fd（调用方需 release），忙/失败返回 None。"""
    try:
        path = lock_path(base_dir)
        d = os.path.dirname(path)
        if d:
            os.makedirs(d, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    except OSError:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        try:
            os.close(fd)
        except OSError:
            pass
        return None
    try:
        os.ftruncate(fd, 0)
        os.write(fd, ("%d %s %s\n" % (
            os.getpid(), time.strftime("%Y-%m-%d %H:%M:%S"), reason)).encode("utf-8"))
    except OSError:
        pass
    return fd


def release(fd):
    if fd is None:
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        os.close(fd)
    except OSError:
        pass


def holder(base_dir=None):
    try:
        with open(lock_path(base_dir), encoding="utf-8", errors="ignore") as f:
            return f.read().strip()
    except OSError:
        return ""
