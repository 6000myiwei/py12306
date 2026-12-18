# -*- coding: utf-8 -*-
import datetime
import json
import os
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

from py12306.app import Dict
from py12306.config import Config
from py12306.helpers.api import (
    API_AUTH_UAMAUTHCLIENT,
    API_AUTH_UAMTK,
    API_CHECK_ORDER_INFO,
    API_CHECK_USER,
    API_CONFIRM_SINGLE_FOR_QUEUE,
    API_GET_QUEUE_COUNT,
    API_INITDC_URL,
    API_QUERY_INIT_PAGE,
    API_QUERY_ORDER_WAIT_TIME,
    API_RESULT_ORDER_FOR_DC_QUEUE,
    API_SUBMIT_ORDER_REQUEST,
    API_USER_INFO,
    API_USER_LOGIN_CHECK,
)
from py12306.helpers.clock import ServerClock
from py12306.helpers.func import Const
from py12306.log.query_log import QueryLog
from py12306.order.order import Order
from py12306.query.job import Job
from py12306.query.query import Query
from py12306.user.job import UserJob
from py12306.user.user import User


class FakeResponse:
    """轻量模拟 requests.Response，支持本仓库 Dict 点号访问协议"""

    def __init__(self, json_data=None, text='', status_code=200, headers=None, elapsed_sec=0.05, url='https://kyfw.12306.cn/mock'):
        self._json_data = json_data
        self.text = text if text else (json.dumps(json_data) if json_data is not None else '')
        self.status_code = status_code
        self.reason = 'OK' if status_code == 200 else 'Error'
        self.headers = headers or ({'Content-Type': 'application/json'} if json_data is not None else {'Content-Type': 'text/html'})
        self.elapsed = datetime.timedelta(seconds=elapsed_sec)
        self.url = url

    def json(self, default=None):
        if default is None:
            default = {}
        if isinstance(self._json_data, dict):
            return Dict(self._json_data)
        if self._json_data is not None:
            return self._json_data
        try:
            parsed = json.loads(self.text)
            return Dict(parsed) if isinstance(parsed, dict) else parsed
        except Exception:
            return Dict(default)


def build_train_row(
    train_code='G1',
    train_no='24000000G101',
    left_date='20270101',
    secret_str='ENCODED_SECRET_G1',
    order_text='预订',
    can_web_buy='Y',
    second_class='有',
    first_class='无',
    left_time='08:00',
    arrive_time='12:30',
):
    """构造标准 12306 竖线分隔车次字符串（>= 35 个字段）"""
    fields = [''] * 36
    fields[0] = secret_str
    fields[1] = order_text
    fields[2] = train_no
    fields[3] = train_code
    fields[6] = 'BJP'
    fields[7] = 'SHH'
    fields[8] = left_time
    fields[9] = arrive_time
    fields[11] = can_web_buy
    fields[13] = left_date
    fields[30] = second_class  # 二等座
    fields[31] = first_class   # 一等座
    return '|'.join(fields)


INIT_DC_HTML_WITHOUT_ORDER_REQUEST_DTO = """
<html><body><script>
var globalRepeatSubmitToken = 'TOKEN_20270101_OK';
var ticketInfoForPassengerForm = {
    'tour_flag': 'dc',
    'purpose_codes': '00',
    'key_check_isChange': 'KEY_CHECK_XYZ',
    'leftTicketStr': 'LEFT_TICKET_STR_123',
    'train_location': 'P2',
    'queryLeftTicketRequestDTO': {
        'train_no': '24000000G101',
        'station_train_code': 'G1',
        'from_station': 'BJP',
        'to_station': 'SHH'
    }
};
var if_check_slide_passcode = '0';
</script></body></html>
"""


class DummyQuery:
    """隔离真实网络初始化的最小 Query 替身"""

    def __init__(self, session=None):
        self.api_type = 'leftTicket/queryG'
        self.interval = {'min': 1.0, 'max': 2.0}
        self.session = session or MagicMock()
        self.jobs = []
        self.refresh_calls = 0
        self.created_probe_sessions = []

    def create_query_session(self):
        sess = MagicMock()
        sess.get.return_value = FakeResponse(text="var CLeftTicketUrl = 'leftTicket/queryG';")
        self.created_probe_sessions.append(sess)
        return sess

    def refresh_query_api_type(self, session=None):
        self.refresh_calls += 1
        self.api_type = 'leftTicket/queryZ'
        return self.api_type


def make_test_job(query, start_time=None, train_numbers=None, seats=None, left_dates=None):
    info = {
        'job_name': 'test-bj-sh',
        'account_key': '0',
        'left_dates': left_dates or [(datetime.date.today() + datetime.timedelta(days=14)).strftime('%Y-%m-%d')],
        'stations': {'left': '北京', 'arrive': '上海'},
        'members': ['张三'],
        'seats': seats or ['二等座'],
        'train_numbers': train_numbers if train_numbers is not None else ['G1', 'G3'],
        'start_time': start_time,
    }
    job = Job(info=info, query=query)
    job.passengers = [{
        'name': '张三',
        'id_card': '110101199001011234',
        'id_card_type': '1',
        'mobile': '13800138000',
        'type': '1',
        'type_text': '成人',
        'enc_str': 'ENC123',
    }]
    query.jobs.append(job)
    return job


