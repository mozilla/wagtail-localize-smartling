from collections import Counter
from io import StringIO

import pytest

from bs4 import BeautifulSoup
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command
from django.core.management.base import CommandError
from django.urls import reverse
from wagtail.models import Locale, Page, Site
from wagtail_localize.models import Translation
from wagtail_localize.operations import translate_object

from wagtail_localize_smartling.models import Job, LandedTranslationTask, Order, OrderItem, OrderState

from testapp.factories import InfoSnippetFactory
from tests.factories import JobFactory


# transaction=True, so that the on_commit hooks fire. Publishing a translated
# page is deferred to one, and the command's own tree repair has to happen after
# it: a test inside a transaction that never commits cannot see that ordering.
pytestmark = pytest.mark.django_db(transaction=True, serialized_rollback=True)


ONE_ORDER_PER_STATE = dict.fromkeys(OrderState.values, 1)


@pytest.fixture(autouse=True)
def pin_test_smartling_credentials(settings):
    """
    Hold the Smartling settings at the testapp's placeholders for every test here.

    The command refuses to run against anything else, so a developer who exports
    real credentials to drive the sync code would otherwise fail this module.
    """
    settings.WAGTAIL_LOCALIZE_SMARTLING = {
        **settings.WAGTAIL_LOCALIZE_SMARTLING,
        **settings.TEST_SMARTLING_CREDENTIALS,
    }


@pytest.fixture()
def real_smartling_credentials(settings):
    """The settings a developer testing against a Smartling account of their own has."""
    settings.WAGTAIL_LOCALIZE_SMARTLING = {
        **settings.WAGTAIL_LOCALIZE_SMARTLING,
        "PROJECT_ID": "a-real-project-id",
        "USER_IDENTIFIER": "a-real-user-identifier",
        "USER_SECRET": "a-real-user-secret",
    }


@pytest.fixture()
def seeded():
    call_command("seed_dev_data", "--noinput", verbosity=0)


def count_orders_by_state() -> Counter[str]:
    """How many orders the listing would show in each state, as it annotates them itself."""
    return Counter(Order.annotate_state(Order.objects.all()).values_list("annotated_state", flat=True))


def test_command_refuses_to_seed_over_a_real_smartling_account(seeded, real_smartling_credentials):
    """The command avoids deleting Jobs that represent real Smartling jobs."""
    job_pks = set(Job.objects.values_list("pk", flat=True))
    assert job_pks

    with pytest.raises(CommandError, match="--allow-real-credentials"):
        call_command("seed_dev_data", "--noinput", verbosity=0)

    assert set(Job.objects.values_list("pk", flat=True)) == job_pks


def test_command_names_only_the_credential_that_is_not_a_placeholder(settings):
    settings.WAGTAIL_LOCALIZE_SMARTLING = {
        **settings.WAGTAIL_LOCALIZE_SMARTLING,
        "USER_SECRET": "a-real-user-secret",
    }

    with pytest.raises(CommandError) as refusal:
        call_command("seed_dev_data", "--noinput", verbosity=0)

    assert "USER_SECRET" in str(refusal.value)
    assert "PROJECT_ID" not in str(refusal.value)


def test_allow_real_credentials_lets_the_seed_run(root_page, real_smartling_credentials):
    original_job = JobFactory(source_instance=root_page, synced=True)

    call_command("seed_dev_data", "--noinput", "--allow-real-credentials", verbosity=0)

    assert Order.objects.exists()
    # The original_job has been replaced with seed data.
    assert original_job.pk not in set(Job.objects.values_list("pk", flat=True))


def test_seeds_exactly_one_order_in_every_state(seeded):
    assert count_orders_by_state() == ONE_ORDER_PER_STATE


def test_the_dev_user_sees_the_landed_translations_panel(seeded, client):
    client.force_login(get_user_model().objects.get(username="admin"))

    dashboard = client.get(reverse("wagtailadmin_home")).content.decode()

    assert BeautifulSoup(dashboard, "html.parser").select_one("#landed-translations") is not None


def test_seeds_pages_below_the_site_root(seeded):
    assert Page.objects.filter(depth__gt=2).exists()


def order_named(name: str) -> Order:
    return Order.annotate_state(Order.objects.filter(name=name)).get()


def translated_pages_of(order: Order):
    """The pages a landing created, in the locales they were translated into."""
    source = order.order_items.get().translation_source
    return Page.objects.filter(translation_key=source.object_id).exclude(locale=source.locale)


def test_a_complete_order_has_its_page_translated_into_every_target_locale(seeded):
    """The point of landing a translation: the translated page is really there."""
    order = order_named("Careers page")

    landed = translated_pages_of(order)

    assert {page.locale.language_code for page in landed} == {"fr", "de"}
    assert order.landed_label == "2 of 2"


def test_a_partially_landed_order_has_one_locale_of_two(seeded):
    order = order_named("Product tour")

    assert translated_pages_of(order).count() == 1
    assert order.landed_label == "1 of 2"


def test_a_landed_translation_leaves_a_draft_and_a_task_for_an_approver(seeded):
    page = translated_pages_of(order_named("Product tour")).get()

    assert not page.live
    assert LandedTranslationTask.objects.incomplete().filter(object_id=page.pk).exists()


def test_a_failed_send_records_why_it_failed(seeded):
    job = order_named("Press kit").get_latest_job()

    assert job.sync_blocked
    assert job.last_sync_error
    assert job.last_sync_error_at is not None


