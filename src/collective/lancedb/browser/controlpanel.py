"""The settings form (@@lancedb-controlpanel)."""

from __future__ import annotations

from plone.app.registry.browser.controlpanel import ControlPanelFormWrapper
from plone.app.registry.browser.controlpanel import RegistryEditForm
from plone.z3cform import layout
from Products.Five.browser.pagetemplatefile import ViewPageTemplateFile

from collective.lancedb.interfaces import ILanceDBSettings


class LanceDBSettingsForm(RegistryEditForm):
    schema = ILanceDBSettings
    schema_prefix = "collective.lancedb"
    label = "LanceDB search"
    description = (
        "Settings of the full-text index. The indexing worker reads them on "
        "its next round. The state of the index is on the status page."
    )


class LanceDBControlPanel(ControlPanelFormWrapper):
    form = LanceDBSettingsForm

    def status_url(self) -> str:
        return f"{self.context.absolute_url()}/@@lancedb-status"

    def site_search_state(self) -> str | None:
        """One line on the hybrid ranking of the search page, when the
        setting asks for it: whether this process can give it now.

        It is the availability of vector search in this process, not a
        record of the searches that fell back to the keyword ranking."""
        from collective.lancedb import reasons
        from collective.lancedb.vector.service import search_unavailable_reason
        from collective.lancedb.vector.vectorize import site_search_mode

        if site_search_mode(self.context) != "hybrid":
            return None
        reason = search_unavailable_reason(self.context)
        if reason is None:
            return "Hybrid ranking of the search page: available."
        line = (
            "Hybrid ranking of the search page: not available "
            f"({reason}); the search page uses the keyword ranking."
        )
        if reason == reasons.EMBEDDING_UNAVAILABLE:
            line += " A process loads the model at its first hybrid search."
        return line

    status_link = ViewPageTemplateFile("templates/controlpanel_status_link.pt")

    def update(self) -> None:
        super().update()
        if self.contents:
            # Below the form: where the state of the index is shown.
            self.contents += self.status_link()


LanceDBControlPanelView = layout.wrap_form(LanceDBSettingsForm, LanceDBControlPanel)