def make_test_user(session=None):
    user = UserJob({'key': '0', 'user_name': 'tester', 'password': '', 'type': 'qr'})
    if session is not None:
        user.session = session
    user.info = {'user_name': 'tester'}
    user.is_ready = True
    return user


class TestServerClock(unittest.TestCase):
    def setUp(self):
        ServerClock.reset()

    def tearDown(self):
        ServerClock.reset()

    def test_sync_precise_picks_smallest_rtt_sample(self):
        # 构造 3 次采样：第 1 次抖动 180ms，第 2 次干净 40ms，第 3 次抖动 140ms
        rtts = [0.18, 0.04, 0.14]
        offsets = [0.60, 0.50, 0.58]
        call_idx = {'i': 0}

        class FakeSess:
            def get(self, url, timeout=5):
                idx = call_idx['i']
                call_idx['i'] += 1
                rtt = rtts[idx]
                time.sleep(rtt)
                # 服务端时间戳在请求中点近似为 local_ts + offset - rtt/2
                server_ms = int((time.time() + offsets[idx] - rtt / 2.0) * 1000)
                return FakeResponse(json_data={'data': {'now': server_ms}})

        offset, best_rtt = ServerClock.sync_precise(session=FakeSess(), samples=3, interval=0.01)
        self.assertLess(best_rtt, 0.09)
        self.assertAlmostEqual(offset, 0.50, delta=0.05)
        one_way = ServerClock.estimated_one_way_seconds()
        self.assertGreaterEqual(one_way, ServerClock.MIN_ONE_WAY_SECONDS)
        self.assertLessEqual(one_way, ServerClock.MAX_ONE_WAY_SECONDS)
        self.assertAlmostEqual(one_way, best_rtt / 2.0, delta=0.005)


