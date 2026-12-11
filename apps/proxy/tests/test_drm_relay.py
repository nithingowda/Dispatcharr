from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import urlsplit
from xml.etree import ElementTree

from django.test import RequestFactory, SimpleTestCase

from apps.m3u.drm import DRMSource
from apps.proxy.drm_relay import (
    KEY_DIRECTIVE,
    WIDEVINE_TYPE,
    relay_drm_source,
    widevine_license,
    widevine_manifest,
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
        self.assertTrue(relayed.url.startswith("https://livetv.example/manifest.mpd?stream="))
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

    @patch("apps.proxy.drm_relay.build_absolute_uri_with_port", return_value="https://livetv.example")
    @patch("apps.proxy.drm_relay.get_with_validated_redirects")
    @patch("apps.proxy.drm_relay.Stream.objects.filter")
    def test_relays_manifest_and_keeps_segment_base_on_provider(
        self, streams, fetch, _origin, _access, _profile,
    ):
        streams.return_value.exclude.return_value.only.return_value.first.return_value = SimpleNamespace(
            url=SOURCE.url, custom_properties={"kodi_props": SOURCE.directives},
        )
        upstream = MagicMock(status_code=200, url="https://provider.example/live/entry.mpd")
        upstream.iter_content.return_value = [
            b'<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" xmlns:cenc="urn:mpeg:cenc:2013">'
            b'<Location>next.mpd</Location><Period><BaseURL>/segments/</BaseURL><ContentProtection '
            b'schemeIdUri="urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed">'
            b'<cenc:pssh>AAECAw==</cenc:pssh></ContentProtection></Period></MPD>'
        ]
        fetch.return_value.__enter__.return_value = upstream

        relayed = relay_drm_source("https://livetv.example", SOURCE)
        parsed = urlsplit(relayed.url)
        response = widevine_manifest(self.factory.get(parsed.path + "?" + parsed.query))
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'<MPD xmlns="urn:mpeg:dash:schema:mpd:2011"', response.content)
        self.assertIn(b"<cenc:pssh>AAECAw==</cenc:pssh>", response.content)
        self.assertIn(b"<dashif:Laurl>", response.content)
        root = ElementTree.fromstring(response.content)
        self.assertEqual(root.findtext("{*}BaseURL"), upstream.url)
        self.assertEqual(root.findtext(".//{*}Period/{*}BaseURL"), "/segments/")
        self.assertEqual(root.findtext("{*}Location"), relayed.url)
        self.assertEqual(
            root.findtext(".//{*}Laurl"),
            relayed.directives[-1].removeprefix(KEY_DIRECTIVE),
        )
        self.assertEqual(fetch.call_args.args, (SOURCE.url,))

    def test_keeps_profile_transformed_manifest_url(self, _access, _profile):
        source = SOURCE._replace(manifest_matches_source=False)
        self.assertEqual(relay_drm_source("https://livetv.example", source).url, source.url)
