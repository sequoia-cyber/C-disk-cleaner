"""
安全护栏：所有删除路径必须经过这里校验。

设计原则（三层防御）：
1. 白名单：只能删除扫描任务声明的根目录内的文件，前端无法凭空构造路径。
2. 黑名单：系统关键目录、用户个人数据目录绝对禁止，即使白名单命中也拒绝。
3. 形态校验：拒绝符号链接/junction 穿越，拒绝根目录本身。
"""

import os
import ntpath

# ---------------------------------------------------------------------------
# 绝对禁止的路径（即使落在扫描根内也一律拒绝）
# 用户个人数据 + 系统核心，任何一条命中即拒删
# ---------------------------------------------------------------------------
NEVER_DIRS = [
    r"C:\Windows\System32",
    r"C:\Windows\SysWOW64",
    r"C:\Windows\WinSxS",
    r"C:\Windows\Fonts",
    r"C:\Windows\assembly",
    r"C:\Windows\servicing",
    r"C:\Windows\Boot",
    r"C:\Windows\System32\config",
    r"C:\Program Files",
    r"C:\Program Files (x86)",
    r"C:\ProgramData\Microsoft\Crypto",
    r"C:\ProgramData\Microsoft\Protect",
    r"C:\Users\All Users",
    r"C:\System Volume Information",
    r"C:\Recovery",
    r"C:\Boot",
]

# 用户目录下永不触碰的子目录名（相对 C:\Users\<name>\）
NEVER_USER_SUBDIRS = {
    "documents", "desktop", "pictures", "videos", "music", "favorites",
    "contacts", "links", "searches", "saved games", "onedrive", "dropbox",
    "downloads",  # 下载目录只报告不删除
    ".ssh", ".gnupg", ".aws", ".azure", ".kube", ".password-store",
    "appdata\\roaming\\microsoft\\crypto",
    "appdata\\roaming\\microsoft\\protect",
    "appdata\\roaming\\microsoft\\systemcertificates",
}

# 只精确匹配、不匹配子目录的（AppData 本身不能清，但 AppData\Local\uv\cache 可以）
NEVER_USER_EXACT = {
    "appdata",
    "appdata\\local",
    "appdata\\roaming",
    "appdata\\locallow",
}

# 绝对禁止的文件名（系统核心文件）
NEVER_FILES = {
    "bootmgr", "bootnxt", "ntldr", "ntdetect.com", "pagefile.sys",
    "hiberfil.sys", "swapfile.sys", "bootsect.bak", "ntuser.dat",
}

# 精确匹配禁止（只禁本身，不禁子目录 —— 例如 C:\Windows\Temp 是要放行的）
NEVER_EXACT = [
    r"C:\Windows",
    r"C:\ProgramData",
    r"C:\Users",
    r"C:\Program Files",
    r"C:\Program Files (x86)",
]
_NEVER_EXACT_NORM = {ntpath.normcase(ntpath.normpath(p)) for p in NEVER_EXACT}


def _norm(p):
    """规范化路径用于比较：展开、去尾斜杠、统一大小写。"""
    if not p:
        return ""
    p = os.path.expandvars(os.path.expanduser(str(p)))
    try:
        p = os.path.normpath(p)
    except Exception:
        return ""
    return ntpath.normcase(p)


def _real(p):
    """解析为真实长路径（展开 8.3 短名、解析链接），失败时退回 _norm。"""
    n = _norm(p)
    if not n:
        return ""
    try:
        return ntpath.normcase(os.path.normpath(os.path.realpath(os.path.expandvars(str(p)))))
    except Exception:
        return n


def _is_under(child, parent):
    """child 是否在 parent 之下（含相等）。"""
    if not child or not parent:
        return False
    if child == parent:
        return True
    return child.startswith(parent.rstrip("\\") + "\\")


def protected_reason(path):
    """如果 path 属于禁区，返回原因字符串；否则返回 None。"""
    n = _norm(path)
    if not n:
        return "路径无效"

    base = ntpath.basename(n)

    # 系统核心文件名
    if base in NEVER_FILES:
        return f"系统核心文件（{base}），禁止删除"

    # 根目录本身
    if ntpath.dirname(n) == n:
        return "这是驱动器根目录，禁止删除"

    # 精确禁止的顶层目录
    if n in _NEVER_EXACT_NORM:
        return f"{path} 是系统级根目录，禁止整目录清理"

    # 绝对禁止目录
    for d in NEVER_DIRS:
        if _is_under(n, _norm(d)):
            return f"位于系统/程序保护目录 {d}"

    # 用户个人目录
    users_root = _norm(os.path.join(os.environ.get("SystemDrive", "C:") + "\\", "Users"))
    if _is_under(n, users_root):
        rel = n[len(users_root) + 1:]
        if not rel:
            return "这是用户目录根，禁止删除"
        parts = rel.split("\\")
        if len(parts) == 1:
            return "这是用户主目录，禁止整目录清理"
        sub = "\\".join(parts[1:])
        if sub in NEVER_USER_EXACT:
            return f"不能清空整个 {sub} 目录"
        for guard in NEVER_USER_SUBDIRS:
            if sub == guard or sub.startswith(guard + "\\"):
                return f"位于用户个人数据目录（{guard}），禁止删除"
        if parts[1].lower() in NEVER_FILES:
            return "用户配置文件，禁止删除"

    # 注册表 hive / 事件日志等
    if n.endswith(("\\ntuser.dat", "\\ntuser.dat.log1", "\\ntuser.dat.log2")):
        return "用户注册表文件，禁止删除"

    return None


def is_deletable(path, allowed_roots):
    """
    唯一删除入口。返回 (ok, reason)。
    allowed_roots: 本次扫描任务声明的根目录列表（字符串）。
    """
    n = _norm(path)
    if not n:
        return False, "路径无效"
    if not os.path.lexists(os.path.expandvars(str(path))):
        return False, "文件不存在"

    # 解析为真实长路径（8.3 短名 -> 长名，链接 -> 目标）
    rn = _real(path)
    if not rn:
        return False, "无法解析真实路径"

    roots = [_real(r) for r in allowed_roots if r]
    if not roots:
        return False, "未声明授权范围"
    if not any(_is_under(rn, root) for root in roots):
        return False, "路径不在本次扫描授权范围内"

    reason = protected_reason(rn)
    if reason:
        return False, reason

    return True, ""


def is_symlink_or_junction(path):
    try:
        if os.path.islink(path):
            return True
        if hasattr(os.path, "isjunction") and os.path.isjunction(path):
            return True
    except OSError:
        pass
    return False
