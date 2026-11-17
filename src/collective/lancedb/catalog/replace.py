"""Replacing the catalog's SearchableText index with the full-text index.

Called by the install handler, and by later upgrade steps. Until the build
is ready every entrance answers a text search with nothing (``not_built``),
never with the documents of the other conditions. Another add-on's index
type, or collective.solr, is left in place with a warning.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any
from typing import Literal

from collective.lancedb.catalog import build_state
from collective.lancedb.catalog import build_store
from collective.lancedb.catalog.index import META_TYPE
from collective.lancedb.catalog.index import LanceTextIndex
from collective.lancedb.config import Role
from collective.lancedb.config import current_settings

logger = logging.getLogger(__name__)

NAME = "SearchableText"
PLAIN_META_TYPE = "ZCTextIndex"
SOLR_PROFILE = "collective.solr:default"


class RoleRefused(RuntimeError):
    """The process's role is none: the index is replaced elsewhere."""


@dataclass(frozen=True)
class ReplaceResult:
    state: Literal[
        "created", "replaced", "already", "skipped_other_type", "skipped_solr"
    ]
    #: Whether SearchableText is the full-text index now.
    migrated: bool
    #: The meta type before the replacement ("" when there was no index).
    found_meta_type: str


def replace_searchable_text(site: Any) -> ReplaceResult:
    if current_settings().role is Role.NONE:
        # This process can neither check a search nor start the build.
        raise RoleRefused(
            "this process's role is none: replace the index in a writer or "
            "reader process"
        )
    catalog = site.portal_catalog
    current = catalog._catalog.indexes.get(NAME)
    found = getattr(current, "meta_type", "") if current is not None else ""
    if found == META_TYPE:
        return ReplaceResult("already", True, found)
    if _solr_installed(site):
        logger.warning("collective.solr is installed: SearchableText is not replaced")
        return ReplaceResult("skipped_solr", False, found)
    if current is not None and found != PLAIN_META_TYPE:
        logger.warning(
            "SearchableText is a %s index of another add-on: it is not replaced", found
        )
        return ReplaceResult("skipped_other_type", False, found)
    if current is not None:
        catalog.delIndex(NAME)
    catalog.addIndex(NAME, LanceTextIndex(NAME))
    # Written only when absent: applying the profile again keeps a ready
    # marker.
    if build_store.load(site) is None:
        build_store.save(site, build_state.initial())
    return ReplaceResult("replaced" if current is not None else "created", True, found)


def _solr_installed(site: Any) -> bool:
    setup = getattr(site, "portal_setup", None)
    if setup is None:
        return False
    return str(setup.getLastVersionForProfile(SOLR_PROFILE)) != "unknown"
