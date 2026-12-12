"""扫描引擎：体积统计、文件枚举、回收站查询、大文件扫描、磁盘容量。"""

import os
import ctypes
import fnmatch
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from ctypes import wintypes

from core import targets as targets_mod
from core.safety import is_symlink_or_junction, protected_reason


# ---------------------------------------------------------------------------
# 磁盘容量
# ---------------------------------------------------------------------------
def disk_info(drive="C:\\"):
    try:
        free = ctypes.c_ulonglong(0)
        total = ctypes.c_ulonglong(0)
        ctypes.windll.kernel32.GetDiskFreeSpaceExW(
            ctypes.c_wchar_p(drive),
            ctypes.byref(free), ctypes.byref(total), None
        )
        total_b = total.value
        free_b = free.value
        return {
            "drive": drive,
            "total": total_b,
            "free": free_b,
            "used": total_b - free_b,
            "percent": round((total_b - free_b) / total_b * 100, 1) if total_b else 0,
        }
    except Exception as e:
        return {"drive": drive, "total": 0, "free": 0, "used": 0, "percent": 0, "error": str(e)}


# ---------------------------------------------------------------------------
# 回收站
# ---------------------------------------------------------------------------
class SHQUERYRBINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("i64Size", ctypes.c_longlong),
        ("i64NumItems", ctypes.c_longlong),
    ]


_RB_CACHE = {"at": 0.0, "val": {"size": 0, "count": 0}}
_RB_WALK_CACHE = {"at": 0.0, "val": {"size": 0, "count": 0}}


def _query_rb():
    try:
        info = SHQUERYRBINFO()
        info.cbSize = ctypes.sizeof(SHQUERYRBINFO)
        hr = ctypes.windll.shell32.SHQueryRecycleBinW(ctypes.c_wchar_p("C:\\"),
                                                      ctypes.byref(info))
        if hr == 0:
            return {"size": info.i64Size, "count": info.i64NumItems}
    except Exception:
        pass
    return None


def recyclebin_info(timeout=4.0):
    """
    查询回收站体积。

    SHQueryRecycleBin 在回收站条目极多时（十万级）会卡几十秒，甚至拖死整个扫描，
    所以放到子线程里带超时执行；超时就用上一次的结果，绝不让界面干等。
    """
    now = time.time()
    if now - _RB_CACHE["at"] < 30:
        return dict(_RB_CACHE["val"])

    box = {}
    done = threading.Event()

    def run():
        try:
            r = _query_rb()
            if r:
                box.update(r)
        finally:
            done.set()

    th = threading.Thread(target=run, daemon=True)
    th.start()
    th.join(timeout)
    if not done.is_set() or not box:
        # API 卡住（条目过多）时退回直接遍历 $Recycle.Bin，结果缓存一分钟
        if time.time() - _RB_WALK_CACHE["at"] > 60:
            try:
                size, count = walk_stats(r"C:\$Recycle.Bin", max_files=400000)
                if size or count:
                    _RB_WALK_CACHE.update({"at": time.time(),
                                           "val": {"size": size, "count": count}})
            except Exception:
                pass
        val = dict(_RB_WALK_CACHE["val"])
        _RB_CACHE.update({"at": now, "val": val})  # 让后续调用立刻返回
        return val

    _RB_CACHE.update({"at": now, "val": dict(box)})
    return dict(box)


# ---------------------------------------------------------------------------
# 目录遍历统计
# ---------------------------------------------------------------------------
def walk_stats(root, pattern=None, max_files=200000):
    """统计目录/通配符匹配的文件总大小与数量。"""
    total = 0
    count = 0
    if not os.path.exists(root):
        return 0, 0
    if pattern:
        # 单层通配符匹配
        try:
            for name in os.listdir(root):
                p = os.path.join(root, name)
                if not fnmatch.fnmatch(name.lower(), pattern.lower()):
                    continue
                if os.path.isfile(p) and not is_symlink_or_junction(p):
                    try:
                        total += os.path.getsize(p)
                        count += 1
                    except OSError:
                        pass
        except OSError:
            pass
        return total, count

    stack = [root]
    while stack and count < max_files:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    try:
                        # 文件不可能是 junction，省掉一次属性查询；目录才需要判链接
                        if e.is_dir(follow_symlinks=False):
                            if e.is_symlink() or is_symlink_or_junction(e.path):
                                continue
                            stack.append(e.path)
                        elif e.is_file(follow_symlinks=False):
                            total += e.stat(follow_symlinks=False).st_size
                            count += 1
                            if count >= max_files:
                                break
                    except OSError:
                        continue
        except (PermissionError, OSError):
            continue
    return total, count


