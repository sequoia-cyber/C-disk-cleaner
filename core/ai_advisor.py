"""
本地 AI 适配层。

支持两种协议，自动探测：
  - Ollama 原生      http://127.0.0.1:11434   (/api/tags, /api/chat)
  - OpenAI 兼容      http://127.0.0.1:1234/v1 (/v1/models, /v1/chat/completions)
    LM Studio / llama.cpp server / vLLM / LocalAI / Jan 都走这个协议。

可靠性策略（小模型尤其重要）：
  1. 先小批量提问（默认 4 项），成功解析的项直接采纳；
  2. 解析失败的项自动降级为「单项单问」，提示词极简；
  3. 仍失败则用内置规则兜底，保证界面永远有结论。
"""

import json
import re
import urllib.request
import urllib.error
from concurrent.futures import ThreadPoolExecutor

DEFAULT_PORTS = [11434, 1234, 8000, 8080]

BATCH_PROMPT = """你是 Windows 磁盘清理顾问。判断每个文件能否删除：
safe=缓存/临时文件，可安全删；caution=可删但可能有影响；keep=用户数据，必须保留。
只输出 JSON 数组，每项含 id/risk/reason，例：
[{"id":"a","risk":"safe","reason":"包缓存可重建"}]
不要输出任何其他文字。"""

SINGLE_PROMPT = """你是 Windows 磁盘清理顾问。判断下面这个项目能否删除：
safe=缓存或临时文件，删除安全；caution=可删但可能导致设置丢失或需重新下载；keep=用户个人文件或系统关键文件，必须保留。
只输出一行 JSON，不要解释，不要代码块：
{"risk":"safe","reason":"20字以内理由"}"""


