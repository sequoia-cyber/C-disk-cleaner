"""
C 盘清理器 —— 本地服务

纯标准库实现，无需 pip install。启动后浏览器打开 http://127.0.0.1:8777

安全设计：
  - 只监听 127.0.0.1
  - 所有写操作校验随机 token（注入到页面），防其他网页跨站调用
  - 删除操作必须带 confirm 字段
"""

import os
import sys
import json
import ctypes
import time
import threading
import secrets
import webbrowser
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
WEB_DIR = os.path.join(BASE_DIR, "web")
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")

sys.path.insert(0, BASE_DIR)

from core import scanner, cleaner, targets as targets_mod, ai_advisor, space  # noqa: E402

TOKEN = secrets.token_urlsafe(24)
LOCK = threading.Lock()
SPACE_CACHE = {}
SPACE_CACHE_TTL = 180  # 秒，避免重复扫描同一目录

STATE = {
    "scanning": False,
    "done": 0,
    "total": 0,
    "current": "",
    "results": [],
    "started_at": None,
    "finished_at": None,
    "scan_id": 0,
    "error": None,
    "ai": {},
}

# 清理任务：与扫描一样异步跑，前端轮询进度，避免长时间没有反馈
CLEAN = {
    "running": False,
    "job_id": 0,
    "done": 0,
    "total": 0,
    "current": "",
    "results": [],
    "total_released": 0,
    "started_at": None,
    "finished_at": None,
    "error": None,
    "kind": "targets",
}
CLEAN_LOCK = threading.Lock()
CACHE_AT = None

DEFAULT_CONFIG = {
    "server": {"host": "127.0.0.1", "port": 8777, "auto_open_browser": True},
    "ai": {"enabled": True, "endpoint": "", "model": "", "timeout": 90,
           "auto_scan_ports": [11434, 1234, 8080, 8000, 5000, 11435]},
    "safety": {"use_recycle_bin": True, "max_files_per_task": 20000,
               "require_confirm_for_caution": True},
}


def load_config():
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                user = json.load(f)
            for k, v in user.items():
                if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                    cfg[k].update(v)
                else:
                    cfg[k] = v
        except Exception:
            pass
    return cfg


def save_config(cfg):
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


# ---------------------------------------------------------------------------
# 后台扫描
# ---------------------------------------------------------------------------
def _scan_worker():
    def progress(done, total, name):
        with LOCK:
            STATE["done"] = done
            STATE["total"] = total
            STATE["current"] = name

    try:
        results = scanner.scan_all(progress)
        with LOCK:
            STATE["results"] = results
            STATE["finished_at"] = time.time()
            STATE["error"] = None
            # 扫描版本号在完成时自增：前端据此刷新列表
            STATE["scan_id"] = STATE.get("scan_id", 0) + 1
        _save_scan_cache(results)
    except Exception as e:
        with LOCK:
            STATE["error"] = f"{type(e).__name__}: {e}"
            STATE["finished_at"] = time.time()
    finally:
        with LOCK:
            STATE["scanning"] = False


SCAN_CACHE = os.path.join(BASE_DIR, "cache", "scan.json")


def _save_scan_cache(results):
    try:
        os.makedirs(os.path.dirname(SCAN_CACHE), exist_ok=True)
        with open(SCAN_CACHE, "w", encoding="utf-8") as f:
            json.dump({"at": time.time(), "results": results}, f, ensure_ascii=False)
    except OSError:
        pass


def _load_scan_cache():
    """上次扫描结果先顶上，页面秒开，随后后台再刷新一遍真实数据。"""
    global CACHE_AT
    try:
        with open(SCAN_CACHE, "r", encoding="utf-8") as f:
            data = json.load(f)
        res = data.get("results") or []
        if res:
            CACHE_AT = data.get("at")
            return res
    except Exception:
        pass
    return None


def start_scan(keep_results=True):
    with LOCK:
        if STATE["scanning"]:
            return False
        upd = {"scanning": True, "done": 0, "total": 0, "current": "准备中",
               "started_at": time.time(), "error": None}
        if not keep_results or not STATE.get("results"):
            upd.update({"results": [], "finished_at": None})
        STATE.update(upd)
    threading.Thread(target=_scan_worker, daemon=True).start()
    return True


