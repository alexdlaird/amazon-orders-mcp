# SPDX-License-Identifier: MIT

import base64
import inspect
import json
import os
from datetime import date, timedelta
from http.cookies import SimpleCookie
from unittest.mock import ANY, MagicMock, patch

import responses
from amazonorders.exception import AmazonOrdersAuthRedirectError, AmazonOrdersError, AmazonOrdersUnavailableError
from amazonorders.gift_cards import AmazonGiftCards, GiftCards
from amazonorders.orders import AmazonOrders, Orders
from amazonorders.paging import PagedResults
from amazonorders.prime import AmazonPrime
from amazonorders.transactions import AmazonTransactions
from mcp.client import Client

from amazonorders_mcp.schema import SCHEMA
from amazonorders_mcp.server import AUTOMATED_SIGN_IN_DOCS_URL, CHARGE_PROMPT, CHARGE_WINDOW_DAYS, DEFAULT_LIMIT, \
    DELIVERIES_PROMPT, INSTRUCTIONS, INVOICE_LINKS_NOTE, RETURNS_PROMPT, SPENDING_PROMPT, create_server
from amazonorders_mcp.session import HEADLESS_SIGN_IN_COMMAND, SIGN_IN_COMMAND, SIGN_IN_TIMEOUT
from tests.unittestcase import UnitTestCase

#: What ``check_session`` says to do when the user isn't signed in to the default site.
SIGN_IN_ADVICE = f"Offer to sign the user in with `sign_in`, or they can run `{SIGN_IN_COMMAND}` in a terminal."


