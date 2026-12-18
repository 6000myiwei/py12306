from base64 import b64decode
import json
import re
import time

from py12306.app import app_available_check
from py12306.cluster.cluster import Cluster
from py12306.config import Config
from py12306.helpers.api import API_GET_BROWSER_DEVICE_ID, API_QUERY_INIT_PAGE, API_USER_LOGIN_CHECK
from py12306.helpers.clock import ServerClock
from py12306.helpers.fast_endpoint import FastEndpointSelector
from py12306.helpers.func import *
from py12306.helpers.request import Request
from py12306.log.query_log import QueryLog
from py12306.query.job import Job


@singleton
class Query:
    """
    余票查询
    """
    jobs = []
    query_jobs = []
    session = None

    # 查询间隔
    interval = {}
    cluster = None

    is_in_thread = False
    retry_time = 3
    is_ready = False
    api_type = None  # Query api url, e.g. leftTicket/queryG

    def __init__(self):
        self.jobs = []
        self.query_jobs = []
        self.session = self.create_query_session()
        self.cluster = Cluster()
        self.update_query_interval()
        self.update_query_jobs()
        self.get_query_api_type()

    def create_query_session(self):
        """创建独立的查询 Session，支持多线程隔离与 Keep-Alive 连接池"""
        session = Request()
        self.apply_device_id(session)
        return session

    def apply_device_id(self, session):
        """配置浏览器环境 Cookie 与设备指纹（支持现版 uKey 及旧版 RAIL_DEVICEID）"""
        applied = False
        browser_cookies = getattr(Config(), 'BROWSER_COOKIES', None)
        if isinstance(browser_cookies, dict) and browser_cookies:
            session.cookies.update({str(k): str(v) for k, v in browser_cookies.items() if v})
            applied = True

        if Config().is_cache_rail_id_enabled() and Config().RAIL_DEVICEID:
            exp_raw = str(Config().RAIL_EXPIRATION or '').strip()
            if exp_raw.isdigit():
                exp_ts = int(exp_raw) / 1000.0
                if exp_ts < time.time():
                    QueryLog.add_quick_log(
                        '[提示] 当前配置的 RAIL_EXPIRATION 已过期，建议运行 '
                        'scripts/sync_browser_fingerprint.py 重新同步浏览器指纹'
                    ).flush()
            session.cookies.update({
                'RAIL_EXPIRATION': exp_raw,
                'RAIL_DEVICEID': Config().RAIL_DEVICEID,
            })
            return True

        if applied or not API_GET_BROWSER_DEVICE_ID:
            return applied

        response = session.get(API_GET_BROWSER_DEVICE_ID)
        if response.status_code == 200:
            try:
                result = json.loads(response.text)
                response = session.get(b64decode(result['id']).decode())
                text = response.text
                if text.find('callbackFunction') >= 0:
                    text = text[18:-2]
                parsed = json.loads(text)
                session.cookies.update({
                    'RAIL_EXPIRATION': parsed.get('exp'),
                    'RAIL_DEVICEID': parsed.get('dfp'),
                })
                return True
            except Exception:
                return False
        return False

    def request_device_id(self):
        return self.apply_device_id(self.session)

    def update_query_interval(self, auto=False):
        self.interval = init_interval_by_number(Config().QUERY_INTERVAL)
        if auto:
            jobs_do(self.jobs, 'update_interval')

    def update_query_jobs(self, auto=False):
        self.query_jobs = Config().QUERY_JOBS
        if auto:
            QueryLog.add_quick_log(QueryLog.MESSAGE_JOBS_DID_CHANGED).flush()
            self.refresh_jobs()
            if not Config().is_slave():
                jobs_do(self.jobs, 'check_passengers')

    @classmethod
    def run(cls):
        self = cls()
        app_available_check()
        # 若开启实时官方边缘节点优选且非测试模式、且不是全员远期挂机，先做一次快速优选
        if (
            Config().FAST_IP_OPTIMIZE_ENABLED
            and not Config().is_cdn_enabled()
            and not Const.IS_TEST
            and self.jobs
            and not all(j.seconds_until_start() is not None and j.seconds_until_start() > Config().PRE_START_WARMUP_SECONDS for j in self.jobs)
        ):
            best_ip = FastEndpointSelector.select_fastest()
            if best_ip:
                st = FastEndpointSelector.get_status()
                rtt_ms = (st.get('pinned_rtt') or 0) * 1000
                QueryLog.add_quick_log(f'[节点优选] 已锁定最低延迟官方边缘 IP: {best_ip} (温连接 RTT {rtt_ms:.1f}ms)').flush()
        self.start()

    @classmethod
    def check_before_run(cls):
        self = cls()
        self.init_jobs()
        self.is_ready = True

    def start(self):
        QueryLog.init_data()
        stay_second(1)
        while True:
            if Config().QUERY_JOB_THREAD_ENABLED:  # 多线程
                if not self.is_in_thread:
                    self.is_in_thread = True
                    create_thread_and_run(jobs=self.jobs, callback_name='run', wait=Const.IS_TEST)
                if Const.IS_TEST:
                    return
                stay_second(self.retry_time)
            else:
                if not self.jobs:
                    break
                self.is_in_thread = False
                jobs_do(self.jobs, 'run')
                if Const.IS_TEST:
                    return
                # 单线程多任务且所有任务都在远期挂机时，避免空转 CPU
                if len(self.jobs) > 1 and all(getattr(j, 'is_in_standby', False) for j in self.jobs):
                    stay_second(1)

    def refresh_jobs(self):
        """
        更新任务
        """
        allow_jobs = []
        for job in self.query_jobs:
            job_id = md5(job)
            job_ins = objects_find_object_by_key_value(self.jobs, 'id', job_id)
            if not job_ins:
                job_ins = self.init_job(job)
                if Config().QUERY_JOB_THREAD_ENABLED:  # 多线程重新添加
                    create_thread_and_run(jobs=job_ins, callback_name='run', wait=Const.IS_TEST)
            allow_jobs.append(job_ins)

        for job in list(self.jobs):  # 退出已删除 Job
            if job not in allow_jobs:
                job.destroy()

        QueryLog.print_init_jobs(jobs=self.jobs)

    def init_jobs(self):
        for job in self.query_jobs:
            self.init_job(job)
        QueryLog.print_init_jobs(jobs=self.jobs)

    def init_job(self, job):
        job_ins = Job(info=job, query=self)
        self.jobs.append(job_ins)
        return job_ins

    @classmethod
    def wait_for_ready(cls):
        self = cls()
        while not self.is_ready:
            stay_second(self.retry_time)
        return self

    @classmethod
    def job_by_name(cls, name) -> Job:
        self = cls()
        return objects_find_object_by_key_value(self.jobs, 'job_name', name)

    @classmethod
    def job_by_account_key(cls, account_key) -> Job:
        self = cls()
        return objects_find_object_by_key_value(self.jobs, 'account_key', account_key)

    @classmethod
    def is_account_in_standby(cls, account_key):
        """判断指定账号下的所有活跃查询任务是否均处于远期静默挂机状态"""
        self = cls()
        account_key = str(account_key)
        account_jobs = [job for job in self.jobs if job.is_alive and str(job.account_key) == account_key]
        if not account_jobs:
            return False
        return all(getattr(job, 'is_in_standby', False) for job in account_jobs)

    @classmethod
    def refresh_query_api_type(cls, session=None):
        """主动重新抓取最新的 CLeftTicketUrl（避免提前数小时挂机期间查票接口路径变化）"""
        self = cls()
        sess = session or self.session
        new_api_type = None
        try:
            response = sess.get(API_QUERY_INIT_PAGE)
            if response.status_code == 200:
                res = re.search(r"var CLeftTicketUrl\s*=\s*'([^']+)';", response.text)
                if res:
                    new_api_type = res.group(1)
        except Exception:
            pass

        if not new_api_type:
            try:
                t0 = time.monotonic()
                conf_resp = sess.get(API_USER_LOGIN_CHECK)
                rtt = time.monotonic() - t0
                conf_json = conf_resp.json()
                server_now = conf_json.get('data.now')
                if server_now:
                    ServerClock.update_from_conf(server_now, rtt_seconds=rtt)
                if conf_json.get('data.queryUrl'):
                    new_api_type = conf_json.get('data.queryUrl')
            except Exception:
                pass

        if new_api_type:
            self.api_type = new_api_type
        return self.api_type

    @classmethod
    def get_query_api_type(cls):
        self = cls()
        if self.api_type:
            return self.api_type

        while not self.api_type:
            # 1) 优先请求 leftTicket/init：同时获取 CLeftTicketUrl 和查票所需 Cookie
            response = self.session.get(API_QUERY_INIT_PAGE)
            if response.status_code == 200:
                res = re.search(r"var CLeftTicketUrl\s*=\s*'([^']+)';", response.text)
                if res:
                    self.api_type = res.group(1)

            # 2) 同步一次 12306 服务器时间，并在 init 未命中时从 /otn/login/conf 兜底读取 queryUrl
            t0 = time.monotonic()
            conf_resp = self.session.get(API_USER_LOGIN_CHECK)
            rtt = time.monotonic() - t0
            conf_json = conf_resp.json()
            server_now = conf_json.get('data.now')
            if server_now:
                ServerClock.update_from_conf(server_now, rtt_seconds=rtt)
            if not self.api_type and conf_json.get('data.queryUrl'):
                self.api_type = conf_json.get('data.queryUrl')

            if not self.api_type:
                QueryLog.add_quick_log('查询地址获取失败, 正在重新获取...').flush()
                sleep(1)

        return self.api_type
