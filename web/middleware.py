"""Legacy lang cookie 橋接。

site 嘅 lang switch 制（同 lang_code context processor）以 `lang` cookie
（jp/hk/en）為準；Django LocaleMiddleware / {% trans %} 就睇 `django_language`。
兩個 cookie 任何一邊甩咗或者唔同步（舊 browser 狀態、其中一個先過期），
就會出「制著一種語言、內文另一種」。

呢個 middleware 喺 LocaleMiddleware 之前行：`lang` cookie 存在而有效，
就**無條件**將佢映射做當次 request 嘅 django_language——`lang` 係唯一
權威，兩個 cookie 永遠唔會各自為政。冇 `lang` 先輪到 django_language /
Accept-Language（lang_code context processor 嗰邊都係同一優先次序）。
"""

from django.conf import settings
from django.http import HttpResponse, HttpResponsePermanentRedirect


LANG_TO_DJANGO = {'jp': 'ja', 'hk': 'zh-hant', 'en': 'en'}


class AircraftGooglebotBlockMiddleware:
    """阻止 Googlebot 展開逐架 aircraft 頁同連帶嘅重 API request。"""

    BLOCKED_PREFIXES = ('/aircraft', '/api/aircraft', '/api/photo')

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user_agent = request.META.get('HTTP_USER_AGENT', '').lower()
        if ('googlebot' in user_agent
                and request.path.startswith(self.BLOCKED_PREFIXES)):
            response = HttpResponse(status=403)
            response['X-Robots-Tag'] = 'noindex, nofollow'
            return response
        return self.get_response(request)


class ProxyHttpsRedirectMiddleware:
    """經反向代理入嚟、而訪客用緊 http → 301 去 https（settings.HTTPS_REDIRECT 開咗先做）。

    唔用 SECURE_SSL_REDIRECT：嗰個見到唔係 https 就轉，LAN 直連同本機 healthcheck
    （http://127.0.0.1:8765）都會中。呢度淨係睇代理個 header（SECURE_PROXY_SSL_HEADER）：
    有出現而唔係 https 嗰個值先轉；完全冇個 header 即係直連，照常服務。
    """

    def __init__(self, get_response):
        self.get_response = get_response
        self.enabled = settings.HTTPS_REDIRECT
        self.header, self.secure_value = settings.SECURE_PROXY_SSL_HEADER

    def __call__(self, request):
        if self.enabled:
            value = request.META.get(self.header)
            # 同 Django 嘅 request.is_secure() 一樣：有幾個值就睇第一個
            if value is not None and value.split(',', 1)[0].strip() != self.secure_value:
                return HttpResponsePermanentRedirect(
                    f'https://{request.get_host()}{request.get_full_path()}')
        return self.get_response(request)


class SecureCookieMiddleware:
    """HTTPS request 發出嘅 cookie 一律加 Secure，唔會再喺 http 度傳出去。

    唔用 SESSION_COOKIE_SECURE / CSRF_COOKIE_SECURE：嗰兩個係一刀切，LAN 直連
    （http://<LAN IP>:8765）就會登入唔到。呢度睇返每個 request 係咪 https
    （反向代理個 header，SECURE_PROXY_SSL_HEADER），http 嗰邊照舊。

    要排喺 SessionMiddleware / CsrfViewMiddleware 前面，response 返出嚟嗰陣先見到佢哋 set 嘅 cookie。
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if request.is_secure():
            for morsel in response.cookies.values():
                morsel['secure'] = True
        return response


class LegacyLangCookieMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        mapped = LANG_TO_DJANGO.get(request.COOKIES.get('lang', ''))
        if mapped:
            request.COOKIES['django_language'] = mapped
        return self.get_response(request)
