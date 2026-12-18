# -*- coding: utf-8 -*-
import datetime
import threading
import time

from py12306.helpers.api import API_USER_LOGIN_CHECK
from py12306.helpers.request import Request


class ServerClock:
    """
    与 12306 服务器时间对时，用于开售倒计时精准触发。
    通过 /otn/login/conf 响应中的 data.now（毫秒时间戳）估算时钟偏移，
    并记录实测 RTT 用于动态估算单程网络耗时。
    """

    _lock = threading.Lock()
    _offset_seconds = 0.0
    _last_sync_monotonic = 0.0
    _min_rtt_seconds = 0.08
    _last_rtt_seconds = 0.08
    _synced = False
    SYNC_TTL_SECONDS = 600.0
    MIN_ONE_WAY_SECONDS = 0.01
    MAX_ONE_WAY_SECONDS = 0.25

    @classmethod
    def reset(cls):
        """重置时钟状态（主要用于测试）"""
        with cls._lock:
            cls._offset_seconds = 0.0
            cls._last_sync_monotonic = 0.0
            cls._min_rtt_seconds = 0.08
            cls._last_rtt_seconds = 0.08
            cls._synced = False

    @classmethod
    def update_from_conf(cls, server_now_ms, rtt_seconds=0.0, update_rtt=True):
        """使用已获取的 /otn/login/conf 中的 data.now 更新偏移量"""
        try:
            server_ts = float(server_now_ms) / 1000.0
        except (TypeError, ValueError):
            return False
        rtt = max(0.0, float(rtt_seconds))
        local_ts = time.time()
        # 扣除一半往返耗时以逼近真实服务器时间
        estimated_server_ts = server_ts + rtt / 2.0
        with cls._lock:
            cls._offset_seconds = estimated_server_ts - local_ts
            cls._last_sync_monotonic = time.monotonic()
            if update_rtt and rtt > 0:
                cls._last_rtt_seconds = rtt
                if not cls._synced or rtt < cls._min_rtt_seconds:
                    cls._min_rtt_seconds = rtt
            cls._synced = True
        return True

    @classmethod
    def _sample_once(cls, sess):
        t0 = time.monotonic()
        resp = sess.get(API_USER_LOGIN_CHECK, timeout=5)
        rtt = time.monotonic() - t0
        local_ts = time.time()
        data = resp.json()
        server_now_ms = data.get('data.now') if isinstance(data, dict) else None
        if not server_now_ms:
            return None
        try:
            server_ts = float(server_now_ms) / 1000.0
        except (TypeError, ValueError):
            return None
        offset = (server_ts + max(0.0, rtt) / 2.0) - local_ts
        return offset, max(0.0, rtt)

    @classmethod
    def sync(cls, session=None, force=False):
        """主动向 12306 请求一次对时"""
        with cls._lock:
            if not force and cls._synced and (time.monotonic() - cls._last_sync_monotonic) < cls.SYNC_TTL_SECONDS:
                return cls._offset_seconds

        sess = session or Request()
        sample = cls._sample_once(sess)
        if sample is not None:
            offset, rtt = sample
            with cls._lock:
                cls._offset_seconds = offset
                cls._last_sync_monotonic = time.monotonic()
                if rtt > 0:
                    cls._last_rtt_seconds = rtt
                    if not cls._synced or rtt < cls._min_rtt_seconds:
                        cls._min_rtt_seconds = rtt
                cls._synced = True
        return cls.offset_seconds()

    @classmethod
    def sync_precise(cls, session=None, samples=3, interval=0.12):
        """
        多采样高精度对时：连续采样取 RTT 最小的一次作为最终时钟偏移与网络延迟估计，
        有效滤除单次网络抖动或排队延迟。
        返回 (offset_seconds, best_rtt_seconds)。
        """
        sess = session or Request()
        best = None
        count = max(1, int(samples))
        for i in range(count):
            sample = cls._sample_once(sess)
            if sample is not None:
                if best is None or sample[1] < best[1]:
                    best = sample
            if i + 1 < count and interval > 0:
                time.sleep(interval)

        if best is not None:
            offset, best_rtt = best
            with cls._lock:
                cls._offset_seconds = offset
                cls._last_sync_monotonic = time.monotonic()
                if best_rtt > 0:
                    cls._last_rtt_seconds = best_rtt
                    cls._min_rtt_seconds = best_rtt
                cls._synced = True
            return offset, best_rtt
        return cls.offset_seconds(), cls.min_rtt_seconds()

    @classmethod
    def offset_seconds(cls):
        with cls._lock:
            return cls._offset_seconds

    @classmethod
    def min_rtt_seconds(cls):
        with cls._lock:
            return cls._min_rtt_seconds

    @classmethod
    def estimated_one_way_seconds(cls):
        """基于实测最小 RTT 估算单程耗时，并做安全上下界限制"""
        half_rtt = cls.min_rtt_seconds() / 2.0
        return max(cls.MIN_ONE_WAY_SECONDS, min(cls.MAX_ONE_WAY_SECONDS, half_rtt))

    @classmethod
    def is_synced(cls):
        with cls._lock:
            return cls._synced

    @classmethod
    def now_timestamp(cls):
        """返回校准后的 Unix 时间戳（秒）"""
        return time.time() + cls.offset_seconds()

    @classmethod
    def now(cls):
        """返回校准后的当前本地 datetime（与 12306 服务器时间对齐）"""
        return datetime.datetime.fromtimestamp(cls.now_timestamp())
