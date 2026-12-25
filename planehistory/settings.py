"""
Django settings for planehistory project.

Plane-history ADS-B 接收記錄器（learning Django project）。
所有 secret 集中喺 src/config.json：mysql / push / receiver info
+ django block（SECRET_KEY / DEBUG / ALLOWED_HOSTS）。
"""

import json
import os
from pathlib import Path

import pymysql

# Django 預設 mysqlclient driver；用 PyMySQL 取代避免裝 mysql-connector C ext
pymysql.install_as_MySQLdb()

BASE_DIR = Path(__file__).resolve().parent.parent

with open(BASE_DIR / 'src' / 'config.json', encoding='utf-8') as _f:
    PLANE_HISTORY = json.load(_f)

_django = PLANE_HISTORY['django']
SECRET_KEY = _django['secret_key']
DEBUG = bool(_django.get('debug', False))
ALLOWED_HOSTS = list(_django.get('allowed_hosts', ['127.0.0.1', 'localhost']))

# 經 HTTPS reverse proxy 入嚟：Django 收到嘅係 plain HTTP，
# 1) browser Origin（https://…）要喺 trusted origins 入面，否則 POST 全部 CSRF 403
# 2) proxy 用一個 header 話畀 Django 知訪客係咪用 https，Django 先當 request 係 secure
# 注意：呢個 header 信任有前提——gunicorn bind 0.0.0.0，LAN 上直連可以偽造；
# 單機 home LAN 接受呢個風險，公網一定要經 proxy 先掂到 Django
CSRF_TRUSTED_ORIGINS = list(_django.get('csrf_trusted_origins', []))
# 邊個 header、咩值代表「訪客用 https」（config.json `django.secure_proxy_header`）。
# 預設係常見嘅 X-Forwarded-Proto: https。經 Cloudflare 而 Cloudflare 去源站嗰段係 http 嘅話，
# 源站代理寫嘅 X-Forwarded-Proto 永遠係 http，要改用 Cloudflare 自己嘅
# ["CF-Visitor", "{\"scheme\":\"https\"}"]。
_proxy_header = _django.get('secure_proxy_header') or ['X-Forwarded-Proto', 'https']
SECURE_PROXY_SSL_HEADER = ('HTTP_' + _proxy_header[0].upper().replace('-', '_'), _proxy_header[1])
# 經代理入嚟而訪客用緊 http（上面個 header 有出現，但唔係 https 嗰個值）→ 301 去 https
# （web.middleware.ProxyHttpsRedirectMiddleware）。直連（冇呢個 header：LAN、本機 healthcheck）
# 唔受影響。header 設錯會令所有人不停 redirect，所以預設關，核對過 access log 先開。
HTTPS_REDIRECT = bool(_django.get('https_redirect', False))

# HSTS：淨係 https response 先會帶呢個 header（SecurityMiddleware），LAN 直連嘅 http 唔受影響。
# 0 = 唔出。cookie 嘅 Secure 就由 web.middleware.SecureCookieMiddleware 逐個 request 加。
SECURE_HSTS_SECONDS = int(_django.get('hsts_seconds', 0))

# 訪客真正 IP（登入次數限制、限流用，睇 web/clientip.py）：REMOTE_ADDR 係呢度列明嘅反向代理，
# 先信佢轉交嘅 header。兩樣都要喺 config.json 設；冇設就一律用 REMOTE_ADDR。
TRUSTED_PROXIES = frozenset(_django.get('trusted_proxies', []))
CLIENT_IP_HEADER = ('HTTP_' + _django['client_ip_header'].upper().replace('-', '_')
                    if _django.get('client_ip_header') else '')


INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    # 3rd party
    'rest_framework',
    'django_filters',
    # local apps
    'tracking',
    'enrichment',
    'web',
    'api',
    'notifications',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    # 排喺 whitenoise 前面：static 都一齊轉去 https
    'web.middleware.ProxyHttpsRedirectMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    # robots.txt 之外即時截停已經展開緊 aircraft 頁嘅 Googlebot request。
    'web.middleware.AircraftGooglebotBlockMiddleware',
    # 要喺 Session / Csrf 前面：https 發出嘅 cookie 加 Secure
    'web.middleware.SecureCookieMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    # 要喺 LocaleMiddleware 之前：將 legacy `lang` cookie 補做 django_language
    'web.middleware.LegacyLangCookieMiddleware',
    'django.middleware.locale.LocaleMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'planehistory.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'django.template.context_processors.i18n',
                # 所有 page（包括 django.contrib.auth 嗰啲）都有 lang_code / t_dict_json
                'web.context_processors.lang',
            ],
        },
    },
]