def test_seeded_jobs_describe_their_pages_through_their_files(seeded):
    """A job created from an order leaves the three fields that describe a single page unset."""
    jobs = Job.objects.all()

    assert jobs.exists()
    assert not jobs.filter(files__isnull=True).exists()
    assert set(jobs.values_list("translation_source", flat=True)) == {None}
    assert set(jobs.values_list("file_uri", flat=True)) == {""}
    assert set(jobs.values_list("content_hash", flat=True)) == {""}


def test_rerunning_leaves_the_same_orders(seeded):
    before = sorted(Order.objects.values_list("name", flat=True))

    call_command("seed_dev_data", "--noinput", verbosity=0)

    assert sorted(Order.objects.values_list("name", flat=True)) == before
    assert count_orders_by_state() == ONE_ORDER_PER_STATE


def test_rerunning_leaves_the_page_tree_the_same_size(seeded):
    before = Page.objects.count()

    call_command("seed_dev_data", "--noinput", verbosity=0)

    assert Page.objects.count() == before


def test_the_seeded_page_tree_is_sound(seeded):
    """Treebeard's own integrity check, which is what fixtree runs."""
    assert Page.find_problems() == ([], [], [], [], [])


def test_seeds_a_branch_with_children_that_no_order_holds(seeded):
    handbook = Page.objects.get(title="Handbook")

    assert handbook.get_descendants().count() >= 2
    assert not OrderItem.objects.filter(
        translation_source__object_id__in=[page.translation_key for page in handbook.get_descendants(inclusive=True)]
    ).exists()


def test_the_seeded_home_page_is_the_default_sites_root(seeded):
    site = Site.objects.get(is_default_site=True)

    assert site.root_page.title == "Home"
    assert (site.hostname, site.port) == ("localhost", 8000)


def test_rerunning_keeps_what_a_developer_named_the_site(seeded):
    site = Site.objects.get(is_default_site=True)
    site.hostname = "dev.example.com"
    site.port = 9000
    site.site_name = "My own dev site"
    site.save()
    report = StringIO()

    call_command("seed_dev_data", "--noinput", stdout=report)

    rebuilt_site = Site.objects.get(is_default_site=True)
    assert rebuilt_site.hostname == "dev.example.com"
    assert rebuilt_site.port == 9000
    assert rebuilt_site.site_name == "My own dev site"
    assert rebuilt_site.root_page.title == "Home"
    assert "http://dev.example.com:9000/admin/smartling-jobs/" in report.getvalue()


def test_the_home_page_becomes_the_site_root_even_when_a_site_sits_above_the_wipe(seeded):
    """The wipe deletes the pages below the tree root, so a site rooted on the root itself survives it."""
    site = Site.objects.get(is_default_site=True)
    site.root_page = Page.objects.get(depth=1)
    site.save()

    call_command("seed_dev_data", "--noinput", verbosity=0)

    assert Site.objects.count() == 1
    assert Site.objects.get().root_page.title == "Home"


def test_a_surviving_site_does_not_leave_two_claiming_the_same_hostname(seeded):
    """Hostname and port are unique together, and the seeded site takes localhost:8000."""
    Site.objects.all().delete()
    Site.objects.create(hostname="localhost", port=8000, site_name="Made by hand", root_page=Page.objects.get(depth=1))

    call_command("seed_dev_data", "--noinput", verbosity=0)

    assert Site.objects.count() == 1
    assert Site.objects.get().root_page.title == "Home"


def test_two_default_sites_above_the_wipe_leave_one_on_the_home_page(seeded):
    """Wagtail allows a single default site in Site.clean() alone, so a direct write makes a second."""
    tree_root = Page.objects.get(depth=1)
    seeded_site = Site.objects.get(is_default_site=True)
    seeded_site.root_page = tree_root
    seeded_site.save()
    Site.objects.create(
        hostname="second.example.com",
        port=8000,
        site_name="Second default",
        is_default_site=True,
        root_page=tree_root,
    )
    assert Site.objects.filter(is_default_site=True).count() == 2

    call_command("seed_dev_data", "--noinput", verbosity=0)

    assert Site.objects.filter(is_default_site=True).count() == 1
    assert Site.objects.get(is_default_site=True).root_page.title == "Home"


def test_rerunning_keeps_the_translations_of_a_snippet(seeded):
    """The command builds no snippets, so a developer's snippet translations are not its to delete."""
    snippet = InfoSnippetFactory(content="Office address")
    translate_object(instance=snippet, locales=list(Locale.objects.exclude(pk=snippet.locale_id)))
    snippet_translations = Translation.objects.filter(source__object_id=snippet.translation_key)
    assert {translation.target_locale.language_code for translation in snippet_translations} == {"fr", "de"}

    call_command("seed_dev_data", "--noinput", verbosity=0)

    assert {translation.target_locale.language_code for translation in snippet_translations} == {"fr", "de"}


def test_rerunning_keeps_the_approval_task_of_a_landed_snippet(seeded):
    """The task points at the translated snippet, which the command leaves alone."""
    snippet = InfoSnippetFactory(content="Office address")
    german = Locale.objects.get(language_code="de")
    translate_object(instance=snippet, locales=[german])
    translated_snippet = snippet.get_translations().get(locale=german)
    # Read rather than taken from ContentType.objects.get_for_model: these tests
    # flush and restore the database, which leaves that cache holding ids the
    # restored rows no longer have.
    snippet_type = ContentType.objects.get(app_label="testapp", model="infosnippet")
    task = LandedTranslationTask.objects.create(
        content_type=snippet_type, object_id=translated_snippet.pk, relevant_locale=german
    )

    call_command("seed_dev_data", "--noinput", verbosity=0)

    assert LandedTranslationTask.objects.incomplete().filter(pk=task.pk).exists()
