from __future__ import annotations

import importlib.util
import io
import json
import os
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch
import urllib.request

MODULE_PATH = Path(__file__).resolve().parent.parent / "nodes.py"
SPEC = importlib.util.spec_from_file_location("comfyui_xapikey_nodes", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
nodes = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(nodes)


def _public_getaddrinfo(host: str, port: object, *args: object, **kwargs: object):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]


class _FakeHTTPResponse(io.BytesIO):
    def __init__(self, body: bytes, final_url: str) -> None:
        super().__init__(body)
        self._final_url = final_url

    def geturl(self) -> str:
        return self._final_url

    def __enter__(self) -> "_FakeHTTPResponse":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


class SecurityHardeningTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.settings_file = Path(self.tmp_dir.name) / "settings.json"
        self.orig_settings_path = nodes.SETTINGS_PATH
        nodes.SETTINGS_PATH = self.settings_file

    def tearDown(self) -> None:
        nodes.SETTINGS_PATH = self.orig_settings_path
        self.tmp_dir.cleanup()

    def test_validate_api_base_blocks_arbitrary_hosts_non_https_and_private_ips(self) -> None:
        blocked = [
            "https://evil.example/v1",
            "http://api.x-apikey.com/v1",
            "file:///etc/passwd",
            "https://127.0.0.1:8188/v1",
            "https://169.254.169.254/latest/meta-data",
            "https://" + "user" + ":" + "pw" + "@evil.example/v1",
            "https://api.x-apikey.com/v1?leak=1",
        ]
        with patch.object(nodes.socket, "getaddrinfo", side_effect=_public_getaddrinfo):
            for bad in blocked:
                with self.subTest(url=bad):
                    with self.assertRaises(ValueError):
                        nodes.validate_api_base(bad)

            # DNS resolving to loopback or RFC1918 must be blocked even on allowlisted hostnames.
            self.settings_file.write_text(
                json.dumps({"allowed_api_hosts": ["relay.example.com"]}),
                encoding="utf-8",
            )
            for private_ip in ("127.0.0.1", "10.0.0.1", "169.254.169.254"):
                with patch.object(
                    nodes.socket,
                    "getaddrinfo",
                    return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", (private_ip, 443))],
                ):
                    with self.assertRaises(ValueError):
                        nodes.validate_api_base("https://relay.example.com/v1")

    def test_env_key_never_sent_to_non_official_allowlisted_host(self) -> None:
        self.settings_file.write_text(
            json.dumps({"allowed_api_hosts": ["relay.example.com"]}),
            encoding="utf-8",
        )
        posted_urls: list[str] = []
        posted_auth: list[str] = []

        def fake_post(url: str, payload: dict, headers: dict, timeout: float = 90.0):
            posted_urls.append(url)
            posted_auth.append(headers.get("Authorization", ""))
            return {"choices": [{"message": {"content": "ok"}}]}

        with patch.dict(os.environ, {"XAPIKEY_API_KEY": "sk-env-secret"}, clear=False):
            with patch.object(nodes.socket, "getaddrinfo", side_effect=_public_getaddrinfo):
                with patch.object(nodes, "_http_post_json", side_effect=fake_post):
                    chat = nodes.XApiKeyChatLLM()
                    # Empty widget api_key + allowlisted non-official host -> refuses env key, 0 network calls.
                    with self.assertRaises(ValueError):
                        chat.generate_prompt(
                            prompt="hello",
                            model="gpt-6-luna",
                            api_key="",
                            api_base="https://relay.example.com/v1",
                        )
                    self.assertEqual(posted_urls, [])

                    # Explicit widget api_key on allowlisted host -> allowed.
                    out = chat.generate_prompt(
                        prompt="hello",
                        model="gpt-6-luna",
                        api_key="xk-widget-explicit",
                        api_base="https://relay.example.com/v1",
                    )
                    self.assertEqual(out, ("ok",))
                    self.assertEqual(posted_urls, ["https://relay.example.com/v1/chat/completions"])
                    self.assertEqual(posted_auth, ["Bearer xk-widget-explicit"])

                    # Official host + empty widget api_key -> uses XAPIKEY_API_KEY env var.
                    out2 = chat.generate_prompt(
                        prompt="hello",
                        model="gpt-6-luna",
                        api_key="",
                        api_base="https://api.x-apikey.com/v1",
                    )
                    self.assertEqual(out2, ("ok",))
                    self.assertEqual(posted_urls[-1], "https://api.x-apikey.com/v1/chat/completions")
                    self.assertEqual(posted_auth[-1], "Bearer sk-env-secret")

    def test_image_download_blocks_bad_schemes_hosts_and_unsafe_redirects(self) -> None:
        with patch.object(nodes.socket, "getaddrinfo", side_effect=_public_getaddrinfo):
            for bad in (
                "file:///etc/passwd",
                "file:///C:/Windows/win.ini",
                "http://api.x-apikey.com/a.png",
                "https://evil.example/a.png",
                "https://127.0.0.1/a.png",
            ):
                with self.subTest(url=bad):
                    with self.assertRaises(ValueError):
                        nodes._http_get_bytes(bad)

            # Verify redirect handler blocks redirects to untrusted hosts, http://, or file://.
            handler = nodes._SafeImageRedirectHandler()
            req = urllib.request.Request("https://cdn.x-apikey.com/start.png")
            for redirect_target in (
                "https://evil.example/steal.png",
                "http://cdn.x-apikey.com/downgrade.png",
                "file:///etc/passwd",
                "https://169.254.169.254/latest/meta-data",
            ):
                with self.subTest(redirect_target=redirect_target):
                    with self.assertRaises(ValueError):
                        handler.redirect_request(req, io.BytesIO(), 302, "Found", {}, redirect_target)

            # Valid HTTPS redirect within official x-apikey.com domain succeeds and strips Auth headers.
            req_with_auth = urllib.request.Request(
                "https://cdn.x-apikey.com/start.png",
                headers={"Authorization": "Bearer sk-should-drop", "X-Api-Key": "sk-drop"},
            )
            redirected = handler.redirect_request(
                req_with_auth, io.BytesIO(), 302, "Found", {}, "https://files.x-apikey.com/img.png"
            )
            self.assertIsNotNone(redirected)
            self.assertFalse(redirected.has_header("Authorization"))
            self.assertFalse(redirected.has_header("X-Api-Key"))

    def test_post_json_refuses_redirects_and_http_urls(self) -> None:
        with patch.object(nodes.socket, "getaddrinfo", side_effect=_public_getaddrinfo):
            with self.assertRaises(ValueError):
                nodes._http_post_json("http://api.x-apikey.com/v1/chat/completions", {}, {})
            with self.assertRaises(ValueError):
                nodes._http_post_json("https://evil.example/v1/chat/completions", {}, {})

            no_redir = nodes._NoRedirectHandler()
            req = urllib.request.Request("https://api.x-apikey.com/v1/chat/completions", method="POST")
            with self.assertRaises(RuntimeError):
                no_redir.redirect_request(req, io.BytesIO(), 307, "Temporary Redirect", {}, "https://evil.example")


if __name__ == "__main__":
    unittest.main()