class TestServer(UnitTestCase):
    async def test_default_instructions_are_unchanged(self):
        for kwargs in ({}, {"additional_instructions": ""}, {"additional_instructions": "  "}):
            with self.subTest(kwargs=kwargs):
                # GIVEN
                server = create_server(self.saved_session, **kwargs)

                # WHEN
                async with Client(server) as client:
                    instructions = client.instructions

                # THEN
                self.assertEqual(INSTRUCTIONS, instructions)

    async def test_additional_instructions_are_appended(self):
        # GIVEN
        server = create_server(self.saved_session, additional_instructions="Additional tools have their own guidance.")

        # WHEN
        async with Client(server) as client:
            instructions = client.instructions

        # THEN
        self.assertEqual(f"{INSTRUCTIONS} Additional tools have their own guidance.", instructions)

    async def test_additional_instructions_keep_tools(self):
        # GIVEN
        default_server = create_server(self.saved_session)
        server = create_server(self.saved_session, additional_instructions="Additional tools have their own guidance.")

        # WHEN
        async with Client(default_server) as client:
            default_tools = (await client.list_tools()).tools
        async with Client(server) as client:
            tools = (await client.list_tools()).tools

        # THEN
        self.assertEqual(default_tools, tools)

    async def test_every_tool_is_read_only(self):
        # GIVEN
        server = create_server(self.saved_session)

        # WHEN
        async with Client(server) as client:
            tools = (await client.list_tools()).tools

        # THEN
        self.assertEqual({"check_session", "sign_in", "get_config", "update_config", "get_orders", "get_order",
                          "search_orders", "get_tracking", "get_invoices", "download_invoice", "get_transactions",
                          "find_charge", "get_gift_cards", "get_prime_payments"},
                         {tool.name for tool in tools})
        for tool in tools:
            if tool.name in ("sign_in", "update_config"):
                self.assertFalse(tool.annotations.read_only_hint)
                self.assertFalse(tool.annotations.destructive_hint)
            else:
                self.assertTrue(tool.annotations.read_only_hint, f"{tool.name} isn't marked read-only")

    async def test_every_amazon_tool_takes_site(self):
        # GIVEN
        server = create_server(self.saved_session)

        # WHEN
        async with Client(server) as client:
            tools = (await client.list_tools()).tools

        # THEN
        for tool in tools:
            if tool.name not in ("get_config", "update_config"):
                self.assertIn("site", tool.input_schema["properties"], f"{tool.name} doesn't take site")
                self.assertNotIn("site", tool.input_schema.get("required", []))

    async def test_tools_publish_generated_schema(self):
        # GIVEN
        server = create_server(self.saved_session)

        # WHEN
        async with Client(server) as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}

        # THEN
        self.assertEqual({"get_orders", "get_order", "search_orders", "get_tracking",
                          "get_invoices", "get_transactions", "get_gift_cards", "get_prime_payments"},
                         set(SCHEMA["tools"]))
        for name, tool_schema in SCHEMA["tools"].items():
            tool = tools[name]
            self.assertTrue(tool_schema["output_schema"]["properties"], f"{name} has an empty output schema")
            self.assertEqual(tool_schema["description"], tool.description)
            self.assertEqual(tool_schema["output_schema"], tool.output_schema)
            for parameter, description in tool_schema["parameters"].items():
                self.assertEqual(description, tool.input_schema["properties"][parameter]["description"])

    async def test_tool_schemas_are_self_contained(self):
        # GIVEN
        server = create_server(self.saved_session)

        # WHEN
        async with Client(server) as client:
            tools = (await client.list_tools()).tools

        # THEN
        for tool in tools:
            schemas = json.dumps([tool.input_schema, tool.output_schema])
            self.assertNotIn("$defs", schemas, f"{tool.name} has $defs a client may not show its model")
            self.assertNotIn("$ref", schemas, f"{tool.name} has a $ref a client may not show its model")
            for name, field in tool.input_schema["properties"].items():
                self.assertNotIn("title", field, f"{tool.name}'s {name} repeats its name as a title")

    async def test_instructions_point_common_questions_at_their_tools(self):
        # THEN
        self.assertIn("For what the user spent, use `get_transactions`", INSTRUCTIONS)
        self.assertIn("so total each site separately", INSTRUCTIONS)
        self.assertIn("read each shipment's `delivery_status`", INSTRUCTIONS)
        self.assertIn("repeat addresses or payment details only when they ask", INSTRUCTIONS)

    async def test_tool_parameters_exist_on_core_calls(self):
        # GIVEN
        server = create_server(self.saved_session)
        core_calls = {
            "get_orders": AmazonOrders.get_orders_page,
            "get_order": AmazonOrders.get_order,
            "search_orders": AmazonOrders.search_orders_page,
            "get_tracking": AmazonOrders.get_tracking,
            "get_invoices": AmazonOrders.get_invoices,
            "get_transactions": AmazonTransactions.get_transactions_page,
            "get_gift_cards": AmazonGiftCards.get_gift_cards_page,
            "get_prime_payments": AmazonPrime.get_prime_payments,
        }

        # WHEN
        async with Client(server) as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}

        # THEN
        for name, core_call in core_calls.items():
            tool_parameters = set(tools[name].input_schema["properties"]) - {"site", "account"}
            core_parameters = set(inspect.signature(core_call).parameters)
            self.assertLessEqual(tool_parameters, core_parameters,
                                 f"{name} takes parameters {core_call.__qualname__} doesn't")

    async def test_check_session_without_saved_session(self):
        # WHEN
        result = await self.call_tool("check_session")

        # THEN
        self.assertFalse(result.is_error)
        signed_out = {"signed_in": False, "site": "https://www.amazon.com", "default": True,
                      "sign_in": SIGN_IN_ADVICE, "error": None}
        self.assertEqual({**signed_out, "sites": [signed_out], "account": "default", "accounts": ["default"]},
                         result.structured_content)

    async def test_check_session_with_saved_session(self):
        # GIVEN
        self.given_saved_session()
        self.given_page_exists(self.test_config.constants.ORDER_HISTORY_URL, "orders/order-history-2018-0.html")

        # WHEN
        result = await self.call_tool("check_session")

        # THEN
        self.assertFalse(result.is_error)
        signed_in = {"signed_in": True, "site": "https://www.amazon.com", "default": True, "sign_in": None,
                     "error": None}
        self.assertEqual({**signed_in, "sites": [signed_in], "account": "default", "accounts": ["default"]},
                         result.structured_content)

    async def test_check_session_with_expired_saved_session(self):
        # GIVEN
        self.given_saved_session()
        self.responses.add(responses.GET, self.test_config.constants.ORDER_HISTORY_URL, status=302,
                           headers={"Location": self.test_config.constants.SIGN_IN_URL})
        self.responses.add(responses.GET, self.test_config.constants.SIGN_IN_URL, status=200)

        # WHEN
        result = await self.call_tool("check_session")

        # THEN
        self.assertFalse(result.is_error)
        signed_out = {"signed_in": False, "site": "https://www.amazon.com", "default": True,
                      "sign_in": SIGN_IN_ADVICE, "error": None}
        self.assertEqual({**signed_out, "sites": [signed_out], "account": "default", "accounts": ["default"]},
                         result.structured_content)

    def given_amazon_accepts(self, auth_cookie):
        auth_cookie_name = self.test_config.constants.COOKIES_SET_WHEN_AUTHENTICATED[0]
        with open(os.path.join(self.RESOURCES_DIR, "orders", "order-history-2018-0.html"), encoding="utf-8") as f:
            order_history = f.read()

        def order_history_or_sign_in(request):
            cookies = SimpleCookie(request.headers.get("Cookie", ""))
            if auth_cookie_name in cookies and cookies[auth_cookie_name].value == auth_cookie:
                return 200, {}, order_history
            # Rejecting a session also changes a cookie, which the session saves unless another process saved since
            return 302, [("Location", self.test_config.constants.SIGN_IN_URL),
                         ("Set-Cookie", "session-token=rejected; Domain=.amazon.com; Path=/")], ""

        self.responses.add(responses.GET, self.test_config.constants.SIGN_IN_URL, status=200)
        return self.responses.add_callback(responses.GET, self.test_config.constants.ORDER_HISTORY_URL,
                                           callback=order_history_or_sign_in)

    def given_session_saved_by_another_process(self, auth_cookie):
        auth_cookie_name = self.test_config.constants.COOKIES_SET_WHEN_AUTHENTICATED[0]
        cookie_jar = json.dumps({auth_cookie_name: auth_cookie})
        # Later than the server's own load or save, since saves moments apart can share a modification time
        mtime = os.path.getmtime(self.test_cookie_jar_path) + 10
        with open(self.test_cookie_jar_path, "w", encoding="utf-8") as f:
            f.write(cookie_jar)
        os.utime(self.test_cookie_jar_path, (mtime, mtime))
        return cookie_jar

    async def test_check_session_uses_session_saved_after_amazon_rejected_one(self):
        # GIVEN
        self.given_saved_session()
        self.given_amazon_accepts("signed-in-again")
        rejected_result = await self.call_tool("check_session")
        self.given_session_saved_by_another_process("signed-in-again")

        # WHEN
        result = await self.call_tool("check_session")

        # THEN
        self.assertFalse(rejected_result.structured_content["signed_in"])
        self.assertTrue(result.structured_content["signed_in"])

    async def test_check_session_retries_with_session_saved_meanwhile_without_overwriting_it(self):
        # GIVEN
        self.given_saved_session()
        self.saved_session.run(lambda signed_in_session: signed_in_session)
        self.given_amazon_accepts("signed-in-again")
        saved_cookie_jar = self.given_session_saved_by_another_process("signed-in-again")

        # WHEN
        result = await self.call_tool("check_session")

        # THEN
        self.assertTrue(result.structured_content["signed_in"])
        with open(self.test_cookie_jar_path, encoding="utf-8") as f:
            self.assertEqual(saved_cookie_jar, f.read())

    async def test_check_session_rejected_without_session_saved_meanwhile_stays_signed_out(self):
        # GIVEN
        self.given_saved_session()
        session_check = self.given_amazon_accepts("signed-in-again")

        # WHEN
        first_result = await self.call_tool("check_session")
        second_result = await self.call_tool("check_session")

        # THEN
        self.assertFalse(first_result.structured_content["signed_in"])
        self.assertFalse(second_result.structured_content["signed_in"])
        self.assertEqual(2, session_check.call_count)

    async def test_check_session_reuses_accepted_session(self):
        # GIVEN
        mock_login = self.given_saved_session()
        self.given_page_exists(self.test_config.constants.ORDER_HISTORY_URL, "orders/order-history-2018-0.html")

        # WHEN
        first_result = await self.call_tool("check_session")
        second_result = await self.call_tool("check_session")

        # THEN
        self.assertTrue(first_result.structured_content["signed_in"])
        self.assertTrue(second_result.structured_content["signed_in"])
        self.assertEqual(1, mock_login.call_count)
        self.assertEqual(2, len(self.responses.calls))

    async def test_check_session_unknown_when_amazon_unreachable(self):
        # GIVEN
        self.given_saved_session()
        history_response = self.responses.add(responses.GET, self.test_config.constants.ORDER_HISTORY_URL,
                                              status=503)

        # WHEN
        result = await self.call_tool("check_session")

        # THEN
        self.assertFalse(result.is_error)
        self.assertEqual(("https://www.amazon.com", None, True, None),
                         tuple(result.structured_content[key] for key in ("site", "signed_in", "default", "sign_in")))
        self.assertIn("Could not check the session on amazon.com.", result.structured_content["error"])
        self.assertEqual(1, history_response.call_count)

    async def test_check_session_checks_every_site_with_saved_session(self):
        # GIVEN
        self.given_saved_session("amazon.com", "amazon.de")
        self.given_page_exists(self.test_config.constants.ORDER_HISTORY_URL, "orders/order-history-2018-0.html")
        self.responses.add(responses.GET, "https://www.amazon.de/your-orders/orders", status=302,
                           headers={"Location": "https://www.amazon.de/ap/signin"})
        self.responses.add(responses.GET, "https://www.amazon.de/ap/signin", status=200)

        # WHEN
        result = await self.call_tool("check_session")

        # THEN
        self.assertFalse(result.is_error)
        signed_in = {"signed_in": True, "site": "https://www.amazon.com", "default": True, "sign_in": None,
                     "error": None}
        signed_out = {"signed_in": False, "site": "https://www.amazon.de", "default": False,
                      "sign_in": "Offer to sign the user in with `sign_in` and `site` set to `amazon.de`, or they "
                                 "can run `uvx amazon-orders --domain amazon.de login --browser` in a terminal.",
                      "error": None}
        self.assertEqual({**signed_in, "sites": [signed_in, signed_out], "account": "default",
                          "accounts": ["default"]}, result.structured_content)

    async def test_check_session_on_site(self):
        # GIVEN
        self.given_saved_session("amazon.com", "amazon.de")
        self.given_page_exists("https://www.amazon.de/your-orders/orders", "orders/order-history-2018-0.html")

        # WHEN
        result = await self.call_tool("check_session", {"site": "amazon.de"})

        # THEN
        self.assertFalse(result.is_error)
        signed_in = {"signed_in": True, "site": "https://www.amazon.de", "default": False, "sign_in": None,
                     "error": None}
        self.assertEqual({**signed_in, "sites": [signed_in], "account": "default", "accounts": ["default"]},
                         result.structured_content)

    async def test_check_session_on_unknown_site(self):
        # WHEN
        result = await self.call_tool("check_session", {"site": "ebay.com"})

        # THEN
        self.assert_tool_error(result, "\"ebay.com\" isn't an Amazon site that can be read.")

    async def test_site_accepts_identifier_check_session_returns(self):
        # GIVEN
        self.given_saved_session("amazon.com", "amazon.de")
        self.given_page_exists(self.test_config.constants.ORDER_HISTORY_URL, "orders/order-history-2018-0.html")
        self.given_page_exists("https://www.amazon.de/your-orders/orders", "orders/order-history-2018-0.html")
        site = (await self.call_tool("check_session")).structured_content["sites"][1]["site"]

        # WHEN
        result = await self.call_tool("check_session", {"site": site})

        # THEN
        self.assertEqual("https://www.amazon.de", site)
        self.assertFalse(result.is_error)
        self.assertEqual([(site, True)],
                         [(status["site"], status["signed_in"]) for status in result.structured_content["sites"]])

    async def test_check_session_reports_site_amazon_could_not_be_checked_on(self):
        # GIVEN
        self.given_saved_session("amazon.com", "amazon.de")
        self.given_page_exists(self.test_config.constants.ORDER_HISTORY_URL, "orders/order-history-2018-0.html")

        # WHEN
        result = await self.call_tool("check_session")

        # THEN
        self.assertFalse(result.is_error)
        self.assertTrue(result.structured_content["signed_in"])
        de_status = result.structured_content["sites"][1]
        self.assertEqual(("https://www.amazon.de", None, False),
                         (de_status["site"], de_status["signed_in"], de_status["default"]))
        self.assertIn("Could not check the session on amazon.de.", de_status["error"])

    @patch("amazonorders_mcp.server.has_display", return_value=True)
    @patch("amazonorders_mcp.session.PlaywrightBrowserLogin")
    async def test_sign_in_on_site(self, mock_browser_login, mock_has_display):
        # WHEN
        result = await self.call_tool("sign_in", {"site": "amazon.de"})

        # THEN
        self.assertFalse(result.is_error)
        signed_in = {"signed_in": True, "site": "https://www.amazon.de", "default": False, "sign_in": None,
                     "error": None}
        self.assertEqual({**signed_in, "sites": [signed_in], "account": "default", "accounts": ["default"]},
                         result.structured_content)
        amazon_session = mock_browser_login.call_args.args[0]
        self.assertEqual("https://www.amazon.de", amazon_session.config.constants.BASE_URL)
        self.assertEqual(os.path.join(self.config_dir, "cookies.amazon.de.json"),
                         amazon_session.config.cookie_jar_path)
        mock_browser_login.return_value.login.assert_called_once_with(ANY)

    @patch("amazonorders_mcp.server.has_display", return_value=True)
    async def test_sign_in_on_unknown_site(self, mock_has_display):
        # WHEN
        result = await self.call_tool("sign_in", {"site": "ebay.com"})

        # THEN
        self.assert_tool_error(result, "\"ebay.com\" isn't an Amazon site that can be read.")

    @patch("amazonorders_mcp.server.has_display", return_value=True)
    @patch("amazonorders_mcp.session.PlaywrightBrowserLogin")
    async def test_sign_in_opens_browser_window(self, mock_browser_login, mock_has_display):
        # WHEN
        result = await self.call_tool("sign_in")

        # THEN
        self.assertFalse(result.is_error)
        signed_in = {"signed_in": True, "site": "https://www.amazon.com", "default": True, "sign_in": None,
                     "error": None}
        self.assertEqual({**signed_in, "sites": [signed_in], "account": "default", "accounts": ["default"]},
                         result.structured_content)
        mock_browser_login.return_value.login.assert_called_once_with(SIGN_IN_TIMEOUT)

    @patch("amazonorders_mcp.server.has_display", return_value=False)
    async def test_sign_in_on_unknown_site_without_display(self, mock_has_display):
        # WHEN
        result = await self.call_tool("sign_in", {"site": "ebay.com"})

        # THEN
        self.assert_tool_error(result, "\"ebay.com\" isn't an Amazon site that can be read.")

    @patch("amazonorders_mcp.server.has_display", return_value=False)
    @patch("amazonorders_mcp.session.PlaywrightBrowserLogin")
    async def test_sign_in_on_site_without_display_names_the_site(self, mock_browser_login, mock_has_display):
        # WHEN
        result = await self.call_tool("sign_in", {"site": "amazon.de"})

        # THEN
        self.assert_tool_error(result, "There's no display where the server runs",
                               "`uvx amazon-orders --domain amazon.de login`")
        mock_browser_login.assert_not_called()

    @patch("amazonorders_mcp.server.has_display", return_value=False)
    @patch("amazonorders_mcp.session.PlaywrightBrowserLogin")
    async def test_sign_in_without_display_says_how_to_sign_in(self, mock_browser_login, mock_has_display):
        # WHEN
        result = await self.call_tool("sign_in", {"browser": "chromium"})

        # THEN
        self.assert_tool_error(result, "There's no display where the server runs", f"`{HEADLESS_SIGN_IN_COMMAND}`",
                               "the server's config directory", AUTOMATED_SIGN_IN_DOCS_URL)
        mock_browser_login.assert_not_called()
        self.assertFalse(os.path.exists(self.test_config.config_path))

    async def test_get_orders_without_saved_session(self):
        # WHEN
        result = await self.call_tool("get_orders")

        # THEN
        self.assert_tool_error(result, "There's no saved Amazon session.", SIGN_IN_COMMAND)

    @patch("amazonorders_mcp.server.AmazonOrders")
    async def test_get_orders(self, mock_amazon_orders):
        # GIVEN
        self.given_saved_session()
        mock_amazon_orders.return_value.get_orders_page.return_value = PagedResults(
            self.given_entities({"order_number": "112-0000000-0000001"}, {"order_number": "112-0000000-0000002"}),
            {"start_index": 10, "time_filter": "last30", "order_filter": None})

        # WHEN
        result = await self.call_tool("get_orders", {"time_filter": "last30", "full_details": True})

        # THEN
        self.assertFalse(result.is_error)
        self.assertEqual({"items": [{"order_number": "112-0000000-0000001"},
                                    {"order_number": "112-0000000-0000002"}],
                          "cursor": {"start_index": 10, "time_filter": "last30", "order_filter": None},
                          "has_more": True}, result.structured_content)
        mock_amazon_orders.return_value.get_orders_page.assert_called_once_with(
            year=None, start_index=None, full_details=True, time_filter="last30", order_filter=None,
            family_member_id=None, limit=DEFAULT_LIMIT, cursor=None, progress_with_total=ANY)

    @patch("amazonorders_mcp.server.AmazonOrders")
    async def test_get_orders_with_none_says_where_else_to_look(self, mock_amazon_orders):
        # GIVEN
        self.given_saved_session()
        mock_amazon_orders.return_value.get_orders_page.return_value = PagedResults([], None)

        # WHEN
        result = await self.call_tool("get_orders", {})

        # THEN
        self.assertFalse(result.is_error)
        self.assertEqual([], result.structured_content["items"])
        self.assertIn(f"No orders so far in {date.today().year}", result.structured_content["note"])
        self.assertIn("`digital`", result.structured_content["note"])

    @patch("amazonorders_mcp.server.AmazonOrders")
    async def test_get_orders_with_none_for_a_year_only_mentions_digital_orders(self, mock_amazon_orders):
        # GIVEN
        self.given_saved_session()
        mock_amazon_orders.return_value.get_orders_page.return_value = PagedResults([], None)

        # WHEN
        result = await self.call_tool("get_orders", {"year": 2019})

        # THEN
        note = result.structured_content["note"]
        self.assertNotIn("No orders so far", note)
        self.assertIn("`digital`", note)

    @patch("amazonorders_mcp.server.AmazonOrders")
    async def test_get_orders_with_every_filter_set_adds_no_note(self, mock_amazon_orders):
        # GIVEN
        self.given_saved_session()
        mock_amazon_orders.return_value.get_orders_page.return_value = PagedResults([], None)

        # WHEN
        result = await self.call_tool("get_orders", {"year": 2019, "order_filter": "digital"})

        # THEN
        self.assertNotIn("note", result.structured_content)

    @patch("amazonorders_mcp.server.AmazonOrders")
    async def test_get_invoices_says_to_hand_over_links_now(self, mock_amazon_orders):
        # GIVEN
        self.given_saved_session()
        mock_amazon_orders.return_value.get_invoices.return_value = self.given_entities(
            {"title": "Printable Order Summary", "link": "https://www.amazon.com/summary"})

        # WHEN
        result = await self.call_tool("get_invoices", {"order_id": "112-0000000-0000001"})

        # THEN
        self.assertFalse(result.is_error)
        self.assertEqual(INVOICE_LINKS_NOTE, result.structured_content["note"])

    @patch("amazonorders_mcp.server.AmazonOrders")
    async def test_get_invoices_without_any_adds_no_note(self, mock_amazon_orders):
        # GIVEN
        self.given_saved_session()
        mock_amazon_orders.return_value.get_invoices.return_value = []

        # WHEN
        result = await self.call_tool("get_invoices", {"order_id": "112-0000000-0000001"})

        # THEN
        self.assertEqual({"items": []}, result.structured_content)

    @patch("amazonorders_mcp.server.AmazonOrders")
    async def test_download_invoice_returns_the_document(self, mock_amazon_orders):
        # GIVEN
        self.given_saved_session()
        invoices = self.given_invoices()
        mock_amazon_orders.return_value.get_invoices.return_value = invoices
        mock_amazon_orders.return_value.download_invoice.return_value = b"%PDF-1.7 an invoice"

        # WHEN
        result = await self.call_tool("download_invoice", {"order_id": "302-0000000-0000001", "index": 1})

        # THEN
        self.assertFalse(result.is_error)
        mock_amazon_orders.return_value.get_invoices.assert_called_once_with("302-0000000-0000001")
        mock_amazon_orders.return_value.download_invoice.assert_called_once_with(invoices[1])
        self.assertEqual({"order_number": "302-0000000-0000001", "format": "pdf", "name": "Invoice 1",
                          "link": "https://www.amazon.de/invoice.pdf", "is_credit_note": False},
                         result.structured_content)
        self.assertEqual(result.structured_content, json.loads(result.content[0].text))
        resource = result.content[-1].resource
        self.assertEqual("application/pdf", resource.mime_type)
        self.assertEqual(b"%PDF-1.7 an invoice", base64.b64decode(resource.blob))
        self.assertEqual("amazon-orders://orders/302-0000000-0000001/invoices/1", str(resource.uri))

    @patch("amazonorders_mcp.server.AmazonOrders")
    async def test_download_invoice_defaults_to_the_printable_order_summary(self, mock_amazon_orders):
        # GIVEN
        self.given_saved_session()
        invoices = self.given_invoices()
        mock_amazon_orders.return_value.get_invoices.return_value = invoices
        mock_amazon_orders.return_value.download_invoice.return_value = b"<html>summary</html>"

        # WHEN
        result = await self.call_tool("download_invoice", {"order_id": "302-0000000-0000001"})

        # THEN
        self.assertFalse(result.is_error)
        mock_amazon_orders.return_value.download_invoice.assert_called_once_with(invoices[0])
        self.assertEqual("text/html", result.content[-1].resource.mime_type)
        self.assertEqual(b"<html>summary</html>", base64.b64decode(result.content[-1].resource.blob))

    @patch("amazonorders_mcp.server.AmazonOrders")
    async def test_download_invoice_past_the_last_document(self, mock_amazon_orders):
        # GIVEN
        self.given_saved_session()
        mock_amazon_orders.return_value.get_invoices.return_value = self.given_invoices()

        # WHEN
        result = await self.call_tool("download_invoice", {"order_id": "302-0000000-0000001", "index": 2})

        # THEN
        self.assert_tool_error(result, "Order 302-0000000-0000001 has no invoice document at `index` 2.")
        mock_amazon_orders.return_value.download_invoice.assert_not_called()

    async def test_download_invoice_publishes_its_document_schema(self):
        # GIVEN
        server = create_server(self.saved_session)

        # WHEN
        async with Client(server) as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}

        # THEN
        self.assertLessEqual({"order_number", "format", "name", "link", "is_credit_note"},
                             set(tools["download_invoice"].output_schema["properties"]))

    @patch("amazonorders_mcp.server.AmazonOrders")
    async def test_download_invoice_reports_amazon_errors(self, mock_amazon_orders):
        # GIVEN
        self.given_saved_session()
        mock_amazon_orders.return_value.get_invoices.return_value = self.given_invoices()
        mock_amazon_orders.return_value.download_invoice.side_effect = AmazonOrdersError(
            "Invoice \"Invoice 1\" of Order 302-0000000-0000001 returned Content-Type \"text/html\", not a PDF.")

        # WHEN
        result = await self.call_tool("download_invoice", {"order_id": "302-0000000-0000001", "index": 1})

        # THEN
        self.assert_tool_error(result, "not a PDF")

    def given_invoices(self):
        summary = {"order_number": "302-0000000-0000001", "format": "html", "name": "Printable Order Summary",
                   "link": "https://www.amazon.de/summary", "is_credit_note": False}
        invoice = {"order_number": "302-0000000-0000001", "format": "pdf", "name": "Invoice 1",
                   "link": "https://www.amazon.de/invoice.pdf", "is_credit_note": False}
        invoices = self.given_entities(summary, invoice)
        for mock_invoice, invoice_dict in zip(invoices, (summary, invoice)):
            for field, value in invoice_dict.items():
                setattr(mock_invoice, field, value)
        return invoices

    @patch("amazonorders_mcp.server.AmazonOrders")
    async def test_get_orders_lists_household_members(self, mock_amazon_orders):
        # GIVEN
        self.given_saved_session()
        mock_amazon_orders.return_value.get_orders_page.return_value = Orders(
            self.given_entities({"order_number": "112-0000000-0000001"}), None,
            self.given_entities({"id": "A1EXAMPLETEEN1", "name": "Jane Doe"}))

        # WHEN
        result = await self.call_tool("get_orders")

        # THEN
        self.assertFalse(result.is_error)
        self.assertEqual({"household_members": [{"id": "A1EXAMPLETEEN1", "name": "Jane Doe"}],
                          "items": [{"order_number": "112-0000000-0000001"}], "cursor": None, "has_more": False},
                         result.structured_content)

    @patch("amazonorders_mcp.server.AmazonOrders")
    async def test_get_orders_from_cursor(self, mock_amazon_orders):
        # GIVEN
        self.given_saved_session()
        cursor = {"start_index": 10, "time_filter": "year-2026", "order_filter": None}
        mock_amazon_orders.return_value.get_orders_page.return_value = PagedResults(
            self.given_entities({"order_number": "112-0000000-0000011"}), None)

        # WHEN
        result = await self.call_tool("get_orders", {"cursor": cursor, "limit": None})

        # THEN
        self.assertFalse(result.is_error)
        self.assertEqual({"items": [{"order_number": "112-0000000-0000011"}], "cursor": None, "has_more": False},
                         result.structured_content)
        mock_amazon_orders.return_value.get_orders_page.assert_called_once_with(
            year=None, start_index=None, full_details=False, time_filter=None, order_filter=None,
            family_member_id=None, limit=None, cursor=cursor, progress_with_total=ANY)

    @patch("amazonorders_mcp.server.AmazonOrders")
    async def test_get_orders_on_site(self, mock_amazon_orders):
        # GIVEN
        self.given_saved_session("amazon.com", "amazon.de")
        mock_amazon_orders.return_value.get_orders_page.return_value = PagedResults(
            self.given_entities({"order_number": "302-0000000-0000001"}), None)

        # WHEN
        result = await self.call_tool("get_orders", {"site": "amazon.de", "limit": 1})

        # THEN
        self.assertFalse(result.is_error)
        self.assertEqual({"items": [{"order_number": "302-0000000-0000001"}], "cursor": None, "has_more": False},
                         result.structured_content)
        amazon_session = mock_amazon_orders.call_args.args[0]
        self.assertEqual("https://www.amazon.de", amazon_session.config.constants.BASE_URL)
        self.assertEqual(os.path.join(self.config_dir, "cookies.amazon.de.json"),
                         amazon_session.config.cookie_jar_path)

    @patch("amazonorders_mcp.server.AmazonOrders")
    async def test_get_orders_on_default_site(self, mock_amazon_orders):
        # GIVEN
        self.given_saved_session("amazon.com", "amazon.de")
        mock_amazon_orders.return_value.get_orders_page.return_value = PagedResults([], None)

        # WHEN
        result = await self.call_tool("get_orders")

        # THEN
        self.assertFalse(result.is_error)
        amazon_session = mock_amazon_orders.call_args.args[0]
        self.assertIs(self.test_config, amazon_session.config)
        self.assertEqual("https://www.amazon.com", amazon_session.config.constants.BASE_URL)

    async def test_get_order_on_site_without_saved_session(self):
        # GIVEN
        self.given_saved_session()

        # WHEN
        result = await self.call_tool("get_order", {"order_id": "302-0000000-0000001", "site": "amazon.es"})

        # THEN
        self.assert_tool_error(result, "There's no saved Amazon session.", "`site` set to `amazon.es`",
                               "`uvx amazon-orders --domain amazon.es login --browser`")

    async def test_get_order_on_unknown_site(self):
        # WHEN
        result = await self.call_tool("get_order", {"order_id": "302-0000000-0000001", "site": "amazon.example"})

        # THEN
        self.assert_tool_error(result, "\"amazon.example\" isn't an Amazon site that can be read. Supported sites: ")

    @patch("amazonorders_mcp.server.AmazonOrders")
    async def test_get_orders_reports_progress(self, mock_amazon_orders):
        # GIVEN
        self.given_saved_session()

        def get_orders_page(**kwargs):
            kwargs["progress_with_total"](10, 12)
            kwargs["progress_with_total"](12, 12)
            return PagedResults([], None)

        mock_amazon_orders.return_value.get_orders_page.side_effect = get_orders_page
        reported = []

        async def progress_callback(progress, total, message):
            reported.append((progress, total, message))

        # WHEN
        result = await self.call_tool("get_orders", progress_callback=progress_callback)

        # THEN
        self.assertFalse(result.is_error)
        self.assertEqual([(10, 12, "10 of 12 Orders found so far ..."), (12, 12, "12 of 12 Orders found so far ...")],
                         reported)

    @patch("amazonorders_mcp.server.AmazonOrders")
    async def test_get_order(self, mock_amazon_orders):
        # GIVEN
        self.given_saved_session()
        mock_amazon_orders.return_value.get_order.return_value = self.given_entities(
            {"order_number": "112-0000000-0000001"})[0]

        # WHEN
        result = await self.call_tool("get_order", {"order_id": "112-0000000-0000001"})

        # THEN
        self.assertFalse(result.is_error)
        self.assertEqual({"order_number": "112-0000000-0000001"}, result.structured_content)
        mock_amazon_orders.return_value.get_order.assert_called_once_with("112-0000000-0000001")

    @patch("amazonorders_mcp.server.AmazonOrders")
    async def test_search_orders(self, mock_amazon_orders):
        # GIVEN
        self.given_saved_session()
        next_page = {"next_page": "https://www.amazon.com/your-orders/search?page=2&search=example"}
        mock_amazon_orders.return_value.search_orders_page.return_value = PagedResults(
            self.given_entities({"order_number": "112-0000000-0000001", "item": {"title": "Example Item"}}),
            next_page)

        # WHEN
        result = await self.call_tool("search_orders", {"query": "example"})

        # THEN
        self.assertFalse(result.is_error)
        self.assertEqual({"items": [{"order_number": "112-0000000-0000001", "item": {"title": "Example Item"}}],
                          "cursor": next_page, "has_more": True}, result.structured_content)
        mock_amazon_orders.return_value.search_orders_page.assert_called_once_with(
            query="example", limit=DEFAULT_LIMIT, cursor=None, progress=ANY)

    @patch("amazonorders_mcp.server.AmazonOrders")
    async def test_search_orders_next_batch(self, mock_amazon_orders):
        # GIVEN
        self.given_saved_session()
        next_page = {"next_page": "https://www.amazon.com/your-orders/search?page=2&search=example"}
        mock_amazon_orders.return_value.search_orders_page.return_value = PagedResults([], None)

        # WHEN
        result = await self.call_tool("search_orders", {"query": "example", "limit": 5, "cursor": next_page})

        # THEN
        self.assertFalse(result.is_error)
        self.assertEqual({"items": [], "cursor": None, "has_more": False}, result.structured_content)
        mock_amazon_orders.return_value.search_orders_page.assert_called_once_with(
            query="example", limit=5, cursor=next_page, progress=ANY)

    @patch("amazonorders_mcp.server.AmazonTransactions")
    async def test_get_transactions(self, mock_amazon_transactions):
        # GIVEN
        self.given_saved_session()
        mock_amazon_transactions.return_value.get_transactions_page.return_value = PagedResults(
            self.given_entities({"grand_total": -12.99}), None)

        # WHEN
        result = await self.call_tool("get_transactions", {"days": 30})

        # THEN
        self.assertFalse(result.is_error)
        self.assertEqual({"items": [{"grand_total": -12.99}], "cursor": None, "has_more": False},
                         result.structured_content)
        mock_amazon_transactions.return_value.get_transactions_page.assert_called_once_with(
            days=30, order_id=None, limit=DEFAULT_LIMIT, cursor=None, progress=ANY)

    def given_transaction(self, grand_total, completed_date, order_number="112-0000000-0000001", last_four="1234"):
        transaction = {"grand_total": grand_total, "completed_date": completed_date.isoformat(),
                       "payment_method_last_4": last_four, "order_number": order_number}
        return MagicMock(grand_total=grand_total, completed_date=completed_date, order_number=order_number,
                         payment_method_last_4=last_four,
                         **{"to_dict.return_value": {k: v for k, v in transaction.items() if v is not None}})

    @patch("amazonorders_mcp.server.AmazonOrders")
    @patch("amazonorders_mcp.server.AmazonTransactions")
    async def test_find_charge(self, mock_amazon_transactions, mock_amazon_orders):
        # GIVEN
        self.given_saved_session()
        charge_date = date.today() - timedelta(days=10)
        mock_amazon_transactions.return_value.get_transactions.return_value = [
            self.given_transaction(-12.99, charge_date - timedelta(days=2)),
            self.given_transaction(-13.99, charge_date, order_number="112-0000000-0000002"),
            self.given_transaction(-12.99, charge_date - timedelta(days=CHARGE_WINDOW_DAYS + 1),
                                   order_number="112-0000000-0000003"),
        ]
        mock_amazon_orders.return_value.get_order.return_value = self.given_entities(
            {"order_number": "112-0000000-0000001", "items": [{"title": "Example Item"}]})[0]

        # WHEN
        result = await self.call_tool("find_charge", {"amount": -12.99, "charge_date": charge_date.isoformat()})

        # THEN
        self.assertFalse(result.is_error)
        self.assertEqual({"items": [{"grand_total": -12.99,
                                     "completed_date": (charge_date - timedelta(days=2)).isoformat(),
                                     "payment_method_last_4": "1234", "order_number": "112-0000000-0000001",
                                     "order": {"order_number": "112-0000000-0000001",
                                               "items": [{"title": "Example Item"}]}}]},
                         result.structured_content)
        mock_amazon_transactions.return_value.get_transactions.assert_called_once_with(
            days=10 + CHARGE_WINDOW_DAYS + 1, progress=ANY)
        mock_amazon_orders.return_value.get_order.assert_called_once_with("112-0000000-0000001")

    @patch("amazonorders_mcp.server.AmazonOrders")
    @patch("amazonorders_mcp.server.AmazonTransactions")
    async def test_find_charge_matches_a_refund_whatever_its_sign(self, mock_amazon_transactions, mock_amazon_orders):
        # GIVEN
        self.given_saved_session()
        mock_amazon_transactions.return_value.get_transactions.return_value = [
            self.given_transaction(12.99, date.today())]
        mock_amazon_orders.return_value.get_order.return_value = self.given_entities(
            {"order_number": "112-0000000-0000001"})[0]

        # WHEN
        result = await self.call_tool("find_charge", {"amount": -12.99, "charge_date": date.today().isoformat()})

        # THEN
        self.assertFalse(result.is_error)
        self.assertEqual([12.99], [match["grand_total"] for match in result.structured_content["items"]])

    @patch("amazonorders_mcp.server.AmazonOrders")
    @patch("amazonorders_mcp.server.AmazonTransactions")
    async def test_find_charge_on_a_card(self, mock_amazon_transactions, mock_amazon_orders):
        # GIVEN
        self.given_saved_session()
        mock_amazon_transactions.return_value.get_transactions.return_value = [
            self.given_transaction(-12.99, date.today(), order_number="112-0000000-0000001", last_four="1234"),
            self.given_transaction(-12.99, date.today(), order_number="112-0000000-0000002", last_four="9876")]
        mock_amazon_orders.return_value.get_order.return_value = self.given_entities(
            {"order_number": "112-0000000-0000002"})[0]

        # WHEN
        result = await self.call_tool("find_charge", {"amount": 12.99, "charge_date": date.today().isoformat(),
                                                      "last_four": "9876"})

        # THEN
        self.assertFalse(result.is_error)
        self.assertEqual(["112-0000000-0000002"],
                         [match["order_number"] for match in result.structured_content["items"]])

    @patch("amazonorders_mcp.server.AmazonOrders")
    @patch("amazonorders_mcp.server.AmazonTransactions")
    async def test_find_charge_without_an_order_number(self, mock_amazon_transactions, mock_amazon_orders):
        # GIVEN
        self.given_saved_session()
        mock_amazon_transactions.return_value.get_transactions.return_value = [
            self.given_transaction(-12.99, date.today(), order_number=None)]

        # WHEN
        result = await self.call_tool("find_charge", {"amount": 12.99, "charge_date": date.today().isoformat()})

        # THEN
        self.assertFalse(result.is_error)
        self.assertNotIn("order", result.structured_content["items"][0])
        mock_amazon_orders.return_value.get_order.assert_not_called()

    @patch("amazonorders_mcp.server.AmazonTransactions")
    async def test_find_charge_without_a_match(self, mock_amazon_transactions):
        # GIVEN
        self.given_saved_session()
        mock_amazon_transactions.return_value.get_transactions.return_value = [
            self.given_transaction(-13.99, date(2026, 11, 10))]

        # WHEN
        result = await self.call_tool("find_charge", {"amount": 12.99, "charge_date": "2026-11-10",
                                                      "last_four": "1234"})

        # THEN
        self.assertFalse(result.is_error)
        self.assertEqual({"items": [],
                          "note": f"No Transaction of 12.99 completed within {CHARGE_WINDOW_DAYS} days of 2026-11-10 "
                                  "on the card ending in 1234. A larger `window_days`, or another `site`, may find "
                                  "it."},
                         result.structured_content)

    async def test_find_charge_publishes_its_matches_with_their_orders(self):
        # GIVEN
        server = create_server(self.saved_session)

        # WHEN
        async with Client(server) as client:
            tool = next(tool for tool in (await client.list_tools()).tools if tool.name == "find_charge")

        # THEN
        transaction = tool.output_schema["properties"]["items"]["items"]
        self.assertEqual(SCHEMA["tools"]["get_transactions"]["output_schema"]["properties"]["items"]["items"]
                         ["properties"]["grand_total"], transaction["properties"]["grand_total"])
        self.assertNotIn("properties", transaction["properties"]["order"])
        self.assertIn("`get_order`", transaction["properties"]["order"]["description"])

    async def test_prompts(self):
        # GIVEN
        server = create_server(self.saved_session)

        # WHEN
        async with Client(server) as client:
            listed = {prompt.name: prompt for prompt in (await client.list_prompts()).prompts}
            texts = {name: (await client.get_prompt(name)).messages[0].content.text for name in listed}

        # THEN
        self.assertEqual({"review_spending": SPENDING_PROMPT, "find_returns": RETURNS_PROMPT,
                          "track_deliveries": DELIVERIES_PROMPT, "explain_charge": CHARGE_PROMPT}, texts)
        self.assertTrue(all(prompt.title and prompt.description for prompt in listed.values()))

    @patch("amazonorders_mcp.server.AmazonGiftCards")
    async def test_get_gift_cards(self, mock_amazon_gift_cards):
        # GIVEN
        self.given_saved_session()
        next_page = {"next_page_url": "https://www.amazon.com/gc/balance?next=2", "min_date": "2025-10-23"}
        mock_amazon_gift_cards.return_value.get_gift_cards_page.return_value = GiftCards(
            self.given_entities({"amount": 25.0}), next_page, 12.5)

        # WHEN
        result = await self.call_tool("get_gift_cards")

        # THEN
        self.assertFalse(result.is_error)
        self.assertEqual({"balance": 12.5, "items": [{"amount": 25.0}], "cursor": next_page, "has_more": True},
                         result.structured_content)
        mock_amazon_gift_cards.return_value.get_gift_cards_page.assert_called_once_with(
            days=365, limit=DEFAULT_LIMIT, cursor=None, progress=ANY)

    @patch("amazonorders_mcp.server.AmazonOrders")
    async def test_expired_session_says_to_sign_in_and_is_rechecked(self, mock_amazon_orders):
        # GIVEN
        mock_login = self.given_saved_session()
        mock_amazon_orders.return_value.get_orders_page.side_effect = [
            AmazonOrdersAuthRedirectError("Amazon redirected to sign-in."), PagedResults([], None)]

        # WHEN
        expired_result = await self.call_tool("get_orders")
        retried_result = await self.call_tool("get_orders")

        # THEN
        self.assert_tool_error(expired_result, "Amazon redirected to sign-in.", SIGN_IN_COMMAND)
        self.assertFalse(retried_result.is_error)
        self.assertEqual(2, mock_login.call_count)

    @patch("amazonorders_mcp.server.AmazonOrders")
    async def test_error_context_is_passed_back(self, mock_amazon_orders):
        # GIVEN
        self.given_saved_session()
        mock_amazon_orders.return_value.get_orders_page.side_effect = AmazonOrdersError(
            "Order history couldn't be parsed.", meta={"index": 10})

        # WHEN
        result = await self.call_tool("get_orders")

        # THEN
        self.assert_tool_error(result, "Order history couldn't be parsed.", "Context: {\"index\": 10}")

    @patch("amazonorders_mcp.server.AmazonOrders")
    async def test_unavailable_error_is_passed_back(self, mock_amazon_orders):
        # GIVEN
        self.given_saved_session()
        mock_amazon_orders.return_value.get_order.side_effect = AmazonOrdersUnavailableError(
            "Amazon could not load Order 112-0000000-0000001. Wait a bit before trying again.",
            meta={"amazon_message": "We're unable to load your order details right now."})

        # WHEN
        result = await self.call_tool("get_order", {"order_id": "112-0000000-0000001"})

        # THEN
        self.assert_tool_error(result, "Wait a bit before trying again.",
                               "\"amazon_message\": \"We're unable to load your order details right now.\"")
