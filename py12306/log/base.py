import io
import os
import sys
import threading
from contextlib import redirect_stdout

from py12306.config import Config
from py12306.helpers.func import *


class BaseLog:
    logs = []
    thread_logs = {}
    quick_log = []
    _lock = threading.RLock()

    @classmethod
    def add_log(cls, content=''):
        self = cls()
        with self._lock:
            if is_main_thread():
                self.logs.append(content)
            else:
                tmp_log = self.thread_logs.get(current_thread_id(), [])
                tmp_log.append(content)
                self.thread_logs[current_thread_id()] = tmp_log
        return self

    @classmethod
    def flush(cls, sep='\n', end='\n', file=None, exit=False, publish=True):
        from py12306.cluster.cluster import Cluster
        self = cls()
        with self._lock:
            logs = list(self.get_logs() or [])
            is_quick = bool(self.quick_log)
            self.empty_logs(logs)

        if not logs:
            if exit:
                sys.exit()
            return

        need_close = False
        out_file = file
        if out_file is None and Config().OUT_PUT_LOG_TO_FILE_ENABLED and not Const.IS_TEST:
            out_file = open(Config().OUT_PUT_LOG_TO_FILE_PATH, 'a', encoding='utf-8')
            need_close = True
        if not out_file:
            out_file = None

        try:
            if publish and is_quick and Config().is_cluster_enabled() and Cluster().is_ready:
                f = io.StringIO()
                with redirect_stdout(f):
                    print(*logs, sep=sep, end='' if end == '\n' else end)
                out = f.getvalue()
                Cluster().publish_log_message(out)
            else:
                print(*logs, sep=sep, end=end, file=out_file, flush=True)
        finally:
            if need_close and out_file is not None:
                out_file.close()

        if exit:
            sys.exit()

    def get_logs(self):
        if self.quick_log:
            logs = self.quick_log
        else:
            if is_main_thread():
                logs = self.logs
            else:
                logs = self.thread_logs.get(current_thread_id())
        return logs

    def empty_logs(self, logs=None):
        if self.quick_log:
            self.quick_log = []
        else:
            if is_main_thread():
                self.logs = []
            else:
                tid = current_thread_id()
                if logs and self.thread_logs.get(tid):
                    del self.thread_logs[tid]

    @classmethod
    def add_quick_log(cls, content=''):
        self = cls()
        with self._lock:
            self.quick_log.append(content)
        return self

    def notification(self, title, content=''):
        pass
