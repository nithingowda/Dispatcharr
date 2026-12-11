from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import urlsplit

from django.test import RequestFactory, SimpleTestCase

from apps.m3u.drm import DRMSource
from apps.proxy.drm_relay import (
    KEY_DIRECTIVE,
    WIDEVINE_TYPE,
    relay_drm_source,
    widevine_license,
)

PROVIDER_LICENSE = "https://provider.example/key"
SOURCE = DRMSource(
    "https://provider.example/live.mpd",
    [WIDEVINE_TYPE, KEY_DIRECTIVE + PROVIDER_LICENSE],
    {},
    619,
)


@patch("apps.proxy.drm_relay.drm_default_profile", return_value=True)
@patch("apps.proxy.drm_relay.network_access_allowed", return_value=True)
class DRMRelayTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    @patch("apps.proxy.drm_relay.post_ssrf_safe")
    @patch("apps.proxy.drm_relay.Stream.objects.filter")
    def test_rewrites_license_and_relays_binary_post(self, streams, fetch, _access, _profile):
        relayed = relay_drm_source("https://livetv.example", SOURCE)
        self.assertEqual(relayed.url, SOURCE.url)
        url = relayed.directives[-1].removeprefix(KEY_DIRECTIVE)
        self.assertTrue(url.startswith("https://livetv.example/key?stream="))
        self.assertNotIn(PROVIDER_LICENSE, url)

        streams.return_value.exclude.return_value.only.return_value.first.return_value = SimpleNamespace(
            custom_properties={"kodi_props": SOURCE.directives},
        )
        upstream = MagicMock(status_code=200)
        upstream.iter_content.return_value = [b"\x00widevine-license"]
        fetch.return_value.__enter__.return_value = upstream

        parsed = urlsplit(url)
        request = self.factory.post(
            parsed.path + "?" + parsed.query, b"\x00challenge",
            content_type="application/octet-stream",
        )
        response = widevine_license(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"\x00widevine-license")
        streams.assert_called_once_with(pk=619)
        self.assertEqual(fetch.call_args.args, (PROVIDER_LICENSE,))
        self.assertEqual(fetch.call_args.kwargs["body"], b"\x00challenge")

    @patch("apps.proxy.drm_relay.post_ssrf_safe")
    def test_rejects_unsigned_target(self, fetch, _access, _profile):
        request = self.factory.post("/key?stream=https://provider.example/key")
        self.assertEqual(widevine_license(request).status_code, 404)
        fetch.assert_not_called()

    def test_retains_unsupported_license_directives(self, _access, _profile):
        source = SOURCE._replace(directives=[WIDEVINE_TYPE, KEY_DIRECTIVE + PROVIDER_LICENSE + "|headers"])
        self.assertEqual(relay_drm_source("https://livetv.example", source), source)