# ---------------------------------------------------------------------------
# 后台清理
# ---------------------------------------------------------------------------
def _clean_worker(job):
    cfg = load_config()
    use_rb = bool(cfg["safety"].get("use_recycle_bin", True))
    limit = int(cfg["safety"].get("max_files_per_task", 20000))
    results = []
    total_released = 0

    ids = ["_path"] if job["kind"] == "path" else (job.get("ids") or [])[:60]

    # 按目标体积做进度权重，百分比才有意义，ETA 才准
    with LOCK:
        size_map = {r["id"]: (r.get("size") or 0) for r in (STATE.get("results") or [])}
    if job["kind"] == "path":
        try:
            size_map["_path"] = space.dir_size(job["path"])[0]
        except Exception:
            size_map["_path"] = 0

    weights = [size_map.get(i, 0) for i in ids]
    bytes_total = sum(weights)
    finished_bytes = [0]

    def push(label, cur_bytes):
        with CLEAN_LOCK:
            done_bytes = finished_bytes[0] + max(0, cur_bytes or 0)
            CLEAN["bytes_done"] = done_bytes
            CLEAN["bytes_total"] = bytes_total
            if bytes_total > 0:
                pct = min(0.995, done_bytes / bytes_total)
            else:
                pct = min(0.995, CLEAN["done"] / max(1, CLEAN["total"]))
            CLEAN["pct"] = round(pct * 100, 1)
            elapsed = max(0.2, time.time() - (CLEAN.get("started_at") or time.time()))
            if pct > 0.02:
                raw = elapsed * (1 - pct) / pct
                prev = CLEAN.get("eta")
                # 平滑一下，避免数字乱跳
                CLEAN["eta"] = int(raw if not prev else prev * 0.45 + raw * 0.55)
            CLEAN["current"] = label

    def make_progress(label):
        def cb(scanned, freed, cur):
            push(f"{label} · {cur}" if cur else label, freed)
        return cb

    try:
        if job["kind"] == "path":
            p = job["path"]
            label = os.path.basename(p.rstrip("\\")) or p
            r = cleaner.clean_path(p, use_recycle_bin=use_rb,
                                   max_files=50000, on_progress=make_progress(label))
            r["id"] = "_path"
            r["label"] = label
            results.append(r)
            total_released = r.get("released", 0)
            with CLEAN_LOCK:
                CLEAN["done"] = 1
        else:
            for i, tid in enumerate(ids, 1):
                tgt = targets_mod.get_target(tid)
                label = tgt["name"] if tgt else tid
                push(label, 0)
                r = cleaner.clean_target(tid, use_recycle_bin=use_rb,
                                         max_files=limit,
                                         on_progress=make_progress(label))
                r["id"] = tid
                r["label"] = label
                total_released += r.get("released", 0)
                results.append(r)
                finished_bytes[0] += weights[i - 1] or r.get("released", 0)
                with CLEAN_LOCK:
                    CLEAN["done"] = i
                push(label, 0)

        with CLEAN_LOCK:
            CLEAN["results"] = results
            CLEAN["total_released"] = total_released
            CLEAN["current"] = ""
            CLEAN["pct"] = 100.0
            CLEAN["eta"] = 0
            CLEAN["finished_at"] = time.time()
            CLEAN["error"] = None
    except BaseException as e:
        # 用 BaseException：SystemExit / KeyboardInterrupt 也必须让前端看到结束状态，
        # 否则界面会永远停在「处理中」。
        with CLEAN_LOCK:
            CLEAN["results"] = results
            CLEAN["total_released"] = total_released
            CLEAN["error"] = f"{type(e).__name__}: {e}" if str(e) else f"{type(e).__name__}"
            CLEAN["finished_at"] = time.time()
    finally:
        with CLEAN_LOCK:
            CLEAN["running"] = False


def start_clean(kind, ids=None, path=None):
    """启动后台清理任务。返回 (ok, job_id)。"""
    with CLEAN_LOCK:
        if CLEAN["running"]:
            return False, CLEAN["job_id"]
        CLEAN.update({
            "running": True,
            "job_id": CLEAN.get("job_id", 0) + 1,
            "done": 0,
            "total": 1 if kind == "path" else len(ids or []),
            "current": "准备中",
            "results": [],
            "total_released": 0,
            "started_at": time.time(),
            "finished_at": None,
            "error": None,
            "kind": kind,
            "pct": 0.0,
            "eta": None,
            "bytes_done": 0,
            "bytes_total": 0,
        })
        job = {"kind": kind, "ids": ids or [], "path": path}
        jid = CLEAN["job_id"]
    threading.Thread(target=_clean_worker, args=(job,), daemon=True).start()
    return True, jid


