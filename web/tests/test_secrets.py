"""Broker authentication: the portal path (Keycloak client_credentials) and
the legacy static token."""

import io
import json
import unittest
import urllib.error
import urllib.parse
import urllib.request
from email.message import Message
from unittest.mock import patch
from urllib.response import addinfourl

from app.secrets import BrokerAuth, GEMINI_GRANT, GeminiGrantKey, GeminiKey, SecretError


_GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta"


class _Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


class FakeNet:
    """Keycloak and the broker, as seen by urlopen."""

    def __init__(self, *, broker_401_once=False, keycloak_status=200):
        self.token_calls = []
        self.broker_calls = []
        self.issued = 0
        self.broker_401_once = broker_401_once
        self.keycloak_status = keycloak_status

    def __call__(self, request, timeout=None):
        if request.full_url.endswith("/token"):
            form = urllib.parse.parse_qs(request.data.decode())
            self.token_calls.append(form)
            if self.keycloak_status != 200:
                raise urllib.error.HTTPError(request.full_url, self.keycloak_status, "no", {}, None)
            self.issued += 1
            return _Response(json.dumps(
                {"access_token": f"kc-{self.issued}", "expires_in": 300}).encode())
        self.broker_calls.append(request.get_header("Authorization"))
        if self.broker_401_once:
            self.broker_401_once = False
            raise urllib.error.HTTPError(request.full_url, 401, "expired", {}, None)
        return _Response(json.dumps({"value": "gemini-secret"}).encode())


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _auth(net, clock=None, **kw):
    params = dict(client_id="transcript", client_secret="s3cret",
                  token_url="https://identite.test/realms/ekonum/protocol/openid-connect/token")
    params.update(kw)
    return BrokerAuth(opener=net, clock=clock or Clock(), **params)


class BrokerAuthTest(unittest.TestCase):
    def test_client_credentials_with_the_broker_scope(self):
        net = FakeNet()
        key = GeminiKey(url="http://broker/v1/secret", item="Ekonum - API Google Gemini",
                        field="Clé API", auth=_auth(net), opener=net)
        self.assertEqual(key.get(), "gemini-secret")
        form = net.token_calls[0]
        self.assertEqual(form["grant_type"], ["client_credentials"])
        self.assertEqual(form["client_id"], ["transcript"])
        self.assertEqual(form["scope"], ["app-secret-broker"])
        self.assertEqual(net.broker_calls, ["Bearer kc-1"])

    def test_portal_path_wins_over_the_static_token(self):
        net = FakeNet()
        auth = _auth(net, static_token="legacy")
        self.assertEqual(auth.mode, "keycloak")
        self.assertEqual(auth.bearer(), "kc-1")

    def test_static_token_still_works_without_a_client_secret(self):
        net = FakeNet()
        auth = _auth(net, client_secret="", static_token="legacy")
        self.assertEqual(auth.mode, "static")
        self.assertEqual(auth.bearer(), "legacy")
        self.assertEqual(net.token_calls, [])

    def test_nothing_configured_is_a_clear_error(self):
        with self.assertRaises(SecretError):
            _auth(FakeNet(), client_secret="").bearer()

    def test_token_is_reused_then_renewed_before_it_expires(self):
        net, clock = FakeNet(), Clock()
        auth = _auth(net, clock)
        self.assertEqual(auth.bearer(), "kc-1")
        clock.now += 200
        self.assertEqual(auth.bearer(), "kc-1")
        clock.now += 80  # 280 s: within the 30 s margin of a 300 s token
        self.assertEqual(auth.bearer(), "kc-2")

    def test_a_401_from_the_broker_gets_one_fresh_token(self):
        net = FakeNet(broker_401_once=True)
        key = GeminiKey(url="http://broker/v1/secret", item="x", field="y",
                        auth=_auth(net), opener=net)
        self.assertEqual(key.get(), "gemini-secret")
        self.assertEqual(net.broker_calls, ["Bearer kc-1", "Bearer kc-2"])

    def test_keycloak_refusal_says_where_to_look(self):
        net = FakeNet(keycloak_status=401)
        with self.assertRaisesRegex(SecretError, "EKONUM_CLIENT_SECRET"):
            _auth(net).bearer()


