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
    _file_handle = None
    _file_handle_path = None

    @classmethod
    def _get_log_file_handle(cls):
        log_path = Config().OUT_PUT_LOG_TO_FILE_PATH
        with BaseLog._lock:
            if (
                BaseLog._file_handle is not None
                and not BaseLog._file_handle.closed
                and BaseLog._file_handle_path == log_path
            ):
                return BaseLog._file_handle
            if BaseLog._file_handle is not None and not BaseLog._file_handle.closed:
                try:
                    BaseLog._file_handle.close()
                except Exception:
                    pass
            BaseLog._file_handle = open(log_path, 'a', encoding='utf-8')
            BaseLog._file_handle_path = log_path
            return BaseLog._file_handle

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

        out_file = file
        if out_file is None and Config().OUT_PUT_LOG_TO_FILE_ENABLED and not Const.IS_TEST:
            out_file = cls._get_log_file_handle()
        if not out_file:
            out_file = None

        if publish and is_quick and Config().is_cluster_enabled() and Cluster().is_ready:
            f = io.StringIO()
            with redirect_stdout(f):
                print(*logs, sep=sep, end='' if end == '\n' else end)
            out = f.getvalue()
            Cluster().publish_log_message(out)
        else:
            with cls._lock:
                print(*logs, sep=sep, end=end, file=out_file, flush=True)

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
