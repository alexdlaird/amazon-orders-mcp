# SPDX-License-Identifier: MIT

import copy
import logging
import os
import subprocess
import sys
import threading
from contextlib import ExitStack
from typing import Any, Callable, Dict, List, Optional, Tuple, TypeVar, Union
from urllib.parse import urlparse

from amazonauth.contrib.browser.playwright import PlaywrightBrowserLogin
from amazonauth.exception import AmazonAuthRedirectError
from amazonauth.region_data import REGION_SITES
from amazonauth.session import AmazonSessionResponse, IODefault
from amazonorders.conf import AmazonOrdersConfig
from amazonorders.exception import AmazonOrdersAuthError, AmazonOrdersBrowserNotInstalledError, AmazonOrdersError
from amazonorders.session import AmazonSession
from amazonorders.util import to_type
from requests import Response

NO_JAVASCRIPT_PATH = "/nojavascript"

logger = logging.getLogger(__name__)

#: The command that signs in from a terminal, for a client that can't use the ``sign_in`` tool.
SIGN_IN_COMMAND = "uvx amazon-orders login --browser"

#: The command that signs in without a browser window, with the user's credentials, where there's no display.
HEADLESS_SIGN_IN_COMMAND = "uvx amazon-orders login"

#: What a sign-in reports while it waits for the user.
WAITING_TO_SIGN_IN_STATUS = "Waiting for the user to sign in to Amazon ..."

#: How many seconds the user has to sign in, kept short enough that a client's tool call doesn't time out first.
SIGN_IN_TIMEOUT = 120

#: The config keys that are the user's choice, changed only when they ask, and saved.
PREFERENCE_KEYS: Tuple[str, ...] = ("domain", "account", "browser")

#: The config keys the assistant may adjust when calls keep failing, for this server run unless saved.
TUNING_KEYS: Tuple[str, ...] = ("request_timeout", "browser_timeout", "thread_pool_size", "connection_pool_size",
                                "max_auth_attempts", "max_cookie_attempts", "cookie_reattempt_wait",
                                "auth_reattempt_wait", "bs4_parser", "warn_on_missing_required_field")

T = TypeVar("T")


class StderrIO(IODefault):
    """
    I/O for running over stdio, where ``stdout`` carries the MCP protocol and nobody is there to answer a prompt.
    Echoes go to ``stderr``, and a prompt raises instead of waiting for input.
    """

    def echo(self,
             msg: str,
             **kwargs: Any) -> None:
        print(msg, file=sys.stderr)

    def prompt(self,
               msg: str,
               type: Optional[Any] = None,
               **kwargs: Any) -> Any:
        raise AmazonOrdersAuthError(f"Amazon asked for input (\"{msg}\"), which the MCP server can't give.")