class TestPhasedStandbyAndStaggeredLaunch(unittest.TestCase):
    def setUp(self):
        ServerClock.reset()
        self._orig_cfg = {
            'QUERY_JOB_THREAD_ENABLED': Config().QUERY_JOB_THREAD_ENABLED,
            'PRE_START_WARMUP_SECONDS': Config().PRE_START_WARMUP_SECONDS,
            'PRE_START_SYNC_SECONDS': Config().PRE_START_SYNC_SECONDS,
            'PRE_START_CONN_WARMUP_SECONDS': Config().PRE_START_CONN_WARMUP_SECONDS,
            'LAUNCH_STAGGER_PROBES': Config().LAUNCH_STAGGER_PROBES,
            'LAUNCH_STAGGER_STEP_MS': Config().LAUNCH_STAGGER_STEP_MS,
            'LAUNCH_RETRY_WINDOW_SECONDS': Config().LAUNCH_RETRY_WINDOW_SECONDS,
            'BURST_DURATION_SECONDS': Config().BURST_DURATION_SECONDS,
            'BURST_QUERY_INTERVAL': Config().BURST_QUERY_INTERVAL,
            'CDN_ENABLED': Config().CDN_ENABLED,
            'CLUSTER_ENABLED': Config().CLUSTER_ENABLED,
            'ORDER_COOLDOWN_SECONDS': Config().ORDER_COOLDOWN_SECONDS,
            'ORDER_SKIP_CHECK_USER_IF_RECENT': Config().ORDER_SKIP_CHECK_USER_IF_RECENT,
            'ORDER_SKIP_QUEUE_COUNT': Config().ORDER_SKIP_QUEUE_COUNT,
        }
        Config().QUERY_JOB_THREAD_ENABLED = 1
        Config().CDN_ENABLED = 0
        Config().CLUSTER_ENABLED = 0
        Const.IS_TEST = False

    def tearDown(self):
        for k, v in self._orig_cfg.items():
            setattr(Config(), k, v)
        ServerClock.reset()

    def test_far_standby_makes_zero_query_requests_and_interrupts_cleanly(self):
        future_start = (datetime.datetime.now() + datetime.timedelta(hours=2)).strftime('%Y-%m-%d %H:%M:%S')
        dummy_q = DummyQuery()
        job = make_test_job(dummy_q, start_time=future_start)
        job.session = MagicMock()

        def stopper():
            time.sleep(0.15)
            job.destroy()

        t = threading.Thread(target=stopper, daemon=True)
        t.start()

        t0 = time.monotonic()
        state = job.wait_for_start_window()
        elapsed = time.monotonic() - t0

        self.assertEqual(state, 'stopped')
        self.assertLess(elapsed, 1.0)
        # 远期挂机期间必须零查票请求
        job.session.get.assert_not_called()
        self.assertEqual(dummy_q.refresh_calls, 0)

    def test_single_thread_multi_job_defers_standby_job_without_blocking(self):
        Config().QUERY_JOB_THREAD_ENABLED = 0
        future_start = (datetime.datetime.now() + datetime.timedelta(hours=3)).strftime('%Y-%m-%d %H:%M:%S')
        dummy_q = DummyQuery()
        job1 = make_test_job(dummy_q, start_time=future_start)
        _job2 = make_test_job(dummy_q, start_time=None)

        state = job1.wait_for_start_window()
        self.assertEqual(state, 'deferred')
        self.assertTrue(job1.is_in_standby)

    def test_not_on_sale_detection(self):
        dummy_q = DummyQuery()
        job = make_test_job(dummy_q, train_numbers=['G1'])

        resp_not_open = FakeResponse(json_data={
            'data': {'result': [build_train_row(train_code='G1', secret_str='', order_text='08点起售', can_web_buy='IS_TIME_NOT_BUY', second_class='*')]}
        })
        resp_open = FakeResponse(json_data={
            'data': {'result': [build_train_row(train_code='G1', secret_str='SECRET_OK', order_text='预订', can_web_buy='Y', second_class='有')]}
        })
        resp_sold_out = FakeResponse(json_data={
            'data': {'result': [build_train_row(train_code='G1', secret_str='', order_text='预订', can_web_buy='N', second_class='无')]}
        })

        self.assertTrue(job._is_response_not_on_sale(resp_not_open))
        self.assertFalse(job._is_response_not_on_sale(resp_open))
        self.assertFalse(job._is_response_not_on_sale(resp_sold_out))

    def test_staggered_launch_probe1_wins_when_probe0_too_early_and_cancels_probe2(self):
        Config().LAUNCH_STAGGER_PROBES = 3
        Config().LAUNCH_STAGGER_STEP_MS = 100
        # 设定最小 RTT = 40ms -> half_rtt = 20ms
        ServerClock._min_rtt_seconds = 0.04
        ServerClock._synced = True

        dummy_q = DummyQuery()
        start_dt = datetime.datetime.now() + datetime.timedelta(seconds=0.15)
        job = make_test_job(dummy_q, start_time=start_dt.strftime('%Y-%m-%d %H:%M:%S'))
        job._start_timestamp = start_dt.timestamp()

        probe_hits = []

        # Probe 0: 早到 20ms，返回“08点起售”
        sess0 = MagicMock()
        def get0(url, **kwargs):
            probe_hits.append((0, time.monotonic()))
            return FakeResponse(json_data={
                'data': {'result': [build_train_row(train_code='G1', secret_str='', order_text='08点起售', can_web_buy='IS_TIME_NOT_BUY', second_class='*')]}
            })
        sess0.get.side_effect = get0

        # Probe 1: 晚 100ms 发射，命中已开售有票！
        sess1 = MagicMock()
        def get1(url, **kwargs):
            probe_hits.append((1, time.monotonic()))
            return FakeResponse(json_data={
                'data': {'result': [build_train_row(train_code='G1', secret_str='WINNING_SECRET', order_text='预订', can_web_buy='Y', second_class='有')]}
            })
        sess1.get.side_effect = get1

        # Probe 2: 晚 200ms 发射，应被取消而不发出请求
        sess2 = MagicMock()
        def get2(url, **kwargs):
            probe_hits.append((2, time.monotonic()))
            return FakeResponse(json_data={'data': {'result': []}})
        sess2.get.side_effect = get2

        job.session = sess0
        job._probe_sessions = [sess1, sess2]

        winning_resp = job._execute_staggered_launch(job.stations[0], job.left_dates[0])
        self.assertIsNotNone(winning_resp)
        self.assertFalse(job._is_response_not_on_sale(winning_resp))
        self.assertIn('WINNING_SECRET', winning_resp.json().get('data.result')[0])
        # Probe 0 和 Probe 1 应已执行，且 Probe 2 被提前取消
        hit_ids = [h[0] for h in probe_hits]
        self.assertIn(0, hit_ids)
        self.assertIn(1, hit_ids)
        self.assertNotIn(2, hit_ids)
        self.assertTrue(job._launch_fired)


