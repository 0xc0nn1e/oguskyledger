"""Top-level URL routing。

`/admin/` → Django admin
`/api/`   → DRF viewsets + custom endpoints（`api` app）
`/accounts/` → Django built-in auth views（login / logout / password change；冇 password reset）
`/i18n/`  → Django built-in `set_language` view
其餘 → web app (home / stats / details / map / coverage / aircraft / about)
"""

from django.contrib import admin
from django.contrib.auth import views as auth_views
from django.urls import include, path
from django.views.generic import TemplateView
from django.views.i18n import JavaScriptCatalog

from web.login_throttle import ThrottledAdminAuthenticationForm, ThrottledAuthenticationForm

# admin 登入頁都要話畀人知「鎖住咗，等幾耐」（鎖本身喺 auth backend 做，呢度只係換錯誤訊息）
admin.site.login_form = ThrottledAdminAuthenticationForm

urlpatterns = [
    # 搜尋引擎唔需要逐架 render 動態 aircraft 頁；避免 crawler 連帶打多個重 DB API。
    path('robots.txt', TemplateView.as_view(template_name='robots.txt', content_type='text/plain'), name='robots'),
    path('admin/', admin.site.urls),
    path('api/', include('api.urls')),
    # 逐條寫，唔用 include('django.contrib.auth.urls')：嗰個會連 password_reset 四頁都開埋 ——
    # 公開、會試寄 email（呢度冇設 email），多咗個冇人用嘅入口。唔記得密碼用 manage.py changepassword。
    path('accounts/login/',
         auth_views.LoginView.as_view(authentication_form=ThrottledAuthenticationForm), name='login'),
    path('accounts/logout/', auth_views.LogoutView.as_view(), name='logout'),
    path('accounts/password_change/', auth_views.PasswordChangeView.as_view(), name='password_change'),
    path('accounts/password_change/done/', auth_views.PasswordChangeDoneView.as_view(),
         name='password_change_done'),
    path('i18n/', include('django.conf.urls.i18n')),
    # JS i18n catalog：browser 由呢度攞 gettext() function + msgstr table。
    # 對應當前 request 嘅 `django_language` cookie / Accept-Language 自動揀 lang。
    path('jsi18n/', JavaScriptCatalog.as_view(), name='javascript-catalog'),
    # PWA service worker：要喺 root（/sw.js）serve 先 control 到全站 scope。
    path('sw.js', TemplateView.as_view(template_name='sw.js', content_type='application/javascript'), name='sw'),
    # PWA manifest：經 Django route serve 確保 application/manifest+json（whitenoise 會出 octet-stream）。
    path('manifest.webmanifest', TemplateView.as_view(template_name='manifest.webmanifest', content_type='application/manifest+json'), name='manifest'),
    path('', include('web.urls')),
]
