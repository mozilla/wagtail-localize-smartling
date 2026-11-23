from django.contrib import messages
from django.shortcuts import get_list_or_404
from django.utils.translation import ngettext
from wagtail.admin.views.pages.bulk_actions.unpublish import UnpublishBulkAction

from .locks import PendingTranslationLockMixin, prime_pending_translation_locks


class PendingTranslationBulkActionMixin:
    """
    Make a page bulk action see the Smartling lock.

    Wagtail's bulk actions load plain `Page` objects, so `check_perm()` asks
    `Page.get_lock()` and never reaches `PendingTranslationLockMixin`. This
    class adds the Smartling restriction to that same permission question.
    """

    @classmethod
    def get_queryset(cls, model, object_ids):
        objects = get_list_or_404(model, pk__in=object_ids)
        prime_pending_translation_locks(objects)
        return objects

    def check_perm(self, page):
        if not super().check_perm(page):  # pyright: ignore[reportAttributeAccessIssue]
            return False
        return self._blocking_lock(page) is None

    def get_actionable_objects(self):
        objects, context = super().get_actionable_objects()  # pyright: ignore[reportAttributeAccessIssue]

        blocked = [page for page in context["items_with_no_access"] if self._blocking_lock(page) is not None]
        if blocked:
            # Wagtail's own wording is "You don't have permission to unpublish
            # this page", which does not say why. This reaches the confirmation
            # screen through the messages block in `wagtailadmin/base.html`.
            messages.warning(
                self.request,  # pyright: ignore[reportAttributeAccessIssue]
                self.get_pending_translation_warning(blocked),
            )
        return objects, context

    def _blocking_lock(self, page):
        """The Smartling lock holding this user back from `page`, if there is one."""
        page = page.specific_deferred
        if not isinstance(page, PendingTranslationLockMixin):
            return None
        lock = page.get_pending_translation_lock()
        if lock is None or not lock.for_user(self.request.user):  # pyright: ignore[reportAttributeAccessIssue]
            return None
        return lock

    def get_pending_translation_warning(self, blocked):
        names = dict.fromkeys(page.get_admin_display_title() for page in blocked)
        return ngettext(
            "Smartling: this page can't be unpublished while its content is being translated: %(pages)s",
            "Smartling: these pages can't be unpublished while their content is being translated: %(pages)s",
            len(blocked),
        ) % {"pages": ", ".join(names)}


class PendingTranslationUnpublishBulkAction(PendingTranslationBulkActionMixin, UnpublishBulkAction):
    """Wagtail's Unpublish bulk action, with the Smartling lock applied."""
