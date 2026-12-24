"""统一搜索客户端：Tavily Key 池优先，全部失败时降级 DeepSeek Search。

对外约定：
    search_with_fallback(query, tavily_keys=None, limit=10, allow_fallback=True)
        -> (items, backend)
        items: [{"title": str, "url": str, "content": str}]
        backend: "tavily" | "deepseek_search"

DeepSeek Search：POST {LLM_BASE_URL}/v1/tools/search，配置复用
tools/llm_client.py 的 get_config()（DEEPSEEK_API_KEY / LLM_BASE_URL）。
"""
import json
import re
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = ROOT / ".env"

try:                                   # 同目录导入；单测/脚本两种入口都兼容
    from llm_client import get_config
except Exception:                      # pragma: no cover - 延迟报错更友好
    def get_config():                  # type: ignore
        raise RuntimeError("无法加载 tools/llm_client.py")


class WebSearchError(RuntimeError):
    """所有搜索后端均不可用 / 均失败。"""


class TavilyHTTPError(WebSearchError):
    def __init__(self, code, detail=""):
        super().__init__("Tavily HTTP %s：%s" % (code, detail))
        self.code = int(code) if code else 0
        self.detail = detail or ""


def _read_env_file():
    env = {}
    if not ENV_FILE.exists():
        return env
    for line in ENV_FILE.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
            v = v[1:-1]
        env[k.strip()] = v
    return env


def _default_tavily_keys():
    """与 harvest_tavily.keys() 同源：Hermes config.yaml + .env TAVILY_API_KEY*。"""
    out = []
    cfg = Path.home() / "AppData/Local/hermes/config.yaml"
    try:
        if cfg.exists():
            m = re.search(r"tavily:\s*(tvly-\S+)",
                          cfg.read_text(encoding="utf-8", errors="ignore"))
            if m and m.group(1) not in out:
                out.append(m.group(1))
    except Exception:
        pass
    for line in ENV_FILE.read_text(encoding="utf-8", errors="replace").splitlines() if ENV_FILE.exists() else []:
        if line.startswith("TAVILY_API_KEY"):
            parts = line.split("=", 1)
            if len(parts) == 2:
                k = parts[1].strip()
                if k and k not in out:
                    out.append(k)
    return out


def has_deepseek_key():
    """是否配置了可用的 DeepSeek Key（不做任何网络请求）。"""
    try:
        cfg = get_config()
        return bool(str(cfg.get("api_key") or "").strip())
    except Exception:
        return False


def _clamp_limit(limit, default=10):
    try:
        n = int(limit)
    except (TypeError, ValueError):
        n = default
    return max(1, min(50, n))


def _norm_item(item, *, prefer="content"):
    if not isinstance(item, dict):
        return None
    title = str(item.get("title") or "").strip()
    url = str(item.get("url") or "").strip()
    if prefer == "snippet":
        content = (item.get("snippet") or item.get("summary") or item.get("content")
                   or item.get("description") or "")
    else:
        content = (item.get("content") or item.get("snippet") or item.get("summary")
                   or item.get("description") or "")
    return {"title": title, "url": url, "content": str(content or "").strip()}


def _tavily_search(query, key, limit=10):
    n = _clamp_limit(limit)
    body = json.dumps({
        "query": str(query),
        "max_results": n,
        "search_depth": "basic",
        "include_answer": False,
    }, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        "https://api.tavily.com/search",
        data=body,
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + str(key)},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=45) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")[:300]
        except Exception:
            pass
        raise TavilyHTTPError(exc.code, detail or getattr(exc, "reason", "")) from None
    items = []
    for r in (data.get("results") or []):
        it = _norm_item(r, prefer="content")
        if it:
            items.append(it)
    return items


def deepseek_search(query, limit=10):
    """调用 DeepSeek Search API 并返回归一化结果列表。"""
    cfg = get_config()
    api_key = str(cfg.get("api_key") or "").strip()
    if not api_key:
        raise WebSearchError("未配置 DEEPSEEK_API_KEY")
    base = str(cfg.get("base_url") or "https://api.deepseek.com").rstrip("/")
    url = (base + "/tools/search") if base.endswith("/v1") else (base + "/v1/tools/search")
    count = _clamp_limit(limit)
    body = json.dumps({
        "query": str(query),
        "count": count,
        "need_content": False,
    }, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json",
               "Authorization": "Bearer " + api_key}
    try:
        timeout = max(10, int(cfg.get("timeout") or 45))
    except (TypeError, ValueError):
        timeout = 45

    last_err = None
    for attempt in range(4):           # 首次 + 最多 3 次重试
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
            data = json.loads(raw)
            results = data.get("results") if isinstance(data, dict) else None
            if not isinstance(results, list):
                raise WebSearchError("DeepSeek Search 响应缺少 results")
            out = []
            for r in results:
                it = _norm_item(r, prefer="snippet")
                if it:
                    out.append(it)
            return out
        except WebSearchError:
            raise
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:300]
            except Exception:
                pass
            last_err = WebSearchError(
                "DeepSeek Search HTTP %s：%s" % (exc.code, detail or getattr(exc, "reason", "")))
            retryable = exc.code in (408, 429) or 500 <= int(exc.code) < 600
            if not retryable or attempt >= 3:
                raise last_err from None
        except Exception as exc:
            last_err = WebSearchError(
                "DeepSeek Search 请求失败：%s: %s" % (type(exc).__name__, exc))
            if attempt >= 3:
                raise last_err from None
        time.sleep(min(4, 2 ** attempt))
    raise last_err or WebSearchError("DeepSeek Search 请求失败")


def search_with_fallback(query, tavily_keys=None, limit=10, allow_fallback=True):
    """按 Tavily 池 → DeepSeek Search 顺序搜索，返回 (items, backend)。"""
    keys = _default_tavily_keys() if tavily_keys is None else [k for k in tavily_keys if k]
    errors = []
    for key in keys:
        try:
            items = _tavily_search(query, key, limit=limit)
            return items, "tavily"
        except Exception as exc:       # noqa: BLE001
            errors.append("tavily:%s" % exc)
    if allow_fallback:
        try:
            items = deepseek_search(query, limit=limit)
            return items, "deepseek_search"
        except Exception as exc:       # noqa: BLE001
            errors.append("deepseek:%s" % exc)
    detail = "；".join(errors[:3]) if errors else "未配置 Tavily Key"
    raise WebSearchError("搜索失败（Tavily/DeepSeek 均不可用）：%s" % detail)
