from django.apps import AppConfig


class WebConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'web'

    def ready(self):
        # 登入次數限制：計錯 / 成功清數（睇 web/login_throttle.py）
        from django.contrib.auth.signals import user_logged_in, user_login_failed

        from . import login_throttle
        user_login_failed.connect(login_throttle.on_login_failed,
                                  dispatch_uid='web.login_throttle.failed')
        user_logged_in.connect(login_throttle.on_logged_in,
                               dispatch_uid='web.login_throttle.logged_in')
