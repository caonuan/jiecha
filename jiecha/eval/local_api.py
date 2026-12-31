"""评测的可选兼容接口。只连本机，不使用系统代理、不跟随重定向。"""
from contextlib import closing
import http.client
import json
import re


def endpoint(base):
    match = re.fullmatch(r"(https?)://(127\.0\.0\.1|\[::1\]):([0-9]{1,5})(/v1)?/?", base)
    if not match or not 1 <= int(match[3]) <= 65535:
        raise ValueError("评测接口必须是本机回环 IP、显式端口和可选的 /v1 路径")
    return match[1], match[2].strip("[]"), int(match[3]), (match[4] or "") + "/chat/completions"


def complete(base, model, messages, *, api_key="", temperature=0.0, max_tokens=200):
    scheme, host, port, route = endpoint(base)
    if not model:
        raise ValueError("需要指定评测模型")
    payload = json.dumps(dict(model=model, messages=messages, temperature=temperature,
                              max_tokens=max_tokens), ensure_ascii=False).encode()
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = "Bearer " + api_key
    client = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
    with closing(client(host, port, timeout=45)) as conn:
        conn.request("POST", route, payload, headers)
        response = conn.getresponse()
        if response.status != 200:
            raise RuntimeError(f"本机评测接口 HTTP {response.status}")
        raw = response.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise ValueError("评测响应过长")
    return (json.loads(raw)["choices"][0]["message"].get("content") or "").strip()


def run_label(value):
    if not re.fullmatch(r"[\w-][\w.-]{0,63}", value):
        raise ValueError("评测标签限 1 到 64 个文字、数字、短横线、下划线和非开头的点")
    return value
