from django.contrib import messages
from django.shortcuts import get_list_or_404
from django.utils.translation import ngettext
from wagtail.admin.views.pages.bulk_actions.unpublish import UnpublishBulkAction

from .locks import is_blocked_by_pending_translation, prefetch_pending_translation_locks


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
        prefetch_pending_translation_locks(objects)
        return objects

    def check_perm(self, page):
        if not super().check_perm(page):  # pyright: ignore[reportAttributeAccessIssue]
            return False
        return not self._is_blocked(page)

    def get_actionable_objects(self):
        objects, context = super().get_actionable_objects()  # pyright: ignore[reportAttributeAccessIssue]

        blocked_pages = [page for page in context["items_with_no_access"] if self._is_blocked(page)]
        if blocked_pages:
            # Wagtail's wording, "You don't have permission to unpublish this
            # page", does not say why. The warning reaches the confirmation
            # screen through the `messages` div in `wagtailadmin/base.html`.
            messages.warning(
                self.request,  # pyright: ignore[reportAttributeAccessIssue]
                self.get_pending_translation_warning(blocked_pages),
            )
        return objects, context

    def _is_blocked(self, page):
        """Whether the pending-translation lock holds this user back from `page`."""
        return is_blocked_by_pending_translation(
            page,
            self.request.user,  # pyright: ignore[reportAttributeAccessIssue]
        )

    def get_pending_translation_warning(self, blocked_pages):
        unique_page_titles = dict.fromkeys(page.get_admin_display_title() for page in blocked_pages)
        return ngettext(
            "Smartling: this page can't be unpublished while its content is being translated: %(pages)s",
            "Smartling: these pages can't be unpublished while their content is being translated: %(pages)s",
            len(blocked_pages),
        ) % {"pages": ", ".join(unique_page_titles)}


class PendingTranslationUnpublishBulkAction(PendingTranslationBulkActionMixin, UnpublishBulkAction):
    """Wagtail's Unpublish bulk action, with the Smartling lock applied."""
