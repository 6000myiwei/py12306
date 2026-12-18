import datetime
import random
import time
from datetime import timedelta

from py12306.app import app_available_check
from py12306.cluster.cluster import Cluster
from py12306.config import Config
from py12306.helpers.api import API_QUERY_INIT_PAGE, LEFT_TICKETS
from py12306.helpers.clock import ServerClock
from py12306.helpers.event import Event
from py12306.helpers.func import *
from py12306.helpers.station import Station
from py12306.helpers.type import OrderSeatType, SeatType
from py12306.log.query_log import QueryLog
from py12306.log.user_log import UserLog
from py12306.order.order import Order
from py12306.user.user import User


class Job:
    """
    查询任务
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

    def __init__(self, info, query):
        self.id = 0
        self.is_alive = True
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
        self._pre_start_synced = False
        self.members = []
        self.member_num = 0
        self.member_num_take = 0  # 最终提交的人数
        self.passengers = []
        self.allow_less_member = False
        self.retry_time = 3

        self.interval = {}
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

    def _warm_session_cookies(self):
        try:
            self.session.get(API_QUERY_INIT_PAGE, timeout=self.query_time_out)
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

    def run(self):
        self.start()

    def check_current_time(self):
        """判断是否进入起售窗口（基于校准后的 12306 服务器时间）"""
        if not self._parsed_start_time:
            return True
        now = ServerClock.now()
        remaining = (self._parsed_start_time - now).total_seconds()
        # 开售前 60 秒主动再校准一次服务器时间，确保毫秒级精度
        if 20 < remaining <= 60 and not self._pre_start_synced:
            self._pre_start_synced = True
            ServerClock.sync(self.session, force=True)
            now = ServerClock.now()
            remaining = (self._parsed_start_time - now).total_seconds()
        return remaining <= 20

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
            QueryLog.print_job_start(self.job_name)
            for station in self.stations:
                self.refresh_station(station)
                for date in self.left_dates:
                    self.left_date = date
                    response = self.query_by_date(date)
                    self.handle_response(response)
                    elapsed = response.elapsed.total_seconds() if getattr(response, 'elapsed', None) else 0.0
                    QueryLog.add_query_time_log(time=elapsed, is_cdn=self.is_cdn)
                    if not self.is_alive:
                        return
                    if self.check_current_time():
                        self.safe_stay()
                    else:
                        interval = round(random.uniform(0, 5), 2)
                        stay_second(3 + interval)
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

    def query_by_date(self, date):
        """
        通过日期进行查询
        """
        date = self.judge_date_legal(date)
        from py12306.helpers.cdn import Cdn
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
            return self.session.cdn_request(url, headers=headers, timeout=self.query_time_out, allow_redirects=False)
        self.is_cdn = False
        return self.session.get(url, headers=headers, timeout=self.query_time_out, allow_redirects=False)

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
            user = self.get_user()
            if not user:
                QueryLog.add_quick_log(QueryLog.MESSAGE_ORDER_USER_IS_EMPTY.format(self.retry_time)).flush()
                return stay_second(self.retry_time)

            lock_id = Cluster.KEY_LOCK_DO_ORDER + '_' + user.key
            if Config().is_cluster_enabled():
                if self.cluster.get_lock(lock_id, Cluster.lock_do_order_time,
                                         {'node': self.cluster.node_name}):  # 获得下单锁
                    order_result = self.do_order(user)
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
                order_result = self.do_order(user)

            # 任务已成功 通知集群/本地停止任务
            if order_result:
                Event().job_destroy({'name': self.job_name})
                return
            else:
                # 短期拉黑失败的 (车次, 席别)，避免反复死磕假余票
                self.add_cooldown(train_no, seat)

    def do_order(self, user):
        if not self.check_passengers():
            return False
        order = Order(user=user, query=self)
        return order.order()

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
        QueryLog.add_quick_log(QueryLog.MESSAGE_QUERY_JOB_BEING_DESTROY.format(self.job_name)).flush()
        if self in Query().jobs:
            Query().jobs.remove(self)

    def safe_stay(self):
        origin_interval = get_interval_num(self.interval)
        interval = round(origin_interval + self.interval_additional, 2)
        QueryLog.add_stay_log(
            '%s + %s' % (origin_interval, self.interval_additional) if self.interval_additional else origin_interval
        )
        stay_second(interval)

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
