from django.apps import AppConfig


class WebConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'web'

    def ready(self):
        from django.conf import settings
        from django.contrib.auth.signals import user_logged_in, user_login_failed

        # 登記 Ignite 登入設定嘅 system check（設定填咗一半之類，manage.py check 會講）
        from . import ignite, login_throttle  # noqa: F401

        # 登入次數限制：計錯 / 成功清數（睇 web/login_throttle.py）。淨係本機密碼登入先用到；
        # 經 Ignite 登入嘅話呢度冇密碼可以撞，撞密碼嘅防護喺 Ignite 嗰邊，所以唔駁。
        if not settings.IGNITE_ENABLED:
            user_login_failed.connect(login_throttle.on_login_failed,
                                      dispatch_uid='web.login_throttle.failed')
            user_logged_in.connect(login_throttle.on_logged_in,
                                   dispatch_uid='web.login_throttle.logged_in')
