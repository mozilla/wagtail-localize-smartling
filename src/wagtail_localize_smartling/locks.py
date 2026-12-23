from collections import defaultdict
from copy import copy
from dataclasses import dataclass
from typing import TYPE_CHECKING

from django.db.models import Exists, OuterRef, Q
from django.utils.html import format_html
from django.utils.translation import gettext as _
from wagtail.locks import BaseLock
from wagtail.models import Page

from .constants import UNSYNCED_OR_PENDING_STATUSES
from .models import JobFile, JobTranslation


if TYPE_CHECKING:
    from wagtail.models import Locale

    # PendingTranslationLockMixin is mixed into a page model, so it reads
    # attributes it does not define itself. Giving it Page as a base for type
    # checking only tells pyright where those come from, without changing the
    # MRO of the models it is mixed into at runtime.
    _PageBase = Page
else:
    _PageBase = object


@dataclass(frozen=True)
class PendingTranslationState:
    # The locales this instance is the source for, that still have work at Smartling.
    locales: list
    # This instance's Locale, when it is itself an in-flight target.
    target_locale: "Locale | None" = None

    @property
    def is_target(self):
        return self.target_locale is not None


def _get_pending_job_translations(object_ids, locale_ids):
    own_file_was_never_sent = JobFile.objects.filter(
        job=OuterRef("job"),
        translation_source=OuterRef("translation__source"),
        file_uri="",
    )
    return (
        JobTranslation.objects.filter(
            Q(translation__source__locale_id__in=locale_ids) | Q(translation__target_locale_id__in=locale_ids),
            job__status__in=UNSYNCED_OR_PENDING_STATUSES,
            imported_at__isnull=True,
            translation__enabled=True,
            translation__source__object_id__in=object_ids,
        )
        .exclude(Q(job__sync_blocked=True) & (Q(job__translation_job_uid="") | Q(Exists(own_file_was_never_sent))))
        .select_related("translation__source", "translation__target_locale")
        # content_json is large and nothing that reads these rows touches it.
        .defer("translation__source__content_json")
        # PendingTranslationLock.locale_names depends on this ordering.
        .order_by("translation__target_locale__language_code")
    )


def _build_pending_translation_state(rows, locale_id):
    target_locale = None
    locales = {}
    for row in rows:
        translation = row.translation
        if translation.target_locale_id == locale_id:
            target_locale = translation.target_locale
        if translation.source.locale_id == locale_id:
            locales.setdefault(translation.target_locale_id, translation.target_locale)

    return PendingTranslationState(locales=list(locales.values()), target_locale=target_locale)


def get_pending_translation_state(instance):
    return _build_pending_translation_state(
        _get_pending_job_translations([instance.translation_key], {instance.locale_id}), instance.locale_id
    )


def get_pending_translation_states_by_pk(instances):
    """Return the state of every instance, including those with nothing pending, in one query."""
    instances = list(instances)

    rows_by_key = defaultdict(list)
    for row in _get_pending_job_translations(
        {instance.translation_key for instance in instances},
        {instance.locale_id for instance in instances},
    ):
        rows_by_key[row.translation.source.object_id].append(row)  # pyright: ignore[reportAttributeAccessIssue]

    return {
        instance.pk: _build_pending_translation_state(rows_by_key.get(instance.translation_key, ()), instance.locale_id)
        for instance in instances
    }


def get_in_flight_locales_for_instance(instance):
    """Return the Locales that have unfinished work in Smartling for this instance."""
    return get_pending_translation_state(instance).locales


def is_in_flight_target(instance):
    """
    Return whether an instance is the translated object for a locale that still has
    work at Smartling.
    Editing it now means losing that work on import.
    """
    return get_pending_translation_state(instance).is_target