# ---------------------------------------------------------------------------
# HTTP Handler
# ---------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = "CDiskCleaner/1.0"

    def log_message(self, fmt, *args):
        pass  # 静默，避免刷屏

    # ---- 工具 ----
    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False)
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json_body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b"{}"
            return json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            return {}

    def _check_token(self):
        return self.headers.get("X-Token") == TOKEN

    # ---- 路由 ----
    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            return self._serve_index()
        if path.startswith("/static/"):
            return self._serve_static(path[len("/static/"):])

        if path == "/api/config":
            cfg = load_config()
            cfg.pop("_token", None)
            return self._send(200, {"ok": True, "config": cfg})

        if path == "/api/env":
            admin = False
            try:
                admin = bool(ctypes.windll.shell32.IsUserAnAdmin())
            except Exception:
                pass
            return self._send(200, {"ok": True, "admin": admin})

        if path == "/api/disk":
            return self._send(200, {"ok": True, "disk": scanner.disk_info()})

        if path == "/api/scan/state":
            with LOCK:
                snap = json.loads(json.dumps(STATE))
            snap["disk"] = scanner.disk_info()
            return self._send(200, {"ok": True, "state": snap})

        if path == "/api/clean/state":
            with CLEAN_LOCK:
                snap = json.loads(json.dumps(CLEAN))
            snap["disk"] = scanner.disk_info()
            return self._send(200, {"ok": True, "state": snap})

        if path == "/api/logs":
            return self._send(200, self._read_logs())

        if path == "/api/ai/status":
            return self._send(200, {"ok": True, "ai": ai_advisor.detect(load_config())})

        if path == "/api/space":
            qs = parse_qs(urlparse(self.path).query)
            target = (qs.get("path") or ["C:\\"])[0]
            return self._send(200, self._space_list(target))

        if path == "/api/system-hogs":
            return self._send(200, {"ok": True, "items": space.known_hogs()})

        return self._send(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        path = urlparse(self.path).path
        if not self._check_token():
            return self._send(403, {"ok": False, "error": "token 无效，请刷新页面"})

        body = self._json_body()

        if path == "/api/scan":
            started = start_scan()
            return self._send(200, {"ok": True, "started": started})

        if path == "/api/config":
            cfg = load_config()
            new = body.get("config") or {}
            if isinstance(new, dict):
                for k, v in new.items():
                    if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                        cfg[k].update(v)
                    else:
                        cfg[k] = v
            save_config(cfg)
            return self._send(200, {"ok": True, "config": cfg})

        if path == "/api/ai/detect":
            return self._send(200, {"ok": True, "ai": ai_advisor.detect(load_config())})

        if path == "/api/ai/analyze":
            items = body.get("items") or []
            if not isinstance(items, list):
                return self._send(400, {"ok": False, "error": "items 格式错误"})
            items = items[:120]
            res = ai_advisor.analyze(items, load_config())
            return self._send(200, res)

        if path == "/api/large-files":
            root = body.get("root") or os.environ.get("USERPROFILE")
            files = space.scan_big_files(root, min_size=200 * 1024 * 1024, limit=120)
            out = [{"id": f["path"], "name": f["name"], "path": f["path"],
                    "size": f["size"], "desc": "大文件"} for f in files]
            return self._send(200, {"ok": True, "files": out})

        if path == "/api/reveal":
            target = str(body.get("path") or "")
            if not target or not os.path.exists(target):
                return self._send(400, {"ok": False, "error": "路径不存在"})
            try:
                import subprocess
                subprocess.Popen(["explorer", f"/select,{os.path.normpath(target)}"])
                return self._send(200, {"ok": True})
            except Exception as e:
                return self._send(500, {"ok": False, "error": f"打开失败：{e}"})

        if path == "/api/space/clean":
            target = str(body.get("path") or "")
            if str(body.get("confirm") or "") != "CONFIRM-CLEAN":
                return self._send(400, {"ok": False,
                                        "error": "缺少确认标记，已拒绝执行"})
            # 让父目录与自身的体积缓存失效
            parent = os.path.dirname(os.path.abspath(target))
            for k in list(SPACE_CACHE.keys()):
                if k == os.path.abspath(target) or k == parent:
                    SPACE_CACHE.pop(k, None)
            ok, jid = start_clean("path", path=target)
            return self._send(200, {"ok": True, "started": ok, "job_id": jid,
                                    "disk": scanner.disk_info()})

        if path == "/api/recyclebin/empty":
            if str(body.get("confirm") or "") != "CONFIRM-CLEAN":
                return self._send(400, {"ok": False,
                                        "error": "缺少确认标记，已拒绝执行"})
            before = scanner.recyclebin_info()
            ok, rc = cleaner.empty_recyclebin()
            after = scanner.recyclebin_info()
            return self._send(200, {
                "ok": bool(ok),
                "released": max(0, before.get("size", 0) - after.get("size", 0)),
                "items": before.get("count", 0),
                "disk": scanner.disk_info(),
                "error": None if ok else f"返回码 {rc}",
            })

        if path == "/api/clean":
            ids = body.get("ids") or []
            confirm = str(body.get("confirm") or "")
            if confirm != "CONFIRM-CLEAN":
                return self._send(400, {"ok": False,
                                        "error": "缺少确认标记，已拒绝执行"})
            if not isinstance(ids, list) or not ids:
                return self._send(400, {"ok": False, "error": "未选择任何清理项"})

            ok, jid = start_clean("targets", ids=ids)
            if not ok:
                return self._send(409, {"ok": False,
                                        "error": "已有清理任务在运行，请稍候"})
            return self._send(200, {"ok": True, "job_id": jid,
                                    "total": len(ids[:60])})

        return self._send(404, {"ok": False, "error": "not found"})

    # ---- 静态资源 ----
    def _serve_index(self):
        try:
            with open(os.path.join(WEB_DIR, "index.html"), "r", encoding="utf-8") as f:
                html = f.read()
        except OSError as e:
            return self._send(500, f"<h1>缺少 web/index.html</h1><p>{e}</p>",
                              "text/html; charset=utf-8")
        html = html.replace("__APP_TOKEN__", TOKEN)
        self._send(200, html, "text/html; charset=utf-8")

    def _serve_static(self, rel):
        rel = rel.replace("..", "").lstrip("/\\")
        full = os.path.join(WEB_DIR, rel)
        if not os.path.abspath(full).startswith(WEB_DIR) or not os.path.isfile(full):
            return self._send(404, {"ok": False, "error": "not found"})
        ext = os.path.splitext(full)[1].lower()
        ctype = {".css": "text/css; charset=utf-8",
                 ".js": "application/javascript; charset=utf-8",
                 ".svg": "image/svg+xml", ".png": "image/png",
                 ".ico": "image/x-icon"}.get(ext, "application/octet-stream")
        with open(full, "rb") as f:
            self._send(200, f.read(), ctype)

    def _space_list(self, target):
        key = os.path.abspath(target)
        now = time.time()
        cached = SPACE_CACHE.get(key)
        if cached and now - cached[0] < SPACE_CACHE_TTL:
            return dict(cached[1], cached=True)
        res = space.list_children(key)
        if res.get("ok"):
            from core.safety import protected_reason
            for c in res.get("children", []):
                # 受系统保护的目录只展示，不给清理入口
                c["deletable"] = bool(c["is_dir"]) and protected_reason(c["path"]) is None
            SPACE_CACHE[key] = (now, res)
        res["cached"] = False
        return res

    def _read_logs(self):
        import glob
        files = sorted(glob.glob(os.path.join(cleaner.LOG_DIR, "cleanup-*.jsonl")),
                       reverse=True)[:3]
        rows = []
        for fn in files:
            try:
                with open(fn, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if line:
                            try:
                                rows.append(json.loads(line))
                            except Exception:
                                pass
            except OSError:
                pass
        return {"ok": True, "logs": rows[-300:]}


def _say(msg=""):
    """pythonw 下没有 stdout，print 会抛异常，这里统一兜住。"""
    try:
        print(msg, flush=True)
    except Exception:
        pass


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    cfg = load_config()
    host = cfg["server"].get("host", "127.0.0.1")
    port = int(cfg["server"].get("port", 8777))

    if not os.path.exists(CONFIG_PATH):
        save_config(cfg)

    httpd = None
    for p in range(port, port + 20):
        try:
            httpd = ThreadingHTTPServer((host, p), Handler)
            port = p
            break
        except OSError:
            continue
    if httpd is None:
        _say("端口被占用，启动失败")
        return

    url = f"http://{host}:{port}/"
    _say("=" * 56)
    _say("  C 盘清理器已启动")
    _say(f"  {url}")
    _say("  停止服务：双击 停止.bat")
    _say("=" * 56)

    # 上次扫描结果先顶上，页面秒开；随后后台刷新真实数据
    cached = _load_scan_cache()
    if cached:
        with LOCK:
            STATE["results"] = cached
            STATE["finished_at"] = CACHE_AT or time.time()
            STATE["scan_id"] = 1

    # 首次扫描预热 + AI 探测
    threading.Thread(target=lambda: (start_scan(),), daemon=True).start()
    threading.Thread(target=lambda: STATE.update({"ai": ai_advisor.detect(cfg)}),
                     daemon=True).start()

    if cfg["server"].get("auto_open_browser", True) and "--no-browser" not in sys.argv:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        _say("\n已退出")


if __name__ == "__main__":
    main()
