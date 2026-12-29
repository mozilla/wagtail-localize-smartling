"""
Fill the dev database with a page tree and one Smartling order in each state.

The orders are posed in the database rather than driven through the sync code:
every state this builds would otherwise need a real Smartling account to reach.
"""

from collections.abc import Sequence
from datetime import timedelta
from io import StringIO
from typing import NamedTuple

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Model, Q
from django.utils import timezone
from wagtail.coreutils import get_supported_content_language_variant
from wagtail.models import Locale, Page, PageLogEntry, Site, get_page_models
from wagtail_localize.models import (
    LocaleSynchronization,
    TranslatableObject,
    Translation,
    TranslationSource,
)

from wagtail_localize_smartling.api.types import JobStatus
from wagtail_localize_smartling.models import (
    Job,
    LandedTranslationTask,
    Order,
    OrderItem,
    OrderState,
)
from wagtail_localize_smartling.settings import settings as smartling_settings
from wagtail_localize_smartling.signals import individual_translation_imported
from wagtail_localize_smartling.sync import SyncJobException
from wagtail_localize_smartling.utils import compute_content_hash

from testapp.factories import InfoPageFactory
from tests.factories import JobFactory, OrderFactory, ProjectFactory


USERNAME = "admin"
PASSWORD = "admin"  # noqa: S105


class SiteIdentity(NamedTuple):
    """What the default site answers to, read before the wipe and written back after it."""

    hostname: str
    port: int
    site_name: str


FRESH_SITE_IDENTITY = SiteIdentity(hostname="localhost", port=8000, site_name="Smartling dev site")


def get_non_placeholder_credential_names() -> list[str]:
    """The WAGTAIL_LOCALIZE_SMARTLING credentials set to something other than the testapp's placeholders."""
    configured = settings.WAGTAIL_LOCALIZE_SMARTLING
    return [
        name for name, placeholder in settings.TEST_SMARTLING_CREDENTIALS.items() if configured.get(name) != placeholder
    ]


def get_content_type_filter(content_models: Sequence[type[Model]]) -> Q:
    """
    Match rows whose content_type is one of these models', by app label and model name.

    Not by the ids ContentType.objects.get_for_model gives: its cache outlives
    the flush and restore this command's tests put the database through, and
    then answers with an id another model now holds.
    """
    content_type_filter = Q()
    for content_model in content_models:
        content_type_filter |= Q(
            content_type__app_label=content_model._meta.app_label,
            content_type__model=content_model._meta.model_name,
        )
    return content_type_filter


