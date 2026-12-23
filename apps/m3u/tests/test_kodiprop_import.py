from unittest.mock import patch

from django.test import SimpleTestCase, TestCase

from apps.channels.models import ChannelGroup, Stream
from apps.m3u.models import M3UAccount
from apps.m3u.tasks import iter_m3u_entries, process_m3u_batch_direct

KODI_PROPS = [
    "inputstream=inputstream.adaptive",
    "inputstream.adaptive.manifest_type=mpd",
    "inputstream.adaptive.license_type=com.widevine.alpha",
    "inputstream.adaptive.license_key=http://drm.example/key/1?a=b|User-Agent=x|R{SSM}|",
]


def _playlist(kodi_props):
    return [
        "#EXTM3U",
        '#EXTINF:-1 tvg-id="1" group-title="News",Protected',
        *[f"#KODIPROP:{prop}" for prop in kodi_props],
        "http://drm.example/live/1.mpd",
        '#EXTINF:-1 tvg-id="2" group-title="News",Clear',
        "http://drm.example/live/2.m3u8",
    ]


class KodiPropParsingTests(SimpleTestCase):
    def test_lines_are_kept_in_order_and_do_not_leak_to_next_entry(self):
        protected, clear = iter_m3u_entries(_playlist(KODI_PROPS))

        self.assertEqual(protected["kodi_props"], KODI_PROPS)
        self.assertEqual(protected["url"], "http://drm.example/live/1.mpd")
        self.assertNotIn("kodi_props", clear)

    def test_kodiprop_and_extvlcopt_are_kept_separately(self):
        (entry,) = iter_m3u_entries([
            "#EXTINF:-1,Both",
            "#EXTVLCOPT:http-user-agent=test",
            "#KODIPROP:inputstream=inputstream.adaptive",
            "http://drm.example/live/1.mpd",
        ])

        self.assertEqual(entry["vlc_opts"], ["http-user-agent=test"])
        self.assertEqual(entry["kodi_props"], ["inputstream=inputstream.adaptive"])


class KodiPropImportTests(TestCase):
    def setUp(self):
        self.account = M3UAccount.objects.create(
            name="kodiprop-import", server_url="http://drm.example", account_type="STD"
        )
        self.group = ChannelGroup.objects.create(name="News")

    def _import(self, kodi_props):
        # The import closes its worker thread's connections; keep the test's open.
        with patch("django.db.connections"):
            process_m3u_batch_direct(
                self.account.id,
                list(iter_m3u_entries(_playlist(kodi_props))),
                {"News": self.group.id},
                ["name", "url"],
            )
        return Stream.objects.get(name="Protected", m3u_account=self.account)

    def test_refresh_adds_updates_and_removes_saved_lines(self):
        before = self._import([])
        self.assertNotIn("kodi_props", before.custom_properties)

        added = self._import(KODI_PROPS)
        self.assertEqual(added.id, before.id)
        self.assertEqual(added.custom_properties["kodi_props"], KODI_PROPS)
        self.assertEqual(added.custom_properties["tvg-id"], "1")
        self.assertEqual(added.url, "http://drm.example/live/1.mpd")

        changed = self._import(KODI_PROPS[:2])
        self.assertEqual(changed.custom_properties["kodi_props"], KODI_PROPS[:2])

        removed = self._import([])
        self.assertNotIn("kodi_props", removed.custom_properties)