class SavedSession:
    """
    The Amazon sessions ``amazon-orders`` saved when the user signed in, shared by every tool call. A tool call only
    ever reuses one: no sign-in form is ever submitted, so credentials are never used and no browser is opened. If
    there's no saved session, or it has expired, an :class:`~amazonorders.exception.AmazonOrdersAuthError` is raised,
    and the user signs in again with :meth:`sign_in`, or with :data:`SIGN_IN_COMMAND` in a terminal.

    Each Amazon site, like amazon.com or amazon.de, has its own orders and its own sign-in, so each has its own
    session, made when it's first used. The default site is the config's ``domain``, and another site's session has
    the same config, but for that site. ``amazon-orders`` keeps each site's session in its own cookie jar (e.g.
    ``cookies.amazon.de.json``), so ``uvx amazon-orders --domain amazon.de login`` signs in to a site from a terminal.

    Each Amazon account the user signed in to, like a partner's own, has its own sessions the same way, one for each
    site. The default account is the config's ``account``, and ``uvx amazon-orders --account spouse login`` signs in
    to another from a terminal.

    Calls to a site and account are serialized, since an :class:`~amazonorders.session.AmazonSession` isn't made for
    concurrent use, but calls to different sites or accounts can run at the same time, since their sessions share
    nothing. After Amazon rejects a session, it's loaded again from disk, so a sign-in saved meanwhile (e.g. by the
    CLI's ``login``) is used, and the rejected call is retried once with it.

    :param config: The config to use, by default the same one the ``amazon-orders`` CLI uses.
    """

    def __init__(self,
                 config: Optional[AmazonOrdersConfig] = None) -> None:
        self.config: Optional[AmazonOrdersConfig] = config
        self._site_sessions: Dict[Tuple[str, str], _SiteSession] = {}
        self._lock = threading.Lock()

    def run(self,
            call: Callable[[AmazonSession], T],
            site: Optional[str] = None,
            account: Optional[str] = None) -> T:
        """
        Run a call with a site's signed-in session, for an account.

        :param call: The call to make with the signed-in session.
        :param site: The Amazon site (e.g. ``amazon.de``), by default the config's ``domain``.
        :param account: The Amazon account (e.g. ``spouse``), by default the config's ``account``.
        :return: The call's result.
        :raises AmazonOrdersAuthError: If there's no saved session for the site and account, or it has expired.
        :raises AmazonOrdersError: If the site isn't an Amazon site that can be read, or the account can't be read.
        """
        site_session = self._site_session(site, account)
        with site_session.lock:
            return site_session.run(call)

    def run_with_session(self,
                         call: Callable[[AmazonSession], T],
                         site: Optional[str] = None,
                         account: Optional[str] = None) -> T:
        """
        Run a call with a site's session for an account, signed in or not. Like :meth:`run`, other calls to the site
        and account wait until it's done, but it's never retried, and what it does with the session is up to it.
        Anything it saves to the session is used by the next call, even if it raises. It can't call back into this
        ``SavedSession``, since it would wait on itself.

        :param call: The call to make with the session.
        :param site: The Amazon site (e.g. ``amazon.de``), by default the config's ``domain``.
        :param account: The Amazon account (e.g. ``spouse``), by default the config's ``account``.
        :return: The call's result.
        :raises AmazonOrdersError: If the site isn't an Amazon site that can be read, or the account can't be read.
        """
        site_session = self._site_session(site, account)
        with site_session.lock:
            return site_session.run_with_session(call)

    def sign_in(self,
                timeout: int = SIGN_IN_TIMEOUT,
                browser: Optional[str] = None,
                site: Optional[str] = None,
                account: Optional[str] = None) -> None:
        """
        Open a browser window for the user to sign in on Amazon's own page, then save the session. Credentials are
        never seen, and other calls to the site wait until the sign-in is done.

        :param timeout: The number of seconds the user has to sign in.
        :param browser: The browser to sign in with, which is saved to the config so it's only chosen once. A
            Playwright browser type that isn't installed yet is downloaded first. By default, an installed Chrome,
            then Edge, or a Chromium that's been downloaded.
        :param site: The Amazon site to sign in to (e.g. ``amazon.de``), by default the config's ``domain``.
        :param account: The Amazon account to sign in to (e.g. ``spouse``), by default the config's ``account``. An
            account with no saved session yet is added.
        :raises AmazonOrdersBrowserNotInstalledError: If no browser is installed to sign in with.
        :raises AmazonOrdersError: If a browser can't be downloaded, or the sign-in isn't completed in time, or Amazon
            doesn't accept it.
        """
        site = self.site(site)
        account = self.account(account)
        site_session = self._site_session(site, account)
        site_session.sign_in_status = WAITING_TO_SIGN_IN_STATUS
        if browser and browser != self.get_config()["preferences"]["browser"]:
            self.update_config("browser", browser)

        self.run_with_session(lambda session: site_session.sign_in(session, timeout, browser), site, account)

    def sign_in_status(self,
                       site: str,
                       account: str) -> str:
        """
        Get what an ongoing :meth:`sign_in` is doing, for the client to show while it waits. It never waits for a
        lock, so it can be called from the server's event loop.

        :param site: The Amazon site being signed in to, named as :meth:`site` names it.
        :param account: The Amazon account being signed in to, named as :meth:`account` names it.
        :return: The sign-in's status.
        """
        site_session = self._site_sessions.get((account, site))

        return site_session.sign_in_status if site_session else WAITING_TO_SIGN_IN_STATUS

    def get_config(self) -> Dict[str, Dict[str, Any]]:
        """
        Get the current value of each config key in :data:`PREFERENCE_KEYS` and :data:`TUNING_KEYS`.

        :return: The values, by key, under ``preferences`` and ``tuning``.
        """
        with self._lock:
            config = self._config()

            return {"preferences": {key: getattr(config, key) for key in PREFERENCE_KEYS},
                    "tuning": {key: getattr(config, key) for key in TUNING_KEYS}}

    def update_config(self,
                      key: str,
                      value: Union[str, int, float, bool, None],
                      save: Optional[bool] = None) -> Tuple[Any, bool]:
        """
        Change a config key in :data:`PREFERENCE_KEYS` or :data:`TUNING_KEYS`, for every site's session. A saved
        change is made with the ``amazon-orders`` CLI's ``update-config`` command, so the CLI follows it. A ``domain``
        is the default site, which must be an Amazon site ``amazon-orders`` knows, and an ``account`` the default
        account. Each site and account keeps its own saved session, so changing either signs nothing out.

        :param key: The config key.
        :param value: The new value, read as the CLI reads it.
        :param save: Whether to save the change, or only make it for this server run. By default, a preference is
            saved and tuning isn't.
        :return: The value now in effect, and whether it was saved.
        :raises AmazonOrdersError: If the key can't be changed, or the value isn't valid for it.
        """
        if key not in PREFERENCE_KEYS + TUNING_KEYS:
            raise AmazonOrdersError(f"\"{key}\" isn't a setting that can be changed. Settings that can: "
                                    f"{', '.join(PREFERENCE_KEYS + TUNING_KEYS)}.")

        text = "" if value is None else str(value)
        if key == "domain":
            text = _to_amazon_domain(text)

        saved = key in PREFERENCE_KEYS if save is None else save
        with self._lock, ExitStack() as site_locks:
            for site_session in self._site_sessions.values():
                site_locks.enter_context(site_session.lock)

            try:
                self._change_config(key, text, saved)
            finally:
                # Every site's config is the config or a copy of it, so each is made again with the change
                for site_session in self._site_sessions.values():
                    site_session.reset()

            return getattr(self._config(), key), saved

    def _change_config(self,
                       key: str,
                       text: str,
                       save: bool) -> None:
        config = self._config()
        if key == "domain":
            config.set_domain(text)
        else:
            config.update_config(key, to_type(text), save=False)
        if save:
            self._save_config(key, text)

    def site(self,
             site: Optional[str] = None) -> str:
        """
        Get an Amazon site's name, the way sites are named here.

        :param site: The Amazon site (e.g. ``amazon.de``, or ``https://www.amazon.de``), by default (or if empty)
            the config's ``domain``.
        :return: The site's name (e.g. ``amazon.de``).
        :raises AmazonOrdersError: If the site isn't an Amazon site that can be read.
        """
        with self._lock:
            default_site = self._config().site

        return default_site if not site or site == default_site else _to_amazon_domain(site)

    def account(self,
                account: Optional[str] = None) -> str:
        """
        Get an Amazon account's name, the way accounts are named here.

        :param account: The Amazon account (e.g. ``spouse``), by default (or if empty) the config's ``account``.
        :return: The account's name.
        """
        with self._lock:
            default_account = self._config().account

        return account.strip().lower() if account and account.strip() else default_account

    def accounts(self) -> List[str]:
        """
        Get the default account, then every other Amazon account that has a saved session on any site, signed in or
        not.

        :return: The accounts' names.
        """
        with self._lock:
            config = self._config()
            if config.environment_value("account"):
                return [config.account]

            return config.accounts()

    def sites(self,
              account: Optional[str] = None) -> List[str]:
        """
        Get the default site, then every other Amazon site that has a saved session (a cookie jar) for an account,
        signed in or not.

        :param account: The Amazon account, by default the config's ``account``.
        :return: The sites' names.
        :raises AmazonOrdersError: If the account can't be read.
        """
        account = self.account(account)
        with self._lock:
            config = self._config()
            default_site = config.site
            sites = [default_site]
            if config.environment_value("domain"):
                return sites

            account_config = self._site_config(default_site, account)
            # One copy, moved from site to site, finds each site's cookie jar as amazon-orders names it
            site_config = copy.deepcopy(account_config)
            for site in sorted(f"amazon.{suffix}" for suffix in REGION_SITES):
                if site == default_site:
                    continue
                site_config.set_domain(site)
                if site_config.cookie_jar_path == account_config.cookie_jar_path:
                    break
                if os.path.exists(site_config.cookie_jar_path):
                    sites.append(site)

            return sites

    def base_url(self,
                 site: Optional[str] = None,
                 account: Optional[str] = None) -> str:
        """
        Get the Amazon site a session is for.

        :param site: The Amazon site, by default the config's ``domain``.
        :param account: The Amazon account, by default the config's ``account``.
        :return: The Amazon site's base URL.
        """
        site_session = self._site_session(site, account)
        with site_session.lock:
            return site_session.config.constants.BASE_URL

    def _config(self) -> AmazonOrdersConfig:
        if self.config is None:
            self.config = AmazonOrdersConfig()

        return self.config

    def _site_session(self,
                      site: Optional[str],
                      account: Optional[str]) -> "_SiteSession":
        site_name = self.site(site)
        account_name = self.account(account)
        key = (account_name, site_name)
        with self._lock:
            self._config()
            if key not in self._site_sessions:
                self._site_sessions[key] = _SiteSession(lambda: self._site_config(site_name, account_name))

            return self._site_sessions[key]

    def _site_config(self,
                     site: str,
                     account: str) -> AmazonOrdersConfig:
        """
        Build a site's config for an account: the config itself for the default site and account, or else a copy of it
        for the other site or account. Only called while the site's lock is held, so the config isn't being changed.

        :raises AmazonOrdersError: If ``AMAZON_DOMAIN`` sets the site, or ``AMAZON_ACCOUNT`` the account, since an
            environment variable outranks every other config source, so every call reads that site or account. Or if
            the account's name isn't one an account can have. Or if the site would share the default site's cookie
            jar, as every site does with an explicit ``cookie_jar_path``, since signing in to one would then sign out
            of the other, which is also why another account can't be read then.
        """
        config = self._config()
        if site == config.site and account == config.account:
            return config

        if site != config.site and config.environment_value("domain"):
            raise AmazonOrdersError(f"{site} can't be read, since the AMAZON_DOMAIN environment variable sets the "
                                    f"site every call reads to {config.site}. To read several sites, unset it and set "
                                    "the default site with the domain setting instead.")
        if account != config.account and config.environment_value("account"):
            raise AmazonOrdersError(f"The \"{account}\" account can't be read, since the AMAZON_ACCOUNT environment "
                                    f"variable sets the account every call reads to \"{config.account}\". To read "
                                    "several accounts, unset it and set the default account with the account setting "
                                    "instead.")

        site_config = copy.deepcopy(config)
        site_config.set_domain(site)
        site_config.set_account(account)
        if site != config.site and site_config.cookie_jar_path == config.cookie_jar_path:
            raise AmazonOrdersError(f"{site} can't be read alongside {config.site}, since the cookie_jar_path setting "
                                    f"({config.cookie_jar_path}) keeps every site's session in one cookie jar. Leave "
                                    "it unset for each site to have its own.")

        return site_config

    def _save_config(self,
                     key: str,
                     value: str) -> None:
        command = [sys.executable, "-m", "amazonorders.cli"]
        if self.config:
            command += ["--config-path", self.config.config_path]
        command += ["update-config", key, value]

        result = subprocess.run(command, capture_output=True, text=True)
        if result.returncode != 0:
            logger.debug(f"Updating config \"{key}\" failed: {(result.stderr or result.stdout).strip()}")

            raise AmazonOrdersError(f"Could not change the {key} setting.")