class TestOrderHotPathAndSelectiveCooldown(unittest.TestCase):
    def setUp(self):
        self._orig_cfg = {
            'ORDER_SKIP_CHECK_USER_IF_RECENT': Config().ORDER_SKIP_CHECK_USER_IF_RECENT,
            'ORDER_SKIP_QUEUE_COUNT': Config().ORDER_SKIP_QUEUE_COUNT,
            'ORDER_COOLDOWN_SECONDS': Config().ORDER_COOLDOWN_SECONDS,
            'IS_DEBUG': Config().IS_DEBUG,
            'CLUSTER_ENABLED': Config().CLUSTER_ENABLED,
            'QUERY_JOB_THREAD_ENABLED': Config().QUERY_JOB_THREAD_ENABLED,
        }
        Config().IS_DEBUG = False
        Config().CLUSTER_ENABLED = 0
        Config().QUERY_JOB_THREAD_ENABLED = 0
        Config().ORDER_SKIP_CHECK_USER_IF_RECENT = 1
        Config().ORDER_SKIP_QUEUE_COUNT = 1
        Config().ORDER_COOLDOWN_SECONDS = 30
        Const.IS_TEST = False

    def tearDown(self):
        for k, v in self._orig_cfg.items():
            setattr(Config(), k, v)

    def test_fast_5_rtt_order_skips_check_user_and_queue_count(self):
        called_urls = []

        class MockOrderSession:
            def post(self, url, data=None, headers=None, **kwargs):
                called_urls.append(url)
                if url == API_SUBMIT_ORDER_REQUEST:
                    return FakeResponse(json_data={'status': True, 'data': 'N'})
                if url == API_INITDC_URL:
                    return FakeResponse(text=INIT_DC_HTML_WITHOUT_ORDER_REQUEST_DTO, headers={'Content-Type': 'text/html'})
                if url == API_CHECK_ORDER_INFO:
                    return FakeResponse(json_data={'status': True, 'data': {'submitStatus': True, 'ifShowPassCode': 'N'}})
                if url == API_CONFIRM_SINGLE_FOR_QUEUE:
                    return FakeResponse(json_data={'status': True, 'data': {'submitStatus': True}})
                if url == API_RESULT_ORDER_FOR_DC_QUEUE:
                    return FakeResponse(json_data={'status': True})
                raise AssertionError(f'Unexpected POST {url}')

            def get(self, url, headers=None, **kwargs):
                called_urls.append(url)
                if url.startswith(API_QUERY_ORDER_WAIT_TIME.split('?')[0]):
                    return FakeResponse(json_data={'status': True, 'data': {'orderId': 'E20270101001', 'waitTime': -1}})
                raise AssertionError(f'Unexpected GET {url}')

        dummy_q = DummyQuery()
        job = make_test_job(dummy_q)
        job.refresh_station(job.stations[0])
        job.left_date = job.left_dates[0]
        job.ticket_info = build_train_row(train_code='G1').split('|')
        job.set_seat('二等座')

        user = make_test_user(session=MockOrderSession())
        # 模拟 T-3s 刚刚完成登录态校验与连接预热
        user.last_session_verified_monotonic = time.monotonic()

        with patch.object(Order, 'order_did_success', return_value=True):
            order = Order(query=job, user=user)
            ok = order.normal_order()

        self.assertTrue(ok)
        self.assertEqual(order.order_id, 'E20270101001')
        # 确认跳过 checkUser 和 getQueueCount
        self.assertNotIn(API_CHECK_USER, called_urls)
        self.assertNotIn(API_GET_QUEUE_COUNT, called_urls)
        # 确认核心 4 POST + 1 GET 排队 + 1 确认结果按序完成
        self.assertEqual(called_urls[0], API_SUBMIT_ORDER_REQUEST)
        self.assertEqual(called_urls[1], API_INITDC_URL)
        self.assertEqual(called_urls[2], API_CHECK_ORDER_INFO)
        self.assertEqual(called_urls[3], API_CONFIRM_SINGLE_FOR_QUEUE)
        self.assertTrue(called_urls[4].startswith(API_QUERY_ORDER_WAIT_TIME.split('?')[0]))
        self.assertEqual(called_urls[5], API_RESULT_ORDER_FOR_DC_QUEUE)
        # 下单期间后台心跳应处于静音窗口
        self.assertTrue(user.is_in_quiet_window())

    def test_queue_sold_out_fails_fast_without_3s_sleep_and_fails_over_to_second_train(self):
        attempts = []

        class FailFirstThenSucceedSession:
            def post(self, url, data=None, headers=None, **kwargs):
                if url == API_SUBMIT_ORDER_REQUEST:
                    attempts.append(data['secretStr'])
                    return FakeResponse(json_data={'status': True, 'data': 'N'})
                if url == API_INITDC_URL:
                    return FakeResponse(text=INIT_DC_HTML_WITHOUT_ORDER_REQUEST_DTO, headers={'Content-Type': 'text/html'})
                if url == API_CHECK_ORDER_INFO:
                    return FakeResponse(json_data={'status': True, 'data': {'submitStatus': True, 'ifShowPassCode': 'N'}})
                if url == API_CONFIRM_SINGLE_FOR_QUEUE:
                    return FakeResponse(json_data={'status': True, 'data': {'submitStatus': True}})
                if url == API_RESULT_ORDER_FOR_DC_QUEUE:
                    return FakeResponse(json_data={'status': True})
                return FakeResponse(json_data={})

            def get(self, url, headers=None, **kwargs):
                if len(attempts) == 1:
                    # 第一志愿 G1 进队列后发现票已抢光
                    return FakeResponse(json_data={'status': True, 'data': {'msg': '对不起，余票不足，出票失败'}})
                # 第二志愿 G3 立即接棒出票成功
                return FakeResponse(json_data={'status': True, 'data': {'orderId': 'E20270101_G3', 'waitTime': -1}})

        dummy_q = DummyQuery()
        job = make_test_job(dummy_q, train_numbers=['G1', 'G3'])
        job.refresh_station(job.stations[0])
        job.left_date = job.left_dates[0]
        user = make_test_user(session=FailFirstThenSucceedSession())
        user.last_session_verified_monotonic = time.monotonic()

        resp = FakeResponse(json_data={
            'data': {
                'result': [
                    build_train_row(train_code='G1', train_no='NO_G1', secret_str='SECRET_G1'),
                    build_train_row(train_code='G3', train_no='NO_G3', secret_str='SECRET_G3'),
                ]
            }
        })

        with patch.object(User, 'is_empty', return_value=False), \
             patch.object(job, 'get_user', return_value=user), \
             patch.object(Order, 'order_did_success', return_value=True), \
             patch('py12306.query.job.Event') as mock_event:
            mock_event.return_value.job_destroy.side_effect = lambda d: setattr(job, 'is_alive', False)
            t0 = time.monotonic()
            job.handle_response(resp)
            elapsed = time.monotonic() - t0

        # 确认两趟车都尝试了，且 G1 失败后没有 3 秒硬睡，毫秒级切到 G3 并成功
        self.assertEqual(attempts, ['SECRET_G1', 'SECRET_G3'])
        self.assertLess(elapsed, 0.5)
        self.assertTrue(job.is_in_cooldown('NO_G1', '二等座'))
        self.assertFalse(job.is_in_cooldown('NO_G3', '二等座'))

    def test_transient_init_dc_busy_does_not_cooldown_train(self):
        class BusyInitDcSession:
            def post(self, url, data=None, headers=None, **kwargs):
                if url == API_SUBMIT_ORDER_REQUEST:
                    return FakeResponse(json_data={'status': True, 'data': 'N'})
                if url == API_INITDC_URL:
                    return FakeResponse(text='<html>系统忙，请稍后重试</html>', headers={'Content-Type': 'text/html'})
                return FakeResponse(json_data={})

        dummy_q = DummyQuery()
        job = make_test_job(dummy_q, train_numbers=['G1'])
        job.refresh_station(job.stations[0])
        job.left_date = job.left_dates[0]
        user = make_test_user(session=BusyInitDcSession())
        user.last_session_verified_monotonic = time.monotonic()

        resp = FakeResponse(json_data={
            'data': {'result': [build_train_row(train_code='G1', train_no='NO_G1', secret_str='SECRET_G1')]}
        })

        with patch.object(User, 'is_empty', return_value=False), \
             patch.object(job, 'get_user', return_value=user):
            job.handle_response(resp)

        # 偶发“系统忙”属于 transient 错误，不应被关进 30s 冷却小黑屋
        self.assertFalse(job.is_in_cooldown('NO_G1', '二等座'))


