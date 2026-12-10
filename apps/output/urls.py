from django.urls import re_path
from .drm_relay import drm_relay, drm_relay_media
from .views import m3u_endpoint, epg_endpoint

app_name = "output"

urlpatterns = [
    re_path(r"^drm/(?P<token>[A-Za-z0-9_-]{32})/(?P<resource>manifest\.mpd|license|clock)$", drm_relay, name="drm-relay"),
    re_path(r"^drm/media/(?P<token>[A-Za-z0-9_-]{32})/(?P<path>.+)$", drm_relay_media, name="drm-relay-media"),
    # Allow `/m3u`, `/m3u/`, `/m3u/profile_name`, and `/m3u/profile_name/`
    re_path(r"^m3u(?:/(?P<profile_name>[^/]+))?/?$", m3u_endpoint, name="m3u_endpoint"),
    # Allow `/epg`, `/epg/`, `/epg/profile_name`, and `/epg/profile_name/`
    re_path(r"^epg(?:/(?P<profile_name>[^/]+))?/?$", epg_endpoint, name="epg_endpoint"),
]