class _SiteSession:
    """
    One Amazon site's saved session. Its lock is held for each of its calls, and while its config changes.

    :param new_config: Builds the site's config.
    """

    def __init__(self,
                 new_config: Callable[[], AmazonOrdersConfig]) -> None:
        self.lock = threading.Lock()
        #: What an ongoing :meth:`sign_in` is doing, for the client to show while it waits.
        self.sign_in_status: str = WAITING_TO_SIGN_IN_STATUS
        self._new_config = new_config
        self._config: Optional[AmazonOrdersConfig] = None
        self._amazon_session: Optional[AmazonSession] = None
        self._loaded_cookie_jar_mtime: Optional[float] = None

    @property
    def config(self) -> AmazonOrdersConfig:
        """
        The site's config, made when it's first needed.
        """
        if self._config is None:
            self._config = self._new_config()

        return self._config

    def reset(self) -> None:
        """
        Forget the site's config and session, after the config changed, so they're made again on the next call.
        """
        self._config = None
        self._amazon_session = None
        self._loaded_cookie_jar_mtime = None

    def run(self,
            call: Callable[[AmazonSession], T]) -> T:
        try:
            return self._run_signed_in(call)
        except AmazonOrdersAuthError:
            if not self._saved_session_changed():
                raise

            logger.debug("The saved session changed since it was loaded, so the call is retried with it")

            return self._run_signed_in(call)

    def run_with_session(self,
                         call: Callable[[AmazonSession], T]) -> T:
        amazon_session = self._session()
        try:
            return call(amazon_session)
        finally:
            self._loaded_cookie_jar_mtime = amazon_session.cookie_jar_mtime
            self._reuse_only(amazon_session)

    def sign_in(self,
                amazon_session: AmazonSession,
                timeout: int,
                browser: Optional[str]) -> None:
        self.sign_in_status = WAITING_TO_SIGN_IN_STATUS

        browser_login = PlaywrightBrowserLogin(amazon_session)
        try:
            browser_login.login(timeout)
        except AmazonOrdersBrowserNotInstalledError as e:
            if not browser or (e.meta or {}).get("browser_types") != [browser]:
                raise

            self.sign_in_status = f"Downloading {browser} to sign in with ..."
            _download_browser(browser)

            self.sign_in_status = WAITING_TO_SIGN_IN_STATUS
            browser_login.login(timeout)

    def _run_signed_in(self,
                       call: Callable[[AmazonSession], T]) -> T:
        try:
            return call(self._signed_in())
        except AmazonOrdersAuthError:
            logger.debug("Amazon rejected the saved session, so it will be loaded again from disk on the next call")

            if self._amazon_session is not None:
                self._loaded_cookie_jar_mtime = self._amazon_session.cookie_jar_mtime
            self._amazon_session = None

            raise

    def _saved_session_changed(self) -> bool:
        return _cookie_jar_mtime(self.config) != self._loaded_cookie_jar_mtime

    def _signed_in(self) -> AmazonSession:
        amazon_session = self._session()
        if not amazon_session.is_authenticated:
            if not amazon_session.auth_cookies_stored():
                raise AmazonOrdersAuthError("There's no saved Amazon session.")

            logger.debug("Reusing the saved Amazon session ...")

            amazon_session.login()

        return amazon_session

    def _session(self) -> AmazonSession:
        if self._amazon_session is None:
            amazon_session = _McpAmazonSession(io=StderrIO(), config=self.config)
            self._loaded_cookie_jar_mtime = amazon_session.cookie_jar_mtime
            self._amazon_session = self._reuse_only(amazon_session)

        return self._amazon_session

    @staticmethod
    def _reuse_only(amazon_session: AmazonSession) -> AmazonSession:
        amazon_session.auth_forms = []

        return amazon_session


