"""
WSGI config for planehistory project.

It exposes the WSGI callable as a module-level variable named ``application``.

For more information on this file, see
https://docs.djangoproject.com/en/5.2/howto/deployment/wsgi/
"""

import os

from django.core.wsgi import get_wsgi_application

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'planehistory.settings')
# 標記呢個係 web process：settings 會用短 DB timeout（gunicorn 30 秒 timeout 之前收手），
# management command 唔經呢度，用長 timeout。一定要喺 get_wsgi_application() 載入 settings 之前設。
os.environ['PLANE_HISTORY_WEB'] = '1'

application = get_wsgi_application()