class TestUserHeartbeatAndLogIO(unittest.TestCase):
    def setUp(self):
        self._orig_idle = Config().USER_HEARTBEAT_IDLE_INTERVAL
        self._orig_hb = Config().USER_HEARTBEAT_INTERVAL
        self._orig_save = Config().QUERY_STATUS_SAVE_INTERVAL
        Config().USER_HEARTBEAT_INTERVAL = 120
        Config().USER_HEARTBEAT_IDLE_INTERVAL = 300

    def tearDown(self):
        Config().USER_HEARTBEAT_IDLE_INTERVAL = self._orig_idle
        Config().USER_HEARTBEAT_INTERVAL = self._orig_hb
        Config().QUERY_STATUS_SAVE_INTERVAL = self._orig_save

    def test_quiet_window_blocks_heartbeat_and_standby_uses_check_user(self):
        posted = []

        class FakeUserSess:
            def post(self, url, data=None, headers=None, **kwargs):
                posted.append(url)
                if url == API_CHECK_USER:
                    return FakeResponse(json_data={'status': True, 'data': {'flag': True}})
                if url == API_USER_INFO['url']:
                    return FakeResponse(json_data={'data': {'userDTO': {'loginUserDTO': {'name': 'tester'}}}})
                return FakeResponse(json_data={})

        user = make_test_user(session=FakeUserSess())
        user.last_heartbeat = 0

        # 1) 静音窗口内完全不发心跳
        user.enter_quiet_window(10)
        with patch.object(user, 'is_first_time', return_value=False):
            self.assertTrue(user.check_heartbeat())
        self.assertEqual(posted, [])

        # 2) 退出静音窗口 + 远期挂机状态：发 /otn/login/checkUser 真保活，不发 initQueryUserInfoApi
        user._quiet_until_monotonic = 0.0
        with patch.object(user, 'is_first_time', return_value=False), \
             patch.object(Query, 'is_account_in_standby', return_value=True), \
             patch.object(user, 'user_did_load'):
            self.assertTrue(user.check_heartbeat())

        self.assertEqual(posted, [API_CHECK_USER])
        self.assertNotIn(API_USER_INFO['url'], posted)

    def test_heartbeat_network_error_does_not_force_relogin(self):
        class FlakySess:
            def post(self, url, data=None, headers=None, **kwargs):
                return FakeResponse(text='Bad Gateway', status_code=502)

        user = make_test_user(session=FlakySess())
        user.last_heartbeat = 0
        with patch.object(user, 'is_first_time', return_value=False), \
             patch.object(user, 'handle_login') as mock_login, \
             patch.object(user, 'silent_reauth') as mock_reauth:
            self.assertTrue(user.check_heartbeat())
        mock_login.assert_not_called()
        mock_reauth.assert_not_called()
        self.assertGreater(user._next_heartbeat_retry_monotonic, time.monotonic())

    def test_heartbeat_expired_recovers_silently_via_uamtk_without_qr(self):
        called = []

        class ReauthSess:
            def post(self, url, data=None, headers=None, **kwargs):
                called.append(url)
                if url == API_CHECK_USER:
                    return FakeResponse(json_data={'status': True, 'data': {'flag': False}})
                if url == API_AUTH_UAMTK['url']:
                    return FakeResponse(json_data={'result_code': 0, 'newapptk': 'NEW_TK_999'})
                if url == API_AUTH_UAMAUTHCLIENT['url']:
                    return FakeResponse(json_data={'result_code': 0, 'username': 'tester'})
                return FakeResponse(json_data={})

        user = make_test_user(session=ReauthSess())
        user.last_heartbeat = 0
        with patch.object(user, 'is_first_time', return_value=False), \
             patch.object(user, 'save_user') as mock_save, \
             patch.object(user, 'user_did_load'), \
             patch.object(user, 'handle_login') as mock_login:
            self.assertTrue(user.check_heartbeat())

        self.assertEqual(called, [API_CHECK_USER, API_AUTH_UAMTK['url'], API_AUTH_UAMAUTHCLIENT['url']])
        mock_save.assert_called_once()
        mock_login.assert_not_called()
        self.assertTrue(user.is_session_recently_verified(max_age=5.0))

    def test_heartbeat_falls_back_to_qr_only_when_uamtk_also_expired(self):
        class FullyExpiredSess:
            def post(self, url, data=None, headers=None, **kwargs):
                if url == API_CHECK_USER:
                    return FakeResponse(json_data={'status': True, 'data': {'flag': False}})
                if url == API_AUTH_UAMTK['url']:
                    return FakeResponse(json_data={'result_code': 1, 'result_message': '用户未登录'})
                return FakeResponse(json_data={})

        user = make_test_user(session=FullyExpiredSess())
        user.last_heartbeat = 0
        with patch.object(user, 'is_first_time', return_value=False), \
             patch.object(user, 'user_did_load'), \
             patch.object(user, 'handle_login', return_value=True) as mock_login:
            self.assertTrue(user.check_heartbeat())
        mock_login.assert_called_once_with(expire=True)

    def test_warm_for_order_and_response_hook_try_silent_reauth_first(self):
        class ReauthOnlySess:
            def post(self, url, data=None, headers=None, **kwargs):
                if url == API_CHECK_USER:
                    return FakeResponse(json_data={'status': True, 'data': {'flag': False}})
                if url == API_AUTH_UAMTK['url']:
                    return FakeResponse(json_data={'result_code': 0, 'newapptk': 'FRESH_TK'})
                if url == API_AUTH_UAMAUTHCLIENT['url']:
                    return FakeResponse(json_data={'result_code': 0, 'username': 'tester'})
                return FakeResponse(json_data={})

        user = make_test_user(session=ReauthOnlySess())
        with patch.object(user, 'save_user'):
            self.assertTrue(user.warm_for_order())

        # response_login_check 收到 noLogin 时优先静默续签，成功则不弹窗重扫
        nologin_resp = FakeResponse(json_data={'data': {'noLogin': 'true'}})
        with patch.object(user, 'save_user'), \
             patch.object(user, 'handle_login') as mock_login:
            user.response_login_check(nologin_resp)
        mock_login.assert_not_called()

    def test_response_login_check_skips_html_json_parsing(self):
        user = make_test_user()
        html_resp = MagicMock()
        html_resp.headers = {'Content-Type': 'text/html; charset=UTF-8'}
        user.response_login_check(html_resp)
        html_resp.json.assert_not_called()

    def test_query_log_throttles_status_json_writes(self):
        Config().QUERY_STATUS_SAVE_INTERVAL = 5
        qlog = QueryLog()
        with tempfile.TemporaryDirectory() as tmpdir:
            orig_path = qlog.data_path
            qlog.data_path = os.path.join(tmpdir, 'status.json')
            qlog._unsaved_count = 0
            qlog._last_save_monotonic = time.monotonic()
            try:
                with patch.object(qlog, 'save_data', wraps=qlog.save_data) as spy_save:
                    for _ in range(9):
                        qlog.refresh_data()
                    # 第 5 次写 1 次，总共 9 次只应落盘 1 次
                    self.assertEqual(spy_save.call_count, 1)
                    qlog.refresh_data()
                    self.assertEqual(spy_save.call_count, 2)
            finally:
                qlog.data_path = orig_path