class Command(BaseCommand):
    help = "Replace the contents of the dev database with pages and one Smartling order per state."

    def add_arguments(self, parser):
        parser.add_argument(
            "--noinput",
            "--no-input",
            action="store_false",
            dest="interactive",
            help="Do not ask for confirmation before deleting the current contents.",
        )
        parser.add_argument(
            "--allow-real-credentials",
            action="store_true",
            help="Seed even though the Smartling credentials are not the testapp's placeholders.",
        )

    def handle(self, *args, **options):
        self.verbosity = options["verbosity"]

        # A "yes" at the confirmation prompt below is consent to delete pages and
        # orders, not consent to strand jobs that exist at Smartling.
        real_credentials = get_non_placeholder_credential_names()
        if real_credentials and not options["allow_real_credentials"]:
            raise CommandError(
                f"WAGTAIL_LOCALIZE_SMARTLING sets {', '.join(real_credentials)} to something other than the "
                "testapp's placeholders, so this database may hold Job rows naming jobs that exist in that "
                "Smartling account. Seeding deletes those rows, and creates seed data instead. Pass "
                "--allow-real-credentials to seed anyway."
            )

        if options["interactive"] and not self.confirm():
            self.stdout.write("Cancelled. Nothing was deleted.")
            return

        # Without this table every page write raises "no such table: cache":
        # saving a page clears a cache key, and the testapp caches in the
        # database. Creating a table that is already there is a no-op.
        call_command("createcachetable", verbosity=0)

        with transaction.atomic():
            site_identity = self.get_default_site_identity()
            self.wipe()
            user = self.ensure_dev_user()
            source_locale = self.ensure_locales()
            home = self.build_home(source_locale)
            self.set_default_site(home, site_identity)
            project = ProjectFactory()
            self.build_orders(home=home, user=user, project=project)
            self.build_branch_with_children(home)

        # After the atomic block, not inside it: publishing a translated page
        # is deferred to an on_commit hook. That hook re-saves the parent from
        # an instance loaded before the child existed, writing numchild=0 back
        # over a repair made inside the block.
        self.fixtree()

        problems = Page.find_problems()
        if any(problems):
            raise CommandError(f"The page tree is still broken after repair: {problems}")

        self.report()

    # Wiping

    def database_holds_content(self) -> bool:
        return Page.objects.filter(depth__gt=1).exists() or Order.objects.exists()

    def confirm(self) -> bool:
        if not self.database_holds_content():
            return True

        self.stdout.write(
            self.style.WARNING(
                "This deletes every page and every Smartling order in the database "
                f"({Page.objects.filter(depth__gt=1).count()} pages, {Order.objects.count()} orders). "
                "The default site keeps its hostname, port and name; any other site "
                "rooted on a deleted page goes with that page."
            )
        )
        return input("Type 'yes' to continue, or anything else to cancel: ") == "yes"

    def wipe(self) -> None:
        """
        Delete the pages, orders, jobs and page translation records an earlier run left.

        The String rows it extracted stay. They are unique on locale and content
        hash and got there through String.from_value, so the next run reuses
        them instead of adding its own. Jobs go before orders, because
        Job.order is on_delete=PROTECT.
        """
        # Deleted here, or a second run's database differs from a first run's:
        # PageLogEntry.page is DO_NOTHING with db_constraint=False, so deleting
        # a page leaves its log rows behind.
        PageLogEntry.objects.all().delete()
        Job.objects.all().delete()
        Order.objects.all().delete()

        # The pages' approval tasks only: a snippet's task points at the snippet,
        # which this command neither builds nor deletes. A task names the
        # translated object's own class, so every page class is asked for.
        LandedTranslationTask.objects.filter(get_content_type_filter(get_page_models())).delete()

        # The pages' translation records only: deleting a page leaves them
        # behind, and the command creates none for a snippet. Every page's
        # TranslatableObject carries the wagtailcore.page content type whatever
        # the page class, because translation_key is a field on Page.
        page_objects = TranslatableObject.objects.filter(get_content_type_filter([Page]))
        # Sources first, which takes their translations and segments: deleting
        # an object cascades to its TranslationContext rows, and a segment
        # pointing at a context protects it.
        TranslationSource.objects.filter(object__in=page_objects).delete()
        page_objects.delete()

        # Repaired before the delete, not only after: a page whose parent
        # reports numchild=0 survives both a Wagtail delete and a Django
        # cascade. The next run would seed on top of the survivors.
        self.fixtree()
        Page.objects.filter(depth__gt=1).delete()
        self.fixtree()

        survivors = Page.objects.filter(depth__gt=1).count()
        if survivors:
            raise CommandError(f"{survivors} pages survived the wipe; the page tree needs fixing by hand")

    def fixtree(self) -> None:
        """Repair the page tree, quietly: fixtree reports to stdout whatever its verbosity."""
        call_command("fixtree", "--full", interactive=False, stdout=StringIO())

    # Setup

    def ensure_dev_user(self):
        """The account a developer signs in with: a superuser, and a translation approver."""
        User = get_user_model()
        user, _ = User.objects.get_or_create(username=USERNAME)
        user.is_staff = True
        user.is_superuser = True
        user.set_password(PASSWORD)
        user.save()

        # get_or_create rather than get: a project that renamed the group after
        # migrating has no row under the name the panel reads.
        approvers, _ = Group.objects.get_or_create(name=smartling_settings.TRANSLATION_APPROVER_GROUP_NAME)
        user.groups.add(approvers)
        return user

    def ensure_locales(self) -> Locale:
        """Every WAGTAIL_CONTENT_LANGUAGES locale, each syncing from the default one."""
        source_locale, _ = Locale.objects.get_or_create(
            language_code=get_supported_content_language_variant(settings.LANGUAGE_CODE)
        )
        for language_code, _label in settings.WAGTAIL_CONTENT_LANGUAGES:
            if language_code == source_locale.language_code:
                continue
            locale, _ = Locale.objects.get_or_create(language_code=language_code)
            LocaleSynchronization.objects.get_or_create(locale=locale, sync_from=source_locale)
        return source_locale

    def build_home(self, source_locale: Locale) -> Page:
        """
        The site's root page, translated into every target locale.

        Home has to exist in every locale before an order lands anything:
        save_target() cannot write a translated child under an untranslated
        parent.
        """
        root = Page.objects.get(depth=1)
        home = InfoPageFactory(parent=root, title="Home", slug="home", locale=source_locale)
        for translation in self.translations_for([home]):
            translation.save_target()
        return home

    def get_default_site_identity(self) -> SiteIdentity:
        """What the default site answers to now, or what a database without one should get."""
        site = Site.objects.filter(is_default_site=True).order_by("pk").first()
        if site is None:
            return FRESH_SITE_IDENTITY
        return SiteIdentity(hostname=site.hostname, port=site.port, site_name=site.site_name)

    def set_default_site(self, home: Page, site_identity: SiteIdentity) -> None:
        """
        Put the default site on the new home page, answering to what it did before.

        A site rooted on the tree root outlives the wipe, which reaches only the
        pages below it, and would otherwise stay rooted there.
        """
        # Every site in the way goes first. Two rows cannot share a hostname and
        # port, and a second default site reaches the database because Wagtail
        # allows only one in Site.clean(), which a direct write never calls.
        Site.objects.filter(
            Q(is_default_site=True) | Q(hostname=site_identity.hostname, port=site_identity.port)
        ).delete()
        Site.objects.create(
            root_page=home,
            is_default_site=True,
            hostname=site_identity.hostname,
            port=site_identity.port,
            site_name=site_identity.site_name,
        )

    # Orders

    def content_page(self, parent: Page, title: str) -> Page:
        return InfoPageFactory(parent=parent, title=title, body__0__heading__value=f"About {title.lower()}")

    def build_branch_with_children(self, home: Page) -> Page:
        handbook = self.content_page(home, "Handbook")
        self.content_page(handbook, "Getting started")
        style_guide = self.content_page(handbook, "Style guide")
        self.content_page(style_guide, "Writing for the web")
        return handbook

    def build_orders(self, *, home: Page, user, project) -> None:
        # Refused rather than leaving a state missing from the listing: with
        # one target locale the partially-landed order lands everything it has
        # and comes out Complete.
        if len(self.target_locales()) < 2:
            raise CommandError(
                "WAGTAIL_CONTENT_LANGUAGES needs at least two target languages for an order to be partially landed"
            )

        self.open_order(
            "Pricing refresh",
            ["Pricing", "Plans and billing"],
            home=home,
            user=user,
            notes="Still being put together: no job exists for it yet.",
            sent=False,
        )

        self.send(
            self.open_order("Autumn campaign", ["Autumn campaign"], home=home, user=user, due_in_days=3),
            user=user,
            project=project,
            status=JobStatus.AWAITING_AUTHORIZATION,
        )

        self.send(
            self.open_order(
                "Support centre",
                ["Contact us", "Troubleshooting"],
                home=home,
                user=user,
                due_in_days=14,
            ),
            user=user,
            project=project,
            status=JobStatus.IN_PROGRESS,
        )

        self.send(
            self.open_order("Product tour", ["Product tour"], home=home, user=user),
            user=user,
            project=project,
            status=JobStatus.IN_PROGRESS,
            landed=1,
        )

        self.send(
            self.open_order("Careers page", ["Working here"], home=home, user=user),
            user=user,
            project=project,
            status=JobStatus.COMPLETED,
            landed=None,
        )

        self.send(
            self.open_order("Legal review", ["Terms of service"], home=home, user=user),
            user=user,
            project=project,
            status=JobStatus.CANCELLED,
        )

        self.send(
            self.open_order(
                "Press kit",
                ["Press kit"],
                home=home,
                user=user,
                notes="Posed as a send that never reached Smartling: no job uid, no file uri.",
            ),
            user=user,
            project=project,
            blocked=True,
        )

        lost = self.open_order(
            "Brand guidelines",
            ["Logo usage"],
            home=home,
            user=user,
            notes="Sent, then its job rows deleted: nothing is left to say what Smartling made of it.",
        )
        self.send(lost, user=user, project=project, status=JobStatus.IN_PROGRESS)
        # Deleted after the send, so the order keeps submitted_at with no job
        # status left for annotate_state to read.
        lost.jobs.all().delete()

    def open_order(
        self,
        name: str,
        page_titles: list[str],
        *,
        home: Page,
        user,
        notes: str = "",
        due_in_days: int | None = None,
        sent: bool = True,
    ) -> Order:
        """An order holding one new page per title, each wanted in every target locale."""
        due_date = timezone.now() + timedelta(days=due_in_days) if due_in_days is not None else None
        order = OrderFactory(
            name=name,
            created_by=user,
            notes=notes,
            due_date=due_date,
            submitted_at=timezone.now() if sent else None,
        )
        order.contributors.add(user)
        for title in page_titles:
            page = self.content_page(home, title)
            order_item = OrderItem.objects.create(
                order=order,
                translation_source=self.source_for(page),
                added_by=user,
            )
            order_item.translations.set(self.translations_for([page]))
        return order

    def send(
        self,
        order: Order,
        *,
        user,
        project,
        status: JobStatus = JobStatus.UNSYNCED,
        landed: int | None = 0,
        blocked: bool = False,
    ) -> Job:
        """
        The job the order's pages went to Smartling in.

        `landed=None` imports every translation, an integer imports that many,
        and `blocked` poses a send that never got there at all.
        """
        order_items = list(order.order_items.select_related("translation_source"))
        sources = [item.translation_source for item in order_items]
        translations = [translation for item in order_items for translation in item.translations.all()]
        traits = {"unsynced": True} if blocked else {"synced": True, "status": status}
        job = JobFactory(
            source_instance=sources[0].get_source_instance(),
            order=order,
            user=user,
            project=project,
            name=f"dev-{order.name}",
            # Copied from the order, as Order.submit() copies them.
            reference_number=order.reference_number,
            due_date=order.due_date,
            files=sources,
            # Passed rather than left to the factory, which builds one
            # translation per Locale row instead of per configured language.
            translations=translations,
            **traits,
        )
        self.record_what_was_sent(job)
        if blocked:
            # Blocked through the method a real failure goes through, not by
            # setting sync_blocked alone: the dashboard panel and the send
            # history both read last_sync_error and last_sync_error_at. A block
            # without them shows a failed send that never says why.
            job.record_sync_failure(
                SyncJobException("Smartling rejected the file: no translatable strings found"),
                permanent=True,
                pushing=True,
            )
        self.land(job, count=landed, user=user)
        return job

    def record_what_was_sent(self, job: Job) -> None:
        """
        Leave the job describing its files the way a real send leaves it.

        Order.submit() hashes each file's PO as it uploads it, and leaves
        translation_source null because the files carry the pages. A job that
        keeps one shows a single page on the job report where a real one shows
        none.
        """
        for job_file in job.files.select_related("translation_source"):
            job_file.content_hash = compute_content_hash(job_file.translation_source.export_po())
            job_file.save(update_fields=["content_hash"])

        job.translation_source = None
        job.save(update_fields=["translation_source"])

    def land(self, job: Job, *, count: int | None, user) -> None:
        """Land `count` of the job's translations, leaving a draft page and a task for each."""
        if count == 0:
            return

        # By language code, not by pk: two databases that numbered their
        # locales differently would otherwise land different ones.
        job_translations = list(
            job.job_translations.select_related("translation__source", "translation__target_locale").order_by(
                "translation__target_locale__language_code"
            )
        )
        for job_translation in job_translations[:count]:
            translation = job_translation.translation
            # A pose of "landed, not yet approved", not a copy of the import:
            # import_po never touches the target page at all.
            # Published here, page_published would close the approver's task
            # that the signal below opens, leaving its panel always at zero.
            translation.save_target(user=user, publish=False)
            job_translation.imported_at = timezone.now()
            job_translation.save(update_fields=["imported_at"])
            # Sent rather than building the task directly, so the seeded task is
            # whatever the handler makes of a landed translation.
            individual_translation_imported.send(
                sender=Job,
                instance=job,
                translation=translation,
            )

    # Helpers

    def source_for(self, page: Page) -> TranslationSource:
        source, _ = TranslationSource.get_or_create_from_instance(page)
        return source

    def target_locales(self) -> list[Locale]:
        """
        The locales this command translates into, read from the setting.

        Not every Locale row: locales survive the wipe, so a developer who added
        one in the admin would otherwise see different counts on every screen
        from everyone else.
        """
        source_language_code = get_supported_content_language_variant(settings.LANGUAGE_CODE)
        return [
            Locale.objects.get(language_code=language_code)
            for language_code, _label in settings.WAGTAIL_CONTENT_LANGUAGES
            if language_code != source_language_code
        ]

    def translations_for(self, pages: list[Page]) -> list[Translation]:
        """One Translation per page per target locale, which is what an editor asks for."""
        translations = []
        for page in pages:
            source = self.source_for(page)
            for locale in self.target_locales():
                translation, _ = Translation.objects.get_or_create(source=source, target_locale=locale)
                translations.append(translation)
        return translations

    # Reporting

    def report(self) -> None:
        if self.verbosity == 0:
            return

        counts = dict.fromkeys(OrderState.values, 0)
        for state in Order.annotate_state(Order.objects.all()).values_list("annotated_state", flat=True):
            counts[state] += 1

        site = Site.objects.get(is_default_site=True)

        self.stdout.write("")
        for state in OrderState:
            self.stdout.write(f"  {counts[state.value]} x {state.label}")
        self.stdout.write("")
        self.stdout.write(self.style.SUCCESS(f"Orders:  http://{site.hostname}:{site.port}/admin/smartling-jobs/"))
        self.stdout.write(self.style.SUCCESS(f"Sign in: {USERNAME} / {PASSWORD}"))
        self.stdout.write("")
        self.stdout.write('"Handbook" has children and no order: submit it with "include subtree".')
        self.stdout.write("")
        self.stdout.write(f"Serve it with: ./testmanage.py runserver {site.port}")
