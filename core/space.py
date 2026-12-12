"""
磁盘空间分析：找出到底是哪些目录吃掉了 C 盘。

思路和「缓存清理」不同：清理只能扫出几 GB，而 200G 的盘大头往往是
用户数据、已装软件、系统组件。先让用户看见分布，再决定动哪里。
"""

import os
import threading
from concurrent.futures import ThreadPoolExecutor

# 这些目录不允许「删除」，但仍然要统计出来给用户看
SKIP_NAMES = {"system volume information"}


def dir_size(root):
    """递归统计目录体积与文件数。"""
    total, files = 0, 0
    stack = [root]
    while stack:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    try:
                        if e.is_symlink():
                            continue
                        if e.is_dir(follow_symlinks=False):
                            stack.append(e.path)
                        elif e.is_file(follow_symlinks=False):
                            total += e.stat(follow_symlinks=False).st_size
                            files += 1
                    except OSError:
                        continue
        except (PermissionError, OSError):
            continue
    return total, files


def list_children(path, progress_cb=None, max_workers=8):
    """
    列出某个目录下每个子项的体积，按大小降序。
    多线程并发，避免 200G 全盘单线程扫太久。
    """
    path = os.path.abspath(path)
    if not os.path.isdir(path):
        return {"ok": False, "error": "目录不存在", "children": []}

    try:
        entries = [e for e in os.scandir(path)
                   if not e.is_symlink() and e.name.lower() not in SKIP_NAMES]
    except (PermissionError, OSError) as e:
        return {"ok": False, "error": f"无法读取该目录：{e}", "children": []}

    dirs = [e for e in entries if e.is_dir(follow_symlinks=False)]
    files = [e for e in entries if e.is_file(follow_symlinks=False)]

    children = []
    lock = threading.Lock()
    done = [0]
    total_items = len(dirs)

    def measure(e):
        try:
            sz, n = dir_size(e.path)
        except Exception:
            sz, n = 0, 0
        with lock:
            done[0] += 1
            if progress_cb:
                progress_cb(done[0], total_items, e.name)
        return {"name": e.name, "path": e.path, "size": sz, "files": n, "is_dir": True}

    if dirs:
        with ThreadPoolExecutor(max_workers=max_workers) as ex:
            children = list(ex.map(measure, dirs))

    # 顶层散落文件也要计入（pagefile.sys、hiberfil.sys 这类大头）
    for e in files:
        try:
            sz = e.stat(follow_symlinks=False).st_size
        except OSError:
            continue
        if sz > 50 * 1024 * 1024:
            children.append({"name": e.name, "path": e.path, "size": sz,
                             "files": 1, "is_dir": False})

    children.sort(key=lambda x: -x["size"])
    total = sum(c["size"] for c in children)
    for c in children:
        c["pct"] = round(c["size"] / total * 100, 1) if total else 0

    return {"ok": True, "path": path, "total": total, "children": children}


def scan_big_files(root="C:\\", min_size=500 * 1024 * 1024, limit=120,
                   progress_cb=None, skip_dirs=None):
    """全盘扫描大文件（只读报告，绝不删除）。"""
    skip = {s.lower() for s in (skip_dirs or [
        "$recycle.bin", "system volume information", "winsxs", "servicing",
        "installer", "driverstore",
    ])}
    found = []
    stack = [root]
    scanned = 0
    while stack:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    try:
                        if e.is_symlink():
                            continue
                        if e.is_dir(follow_symlinks=False):
                            if e.name.lower() in skip:
                                continue
                            stack.append(e.path)
                        elif e.is_file(follow_symlinks=False):
                            scanned += 1
                            sz = e.stat(follow_symlinks=False).st_size
                            if sz >= min_size:
                                found.append({"path": e.path, "size": sz,
                                              "name": e.name})
                                if progress_cb and len(found) % 5 == 0:
                                    progress_cb(len(found), scanned)
                    except OSError:
                        continue
        except (PermissionError, OSError):
            continue

    found.sort(key=lambda x: -x["size"])
    return found[:limit]


def known_hogs():
    """
    系统级空间占用（不扫描，直接查）。这些往往是几十 GB 级别的黑洞，
    但需要管理员权限或特定命令才能处理。
    """
    items = [
        {"id": "hiberfil", "name": "休眠文件 hiberfil.sys", "path": r"C:\hiberfil.sys",
         "hint": "占用等于内存大小。关闭休眠可释放：powercfg /h off", "action": "cmd"},
        {"id": "pagefile", "name": "虚拟内存 pagefile.sys", "path": r"C:\pagefile.sys",
         "hint": "由系统托管，可在「高级系统设置」里调整或移到其他盘", "action": "info"},
        {"id": "winsxs", "name": "组件存储 WinSxS", "path": r"C:\Windows\WinSxS",
         "hint": "可用 DISM 清理旧组件：DISM /Online /Cleanup-Image /StartComponentCleanup /ResetBase",
         "action": "cmd"},
        {"id": "vss", "name": "系统还原点", "path": r"C:\System Volume Information",
         "hint": "查看占用：vssadmin list shadowstorage", "action": "cmd"},
    ]
    out = []
    for it in items:
        p = it["path"]
        if os.path.exists(p):
            try:
                if os.path.isdir(p):
                    sz, n = dir_size(p)
                else:
                    sz, n = os.path.getsize(p), 1
            except Exception:
                sz, n = 0, 0
            it = dict(it)
            it["size"] = sz
            it["files"] = n
            out.append(it)
    return out
