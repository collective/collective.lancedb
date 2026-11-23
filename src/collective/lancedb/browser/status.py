"""The status page (@@lancedb-status): the state of the index, warnings,
and the maintenance actions.

GET only reads. Actions are POSTed; the action's name is resolved first,
then the permission, the CSRF token and the confirmation are checked, in
that order, before anything runs.
"""

from __future__ import annotations

import json
from typing import Any

from AccessControl import Unauthorized
from plone.protect import CheckAuthenticator
from Products.CMFCore.utils import _checkPermission
from Products.Five.browser import BrowserView
from Products.Five.browser.pagetemplatefile import ViewPageTemplateFile

from collective.lancedb.maintenance import actions
from collective.lancedb.maintenance import requests
from collective.lancedb.maintenance.actions import Action
from collective.lancedb.maintenance.status import StatusReport
from collective.lancedb.maintenance.status import collect_status
from collective.lancedb.maintenance.status import held_note

PERMISSION = "collective.lancedb: Manage search"


class StatusView(BrowserView):
    template = ViewPageTemplateFile("templates/status.pt")

    message: str | None = None
    error: str | None = None
    report: StatusReport | None = None

    def __call__(self) -> str:
        if self.request.get("REQUEST_METHOD", "GET") == "POST":
            self.handle_post()
        self.report = collect_status(self.context)
        return str(self.template())

    def handle_post(self) -> None:
        name = self.request.form.get("action")
        try:
            action = actions.get(name)
        except actions.UnknownAction:
            self.request.response.setStatus(400)
            self.error = "Unknown action."
            return
        if not _checkPermission(PERMISSION, self.context):
            raise Unauthorized(name)
        # Raises Forbidden without a valid token.
        CheckAuthenticator(self.request)
        if action.confirm and self.request.form.get("confirm") != "1":
            self.error = f"{action.title}: tick the confirmation to run it."
            return
        try:
            self.message = f"{action.title}: {actions.run(self.context, name)}"
        except actions.ActionRefused as exc:
            self.error = f"{action.title}: refused ({exc})."

    def actions(self) -> list[actions.Action]:
        return list(actions.ACTIONS.values())

    def items(self) -> list[tuple[str, str]]:
        assert self.report is not None
        return [
            (key, json.dumps(value, indent=2, sort_keys=True, default=str))
            for key, value in self.report.values.items()
        ]

    def held_note(self) -> str:
        assert self.report is not None
        return held_note(self.report.values.get("writes_held"))

    def action_line(self, action: Action) -> str:
        """The action's request still waiting, else its last result."""
        assert self.report is not None
        return requests.describe(
            action.name,
            self.report.values.get("requests"),
            outcome_in=action.outcome_in,
            words=action.result_words,
        )

    def installed(self) -> bool:
        return self.report is not None and bool(self.report.values.get("installed"))

    def as_text(self, value: Any) -> str:
        return json.dumps(value, sort_keys=True, default=str)
