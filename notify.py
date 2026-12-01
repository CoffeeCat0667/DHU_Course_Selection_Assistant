"""Server酱（ServerChan）微信推送，纯 HTTP，不依赖本地运行时。"""

import requests

ENDPOINT = "https://sctapi.ftqq.com/{sendkey}.send"


def serverchan_push(sendkey: str, title: str, body: str = "",
                    timeout: float = 8.0) -> tuple[bool, str]:
    """发送一条 Server酱通知；返回 (是否成功, 说明)。"""
    key = (sendkey or "").strip()
    if not key:
        return False, "未配置 SendKey"
    try:
        resp = requests.post(
            ENDPOINT.format(sendkey=key),
            data={"title": str(title)[:32], "desp": str(body)},
            timeout=timeout,
            proxies=None,
        )
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"

    if resp.status_code != 200:
        return False, f"HTTP {resp.status_code}"
    try:
        data = resp.json()
    except ValueError:
        return False, "返回内容不是 JSON"
    if isinstance(data, dict) and data.get("code") == 0:
        return True, "已发送"
    reason = ""
    if isinstance(data, dict):
        reason = str(data.get("message") or data.get("info") or data)
    return False, reason or "发送失败"
