# -*- coding: utf-8 -*-
import json
import os
import socket
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

from py12306.config import Config, EnvLoader
from py12306.helpers.api import API_INITDC_URL, API_QUERY_INIT_PAGE, API_SUBMIT_ORDER_REQUEST, HOST_URL_OF_12306
from py12306.helpers.fast_endpoint import FastEndpointSelector, PinnedHTTPAdapter, _build_socket_options
from py12306.helpers.request import Request, _derive_sec_ch_headers
from scripts import sync_browser_fingerprint as sync_fp


class TestFastEndpointSelector(unittest.TestCase):
    def setUp(self):
        FastEndpointSelector.reset()
        self._orig_fast = Config().FAST_IP_OPTIMIZE_ENABLED
        self._orig_cdn = Config().CDN_ENABLED
        self._orig_ttl = Config().FAST_IP_TTL_SECONDS
        Config().FAST_IP_OPTIMIZE_ENABLED = 1
        Config().CDN_ENABLED = 0
        Config().FAST_IP_TTL_SECONDS = 600

    def tearDown(self):
        Config().FAST_IP_OPTIMIZE_ENABLED = self._orig_fast
        Config().CDN_ENABLED = self._orig_cdn
        Config().FAST_IP_TTL_SECONDS = self._orig_ttl
        FastEndpointSelector.reset()

    def test_socket_options_include_nodelay_and_keepalive(self):
        opts = _build_socket_options()
        self.assertIn((socket.IPPROTO_TCP, socket.TCP_NODELAY, 1), opts)
        self.assertIn((socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1), opts)

    def test_discover_deduplicates_and_filters_private_ips(self):
        with patch.object(FastEndpointSelector, '_resolve_local_dns', return_value=['114.114.114.114']), \
             patch.object(FastEndpointSelector, '_resolve_aliyun_doh', return_value=['114.114.114.114', '223.5.5.5']), \
             patch.object(FastEndpointSelector, '_resolve_dnspod', return_value=['119.29.29.29']):
            ips = FastEndpointSelector.discover_candidate_ips()
        self.assertEqual(set(ips), {'114.114.114.114', '223.5.5.5', '119.29.29.29'})
        self.assertEqual(len(ips), 3)

    def test_select_fastest_ranks_by_warm_rtt_and_fails_over_on_error(self):
        probe_map = {
            '114.114.114.114': {'ip': '114.114.114.114', 'ok': True, 'connect_rtt': 0.08, 'warm_rtt': 0.045},
            '223.5.5.5': {'ip': '223.5.5.5', 'ok': True, 'connect_rtt': 0.05, 'warm_rtt': 0.015},
            '119.29.29.29': {'ip': '119.29.29.29', 'ok': False, 'error': 'timeout'},
        }
        with patch.object(FastEndpointSelector, 'discover_candidate_ips', return_value=list(probe_map.keys())), \
             patch.object(FastEndpointSelector, 'probe_ip', side_effect=lambda ip, *a, **kw: probe_map[ip]):
            best = FastEndpointSelector.select_fastest(force=True)

        self.assertEqual(best, '223.5.5.5')
        self.assertEqual(FastEndpointSelector.get_pinned_ip(HOST_URL_OF_12306), '223.5.5.5')
        self.assertIsNone(FastEndpointSelector.get_pinned_ip('example.com'))

        # 主 IP 故障时自动切到次优 IP
        nxt = FastEndpointSelector.mark_ip_failed('223.5.5.5')
        self.assertEqual(nxt, '114.114.114.114')
        self.assertEqual(FastEndpointSelector.get_pinned_ip(HOST_URL_OF_12306), '114.114.114.114')

        # 所有候选 IP 都故障时清空回退系统 DNS
        nxt2 = FastEndpointSelector.mark_ip_failed('114.114.114.114')
        self.assertIsNone(nxt2)
        self.assertIsNone(FastEndpointSelector.get_pinned_ip(HOST_URL_OF_12306))

    def test_pinned_adapter_routes_to_pinned_ip_with_fallback(self):
        FastEndpointSelector.set_pinned_ip('223.5.5.5', rtt=0.015, ranked_ips=[{'ip': '223.5.5.5', 'warm_rtt': 0.015}])
        adapter = PinnedHTTPAdapter(target_host=HOST_URL_OF_12306)
        pool_cls = adapter.poolmanager.pool_classes_by_scheme['https']
        conn = pool_cls.ConnectionCls(HOST_URL_OF_12306, port=443)

        # 1) 正常情况下连接到 pinned IP，同时保持 host 仍为 kyfw.12306.cn（确保 SNI 和证书校验）
        with patch('py12306.helpers.fast_endpoint.urllib3_conn.create_connection', return_value=MagicMock()) as mock_cc:
            conn._new_conn()
            self.assertEqual(mock_cc.call_args[0][0], ('223.5.5.5', 443))
            self.assertEqual(conn.host, HOST_URL_OF_12306)

        # 2) pinned IP 建连失败时自动摘除并回退到原始域名连接
        fake_sock = MagicMock()
        call_addrs = []

        def fake_create(addr, *args, **kwargs):
            call_addrs.append(addr)
            if addr[0] == '223.5.5.5':
                raise OSError('connection refused')
            return fake_sock

        with patch('py12306.helpers.fast_endpoint.urllib3_conn.create_connection', side_effect=fake_create):
            sock = conn._new_conn()
        self.assertIs(sock, fake_sock)
        self.assertEqual(call_addrs, [('223.5.5.5', 443), (HOST_URL_OF_12306, 443)])
        self.assertIsNone(FastEndpointSelector.get_pinned_ip(HOST_URL_OF_12306))


