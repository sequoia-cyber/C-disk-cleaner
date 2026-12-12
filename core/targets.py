"""
扫描目标定义。

risk 三档：
  safe    —— 纯缓存/临时文件，删除无副作用，可批量勾选
  caution —— 可能含个人设置或需要重建，必须逐项确认
  report  —— 只统计不删除（休眠文件、页面文件、下载目录等），用于给用户看

kind：
  dir_contents —— 删除目录内的所有文件（保留目录本身）
  glob         —— 按通配符匹配文件后删除
  recyclebin   —— 回收站，走专用 API
  none         —— 仅报告
"""

import os

USER = os.environ.get("USERPROFILE", r"C:\Users\Default")
LOCAL = os.environ.get("LOCALAPPDATA", os.path.join(USER, "AppData", "Local"))
ROAMING = os.environ.get("APPDATA", os.path.join(USER, "AppData", "Roaming"))
PROGRAMDATA = os.environ.get("ProgramData", r"C:\ProgramData")


def T(tid, name, path, risk, category, desc, kind="dir_contents", glob=None,
      disposal=None):
    """
    disposal 决定删除去向：
      purge   —— 直接删除，立即释放空间（纯缓存类，按需重新生成）
      recycle —— 送回收站，可恢复，但清空回收站前不释放空间
    默认：safe 走 purge，其余走 recycle。
    """
    if disposal is None:
        disposal = "purge" if risk == "safe" and kind != "recyclebin" else "recycle"
    return {
        "id": tid,
        "name": name,
        "path": path,
        "risk": risk,
        "category": category,
        "desc": desc,
        "kind": kind,
        "glob": glob,
        "disposal": disposal,
    }


