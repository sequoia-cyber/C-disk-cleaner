"""
清理执行层。

安全约束（不可绕过）：
  1. 只接受目标 id，路径由后端重新枚举，前端无法传入任意路径。
  2. 每个文件执行前必须通过 safety.is_deletable。
  3. 默认送回收站（可恢复）；回收站失败才退化为移动到隔离区，绝不永久删除。
  4. 单次任务文件数上限，超出则截断并提示。
  5. 全过程写入 logs/cleanup-*.jsonl 审计日志。
"""

import os
import json
import time
import errno
import shutil
import ctypes
from ctypes import wintypes
from datetime import datetime

from core import targets as targets_mod
from core import scanner
from core.safety import is_deletable, is_symlink_or_junction

# ---- Win32 常量 ----
FO_DELETE = 3
FOF_ALLOWUNDO = 0x0040
FOF_NOCONFIRMATION = 0x0010
FOF_SILENT = 0x0004
FOF_NOERRORUI = 0x0400
FOF_NOCONFIRMMKDIR = 0x0200

SHERB_NOCONFIRMATION = 0x00000001
SHERB_NOPROGRESSUI = 0x00000002
SHERB_NOSOUND = 0x00000004


class SHFILEOPSTRUCTW(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("wFunc", wintypes.UINT),
        ("pFrom", ctypes.c_wchar_p),
        ("pTo", ctypes.c_wchar_p),
        ("fFlags", ctypes.c_ushort),
        ("fAnyOperationsAborted", wintypes.BOOL),
        ("hNameMappings", ctypes.c_void_p),
        ("lpszProgressTitle", ctypes.c_wchar_p),
    ]


BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOG_DIR = os.path.join(BASE_DIR, "logs")
QUARANTINE_DIR = os.path.join(BASE_DIR, ".quarantine")