class TestRequestBrowserHeaders(unittest.TestCase):
    def setUp(self):
        self._orig_ua = Config().USER_AGENT

    def tearDown(self):
        Config().USER_AGENT = self._orig_ua

    def test_custom_ua_and_sec_ch_headers_and_12306_enrichment(self):
        custom_ua = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36'
        Config().USER_AGENT = custom_ua
        req = Request()
        self.assertEqual(req.headers['User-Agent'], custom_ua)
        self.assertIn('"134"', req.headers['sec-ch-ua'])
        self.assertEqual(req.headers['sec-ch-ua-platform'], '"Windows"')

        # 12306 XHR POST 自动补全 X-Requested-With / Origin / Sec-Fetch-Mode: cors
        kw_xhr = {}
        req._enrich_12306_headers('POST', API_SUBMIT_ORDER_REQUEST, kw_xhr)
        self.assertEqual(kw_xhr['headers']['X-Requested-With'], 'XMLHttpRequest')
        self.assertEqual(kw_xhr['headers']['Origin'], 'https://kyfw.12306.cn')
        self.assertEqual(kw_xhr['headers']['Sec-Fetch-Mode'], 'cors')

        # 12306 HTML 文档页面使用 navigate/document 头，不带 X-Requested-With
        kw_doc = {}
        req._enrich_12306_headers('POST', API_INITDC_URL, kw_doc)
        self.assertEqual(kw_doc['headers']['Sec-Fetch-Mode'], 'navigate')
        self.assertEqual(kw_doc['headers']['Sec-Fetch-Dest'], 'document')
        self.assertNotIn('X-Requested-With', kw_doc['headers'])

        # 第三方通知 URL 不注入 12306 专用头
        kw_ext = {}
        req._enrich_12306_headers('POST', 'https://oapi.dingtalk.com/robot/send', kw_ext)
        self.assertEqual(kw_ext, {})

        # Firefox UA 不伪造 Chromium sec-ch-ua
        self.assertEqual(_derive_sec_ch_headers('Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:130.0) Gecko/20100101 Firefox/130.0'), {})