class TestEndToEndReleaseSimulation(unittest.TestCase):
    """端到端模拟 2027-01-01 开售完整链路：挂机 -> 预热 -> 对时 -> 连接预热 -> 交错点火 -> 5-RTT 下单 -> 队列失败切备选 -> 出票成功"""

    def setUp(self):
        ServerClock.reset()
        self._orig = {
            'QUERY_JOB_THREAD_ENABLED': Config().QUERY_JOB_THREAD_ENABLED,
            'PRE_START_WARMUP_SECONDS': Config().PRE_START_WARMUP_SECONDS,
            'PRE_START_SYNC_SECONDS': Config().PRE_START_SYNC_SECONDS,
            'PRE_START_CONN_WARMUP_SECONDS': Config().PRE_START_CONN_WARMUP_SECONDS,
            'LAUNCH_STAGGER_PROBES': Config().LAUNCH_STAGGER_PROBES,
            'LAUNCH_STAGGER_STEP_MS': Config().LAUNCH_STAGGER_STEP_MS,
            'LAUNCH_RETRY_WINDOW_SECONDS': Config().LAUNCH_RETRY_WINDOW_SECONDS,
            'ORDER_SKIP_CHECK_USER_IF_RECENT': Config().ORDER_SKIP_CHECK_USER_IF_RECENT,
            'ORDER_SKIP_QUEUE_COUNT': Config().ORDER_SKIP_QUEUE_COUNT,
            'CDN_ENABLED': Config().CDN_ENABLED,
            'CLUSTER_ENABLED': Config().CLUSTER_ENABLED,
            'IS_DEBUG': Config().IS_DEBUG,
        }
        Config().QUERY_JOB_THREAD_ENABLED = 1
        Config().PRE_START_WARMUP_SECONDS = 1.65
        Config().PRE_START_SYNC_SECONDS = 1.45
        Config().PRE_START_CONN_WARMUP_SECONDS = 1.05
        Config().LAUNCH_STAGGER_PROBES = 3
        Config().LAUNCH_STAGGER_STEP_MS = 60
        Config().LAUNCH_RETRY_WINDOW_SECONDS = 2.0
        Config().ORDER_SKIP_CHECK_USER_IF_RECENT = 1
        Config().ORDER_SKIP_QUEUE_COUNT = 1
        Config().CDN_ENABLED = 0
        Config().CLUSTER_ENABLED = 0
        Config().IS_DEBUG = False
        Const.IS_TEST = False

    def tearDown(self):
        for k, v in self._orig.items():
            setattr(Config(), k, v)
        ServerClock.reset()

    def test_full_release_pipeline_for_2027_01_01(self):
        release_ts = time.time() + 1.85
        flip_ts = release_ts + 0.04  # 模拟 12306 在 T+40ms 才翻牌放票
        timeline = []
        order_attempts = []

        class Simulated12306Session:
            def get(self, url, headers=None, timeout=5, allow_redirects=False):
                now = time.time()
                if url == API_QUERY_INIT_PAGE:
                    return FakeResponse(text="var CLeftTicketUrl = 'leftTicket/queryZ';")
                if url == API_USER_LOGIN_CHECK:
                    time.sleep(0.02)
                    return FakeResponse(json_data={'data': {'now': int(time.time() * 1000)}})
                if 'leftTicket/query' in url:
                    timeline.append(('query', now - release_ts))
                    if now < flip_ts:
                        rows = [
                            build_train_row(train_code='G1', train_no='T_G1', left_date='20270101', secret_str='', order_text='08点起售', can_web_buy='IS_TIME_NOT_BUY', second_class='*'),
                            build_train_row(train_code='G3', train_no='T_G3', left_date='20270101', secret_str='', order_text='08点起售', can_web_buy='IS_TIME_NOT_BUY', second_class='*'),
                        ]
                    else:
                        rows = [
                            build_train_row(train_code='G1', train_no='T_G1', left_date='20270101', secret_str='SEC_G1_2027', order_text='预订', can_web_buy='Y', second_class='有'),
                            build_train_row(train_code='G3', train_no='T_G3', left_date='20270101', secret_str='SEC_G3_2027', order_text='预订', can_web_buy='Y', second_class='有'),
                        ]
                    return FakeResponse(json_data={'data': {'result': rows}})
                if url.startswith(API_QUERY_ORDER_WAIT_TIME.split('?')[0]):
                    if len(order_attempts) == 1:
                        return FakeResponse(json_data={'status': True, 'data': {'msg': '余票不足'}})
                    return FakeResponse(json_data={'status': True, 'data': {'orderId': 'E20270101_SUCCESS', 'waitTime': -1}})
                return FakeResponse(json_data={})

            def post(self, url, data=None, headers=None, timeout=5):
                if url == API_CHECK_USER:
                    timeline.append(('checkUser', time.time() - release_ts))
                    return FakeResponse(json_data={'data': {'flag': True}})
                if url == API_SUBMIT_ORDER_REQUEST:
                    order_attempts.append(data['secretStr'])
                    timeline.append(('submit', time.time() - release_ts))
                    return FakeResponse(json_data={'status': True, 'data': 'N'})
                if url == API_INITDC_URL:
                    return FakeResponse(text=INIT_DC_HTML_WITHOUT_ORDER_REQUEST_DTO, headers={'Content-Type': 'text/html'})
                if url == API_CHECK_ORDER_INFO:
                    return FakeResponse(json_data={'status': True, 'data': {'submitStatus': True, 'ifShowPassCode': 'N'}})
                if url == API_CONFIRM_SINGLE_FOR_QUEUE:
                    return FakeResponse(json_data={'status': True, 'data': {'submitStatus': True}})
                if url == API_RESULT_ORDER_FOR_DC_QUEUE:
                    return FakeResponse(json_data={'status': True})
                return FakeResponse(json_data={})

            def close(self):
                pass

        sim_query_helper = DummyQuery(session=Simulated12306Session())
        sim_query_helper.create_query_session = lambda: Simulated12306Session()

        job = make_test_job(
            sim_query_helper,
            start_time=datetime.datetime.fromtimestamp(release_ts).strftime('%Y-%m-%d %H:%M:%S'),
            train_numbers=['G1', 'G3'],
            left_dates=['2027-01-01'],
        )
        # 保留精确亚秒级开售时间
        job._start_timestamp = release_ts
        job.session = Simulated12306Session()

        user = make_test_user(session=Simulated12306Session())
        success_orders = []

        def fake_order_success(self_order):
            success_orders.append(self_order.order_id)
            return True

        with patch.object(User, 'is_empty', return_value=False), \
             patch.object(job, 'get_user', return_value=user), \
             patch.object(Order, 'order_did_success', fake_order_success), \
             patch('py12306.query.job.FastEndpointSelector.select_fastest', return_value='124.225.115.67') as mock_fast_ip, \
             patch('py12306.query.job.Event') as mock_event:
            mock_event.return_value.job_destroy.side_effect = lambda d: job.destroy()
            job.start()

        # 0) 战前预热自动触发了实时官方边缘节点优选
        mock_fast_ip.assert_called_once_with(force=True)

        # 1) 所有查票请求均不得在开售预热/挂机阶段提前发出（均应在 T - 0.1s 之后）
        query_times = [dt for kind, dt in timeline if kind == 'query']
        self.assertGreaterEqual(len(query_times), 2)
        self.assertGreater(min(query_times), -0.15)
        # 2) 战前刷新过 api_type，且在开售前已预热校验 checkUser，开售后下单未再调用 checkUser
        self.assertEqual(sim_query_helper.refresh_calls, 1)
        check_user_after_release = [dt for kind, dt in timeline if kind == 'checkUser' and dt > 0]
        self.assertEqual(check_user_after_release, [])
        # 3) 第一志愿 G1 排队无票后毫秒级切到 G3，最终在开售后极短时间内成功出票
        self.assertEqual(order_attempts, ['SEC_G1_2027', 'SEC_G3_2027'])
        self.assertEqual(success_orders, ['E20270101_SUCCESS'])
        submit_times = [dt for kind, dt in timeline if kind == 'submit']
        self.assertLess(max(submit_times), 0.5)

    def test_late_start_within_1s_skips_heavy_warmup_to_protect_launch(self):
        release_ts = time.time() + 0.35
        dummy_q = DummyQuery()
        job = make_test_job(
            dummy_q,
            start_time=datetime.datetime.fromtimestamp(release_ts).strftime('%Y-%m-%d %H:%M:%S'),
            left_dates=['2027-01-01'],
        )
        job._start_timestamp = release_ts
        t0 = time.monotonic()
        state = job.wait_for_start_window()
        self.assertEqual(state, 'ready')
        self.assertLess(time.monotonic() - t0, 0.1)
        self.assertEqual(dummy_q.refresh_calls, 0)


if __name__ == '__main__':
    unittest.main()