class GrantNet(FakeNet):
    """Only Keycloak and the one broker handoff are reachable in this fixture."""

    def __init__(self):
        super().__init__()
        self.payload = {"grant_id": GEMINI_GRANT, "base_url": _GEMINI_BASE, "api_key": "test-key"}
        self.responses = []

    def __call__(self, request, timeout=None):
        if request.full_url.endswith("/token"):
            return super().__call__(request, timeout)
        if request.full_url != "https://broker.test/v1/ai/key":
            raise AssertionError("Unexpected broker endpoint")
        self.broker_calls.append((request.get_method(), json.loads(request.data),
                                  request.get_header("Authorization")))
        if self.responses:
            code = self.responses.pop(0)
            raise urllib.error.HTTPError(request.full_url, code, "test refusal", {}, None)
        return _Response(json.dumps(self.payload).encode())


class GeminiGrantTest(unittest.TestCase):
    def setUp(self):
        self.net = GrantNet()
        self.clock = Clock()

    def key(self, **auth_kwargs):
        return GeminiGrantKey(url="https://broker.test/v1/secret", auth=_auth(self.net, **auth_kwargs),
                              opener=self.net, clock=self.clock)

    def test_strict_contract_and_cached_key_expire(self):
        key = self.key()
        self.assertEqual(key.get(), "test-key")
        self.assertEqual(key.get(), "test-key")
        self.assertEqual(self.net.broker_calls, [("POST", {"grant_id": GEMINI_GRANT}, "Bearer kc-1")])
        self.clock.now += 300
        self.net.responses.append(404)
        with self.assertRaisesRegex(SecretError, "404"):
            key.get()
        self.net.payload["api_key"] = "rotated-test-key"
        self.assertEqual(key.get(), "rotated-test-key")

    def test_requires_the_service_identity_even_with_a_legacy_token(self):
        for kwargs in ({"client_id": "another-app"}, {"client_secret": "", "static_token": "fixture"}):
            with self.subTest(kwargs=list(kwargs)), self.assertRaisesRegex(SecretError, "identité de service"):
                self.key(**kwargs).get()
        self.assertEqual(self.net.token_calls, [])
        self.assertEqual(self.net.broker_calls, [])

    def test_refused_grant_never_uses_a_vault_item(self):
        self.net.responses = [401, 403]
        with self.assertRaisesRegex(SecretError, "403"):
            self.key(static_token="unused").get()
        self.assertEqual(self.net.broker_calls,
                         [("POST", {"grant_id": GEMINI_GRANT}, f"Bearer kc-{i}") for i in (1, 2)])

    def test_wrong_grant_destination_or_malformed_key_are_not_handed_over(self):
        for field, value in (("grant_id", "ai:another:gemini"), ("api_key", []), ("api_key", "test\rkey"),
                             ("base_url", _GEMINI_BASE + "?key=sensitive-example"),
                             ("base_url", "https://another.test/v1beta")):
            with self.subTest(field=field), patch.dict(self.net.payload, {field: value}):
                with self.assertRaises(SecretError) as caught:
                    self.key().get()
                self.assertNotIn("sensitive-example", str(caught.exception))
                self.assertNotIn("test-key", str(caught.exception))

    def test_broker_location_requires_internal_transport_or_https(self):
        for url in ("http://external.test/v1/secret", "https://broker.test/v1/other",
                    "https://account@broker.test/v1/secret", "https://broker.test/v1/secret?query"):
            with self.subTest(url=url), self.assertRaises(SecretError):
                GeminiGrantKey(url=url, auth=_auth(self.net))
        GeminiGrantKey(url="http://ekonum-secret-broker:8710/v1/secret", auth=_auth(self.net))

    def test_identity_and_grant_exchanges_refuse_redirects(self):
        reached = []

        def redirect(_handler, request):
            reached.append(request.host)
            headers = Message()
            headers["Location"] = "https://another.test/redirect"
            response = addinfourl(io.BytesIO(b""), headers, request.full_url, 302)
            response.msg = "Found"
            return response

        auth = BrokerAuth(client_id="transcript", client_secret="fixture", token_url="https://id.test/token")
        key = GeminiGrantKey(url="https://broker.test/v1/secret", auth=_auth(self.net))
        with patch.object(urllib.request.HTTPSHandler, "https_open", redirect):
            for operation in (auth.bearer, key.get):
                with self.assertRaisesRegex(SecretError, "302"):
                    operation()
        self.assertEqual(reached, ["id.test", "broker.test"])


if __name__ == "__main__":
    unittest.main()
