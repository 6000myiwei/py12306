import base64
import json
import os
import pickle
import re
import threading
import time
from os import path

from py12306.app import *
from py12306.cluster.cluster import Cluster
from py12306.helpers.api import *
from py12306.helpers.auth_code import AuthCode
from py12306.helpers.clock import ServerClock
from py12306.helpers.event import Event
from py12306.helpers.func import *
from py12306.helpers.notification import Notification
from py12306.helpers.qrcode import print_qrcode
from py12306.helpers.request import Request
from py12306.helpers.type import UserType
from py12306.log.common_log import CommonLog
from py12306.log.order_log import OrderLog
from py12306.log.user_log import UserLog


class UserJob:
    is_alive = True
    check_interval = 5
    key = None
    user_name = ''
    password = ''
    type = 'qr'
    user = None
    last_heartbeat = None
    is_ready = False
    user_loaded = False  # 用户是否已加载成功
    retry_time = 3
    retry_count = 0
    login_num = 0  # 尝试登录次数

    # Init page
    global_repeat_submit_token = None
    ticket_info_for_passenger_form = None
    order_request_dto = None

    cluster = None
    lock_init_user_time = 3 * 60
    cookie = False

    def __init__(self, info):
        self.cluster = Cluster()
        self.info = {}
        self.passengers = []
        self._login_lock = threading.Lock()
        self._is_logging_in = False
        self.last_session_verified_monotonic = 0.0
        self._quiet_until_monotonic = 0.0
        self._next_heartbeat_retry_monotonic = 0.0
        self.last_init_dc_transient_error = False
        self.init_data(info)

    def init_data(self, info):
        self.session = Request()
        self.session.add_response_hook(self.response_login_check)
        self.key = str(info.get('key'))
        self.user_name = info.get('user_name') or ''
        self.password = info.get('password') or ''
        self.type = info.get('type') or 'qr'
        self.info = {}
        self.passengers = []

    def update_user(self):
        from py12306.user.user import User
        self.user = User()
        self.load_user()

    def run(self):
        # load user
        self.update_user()
        self.start()

    def start(self):
        """
        检测心跳
        :return:
        """
        while self.is_alive:
            app_available_check()
            if Config().is_slave():
                self.load_user_from_remote()
            else:
                if Config().is_master() and not self.cookie:
                    self.load_user_from_remote()  # 主节点加载一次 Cookie
                self.check_heartbeat()
            if Const.IS_TEST:
                return
            stay_second(self.check_interval)

    def enter_quiet_window(self, seconds):
        """在开售/下单关键窗口内暂停后台心跳，避免与下单线程争用 user.session"""
        until = time.monotonic() + max(0.0, float(seconds))
        if until > self._quiet_until_monotonic:
            self._quiet_until_monotonic = until

    def is_in_quiet_window(self):
        return time.monotonic() < self._quiet_until_monotonic

    def is_session_recently_verified(self, max_age=15.0):
        return self.last_session_verified_monotonic > 0 and (
            time.monotonic() - self.last_session_verified_monotonic
        ) <= max_age

    def warm_for_order(self):
        """开售前预热下单 Session 的 TCP/TLS 连接并完成最终登录态校验；若短会话过期则自动静默续签"""
        ok = self.check_user_session()
        if not ok:
            ok = self.silent_reauth()
        if ok:
            self.set_last_heartbeat()
        return ok

    def silent_reauth(self):
        """
        尝试利用 passport 长效 uamtk Cookie 静默续签 /otn 业务会话（无需重新扫码）。
        成功返回 True，失败返回 False。
        """
        if not self._login_lock.acquire(blocking=False):
            return False
        prev_flag = self._is_logging_in
        self._is_logging_in = True
        try:
            new_tk = self.auth_uamtk()
            if not new_tk:
                return False
            user_name = self.auth_uamauthclient(new_tk)
            if not user_name:
                return False
            self.update_user_info({'user_name': user_name})
            self.save_user()
            self.last_session_verified_monotonic = time.monotonic()
            self.set_last_heartbeat()
            self.is_ready = True
            UserLog.add_quick_log(f'账号 [{self.get_name()}] 已通过 uamtk 静默续签成功，无需重新扫码').flush()
            return True
        except Exception:
            return False
        finally:
            self._is_logging_in = prev_flag
            self._login_lock.release()

    def _effective_heartbeat_interval(self):
        base = Config().USER_HEARTBEAT_INTERVAL
        try:
            from py12306.query.query import Query
            if Query.is_account_in_standby(self.key):
                return max(base, Config().USER_HEARTBEAT_IDLE_INTERVAL)
        except Exception:
            pass
        return base

    def check_heartbeat(self):
        # 开售/下单静音窗口内暂停后台心跳，防止与下单线程竞争 session
        if self.is_in_quiet_window():
            return True

        # 网络异常后的短退避，防止断网期间每 5s 狂刷
        if time.monotonic() < self._next_heartbeat_retry_monotonic:
            return True

        effective_interval = self._effective_heartbeat_interval()
        # 心跳检测
        if self.get_last_heartbeat() and (time_int() - self.get_last_heartbeat()) < effective_interval:
            return True

        # 只有单机或主节点才能走到这
        if self.is_first_time():
            if not self.handle_login():
                return False
        else:
            is_standby = effective_interval > Config().USER_HEARTBEAT_INTERVAL
            status = self.check_user_is_login_status(lightweight=is_standby)
            if status == 'network_error':
                # 偶发网络抖动或 5xx 绝不踢出重登，15 秒后再试
                self._next_heartbeat_retry_monotonic = time.monotonic() + 15.0
                UserLog.add_quick_log(
                    f'账号 [{self.get_name() or self.user_name}] 心跳检测遇到网络异常，保留当前会话，15 秒后重试'
                ).flush()
                return True
            if status == 'expired':
                # 优先尝试 uamtk 静默续签，仅当 passport 会话也失效时才触发重新扫码
                if not self.silent_reauth():
                    if not self.handle_login(expire=True):
                        return False

        self.user_did_load()
        message = UserLog.MESSAGE_USER_HEARTBEAT_NORMAL.format(self.get_name(), effective_interval)
        UserLog.add_quick_log(message).flush()
        return True

    def get_last_heartbeat(self):
        if Config().is_cluster_enabled():
            return int(self.cluster.session.get(Cluster.KEY_USER_LAST_HEARTBEAT, 0))
        return self.last_heartbeat

    def set_last_heartbeat(self, time_val=None):
        time_val = time_val if time_val is not None else time_int()
        if Config().is_cluster_enabled():
            self.cluster.session.set(Cluster.KEY_USER_LAST_HEARTBEAT, time_val)
        self.last_heartbeat = time_val

    def is_first_time(self):
        if Config().is_cluster_enabled():
            return not self.cluster.get_user_cookie(self.key)
        return not path.exists(self.get_cookie_path())

    def handle_login(self, expire=False):
        if not self._login_lock.acquire(blocking=False):
            return False
        self._is_logging_in = True
        try:
            if expire:
                UserLog.print_user_expired()
                threading.Thread(
                    target=Notification.send_text_alert,
                    args=('12306 登录已过期', f'账号 [{self.user_name}] 会话已过期，请及时重新扫码登录。'),
                    daemon=True,
                ).start()
            self.is_ready = False
            UserLog.print_start_login(user=self)
            if self.type == 'qr':
                return self.qr_login()
            else:
                return self.login()
        finally:
            self._is_logging_in = False
            self._login_lock.release()

    def login(self):
        """
        账号密码登录
        """
        data = {
            'username': self.user_name,
            'password': self.password,
            'appid': 'otn'
        }
        answer = AuthCode.get_auth_code(self.session)
        data['answer'] = answer
        self.request_device_id()
        response = self.session.post(API_BASE_LOGIN.get('url'), data)
        result = response.json()
        if result.get('result_code') == 0:  # 登录成功
            new_tk = self.auth_uamtk()
            if not new_tk:
                UserLog.add_quick_log(UserLog.MESSAGE_LOGIN_FAIL.format('获取 uamtk 失败')).flush()
                return False
            user_name = self.auth_uamauthclient(new_tk)
            if not user_name:
                UserLog.add_quick_log(UserLog.MESSAGE_LOGIN_FAIL.format('uamauthclient 校验失败')).flush()
                return False
            self.update_user_info({'user_name': user_name})
            self.login_did_success()
            return True
        elif result.get('result_code') == 2:
            UserLog.add_quick_log(UserLog.MESSAGE_LOGIN_FAIL.format(result.get('result_message'))).flush()
        else:
            UserLog.add_quick_log(
                UserLog.MESSAGE_LOGIN_FAIL.format(
                    result.get('result_message', result.get('message', CommonLog.MESSAGE_RESPONSE_EMPTY_ERROR))
                )
            ).flush()

        return False

    def qr_login(self):
        self.request_device_id()
        # 预热一次登录页 cookie（如 BIGipServerotn / JSESSIONID）
        self.session.get(API_USER_LOGIN.get('url'), allow_redirects=True)
        image_uuid, png_path = self.download_code()
        if not image_uuid:
            return False

        scan_confirmed = False
        try:
            while self.is_alive:
                data = {
                    'uuid': image_uuid,
                    'appid': 'otn'
                }
                rail_device_id = self.session.cookies.get('RAIL_DEVICEID')
                rail_expiration = self.session.cookies.get('RAIL_EXPIRATION')
                if rail_device_id:
                    data['RAIL_DEVICEID'] = rail_device_id
                if rail_expiration:
                    data['RAIL_EXPIRATION'] = rail_expiration

                response = self.session.post(API_AUTH_QRCODE_CHECK.get('url'), data)
                result = response.json()
                raw_code = result.get('result_code')
                if raw_code is None:
                    time.sleep(2)
                    continue
                try:
                    result_code = int(raw_code)
                except (TypeError, ValueError):
                    time.sleep(2)
                    continue

                if result_code == 0:
                    time.sleep(2)
                elif result_code == 1:
                    UserLog.add_quick_log('二维码已扫描，请在手机 12306 App 上确认登录').flush()
                    time.sleep(2)
                elif result_code == 2:
                    scan_confirmed = True
                    break
                elif result_code in (3, 5):
                    UserLog.add_quick_log('二维码已失效或异常，正在重新获取...').flush()
                    self._safe_remove_file(png_path)
                    image_uuid, png_path = self.download_code()
                    if not image_uuid:
                        return False
                else:
                    time.sleep(2)
        finally:
            self._safe_remove_file(png_path)

        if not scan_confirmed:
            return False

        self.session.get(API_USER_LOGIN.get('url'), allow_redirects=True)
        new_tk = self.auth_uamtk()
        if not new_tk:
            UserLog.add_quick_log(UserLog.MESSAGE_LOGIN_FAIL.format('扫码后获取 uamtk 失败')).flush()
            return False
        user_name = self.auth_uamauthclient(new_tk)
        if not user_name:
            UserLog.add_quick_log(UserLog.MESSAGE_LOGIN_FAIL.format('扫码后 uamauthclient 认证失败')).flush()
            return False
        self.update_user_info({'user_name': user_name})
        self.session.get(API_USER_LOGIN.get('url'), allow_redirects=True)
        self.login_did_success()
        return True

    @staticmethod
    def _safe_remove_file(file_path):
        if not file_path:
            return
        try:
            if os.path.exists(file_path):
                os.remove(file_path)
        except Exception as e:
            UserLog.add_quick_log('无法删除文件: {}'.format(e)).flush()

    def download_code(self):
        while self.is_alive:
            try:
                UserLog.add_quick_log(UserLog.MESSAGE_QRCODE_DOWNLOADING).flush()
                response = self.session.post(API_AUTH_QRCODE_BASE64_DOWNLOAD.get('url'), data={'appid': 'otn'})
                result = response.json()
                if str(result.get('result_code')) == '0' and result.get('image') and result.get('uuid'):
                    img_bytes = base64.b64decode(result.get('image'))
                    qrcode_dir = path.join(Config().USER_DATA_DIR, 'qrcode')
                    os.makedirs(qrcode_dir, exist_ok=True)
                    png_path = path.normpath(path.join(qrcode_dir, '%d.png' % int(time.time() * 1000)))
                    with open(png_path, 'wb') as file:
                        file.write(img_bytes)
                    if os.name == 'nt':
                        os.startfile(png_path)
                    else:
                        print_qrcode(png_path)
                    UserLog.add_quick_log(UserLog.MESSAGE_QRCODE_DOWNLOADED.format(png_path)).flush()
                    if Config().EMAIL_ENABLED:
                        threading.Thread(
                            target=Notification.send_email_with_qrcode,
                            args=(Config().EMAIL_RECEIVER, '你有新的12306登录二维码啦!', png_path),
                            daemon=True,
                        ).start()
                    self.retry_count = 0
                    return result.get('uuid'), png_path
                raise KeyError('获取二维码失败: {}'.format(result.get('result_message', CommonLog.MESSAGE_RESPONSE_EMPTY_ERROR)))
            except Exception as e:
                UserLog.add_quick_log(UserLog.MESSAGE_QRCODE_FAIL.format(e, self.retry_time)).flush()
                self.retry_count += 1
                if self.retry_count >= 20:
                    self.retry_count = 0
                    self._safe_remove_file(self.get_cookie_path())
                time.sleep(self.retry_time)
        return None, None

    def check_user_is_login_status(self, lightweight=False):
        """
        使用 /otn/login/checkUser 有效保活并区分三态结果：
        - 'ok'            : 登录态有效（同时刷新 /otn 会话活跃期）
        - 'expired'       : 12306 明确返回未登录（应先尝试 silent_reauth）
        - 'network_error' : 网络超时/5xx/空响应（不应误判掉线）
        """
        response = self.session.post(
            API_CHECK_USER,
            data={'_json_att': ''},
            headers={'If-Modified-Since': '0', 'Cache-Control': 'no-cache'},
        )
        if response.status_code != 200:
            return 'network_error'
        result = response.json()
        if not isinstance(result, dict) or 'data' not in result or not isinstance(result.get('data'), dict):
            return 'network_error'

        if bool(result.get('data.flag')):
            self.last_session_verified_monotonic = time.monotonic()
            self.set_last_heartbeat()
            # 仅在尚无用户信息且非轻量挂机时拉一次用户信息，且其偶发失败不推翻已确认的登录态
            if not lightweight and not self.info:
                try:
                    self.get_user_info()
                except Exception:
                    pass
            return 'ok'
        return 'expired'

    def check_user_is_login(self, lightweight=False):
        return self.check_user_is_login_status(lightweight=lightweight) == 'ok'

    def check_user_session(self):
        """下单前快速校验会话是否仍有效（对应 12306 /otn/login/checkUser）"""
        response = self.session.post(
            API_CHECK_USER,
            data={'_json_att': ''},
            headers={'If-Modified-Since': '0', 'Cache-Control': 'no-cache'},
        )
        result = response.json()
        ok = bool(result.get('data.flag'))
        if ok:
            self.last_session_verified_monotonic = time.monotonic()
        return ok

    def auth_uamtk(self):
        response = self.session.post(API_AUTH_UAMTK.get('url'), {'appid': 'otn'}, headers={
            'Referer': 'https://kyfw.12306.cn/otn/passport?redirect=/otn/login/userLogin',
            'Origin': 'https://kyfw.12306.cn'
        })
        result = response.json()
        if result.get('newapptk'):
            return result.get('newapptk')
        if result.get('apptk'):
            return result.get('apptk')
        return False

    def auth_uamauthclient(self, tk):
        response = self.session.post(API_AUTH_UAMAUTHCLIENT.get('url'), {'tk': tk})
        result = response.json()
        if result.get('username'):
            return result.get('username')
        return False

    def request_device_id(self):
        """
        加载浏览器环境 Cookie 与设备特征 ID（支持现版 uKey 及旧版 RAIL_DEVICEID）
        """
        applied = False
        browser_cookies = getattr(Config(), 'BROWSER_COOKIES', None)
        if isinstance(browser_cookies, dict) and browser_cookies:
            self.session.cookies.update({str(k): str(v) for k, v in browser_cookies.items() if v})
            applied = True

        if Config().is_cache_rail_id_enabled() and Config().RAIL_DEVICEID:
            self.session.cookies.update({
                'RAIL_EXPIRATION': Config().RAIL_EXPIRATION,
                'RAIL_DEVICEID': Config().RAIL_DEVICEID,
            })
            return True

        if applied or not API_GET_BROWSER_DEVICE_ID:
            return applied

        response = self.session.get(API_GET_BROWSER_DEVICE_ID)
        if response.status_code == 200:
            try:
                result = json.loads(response.text)
                response = self.session.get(base64.b64decode(result['id']).decode())
                text = response.text
                if text.find('callbackFunction') >= 0:
                    text = text[18:-2]
                parsed = json.loads(text)
                self.session.cookies.update({
                    'RAIL_EXPIRATION': parsed.get('exp'),
                    'RAIL_DEVICEID': parsed.get('dfp'),
                })
                return True
            except Exception:
                return False
        return False

    def login_did_success(self):
        """
        用户登录成功：保存 Cookie、拉取用户信息、同步时钟并预热乘车人列表
        """
        self.login_num += 1
        self.welcome_user()
        self.save_user()
        self.get_user_info()
        ServerClock.sync(self.session)
        self.last_session_verified_monotonic = time.monotonic()
        self.set_last_heartbeat()
        self.is_ready = True
        # 预先拉取乘车人信息，避免发现余票时才发起额外网络请求
        self.preload_passengers()

    def preload_passengers(self):
        try:
            self.get_user_passengers(max_retries=2)
        except Exception:
            pass

    def welcome_user(self):
        UserLog.print_welcome_user(self)

    def get_cookie_path(self):
        return Config().USER_DATA_DIR + self.user_name + '.cookie'

    def update_user_info(self, info):
        self.info = {**self.info, **info}

    def get_name(self):
        return self.info.get('user_name', '')

    def save_user(self):
        if Config().is_master():
            self.cluster.set_user_cookie(self.key, self.session.cookies)
            self.cluster.set_user_info(self.key, self.info)
        os.makedirs(Config().USER_DATA_DIR, exist_ok=True)
        with open(self.get_cookie_path(), 'wb') as f:
            pickle.dump(self.session.cookies, f)

    def did_loaded_user(self):
        """
        恢复用户成功（若 /otn 短会话已过期，自动尝试用持久化的 uamtk 静默续签）
        """
        UserLog.add_quick_log(UserLog.MESSAGE_LOADED_USER.format(self.user_name)).flush()
        alive = self.check_user_is_login()
        if not alive:
            alive = self.silent_reauth()
        if alive:
            if not self.info:
                try:
                    self.get_user_info()
                except Exception:
                    pass
            UserLog.add_quick_log(UserLog.MESSAGE_LOADED_USER_SUCCESS.format(self.user_name)).flush()
            UserLog.print_welcome_user(self)
            self.preload_passengers()
            self.user_did_load()
        else:
            UserLog.add_quick_log(UserLog.MESSAGE_LOADED_USER_BUT_EXPIRED).flush()
            self.set_last_heartbeat(0)

    def user_did_load(self):
        """
        用户已经加载成功
        """
        self.is_ready = True
        if self.user_loaded:
            return
        self.user_loaded = True
        Event().user_loaded({'key': self.key})  # 发布通知

    def get_user_info(self):
        response = self.session.post(API_USER_INFO.get('url'), data={})
        result = response.json()
        user_data = result.get('data.userDTO.loginUserDTO')
        if user_data:
            self.update_user_info({**user_data, **{'user_name': user_data.get('name')}})
            self.save_user()
            return True
        return False

    def load_user(self):
        if Config().is_cluster_enabled():
            return None
        cookie_path = self.get_cookie_path()

        if path.exists(cookie_path):
            try:
                with open(cookie_path, 'rb') as f:
                    cookie = pickle.load(f)
                self.cookie = True
                self.session.cookies.update(cookie)
                self.did_loaded_user()
                return True
            except Exception:
                self._safe_remove_file(cookie_path)
        return None

    def load_user_from_remote(self):
        while self.is_alive:
            cookie = self.cluster.get_user_cookie(self.key)
            info = self.cluster.get_user_info(self.key)
            if Config().is_slave() and (not cookie or not info):
                UserLog.add_quick_log(UserLog.MESSAGE_USER_COOKIE_NOT_FOUND_FROM_REMOTE.format(self.user_name)).flush()
                stay_second(self.retry_time)
                continue
            if info:
                self.info = info
            if cookie:
                self.session.cookies.update(cookie)
                if not self.cookie:  # 第一次加载
                    self.cookie = True
                    if not Config().is_slave():
                        self.did_loaded_user()
                    else:
                        self.is_ready = True  # 设置子节点用户 已准备好
                        UserLog.print_welcome_user(self)
                return True
            return False
        return False

    def check_is_ready(self):
        return self.is_ready

    def wait_for_ready(self):
        while self.is_alive and not self.is_ready:
            UserLog.add_quick_log(UserLog.MESSAGE_WAIT_USER_INIT_COMPLETE.format(self.retry_time)).flush()
            stay_second(self.retry_time)
        return self if self.is_ready else None

    def destroy(self):
        """
        退出用户
        """
        UserLog.add_quick_log(UserLog.MESSAGE_USER_BEING_DESTROY.format(self.user_name)).flush()
        self.is_alive = False

    def response_login_check(self, response, **kwargs):
        if self._is_logging_in:
            return
        # 跳过 HTML 等非 JSON 响应（如 initDc 页面），避免热路径上无意义的 JSON 解析异常
        content_type = (response.headers.get('Content-Type') or '').lower() if getattr(response, 'headers', None) else ''
        if content_type and 'json' not in content_type and 'javascript' not in content_type:
            return
        can_relogin = (not Config().is_cluster_enabled()) or Config().is_master()
        if can_relogin and response.json().get('data.noLogin') == 'true':
            self.last_session_verified_monotonic = 0.0
            if not self.silent_reauth():
                self.handle_login(expire=True)

    def get_user_passengers(self, max_retries=None):
        if self.passengers:
            return self.passengers
        attempts = 0
        while self.is_alive:
            response = self.session.post(API_USER_PASSENGERS, data={'_json_att': ''})
            result = response.json()
            if result.get('data.normal_passengers'):
                self.passengers = result.get('data.normal_passengers')
                os.makedirs(Config().USER_DATA_DIR, exist_ok=True)
                with open(Config().USER_PASSENGERS_FILE % self.user_name, 'w', encoding='utf-8') as f:
                    f.write(json.dumps(self.passengers, indent=4, ensure_ascii=False))
                return self.passengers
            attempts += 1
            UserLog.add_quick_log(
                UserLog.MESSAGE_GET_USER_PASSENGERS_FAIL.format(
                    result.get('messages', CommonLog.MESSAGE_RESPONSE_EMPTY_ERROR), self.retry_time
                )
            ).flush()
            if max_retries is not None and attempts >= max_retries:
                return []
            if Config().is_slave():
                self.load_user_from_remote()
            stay_second(self.retry_time)
        return []

    def get_passengers_by_members(self, members):
        """
        获取格式化后的乘客信息
        """
        passengers = self.get_user_passengers()
        if not passengers:
            return False
        results = []
        for member in members:
            is_member_code = is_number(member)
            child_check = None
            adult_override = False
            if not is_member_code:
                if member.startswith('*'):
                    adult_override = True
                    member = member[1:]
                child_check = array_dict_find_by_key_value(results, 'name', member)
            if not is_member_code and child_check:
                new_member = child_check.copy()
                new_member['type'] = UserType.CHILD
                new_member['type_text'] = dict_find_key_by_value(UserType.dicts, int(new_member['type']))
            else:
                if is_member_code:
                    passenger = array_dict_find_by_key_value(self.passengers, 'code', member)
                else:
                    passenger = array_dict_find_by_key_value(self.passengers, 'passenger_name', member)
                if not passenger:
                    UserLog.add_quick_log(
                        UserLog.MESSAGE_USER_PASSENGERS_IS_INVALID.format(self.user_name, member)
                    ).flush()
                    return False
                passenger_type = UserType.ADULT if adult_override else passenger.get('passenger_type')
                new_member = {
                    'name': passenger.get('passenger_name'),
                    'id_card': passenger.get('passenger_id_no'),
                    'id_card_type': passenger.get('passenger_id_type_code'),
                    'mobile': passenger.get('mobile_no') or '',
                    'type': passenger_type,
                    'type_text': dict_find_key_by_value(UserType.dicts, int(passenger_type)),
                    'enc_str': passenger.get('allEncStr') or ''
                }
            results.append(new_member)

        return results

    @staticmethod
    def _extract_js_object(html, var_name):
        """从 initDc HTML 中按括号平衡精确提取 JS 对象字面量并转为 Python dict"""
        m = re.search(rf'var\s+{re.escape(var_name)}\s*=\s*\{{', html)
        if not m:
            return None
        start = m.end() - 1
        depth = 0
        in_str = None
        escaped = False
        end = -1
        for idx in range(start, len(html)):
            ch = html[idx]
            if in_str:
                if escaped:
                    escaped = False
                elif ch == '\\':
                    escaped = True
                elif ch == in_str:
                    in_str = None
            else:
                if ch in ("'", '"'):
                    in_str = ch
                elif ch == '{':
                    depth += 1
                elif ch == '}':
                    depth -= 1
                    if depth == 0:
                        end = idx + 1
                        break
        if end == -1:
            return None
        raw = html[start:end]
        try:
            return json.loads(raw)
        except Exception:
            pass
        # 将 JS 对象字面量中的字符串（含单引号与 JS 专属转义如 \'、\xHH 等）安全转换为标准 JSON
        json_valid_escapes = set('"\\/bfnrtu')
        out = []
        in_str = None
        i = 0
        n = len(raw)
        while i < n:
            ch = raw[i]
            if in_str is not None:
                if ch == '\\' and i + 1 < n:
                    nxt = raw[i + 1]
                    if nxt == 'x' and i + 3 < n and all(c in '0123456789abcdefABCDEF' for c in raw[i + 2:i + 4]):
                        out.append('\\u00' + raw[i + 2:i + 4])
                        i += 4
                        continue
                    elif nxt == 'u':
                        if i + 5 < n and all(c in '0123456789abcdefABCDEF' for c in raw[i + 2:i + 6]):
                            out.append('\\u')
                        else:
                            out.append('u')
                    elif nxt in json_valid_escapes:
                        out.append('\\' + nxt)
                    else:
                        # JS 中非标准 JSON 转义（如 \'、\-、\%）等价于字面字符本身
                        out.append(nxt)
                    i += 2
                    continue
                elif ch == in_str:
                    out.append('"')
                    in_str = None
                elif ch == '"':
                    out.append('\\"')
                elif ch == '\n':
                    out.append('\\n')
                elif ch == '\r':
                    out.append('\\r')
                elif ch == '\t':
                    out.append('\\t')
                else:
                    out.append(ch)
            else:
                if ch in ("'", '"'):
                    out.append('"')
                    in_str = ch
                else:
                    out.append(ch)
            i += 1
        return json.loads(''.join(out))

    def request_init_dc_page(self):
        """
        请求下单页面 拿到 token 与表单参数
        """
        self.last_init_dc_transient_error = False
        data = {'_json_att': ''}
        response = self.session.post(
            API_INITDC_URL,
            data,
            headers={'Referer': API_QUERY_INIT_PAGE}
        )
        html = response.text or ''
        if response.status_code != 200:
            self.last_init_dc_transient_error = True
            OrderLog.add_quick_log(f'请求 initDc 页面失败，状态码: {response.status_code}').flush()
            return False, False, html
        if html.find('系统忙，请稍后重试') != -1:
            self.last_init_dc_transient_error = True
            OrderLog.add_quick_log(OrderLog.MESSAGE_REQUEST_INIT_DC_PAGE_FAIL).flush()
            return False, False, html

        token = re.search(r"var\s+globalRepeatSubmitToken\s*=\s*'([^']+)'", html)
        try:
            form_obj = self._extract_js_object(html, 'ticketInfoForPassengerForm')
        except Exception as e:
            OrderLog.add_quick_log(f'解析 initDc 表单 JSON 失败: {e}').flush()
            return False, False, html

        if not token or not form_obj:
            missing = [
                name for name, matched in (
                    ('globalRepeatSubmitToken', token),
                    ('ticketInfoForPassengerForm', form_obj),
                ) if not matched
            ]
            OrderLog.add_quick_log(
                f'解析 initDc 页面失败，缺少字段: {", ".join(missing)} (页面长度 {len(html)}，URL: {response.url})'
            ).flush()
            return False, False, html

        self.global_repeat_submit_token = token.group(1)
        self.ticket_info_for_passenger_form = form_obj
        self.order_request_dto = None

        slide_val = re.search(r"var\s+if_check_slide_passcode\s*=\s*'(\d?)'", html)
        is_slide = False
        if slide_val and slide_val.group(1):
            is_slide = int(slide_val.group(1)) == 1
        return True, is_slide, html