class TestSyncBrowserFingerprintScript(unittest.TestCase):
    def test_parse_curl_bash_and_extracts_ua(self):
        sample_curl = """curl 'https://kyfw.12306.cn/otn/login/conf' \\
  -H 'accept: */*' \\
  -b 'JSESSIONID=ABC; RAIL_EXPIRATION=1800000000000; RAIL_DEVICEID=MyDevId123%3D%3D; route=xyz' \\
  -H 'user-agent: Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/135.0.0.0 Safari/537.36'
"""
        parsed = sync_fp.parse_fingerprint_text(sample_curl)
        self.assertEqual(parsed['RAIL_DEVICEID'], 'MyDevId123==')
        self.assertEqual(parsed['RAIL_EXPIRATION'], '1800000000000')
        self.assertIn('Chrome/135.0.0.0', parsed['USER_AGENT'])

    def test_parse_console_json_and_raw_cookie(self):
        console_json = json.dumps({
            'cookie': 'BIGipServerotn=123; RAIL_DEVICEID=JsonDev_999; RAIL_EXPIRATION=1890000000000',
            'userAgent': 'Mozilla/5.0 Chrome/133.0.0.0 Safari/537.36',
        })
        parsed = sync_fp.parse_fingerprint_text(console_json)
        self.assertEqual(parsed['RAIL_DEVICEID'], 'JsonDev_999')
        self.assertEqual(parsed['RAIL_EXPIRATION'], '1890000000000')
        self.assertEqual(parsed['USER_AGENT'], 'Mozilla/5.0 Chrome/133.0.0.0 Safari/537.36')

        raw = 'RAIL_EXPIRATION=1880000000000; RAIL_DEVICEID=RawDevId_ABC'
        parsed2 = sync_fp.parse_fingerprint_text(raw)
        self.assertEqual(parsed2['RAIL_DEVICEID'], 'RawDevId_ABC')
        self.assertEqual(parsed2['RAIL_EXPIRATION'], '1880000000000')

        # 现版 12306（无 RAIL_DEVICEID，仅含 uKey / SF_cookie_2 与 User-Agent）同样应成功解析，并排除敏感 tk
        modern_json = json.dumps({
            'cookie': 'tk=SECRET_DO_NOT_SAVE; SF_cookie_2=35501787; uKey=abc123def456; guidesStatus=off',
            'userAgent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Chrome/159.0.0.0 Safari/537.36',
        })
        parsed4 = sync_fp.parse_fingerprint_text(modern_json)
        self.assertEqual(parsed4['USER_AGENT'], 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Chrome/159.0.0.0 Safari/537.36')
        self.assertEqual(parsed4['BROWSER_COOKIES']['uKey'], 'abc123def456')
        self.assertEqual(parsed4['BROWSER_COOKIES']['SF_cookie_2'], '35501787')
        self.assertNotIn('tk', parsed4['BROWSER_COOKIES'])

        # 同步到 env.py 后能正确被 EnvLoader 解析
        with tempfile.TemporaryDirectory() as tmpdir:
            env_path = os.path.join(tmpdir, 'env.py')
            with open(env_path, 'w', encoding='utf-8') as f:
                f.write("QUERY_INTERVAL = 1\n")
            sync_fp.update_env_file(
                env_path,
                user_agent=parsed4['USER_AGENT'],
                browser_cookies=parsed4['BROWSER_COOKIES'],
            )
            loaded = dict(EnvLoader.load_with_file(env_path))
            self.assertEqual(loaded['BROWSER_COOKIES']['uKey'], 'abc123def456')
            self.assertEqual(loaded['USER_AGENT'], parsed4['USER_AGENT'])

    def test_extract_from_firefox_sqlite(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db1 = os.path.join(tmpdir, 'old.sqlite')
            db2 = os.path.join(tmpdir, 'new.sqlite')
            for path, dev, exp in ((db1, 'OLD_DEV', '1700000000000'), (db2, 'NEW_DEV_OK', '1900000000000')):
                conn = sqlite3.connect(path)
                conn.execute('CREATE TABLE moz_cookies (host TEXT, name TEXT, value TEXT)')
                conn.execute("INSERT INTO moz_cookies VALUES ('.12306.cn', 'RAIL_DEVICEID', ?)", (dev,))
                conn.execute("INSERT INTO moz_cookies VALUES ('.12306.cn', 'RAIL_EXPIRATION', ?)", (exp,))
                conn.commit()
                conn.close()

            extracted = sync_fp.extract_from_firefox(profile_paths=[db1, db2])
            self.assertEqual(extracted['RAIL_DEVICEID'], 'NEW_DEV_OK')
            self.assertEqual(extracted['RAIL_EXPIRATION'], '1900000000000')

    def test_update_env_file_preserves_other_settings_and_parses_cleanly(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            env_path = os.path.join(tmpdir, 'env.py')
            with open(env_path, 'w', encoding='utf-8') as f:
                f.write(
                    "# 个人配置\n"
                    "QUERY_INTERVAL = 2\n"
                    "CACHE_RAIL_ID_ENABLED = 0\n"
                    "RAIL_EXPIRATION = ''\n"
                    "RAIL_DEVICEID = ''\n"
                )
            sync_fp.update_env_file(
                env_path,
                device_id='SyncedDevice_XYZ',
                expiration='1900000000000',
                user_agent='Mozilla/5.0 Chrome/135.0.0.0',
            )
            loaded = dict(EnvLoader.load_with_file(env_path))
            self.assertEqual(loaded['QUERY_INTERVAL'], 2)
            self.assertEqual(loaded['CACHE_RAIL_ID_ENABLED'], 1)
            self.assertEqual(loaded['RAIL_DEVICEID'], 'SyncedDevice_XYZ')
            self.assertEqual(loaded['RAIL_EXPIRATION'], '1900000000000')
            self.assertEqual(loaded['USER_AGENT'], 'Mozilla/5.0 Chrome/135.0.0.0')

    def test_expiration_status_formatting(self):
        future_ms = str(int((time.time() + 86400 * 5) * 1000))
        desc, expired = sync_fp.format_expiration_status(future_ms)
        self.assertFalse(expired)
        self.assertIn('剩余约', desc)

        past_ms = str(int((time.time() - 3600) * 1000))
        desc2, expired2 = sync_fp.format_expiration_status(past_ms)
        self.assertTrue(expired2)
        self.assertIn('已过期', desc2)


if __name__ == '__main__':
    unittest.main()
