import pytest

from bs4 import BeautifulSoup
from django.db import connection
from django.template import Context, Template
from django.test import RequestFactory
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from wagtail.models import Locale
from wagtail_localize.models import Translation, TranslationSource

from wagtail_localize_smartling.api.types import JobStatus

from testapp.factories import InfoPageFactory
from tests.factories import cancel_at_smartling, send_to_smartling, submit_order_of_pages


pytestmark = pytest.mark.django_db


def get_banner_for(translation, user) -> str | None:
    """
    The text of the warning the translation edit page draws for `user`.

    None when the page has no warning.
    """
    request = RequestFactory().get("/admin/")
    request.user = user
    rendered = Template(
        "{% load wagtail_localize_smartling_admin_tags %}{% smartling_edit_translation_message %}"
    ).render(Context({"translation": translation, "request": request}))
    banner = BeautifulSoup(rendered, "html.parser").select_one("li.warning")
    return banner.get_text() if banner is not None else None


def test_the_banner_offers_a_resubmit_that_names_the_order(superuser, root_page, smartling_project):
    order = submit_order_of_pages(root_page, superuser)
    cancel_at_smartling(order.jobs.get())

    banner = get_banner_for(order.jobs.get().translations.first(), superuser)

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

    banner = get_banner_for(landed_job_translation.translation, superuser)

    assert "cancelled" in banner
    assert "resubmit" not in banner.lower()


def test_the_banner_hides_resubmit_from_an_editor_who_may_not_resubmit(
    editor_user, superuser, root_page, smartling_project
):
    """The resubmit view refuses an editor without the job view permission, so the button would only deny them."""
    order = submit_order_of_pages(root_page, editor_user)
    cancel_at_smartling(order.jobs.get())
    translation = order.jobs.get().translations.first()
    assert "Resubmit" in get_banner_for(translation, superuser), "This send is one a permitted reader can send again"

    banner = get_banner_for(translation, editor_user)

    assert "cancelled" in banner
    assert "resubmit" not in banner.lower()


def test_the_banner_names_a_live_job_without_offering_a_resubmit(superuser, root_page, smartling_project):
    order = submit_order_of_pages(root_page, superuser)

    banner = get_banner_for(order.jobs.get().translations.first(), superuser)

    assert "managed by Smartling" in banner
    assert "resubmit" not in banner.lower()


def test_the_banner_hides_resubmit_once_every_locale_has_arrived(superuser, root_page, smartling_project):
    order = submit_order_of_pages(root_page, superuser)
    cancelled_job = order.jobs.get()
    cancel_at_smartling(cancelled_job)
    cancelled_job.job_translations.update(imported_at=timezone.now())

    banner = get_banner_for(cancelled_job.translations.first(), superuser)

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

    banner = get_banner_for(live_job.translations.first(), superuser)

    assert "managed by Smartling" in banner
    assert "never reached Smartling" not in banner


def test_banner_same_db_query_count_no_matter_how_many_pages_the_send_has(superuser, root_page, smartling_project):
    def query_count_for(page_count: int) -> int:
        order = submit_order_of_pages(root_page, superuser, page_count=page_count)
        job = order.jobs.get()
        job.status = JobStatus.AWAITING_AUTHORIZATION
        job.translation_job_uid = f"half-pushed-job-{job.pk}"
        job.first_synced_at = job.last_synced_at = timezone.now()
        job.save(update_fields=["status", "translation_job_uid", "first_synced_at", "last_synced_at"])
        # Every page but the last reached Smartling, which is what leaves the
        # banner asking after each of them.
        *uploaded_files, stranded_file = job.files.order_by("pk")
        for job_file in uploaded_files:
            job_file.file_uri = f"uploaded-{job_file.pk}.po"
            job_file.save(update_fields=["file_uri"])
        job.record_sync_failure(ValueError("file rejected by Smartling"), permanent=True, pushing=True)

        translation = job.translations.filter(source=stranded_file.translation_source).first()
        get_banner_for(translation, superuser)
        with CaptureQueriesContext(connection) as queries:
            get_banner_for(translation, superuser)
        return len(queries)

    assert query_count_for(page_count=2) == query_count_for(page_count=5)


def test_no_banner_on_a_translation_that_smartling_never_saw(superuser, root_page):
    page = InfoPageFactory(parent=root_page, title="Never ordered")
    translation_source, _ = TranslationSource.get_or_create_from_instance(page)
    translation = Translation.objects.create(
        source=translation_source,
        target_locale=Locale.objects.exclude(pk=translation_source.locale_id).first(),
    )

    assert get_banner_for(translation, superuser) is None