WSGI_APPLICATION = 'planehistory.wsgi.application'


def db_timeouts(web):
    """MySQL socket timeout（秒）。

    Web request 唔可以無限等 MySQL socket：registry / SiteConfig 遇 table lock 或半死
    connection 時，寧願 5 秒內回 optional fallback，都唔好拖到 gunicorn 30 秒 timeout 殺 worker。
    management command（統計 cache、航線匯入、healthcheck）冇呢個限制，慢 query 本身就要
    十幾秒，5 秒 read_timeout 會令佢中途斷線，所以用長 timeout。
    """
    if web:
        return {'connect_timeout': 3, 'read_timeout': 5, 'write_timeout': 5}
    return {'connect_timeout': 3, 'read_timeout': 300, 'write_timeout': 300}


# planehistory/wsgi.py 載入 settings 之前會設 PLANE_HISTORY_WEB=1（即係 gunicorn）
_WEB_PROCESS = os.environ.get('PLANE_HISTORY_WEB') == '1'

# Database：用 src/config.json 入面 mysql block
_mysql = PLANE_HISTORY['mysql']
DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.mysql',
        'NAME': _mysql['database'],
        'USER': _mysql['user'],
        'PASSWORD': _mysql['password'],
        'HOST': _mysql['host'],
        'PORT': str(_mysql['port']),
        # gunicorn 得兩個 sync worker；各自留住一條 MySQL connection，避免 backfill
        # 有負載時每個 web request 都重新做 connect handshake。
        'CONN_MAX_AGE': None,
        'CONN_HEALTH_CHECKS': True,
        # web 用短 timeout、management command 用長 timeout，原因睇 db_timeouts()。
        # 背景 ingest 嘅 src/*.py 唔經 Django，用 src/db.py。
        'OPTIONS': {
            'charset': 'utf8mb4',
            **db_timeouts(_WEB_PROCESS),
        },
    },
}

# 經 Ignite 登入（OIDC，睇 web/ignite.py）：config.json 嘅 `ignite` 四項填齊先開。
# 開咗之後呢度唔再驗密碼；未填齊就同以前一樣用本機密碼登入。
def _ignite_settings(raw):
    raw = raw or {}
    roles = raw.get('allowed_roles') or ['admin']
    if isinstance(roles, str):
        roles = [roles]
    return {
        # token 入面嘅 issuer 冇尾斜線，多咗一條就驗唔過 `iss`
        'issuer': str(raw.get('issuer') or '').strip().rstrip('/'),
        'client_id': str(raw.get('client_id') or '').strip(),
        'client_secret': str(raw.get('client_secret') or '').strip(),
        # 要同喺 Ignite 登記嗰個 --redirect-uri 一模一樣
        'redirect_uri': str(raw.get('redirect_uri') or '').strip(),
        # 邊啲 Ignite 角色入得嚟。呢個網站登入咗就等於擁有人，所以預設淨係 admin
        'allowed_roles': tuple(str(role).strip() for role in roles),
    }


def _auth_backends(ignite_enabled):
    if ignite_enabled:
        # 冇 ModelBackend：本機密碼一律驗唔到（/accounts/login/、/admin/login/ 都係）
        return ['web.ignite.IgniteBackend']
    # 登入次數限制排第一：鎖住就即刻拒絕，唔會去到 ModelBackend 驗密碼（睇 web/login_throttle.py）
    return [
        'web.login_throttle.LoginThrottleBackend',
        'django.contrib.auth.backends.ModelBackend',
    ]


IGNITE = _ignite_settings(PLANE_HISTORY.get('ignite'))
IGNITE_ENABLED = all(IGNITE[key] for key in ('issuer', 'client_id', 'client_secret', 'redirect_uri'))
AUTHENTICATION_BACKENDS = _auth_backends(IGNITE_ENABLED)

CACHES = {
    # 每個 worker 自己嘅記憶體 cache；而家淨係 DRF 限速（/api/aircraft/track）用，每個訪客兩條 key。
    # 預設上限得 300 條，訪客一多就會將計數踢走。
    'default': {
        'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
        'OPTIONS': {'MAX_ENTRIES': 2000},
    },
    # 登入失敗計數：用檔案 cache，gunicorn 幾個 worker 共用、重啟都仲喺度
    'login-throttle': {
        'BACKEND': 'django.core.cache.backends.filebased.FileBasedCache',
        'LOCATION': str(BASE_DIR / 'data' / 'login-throttle'),
        'TIMEOUT': 3600,
        'OPTIONS': {'MAX_ENTRIES': 20000},
    },
}

AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator'},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]

# i18n / l10n：3 套語言，cookie name 用 Django default `django_language`
LANGUAGE_CODE = 'zh-hant'
TIME_ZONE = 'UTC'   # ingest 寫 UTC ISO；display 時轉 JST
USE_I18N = True
USE_TZ = True

LANGUAGES = [
    ('zh-hant', '繁體中文'),
    ('ja', '日本語'),
    ('en', 'English'),
]
LOCALE_PATHS = [BASE_DIR / 'locale']


# Static files（whitenoise serve）
STATIC_URL = 'static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'
STATICFILES_DIRS = [BASE_DIR / 'static']
# Django 5：一定要用 STORAGES（deprecated STATICFILES_STORAGE 會被 default STORAGES
# 覆蓋 → manifest storage 冇生效，static served 做 unhashed + 長 cache，改完 JS 之後
# 舊 cache 唔 bust，用戶 browser / CDN 食住舊 aircraft.js → 出現空白頁）。
STORAGES = {
    'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
    'staticfiles': {'BACKEND': 'whitenoise.storage.CompressedManifestStaticFilesStorage'},
}

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'


# DRF
REST_FRAMEWORK = {
    'DEFAULT_FILTER_BACKENDS': ['django_filters.rest_framework.DjangoFilterBackend'],
    'DEFAULT_PAGINATION_CLASS': 'rest_framework.pagination.PageNumberPagination',
    'PAGE_SIZE': 100,
    # 淨係認 session cookie。DRF 預設仲有 BasicAuthentication：任何 /api/* 帶
    # `Authorization: Basic` 都會幫手驗密碼，冇 CSRF、冇登入頁嗰啲限制，等於一個無限試密碼嘅入口。
    'DEFAULT_AUTHENTICATION_CLASSES': ['rest_framework.authentication.SessionAuthentication'],
    # 未登入嘅 /api/aircraft/track（api.views.TrackBurstThrottle / TrackDailyThrottle）。
    # 人手睇一架機撳幾個 pass 遠遠掂唔到；成批爬就會撞到。計數喺每個 gunicorn worker 自己嘅
    # 記憶體，兩個 worker 即係實際上限最多係兩倍，夠用。
    'DEFAULT_THROTTLE_RATES': {'track_burst': '60/min', 'track_daily': '2000/day'},
    # Browsable API（瀏覽器開 /api/* 見到嘅 HTML 介面）淨係 DEBUG 先開；
    # prod 一律回 JSON，前端 fetch 本身就係攞 JSON
    'DEFAULT_RENDERER_CLASSES': [
        'rest_framework.renderers.JSONRenderer',
        *(['rest_framework.renderers.BrowsableAPIRenderer'] if DEBUG else []),
    ],
}


# Logging：Django 自己嘅警告 / 錯誤（500 嘅 traceback、CSRF 失敗、登入鎖）寫入
# data/django-app.log，一行一個 JSON。冇呢段嘅話 DEBUG=False 嘅 500 係完全冇記錄。
# django.request 淨係記 ERROR（5xx）：4xx 多數係掃描器，access log 已經有。
# WatchedFileHandler：daily_maintenance 將個檔改名（rotate）之後會自己開返新檔。
LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'formatters': {
        'json': {'()': 'planehistory.jsonlog.JsonLineFormatter'},
    },
    'handlers': {
        'app_file': {
            'class': 'logging.handlers.WatchedFileHandler',
            'filename': str(BASE_DIR / 'data' / 'django-app.log'),
            'formatter': 'json',
            'encoding': 'utf-8',
            'delay': True,
        },
    },
    'loggers': {
        'django': {'handlers': ['app_file'], 'level': 'WARNING', 'propagate': False},
        'django.request': {'level': 'ERROR'},
        **{app: {'handlers': ['app_file'], 'level': 'INFO', 'propagate': False}
           for app in ('api', 'enrichment', 'notifications', 'tracking', 'web')},
    },
}


# Auth：login 跳 `/`（首頁），logout 都跳返首頁
LOGIN_URL = '/accounts/login/'
LOGIN_REDIRECT_URL = '/'
LOGOUT_REDIRECT_URL = '/'
