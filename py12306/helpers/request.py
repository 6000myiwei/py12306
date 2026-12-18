import requests
from requests.adapters import HTTPAdapter
from requests.exceptions import RequestException

from py12306.helpers.func import expand_class

requests.packages.urllib3.disable_warnings()

DEFAULT_USER_AGENT = (
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) '
    'AppleWebKit/537.36 (KHTML, like Gecko) '
    'Chrome/130.0.0.0 Safari/537.36'
)


class Request(requests.Session):
    """
    请求处理类（基于标准 requests.Session，启用连接池与 Keep-Alive）
    """

    def __init__(self, pool_connections=16, pool_maxsize=32):
        super().__init__()
        adapter = HTTPAdapter(
            pool_connections=pool_connections,
            pool_maxsize=pool_maxsize,
            max_retries=0,
        )
        self.mount('https://', adapter)
        self.mount('http://', adapter)
        self.headers.update({
            'User-Agent': DEFAULT_USER_AGENT,
            'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
            'Connection': 'keep-alive',
        })
        self.hooks['response'] = [self._wrap_response]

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

    def request(self, *args, **kwargs):  # 拦截网络异常并返回安全的 Response
        try:
            if 'timeout' not in kwargs:
                from py12306.config import Config
                kwargs['timeout'] = Config().TIME_OUT_OF_REQUEST
            response = super().request(*args, **kwargs)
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
        from py12306.helpers.api import HOST_URL_OF_12306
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
