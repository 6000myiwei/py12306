import datetime
import queue
import random
import threading
import time
from datetime import timedelta

from py12306.app import app_available_check
from py12306.cluster.cluster import Cluster
from py12306.config import Config
from py12306.helpers.api import API_QUERY_INIT_PAGE, LEFT_TICKETS
from py12306.helpers.clock import ServerClock
from py12306.helpers.event import Event
from py12306.helpers.fast_endpoint import FastEndpointSelector
from py12306.helpers.func import *
from py12306.helpers.station import Station
from py12306.helpers.type import OrderSeatType, SeatType
from py12306.log.query_log import QueryLog
from py12306.log.user_log import UserLog
from py12306.order.order import Order
from py12306.user.user import User


class Job:
    """
    查询任务（支持 start_time 分阶段静默挂机 -> 战前预热 -> 动态 RTT 交错点火 -> 爆发期 -> 常规捡漏）
    """
    INDEX_TICKET_NUM = 11
    INDEX_TRAIN_NUMBER = 3
    INDEX_TRAIN_NO = 2
    INDEX_LEFT_DATE = 13
    INDEX_LEFT_STATION = 6  # 4 5 始发 终点
    INDEX_ARRIVE_STATION = 7
    INDEX_ORDER_TEXT = 1  # 下单文字
    INDEX_SECRET_STR = 0
    INDEX_LEFT_TIME = 8
    INDEX_ARRIVE_TIME = 9

    max_buy_time = 30  # 允许提前配置待起售日期（常规预售期 15 天）
    STANDBY_LOG_INTERVAL_SECONDS = 600.0
    LAUNCH_NOT_ON_SALE_RETRY_SLEEP = 0.03

    def __init__(self, info, query):
        self.id = 0
        self.is_alive = True
        self._stop_event = threading.Event()
        self.job_name = None
        self.left_dates = []
        self.left_date = None
        self.stations = []
        self.left_station = ''
        self.arrive_station = ''
        self.left_station_code = ''
        self.arrive_station_code = ''
        self.from_time = timedelta(hours=0)
        self.to_time = timedelta(hours=24)

        self.account_key = '0'
        self.allow_seats = []
        self.current_seat = None
        self.current_seat_name = ''
        self.current_order_seat = None
        self.allow_train_numbers = []
        self.except_train_numbers = []
        self.priority_mode = 'train'  # 'train' (车次优先) | 'seat' (席别优先)
        self.choose_seats = ''        # 选座，如 '1A1F'
        self.start_time = None
        self._parsed_start_time = None
        self._start_timestamp = None

        # 开售分阶段状态
        self.is_in_standby = False
        self._warmup_done = False
        self._precise_sync_done = False
        self._conn_warmed = False
        self._launch_fired = False
        self._last_standby_log_monotonic = 0.0
        self._probe_sessions = []

        self.members = []
        self.member_num = 0
        self.member_num_take = 0  # 最终提交的人数
        self.passengers = []
        self.allow_less_member = False
        self.retry_time = 3

        self.interval = {}
        self.burst_interval = {}
        self.interval_additional = 0.0
        self.interval_additional_max = 10.0
        self.error_streak = 0

        self.cluster = Cluster()
        self.query = query
        self.ticket_info = []
        self.is_cdn = False
        self.query_time_out = 5
        # 失败车次+席别的短时冷却表（小黑屋）: {(date, train_no, seat_name): expire_monotonic}
        self.cooldown_map = {}

        # 为每个查询任务准备独立的 Session（避免多线程共享 requests.Session 的线程安全问题）
        if Config().QUERY_JOB_THREAD_ENABLED:
            self.session = self.query.create_query_session()
            self._warm_session_cookies()
        else:
            self.session = self.query.session

        self.init_data(info)
        self.update_interval()

    def _warm_session_cookies(self, session=None):
        sess = session or self.session
        try:
            sess.get(API_QUERY_INIT_PAGE, timeout=self.query_time_out)
        except Exception:
            pass

    @staticmethod
    def _parse_start_time(value):
        if not value:
            return None
        for fmt in ('%Y-%m-%d-%H-%M-%S', '%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M'):
            try:
                return datetime.datetime.strptime(str(value).strip(), fmt)
            except ValueError:
                continue
        raise ValueError(f'无法解析 start_time 格式: {value}，请使用 YYYY-MM-DD HH:MM:SS 或 YYYY-MM-DD-HH-MM-SS')

    @staticmethod
    def _format_duration(seconds):
        total = max(0, int(seconds))
        hours, rem = divmod(total, 3600)
        minutes, secs = divmod(rem, 60)
        if hours > 0:
            return f'{hours}小时{minutes}分{secs}秒'
        if minutes > 0:
            return f'{minutes}分{secs}秒'
        return f'{secs}秒'

    def init_data(self, info):
        self.id = md5(info)
        self.left_dates = list(info.get('left_dates') or [])
        stations = info.get('stations')
        self.stations = [stations] if isinstance(stations, dict) else list(stations or [])
        if not self.job_name:  # name 不能被修改
            self.job_name = info.get('job_name',
                                     '{} -> {}'.format(self.stations[0]['left'], self.stations[0]['arrive']))

        self.account_key = str(info.get('account_key'))
        self.allow_seats = list(info.get('seats') or [])
        self.allow_train_numbers = list(info.get('train_numbers') or [])
        self.except_train_numbers = list(info.get('except_train_numbers') or [])
        self.priority_mode = info.get('priority_mode') or 'train'
        self.choose_seats = str(info.get('choose_seats') or '').upper()
        self.start_time = info.get('start_time')
        self._parsed_start_time = self._parse_start_time(self.start_time)
        self._start_timestamp = self._parsed_start_time.timestamp() if self._parsed_start_time else None
        # 如果启动时开售时间已经过去超过爆发期，直接标记已过起售，按常规捡漏运行
        if self._start_timestamp is not None:
            elapsed = ServerClock.now_timestamp() - self._start_timestamp
            if elapsed > float(Config().LAUNCH_RETRY_WINDOW_SECONDS):
                self._warmup_done = True
                self._precise_sync_done = True
                self._conn_warmed = True
                self._launch_fired = True

        self.members = list(map(str, info.get('members') or []))
        self.member_num = len(self.members)
        self.member_num_take = self.member_num
        self.allow_less_member = bool(info.get('allow_less_member'))
        period = info.get('period')
        if isinstance(period, dict):
            if 'from' in period:
                parts = period['from'].split(':')
                if len(parts) == 2:
                    self.from_time = timedelta(hours=int(parts[0]), minutes=int(parts[1]))
            if 'to' in period:
                parts = period['to'].split(':')
                if len(parts) == 2:
                    self.to_time = timedelta(hours=int(parts[0]), minutes=int(parts[1]))

    def update_interval(self):
        self.interval = self.query.interval
        self.burst_interval = init_interval_by_number(Config().BURST_QUERY_INTERVAL)

    def run(self):
        self.start()

    def seconds_until_start(self):
        """距离开售时刻的剩余秒数（负数表示已开售）；未配置 start_time 返回 None"""
        if self._start_timestamp is None:
            return None
        return self._start_timestamp - ServerClock.now_timestamp()

    def is_in_burst_window(self):
        """是否处于开售爆发期（T+0 ~ T+BURST_DURATION_SECONDS）"""
        remaining = self.seconds_until_start()
        if remaining is None:
            return False
        elapsed = -remaining
        return -0.5 <= elapsed <= float(Config().BURST_DURATION_SECONDS)

    def is_in_launch_retry_window(self):
        """是否处于开售瞬间极速重试窗口（用于未起售状态零停顿重发）"""
        remaining = self.seconds_until_start()
        if remaining is None:
            return False
        elapsed = -remaining
        return -0.5 <= elapsed <= float(Config().LAUNCH_RETRY_WINDOW_SECONDS)

    def check_current_time(self):
        """向后兼容方法：判断是否已进入或超过起售窗口"""
        remaining = self.seconds_until_start()
        if remaining is None:
            return True
        return remaining <= float(Config().PRE_START_CONN_WARMUP_SECONDS)

    def _interruptible_sleep(self, seconds):
        if seconds <= 0:
            return
        self._stop_event.wait(seconds)

    def _wait_until_server_ts(self, target_ts, cancel_event=None):
        """按校准后的 ServerClock 阶梯收敛等待到目标时间戳（毫秒级精度）"""
        while self.is_alive and not self._stop_event.is_set():
            if cancel_event is not None and cancel_event.is_set():
                return False
            diff = target_ts - ServerClock.now_timestamp()
            if diff <= 0:
                return True
            if diff > 1.0:
                self._interruptible_sleep(min(0.5, diff - 0.5))
            elif diff > 0.1:
                self._interruptible_sleep(diff - 0.05)
            elif diff > 0.015:
                time.sleep(0.005)
            else:
                time.sleep(0.001)
        return False

    def _prepare_launch_probe_sessions(self, count):
        """在开售前预热并发探针的独立 Session 与 TCP/TLS 连接"""
        self._close_probe_sessions()
        extra = max(0, int(count) - 1)
        for _ in range(extra):
            sess = self.query.create_query_session()
            self._warm_session_cookies(sess)
            self._probe_sessions.append(sess)

    def _close_probe_sessions(self):
        for sess in self._probe_sessions:
            try:
                sess.close()
            except Exception:
                pass
        self._probe_sessions = []

    def _do_preflight_warmup(self):
        """阶段二（T-180s）：优选最低延迟官方边缘节点、刷新最新查票接口/Cookie、检查账号乘客、清空退避与冷却"""
        self._warmup_done = True
        self.error_streak = 0
        self.interval_additional = 0.0
        self.cooldown_map.clear()

        QueryLog.add_quick_log(
            f'[战前预热] 任务 [{self.job_name}] 进入开售预热阶段，正在优选低延迟节点并刷新接口/Cookie/账号状态...'
        ).flush()
        if Config().FAST_IP_OPTIMIZE_ENABLED and not Config().is_cdn_enabled() and not Const.IS_TEST:
            best_ip = FastEndpointSelector.select_fastest(force=True)
            if best_ip:
                st = FastEndpointSelector.get_status()
                rtt_ms = (st.get('pinned_rtt') or 0) * 1000
                QueryLog.add_quick_log(
                    f'[节点优选] 任务 [{self.job_name}] 已锁定最低延迟官方 IP: {best_ip} (温连接 RTT {rtt_ms:.1f}ms)'
                ).flush()
        self.query.refresh_query_api_type(self.session)
        user = self.get_user()
        if user:
            if not user.warm_for_order():
                QueryLog.add_quick_log(
                    f'[战前预热] 警告：账号 [{user.user_name}] 登录态校验未通过，正在尝试重登...'
                ).flush()
                user.handle_login(expire=True)
            else:
                self.check_passengers()

    def _do_precise_clock_sync(self, remaining):
        """阶段二末（T-25s）：多采样精准对时并开启下单账号心跳静音窗口"""
        self._precise_sync_done = True
        user = self.get_user()
        if user:
            quiet_sec = max(0.0, remaining) + float(Config().USER_HEARTBEAT_QUIET_AFTER_SECONDS)
            user.enter_quiet_window(quiet_sec)
        offset, best_rtt = ServerClock.sync_precise(self.session, samples=3, interval=0.12)
        half_rtt = ServerClock.estimated_one_way_seconds()
        QueryLog.add_quick_log(
            f'[精准对时] 任务 [{self.job_name}] 时钟偏移 {offset:+.3f}s，最小 RTT {best_rtt * 1000:.1f}ms，'
            f'首枪提前量 {half_rtt * 1000:.1f}ms'
        ).flush()

    def _do_connection_warmup(self):
        """阶段三（T-3s）：预热查票与下单双连接池，并完成最终登录态确认"""
        self._conn_warmed = True
        self._warm_session_cookies(self.session)
        probe_count = max(1, int(Config().LAUNCH_STAGGER_PROBES))
        if probe_count > 1 and not Const.IS_TEST:
            self._prepare_launch_probe_sessions(probe_count)
        user = self.get_user()
        if user:
            user.enter_quiet_window(float(Config().USER_HEARTBEAT_QUIET_AFTER_SECONDS) + 10.0)
            ok = user.warm_for_order()
            QueryLog.add_quick_log(
                f'[连接预热] 任务 [{self.job_name}] 查票/下单连接池预热完成，登录态={"有效" if ok else "异常"}'
            ).flush()

    def wait_for_start_window(self):
        """
        执行开售前的分阶段等待与预热。
        返回:
            'ready'    -> 可以立即发起查票/开售点火
            'deferred' -> 单线程多任务场景下本任务仍在远期挂机，先让出控制权给其他任务
            'stopped'  -> 任务已停止
        """
        if self._start_timestamp is None or self._launch_fired or Const.IS_TEST:
            self.is_in_standby = False
            return 'ready'

        warmup_sec = float(Config().PRE_START_WARMUP_SECONDS)
        sync_sec = float(Config().PRE_START_SYNC_SECONDS)
        conn_sec = float(Config().PRE_START_CONN_WARMUP_SECONDS)
        non_blocking_standby = (not Config().QUERY_JOB_THREAD_ENABLED) and len(self.query.jobs) > 1

        while self.is_alive and not self._stop_event.is_set():
            remaining = self.seconds_until_start()
            if remaining is None:
                self.is_in_standby = False
                return 'ready'

            # 阶段一：远期静默挂机（零查票请求）
            if remaining > warmup_sec:
                self.is_in_standby = True
                now_mono = time.monotonic()
                if (now_mono - self._last_standby_log_monotonic) >= self.STANDBY_LOG_INTERVAL_SECONDS:
                    self._last_standby_log_monotonic = now_mono
                    QueryLog.add_quick_log(
                        f'[静默挂机] 任务 [{self.job_name}] 距离开售 {self.start_time} '
                        f'还有 {self._format_duration(remaining)}，暂停查票以防风控'
                    ).flush()
                if non_blocking_standby:
                    return 'deferred'
                sleep_chunk = min(30.0, max(0.05, remaining - warmup_sec))
                self._interruptible_sleep(sleep_chunk)
                continue

            self.is_in_standby = False

            # 若用户临时启动脚本时距离开售已不足 1 秒，跳过耗时预热/多采样对时，优先保障准点点火
            if remaining <= 1.0 and not self._conn_warmed:
                self._warmup_done = True
                self._precise_sync_done = True
                self._conn_warmed = True
                user = self.get_user()
                if user:
                    user.enter_quiet_window(float(Config().USER_HEARTBEAT_QUIET_AFTER_SECONDS) + 10.0)
                return 'ready'

            # 阶段二：战前预热（T-180s ~ T-25s）
            if not self._warmup_done:
                self._do_preflight_warmup()
                continue

            if remaining > sync_sec:
                sleep_chunk = min(5.0, max(0.02, remaining - sync_sec))
                self._interruptible_sleep(sleep_chunk)
                continue

            # 阶段二末：多采样精准对时 + 开启心跳静音窗口（T-25s ~ T-3s）
            if not self._precise_sync_done:
                self._do_precise_clock_sync(remaining)
                continue

            if remaining > conn_sec:
                sleep_chunk = min(1.0, max(0.02, remaining - conn_sec))
                self._interruptible_sleep(sleep_chunk)
                continue

            # 阶段三：双连接池预热 + 最终登录确认（T-3s -> 点火点）
            if not self._conn_warmed:
                self._do_connection_warmup()

            return 'ready'

        return 'stopped'

    def _is_response_not_on_sale(self, response):
        """
        判断响应是否为“尚未起售”（12306 在开售前返回空 secretStr 或 buttonTextInfo 含 '起售' / IS_TIME_NOT_BUY）
        """
        if not response or response.status_code != 200:
            return False
        result_json = response.json()
        results = result_json.get('data.result') if isinstance(result_json, dict) else None
        if not isinstance(results, list) or not results:
            return False

        matched_any = False
        has_not_on_sale_flag = False
        for raw in results:
            parts = raw.split('|')
            if len(parts) <= 33:
                continue
            # 检查是否属于用户关注车次（若配置了筛选）
            train_code = parts[self.INDEX_TRAIN_NUMBER].upper()
            if self.except_train_numbers and train_code in {x.upper() for x in self.except_train_numbers}:
                continue
            if self.allow_train_numbers and train_code not in {x.upper() for x in self.allow_train_numbers}:
                continue
            matched_any = True
            order_text = parts[self.INDEX_ORDER_TEXT]
            can_web_buy = parts[self.INDEX_TICKET_NUM]
            secret_str = parts[self.INDEX_SECRET_STR]
            if can_web_buy == 'Y' and order_text == '预订' and secret_str:
                return False
            if '起售' in order_text or can_web_buy == 'IS_TIME_NOT_BUY' or (not secret_str and order_text != '预订'):
                has_not_on_sale_flag = True

        return matched_any and has_not_on_sale_flag

    def _execute_staggered_launch(self, station, date):
        """
        开售瞬间按实测 half_rtt 交错发射多个预热探针，先拿到已开售响应者胜出，
        避免单枪早到撞“未起售”后白等一整个 RTT。
        """
        self.refresh_station(station)
        self.left_date = date
        half_rtt = ServerClock.estimated_one_way_seconds()
        target_launch_ts = self._start_timestamp - half_rtt
        probe_count = max(1, int(Config().LAUNCH_STAGGER_PROBES))
        step_sec = max(0.0, float(Config().LAUNCH_STAGGER_STEP_MS) / 1000.0)

        try:
            if probe_count <= 1 or Const.IS_TEST:
                if not self._wait_until_server_ts(target_launch_ts):
                    return None
                return self.query_by_date(date, session=self.session)

            # 组装预热好的独立探针 Session 列表
            sessions = [self.session] + list(self._probe_sessions[:probe_count - 1])
            while len(sessions) < probe_count:
                sessions.append(self.query.create_query_session())

            result_q = queue.Queue()
            cancel_event = threading.Event()

            def _probe_worker(idx, sess, fire_ts):
                if not self._wait_until_server_ts(fire_ts, cancel_event=cancel_event):
                    result_q.put((idx, None))
                    return
                if cancel_event.is_set() or not self.is_alive:
                    result_q.put((idx, None))
                    return
                resp = self.query_by_date(date, session=sess, log_start=(idx == 0))
                result_q.put((idx, resp))

            threads = []
            for idx in range(probe_count):
                fire_ts = target_launch_ts + idx * step_sec
                t = threading.Thread(target=_probe_worker, args=(idx, sessions[idx], fire_ts), daemon=True)
                t.start()
                threads.append(t)

            last_response = None
            for _ in range(probe_count):
                _, resp = result_q.get()
                if resp is None:
                    continue
                last_response = resp
                # 一旦任意探针返回 200 且不是“未起售”，立即取消尚未发出的后续探针并返回处理
                if resp.status_code == 200 and not self._is_response_not_on_sale(resp):
                    cancel_event.set()
                    return resp

            return last_response
        finally:
            self._launch_fired = True
            self._close_probe_sessions()

    def is_in_cooldown(self, train_no, seat_name):
        key = (self.left_date, train_no, seat_name)
        expire_at = self.cooldown_map.get(key)
        if not expire_at:
            return False
        if time.monotonic() >= expire_at:
            self.cooldown_map.pop(key, None)
            return False
        return True

    def add_cooldown(self, train_no, seat_name, seconds=None):
        duration = seconds if seconds is not None else Config().ORDER_COOLDOWN_SECONDS
        if duration <= 0:
            return
        key = (self.left_date, train_no, seat_name)
        self.cooldown_map[key] = time.monotonic() + duration

    def start(self):
        """
        处理单个任务
        根据日期循环查询, 展示处理时间
        """
        while self.is_alive:
            app_available_check()

            # 开售前分阶段静默挂机与预热
            wait_state = self.wait_for_start_window()
            if wait_state == 'stopped':
                return
            if wait_state == 'deferred':
                return

            # 开售瞬间交错精准点火（针对首选车站与日期）
            if self._start_timestamp is not None and not self._launch_fired and not Const.IS_TEST:
                QueryLog.print_job_start(self.job_name)
                first_station = self.stations[0]
                first_date = self.left_dates[0]
                response = self._execute_staggered_launch(first_station, first_date)
                if response is not None:
                    not_on_sale = self._is_response_not_on_sale(response)
                    self.handle_response(response)
                    elapsed = response.elapsed.total_seconds() if getattr(response, 'elapsed', None) else 0.0
                    QueryLog.add_query_time_log(time=elapsed, is_cdn=self.is_cdn)
                    if not self.is_alive:
                        return
                    if not_on_sale and self.is_in_launch_retry_window():
                        self._interruptible_sleep(self.LAUNCH_NOT_ON_SALE_RETRY_SLEEP)
                    else:
                        self.safe_stay()
                    if is_main_thread():
                        QueryLog.flush(sep='\t\t', publish=False)
                if not Config().QUERY_JOB_THREAD_ENABLED:
                    break
                continue

            QueryLog.print_job_start(self.job_name)
            for station in self.stations:
                self.refresh_station(station)
                for date in self.left_dates:
                    self.left_date = date
                    response = self.query_by_date(date)
                    not_on_sale = self._is_response_not_on_sale(response) if self.is_in_launch_retry_window() else False
                    self.handle_response(response)
                    elapsed = response.elapsed.total_seconds() if getattr(response, 'elapsed', None) else 0.0
                    QueryLog.add_query_time_log(time=elapsed, is_cdn=self.is_cdn)
                    if not self.is_alive:
                        return
                    if not_on_sale and self.is_in_launch_retry_window():
                        # 极短点火窗口内返回未起售：零退避极速重试
                        self._interruptible_sleep(self.LAUNCH_NOT_ON_SALE_RETRY_SLEEP)
                    else:
                        self.safe_stay()
                    if is_main_thread():
                        QueryLog.flush(sep='\t\t', publish=False)
            if not Config().QUERY_JOB_THREAD_ENABLED:
                QueryLog.add_quick_log('').flush(publish=False)
                break
            else:
                QueryLog.add_log('\n').flush(sep='\t\t', publish=False)
            if Const.IS_TEST:
                return

    def judge_date_legal(self, date):
        today = ServerClock.now().date()
        date_query = datetime.datetime.strptime(str(date), "%Y-%m-%d").date()
        diff = (date_query - today).days
        if diff < 0:
            msg = '乘车日期错误，比当前日期还早！！'
            QueryLog.add_quick_log(msg).flush(publish=False)
            raise RuntimeError(msg)
        elif diff > self.max_buy_time:
            msg = f'乘车日期错误，超出允许范围（{self.max_buy_time} 天）！！'
            QueryLog.add_quick_log(msg).flush(publish=False)
            raise RuntimeError(msg)
        return date_query.strftime("%Y-%m-%d")

    def query_by_date(self, date, session=None, log_start=True):
        """
        通过日期进行查询
        """
        sess = session or self.session
        date = self.judge_date_legal(date)
        from py12306.helpers.cdn import Cdn
        if log_start:
            QueryLog.add_log(
                ('\n' if not is_main_thread() else '') +
                QueryLog.MESSAGE_QUERY_START_BY_DATE.format(date, self.left_station, self.arrive_station)
            )
        url = LEFT_TICKETS.get('url').format(
            left_date=date,
            left_station=self.left_station_code,
            arrive_station=self.arrive_station_code,
            type=self.query.api_type
        )
        headers = {'Referer': API_QUERY_INIT_PAGE}
        if Config.is_cdn_enabled() and Cdn().is_ready:
            self.is_cdn = True
            return sess.cdn_request(url, headers=headers, timeout=self.query_time_out, allow_redirects=False)
        self.is_cdn = False
        return sess.get(url, headers=headers, timeout=self.query_time_out, allow_redirects=False)

    def sort_results(self, response):
        all_tickets_info = []
        results = self.get_results(response)
        if not results:
            return False
        for result in results:
            self.ticket_info = ticket_info = result.split('|')
            if len(ticket_info) <= 33:
                continue
            if not self.is_trains_number_valid():  # 车次与时间段是否有效
                continue
            all_tickets_info.append(ticket_info)

        if self.allow_train_numbers:
            priority_map = {code.upper(): idx for idx, code in enumerate(self.allow_train_numbers)}
            fallback_idx = len(priority_map)
            all_tickets_info.sort(
                key=lambda x: priority_map.get(x[self.INDEX_TRAIN_NUMBER].upper(), fallback_idx)
            )
        return all_tickets_info

    def handle_response(self, response):
        """
        错误判断 -> 余票判断 -> 小黑屋判断 -> 座位判断 -> 乘车人判断 -> 提交订单
        """
        all_tickets_info = self.sort_results(response)
        if not all_tickets_info:
            return False

        allow_seats = self.allow_seats if self.allow_seats else list(Config.SEAT_TYPES.keys())

        # 支持两种优先级：'train' (车次优先) 与 'seat' (席别优先)
        if self.priority_mode == 'seat':
            for seat in allow_seats:
                for ticket_info in all_tickets_info:
                    self.ticket_info = ticket_info
                    if not self.is_has_ticket(ticket_info):
                        continue
                    self.handle_seats([seat], ticket_info)
                    if not self.is_alive:
                        return
        else:
            for ticket_info in all_tickets_info:
                self.ticket_info = ticket_info
                QueryLog.add_log(QueryLog.MESSAGE_QUERY_LOG_OF_EVERY_TRAIN.format(self.get_info_of_train_number()))
                if not self.is_has_ticket(ticket_info):
                    continue
                self.handle_seats(allow_seats, ticket_info)
                if not self.is_alive:
                    return

    def handle_seats(self, allow_seats, ticket_info):
        train_no = self.get_info_of_train_no()
        for seat in allow_seats:  # 检查座位是否有票
            self.set_seat(seat)
            if self.current_seat is None or self.current_seat >= len(ticket_info):
                continue
            if self.is_in_cooldown(train_no, seat):
                continue

            ticket_of_seat = ticket_info[self.current_seat]
            if not self.is_has_ticket_by_seat(ticket_of_seat):  # 座位是否有效
                continue

            # 每次评估重置下单人数，避免被前一次 allow_less_member 污染
            self.member_num_take = self.member_num
            QueryLog.print_ticket_seat_available(
                left_date=self.get_info_of_left_date(),
                train_number=self.get_info_of_train_number(),
                seat_type=seat,
                rest_num=ticket_of_seat
            )
            if not self.is_member_number_valid(ticket_of_seat):  # 乘车人数是否有效
                if self.allow_less_member and ticket_of_seat.isdigit():
                    self.member_num_take = int(ticket_of_seat)
                    QueryLog.print_ticket_num_less_than_specified(ticket_of_seat, self)
                else:
                    QueryLog.add_quick_log(
                        QueryLog.MESSAGE_GIVE_UP_CHANCE_CAUSE_TICKET_NUM_LESS_THAN_SPECIFIED
                    ).flush()
                    continue

            if Const.IS_TEST:
                return

            # 检查完成 开始提交订单
            QueryLog.print_ticket_available(
                left_date=self.get_info_of_left_date(),
                train_number=self.get_info_of_train_number(),
                rest_num=ticket_of_seat
            )
            if User.is_empty():
                QueryLog.add_quick_log(QueryLog.MESSAGE_USER_IS_EMPTY_WHEN_DO_ORDER.format(self.retry_time)).flush()
                return stay_second(self.retry_time)

            order_result = False
            failure_reason = None
            user = self.get_user()
            if not user:
                QueryLog.add_quick_log(QueryLog.MESSAGE_ORDER_USER_IS_EMPTY.format(self.retry_time)).flush()
                return stay_second(self.retry_time)

            lock_id = Cluster.KEY_LOCK_DO_ORDER + '_' + user.key
            if Config().is_cluster_enabled():
                if self.cluster.get_lock(lock_id, Cluster.lock_do_order_time,
                                         {'node': self.cluster.node_name}):  # 获得下单锁
                    order_result, failure_reason = self.do_order(user)
                    if not order_result:  # 下单失败，解锁
                        self.cluster.release_lock(lock_id)
                else:
                    QueryLog.add_quick_log(
                        QueryLog.MESSAGE_SKIP_ORDER.format(
                            self.cluster.get_lock_info(lock_id).get('node'),
                            user.user_name
                        )
                    ).flush()
                    stay_second(self.retry_time)
            else:
                order_result, failure_reason = self.do_order(user)

            # 任务已成功 通知集群/本地停止任务
            if order_result:
                Event().job_destroy({'name': self.job_name})
                return
            elif failure_reason in ('sold_out', 'slide'):
                # 仅对明确无票/队列满/滑块拦截拉黑，避免把“系统忙/网络超时”误关 30 秒小黑屋
                self.add_cooldown(train_no, seat)

    def do_order(self, user):
        if not self.check_passengers():
            return False, 'transient'
        order = Order(user=user, query=self)
        ok = order.order()
        return ok, getattr(order, 'failure_reason', None)

    def get_results(self, response):
        """
        解析查询返回结果，并对异常/限流状态做指数退避
        """
        result_json = response.json()
        result = result_json.get('data.result') if isinstance(result_json, dict) else None
        if response.status_code != 200 or not isinstance(result, list):
            QueryLog.print_query_error(response.reason, response.status_code)
            self.error_streak += 1
            base_min = max(0.5, float(self.interval.get('min', 0.5)))
            backoff = min(self.interval_additional_max, base_min * (2 ** min(self.error_streak - 1, 4)))
            self.interval_additional = round(backoff + random.uniform(0, 0.5), 2)
            # 若被 302 跳转（常见于查票 Cookie 失效），自动预热一次 init 页
            if response.status_code in (301, 302, 403):
                self._warm_session_cookies()
            return False

        self.error_streak = 0
        self.interval_additional = 0.0
        return result if result else False

    def is_has_ticket(self, ticket_info):
        return self.get_info_of_ticket_num() == 'Y' and self.get_info_of_order_text() == '预订'

    def is_has_ticket_by_seat(self, seat):
        return seat != '' and seat != '无' and seat != '*'

    def is_trains_number_valid(self):
        train_left_time = self.get_info_of_train_left_time()
        time_parts = train_left_time.split(':')
        if len(time_parts) == 2:
            left_time = timedelta(hours=int(time_parts[0]), minutes=int(time_parts[1]))
            if left_time < self.from_time or left_time > self.to_time:
                return False

        train_code = self.get_info_of_train_number().upper()
        if self.except_train_numbers:
            return train_code not in {x.upper() for x in self.except_train_numbers}
        if self.allow_train_numbers:
            return train_code in {x.upper() for x in self.allow_train_numbers}
        return True

    def is_member_number_valid(self, seat):
        if seat == '有':
            return True
        if str(seat).isdigit():
            return self.member_num <= int(seat)
        return False

    def destroy(self):
        """
        退出任务
        """
        from py12306.query.query import Query
        self.is_alive = False
        self.is_in_standby = False
        self._stop_event.set()
        self._close_probe_sessions()
        QueryLog.add_quick_log(QueryLog.MESSAGE_QUERY_JOB_BEING_DESTROY.format(self.job_name)).flush()
        if self in Query().jobs:
            Query().jobs.remove(self)

    def safe_stay(self):
        active_interval = self.burst_interval if self.is_in_burst_window() else self.interval
        origin_interval = get_interval_num(active_interval)
        interval = round(origin_interval + self.interval_additional, 2)
        QueryLog.add_stay_log(
            '%s + %s' % (origin_interval, self.interval_additional) if self.interval_additional else origin_interval
        )
        self._interruptible_sleep(interval)

    def set_passengers(self, passengers):
        UserLog.print_user_passenger_init_success(passengers)
        self.passengers = passengers

    def set_seat(self, seat):
        self.current_seat_name = seat
        self.current_seat = SeatType.dicts.get(seat)
        self.current_order_seat = OrderSeatType.dicts.get(seat)

    def get_user(self):
        return User.get_user(self.account_key)

    def check_passengers(self):
        if not self.passengers:
            QueryLog.add_quick_log(QueryLog.MESSAGE_CHECK_PASSENGERS.format(self.job_name)).flush()
            passengers = User.get_passenger_for_members(self.members, self.account_key)
            if passengers:
                self.set_passengers(passengers)
            else:  # 退出当前查询任务
                self.destroy()
                return False
        return True

    def refresh_station(self, station):
        self.left_station = station.get('left')
        self.arrive_station = station.get('arrive')
        self.left_station_code = Station.get_station_key_by_name(self.left_station)
        self.arrive_station_code = Station.get_station_key_by_name(self.arrive_station)

    # 提供一些便利方法
    def get_info_of_left_date(self):
        return self.ticket_info[self.INDEX_LEFT_DATE]

    def get_info_of_ticket_num(self):
        return self.ticket_info[self.INDEX_TICKET_NUM]

    def get_info_of_train_number(self):
        return self.ticket_info[self.INDEX_TRAIN_NUMBER]

    def get_info_of_train_no(self):
        return self.ticket_info[self.INDEX_TRAIN_NO]

    def get_info_of_left_station(self):
        return Station.get_station_name_by_key(self.ticket_info[self.INDEX_LEFT_STATION])

    def get_info_of_arrive_station(self):
        return Station.get_station_name_by_key(self.ticket_info[self.INDEX_ARRIVE_STATION])

    def get_info_of_order_text(self):
        return self.ticket_info[self.INDEX_ORDER_TEXT]

    def get_info_of_secret_str(self):
        return self.ticket_info[self.INDEX_SECRET_STR]

    def get_info_of_train_left_time(self):
        return self.ticket_info[self.INDEX_LEFT_TIME]

    def get_info_of_train_arrive_time(self):
        return self.ticket_info[self.INDEX_ARRIVE_TIME]