class PendingTranslationLock(BaseLock):
    """A Page is considered locked if it has content sitting at Smartling awaiting translation."""

    # Give the pending translation message a unique CSS class, so that it can
    # be styled as needed in projects.
    message_class = "smartling-pending-translation-lock"

    def __init__(self, object, locales, is_target=False):
        super().__init__(object)
        self.locales = locales
        self.is_target = is_target

    @property
    def locale_names(self):
        return ", ".join(locale.get_display_name() for locale in self.locales)

    # BaseLock carries no annotations, so pyright infers each of its return
    # types from the placeholder body it ships with: NotImplemented. Therefore,
    # we ignore this line for pyright.
    def for_user(self, user):  # pyright: ignore[reportIncompatibleMethodOverride]
        return not self.object.can_bypass_pending_translation_lock(user)

    def get_locked_by(self, user):
        return _("Being translated")

    # BaseLock carries no annotations, so pyright infers each of its return
    # types from the placeholder body it ships with: the literal "lock". Therefore,
    # we ignore this line for pyright.
    def get_icon(self, user):  # pyright: ignore[reportIncompatibleMethodOverride]
        # Registered unconditionally by wagtail-localize.
        return "wagtail-localize-language"

    def get_description(self, user):
        if self.is_target:
            return _("The %(locales)s translation is in progress in Smartling.") % {"locales": self.locale_names}
        return _("This page is being translated in Smartling into %(locales)s.") % {"locales": self.locale_names}

    # BaseLock carries no annotations, so pyright infers each of its return
    # types from the placeholder body it ships with: None. Therefore,
    # we ignore this line for pyright.
    def get_message(self, user):  # pyright: ignore[reportIncompatibleMethodOverride]
        return format_html('<span class="{}">{}</span>', self.message_class, self.get_message_body(user))

    def get_message_body(self, user):
        if self.is_target:
            return format_html(
                _(
                    "<b>The {locales} translation of this page is in progress "
                    "in Smartling.</b> Edits made here would be overwritten "
                    "when it arrives."
                ),
                locales=self.locale_names,
            )

        if self.object.can_bypass_pending_translation_lock(user):
            return format_html(
                _(
                    "<b>This page is being translated in Smartling into {locales}.</b> "
                    "While the Smartling translation is in progress, the page "
                    "should not be edited. Changing a field now would create a "
                    "mismatch between the changed text, and the text translated "
                    "in Smartling."
                ),
                locales=self.locale_names,
            )

        return format_html(
            _(
                "<b>This page is being translated in Smartling into {locales}.</b> "
                "It can't be edited until that translation comes back."
            ),
            locales=self.locale_names,
        )


class CombinedLockMixin(BaseLock):
    """Adds the Smartling restriction to one of Wagtail's own locks."""

    # Always set by combine().
    pending_lock: PendingTranslationLock

    @classmethod
    def combine(cls, native_lock, pending_lock):
        """Return `native_lock` with the Smartling restriction applied on top of it."""
        native_class = type(native_lock)

        # Copy rather than re-class in place, so a project that memoises its own
        # get_lock() does not find its cached lock changed underneath it.
        combined = copy(native_lock)
        combined.__class__ = type(
            f"PendingTranslation{native_class.__name__}",
            (cls, native_class),
            {},
        )
        combined.pending_lock = pending_lock
        return combined

    def for_user(self, user):
        return super().for_user(user) or self.pending_lock.for_user(user)

    def get_message(self, user):  # pyright: ignore[reportIncompatibleMethodOverride]
        # The page editor renders the banner straight from this, so the user
        # has to be told which of the two restrictions is holding them.
        if self.pending_lock.for_user(user):
            return self.pending_lock.get_message(user)

        # A user who may bypass the Smartling restriction is still told about
        # it, because the native lock may let them edit.
        native_message = super().get_message(user)
        if not native_message:
            return self.pending_lock.get_message(user)
        # The Smartling message comes first, so that the native message keeps
        # the Unlock (or Cancel scheduled publish) button next to it.
        return format_html("{} {}", self.pending_lock.get_message(user), native_message)

    def get_context_for_user(self, user, parent_context=None):
        context = super().get_context_for_user(user, parent_context)
        if self.pending_lock.for_user(user):
            context.update(
                {
                    "locked": True,
                    "message": self.pending_lock.get_message(user),
                    "icon": self.pending_lock.get_icon(user),
                    "locked_by": self.pending_lock.get_locked_by(user),
                    "description": self.pending_lock.get_description(user),
                }
            )
        else:
            # The side panel names the native lock, so only the description has
            # room for the Smartling restriction.
            context["description"] = format_html(
                "{} {}",
                self.pending_lock.get_description(user),
                context["description"],
            )
        return context


