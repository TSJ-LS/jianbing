"""极薄 DeepSeek / OpenAI 兼容 chat completions 客户端（JSON 模式，M1）。

配置读取顺序：进程环境变量 > 项目根 .env
  DEEPSEEK_API_KEY（回退 LLM_API_KEY）
  LLM_BASE_URL 默认 https://api.deepseek.com
  LLM_MODEL    默认 deepseek-chat
  LLM_TIMEOUT  默认 45 秒

未配置 Key 时抛 LLMConfigError（明确报错，不静默降级到模板）。
"""
import http.client
import json
import os
import socket
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = ROOT / ".env"
DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_MODEL = "deepseek-chat"
DEFAULT_TIMEOUT = 45


class LLMError(RuntimeError):
    """调用模型失败（网络 / HTTP / 响应格式）。"""


class LLMConfigError(LLMError):
    """缺 Key 或本地配置非法。"""


def _read_dotenv(path=None):
    path = Path(path) if path else ENV_FILE
    env = {}
    if not path.is_file():
        return env
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        key, _, val = line.partition("=")
        val = val.strip()
        if not (len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"')) and " #" in val:
            val = val.split(" #", 1)[0].rstrip()      # 未加引号的值：剥掉行内注释
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        env[key.strip()] = val
    return env


def _get_env(name):
    v = os.environ.get(name)
    if v is not None and v.strip():
        return v.strip()
    return (_read_dotenv().get(name) or "").strip()


def get_config():
    """返回 {api_key, base_url, model, timeout}；缺 Key 抛 LLMConfigError。"""
    api_key = _get_env("DEEPSEEK_API_KEY") or _get_env("LLM_API_KEY")
    if not api_key:
        raise LLMConfigError("未配置 DEEPSEEK_API_KEY，AI 重写不可用")
    raw_timeout = _get_env("LLM_TIMEOUT") or str(DEFAULT_TIMEOUT)
    try:
        timeout = int(raw_timeout)
    except ValueError:
        raise LLMConfigError("LLM_TIMEOUT 必须是整数秒（当前 %r）" % raw_timeout)
    if timeout <= 0:
        raise LLMConfigError("LLM_TIMEOUT 必须是正整数秒（当前 %r）" % raw_timeout)
    return {
        "api_key": api_key,
        "base_url": (_get_env("LLM_BASE_URL") or DEFAULT_BASE_URL).rstrip("/"),
        "model": _get_env("LLM_MODEL") or DEFAULT_MODEL,
        "timeout": timeout,
    }


def _parse_content(content):
    if not isinstance(content, str) or not content.strip():
        raise LLMError("DeepSeek 返回空内容")
    text = content.strip()
    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        # 少数兼容服务仍会包 ```json 围栏，剥离后再解析一次
        if text.startswith("```"):
            text = text.split("\n", 1)[1] if "\n" in text else ""
            if text.rstrip().endswith("```"):
                text = text.rstrip()[:-3]
        try:
            obj = json.loads(text.strip())
        except json.JSONDecodeError as e:
            raise LLMError("模型返回内容不是 JSON：%s（原文前 200 字：%s）" % (e, content[:200])) from None
    if not isinstance(obj, dict):
        raise LLMError("模型返回 JSON 不是对象：%s" % type(obj).__name__)
    return obj


def chat_json(system_prompt, user_prompt, model=None, temperature=0.4):
    """调用 {LLM_BASE_URL}/chat/completions（response_format=json_object），返回解析后的 dict。"""
    cfg = get_config()
    payload = {
        "model": model or cfg["model"],
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": temperature,
        "response_format": {"type": "json_object"},
    }
    req = urllib.request.Request(
        cfg["base_url"] + "/chat/completions",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + cfg["api_key"]},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=cfg["timeout"]) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8", "replace")[:300]
        except Exception:
            pass
        raise LLMError("DeepSeek HTTP %s：%s" % (e.code, detail or e.reason)) from None
    except (urllib.error.URLError, socket.timeout, TimeoutError, OSError,
            http.client.HTTPException) as e:
        raise LLMError("DeepSeek 请求失败：%s" % e) from None
    try:
        data = json.loads(raw)
        content = data["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError):
        raise LLMError("DeepSeek 响应格式异常：%s" % raw[:200]) from None
    return _parse_content(content)
