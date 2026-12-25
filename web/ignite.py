"""經 Ignite 登入（OpenID Connect）。

Ignite 係幾個網站共用嘅登入服務（OIDC provider）。`src/config.json` 嘅 `ignite` 四項
（issuer / client_id / client_secret / redirect_uri）填齊之後，呢個網站唔再自己驗密碼：登入頁
得返一個掣，撳咗去 Ignite 入密碼同雙重認證，返到 /auth/callback 驗完 ID token 就開 Django session。
四項未填齊就同以前一樣用本機密碼登入（邊條路由邊個接，睇 planehistory/urls.py）。

流程全部交畀 Authlib：authorization code + PKCE（S256），每次登入新嘅 state 同 nonce，
token endpoint 用 client_secret_basic；ID token 用 Ignite 嘅 JWKS 驗簽名，再驗 iss / aud / exp / nonce。
state、nonce 同 PKCE verifier 喺去 Ignite 嗰段時間放喺一個簽名嘅 cookie（睇 `_Flow`），唔入 DB；
驗完身份、開 Django session 嗰陣先第一次寫 django_session。

邊個入得：ID token 嘅 `role` 要喺 `ignite.allowed_roles`（預設淨係 admin）。呢個網站登入咗就等於
擁有人（見到接收機座標、改得推送規則），所以預設唔放普通帳戶入嚟。登記 client 嗰陣加
`--allowed-role admin` 嘅話 Ignite 已經擋咗一次，呢度照樣再驗。

認人淨係用 `sub`（email 會改）：第一次登入開一個 Django user，username 係 `ignite-<sub>`，冇密碼；
admin 係 staff + superuser（入到 /admin/），每次登入都照 Ignite 而家嘅角色更新。

登出只係完咗呢個網站嘅 session，Ignite 嗰邊照舊登入緊。Ignite 未有 back-channel logout：
喺 Ignite 停用一個帳戶，呢邊要等 session 過期先生效（想即刻就喺 /admin/ 停用嗰個 user）。

失敗一律帶住固定代碼（`?auth_error=`）返登入頁，頁面唔會顯示由 URL 嚟嘅文字。
設定喺啟動嗰陣讀一次，改完 config.json 要重啟 web。

Authlib 同 requests 喺用到嗰陣先 import：連埋 cryptography 要成 0.2 秒，而 URLconf 會 import 呢個
module，即係每分鐘行嘅 management command 都會食到；真正用到嘅得 web 嘅登入 request。
"""

import logging
import re
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib.auth import REDIRECT_FIELD_NAME, authenticate, login
from django.contrib.auth.backends import RemoteUserBackend
from django.contrib.auth.views import redirect_to_login
from django.core import checks, signing
from django.http import Http404, HttpResponseRedirect
from django.shortcuts import resolve_url
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext_lazy as _
from django.views import View
from django.views.decorators.cache import never_cache
from django.views.generic import TemplateView

from .clientip import client_ip

logger = logging.getLogger(__name__)

# `role` 用嚟決定入唔入得同係咪 staff；email 冇用到，所以唔問
SCOPE = 'openid role'
ADMIN_ROLE = 'admin'
USERNAME_PREFIX = 'ignite-'
# Ignite 嘅 sub 係 UUID；其他樣嘅值一律唔收，唔會變成奇怪嘅 username
SUB_RE = re.compile(r'[A-Za-z0-9._~-]{1,100}\Z')
REQUIRED_SETTINGS = ('issuer', 'client_id', 'client_secret', 'redirect_uri')
# （連線, 讀取）秒：Ignite 冇回應都唔好拖住個 request 太耐
HTTP_TIMEOUT = (3.05, 6)
# 登入途中嘅資料放喺呢個 cookie（睇 `_Flow`）。名唔用 `ignite_` 開頭：嗰啲係 Ignite 自己嘅 cookie。
# 時限 = 由撳掣到喺 Ignite 入完密碼同雙重認證返嚟最多幾耐，同 Authlib 個 state 嘅時限一樣（一個鐘）
FLOW_COOKIE = 'signin_flow'
FLOW_PATH = '/auth/'
FLOW_SALT = 'web.ignite.flow'
FLOW_MAX_AGE = 3600
NEXT_KEY = 'next'
NEXT_MAX_LENGTH = 500      # 太長嘅 next 唔記（cookie 有 4 KB 上限），登入完去首頁
ERROR_PARAM = 'auth_error'
ERROR_MESSAGES = {
    'unavailable': _('Could not reach Ignite. Please try again in a moment.'),
    'access_denied': _('Sign-in was cancelled, or this account is not allowed to sign in to this site.'),
    'forbidden': _('This account is not allowed to sign in to this site.'),
    'failed': _('Sign-in failed. Please try again.'),
}

_clients = {}


def enabled():
    return bool(getattr(settings, 'IGNITE_ENABLED', False))