def _build_pending_translation_lock(instance, state):
    """Return ``None`` when `state` has nothing pending."""
    if state.target_locale is not None:
        # On a target page this lock blocks unpublishing and submitting for
        # moderation, but not editing, because wagtail-localize's
        # before_edit_page hook overrides the edit view. The
        # smartling_edit_translation_message tag already warns the editor there.
        return PendingTranslationLock(instance, [state.target_locale], is_target=True)
    if state.locales:
        return PendingTranslationLock(instance, state.locales)
    return None


class PendingTranslationLockMixin(_PageBase):
    """
    Mix into a translatable page model to lock it while its content is at Smartling.

    Must precede the Wagtail model class in the MRO, so that get_lock() is reached
    first.
    """

    def can_bypass_pending_translation_lock(self, user):
        """
        Whether a `user` may edit this object despite its content being at Smartling.

        Override this in your project as needed.
        """
        return user.is_superuser

    def get_lock(self):
        # Wagtail enforces one lock, and this project adds PendingTranslationLock.
        # The two are combined here, so they are both used together.
        lock = super().get_lock()
        pending = self.get_pending_translation_lock()
        if lock is None:
            return pending
        if pending is None:
            return lock
        return CombinedLockMixin.combine(lock, pending)

    # Memoised for the life of the instance, so different callers can use it.
    _pending_translation_lock: "PendingTranslationLock | None"

    def get_pending_translation_lock(self) -> "PendingTranslationLock | None":
        """The Smartling restriction on this page alone, without Wagtail's locks."""
        if not hasattr(self, "_pending_translation_lock"):
            self._pending_translation_lock = _build_pending_translation_lock(self, get_pending_translation_state(self))
        return self._pending_translation_lock


def _get_pending_translation_lockable_page(page):
    """
    Return the specific instance `PendingTranslationLockMixin` is mixed into, or ``None``.

    Wagtail hands listings and bulk actions plain ``Page`` objects, so the
    specific instance has to be resolved before the lock is reachable.
    """
    if not isinstance(page, Page):
        # Avoid raising AttributeError when ``page`` is None or an int.
        return None
    if isinstance(page, PendingTranslationLockMixin):
        return page

    specific = page.specific_deferred
    if isinstance(specific, PendingTranslationLockMixin):
        return specific
    return None


def is_blocked_by_pending_translation(page, user):
    """Whether `user` is held back from changing `page` by its content being at Smartling."""
    lockable_page = _get_pending_translation_lockable_page(page)
    if lockable_page is None:
        return False
    lock = lockable_page.get_pending_translation_lock()
    if lock is None:
        return False
    if user is None:
        # UnpublishBulkAction.execute_action() defaults user to None to skip the
        # permission check on descendants. With no user there is no
        # can_bypass_pending_translation_lock() to ask, so the lock stands.
        return True
    return lock.for_user(user)


def prefetch_pending_translation_locks(pages):
    """
    Set each page's memoised pending-translation lock from one query.

    `PendingTranslationLockMixin` memoises on ``_pending_translation_lock``, so
    filling it ahead of time costs a later ``get_lock()`` no Smartling query.
    """
    lockable_pages = []
    for page in pages:
        lockable_page = _get_pending_translation_lockable_page(page)
        if lockable_page is not None:
            lockable_pages.append(lockable_page)

    if not lockable_pages:
        return

    states_by_pk = get_pending_translation_states_by_pk(lockable_pages)
    for page in lockable_pages:
        page._pending_translation_lock = _build_pending_translation_lock(page, states_by_pk[page.pk])
