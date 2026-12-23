from unittest.mock import patch
from uuid import uuid4

from django.core.cache import cache
from django.test import RequestFactory, TestCase

from apps.channels.models import Channel, ChannelGroup, ChannelStream, Stream
from apps.m3u.models import M3UAccount, M3UAccountProfile
from apps.output.views import generate_m3u

KODI_PROPS = [
    "inputstream=inputstream.adaptive",
    "inputstream.adaptive.license_key=http://drm.example/key/1",
]
KODI_LINES = [f"#KODIPROP:{prop}" for prop in KODI_PROPS]


class GenerateM3UKodiPropTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.group = ChannelGroup.objects.create(name=f"Group {uuid4().hex[:8]}")
        self.channel = Channel.objects.create(
            name="Protected", channel_number=1, channel_group=self.group
        )

    def _add_stream(self, url, kodi_props=None, order=0):
        account = M3UAccount.objects.create(
            name=f"kodi-{uuid4().hex[:8]}",
            server_url="http://drm.example",
            account_type="STD",
        )
        stream = Stream.objects.create(
            name=f"stream {order}",
            url=url,
            m3u_account=account,
            custom_properties={"kodi_props": kodi_props} if kodi_props else {},
        )
        ChannelStream.objects.create(channel=self.channel, stream=stream, order=order)
        return account

    def _playlist(self, **params):
        request = RequestFactory().get("/output/m3u", params)
        return generate_m3u(request).content.decode().splitlines()

    def test_direct_playlist_writes_lines_between_extinf_and_url(self):
        self._add_stream("http://drm.example/live/1.mpd", KODI_PROPS)

        lines = self._playlist(direct="true")

        self.assertTrue(lines[1].startswith("#EXTINF"))
        self.assertEqual(lines[2:], [*KODI_LINES, "http://drm.example/live/1.mpd"])

    def test_normal_playlist_has_no_kodiprop_lines(self):
        self._add_stream("http://drm.example/live/1.mpd", KODI_PROPS)

        lines = self._playlist()

        self.assertEqual(len(lines), 3)
        self.assertTrue(lines[2].endswith(f"/proxy/ts/stream/{self.channel.uuid}"))

    def test_backup_stream_lines_are_not_used_for_first_stream_url(self):
        self._add_stream("http://clear.example/1.m3u8", order=0)
        self._add_stream("http://drm.example/live/1.mpd", KODI_PROPS, order=1)

        lines = self._playlist(direct="true")

        self.assertEqual(lines[2:], ["http://clear.example/1.m3u8"])

    def test_proxy_fallback_has_no_kodiprop_lines(self):
        self._add_stream("", KODI_PROPS)

        lines = self._playlist(direct="true")

        self.assertEqual(len(lines), 3)
        self.assertIn("/proxy/ts/stream/", lines[2])

    def test_restricted_user_gets_lines_of_the_allowed_stream(self):
        self._add_stream("http://clear.example/1.m3u8", order=0)
        allowed = self._add_stream("http://drm.example/live/1.mpd", KODI_PROPS, order=1)
        profile = M3UAccountProfile.objects.get(m3u_account=allowed, is_default=True)

        from apps.accounts.models import User

        user = User.objects.create_user(username="kodi-admin", password="x", user_level=10)
        request = RequestFactory().get("/output/m3u", {"direct": "true"})
        with patch(
            "apps.m3u.utils.get_allowed_m3u_profiles",
            return_value={allowed.id: [profile]},
        ):
            lines = generate_m3u(request, None, user).content.decode().splitlines()

        self.assertEqual(lines[2:], [*KODI_LINES, "http://drm.example/live/1.mpd"])
