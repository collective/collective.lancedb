"""The page's notice that full-text search could not answer.

Placed below the content: the results of the search page, collections and
the event listing are rendered inside the content, after the viewlets above
it. The text is fixed; reasons, words and counts are never shown.
"""

from __future__ import annotations

from typing import Any

from plone.app.layout.viewlets.common import ViewletBase
from Products.Five.browser.pagetemplatefile import ViewPageTemplateFile
from zope.i18nmessageid import MessageFactory

from collective.lancedb import reasons
from collective.lancedb.declare import declared

_ = MessageFactory("collective.lancedb")

PREPARING = _(
    "search_unavailable_not_built",
    default="Full-text search is being prepared. Please try again later.",
)
BUILD_FAILED = _(
    "search_unavailable_build_failed",
    default=(
        "The full-text index could not be built. Please contact the site administrator."
    ),
)
UNAVAILABLE = _(
    "search_unavailable",
    default="Full-text search is temporarily unavailable. Please try again later.",
)
BAD_EXPRESSION = _(
    "search_bad_expression",
    default="This search expression cannot be used for full-text search.",
)


def message_for(found: tuple[str, ...]) -> Any | None:
    """One message for the declared reasons: availability first, then the
    caller's mistakes (no message), then the expression."""
    kinds = [reasons.kind(reason) for reason in found]
    if "availability" in kinds:
        if reasons.NOT_BUILT in found:
            return PREPARING
        if reasons.BUILD_FAILED in found:
            return BUILD_FAILED
        return UNAVAILABLE
    if "caller" in kinds:
        return None
    if "syntax" in kinds:
        return BAD_EXPRESSION
    return None


class SearchUnavailableViewlet(ViewletBase):
    index = ViewPageTemplateFile("templates/search_unavailable.pt")

    def update(self) -> None:
        super().update()
        self.message = message_for(declared(self.request))

    def render(self) -> str:
        if self.message is None:
            return ""
        return str(self.index())
