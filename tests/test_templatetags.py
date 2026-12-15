import pytest

from bs4 import BeautifulSoup
from django.template import Context, Template
from django.test import RequestFactory
from django.utils import timezone
from wagtail.models import Locale
from wagtail_localize.models import Translation, TranslationSource

from testapp.factories import InfoPageFactory
from tests.factories import cancel_at_smartling, send_to_smartling, submit_order_of_pages


pytestmark = pytest.mark.django_db


def get_banner_for(translation) -> str | None:
    """
    The text of the warning the translation edit page draws above the editor.

    None when the page has no warning.
    """
    rendered = Template(
        "{% load wagtail_localize_smartling_admin_tags %}{% smartling_edit_translation_message %}"
    ).render(Context({"translation": translation, "request": RequestFactory().get("/admin/")}))
    banner = BeautifulSoup(rendered, "html.parser").select_one("li.warning")
    return banner.get_text() if banner is not None else None


def test_the_banner_offers_a_resubmit_that_names_the_order(superuser, root_page, smartling_project):
    order = submit_order_of_pages(root_page, superuser)
    cancel_at_smartling(order.jobs.get())

    banner = get_banner_for(order.jobs.get().translations.first())

    assert "cancelled" in banner
    assert "Resubmit" in banner
    assert order.name in banner


def test_the_banner_hides_resubmit_when_the_order_has_moved_on(superuser, root_page, smartling_project):
    order = submit_order_of_pages(root_page, superuser, page_count=2)
    cancelled_job = order.jobs.get()
    cancel_at_smartling(cancelled_job)
    landed_job_translation = cancelled_job.job_translations.first()
    landed_job_translation.imported_at = timezone.now()
    landed_job_translation.save(update_fields=["imported_at"])
    still_pending = Translation.objects.filter(
        pk__in=cancelled_job.job_translations.filter(imported_at__isnull=True).values("translation")
    )
    order.submit(user=superuser, job_name="Second attempt", translations=still_pending)

    banner = get_banner_for(landed_job_translation.translation)

    assert "cancelled" in banner
    assert "resubmit" not in banner.lower()


def test_the_banner_names_a_live_job_without_offering_a_resubmit(superuser, root_page, smartling_project):
    order = submit_order_of_pages(root_page, superuser)

    banner = get_banner_for(order.jobs.get().translations.first())

    assert "managed by Smartling" in banner
    assert "resubmit" not in banner.lower()


def test_the_banner_hides_resubmit_once_every_locale_has_arrived(superuser, root_page, smartling_project):
    order = submit_order_of_pages(root_page, superuser)
    cancelled_job = order.jobs.get()
    cancel_at_smartling(cancelled_job)
    cancelled_job.job_translations.update(imported_at=timezone.now())

    banner = get_banner_for(cancelled_job.translations.first())

    assert "cancelled" in banner
    assert "resubmit" not in banner.lower()


def test_the_banner_describes_the_send_that_replaced_a_blocked_one(superuser, root_page, smartling_project):
    order = submit_order_of_pages(root_page, superuser)
    blocked_job = order.jobs.get()
    blocked_job.record_sync_failure(ValueError("duplicate job name"), permanent=True, pushing=True)
    order.submit(
        user=superuser,
        job_name="Second attempt",
        translations=Translation.objects.filter(pk__in=blocked_job.job_translations.values("translation")),
    )
    live_job = order.get_latest_job()
    assert live_job is not None
    send_to_smartling(live_job)

    banner = get_banner_for(live_job.translations.first())

    assert "managed by Smartling" in banner
    assert "never reached Smartling" not in banner


def test_no_banner_on_a_translation_that_smartling_never_saw(root_page):
    page = InfoPageFactory(parent=root_page, title="Never ordered")
    translation_source, _ = TranslationSource.get_or_create_from_instance(page)
    translation = Translation.objects.create(
        source=translation_source,
        target_locale=Locale.objects.exclude(pk=translation_source.locale_id).first(),
    )

    assert get_banner_for(translation) is None