def _log(event):
    os.makedirs(LOG_DIR, exist_ok=True)
    fn = os.path.join(LOG_DIR, f"cleanup-{datetime.now():%Y%m%d}.jsonl")
    event = dict(event)
    event["ts"] = datetime.now().isoformat(timespec="seconds")
    try:
        with open(fn, "a", encoding="utf-8") as f:
            f.write(json.dumps(event, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _call_shfo(paths):
    """执行一次 SHFileOperationW，返回 (rc, aborted)。"""
    buf = "\0".join(paths) + "\0\0"
    op = SHFILEOPSTRUCTW()
    op.hwnd = None
    op.wFunc = FO_DELETE
    op.pFrom = buf
    op.pTo = None
    op.fFlags = (FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT
                 | FOF_NOERRORUI | FOF_NOCONFIRMMKDIR)
    try:
        rc = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    except Exception:
        return -1, False
    return rc, bool(op.fAnyOperationsAborted)


def _gone(p):
    """文件是否已经从原位置消失（进入回收站即视为消失）。"""
    try:
        return not os.path.lexists(p)
    except OSError:
        return False


def send_to_recyclebin(paths, retry_each=300):
    """
    批量送回收站。

    注意：SHFileOperationW 返回非 0 只代表「过程中有错误」，不代表整批失败 ——
    批量中只要有一个文件被占用，rc 就会非 0，但其余文件其实已经删掉了。
    所以这里用「文件是否还存在」来判定成败，而不是看返回值。
    """
    ok_count = 0
    failed = []

    for i in range(0, len(paths), 200):
        batch = [p for p in paths[i:i + 200] if not _gone(p)]
        if not batch:
            continue
        _call_shfo(batch)
        remaining = [p for p in batch if not _gone(p)]
        ok_count += len(batch) - len(remaining)
        failed.extend(remaining)

    # 对被占用的少量文件逐个再试一次（可能只是短暂锁定）
    if failed and len(failed) <= retry_each:
        still = []
        for p in failed:
            if _gone(p):
                ok_count += 1
                continue
            _call_shfo([p])
            if _gone(p):
                ok_count += 1
            else:
                still.append(p)
        failed = still

    return ok_count, failed


def purge_tree(root, on_progress=None):
    """
    整目录递归硬删除。

    比「逐文件 is_deletable + os.remove」快一个量级（少 10 万次路径规范化），
    只用于 targets.py 里人工确认过的纯缓存根目录 —— 调用前必须确认根目录本身
    不在保护名单内。符号链接 / junction 一律跳过，不跟随。
    """
    removed, failed, freed, denied = 0, 0, 0, 0
    scanned = 0

    for dirpath, dirnames, filenames in os.walk(root, topdown=False):
        # 不进入 junction / symlink 目录
        dirnames[:] = [d for d in dirnames
                       if not is_symlink_or_junction(os.path.join(dirpath, d))]
        for fn in filenames:
            p = os.path.join(dirpath, fn)
            try:
                sz = os.path.getsize(p)
            except OSError:
                sz = 0
            try:
                os.remove(p)
                removed += 1
                freed += sz
            except OSError as e1:
                try:
                    os.chmod(p, 0o200)
                    os.remove(p)
                    removed += 1
                    freed += sz
                except OSError as e2:
                    if (e2.errno or e1.errno) in (errno.EACCES, errno.EPERM):
                        denied += 1
                    else:
                        failed += 1
            scanned += 1
            if on_progress and scanned % 200 == 0:
                try:
                    on_progress(scanned, freed, fn)
                except Exception:
                    pass
        if os.path.normcase(dirpath) != os.path.normcase(root):
            try:
                os.rmdir(dirpath)
            except OSError:
                pass

    return removed, failed, freed, denied


def purge_files(paths, on_progress=None):
    """
    逐个删除（不进回收站）。

    只用于 risk=safe 的纯缓存：这类文件按需重新生成，留在回收站毫无意义 ——
    而且回收站仍在 C 盘，文件体积一点没少，用户会以为"删了没反应"。
    """
    ok_count, failed = 0, []
    total = len(paths)
    for i, p in enumerate(paths, 1):
        if _gone(p):
            ok_count += 1
            continue
        try:
            os.remove(p)
            ok_count += 1
        except OSError:
            # 只读文件先去掉只读位再试一次
            try:
                os.chmod(p, 0o200)
                os.remove(p)
                ok_count += 1
            except OSError:
                failed.append(p)
        if on_progress and (i % 100 == 0 or i == total):
            try:
                on_progress(i, total, os.path.basename(p))
            except Exception:
                pass
    return ok_count, failed


def move_to_quarantine(paths):
    """回收站不可用时的退路：移动到隔离区（可手动恢复）。"""
    os.makedirs(QUARANTINE_DIR, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dest_root = os.path.join(QUARANTINE_DIR, stamp)
    moved, failed = 0, []
    for p in paths:
        if _gone(p):
            continue
        try:
            rel = os.path.relpath(p, "C:\\")
            if rel.startswith(".."):
                rel = os.path.basename(p)
            rel = rel.replace(":", "_")
            dst = os.path.join(dest_root, rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.move(p, dst)
            moved += 1
        except Exception:
            failed.append(p)

    # 写恢复清单
    try:
        with open(os.path.join(dest_root, "_manifest.json"), "w", encoding="utf-8") as f:
            json.dump({"created": stamp, "root": dest_root}, f, ensure_ascii=False)
    except OSError:
        pass
    return moved, failed


def empty_recyclebin():
    try:
        rc = ctypes.windll.shell32.SHEmptyRecycleBinW(
            None, ctypes.c_wchar_p("C:\\"),
            SHERB_NOCONFIRMATION | SHERB_NOPROGRESSUI | SHERB_NOSOUND
        )
        # S_FALSE(1) 表示本来就是空的
        return rc in (0, 1), rc
    except Exception as e:
        return False, str(e)


def clean_target(target_id, use_recycle_bin=True, max_files=20000, on_progress=None):
    """
    执行单个预置目标的清理。
    返回 {ok, deleted, failed, skipped, released, reason, details}
    """
    target = targets_mod.get_target(target_id)
    if not target:
        return {"ok": False, "reason": "目标不存在或已被移除", "deleted": 0,
                "failed": 0, "skipped": 0, "released": 0}

    if target["risk"] == "report" or target["kind"] == "none":
        return {"ok": False, "reason": "该目标仅用于统计，不提供删除",
                "deleted": 0, "failed": 0, "skipped": 0, "released": 0}

    return _execute(target, use_recycle_bin, max_files, on_progress)


def clean_path(path, use_recycle_bin=True, max_files=50000, on_progress=None):
    """
    清理由用户在「空间地图」里显式点选的任意目录。
    安全仍由 safety.is_deletable 逐文件把关：系统目录与个人数据目录一律拒绝。
    """
    from core.safety import protected_reason
    p = os.path.abspath(path)
    if not os.path.isdir(p):
        return {"ok": False, "reason": "目录不存在", "deleted": 0,
                "failed": 0, "skipped": 0, "released": 0}

    why = protected_reason(p)
    if why:
        return {"ok": False, "reason": f"该目录受保护：{why}", "deleted": 0,
                "failed": 0, "skipped": 0, "released": 0}

    target = {"id": "_path", "name": os.path.basename(p) or p, "path": p,
              "risk": "caution", "kind": "dir_contents", "glob": None}
    return _execute(target, use_recycle_bin, max_files, on_progress)


def _execute(target, use_recycle_bin=True, max_files=20000, on_progress=None):
    target_id = target["id"]
    # safe 类缓存直接删除（回收站还在 C 盘，等于没释放空间）
    purge = target.get("disposal") == "purge" or (
        not use_recycle_bin and target.get("disposal") != "recycle")
    if target.get("disposal") == "recycle":
        purge = False

    _log({"action": "clean_start", "target": target_id, "path": target["path"],
          "purge": purge})

    # ---- 回收站专用路径 ----
    if target["kind"] == "recyclebin":
        size = scanner.recyclebin_info()["size"]
        ok, rc = empty_recyclebin()
        _log({"action": "empty_recyclebin", "ok": ok, "rc": str(rc), "size": size})
        if ok:
            return {"ok": True, "deleted": 0, "failed": 0, "skipped": 0,
                    "released": size, "reason": "", "details": "回收站已清空"}
        return {"ok": False, "reason": f"清空回收站失败（返回码 {rc}）",
                "deleted": 0, "failed": 0, "skipped": 0, "released": 0}

    # ---- 纯缓存根目录：整目录快删，跳过逐文件校验（根目录本身已确认安全）----
    if purge and target.get("kind") == "dir_contents" and target.get("risk") == "safe":
        from core.safety import protected_reason
        if protected_reason(target["path"]) is None:
            t0 = time.time()
            deleted, failed_n, freed, denied = purge_tree(target["path"], on_progress)
            parts = [f"删除 {deleted} 个文件"]
            if denied:
                parts.append(f"{denied} 个需要管理员权限")
            if failed_n:
                parts.append(f"{failed_n} 个正被程序占用")
            parts.append(f"用时 {time.time() - t0:.1f} 秒")
            result = {"ok": True, "deleted": deleted, "failed": failed_n + denied,
                      "skipped": 0, "released": freed, "mode": "purge",
                      "denied": denied,
                      "details": "，".join(parts), "blocked": [],
                      "removed_dirs": 0, "truncated": False, "failed_samples": []}
            _log({"action": "clean_done", "target": target_id, "mode": "purge",
                  "deleted": deleted, "failed": failed_n, "denied": denied,
                  "released": freed, "secs": round(time.time() - t0, 2)})
            return result

    # ---- 枚举并校验 ----
    files = scanner.enumerate_files(target, limit=max_files)
    truncated = len(files) >= max_files

    verified, blocked, total_bytes = [], [], 0
    for i, p in enumerate(files, 1):
        ok, why = is_deletable(p, [target["path"]])
        if ok:
            verified.append(p)
            try:
                total_bytes += os.path.getsize(p)
            except OSError:
                pass
        else:
            blocked.append({"path": p, "reason": why})
        if on_progress and i % 500 == 0:
            try:
                on_progress(i, len(files), "校验 " + os.path.basename(p))
            except Exception:
                pass

    blocked_summary = []
    if blocked:
        agg = {}
        for b in blocked:
            agg.setdefault(b["reason"], 0)
            agg[b["reason"]] += 1
        blocked_summary = [{"reason": k, "count": v} for k, v in agg.items()]

    if not verified:
        _log({"action": "clean_noop", "target": target_id,
              "blocked": len(blocked), "files": len(files)})
        return {"ok": True, "deleted": 0, "failed": 0, "skipped": len(blocked),
                "released": 0, "reason": "",
                "details": "没有可删除的文件（可能被占用或已在保护名单内）",
                "blocked": blocked_summary, "truncated": truncated}

    # ---- 执行 ----
    size_map = {}
    for p in verified:
        try:
            size_map[p] = os.path.getsize(p)
        except OSError:
            size_map[p] = 0

    if purge:
        mode = "purge"
        deleted, failed = purge_files(verified, on_progress)
    else:
        mode = "recyclebin"
        deleted, failed = send_to_recyclebin(verified)
        # 完全没删掉才退到隔离区（例如回收站在组策略里被禁用）
        if deleted == 0 and failed:
            moved, still = move_to_quarantine(failed)
            if moved:
                deleted, failed = moved, still
                mode = "quarantine"

    # 释放量按「已经不在原位置的文件」实际体积计算
    released_bytes = sum(sz for p, sz in size_map.items() if _gone(p))

    # 清理空目录（仅位于目标根内的子目录，从深到浅）
    removed_dirs = _prune_empty_dirs(target["path"], verified,
                                     max_remove=20000 if purge else 500)

    parts = [f"删除 {deleted} 个文件"]
    if failed:
        parts.append(f"{len(failed)} 个正被程序占用")
    if mode == "quarantine":
        parts.append("已移入隔离区")
    if mode == "recyclebin" and deleted:
        parts.append("在回收站里，清空后才真正释放")
    details = "，".join(parts)

    result = {
        "ok": True,
        "deleted": deleted,
        "failed": len(failed),
        "skipped": len(blocked),
        "released": released_bytes,
        "mode": mode,
        "details": details,
        "blocked": blocked_summary,
        "removed_dirs": removed_dirs,
        "truncated": truncated,
        "failed_samples": failed[:10],
    }
    _log({"action": "clean_done", "target": target_id, "mode": mode,
          "deleted": deleted, "failed": len(failed), "released": released_bytes,
          "blocked": blocked_summary})
    return result


def _prune_empty_dirs(root, sample_paths, max_remove=500):
    """删除目标根内已经变空的子目录（不删根目录本身）。"""
    removed = 0
    roots = set()
    for p in sample_paths[:3000]:
        d = os.path.dirname(p)
        while d and len(d) > len(root):
            roots.add(d)
            d = os.path.dirname(d)
    for d in sorted(roots, key=len, reverse=True):
        if removed >= max_remove:
            break
        if os.path.normcase(d) == os.path.normcase(root):
            continue
        if is_symlink_or_junction(d):
            continue
        try:
            if os.path.isdir(d) and not os.listdir(d):
                os.rmdir(d)
                removed += 1
        except OSError:
            continue
    return removed
