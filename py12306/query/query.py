from base64 import b64decode
import json
import re
import time

from py12306.app import app_available_check
from py12306.cluster.cluster import Cluster
from py12306.config import Config
from py12306.helpers.api import API_GET_BROWSER_DEVICE_ID, API_QUERY_INIT_PAGE, API_USER_LOGIN_CHECK
from py12306.helpers.clock import ServerClock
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
        """配置设备指纹 Cookie（优先本地配置，不阻塞在已失效的第三方服务）"""
        if Config().is_cache_rail_id_enabled() and Config().RAIL_DEVICEID:
            session.cookies.update({
                'RAIL_EXPIRATION': Config().RAIL_EXPIRATION,
                'RAIL_DEVICEID': Config().RAIL_DEVICEID,
            })
            return True

        if not API_GET_BROWSER_DEVICE_ID:
            return False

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
