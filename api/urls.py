"""api app URL routing — DRF endpoints。

每個 path 對返舊 src/web_app.py 嘅 /api/* route。Frontend 唔需要改 fetch URL。
"""

from django.urls import path

from . import views

urlpatterns = [
    path('health', views.health, name='api-health'),
    path('me', views.me, name='api-me'),
    path('about', views.about, name='api-about'),
    path('dashboard', views.dashboard, name='api-dashboard'),
    path('stats', views.stats, name='api-stats'),
    path('discover', views.discover, name='api-discover'),
    path('rare', views.rare, name='api-rare'),
    path('year/<int:year>', views.year_review, name='api-year'),
    path('forecast', views.forecast, name='api-forecast'),
    path('live', views.live, name='api-live'),
    path('aircraft', views.aircraft, name='api-aircraft'),
    path('aircraft/passes', views.aircraft_passes, name='api-aircraft-passes'),
    path('watch', views.watch, name='api-watch'),
    path('aircraft/track', views.aircraft_track, name='api-aircraft-track'),
    path('photo', views.photo, name='api-photo'),
    path('today', views.today, name='api-today'),
    path('summary', views.summary, name='api-summary'),
]
