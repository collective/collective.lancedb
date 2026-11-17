"""A site with an administrator and an editor, and a browser for each."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import pytest
import transaction
from plone.app.testing import SITE_OWNER_NAME
from plone.app.testing import login
from plone.app.testing import logout
from plone.testing.zope import Browser

from plone import api

PASSWORD = "secret-password-1"
TOKEN = re.compile(r'name="_authenticator"\s+value="([^"]+)"')


@dataclass
class Site:
    app: Any
    portal: Any
    db: Any

    @property
    def url(self) -> str:
        return str(self.portal.absolute_url())

    def browser(self, user: str | None) -> Browser:
        browser = Browser(self.app)
        browser.handleErrors = False
        browser.raiseHttpErrors = False
        if user is not None:
            browser.addHeader("Authorization", f"Basic {user}:{PASSWORD}")
        return browser

    def status(self, user: str | None = "siteadmin") -> Browser:
        browser = self.browser(user)
        browser.open(f"{self.url}/@@lancedb-status")
        return browser

    def token(self, browser: Browser) -> str:
        found = TOKEN.search(browser.contents)
        assert found is not None
        return found.group(1)

    def post(
        self, action: str, *, user: str = "siteadmin", token: bool = True, **extra: str
    ) -> Browser:
        browser = self.status(user)
        form = {"action": action, **extra}
        if token:
            form["_authenticator"] = self.token(browser)
        browser.open(f"{self.url}/@@lancedb-status", data=urlencode(form))
        return browser


@pytest.fixture
def site(functional: Any) -> Site:
    portal = functional["portal"]
    login(functional["app"], SITE_OWNER_NAME)
    for name, role in (("siteadmin", "Site Administrator"), ("editor", "Editor")):
        api.user.create(
            email=f"{name}@example.org",
            username=name,
            password=PASSWORD,
            roles=(role, "Member"),
        )
    logout()
    transaction.commit()
    return Site(functional["app"], portal, functional["zodbDB"])
