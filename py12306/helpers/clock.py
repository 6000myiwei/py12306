# -*- coding: utf-8 -*-
import datetime
import threading
import time

from py12306.helpers.api import API_USER_LOGIN_CHECK
from py12306.helpers.request import Request


class ServerClock:
    """
    与 12306 服务器时间对时，用于开售倒计时精准触发。
    通过 /otn/login/conf 响应中的 data.now（毫秒时间戳）估算时钟偏移。
    """

    _lock = threading.Lock()
    _offset_seconds = 0.0
    _last_sync_monotonic = 0.0
    _synced = False
    SYNC_TTL_SECONDS = 600.0

    @classmethod
    def update_from_conf(cls, server_now_ms, rtt_seconds=0.0):
        """使用已获取的 /otn/login/conf 中的 data.now 更新偏移量"""
        try:
            server_ts = float(server_now_ms) / 1000.0
        except (TypeError, ValueError):
            return False
        local_ts = time.time()
        # 扣除一半往返耗时以逼近真实服务器时间
        estimated_server_ts = server_ts + max(0.0, float(rtt_seconds)) / 2.0
        with cls._lock:
            cls._offset_seconds = estimated_server_ts - local_ts
            cls._last_sync_monotonic = time.monotonic()
            cls._synced = True
        return True

    @classmethod
    def sync(cls, session=None, force=False):
        """主动向 12306 请求一次对时"""
        with cls._lock:
            if not force and cls._synced and (time.monotonic() - cls._last_sync_monotonic) < cls.SYNC_TTL_SECONDS:
                return cls._offset_seconds

        sess = session or Request()
        t0 = time.monotonic()
        resp = sess.get(API_USER_LOGIN_CHECK, timeout=5)
        rtt = time.monotonic() - t0
        data = resp.json()
        server_now_ms = data.get('data.now') if isinstance(data, dict) else None
        if server_now_ms:
            cls.update_from_conf(server_now_ms, rtt_seconds=rtt)
        return cls.offset_seconds()

    @classmethod
    def offset_seconds(cls):
        with cls._lock:
            return cls._offset_seconds

    @classmethod
    def is_synced(cls):
        with cls._lock:
            return cls._synced

    @classmethod
    def now(cls):
        """返回校准后的当前本地 datetime（与 12306 服务器时间对齐）"""
        return datetime.datetime.fromtimestamp(time.time() + cls.offset_seconds())
