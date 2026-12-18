import re
import requests
from requests.exceptions import RequestException

from py12306.helpers.api import BASE_URL_OF_12306, HOST_URL_OF_12306
from py12306.helpers.fast_endpoint import PinnedHTTPAdapter
from py12306.helpers.func import expand_class

requests.packages.urllib3.disable_warnings()

DEFAULT_USER_AGENT = (
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) '
    'AppleWebKit/537.36 (KHTML, like Gecko) '
    'Chrome/130.0.0.0 Safari/537.36'
)

_DOCUMENT_PATHS = (
    '/otn/leftTicket/init',
    '/otn/confirmPassenger/initDc',
    '/otn/login/userLogin',
    '/otn/passport',
)

_XHR_PATH_PREFIXES = (
    '/otn/leftTicket/query',
    '/otn/leftTicket/submitOrderRequest',
    '/otn/confirmPassenger/',
    '/otn/login/',
    '/otn/modifyUser/',
    '/otn/uamauthclient',
    '/passport/web/',
)


def _derive_sec_ch_headers(user_agent):
    """根据 User-Agent 自动推导匹配的 sec-ch-ua 与平台头（仅对 Chromium/Chrome/Edge 生效）"""
    ua = str(user_agent or '')
    chrome_match = re.search(r'(?:Chrome|CriOS)/(\d+)', ua)
    if not chrome_match:
        return {}
    major = chrome_match.group(1)
    if 'Mac OS X' in ua or 'Macintosh' in ua:
        platform = '"macOS"'
    elif 'Windows' in ua:
        platform = '"Windows"'
    elif 'Linux' in ua:
        platform = '"Linux"'
    else:
        platform = '"Unknown"'
    return {
        'sec-ch-ua': f'"Chromium";v="{major}", "Google Chrome";v="{major}", "Not?A_Brand";v="99"',
        'sec-ch-ua-mobile': '?0',
        'sec-ch-ua-platform': platform,
    }


def _resolve_user_agent():
    try:
        from py12306.config import Config
        custom_ua = getattr(Config(), 'USER_AGENT', '') or ''
        if custom_ua.strip():
            return custom_ua.strip()
    except Exception:
        pass
    return DEFAULT_USER_AGENT


class Request(requests.Session):
    """
    请求处理类（基于标准 requests.Session，启用连接池、TCP_NODELAY、Keep-Alive、
    标准浏览器请求头及最优官方 IP 绑定）
    """

    def __init__(self, pool_connections=16, pool_maxsize=32):
        super().__init__()
        adapter = PinnedHTTPAdapter(
            target_host=HOST_URL_OF_12306,
            pool_connections=pool_connections,
            pool_maxsize=pool_maxsize,
            max_retries=0,
        )
        self.mount('https://', adapter)
        self.mount('http://', adapter)

        ua = _resolve_user_agent()
        base_headers = {
            'User-Agent': ua,
            'Accept': 'application/json, text/javascript, */*; q=0.01',
            'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
            'Accept-Encoding': 'gzip, deflate',
            'Connection': 'keep-alive',
        }
        base_headers.update(_derive_sec_ch_headers(ua))
        self.headers.update(base_headers)
        self.hooks['response'] = [self._wrap_response]

    def _enrich_12306_headers(self, method, url, kwargs):
        """为 12306 接口自动补全符合浏览器语义的 Sec-Fetch / XHR / Origin 头，不覆盖调用方显式传入的头"""
        if not isinstance(url, str) or HOST_URL_OF_12306 not in url:
            return
        headers = dict(kwargs.get('headers') or {})
        lower_keys = {k.lower() for k in headers}
        method_upper = str(method or 'GET').upper()

        is_document = any(path in url for path in _DOCUMENT_PATHS)
        is_xhr = (not is_document) and any(prefix in url for prefix in _XHR_PATH_PREFIXES)

        if is_document:
            if 'accept' not in lower_keys:
                headers['Accept'] = 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8'
            if 'sec-fetch-site' not in lower_keys:
                headers['Sec-Fetch-Site'] = 'same-origin'
            if 'sec-fetch-mode' not in lower_keys:
                headers['Sec-Fetch-Mode'] = 'navigate'
            if 'sec-fetch-dest' not in lower_keys:
                headers['Sec-Fetch-Dest'] = 'document'
        elif is_xhr:
            if 'x-requested-with' not in lower_keys:
                headers['X-Requested-With'] = 'XMLHttpRequest'
            if 'sec-fetch-site' not in lower_keys:
                headers['Sec-Fetch-Site'] = 'same-origin'
            if 'sec-fetch-mode' not in lower_keys:
                headers['Sec-Fetch-Mode'] = 'cors'
            if 'sec-fetch-dest' not in lower_keys:
                headers['Sec-Fetch-Dest'] = 'empty'

        if method_upper == 'POST' and 'origin' not in lower_keys:
            headers['Origin'] = BASE_URL_OF_12306

        if headers:
            kwargs['headers'] = headers

    def save_to_file(self, url, path):
        response = self.get(url, stream=True)
        with open(path, 'wb') as f:
            for chunk in response.iter_content(chunk_size=1024):
                f.write(chunk)
        return response

    def add_response_hook(self, hook):
        hooks = self.hooks['response']
        if not isinstance(hooks, list):
            hooks = [hooks]
        hooks.append(hook)
        self.hooks['response'] = hooks
        return self

    @staticmethod
    def _wrap_response(response, *args, **kwargs):
        if not hasattr(response, 'old_json'):
            expand_class(response, 'json', Request.json)
        return response

    def json(self, default=None):
        """
        重写 json 方法，返回支持点号路径访问的 Dict，并安全拦截解析异常
        """
        from py12306.app import Dict
        if default is None:
            default = {}
        try:
            result = self.old_json()
            if isinstance(result, dict):
                return Dict(result)
            return result
        except Exception:
            return Dict(default)

    def request(self, method, url, *args, **kwargs):  # 拦截网络异常并返回安全的 Response
        try:
            if 'timeout' not in kwargs:
                from py12306.config import Config
                kwargs['timeout'] = Config().TIME_OUT_OF_REQUEST
            self._enrich_12306_headers(method, url, kwargs)
            response = super().request(method, url, *args, **kwargs)
            return self._wrap_response(response)
        except RequestException as e:
            from py12306.log.common_log import CommonLog
            if e.response is not None:
                response = e.response
            else:
                response = requests.Response()
                response.status_code = 0
                response._content = b''
            self._wrap_response(response)
            response.reason = response.reason if response.reason else str(e) or CommonLog.MESSAGE_RESPONSE_EMPTY_ERROR
            return response

    def cdn_request(self, url: str, cdn=None, method='GET', **kwargs):
        from py12306.helpers.cdn import Cdn
        if not cdn:
            cdn = Cdn.get_cdn()
        if not cdn:
            return self.request(method, url, **kwargs)
        url = url.replace(HOST_URL_OF_12306, cdn)
        headers = dict(kwargs.pop('headers', None) or {})
        headers['Host'] = HOST_URL_OF_12306
        return self.request(method, url, headers=headers, verify=False, **kwargs)

    def dump_cookies(self):
        cookies = []
        for _, item in self.cookies._cookies.items():
            for _, urls in item.items():
                for _, cookie in urls.items():
                    from http.cookiejar import Cookie
                    assert isinstance(cookie, Cookie)
                    if cookie.domain:
                        cookies.append({
                            'name': cookie.name,
                            'value': cookie.value,
                            'url': 'https://' + cookie.domain + cookie.path,
                        })
        return cookies
