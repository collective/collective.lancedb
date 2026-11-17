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

    status_link = ViewPageTemplateFile("templates/controlpanel_status_link.pt")

    def update(self) -> None:
        super().update()
        if self.contents:
            # Below the form: where the state of the index is shown.
            self.contents += self.status_link()


LanceDBControlPanelView = layout.wrap_form(LanceDBSettingsForm, LanceDBControlPanel)
