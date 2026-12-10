import pytest

from django.core.management import call_command
from wagtail.models import Page

from wagtail_localize_smartling.models import LandedTranslationTask, Order, OrderItem, OrderState


# transaction=True, so that the on_commit hooks fire. Publishing a translated
# page is deferred to one, and the command's own tree repair has to happen after
# it: a test inside a transaction that never commits cannot see that ordering.
pytestmark = pytest.mark.django_db(transaction=True, serialized_rollback=True)


@pytest.fixture()
def seeded():
    call_command("seed_dev_data", "--noinput", verbosity=0)


def states_on_the_listing() -> set[str]:
    """The states the orders listing would show, as it annotates them itself."""
    return set(Order.annotate_state(Order.objects.all()).values_list("annotated_state", flat=True))


def test_seeds_an_order_in_every_state(seeded):
    assert states_on_the_listing() == set(OrderState.values)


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


def test_rerunning_leaves_the_same_orders(seeded):
    before = sorted(Order.objects.values_list("name", flat=True))

    call_command("seed_dev_data", "--noinput", verbosity=0)

    assert sorted(Order.objects.values_list("name", flat=True)) == before
    assert states_on_the_listing() == set(OrderState.values)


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