class _McpAmazonSession(AmazonSession):
    """
    ``AmazonSession`` that also detects auth redirects hidden behind Amazon's ``/nojavascript`` JS-challenge page.

    Amazon's ``/ap/signin`` can 307-redirect non-browser clients to ``/nojavascript`` (HTTP 200 without a sign-in
    form), which upstream ``check_response`` misses because it only inspects the final URL.
    """

    def check_response(self,
                       amazon_session_response: AmazonSessionResponse,
                       meta: Optional[Dict[str, Any]] = None) -> None:
        super().check_response(amazon_session_response, meta=meta)

        response = amazon_session_response.response
        redirect_url = self._auth_redirect_url(response)
        if redirect_url is not None:
            logger.debug(f"Amazon redirected through login/JS challenge to {redirect_url}, "
                         "so the persisted session needs to sign in again.")
            self._sign_in_required = True
            raise AmazonAuthRedirectError("Amazon redirected to login. Amazon wants the sign-in confirmed "
                                          "before showing this page, so call AmazonSession.login() to sign in "
                                          "again.",
                                          meta={**(meta or {}), "redirect_url": redirect_url})

    def _auth_redirect_url(self, response: Response) -> Optional[str]:
        sign_in_url = self.config.constants.SIGN_IN_URL
        for hop in response.history or ():
            if hop.url.startswith(sign_in_url):
                return hop.url
        if urlparse(response.url).path.rstrip("/") == NO_JAVASCRIPT_PATH:
            return response.url
        return None


