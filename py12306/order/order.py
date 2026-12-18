import datetime
import random
import threading
import time
import urllib.parse

from py12306.config import Config
from py12306.helpers.api import *
from py12306.helpers.func import *
from py12306.helpers.notification import Notification
from py12306.helpers.type import SeatType, UserType
from py12306.log.common_log import CommonLog
from py12306.log.order_log import OrderLog

_WEEKDAYS_EN = ('Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun')
_MONTHS_EN = ('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec')


def _format_js_train_date(date_str):
    """格式化为 12306 getQueueCount 所需的英文 GMT+0800 日期字符串，不受系统 Locale 影响"""
    dt = datetime.datetime.strptime(date_str, '%Y-%m-%d')
    wd = _WEEKDAYS_EN[dt.weekday()]
    mon = _MONTHS_EN[dt.month - 1]
    return f'{wd} {mon} {dt.day:02d} {dt.year} 00:00:00 GMT+0800 (China Standard Time)'


class Order:
    """
    处理下单
    """
    max_queue_wait = 60 * 5  # 最大排队时长（秒）
    retry_time = 3
    wait_queue_interval = 1.5
    fast_queue_poll_interval = 0.4
    _SOLD_OUT_KEYWORDS = (
        '余票不足', '无票', '已售完', '售罄', '没有足够的票', '排队人数现已超过余票数',
        '票额不足', '暂无余票', '当前剩余票数不足',
    )

    def __init__(self, query, user):
        self.session = user.session
        from py12306.query.job import Job
        from py12306.user.job import UserJob
        assert isinstance(query, Job)
        assert isinstance(user, UserJob)
        self.query_ins = query
        self.user_ins = user
        self.is_slide = False
        self.is_need_auth_code = False
        self.failure_reason = None  # 'sold_out' | 'slide' | 'transient' | None
        self.passenger_ticket_str = ''
        self.old_passenger_str = ''
        self.current_queue_wait = 0
        self.queue_num = 0
        self.order_id = 0

        self.make_passenger_ticket_str()

    @classmethod
    def _classify_error_message(cls, message):
        text = str(message or '')
        for kw in cls._SOLD_OUT_KEYWORDS:
            if kw in text:
                return 'sold_out'
        return 'transient'

    def order(self):
        """
        开始下单
        """
        if Config().IS_DEBUG:
            self.order_id = 'test'
            self.order_did_success()
            return random.randint(0, 10) > 7
        return self.normal_order()

    def normal_order(self):
        self.failure_reason = None
        # 下单期间静音后台心跳，防止与下单线程并发操作 user.session
        if hasattr(self.user_ins, 'enter_quiet_window'):
            self.user_ins.enter_quiet_window(30)

        skip_check = (
            bool(Config().ORDER_SKIP_CHECK_USER_IF_RECENT)
            and hasattr(self.user_ins, 'is_session_recently_verified')
            and self.user_ins.is_session_recently_verified(max_age=15.0)
        )
        if not skip_check:
            if not self.user_ins.check_user_session():
                self.failure_reason = 'transient'
                OrderLog.add_quick_log('下单前检测到登录态已失效，准备重新登录...').flush()
                self.user_ins.handle_login(expire=True)
                return False

        if not self.submit_order_request():
            return False

        init_res, self.is_slide, _ = self.user_ins.request_init_dc_page()
        if not init_res:
            self.failure_reason = 'transient'
            return False

        if self.is_slide:
            self.failure_reason = 'slide'
            OrderLog.add_quick_log('当前订单需要人工人机验证，请直接前往 12306 官方网页/App 完成操作或使用官方候补购票').flush()
            return False

        if not self.check_order_info():
            return False
        if not Config().ORDER_SKIP_QUEUE_COUNT:
            if not self.get_queue_count():
                return False
        if not self.confirm_single_for_queue():
            return False

        order_id = self.query_order_wait_time()
        if order_id:
            self.confirm_order_result(order_id)
            self.order_id = order_id
            self.order_did_success()
            return True
        return False

    def confirm_order_result(self, order_id):
        """调用 resultOrderForDcQueue 通知 12306 确认单程出票结果"""
        data = {
            'orderSequence_no': order_id,
            '_json_att': '',
            'REPEAT_SUBMIT_TOKEN': self.user_ins.global_repeat_submit_token,
        }
        try:
            self.session.post(
                API_RESULT_ORDER_FOR_DC_QUEUE,
                data,
                headers={'Referer': API_INITDC_URL}
            )
        except Exception:
            pass

    def order_did_success(self):
        OrderLog.print_ticket_did_ordered(self.order_id)
        OrderLog.notification(
            OrderLog.MESSAGE_ORDER_SUCCESS_NOTIFICATION_TITLE,
            OrderLog.MESSAGE_ORDER_SUCCESS_NOTIFICATION_CONTENT.format(self.user_ins.user_name)
        )
        if Const.IS_TEST:
            self.send_notification()
        else:
            threading.Thread(target=self.send_notification, daemon=True).start()
        return True

    def send_notification(self):
        info_message = OrderLog.get_order_success_notification_info(self.query_ins)
        normal_message = OrderLog.MESSAGE_ORDER_SUCCESS_NOTIFICATION_OF_EMAIL_CONTENT.format(
            self.order_id, self.user_ins.user_name
        )
        if Config().EMAIL_ENABLED:  # 邮件通知
            Notification.send_email(
                Config().EMAIL_RECEIVER,
                OrderLog.MESSAGE_ORDER_SUCCESS_NOTIFICATION_TITLE,
                normal_message + info_message
            )
        if Config().DINGTALK_ENABLED:  # 钉钉通知
            Notification.dingtalk_webhook(normal_message + info_message)
        if Config().TELEGRAM_ENABLED:  # Telegram推送
            Notification.send_to_telegram(normal_message + info_message)
        if Config().SERVERCHAN_ENABLED:  # ServerChan通知
            Notification.server_chan(
                Config().SERVERCHAN_KEY,
                OrderLog.MESSAGE_ORDER_SUCCESS_NOTIFICATION_TITLE,
                normal_message + info_message
            )
        if Config().PUSHBEAR_ENABLED:  # PushBear通知
            Notification.push_bear(
                Config().PUSHBEAR_KEY,
                OrderLog.MESSAGE_ORDER_SUCCESS_NOTIFICATION_TITLE,
                normal_message + info_message
            )
        if Config().BARK_ENABLED:
            Notification.push_bark(normal_message + info_message)

        if Config().NOTIFICATION_BY_VOICE_CODE:  # 语音通知
            if Config().NOTIFICATION_VOICE_CODE_TYPE == 'dingxin':
                voice_info = {
                    'left_station': self.query_ins.left_station,
                    'arrive_station': self.query_ins.arrive_station,
                    'set_type': self.query_ins.current_seat_name,
                    'orderno': self.order_id
                }
            else:
                voice_info = OrderLog.MESSAGE_ORDER_SUCCESS_NOTIFICATION_OF_VOICE_CODE_CONTENT.format(
                    self.query_ins.left_station, self.query_ins.arrive_station
                )
            OrderLog.add_quick_log(OrderLog.MESSAGE_ORDER_SUCCESS_NOTIFICATION_OF_VOICE_CODE_START_SEND).flush()
            Notification.voice_code(Config().NOTIFICATION_VOICE_CODE_PHONE, self.user_ins.get_name(), voice_info)

        OrderLog.add_quick_log(OrderLog.MESSAGE_JOB_CLOSED).flush()
        return True

    def submit_order_request(self):
        data = {
            'secretStr': urllib.parse.unquote(self.query_ins.get_info_of_secret_str()),
            'train_date': self.query_ins.left_date,
            'back_train_date': self.query_ins.left_date,
            'tour_flag': 'dc',
            'purpose_codes': 'ADULT',
            'query_from_station_name': self.query_ins.left_station,
            'query_to_station_name': self.query_ins.arrive_station,
            'undefined': '',
        }
        response = self.session.post(
            API_SUBMIT_ORDER_REQUEST,
            data,
            headers={'Referer': API_QUERY_INIT_PAGE}
        )
        result = response.json()
        # 12306 submitOrderRequest 成功时 status=True（data 可能为 '0' / 'N' / '' / '1' / '2xx'）
        if result.get('status'):
            OrderLog.add_quick_log(OrderLog.MESSAGE_SUBMIT_ORDER_REQUEST_SUCCESS).flush()
            return True
        else:
            messages = result.get('messages', CommonLog.MESSAGE_RESPONSE_EMPTY_ERROR)
            self.failure_reason = self._classify_error_message(messages)
            OrderLog.add_quick_log(
                OrderLog.MESSAGE_SUBMIT_ORDER_REQUEST_FAIL.format(messages)
            ).flush()
        return False

    def check_order_info(self):
        data = {
            'cancel_flag': '2',
            'bed_level_order_num': '000000000000000000000000000000',
            'passengerTicketStr': self.passenger_ticket_str,
            'oldPassengerStr': self.old_passenger_str,
            'tour_flag': 'dc',
            'randCode': '',
            'whatsSelect': '1',
            'sessionId': '',
            'sig': '',
            'scene': 'nc_login',
            '_json_att': '',
            'REPEAT_SUBMIT_TOKEN': self.user_ins.global_repeat_submit_token
        }
        response = self.session.post(
            API_CHECK_ORDER_INFO,
            data,
            headers={'Referer': API_INITDC_URL}
        )
        result = response.json()
        if result.get('data.submitStatus'):  # 成功
            OrderLog.add_quick_log(OrderLog.MESSAGE_CHECK_ORDER_INFO_SUCCESS).flush()
            if result.get('data.ifShowPassCode') != 'N':
                self.is_need_auth_code = True
            return True
        else:
            if not result.get('data.isNoActive'):
                error = result.get('data.errMsg', CommonLog.MESSAGE_RESPONSE_EMPTY_ERROR)
            else:
                err_msg = result.get('data.errMsg') or CommonLog.MESSAGE_RESPONSE_EMPTY_ERROR
                if result.get('data.checkSeatNum'):
                    error = '无法提交您的订单! ' + str(err_msg)
                else:
                    error = '出票失败! ' + str(err_msg)
            self.failure_reason = self._classify_error_message(error)
            OrderLog.add_quick_log(OrderLog.MESSAGE_CHECK_ORDER_INFO_FAIL.format(error)).flush()
        return False

    def get_queue_count(self):
        """
        获取队列人数与实时余票
        """
        form = self.user_ins.ticket_info_for_passenger_form
        req_dto = form['queryLeftTicketRequestDTO']
        data = {
            'train_date': _format_js_train_date(self.query_ins.left_date),
            'train_no': req_dto['train_no'],
            'stationTrainCode': req_dto['station_train_code'],
            'seatType': self.query_ins.current_order_seat,
            'fromStationTelecode': req_dto['from_station'],
            'toStationTelecode': req_dto['to_station'],
            'leftTicket': form['leftTicketStr'],
            'purpose_codes': form['purpose_codes'],
            'train_location': form['train_location'],
            '_json_att': '',
            'REPEAT_SUBMIT_TOKEN': self.user_ins.global_repeat_submit_token,
        }
        response = self.session.post(
            API_GET_QUEUE_COUNT,
            data,
            headers={'Referer': API_INITDC_URL}
        )
        result = response.json()
        if result.get('status', False):
            raw_ticket = str(result.get('data.ticket') or '').strip()
            ticket_number = raw_ticket if raw_ticket else '未知(接口未返回具体张数)'
            # 仅当接口明确返回余票数值（非空且非“充足/有”）时才判定是否无座；
            # 现版 12306 正常有票时 data.ticket 常返回空字符串 ''，此时以 status=True 且 op_2='false' 为准继续出票
            if raw_ticket:
                ticket = raw_ticket.split(',')
                ticket_number = ticket[0]
                if ticket_number not in ('充足', '有'):
                    seat_count = int(ticket_number) if ticket_number.isdigit() else 0
                    if seat_count <= 0:
                        if self.query_ins.current_seat == SeatType.NO_SEAT and len(ticket) > 1:
                            ticket_number = ticket[1]
                            seat_count = int(ticket_number) if ticket_number.isdigit() else 0
                        if seat_count <= 0:
                            self.failure_reason = 'sold_out'
                            OrderLog.add_quick_log(OrderLog.MESSAGE_GET_QUEUE_INFO_NO_SEAT).flush()
                            return False

            if str(result.get('data.op_2')).lower() == 'true':
                self.failure_reason = 'sold_out'
                OrderLog.add_quick_log(OrderLog.MESSAGE_GET_QUEUE_LESS_TICKET).flush()
                return False

            current_position = int(result.get('data.countT', 0) or 0)
            OrderLog.add_quick_log(
                OrderLog.MESSAGE_GET_QUEUE_INFO_SUCCESS.format(current_position, ticket_number)
            ).flush()
            return True
        else:
            err = result.get('messages', result.get('validateMessages', CommonLog.MESSAGE_RESPONSE_EMPTY_ERROR))
            self.failure_reason = self._classify_error_message(err)
            OrderLog.add_quick_log(
                OrderLog.MESSAGE_GET_QUEUE_COUNT_FAIL.format(err)
            ).flush()
        return False

    def confirm_single_for_queue(self):
        """
        确认排队出票
        """
        form = self.user_ins.ticket_info_for_passenger_form
        data = {
            'passengerTicketStr': self.passenger_ticket_str,
            'oldPassengerStr': self.old_passenger_str,
            'tour_flag': form.get('tour_flag', 'dc'),
            'randCode': '',
            'purpose_codes': form['purpose_codes'],
            'key_check_isChange': form['key_check_isChange'],
            'leftTicketStr': form['leftTicketStr'],
            'train_location': form['train_location'],
            'choose_seats': getattr(self.query_ins, 'choose_seats', '') or '',
            'seatDetailType': '000',
            'is_jy': 'N',
            'is_cj': 'Y',
            'encryptedData': '',
            'whatsSelect': '1',
            'roomType': '00',
            'dwAll': 'N',
            '_json_att': '',
            'REPEAT_SUBMIT_TOKEN': self.user_ins.global_repeat_submit_token,
        }

        response = self.session.post(
            API_CONFIRM_SINGLE_FOR_QUEUE,
            data,
            headers={'Referer': API_INITDC_URL}
        )
        result = response.json()

        if 'data' in result:
            if result.get('data.submitStatus'):
                OrderLog.add_quick_log(OrderLog.MESSAGE_CONFIRM_SINGLE_FOR_QUEUE_SUCCESS).flush()
                return True
            else:
                err_msg = result.get('data.errMsg', CommonLog.MESSAGE_RESPONSE_EMPTY_ERROR)
                self.failure_reason = self._classify_error_message(err_msg)
                OrderLog.add_quick_log(
                    OrderLog.MESSAGE_CONFIRM_SINGLE_FOR_QUEUE_ERROR.format(err_msg)
                ).flush()
        else:
            messages = result.get('messages', CommonLog.MESSAGE_RESPONSE_EMPTY_ERROR)
            self.failure_reason = self._classify_error_message(messages)
            OrderLog.add_quick_log(
                OrderLog.MESSAGE_CONFIRM_SINGLE_FOR_QUEUE_FAIL.format(messages)
            ).flush()
        return False

    def query_order_wait_time(self):
        """
        排队查询（按官方节奏动态调节轮询间隔，尽快确认成功或释放重试机会）
        """
        self.current_queue_wait = self.max_queue_wait
        self.queue_num = 0
        while self.current_queue_wait > 0:
            self.queue_num += 1
            data = {
                'random': str(int(time.time() * 1000)),
                'tourFlag': 'dc',
                '_json_att': '',
                'REPEAT_SUBMIT_TOKEN': self.user_ins.global_repeat_submit_token,
            }

            response = self.session.get(
                API_QUERY_ORDER_WAIT_TIME.format(urllib.parse.urlencode(data)),
                headers={'Referer': API_INITDC_URL}
            )
            result = response.json()
            poll_interval = self.fast_queue_poll_interval if self.queue_num <= 5 else self.wait_queue_interval

            if result.get('status') and 'data' in result:
                result_data = result['data']
                order_id = result_data.get('orderId')
                if order_id:  # 成功
                    return order_id
                elif 'waitTime' in result_data:
                    wait_time = int(result_data.get('waitTime'))
                    if wait_time == -1:
                        return order_id
                    elif wait_time == -100:
                        poll_interval = self.fast_queue_poll_interval
                    elif wait_time >= 0:
                        OrderLog.add_quick_log(
                            OrderLog.MESSAGE_QUERY_ORDER_WAIT_TIME_WAITING.format(
                                result_data.get('waitCount', 0), wait_time
                            )
                        ).flush()
                        if wait_time <= 1:
                            poll_interval = self.fast_queue_poll_interval
                        elif wait_time <= 3:
                            poll_interval = 0.8
                        else:
                            poll_interval = min(2.0, max(0.8, wait_time / 2.0))
                    else:
                        fail_msg = result_data.get('msg', wait_time)
                        self.failure_reason = self._classify_error_message(fail_msg)
                        OrderLog.add_quick_log(
                            OrderLog.MESSAGE_QUERY_ORDER_WAIT_TIME_FAIL.format(fail_msg)
                        ).flush()
                        return False
                elif result_data.get('msg'):
                    fail_msg = result_data.get('msg', CommonLog.MESSAGE_RESPONSE_EMPTY_ERROR)
                    self.failure_reason = self._classify_error_message(fail_msg)
                    OrderLog.add_quick_log(
                        OrderLog.MESSAGE_QUERY_ORDER_WAIT_TIME_FAIL.format(fail_msg)
                    ).flush()
                    # 0 延迟快速失败，立即释放以尝试备选车次/席别
                    return False
            elif result.get('messages') or result.get('validateMessages'):
                fail_msg = result.get('messages', result.get('validateMessages'))
                self.failure_reason = self._classify_error_message(fail_msg)
                OrderLog.add_quick_log(
                    OrderLog.MESSAGE_QUERY_ORDER_WAIT_TIME_FAIL.format(fail_msg)
                ).flush()
                return False

            OrderLog.add_quick_log(OrderLog.MESSAGE_QUERY_ORDER_WAIT_TIME_INFO.format(self.queue_num)).flush()
            self.current_queue_wait -= poll_interval
            stay_second(poll_interval)

        return False

    def make_passenger_ticket_str(self):
        """
        生成提交车次的乘客参数字符串
        passengerTicketStr: seatType,0,ticket_type,name,id_type,id_no,mobile,N,allEncStr
        oldPassengerStr:    name,id_type,id_no,passenger_type_
        """
        passenger_tickets = []
        old_passengers = []
        available_passengers = self.query_ins.passengers
        if len(available_passengers) > self.query_ins.member_num_take:
            available_passengers = available_passengers[0:self.query_ins.member_num_take]
            OrderLog.print_passenger_did_deleted(available_passengers)

        for passenger in available_passengers:
            tmp_str = '{seat_type},0,{passenger_type},{passenger_name},{passenger_id_card_type},{passenger_id_card},{passenger_mobile},N,{enc_str}_'.format(
                seat_type=self.query_ins.current_order_seat,
                passenger_type=passenger['type'],
                passenger_name=passenger['name'],
                passenger_id_card_type=passenger['id_card_type'],
                passenger_id_card=passenger['id_card'],
                passenger_mobile=passenger.get('mobile') or '',
                enc_str=passenger.get('enc_str') or '',
            )
            passenger_tickets.append(tmp_str)

            if int(passenger['type']) != UserType.CHILD:
                tmp_old_str = '{passenger_name},{passenger_id_card_type},{passenger_id_card},{passenger_type}_'.format(
                    passenger_name=passenger['name'],
                    passenger_id_card_type=passenger['id_card_type'],
                    passenger_id_card=passenger['id_card'],
                    passenger_type=passenger['type'],
                )
                old_passengers.append(tmp_old_str)

        self.passenger_ticket_str = ''.join(passenger_tickets).rstrip('_')
        self.old_passenger_str = ''.join(old_passengers)
