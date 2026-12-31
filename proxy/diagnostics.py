import time
from collections import Counter, deque
from typing import Any, Deque, Dict, List, Optional, Tuple

import httpx


def classify_exception(e: BaseException, read_timeout: Optional[float] = None) -> Tuple[str, str]:
    """把转发异常归类为 (类别, 详细描述)，避免 str(e) 为空时丢失原因"""
    name = type(e).__name__
    raw = str(e).strip() or repr(e)

    if isinstance(e, httpx.ConnectTimeout):
        category = "连接超时"
    elif isinstance(e, httpx.ConnectError):
        category = "连接失败(端口未监听/隧道断开)"
    elif isinstance(e, httpx.ReadTimeout):
        limit = f" {read_timeout:g}s" if read_timeout else ""
        category = f"读取超时(上游{limit}内未返回数据)"
    elif isinstance(e, httpx.WriteTimeout):
        category = "写入超时(上传请求体过慢)"
    elif isinstance(e, httpx.PoolTimeout):
        category = "连接池耗尽"
    elif isinstance(e, httpx.RemoteProtocolError):
        category = "上游提前断开(服务崩溃/重启或隧道中断)"
    elif isinstance(e, (httpx.ReadError, httpx.WriteError)):
        category = "网络读写错误(连接被重置)"
    elif isinstance(e, httpx.HTTPError):
        category = f"HTTP 客户端错误({name})"
    else:
        category = f"未知异常({name})"
    return category, f"{name}: {raw}"


class FailureRecorder:
    """内存中保存最近的失败事件，便于按类别/端口/路由聚合排查"""

    def __init__(self, maxlen: int = 1000):
        self.events: Deque[Dict[str, Any]] = deque(maxlen=maxlen)

    def record(self, **event: Any):
        event.setdefault("time", time.time())
        event["time_str"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(event["time"]))
        self.events.append(event)

    def summary(self, minutes: float = 60, limit: int = 50) -> Dict[str, Any]:
        since = time.time() - minutes * 60
        recent: List[Dict[str, Any]] = [e for e in self.events if e["time"] >= since]
        by_category = Counter(e.get("category") for e in recent)
        by_port = Counter(str(e.get("port") or e.get("target")) for e in recent)
        by_route = Counter(f"{e.get('method')} {e.get('route')}" for e in recent)
        return {
            "window_minutes": minutes,
            "total_failures": len(recent),
            "by_category": dict(by_category.most_common()),
            "by_port": dict(by_port.most_common()),
            "by_route": dict(by_route.most_common(20)),
            "recent": list(reversed(recent))[:limit],
        }
