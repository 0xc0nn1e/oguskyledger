"""登入錯得太多就暫時鎖：/accounts/login/、/admin/login/ 都經 authenticate()，一齊管。

兩個計數（固定時間窗，由窗內第一次錯開始計）：
- 每個 IP：15 分鐘內錯 10 次 → 嗰個 IP 鎖到時間窗完。
- 每個用戶名（唔理邊個 IP）：1 個鐘內錯 20 次 → 嗰個用戶名鎖到時間窗完，擋住換 IP 逐個試。
  由屋企網絡直連嘅 request 唔受呢個鎖影響（只受 IP 嗰個），所以外面有人特登撞爆你個用戶名，
  你返到屋企直連（http://<呢部機 LAN IP>:8765）照樣登入到。

鎖住期間嘅嘗試唔計入次數，所以鎖一定會喺時間窗完結時解開，唔會俾人不停撞而無限期延長。
登入成功會清走嗰個 IP 同用戶名嘅計數。即刻解鎖：`manage.py unlock_login`。

計數放喺 `login-throttle` cache（production 係 data/login-throttle/ 嘅檔案 cache，
gunicorn 幾個 worker 共用，重啟都仲喺度）。

接線：settings.AUTHENTICATION_BACKENDS 第一個係 LoginThrottleBackend（鎖住就即刻拒絕，
唔會去到驗密碼）；web.apps.WebConfig.ready() 駁 signal 計錯同清數。
"""

import hashlib
import logging
import math
import time

from django.contrib.admin.forms import AdminAuthenticationForm
from django.contrib.auth.backends import BaseBackend
from django.contrib.auth.forms import AuthenticationForm
from django.core.cache import caches
from django.core.exceptions import PermissionDenied, ValidationError
from django.utils.translation import gettext

from .clientip import client_ip, client_net, is_direct_lan

logger = logging.getLogger(__name__)

CACHE_ALIAS = 'login-throttle'
IP_LIMIT, IP_WINDOW = 10, 15 * 60
USER_LIMIT, USER_WINDOW = 20, 60 * 60


def _cache():
    return caches[CACHE_ALIAS]


def _ip_key(request):
    ip = client_net(request) if request is not None else ''
    return f'ip:{ip}' if ip else None


def _user_key(username):
    name = (username or '').strip().lower()
    if not name:
        return None
    # 唔將用戶名（可能係打錯位嘅密碼）原文寫入 cache key
    return 'user:' + hashlib.sha256(name.encode('utf-8')).hexdigest()


def _remaining(key, limit, window, now):
    """呢個 key 仲要鎖幾耐（秒）；未到上限回 0。"""
    if not key:
        return 0
    entry = _cache().get(key)
    if not entry:
        return 0
    count, started = entry
    left = started + window - now
    return math.ceil(left) if count >= limit and left > 0 else 0


def _add_failure(key, window, now):
    if not key:
        return 0
    entry = _cache().get(key)
    if not entry or now - entry[1] >= window:
        entry = (0, now)
    entry = (entry[0] + 1, entry[1])
    _cache().set(key, entry, timeout=max(1, math.ceil(entry[1] + window - now)))
    return entry[0]


def locked_seconds(request, username, now=None):
    """呢個 request / 用戶名而家要等幾多秒先可以再試；可以試就回 0。"""
    now = time.time() if now is None else now
    wait = _remaining(_ip_key(request), IP_LIMIT, IP_WINDOW, now)
    if request is None or not is_direct_lan(request):
        wait = max(wait, _remaining(_user_key(username), USER_LIMIT, USER_WINDOW, now))
    return wait


def record_failure(request, username, now=None):
    now = time.time() if now is None else now
    ip_count = _add_failure(_ip_key(request), IP_WINDOW, now)
    user_count = _add_failure(_user_key(username), USER_WINDOW, now)
    if ip_count == IP_LIMIT or user_count == USER_LIMIT:
        logger.warning('登入錯太多次，暫時鎖住', extra={
            'ip': client_ip(request) if request is not None else None,
            'ip_failures': ip_count, 'user_failures': user_count})


def reset(request, username):
    keys = [k for k in (_ip_key(request), _user_key(username)) if k]
    if keys:
        _cache().delete_many(keys)


class LoginThrottleBackend(BaseBackend):
    """排第一個：鎖住就 raise PermissionDenied（Django 即刻當登入失敗，唔再問後面嘅 backend）。"""

    def authenticate(self, request, username=None, password=None, **kwargs):
        wait = locked_seconds(request, username)
        if wait:
            if request is not None:
                request.login_throttle_wait = wait
            raise PermissionDenied
        return None


def on_login_failed(sender, credentials, request=None, **kwargs):
    # 鎖住期間嘅嘗試唔計（原因睇 module docstring）
    if request is not None and getattr(request, 'login_throttle_wait', 0):
        return
    record_failure(request, (credentials or {}).get('username'))


def on_logged_in(sender, request, user, **kwargs):
    reset(request, user.get_username())


class _ThrottleMessageMixin:
    """鎖住嗰陣話畀人知要等幾耐，唔好出「用戶名或密碼錯」誤導人繼續試。"""

    def get_invalid_login_error(self):
        wait = getattr(self.request, 'login_throttle_wait', 0)
        if wait:
            return ValidationError(
                gettext('Too many failed sign-in attempts. Try again in %(minutes)d min.'),
                code='throttled', params={'minutes': max(1, math.ceil(wait / 60))})
        return super().get_invalid_login_error()


class ThrottledAuthenticationForm(_ThrottleMessageMixin, AuthenticationForm):
    pass


class ThrottledAdminAuthenticationForm(_ThrottleMessageMixin, AdminAuthenticationForm):
    pass
