"""Helpers for posting wagtail-localize's submit-for-translation form."""

from typing import Any

from django.urls import reverse
from wagtail.models import Locale, Page, TranslatableMixin

from wagtail_localize_smartling import models as wls_models


COMPONENT_PREFIX = f"component-{wls_models.Job._meta.db_table}"


def get_submit_url(page: Page) -> str:
    return reverse("wagtail_localize:submit_page_translation", kwargs={"page_id": page.pk})


def build_submit_data(
    source_object: TranslatableMixin, include_subtree: bool = False, **component_fields
) -> dict[str, Any]:
    data = {
        "locales": list(Locale.objects.exclude(pk=source_object.locale_id).values_list("pk", flat=True)),
        f"{COMPONENT_PREFIX}-enabled": True,
        f"{COMPONENT_PREFIX}-due_date": "",
    }
    if include_subtree:
        # include_subtree belongs to wagtail-localize's form, which posts in
        # the same request without the component prefix.
        data["include_subtree"] = "on"
    data.update({f"{COMPONENT_PREFIX}-{name}": value for name, value in component_fields.items()})
    return data