def get_client():
    """呢個 Ignite 嘅 Authlib client。discovery 同 JWKS 第一次用先攞，之後留喺 client 度。"""
    cfg = settings.IGNITE
    key = (cfg['issuer'], cfg['client_id'], cfg['client_secret'])
    client = _clients.get(key)
    if client is None:
        from authlib.integrations.django_client import OAuth
        client = _clients[key] = OAuth().register(
            name='ignite',
            server_metadata_url=f"{cfg['issuer']}/.well-known/openid-configuration",
            client_id=cfg['client_id'],
            client_secret=cfg['client_secret'],
            client_kwargs={
                'scope': SCOPE,
                'code_challenge_method': 'S256',
                'default_timeout': HTTP_TIMEOUT,
                # 唔讀系統 proxy 設定（同 src/notifier.py 一樣直連）：macOS 讀系統 proxy 要經
                # _scproxy，喺 gunicorn fork 出嚟嘅 worker 入面會死
                'trust_env': False,
            },
        )
    return client


class IgniteBackend(RemoteUserBackend):
    """Ignite 驗完身份之後，用 `sub` 搵返（第一次就開）對應嘅 Django user。

    收嘅係驗證過嘅 ID token claims（`authenticate(request, ignite_claims=...)`），唔係用戶名同密碼，
    所以任何密碼登入都唔會行到呢度。
    """

    def authenticate(self, request, ignite_claims=None):
        claims = ignite_claims or {}
        sub, role = claims.get('sub'), claims.get('role')
        if not isinstance(sub, str) or not SUB_RE.match(sub):
            return None
        # 唔夠角色就喺呢度停：唔會為入唔到嘅帳戶開 user
        if not isinstance(role, str) or role not in settings.IGNITE['allowed_roles']:
            return None
        self.role = role
        return super().authenticate(request, remote_user=sub)

    def clean_username(self, username):
        return USERNAME_PREFIX + username

    def configure_user(self, request, user, created=True):
        is_admin = self.role == ADMIN_ROLE
        changed = []
        if created:
            user.set_unusable_password()
            changed.append('password')
        for field in ('is_staff', 'is_superuser'):
            if getattr(user, field) != is_admin:
                setattr(user, field, is_admin)
                changed.append(field)
        if changed:
            user.save(update_fields=changed)
        return user


