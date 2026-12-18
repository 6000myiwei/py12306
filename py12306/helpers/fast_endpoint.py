# -*- coding: utf-8 -*-
import concurrent.futures
import ipaddress
import socket
import threading
import time

import requests
import urllib3
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPSConnection
from urllib3.connectionpool import HTTPSConnectionPool
from urllib3.util import connection as urllib3_conn

from py12306.helpers.api import HOST_URL_OF_12306


def _is_valid_public_ipv4(value):
    try:
        addr = ipaddress.ip_address(str(value).strip())
        return addr.version == 4 and addr.is_global
    except ValueError:
        return False


def _build_socket_options():
    """构建低延迟 TCP 选项（TCP_NODELAY + SO_KEEPALIVE）"""
    opts = list(HTTPSConnection.default_socket_options)
    nodelay = (socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    keepalive = (socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    if nodelay not in opts:
        opts.append(nodelay)
    if keepalive not in opts:
        opts.append(keepalive)
    return opts


class FastEndpointSelector:
    """
    基于实时 DNS / DoH 的 12306 官方边缘节点测速与优选器。
    相比陈旧的静态 cdn.txt：
    - 仅从本机 DNS + 阿里 DoH + 腾讯 DNSPod 拉取当前最新的官方有效 IP；
    - 测速时使用完整 HTTPS + TLS SNI + 证书校验，并以 Keep-Alive 温连接 RTT 排序；
    - 锁定延迟最低的官方 IP 并配合 Keep-Alive 复用；若运行中该 IP 异常，自动摘除并回退次优 IP 或系统 DNS。
    """

    _lock = threading.RLock()
    _pinned_ip = None
    _pinned_rtt = None
    _ranked_ips = []
    _failed_ips = set()
    _last_probe_monotonic = 0.0

    DOH_ALIYUN = 'https://223.5.5.5/resolve?name={host}&type=A'
    HTTPDNS_DNSPOD = 'https://119.29.29.29/d?dn={host}'

    @classmethod
    def reset(cls):
        with cls._lock:
            cls._pinned_ip = None
            cls._pinned_rtt = None
            cls._ranked_ips = []
            cls._failed_ips = set()
            cls._last_probe_monotonic = 0.0

    @classmethod
    def set_pinned_ip(cls, ip, rtt=None, ranked_ips=None):
        with cls._lock:
            cls._pinned_ip = ip
            cls._pinned_rtt = rtt
            if ranked_ips is not None:
                cls._ranked_ips = list(ranked_ips)
            cls._last_probe_monotonic = time.monotonic()

    @classmethod
    def get_pinned_ip(cls, host=HOST_URL_OF_12306):
        if host != HOST_URL_OF_12306:
            return None
        from py12306.config import Config
        if not Config().FAST_IP_OPTIMIZE_ENABLED or Config().is_cdn_enabled():
            return None
        with cls._lock:
            return cls._pinned_ip

    @classmethod
    def get_status(cls):
        with cls._lock:
            return {
                'pinned_ip': cls._pinned_ip,
                'pinned_rtt': cls._pinned_rtt,
                'ranked_ips': list(cls._ranked_ips),
            }

    @classmethod
    def mark_ip_failed(cls, ip):
        """运行期连接失败时立即摘除故障 IP，自动切至次优 IP 或回退系统 DNS"""
        if not ip:
            return None
        with cls._lock:
            cls._failed_ips.add(ip)
            cls._ranked_ips = [item for item in cls._ranked_ips if item.get('ip') != ip]
            if cls._pinned_ip == ip:
                if cls._ranked_ips:
                    nxt = cls._ranked_ips[0]
                    cls._pinned_ip = nxt['ip']
                    cls._pinned_rtt = nxt.get('warm_rtt') or nxt.get('connect_rtt')
                else:
                    cls._pinned_ip = None
                    cls._pinned_rtt = None
            return cls._pinned_ip

    @classmethod
    def _resolve_local_dns(cls, host):
        ips = []
        try:
            infos = socket.getaddrinfo(host, 443, socket.AF_INET, socket.SOCK_STREAM)
            for info in infos:
                ip = info[4][0]
                if _is_valid_public_ipv4(ip) and ip not in ips:
                    ips.append(ip)
        except Exception:
            pass
        return ips

    @classmethod
    def _resolve_aliyun_doh(cls, host, timeout=2.0):
        ips = []
        try:
            resp = requests.get(
                cls.DOH_ALIYUN.format(host=host),
                headers={'Accept': 'application/dns-json'},
                timeout=timeout,
            )
            if resp.status_code == 200:
                data = resp.json()
                for ans in data.get('Answer') or []:
                    if ans.get('type') == 1:
                        ip = ans.get('data', '')
                        if _is_valid_public_ipv4(ip) and ip not in ips:
                            ips.append(ip)
        except Exception:
            pass
        return ips

    @classmethod
    def _resolve_dnspod(cls, host, timeout=2.0):
        ips = []
        try:
            resp = requests.get(cls.HTTPDNS_DNSPOD.format(host=host), timeout=timeout)
            if resp.status_code == 200:
                for token in resp.text.strip().split(';'):
                    token = token.strip()
                    if _is_valid_public_ipv4(token) and token not in ips:
                        ips.append(token)
        except Exception:
            pass
        return ips

    @classmethod
    def discover_candidate_ips(cls, host=HOST_URL_OF_12306, timeout=2.0):
        """并发从本机 DNS、阿里 DoH、腾讯 DNSPod 收集当前最新的官方候选 IPv4"""
        ips = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as executor:
            futures = [
                executor.submit(cls._resolve_local_dns, host),
                executor.submit(cls._resolve_aliyun_doh, host, timeout),
                executor.submit(cls._resolve_dnspod, host, timeout),
            ]
            for fut in concurrent.futures.as_completed(futures):
                try:
                    for ip in fut.result() or []:
                        if ip not in ips:
                            ips.append(ip)
                except Exception:
                    pass
        return ips

    @classmethod
    def probe_ip(cls, ip, host=HOST_URL_OF_12306, probe_path='/otn/login/conf', timeout=2.5):
        """
        对单个候选 IP 做真实 HTTPS 测速（保持 Host=host 与完整 TLS SNI 证书验证）。
        发两次请求：第 1 次测建连+首响，第 2 次测 Keep-Alive 温连接 RTT。
        """
        sess = requests.Session()
        adapter = PinnedHTTPAdapter(target_host=host, explicit_ip=ip, pool_connections=2, pool_maxsize=2)
        sess.mount('https://', adapter)
        url = f'https://{host}{probe_path}'
        headers = {
            'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36',
            'Accept': 'application/json, text/javascript, */*; q=0.01',
            'Connection': 'keep-alive',
        }
        try:
            t0 = time.monotonic()
            r1 = sess.get(url, headers=headers, timeout=timeout)
            connect_rtt = time.monotonic() - t0
            if r1.status_code != 200:
                return {'ip': ip, 'ok': False, 'error': f'HTTP {r1.status_code}'}
            body = r1.json()
            if not isinstance(body, dict) or 'data' not in body:
                return {'ip': ip, 'ok': False, 'error': 'unexpected response body'}

            t1 = time.monotonic()
            r2 = sess.get(url, headers=headers, timeout=timeout)
            warm_rtt = time.monotonic() - t1
            if r2.status_code != 200:
                warm_rtt = connect_rtt

            return {
                'ip': ip,
                'ok': True,
                'connect_rtt': round(connect_rtt, 4),
                'warm_rtt': round(warm_rtt, 4),
            }
        except Exception as e:
            return {'ip': ip, 'ok': False, 'error': str(e)}
        finally:
            try:
                sess.close()
            except Exception:
                pass

    @classmethod
    def select_fastest(cls, host=HOST_URL_OF_12306, max_candidates=10, timeout=2.5, force=False):
        """发现候选 IP -> 并发 HTTPS 测速 -> 按温连接 RTT 排序并锁定最快官方节点"""
        from py12306.config import Config
        if not Config().FAST_IP_OPTIMIZE_ENABLED or Config().is_cdn_enabled():
            return None

        ttl = float(Config().FAST_IP_TTL_SECONDS)
        with cls._lock:
            if not force and cls._pinned_ip and (time.monotonic() - cls._last_probe_monotonic) < ttl:
                return cls._pinned_ip

        candidates = cls.discover_candidate_ips(host=host, timeout=timeout)[:max_candidates]
        if not candidates:
            return cls.get_pinned_ip(host)

        results = []
        workers = min(8, len(candidates))
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
            futures = [executor.submit(cls.probe_ip, ip, host, '/otn/login/conf', timeout) for ip in candidates]
            for fut in concurrent.futures.as_completed(futures):
                try:
                    res = fut.result()
                    if res and res.get('ok'):
                        results.append(res)
                except Exception:
                    pass

        if not results:
            return None

        results.sort(key=lambda item: (item['warm_rtt'], item['connect_rtt']))
        best = results[0]
        with cls._lock:
            cls._failed_ips.clear()
            cls._ranked_ips = results
            cls._pinned_ip = best['ip']
            cls._pinned_rtt = best['warm_rtt']
            cls._last_probe_monotonic = time.monotonic()
        return best['ip']


def _make_pinned_https_pool_cls(target_host, explicit_ip=None):
    """动态构造支持指定 IP 建连同时保留原始 Host / TLS SNI / 证书校验的 HTTPSConnectionPool"""

    class _PinnedHTTPSConnection(HTTPSConnection):
        def _new_conn(self):
            pinned_ip = explicit_ip if (explicit_ip and self.host == target_host) else (
                FastEndpointSelector.get_pinned_ip(self.host) if self.host == target_host else None
            )
            if pinned_ip:
                try:
                    return urllib3_conn.create_connection(
                        (pinned_ip, self.port),
                        self.timeout,
                        source_address=self.source_address,
                        socket_options=self.socket_options,
                    )
                except Exception:
                    # 显式测速模式直接抛错；运行期模式自动摘除故障 IP 并透明回退系统 DNS
                    if explicit_ip:
                        raise
                    FastEndpointSelector.mark_ip_failed(pinned_ip)
            return super()._new_conn()

    class _PinnedHTTPSConnectionPool(HTTPSConnectionPool):
        ConnectionCls = _PinnedHTTPSConnection

    return _PinnedHTTPSConnectionPool


class PinnedHTTPAdapter(HTTPAdapter):
    """
    启用 TCP_NODELAY + SO_KEEPALIVE，并支持按最优官方 IP 建连的 HTTPAdapter。
    保留完整 URL、Host、Cookie 作用域、TLS SNI 证书校验和 Keep-Alive 连接复用。
    """

    def __init__(self, target_host=HOST_URL_OF_12306, explicit_ip=None, **kwargs):
        self._target_host = target_host
        self._explicit_ip = explicit_ip
        super().__init__(**kwargs)

    def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
        pool_kwargs.setdefault('socket_options', _build_socket_options())
        super().init_poolmanager(connections, maxsize, block=block, **pool_kwargs)
        # 替换 https 连接池类，使发往 target_host 的连接优先使用最优官方 IP
        pool_classes = dict(self.poolmanager.pool_classes_by_scheme)
        pool_classes['https'] = _make_pinned_https_pool_cls(self._target_host, self._explicit_ip)
        self.poolmanager.pool_classes_by_scheme = pool_classes