TARGETS = [
    # ---------------- 系统临时 ----------------
    T("user_temp", "用户临时文件", os.environ.get("TEMP", os.path.join(LOCAL, "Temp")),
      "safe", "系统临时", "程序运行时产生的临时文件，重启后大多可弃"),
    T("win_temp", "Windows 临时文件", r"C:\Windows\Temp",
      "safe", "系统临时", "系统与安装程序共用的临时目录"),
    T("system_temp", "SystemTemp 临时目录", r"C:\Windows\SystemTemp",
      "safe", "系统临时", "Windows 11 新增的系统级临时目录"),
    T("win_update", "Windows 更新下载缓存", r"C:\Windows\SoftwareDistribution\Download",
      "safe", "系统更新", "已安装更新的安装包残留，可重新下载"),
    T("delivery_opt", "传递优化缓存", r"C:\Windows\SoftwareDistribution\DeliveryOptimization",
      "safe", "系统更新", "更新分发 P2P 缓存，删除不影响已装更新"),
    T("win_old", "旧系统备份 Windows.old", r"C:\Windows.old",
      "caution", "系统更新", "系统升级前的旧版本，删除后无法回退系统"),
    T("bt_folder", "升级临时目录 $WINDOWS.~BT", r"C:\$WINDOWS.~BT",
      "caution", "系统更新", "功能更新过程中的临时数据"),
    T("ws_folder", "升级临时目录 $WINDOWS.~WS", r"C:\$WINDOWS.~WS",
      "caution", "系统更新", "功能更新过程中的临时数据"),
    T("dism_temp", "组件安装临时文件", r"C:\Windows\Logs\CBS",
      "safe", "系统日志", "组件服务日志，可安全清除"),

    # ---------------- 崩溃与诊断 ----------------
    T("crashdumps", "应用崩溃转储", os.path.join(LOCAL, "CrashDumps"),
      "safe", "崩溃诊断", "程序崩溃时生成的内存快照"),
    T("minidump", "系统小型转储", r"C:\Windows\Minidump",
      "safe", "崩溃诊断", "蓝屏时生成的小型转储文件"),
    T("wer", "错误报告队列", os.path.join(PROGRAMDATA, "Microsoft", "Windows", "WER"),
      "safe", "崩溃诊断", "Windows 错误报告待上传数据"),
    T("memory_dmp", "内存转储 MEMORY.DMP", r"C:\Windows\MEMORY.DMP",
      "caution", "崩溃诊断", "完整内存转储，体积可能达数 GB"),
    T("prefetch", "预读取文件 Prefetch", r"C:\Windows\Prefetch",
      "caution", "系统日志", "加速启动的缓存，删除后首次启动会略慢"),

    # ---------------- 浏览器 ----------------
    T("edge_cache", "Edge 缓存", os.path.join(LOCAL, "Microsoft", "Edge", "User Data", "Default", "Cache"),
      "safe", "浏览器", "网页缓存，删除后网站需重新加载"),
    T("edge_code_cache", "Edge 脚本缓存", os.path.join(LOCAL, "Microsoft", "Edge", "User Data", "Default", "Code Cache"),
      "safe", "浏览器", "JS 编译缓存"),
    T("edge_gpu", "Edge GPU 缓存", os.path.join(LOCAL, "Microsoft", "Edge", "User Data", "Default", "GPUCache"),
      "safe", "浏览器", "显卡着色器缓存"),
    T("chrome_cache", "Chrome 缓存", os.path.join(LOCAL, "Google", "Chrome", "User Data", "Default", "Cache"),
      "safe", "浏览器", "网页缓存，删除后网站需重新加载"),
    T("chrome_code_cache", "Chrome 脚本缓存", os.path.join(LOCAL, "Google", "Chrome", "User Data", "Default", "Code Cache"),
      "safe", "浏览器", "JS 编译缓存"),
    T("inetcache", "IE/系统网络缓存", os.path.join(LOCAL, "Microsoft", "Windows", "INetCache"),
      "safe", "浏览器", "系统级网页缓存"),

    # ---------------- 缩略图与图标 ----------------
    T("thumbcache", "缩略图缓存", os.path.join(LOCAL, "Microsoft", "Windows", "Explorer"),
      "safe", "资源管理器", "文件夹预览缩略图数据库，会自动重建",
      kind="glob", glob="thumbcache_*.db"),
    T("iconcache", "图标缓存", os.path.join(LOCAL, "IconCache.db"),
      "safe", "资源管理器", "桌面图标缓存，会自动重建", kind="glob", glob="IconCache.db"),

    # ---------------- 开发工具 ----------------
    T("npm_cache", "npm 缓存", os.path.join(LOCAL, "npm-cache"),
      "safe", "开发工具", "npm 包缓存，可重新下载"),
    T("pip_cache", "pip 缓存", os.path.join(LOCAL, "pip", "Cache"),
      "safe", "开发工具", "Python 包缓存，可重新下载"),
    T("uv_cache", "uv 包缓存", os.path.join(LOCAL, "uv", "cache"),
      "safe", "开发工具", "uv 下载的 Python 包缓存，删除后按需重新下载"),
    T("yarn_cache", "Yarn 缓存", os.path.join(LOCAL, "Yarn", "Cache"),
      "safe", "开发工具", "Yarn 包缓存"),
    T("nuget_cache", "NuGet 包缓存", os.path.join(USER, ".nuget", "packages"),
      "caution", "开发工具", "NuGet 包缓存，离线项目可能受影响"),
    T("vscode_cache", "VS Code 缓存", os.path.join(ROAMING, "Code", "Cache"),
      "safe", "开发工具", "编辑器缓存"),
    T("vscode_cacheddata", "VS Code 编译缓存", os.path.join(ROAMING, "Code", "CachedData"),
      "safe", "开发工具", "扩展宿主编译缓存"),
    T("gradle_cache", "Gradle 缓存", os.path.join(USER, ".gradle", "caches"),
      "caution", "开发工具", "构建缓存，删除后首次构建变慢"),
    T("jetbrains_cache", "JetBrains IDE 缓存", os.path.join(LOCAL, "JetBrains"),
      "caution", "开发工具", "IDE 索引与缓存，删除后需重建索引"),
    T("codex_cache", "Codex 运行时缓存", os.path.join(USER, ".cache", "codex-runtimes"),
      "safe", "开发工具", "AI 编码工具下载的运行时，可按需重新获取"),
    T("puppeteer_cache", "Puppeteer 浏览器缓存", os.path.join(USER, ".cache", "puppeteer"),
      "safe", "开发工具", "自动化测试用的浏览器内核，可重新下载"),
    T("hf_cache", "HuggingFace 模型缓存", os.path.join(USER, ".cache", "huggingface"),
      "caution", "开发工具", "下载的 AI 模型文件，删除后需重新下载"),

    # ---------------- 显卡 ----------------
    T("nvidia_dxcache", "NVIDIA 着色器缓存", os.path.join(LOCAL, "NVIDIA", "DXCache"),
      "safe", "显卡", "DirectX 着色器缓存，游戏与视频会自动重建"),
    T("nvidia_glcache", "NVIDIA OpenGL 缓存", os.path.join(LOCAL, "NVIDIA", "GLCache"),
      "safe", "显卡", "OpenGL 着色器缓存，自动重建"),
    T("amd_cache", "AMD 着色器缓存", os.path.join(LOCAL, "AMD", "DxCache"),
      "safe", "显卡", "AMD 显卡着色器缓存"),

    # ---------------- 应用缓存 ----------------
    T("seewo_data", "希沃白板 EasiNote5", os.path.join(ROAMING, "Seewo", "EasiNote5"),
      "caution", "应用数据", "希沃白板的课件与缓存，可能含未同步的课件"),
    T("docker_data", "Docker 本地数据", os.path.join(LOCAL, "Docker"),
      "caution", "应用数据", "容器镜像与卷，删除后容器环境需要重建"),
    T("ollama_models", "Ollama 模型文件", os.path.join(USER, ".ollama", "models"),
      "caution", "应用数据", "本地大模型权重，删除后需重新 pull"),
    T("emulator_data", "Android 模拟器镜像",
      os.path.join(LOCAL, "Packages", "Microsoft.MicrosoftEmulator_8wekyb3d8bbwe"),
      "caution", "应用数据", "Windows 安卓子系统镜像，不使用可释放"),
    T("teams_cache", "Teams 缓存", os.path.join(ROAMING, "Microsoft", "Teams"),
      "caution", "应用缓存", "Teams 本地缓存，删除后需重新登录"),
    T("discord_cache", "Discord 缓存", os.path.join(ROAMING, "discord", "Cache"),
      "safe", "应用缓存", "聊天图片与媒体缓存"),
    T("slack_cache", "Slack 缓存", os.path.join(ROAMING, "Slack", "Cache"),
      "safe", "应用缓存", "聊天缓存"),
    T("spotify_cache", "Spotify 缓存", os.path.join(LOCAL, "Spotify", "Storage"),
      "safe", "应用缓存", "离线歌曲缓存"),
    T("wechat_cache", "微信缓存", os.path.join(USER, "Documents", "WeChat Files"),
      "report", "应用缓存", "微信聊天文件，含重要资料，请自行判断",
      kind="none"),

    # ---------------- 回收站 ----------------
    T("recyclebin", "回收站", r"C:\$Recycle.Bin",
      "caution", "回收站", "已删除文件，清空后不可恢复", kind="recyclebin"),

    # ---------------- 仅报告（不提供删除） ----------------
    T("hiberfil", "休眠文件 hiberfil.sys", r"C:\hiberfil.sys",
      "report", "系统文件", "休眠占用，如需释放请用 powercfg /h off 关闭休眠", kind="none"),
    T("pagefile", "虚拟内存 pagefile.sys", r"C:\pagefile.sys",
      "report", "系统文件", "虚拟内存文件，由系统托管，不建议手动删除", kind="none"),
    T("downloads", "下载文件夹", os.path.join(USER, "Downloads"),
      "report", "个人文件", "你的下载内容，只统计不删除，请自行整理", kind="none"),
]


def get_targets():
    """返回当前机器上真实存在的目标（路径存在才纳入）。"""
    out = []
    for t in TARGETS:
        p = os.path.expandvars(t["path"])
        if not os.path.exists(p):
            continue
        # 统一为真实长路径，避免 8.3 短名（ADMINI~1）带来比较与展示问题
        try:
            p = os.path.normpath(os.path.realpath(p))
        except Exception:
            p = os.path.normpath(p)
        item = dict(t)
        item["path"] = p
        out.append(item)
    return out


def get_target(tid):
    for t in get_targets():
        if t["id"] == tid:
            return t
    return None
