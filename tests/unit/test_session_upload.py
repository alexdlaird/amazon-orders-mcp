# SPDX-License-Identifier: MIT

import json
import os
import secrets
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Dict

import httpx2
import responses
from amazonorders.conf import AmazonOrdersConfig

from amazonorders_mcp.oauth import OAUTH_STATE_FILENAME, OwnerOAuthProvider
from amazonorders_mcp.server import create_http_app, create_server
from amazonorders_mcp.session import SavedSession
from tests.unittestcase import UnitTestCase

BASE_URL = "http://127.0.0.1:8000"
PUBLIC_URL = "https://amazon-mcp.example"


class TestSessionUpload(UnitTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.state_path = os.path.join(self.config_dir, OAUTH_STATE_FILENAME)
        self.server_token = secrets.token_urlsafe(16)
        self.auth_headers = {"Authorization": f"Bearer {self.server_token}"}
        self.provider = OwnerOAuthProvider(PUBLIC_URL, self.server_token, self.state_path)

    @asynccontextmanager
    async def given_http_client(self) -> AsyncIterator[httpx2.AsyncClient]:
        server = create_server(self.saved_session, oauth_provider=self.provider)
        app = create_http_app(server, oauth_provider=self.provider)
        async with server.session_manager.run():
            async with httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app),
                base_url=BASE_URL,
            ) as http_client:
                yield http_client

    def given_signin_redirect(self, source_url: str) -> None:
        sign_in_url = f"{self.test_config.constants.SIGN_IN_URL}?openid.return_to=orders"
        self.responses.add(
            responses.GET,
            source_url,
            status=302,
            headers={"Location": sign_in_url},
        )
        self.responses.add(
            responses.GET,
            sign_in_url,
            status=200,
            body="<html><body><form name='signIn'></form></body></html>",
        )

    async def test_upload_session_rejects_unauthorized_request(self) -> None:
        async with self.given_http_client() as client:
            res = await client.post("/session", json={"cookies": {"session-id": "x"}})

        self.assertEqual(401, res.status_code)

    async def test_session_status_rejects_unauthorized_request(self) -> None:
        async with self.given_http_client() as client:
            res = await client.get("/session/status")

        self.assertEqual(401, res.status_code)

    async def test_upload_session_rejects_invalid_json_payload(self) -> None:
        async with self.given_http_client() as client:
            res = await client.post("/session", content=b"not-json", headers=self.auth_headers)

        self.assertEqual(400, res.status_code)

    async def test_upload_session_rejects_empty_cookies_object(self) -> None:
        async with self.given_http_client() as client:
            res = await client.post("/session", json={"cookies": {}}, headers=self.auth_headers)

        self.assertEqual(400, res.status_code)

    async def test_upload_session_rejects_whitespace_only_cookie_names(self) -> None:
        async with self.given_http_client() as client:
            res = await client.post("/session", json={"cookies": {"   ": "val"}}, headers=self.auth_headers)

        self.assertEqual(400, res.status_code)

    async def test_upload_session_reloads_in_memory_session_instead_of_reusing_stale_cookies(self) -> None:
        # GIVEN: a session is already loaded in memory with stale cookies
        self.given_saved_session()
        self.saved_session.run(lambda session: session.is_authenticated)

        observed_cookie_headers: list[str] = []

        def verify_callback(request: Any) -> tuple[int, Dict[str, str], str]:
            observed_cookie_headers.append(request.headers.get("Cookie", ""))
            return (200, {}, "<html><body>Your Orders</body></html>")

        self.responses.add_callback(
            responses.GET,
            self.test_config.constants.SESSION_CHECK_URL,
            callback=verify_callback,
        )

        # WHEN: fresh cookies are uploaded via POST /session
        async with self.given_http_client() as client:
            res = await client.post(
                "/session",
                headers=self.auth_headers,
                json={"cookies": {"session-id": "fresh-session-123", "x-main": "fresh-x-main"}},
            )

        # THEN: verification used the newly uploaded cookies, not the stale in-memory session
        self.assertEqual(200, res.status_code)
        body = res.json()
        self.assertTrue(body["verified"])
        self.assertEqual(2, body["cookie_count"])
        self.assertEqual(1, len(observed_cookie_headers))
        self.assertIn("session-id=fresh-session-123", observed_cookie_headers[0])
        self.assertIn("x-main=fresh-x-main", observed_cookie_headers[0])

    async def test_upload_session_returns_422_and_restores_previous_cookies_on_signin_redirect(self) -> None:
        # GIVEN: existing cookies on disk
        self.given_saved_session()
        cookie_jar_path = self.test_config.cookie_jar_path
        with open(cookie_jar_path, "r", encoding="utf-8") as f:
            original_content = f.read()

        self.given_signin_redirect(self.test_config.constants.SESSION_CHECK_URL)

        # WHEN: uploading cookies that Amazon redirects to /ap/signin
        async with self.given_http_client() as client:
            res = await client.post(
                "/session",
                headers=self.auth_headers,
                json={"cookies": {"session-id": "expired-session", "x-main": "expired-x-main"}},
            )

        # THEN: rejected with 422 and previous cookies restored
        self.assertEqual(422, res.status_code)
        with open(cookie_jar_path, "r", encoding="utf-8") as f:
            self.assertEqual(original_content, f.read())

    async def test_upload_session_removes_unverified_file_when_no_prior_cookies_existed(self) -> None:
        # GIVEN: no cookies on disk yet
        cookie_jar_path = self.test_config.cookie_jar_path
        self.assertFalse(os.path.exists(cookie_jar_path))
        self.given_signin_redirect(self.test_config.constants.SESSION_CHECK_URL)

        # WHEN
        async with self.given_http_client() as client:
            res = await client.post(
                "/session",
                headers=self.auth_headers,
                json={"cookies": {"session-id": "expired-session", "x-main": "expired-x-main"}},
            )

        # THEN
        self.assertEqual(422, res.status_code)
        self.assertFalse(os.path.exists(cookie_jar_path))

    async def test_upload_session_returns_422_when_auth_cookie_missing(self) -> None:
        # GIVEN: cookies missing x-main (Amazon's required auth cookie)
        cookie_jar_path = self.test_config.cookie_jar_path
        self.assertFalse(os.path.exists(cookie_jar_path))

        # WHEN
        async with self.given_http_client() as client:
            res = await client.post(
                "/session",
                headers=self.auth_headers,
                json={"cookies": {"session-id": "logged-out-session"}},
            )

        # THEN
        self.assertEqual(422, res.status_code)
        self.assertFalse(os.path.exists(cookie_jar_path))

    async def test_upload_session_for_new_named_account_creates_directory_and_persists(self) -> None:
        # GIVEN: config without a pinned cookie_jar_path so named accounts get their own directories
        multi_account_config = AmazonOrdersConfig(
            config_path=os.path.join(self.config_dir, "multi-config.yml"),
            data={"output_dir": os.path.join(self.config_dir, "output")},
        )
        self.saved_session = SavedSession(multi_account_config)
        self.responses.add(
            responses.GET,
            self.test_config.constants.SESSION_CHECK_URL,
            status=200,
            body="<html><body>Your Orders</body></html>",
        )

        # WHEN
        async with self.given_http_client() as client:
            res = await client.post(
                "/session",
                headers=self.auth_headers,
                json={
                    "account": "spouse",
                    "cookies": {"session-id": "spouse-session", "x-main": "spouse-x-main"},
                },
            )
            status_res = await client.get("/session/status", headers=self.auth_headers)

        # THEN
        self.assertEqual(200, res.status_code)
        self.assertEqual("spouse", res.json()["account"])
        self.assertTrue(res.json()["verified"])
        self.assertEqual(200, status_res.status_code)
        account_names = [a["account"] for a in status_res.json()["accounts"]]
        self.assertIn("spouse", account_names)

    async def test_upload_session_without_verify_resets_cached_session(self) -> None:
        # GIVEN: a session is already loaded in memory
        self.given_saved_session()
        self.saved_session.run(lambda session: session.is_authenticated)

        # WHEN
        async with self.given_http_client() as client:
            res = await client.post(
                "/session",
                headers=self.auth_headers,
                json={
                    "cookies": {"session-id": "unverified-new", "x-main": "unverified-x-main"},
                    "verify": False,
                },
            )

        # THEN: written to disk and in-memory session reloads the new cookies
        self.assertEqual(200, res.status_code)
        self.assertFalse(res.json()["verified"])
        with open(self.test_config.cookie_jar_path, "r", encoding="utf-8") as f:
            saved = json.load(f)
        saved_map = {c["name"]: c["value"] for c in saved}
        self.assertEqual("unverified-new", saved_map["session-id"])
        loaded_cookie = self.saved_session.run(lambda session: session.session.cookies.get("session-id"))
        self.assertEqual("unverified-new", loaded_cookie)