def _cookie_jar_mtime(config: AmazonOrdersConfig) -> Optional[float]:
    try:
        return os.path.getmtime(config.cookie_jar_path)
    except OSError:
        return None


def _download_browser(browser_type: str) -> None:
    """
    Download a Playwright browser type, as ``playwright install`` does. Its output is captured, because ``stdout``
    carries the MCP protocol and nothing else may be written to it.
    """
    result = subprocess.run([sys.executable, "-m", "playwright", "install", browser_type],
                            capture_output=True, text=True)
    if result.returncode != 0:
        detail = ((result.stderr or result.stdout).strip().splitlines() or [""])[-1]

        raise AmazonOrdersError(f"Could not download {browser_type}. {detail}".strip())


def _to_amazon_domain(site: str) -> str:
    value = site.strip().lower()
    host = (urlparse(value if "//" in value else f"//{value}").hostname or "").removeprefix("www.")
    suffix = host.removeprefix("amazon.") if host.startswith("amazon.") else ""
    if suffix not in REGION_SITES:
        supported = ", ".join(f"amazon.{suffix}" for suffix in sorted(REGION_SITES))

        raise AmazonOrdersError(f"\"{site}\" isn't an Amazon site that can be read. Supported sites: {supported}.")

    return f"amazon.{suffix}"
