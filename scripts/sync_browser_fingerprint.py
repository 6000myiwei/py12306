#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
一键同步浏览器 12306 环境指纹（USER_AGENT / uKey 等 BROWSER_COOKIES，兼容旧版 RAIL_DEVICEID）到 env.py。

说明：现版 12306 已逐步下线旧的 HttpZF/GetJS（RAIL_DEVICEID），浏览器正常登录后主要携带
User-Agent 与 uKey / SF_cookie_2 等环境 Cookie。本脚本会自动过滤掉 tk / JSESSIONID 等敏感登录凭证，
仅同步安全、可复用的浏览器指纹与环境参数。

支持以下零依赖同步方式：
1. 剪贴板自动识别（推荐，支持 Chrome / Edge / Safari / Firefox）：
   - 方式 A（Copy as cURL）：在已登录 kyfw.12306.cn 的浏览器 F12 -> Network 任意请求右键 "Copy as cURL"；
   - 方式 B（Console 一行命令）：在已登录 12306 页面 F12 -> Console 执行:
     copy(JSON.stringify({cookie: document.cookie, userAgent: navigator.userAgent}))
   - 然后直接运行本脚本即可一键写入 env.py（运行中的 py12306 会在 5 秒内自动热生效）。
2. 本地 Firefox 免密自动提取（如果曾在 Firefox 登录过 12306，直接运行即可自动读取）。
3. 手动传入 cURL / Cookie / JSON 文本或文件（--input / --file）。
"""
import argparse
import datetime
import glob
import json
import os
import platform
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.parse

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_CONFIG_PATH = os.path.join(PROJECT_ROOT, 'env.py')

CONSOLE_SNIPPET = "copy(JSON.stringify({cookie: document.cookie, userAgent: navigator.userAgent}))"

# 仅同步非敏感的浏览器环境 Cookie（明确排除 tk / uamtk / JSESSIONID 等登录态凭证）
SYNCABLE_BROWSER_COOKIES = (
    'uKey',
    'SF_cookie_2',
    'guidesStatus',
    'highContrastMode',
    'cursorStatus',
)


def _maybe_unquote(value):
    val = str(value or '').strip().strip('"').strip("'")
    if '%' in val:
        val = urllib.parse.unquote(val)
    return val


def _extract_cookie_pair(text, key):
    # 1) key=value 格式（cURL -b / Cookie 请求头 / document.cookie / env.py）
    pattern = rf'(?:^|[;\s,\'"]){re.escape(key)}\s*=\s*([^\s;\'"]+)'
    m = re.search(pattern, text)
    if m:
        return _maybe_unquote(m.group(1))
    # 2) DevTools Application -> Cookies 表格复制的 Tab 分隔行：KEY\t<value>\t...
    tsv_pattern = rf'(?:^|\n)\s*{re.escape(key)}\t+([^\t\r\n]+)'
    m2 = re.search(tsv_pattern, text)
    if m2:
        return _maybe_unquote(m2.group(1))
    return ''


def _extract_user_agent_from_curl(text):
    cleaned = text.replace('^\n', ' ').replace('^"', '"')
    patterns = [
        r"(?:-H|--header)\s+['\"]user-agent\s*:\s*([^'\"]+)['\"]",
        r"(?:-A|--user-agent)\s+['\"]([^'\"]+)['\"]",
    ]
    for pat in patterns:
        m = re.search(pat, cleaned, flags=re.IGNORECASE)
        if m:
            return m.group(1).strip()
    return ''


def parse_fingerprint_text(text):
    """
    从多种格式文本中解析出：
    - RAIL_DEVICEID / RAIL_EXPIRATION（若存在）
    - BROWSER_COOKIES（如 uKey / SF_cookie_2 等非敏感浏览器环境 Cookie）
    - USER_AGENT
    支持格式：
    - JSON: {"cookie": "...", "userAgent": "..."} 或 {"RAIL_DEVICEID": ..., ...}
    - Copy as cURL (Chrome / Safari / Edge / Firefox, bash 或 cmd)
    - 原始 Cookie 头 / document.cookie / DevTools Cookies 表格复制
    """
    raw = str(text or '').strip()
    if not raw:
        return {}

    device_id = ''
    expiration = ''
    user_agent = ''
    cookie_source = raw
    browser_cookies = {}

    # 1) 尝试 JSON 解析
    if raw.startswith('{') and raw.endswith('}'):
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                lower_map = {k.lower(): v for k, v in obj.items()}
                device_id = _maybe_unquote(lower_map.get('rail_deviceid', ''))
                expiration = _maybe_unquote(lower_map.get('rail_expiration', ''))
                user_agent = str(lower_map.get('user_agent') or lower_map.get('useragent') or '').strip()
                cookie_str = str(lower_map.get('cookie') or lower_map.get('cookies') or '')
                if cookie_str:
                    cookie_source = cookie_str
        except Exception:
            pass

    # 2) 提取旧版 RAIL 指纹（如有）与现版非敏感浏览器环境 Cookie（如 uKey）
    if not device_id:
        device_id = _extract_cookie_pair(cookie_source, 'RAIL_DEVICEID')
    if not expiration:
        expiration = _extract_cookie_pair(cookie_source, 'RAIL_EXPIRATION')
    if not user_agent:
        user_agent = _extract_user_agent_from_curl(raw)

    for key in SYNCABLE_BROWSER_COOKIES:
        val = _extract_cookie_pair(cookie_source, key)
        if val:
            browser_cookies[key] = val

    result = {}
    if device_id:
        result['RAIL_DEVICEID'] = device_id
    if expiration:
        result['RAIL_EXPIRATION'] = expiration
    if user_agent:
        result['USER_AGENT'] = user_agent
    if browser_cookies:
        result['BROWSER_COOKIES'] = browser_cookies
    return result


def read_clipboard():
    """跨平台读取系统剪贴板（纯标准库，无第三方依赖）"""
    sys_name = platform.system()
    if sys_name == 'Darwin':
        commands = [['pbpaste']]
    elif sys_name == 'Windows':
        commands = [['powershell', '-NoProfile', '-Command', 'Get-Clipboard']]
    else:
        commands = [
            ['xclip', '-o', '-selection', 'clipboard'],
            ['xsel', '-ob'],
            ['wl-paste'],
        ]
    for cmd in commands:
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=3)
            if proc.returncode == 0 and proc.stdout:
                return proc.stdout
        except Exception:
            continue
    return ''


def _firefox_profile_globs():
    home = os.path.expanduser('~')
    sys_name = platform.system()
    if sys_name == 'Darwin':
        return [os.path.join(home, 'Library', 'Application Support', 'Firefox', 'Profiles', '*', 'cookies.sqlite')]
    if sys_name == 'Windows':
        appdata = os.environ.get('APPDATA', '')
        return [os.path.join(appdata, 'Mozilla', 'Firefox', 'Profiles', '*', 'cookies.sqlite')] if appdata else []
    return [os.path.join(home, '.mozilla', 'firefox', '*', 'cookies.sqlite')]


def extract_from_firefox(profile_paths=None):
    """
    免密只读提取本地 Firefox 中的 12306 浏览器环境 Cookie 与旧版 RAIL 指纹。
    会先复制到临时目录再查询，避免锁定正在运行的 Firefox。
    """
    candidates = list(profile_paths) if profile_paths is not None else []
    if not candidates:
        for pattern in _firefox_profile_globs():
            candidates.extend(glob.glob(pattern))

    wanted_names = ('RAIL_DEVICEID', 'RAIL_EXPIRATION') + SYNCABLE_BROWSER_COOKIES
    placeholders = ','.join(['?'] * len(wanted_names))
    best = {}
    best_score = (-1, -1)

    for db_path in candidates:
        if not os.path.isfile(db_path):
            continue
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_db = os.path.join(tmpdir, 'cookies.sqlite')
            try:
                shutil.copy2(db_path, tmp_db)
                for suffix in ('-wal', '-shm'):
                    wal = db_path + suffix
                    if os.path.isfile(wal):
                        shutil.copy2(wal, tmp_db + suffix)
                conn = sqlite3.connect(tmp_db)
                try:
                    cur = conn.cursor()
                    cur.execute(
                        f"SELECT name, value FROM moz_cookies "
                        f"WHERE host LIKE '%12306.cn' AND name IN ({placeholders})",
                        wanted_names,
                    )
                    rows = dict(cur.fetchall())
                finally:
                    conn.close()

                dev_id = _maybe_unquote(rows.get('RAIL_DEVICEID', ''))
                exp = _maybe_unquote(rows.get('RAIL_EXPIRATION', ''))
                browser_cookies = {
                    k: _maybe_unquote(rows[k]) for k in SYNCABLE_BROWSER_COOKIES if rows.get(k)
                }
                if dev_id or browser_cookies:
                    exp_num = int(exp) if exp.isdigit() else 0
                    score = (1 if dev_id else 0, exp_num if dev_id else len(browser_cookies))
                    if score > best_score:
                        best_score = score
                        best = {}
                        if dev_id:
                            best['RAIL_DEVICEID'] = dev_id
                            best['RAIL_EXPIRATION'] = exp
                        if browser_cookies:
                            best['BROWSER_COOKIES'] = browser_cookies
            except Exception:
                continue
    return best


def format_expiration_status(expiration_str):
    exp = str(expiration_str or '').strip()
    if not exp.isdigit():
        return '未知（未解析到毫秒时间戳）', False
    exp_ts = int(exp) / 1000.0
    dt = datetime.datetime.fromtimestamp(exp_ts)
    remain_sec = exp_ts - time.time()
    if remain_sec <= 0:
        return f'{dt.strftime("%Y-%m-%d %H:%M:%S")}（已过期！）', True
    days = remain_sec / 86400.0
    return f'{dt.strftime("%Y-%m-%d %H:%M:%S")}（剩余约 {days:.1f} 天）', False


def _replace_or_append_env_var(content, key, value_literal):
    pattern = re.compile(rf'^(\s*{re.escape(key)}\s*=\s*).*$', flags=re.MULTILINE)
    if pattern.search(content):
        return pattern.sub(lambda m: f'{m.group(1)}{value_literal}', content, count=1)
    suffix = '' if content.endswith('\n') or not content else '\n'
    return f'{content}{suffix}{key} = {value_literal}\n'


def update_env_file(config_path, device_id='', expiration='', user_agent='', browser_cookies=None, dry_run=False):
    if not os.path.isfile(config_path):
        raise FileNotFoundError(f'未找到配置文件: {config_path}，请先从 env.py.example 复制生成 env.py')

    with open(config_path, 'r', encoding='utf-8') as f:
        original = f.read()

    updated = original
    if device_id:
        updated = _replace_or_append_env_var(updated, 'CACHE_RAIL_ID_ENABLED', '1')
        updated = _replace_or_append_env_var(updated, 'RAIL_EXPIRATION', repr(str(expiration or '')))
        updated = _replace_or_append_env_var(updated, 'RAIL_DEVICEID', repr(str(device_id)))
    if user_agent:
        updated = _replace_or_append_env_var(updated, 'USER_AGENT', repr(str(user_agent)))
    if browser_cookies:
        updated = _replace_or_append_env_var(updated, 'BROWSER_COOKIES', repr(dict(browser_cookies)))

    if not dry_run:
        with open(config_path, 'w', encoding='utf-8') as f:
            f.write(updated)
    return updated


def _has_syncable_data(parsed):
    return bool(parsed.get('RAIL_DEVICEID') or parsed.get('BROWSER_COOKIES') or parsed.get('USER_AGENT'))


def main(argv=None):
    parser = argparse.ArgumentParser(description='一键同步浏览器 12306 指纹与环境参数到 env.py')
    parser.add_argument('-c', '--config', default=DEFAULT_CONFIG_PATH, help='配置文件路径（默认: env.py）')
    parser.add_argument('-p', '--clipboard', action='store_true', help='仅从系统剪贴板读取')
    parser.add_argument('--firefox', action='store_true', help='仅从本地 Firefox 配置文件读取')
    parser.add_argument('--input', dest='raw_input', default='', help='直接传入 cURL / Cookie / JSON 文本')
    parser.add_argument('--file', dest='input_file', default='', help='从文本文件读取 cURL / Cookie / JSON')
    parser.add_argument('--dry-run', action='store_true', help='仅预览解析结果，不写入文件')
    args = parser.parse_args(argv)

    parsed = {}
    source = ''

    if args.raw_input:
        parsed = parse_fingerprint_text(args.raw_input)
        source = '--input 参数'
    elif args.input_file:
        with open(args.input_file, 'r', encoding='utf-8') as f:
            parsed = parse_fingerprint_text(f.read())
        source = f'文件 {args.input_file}'
    elif args.clipboard:
        parsed = parse_fingerprint_text(read_clipboard())
        source = '系统剪贴板'
    elif args.firefox:
        parsed = extract_from_firefox()
        source = '本地 Firefox Cookie 库'
    else:
        clip = read_clipboard()
        parsed = parse_fingerprint_text(clip)
        if _has_syncable_data(parsed):
            source = '系统剪贴板'
        else:
            parsed = extract_from_firefox()
            if _has_syncable_data(parsed):
                source = '本地 Firefox Cookie 库'

    if not _has_syncable_data(parsed) and sys.stdin.isatty() and not (args.clipboard or args.firefox or args.raw_input or args.input_file):
        print('未在剪贴板或 Firefox 中直接检测到 12306 浏览器指纹。请按以下任一方式操作（仅需 5 秒）：')
        print('  方式 A（Copy as cURL）：在已登录 kyfw.12306.cn 的浏览器 F12 -> Network -> 任意 12306 请求右键 "Copy as cURL"')
        print('  方式 B（Console 一行命令）：在已登录 12306 页面 F12 -> Console 粘贴执行：')
        print(f'      {CONSOLE_SNIPPET}')
        print('')
        user_entry = input('复制完成后直接按 [回车] 从剪贴板读取（或直接粘贴内容后回车）：').strip()
        text = user_entry if user_entry else read_clipboard()
        parsed = parse_fingerprint_text(text)
        source = '交互粘贴' if user_entry else '系统剪贴板'

    device_id = parsed.get('RAIL_DEVICEID', '')
    expiration = parsed.get('RAIL_EXPIRATION', '')
    user_agent = parsed.get('USER_AGENT', '')
    browser_cookies = parsed.get('BROWSER_COOKIES') or {}

    if not _has_syncable_data(parsed):
        print('同步失败：未解析到 USER_AGENT、uKey 等浏览器环境 Cookie 或 RAIL_DEVICEID。', file=sys.stderr)
        print('请确认已在浏览器登录过 kyfw.12306.cn，并使用 Copy as cURL 或 Console 一行命令复制完整内容。', file=sys.stderr)
        return 1

    print(f'解析成功（来源：{source}）：')
    if user_agent:
        print(f'  USER_AGENT      = {user_agent}')
    if browser_cookies:
        preview = ', '.join(f'{k}={v[:12]}...' if len(v) > 16 else f'{k}={v}' for k, v in browser_cookies.items())
        print(f'  BROWSER_COOKIES = {{{preview}}}')
    if device_id:
        exp_desc, is_expired = format_expiration_status(expiration)
        print(f'  RAIL_DEVICEID   = {device_id[:16]}...（长度 {len(device_id)}）')
        print(f'  RAIL_EXPIRATION = {expiration} -> {exp_desc}')
        if is_expired:
            print('警告：该 RAIL_EXPIRATION 已过期，建议在浏览器刷新一次 12306 页面后再重新同步！', file=sys.stderr)
    else:
        print('  RAIL_DEVICEID   = (未包含；现版 12306 已下线 HttpZF/GetJS，属正常现象)')

    if args.dry_run:
        print('[dry-run] 未写入配置文件。')
        return 0

    update_env_file(
        args.config,
        device_id=device_id,
        expiration=expiration,
        user_agent=user_agent,
        browser_cookies=browser_cookies,
        dry_run=False,
    )
    print(f'已写入 {args.config}（自动过滤了 tk / JSESSIONID 等敏感登录凭证）。')
    print('提示：如果 py12306 正在后台运行，新浏览器环境 Cookie 会在 5 秒内自动热生效。')
    return 0


if __name__ == '__main__':
    sys.exit(main())