def enumerate_files(target, limit=200000):
    """枚举一个目标下待删除的具体文件路径。所有路径随后还要过 is_deletable。"""
    root = target["path"]
    files = []
    if not os.path.exists(root):
        return files

    if target.get("kind") == "glob":
        pat = target.get("glob") or "*"
        try:
            for name in os.listdir(root):
                if not fnmatch.fnmatch(name.lower(), pat.lower()):
                    continue
                p = os.path.join(root, name)
                if os.path.isfile(p) and not is_symlink_or_junction(p):
                    files.append(p)
        except OSError:
            pass
        return files

    if target.get("kind") != "dir_contents":
        return files

    stack = [root]
    while stack and len(files) < limit:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    try:
                        if e.is_symlink() or is_symlink_or_junction(e.path):
                            continue
                        if e.is_dir(follow_symlinks=False):
                            stack.append(e.path)
                        elif e.is_file(follow_symlinks=False):
                            files.append(e.path)
                            if len(files) >= limit:
                                break
                    except OSError:
                        continue
        except (PermissionError, OSError):
            continue
    return files


# ---------------------------------------------------------------------------
# 全量扫描（带进度回调）
# ---------------------------------------------------------------------------
def scan_all(progress_cb=None):
    """扫描所有目标，返回结果列表。progress_cb(done, total, name)。并发扫描，8 线程。"""
    items = targets_mod.get_targets()
    total = len(items)
    results = []
    counter = {"done": 0}
    lock = threading.Lock()

    # 回收站查询必须在主线程做：放到工作线程里调 Shell API 会让进程直接崩溃
    rb_info = None
    try:
        rb_info = recyclebin_info()
    except Exception:
        rb_info = {"size": 0, "count": 0}

    def work(t):
        size, count = 0, 0
        try:
            if t["kind"] == "recyclebin":
                rb = rb_info or {"size": 0, "count": 0}
                size, count = rb["size"], rb["count"]
            elif t["kind"] == "none":
                size, count = walk_stats(t["path"], None)
                if os.path.isfile(t["path"]):
                    try:
                        size = os.path.getsize(t["path"])
                        count = 1
                    except OSError:
                        pass
            else:
                size, count = walk_stats(t["path"], t.get("glob"))
        except Exception:
            pass
        with lock:
            counter["done"] += 1
            if progress_cb:
                progress_cb(counter["done"], total, t["name"])
        return size, count

    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = [(t, ex.submit(work, t)) for t in items]
        for t, f in futs:
            try:
                size, count = f.result()
            except Exception:
                size, count = 0, 0
            # 空目标不展示，避免列表被 0 B 项淹掉
            if size == 0 and count == 0:
                continue
            results.append({
                "id": t["id"],
                "name": t["name"],
                "path": t["path"],
                "risk": t["risk"],
                "category": t["category"],
                "desc": t["desc"],
                "kind": t["kind"],
                "size": size,
                "count": count,
                "deletable": t["risk"] in ("safe", "caution") and t["kind"] != "none",
            })
    if progress_cb:
        progress_cb(total, total, "完成")
    results.sort(key=lambda x: ({"safe": 0, "caution": 1, "report": 2}[x["risk"]], -x["size"]))
    return results


# ---------------------------------------------------------------------------
# 大文件扫描（只报告，辅助判断）
# ---------------------------------------------------------------------------
SKIP_DIR_NAMES = {
    "windows", "program files", "program files (x86)", "programdata",
    "$recycle.bin", "system volume information", "appdata", "node_modules",
    ".git", "windows.old", "$windows.~bt", "$windows.~ws",
}


def scan_large_files(root=None, min_size=300 * 1024 * 1024, limit=40, progress_cb=None):
    """扫描用户目录下的大文件，供 AI 与用户判断。只读，绝不删除。"""
    root = root or os.environ.get("USERPROFILE") or r"C:\Users"
    found = []

    def _walk(base, depth=0):
        if depth > 5 or len(found) > limit * 6:
            return
        try:
            with os.scandir(base) as it:
                for e in it:
                    try:
                        if e.is_symlink() or is_symlink_or_junction(e.path):
                            continue
                        if e.is_dir(follow_symlinks=False):
                            if e.name.lower() in SKIP_DIR_NAMES:
                                continue
                            _walk(e.path, depth + 1)
                        elif e.is_file(follow_symlinks=False):
                            sz = e.stat(follow_symlinks=False).st_size
                            if sz >= min_size:
                                found.append({"path": e.path, "size": sz})
                                if progress_cb:
                                    progress_cb(len(found))
                    except OSError:
                        continue
        except (PermissionError, OSError):
            return

    _walk(root)
    found.sort(key=lambda x: -x["size"])
    return found[:limit]