def _safe_next(request, url):
    """登入完返去邊：淨係收呢個網站自己嘅路徑。"""
    if url and url_has_allowed_host_and_scheme(
            url, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
        return url
    return ''


def _back_to_login(reason):
    return HttpResponseRedirect(f'{resolve_url(settings.LOGIN_URL)}?{ERROR_PARAM}={reason}')


@method_decorator(never_cache, name='dispatch')
class LoginPageView(TemplateView):
    """登入頁（Ignite 版）：一個去 Ignite 嘅掣，同埋上次失敗嘅原因。"""
    template_name = 'registration/login.html'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        registered = urlsplit(settings.IGNITE['redirect_uri'])
        ctx['ignite'] = True
        ctx['next'] = _safe_next(self.request, self.request.GET.get(REDIRECT_FIELD_NAME, ''))
        ctx['auth_error'] = ERROR_MESSAGES.get(self.request.GET.get(ERROR_PARAM, ''))
        # Ignite 淨係肯送人返登記咗嗰個網址；用第二個名（例如 LAN IP）開嘅話登入唔到，指返去正確嗰個
        if self.request.get_host().lower() != registered.netloc.lower():
            ctx['registered_host'] = registered.netloc
            ctx['registered_login_url'] = f'{registered.scheme}://{registered.netloc}{reverse("login")}'
        return ctx


class _Flow:
    """一次登入途中嘅資料：Authlib 嘅 state / nonce / PKCE verifier，同埋登入完去邊。

    放喺一個簽名、HttpOnly、一個鐘過期嘅 cookie，唔放 Django session：session 喺 DB，放嗰度嘅話
    未登入嘅人每撳一次登入掣就多一行 django_session，任何人都可以不停撳。用 cookie 就未登入完全唔寫 DB。
    cookie 淨係簽名、冇加密：入面嘅嘢本身就係呢個 browser 自己嗰次登入嘅，畀佢睇到冇所謂，改就改唔到。
    一個 browser 同一時間得一個登入進行中：再撳一次掣，之前嗰次就作廢。

    Authlib 淨係用到 request 嘅 session / method / GET / POST，所以呢個 object 可以直接當 request 畀佢。
    """

    def __init__(self, request, fresh=False):
        self.method, self.GET, self.POST = request.method, request.GET, request.POST
        self.session = {}
        raw = request.COOKIES.get(FLOW_COOKIE)
        if raw and not fresh:
            try:
                data = signing.loads(raw, salt=FLOW_SALT, max_age=FLOW_MAX_AGE)
            except signing.BadSignature:      # 俾人改過，或者過咗時限（SignatureExpired 都係佢）
                data = None
            if isinstance(data, dict):
                self.session = data

    def save(self, request, response):
        response.set_cookie(
            FLOW_COOKIE, signing.dumps(self.session, salt=FLOW_SALT, compress=True),
            max_age=FLOW_MAX_AGE, path=FLOW_PATH, httponly=True, samesite='Lax',
            secure=request.is_secure())

    @staticmethod
    def discard(response):
        response.delete_cookie(FLOW_COOKIE, path=FLOW_PATH, samesite='Lax')


@method_decorator(never_cache, name='dispatch')
class StartView(View):
    """送個 browser 去 Ignite。淨係收 POST（有 CSRF），爬蟲撞唔到；唔寫 DB、唔開 session。"""
    http_method_names = ['post']

    def post(self, request):
        if not enabled():
            raise Http404
        import requests
        from authlib.common.errors import AuthlibBaseError
        flow = _Flow(request, fresh=True)
        next_url = _safe_next(request, request.POST.get(REDIRECT_FIELD_NAME, ''))
        if next_url and len(next_url) <= NEXT_MAX_LENGTH:
            flow.session[NEXT_KEY] = next_url
        try:
            response = get_client().authorize_redirect(flow, settings.IGNITE['redirect_uri'])
        except (AuthlibBaseError, requests.RequestException, RuntimeError):
            # 連唔到 Ignite，或者佢嘅 discovery 文件用唔到
            logger.exception('開始 Ignite 登入唔成功')
            return _back_to_login('unavailable')
        flow.save(request, response)
        return response


@method_decorator(never_cache, name='dispatch')
class CallbackView(View):
    """由 Ignite 返嚟：換 token、驗 ID token，然後開呢個網站自己嘅 session。"""
    http_method_names = ['get']

    def get(self, request):
        if not enabled():
            raise Http404
        response = self.finish(request, _Flow(request))
        # 成功定失敗都好，呢次登入嘅資料用完即棄
        _Flow.discard(response)
        return response

    def finish(self, request, flow):
        import requests
        from authlib.common.errors import AuthlibBaseError
        cfg = settings.IGNITE
        try:
            token = get_client().authorize_access_token(flow, claims_options={
                'iss': {'essential': True, 'value': cfg['issuer']},
                'aud': {'essential': True, 'value': cfg['client_id']},
            })
        except AuthlibBaseError as exc:
            # access_denied：喺 Ignite 撳咗取消，或者嗰邊唔畀呢個角色入。其他（呢個 browser 冇開始過
            # 或者過咗時限嘅 state、token endpoint 拒絕、ID token 驗唔過）一律當失敗。
            error = str(getattr(exc, 'error', '') or '')[:60]
            logger.warning('Ignite 登入唔成功', extra={
                'error': error, 'detail': str(getattr(exc, 'description', '') or '')[:200],
                'ip': client_ip(request)})
            return _back_to_login('access_denied' if error == 'access_denied' else 'failed')
        except (requests.RequestException, RuntimeError):
            logger.exception('完成 Ignite 登入唔成功')
            return _back_to_login('unavailable')
        # `userinfo` 係 Authlib 驗證過嘅 ID token claims；token 回應冇 id_token 就冇呢個 key
        claims = dict(token.get('userinfo') or {})
        user = authenticate(request, ignite_claims=claims)
        if user is None:
            logger.warning('Ignite 帳戶冇權限登入', extra={
                'role': str(claims.get('role'))[:40], 'ip': client_ip(request)})
            return _back_to_login('forbidden')
        login(request, user)
        next_url = _safe_next(request, str(flow.session.get(NEXT_KEY) or ''))
        return HttpResponseRedirect(next_url or resolve_url(settings.LOGIN_REDIRECT_URL))


def account_redirect(request, *args, **kwargs):
    """改密碼、換恢復碼都喺 Ignite 嘅帳戶頁做。"""
    return HttpResponseRedirect(f"{settings.IGNITE['issuer']}/account")


def admin_login_redirect(request, *args, **kwargs):
    """/admin/login/ → 呢個網站嘅登入頁（admin 自己嗰個密碼表格已經用唔到）。"""
    return redirect_to_login(request.GET.get(REDIRECT_FIELD_NAME) or reverse('admin:index'))


def ignite_or(local_view, ignite_view):
    """Ignite 開咗就用 `ignite_view`，未開就用原本嘅 `local_view`。逐個 request 睇設定。"""
    def view(request, *args, **kwargs):
        return (ignite_view if enabled() else local_view)(request, *args, **kwargs)
    return view


@checks.register
def check_settings(app_configs, **kwargs):
    """`manage.py check`：設定填咗一半、或者 redirect_uri 對唔上，啟動嗰陣講出嚟。"""
    cfg = settings.IGNITE
    missing = [key for key in REQUIRED_SETTINGS if not cfg[key]]
    if len(missing) == len(REQUIRED_SETTINGS):
        return []
    if missing:
        return [checks.Warning(
            f'config.json 嘅 ignite 未填齊（欠 {", ".join(missing)}），Ignite 登入未開，仍然用本機密碼登入。',
            id='web.W001')]
    registered = urlsplit(cfg['redirect_uri'])
    if registered.path != reverse('ignite-callback') or registered.query or registered.fragment:
        return [checks.Warning(
            f'ignite.redirect_uri 嘅路徑要係 {reverse("ignite-callback")}，否則 Ignite 送人返嚟會去錯地方。',
            id='web.W002')]
    return []