def _http_json(url, payload=None, timeout=60):
    data = None
    headers = {"Content-Type": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method="POST" if data else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def _try_ollama(base):
    try:
        r = _http_json(base.rstrip("/") + "/api/tags", timeout=1.2)
        models = []
        for m in r.get("models", []):
            name = m.get("name")
            if not name:
                continue
            caps = m.get("capabilities") or []
            models.append({"name": name, "caps": caps})
        if not models:
            return None
        return {"provider": "ollama", "endpoint": base.rstrip("/"), "models": models}
    except Exception:
        return None


def _try_openai(base):
    try:
        r = _http_json(base.rstrip("/") + "/v1/models", timeout=1.2)
        models = [{"name": m.get("id"), "caps": ["completion"]}
                  for m in r.get("data", []) if m.get("id")]
        if not models:
            return None
        return {"provider": "openai", "endpoint": base.rstrip("/") + "/v1", "models": models}
    except Exception:
        return None


def _pick_model(models, configured):
    """优先纯文本模型，其次任意可用模型。"""
    names = [m["name"] for m in models]
    if configured and configured in names:
        return configured
    text_only = [m["name"] for m in models
                 if "vision" not in (m.get("caps") or [])]
    if text_only:
        return text_only[0]
    return names[0]


def detect(config=None):
    """探测本地 AI 服务（各候选端点并行探测，整体耗时≈单次超时）。"""
    config = config or {}
    ai_cfg = config.get("ai", {}) or {}
    out = {"available": False, "provider": None, "endpoint": None,
           "model": None, "models": [], "vision": False, "error": None}

    if ai_cfg.get("enabled") is False:
        out["error"] = "本地 AI 已在设置中关闭"
        return out

    candidates = []
    ep = (ai_cfg.get("endpoint") or "").strip()
    if ep:
        candidates.append(ep.rstrip("/"))
    for p in (ai_cfg.get("auto_scan_ports") or DEFAULT_PORTS):
        candidates.append(f"http://127.0.0.1:{p}")

    # 去重且保持优先级
    candidates = list(dict.fromkeys(candidates))

    def probe(base):
        return _try_ollama(base) or _try_openai(base)

    try:
        with ThreadPoolExecutor(max_workers=min(6, max(1, len(candidates)))) as ex:
            results = list(ex.map(probe, candidates))
    except Exception:
        results = []

    for info in results:
        if not info:
            continue
        model = _pick_model(info["models"], (ai_cfg.get("model") or "").strip())
        caps = next((m["caps"] for m in info["models"] if m["name"] == model), [])
        out.update({"available": True, "provider": info["provider"],
                    "endpoint": info["endpoint"], "model": model,
                    "models": [m["name"] for m in info["models"]],
                    "vision": "vision" in caps and "completion" in caps
                              and len(info["models"]) == 1})
        return out

    out["error"] = "未发现本地 AI 服务（已尝试 Ollama 与 OpenAI 兼容端口）"
    return out


def _extract_json(text):
    """从模型输出里抠出 JSON，容忍代码块、前后废话、单对象形式。"""
    if not text:
        return None
    t = text.strip()
    t = re.sub(r"^```(?:json)?", "", t).strip()
    t = re.sub(r"```$", "", t).strip()

    def _norm(v):
        if isinstance(v, list):
            return v
        if isinstance(v, dict):
            if isinstance(v.get("items"), list):
                return v["items"]
            if "risk" in v:
                return [v]
        return None

    try:
        r = _norm(json.loads(t))
        if r:
            return r
    except Exception:
        pass

    m = re.search(r"\[[\s\S]*\]", t)
    if m:
        try:
            r = _norm(json.loads(m.group(0)))
            if r:
                return r
        except Exception:
            pass

    m = re.search(r"\{[\s\S]*?\}", t)
    if m:
        try:
            r = _norm(json.loads(m.group(0)))
            if r:
                return r
        except Exception:
            pass
    return None


def _chat(provider, endpoint, model, messages, timeout, json_mode=True):
    if provider == "ollama":
        body = {"model": model, "messages": messages, "stream": False,
                "options": {"temperature": 0.1, "num_predict": 512}}
        if json_mode:
            body["format"] = "json"
        r = _http_json(endpoint.rstrip("/") + "/api/chat", body, timeout=timeout)
        return (r.get("message") or {}).get("content", "")
    body = {"model": model, "messages": messages, "temperature": 0.1, "stream": False}
    r = _http_json(endpoint.rstrip("/") + "/chat/completions", body, timeout=timeout)
    return r["choices"][0]["message"]["content"]


def _valid(row):
    if not isinstance(row, dict):
        return None
    risk = str(row.get("risk", "")).lower().strip()
    if risk not in ("safe", "caution", "keep"):
        return None
    reason = str(row.get("reason", "")).strip()[:60] or "AI 判断"
    return {"risk": risk, "reason": reason}


def _try_batch(provider, endpoint, model, batch, timeout):
    payload = [{"id": it["id"], "name": it.get("name"),
                "path": it.get("path"),
                "size_mb": round(it.get("size", 0) / 1048576, 1),
                "note": it.get("desc", "")} for it in batch]
    messages = [{"role": "system", "content": BATCH_PROMPT},
                {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}]
    try:
        raw = _chat(provider, endpoint, model, messages, timeout)
    except Exception:
        return {}
    rows = _extract_json(raw)
    if not rows:
        return {}

    out = {}
    by_id = {str(r.get("id")): r for r in rows if isinstance(r, dict) and r.get("id")}
    for idx, it in enumerate(batch):
        row = by_id.get(str(it["id"]))
        if row is None and len(rows) == len(batch) and idx < len(rows):
            row = rows[idx]
        v = _valid(row)
        if v:
            out[it["id"]] = v
    return out


def _try_single(provider, endpoint, model, item, timeout):
    user = (f"名称：{item.get('name')}\n"
            f"路径：{item.get('path')}\n"
            f"大小：{round(item.get('size', 0) / 1048576, 1)} MB\n"
            f"说明：{item.get('desc', '')}")
    messages = [{"role": "system", "content": SINGLE_PROMPT},
                {"role": "user", "content": user}]
    try:
        raw = _chat(provider, endpoint, model, messages, timeout)
    except Exception:
        return None
    rows = _extract_json(raw)
    if rows:
        v = _valid(rows[0])
        if v:
            return v
    # 再退一步：从自由文本里猜关键词
    low = (raw or "").lower()
    if '"keep"' in low or "保留" in low:
        return {"risk": "keep", "reason": "AI 判断应保留"}
    if '"safe"' in low or "安全" in low:
        return {"risk": "safe", "reason": "AI 判断可安全删除"}
    if "caution" in low or "谨慎" in low:
        return {"risk": "caution", "reason": "AI 建议谨慎处理"}
    return None


def fallback_judge(item):
    """无 AI 时的规则兜底，也是安全下限。"""
    text = (item.get("name", "") + " " + item.get("path", "") + " " + item.get("desc", "")).lower()
    keep_kw = ["document", "desktop", "picture", "photo", "video", "music", "project",
               "backup", "database", "license", "cert", ".ssh",
               "微信", "文档", "桌面", "图片", "照片", "视频", "备份", "密钥", "论文"]
    keep_suffix = (".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".pdf", ".psd",
                   ".ai", ".mp4", ".mov", ".mkv", ".iso", ".vhd", ".vhdx", ".sql",
                   ".bak", ".zip", ".rar", ".7z", ".db")
    # 文档/媒体类后缀一律按用户数据对待
    if any(text.rstrip().endswith(s) for s in keep_suffix):
        return "keep", "文档或媒体文件，属于用户数据"
    if any(k in text for k in keep_kw):
        return "keep", "疑似用户数据，建议保留"
    safe_kw = ["cache", "temp", "tmp", "log", "crash", "dump", "thumbnail",
               "缓存", "临时", "日志"]
    if any(k in text for k in safe_kw):
        return "safe", "缓存或临时文件，可安全删除"
    return "caution", "用途不明确，建议确认后再删"


RISK_ORDER = {"safe": 0, "caution": 1, "keep": 2}


def _conservative(item, ai_result):
    """
    合并 AI 判断与规则判断，永远取更保守的一方。

    - 扫描目标自带人工预设等级（safe/caution/report）时，以预设为准作为下限；
    - 未知项（如大文件扫描结果）才用 fallback_judge 兜底；
    - AI 可以把 safe 升级为 keep（发现规则漏判），但绝不能把 keep 降级为 safe。
    """
    base = item.get("risk")
    if base in ("safe", "caution", "report"):
        rule_risk = {"safe": "safe", "caution": "caution", "report": "keep"}[base]
        rule_reason = item.get("desc") or "预设分类"
    else:
        rule_risk, rule_reason = fallback_judge(item)

    if not ai_result:
        return {"risk": rule_risk, "reason": rule_reason, "source": "rule"}

    if RISK_ORDER[ai_result["risk"]] < RISK_ORDER[rule_risk]:
        # AI 比预设/规则更宽松 —— 拒绝降级，保留更保守的结论
        return {"risk": rule_risk, "reason": rule_reason,
                "source": "rule_guarded", "ai_hint": ai_result.get("reason", "")}

    return {"risk": ai_result["risk"], "reason": ai_result["reason"], "source": "ai"}


def _chunks(lst, n):
    for i in range(0, len(lst), n):
        yield lst[i:i + n]


def _needs_ai(item):
    """
    只把「值得思考」的项交给模型，其余用小得多的规则引擎。
    原因：7B 级本地模型逐项推理约 1-3 秒，全量问一遍会让用户等太久。
    """
    if item.get("force"):
        return True
    if item.get("risk") in ("caution", "keep", "report"):
        return True          # 关键项必须交给 AI 复核
    return item.get("size", 0) >= 100 * 1024 * 1024   # 大块头也值得问一句


def analyze(items, config=None, timeout=None):
    """
    items: [{"id","name","path","size","desc","risk"?}]
    返回 {"ok", "results", "model", "provider", "fallback", "degraded", "ai_count"}
    """
    config = config or {}
    ai_cfg = config.get("ai", {}) or {}
    info = detect(config)

    if not info["available"]:
        results = {it["id"]: _conservative(it, None) for it in items}
        return {"ok": True, "results": results, "model": None, "provider": None,
                "error": info["error"], "fallback": True, "degraded": len(items),
                "ai_count": 0}

    model = info["model"]
    provider = info["provider"]
    endpoint = info["endpoint"]
    timeout = int(timeout or ai_cfg.get("timeout") or 90)
    batch_size = max(1, min(20, int(ai_cfg.get("batch_size") or 4)))

    results = {}
    ai_ids = set()   # 真正由模型给出结论的项，避免与规则结论混淆
    for it in items:
        if not _needs_ai(it):
            results[it["id"]] = _conservative(it, None)

    # 关键项（caution/keep/report）必须问 AI；剩余名额按体积从大到小补
    max_ai = int(ai_cfg.get("max_ai_items") or 14)
    must = [it for it in items if it.get("risk") in ("caution", "keep", "report")]
    must_ids = {it["id"] for it in must}
    rest = [it for it in items if it["id"] not in must_ids and _needs_ai(it)]
    rest.sort(key=lambda x: -x.get("size", 0))
    to_ai = must + rest[:max(0, max_ai - len(must))]

    if not to_ai:
        return {"ok": True, "results": results, "model": model, "provider": provider,
                "vision": info.get("vision", False), "error": None,
                "fallback": False, "degraded": 0, "ai_count": 0}

    # 第一批用批量问；一旦发现模型答不齐，后续自动缩到单项
    effective_batch = batch_size
    pending = []

    for batch in _chunks(to_ai, effective_batch):
        got = _try_batch(provider, endpoint, model, batch, timeout)
        for it in batch:
            if it["id"] in got:
                results[it["id"]] = got[it["id"]]
                ai_ids.add(it["id"])
            else:
                pending.append(it)
        if len(got) < len(batch) and len(batch) > 1:
            effective_batch = 1

    for it in pending:
        v = _try_single(provider, endpoint, model, it, timeout)
        if v:
            results[it["id"]] = v
            ai_ids.add(it["id"])

    # 统一与规则合并，永远取更保守的一方
    merged = {}
    degraded = 0
    for it in items:
        src = results.get(it["id"]) if it["id"] in ai_ids else None
        merged[it["id"]] = _conservative(it, src)
        if merged[it["id"]]["source"] in ("rule", "rule_guarded"):
            degraded += 1

    return {"ok": True, "results": merged, "model": model, "provider": provider,
            "vision": info.get("vision", False), "error": None,
            "fallback": False, "degraded": degraded, "ai_count": len(to_ai)}
