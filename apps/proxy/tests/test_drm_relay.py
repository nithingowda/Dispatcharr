from unittest.mock import Mock, patch
from urllib.parse import urlsplit
from xml.etree import ElementTree

from django.test import RequestFactory, SimpleTestCase

from apps.proxy.drm_relay import drm_relay, relay_drm_source

ORIGIN = "https://jiotv.example"
PROXY = "https://dispatcharr.example"
PREFIX = "#KODIPROP:inputstream.adaptive."
SOURCE = (
    f"{ORIGIN}/live/mpd/619?q=high",
    [
        PREFIX + "license_type=com.widevine.alpha",
        PREFIX + f"license_key={ORIGIN}/live/key/619?q=high",
    ],
    {},
)


def upstream(status=200, body=b"", headers=None):
    response = Mock(status_code=status, headers=headers or {})
    response.iter_content.return_value = iter([body])
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    return response


@patch.dict("os.environ", {"DISPATCHARR_JIOTV_DRM_RELAY_URL": ORIGIN})
@patch("apps.proxy.drm_relay.network_access_allowed", return_value=True)
class DRMRelayTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def request(self, url, *, challenge=None, query=""):
        path = urlsplit(url).path
        token, _, tail = path.removeprefix("/proxy/drm/").partition("/")
        if challenge is None:
            request = self.factory.get(path + query)
        else:
            request = self.factory.post(path, challenge, content_type="application/octet-stream")
        return drm_relay(request, token, tail)

    @patch("apps.proxy.drm_relay._request")
    def test_manifest_segments_and_license_use_dispatcharr(self, fetch, _access):
        manifest, directives, _ = relay_drm_source(PROXY, SOURCE)
        license_url = directives[-1].split("=", 1)[1]
        self.assertTrue(manifest.startswith(PROXY + "/proxy/drm/"))
        self.assertTrue(license_url.startswith(PROXY + "/proxy/drm/"))

        fetch.side_effect = [
            upstream(302, headers={"Location": "/render.mpd?auth=example"}),
            upstream(body=b'<MPD><Period><BaseURL>/render.dash/host/a/path/b/</BaseURL></Period></MPD>'),
            upstream(body=b"encrypted segment"),
            upstream(body=b"widevine response"),
        ]
        response = self.request(manifest)
        self.assertEqual(response.status_code, 200)
        segment = ElementTree.fromstring(response.content).findtext(".//BaseURL")
        self.assertTrue(segment.startswith("/proxy/drm/"))
        stream = self.request(segment + "init.mp4", query="?host=injected&path=injected")
        self.assertEqual(b"".join(stream.streaming_content), b"encrypted segment")
        stream.close()
        self.assertEqual(fetch.call_args.args[1:3], ("/render.dash/host/a/path/b/init.mp4", ""))

        license_response = self.request(license_url, challenge=b"widevine challenge")
        self.assertEqual(license_response.content, b"widevine response")
        self.assertEqual(fetch.call_args.args[1:3], ("/live/key/619", "q=high"))
        self.assertEqual(fetch.call_args.kwargs["body"], b"widevine challenge")
        self.assertEqual(fetch.call_args.kwargs["method"], "POST")

    @patch("apps.proxy.drm_relay._request")
    def test_refuses_manifest_redirect_to_another_origin(self, fetch, _access):
        manifest, _, _ = relay_drm_source(PROXY, SOURCE)
        fetch.return_value = upstream(302, headers={"Location": "https://other.example/render.mpd"})
        self.assertEqual(self.request(manifest).status_code, 502)
        fetch.assert_called_once()

    @patch("apps.proxy.drm_relay._request")
    def test_rejects_unsigned_relay_target(self, fetch, _access):
        response = self.request("/proxy/drm/not-a-valid-signature/manifest.mpd")
        self.assertEqual(response.status_code, 404)
        fetch.assert_not_called()
