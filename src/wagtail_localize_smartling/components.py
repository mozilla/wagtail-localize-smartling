from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from laces.typing import RenderContext

from django.db.models import BooleanField, Count, ExpressionWrapper, Subquery
from django.db.models.functions import Coalesce
from django.forms import Media
from wagtail.admin.staticfiles import versioned_static
from wagtail.admin.ui.components import Component

from .models import Job, LandedTranslationTask, Order
from .permissions import order_permission_policy


class SmartlingDashboardPanel(Component):
    """Carries the stylesheet the Smartling dashboard panels share."""

    @property
    def media(self):
        # A `class Media` body would resolve the path at import time, before
        # collectstatic has run.
        return Media(css={"all": [versioned_static("wagtail_localize_smartling/css/dashboard-panels.css")]})


class LandedTranslationsPanel(SmartlingDashboardPanel):
    order = 150
    template_name = "wagtail_localize_smartling/admin/components/_landed_translation_task_panel.html"

    def __init__(self, *args, **kwargs):
        self.max_to_show = kwargs.pop("max_to_show", None)

        super().__init__(*args, **kwargs)

    def get_all_landed_translation_tasks(self):
        return LandedTranslationTask.objects.incomplete()  # pyright: ignore[reportAttributeAccessIssue]

    def get_context_data(self, parent_context: "RenderContext | None" = None):
        context = {}
        all_tasks = self.get_all_landed_translation_tasks()
        context["tasks"] = all_tasks[: self.max_to_show]
        context["total_tasks"] = all_tasks.count()
        return context


class OpenOrdersPanel(SmartlingDashboardPanel):
    """Orders nobody has sent yet, and sends that did not finish."""

    order = 160
    template_name = "wagtail_localize_smartling/admin/components/_open_orders_panel.html"

    def __init__(self, *args, user=None, max_to_show=None, **kwargs):
        self.user = user
        self.max_to_show = max_to_show

        super().__init__(*args, **kwargs)

    def get_context_data(self, parent_context: "RenderContext | None" = None):
        # Oldest first throughout: the one that has waited longest is the one
        # most likely to have been forgotten.
        open_orders = (
            Order.objects.filter(submitted_at__isnull=True)
            .annotate(count_pages=Count("order_items"))
            .order_by("created_at")
        )
        latest_job = Order.latest_job_subquery()
        # Get the order pks for failed jobs first, to avoid annotating Orders
        # that do not have failed jobs below.
        order_ids_with_a_failed_job = Job.objects.filter(last_sync_error_at__isnull=False).values("order")
        failing_orders = (
            Order.objects.filter(submitted_at__isnull=False, pk__in=order_ids_with_a_failed_job)
            .annotate(latest_sync_error_at=Subquery(latest_job.values("last_sync_error_at")[:1]))
            # Aliased, not annotated: the groups below filter on it and nothing reads it.
            .alias(
                latest_push_is_blocked=Subquery(
                    latest_job.annotate(
                        push_is_blocked=ExpressionWrapper(
                            Job.push_is_blocked_condition(),
                            output_field=BooleanField(),
                        )
                    ).values("push_is_blocked")[:1]
                )
            )
            .filter(latest_sync_error_at__isnull=False)
            .order_by("latest_sync_error_at")
        )

        stalled_orders = failing_orders.filter(latest_push_is_blocked=False).annotate(
            # A retried job fails afresh every sweep, so how long it has gone
            # nowhere is measured from its last successful sync. A job that
            # never synced has gone nowhere since it was made.
            latest_progress_at=Subquery(
                latest_job.annotate(progress_at=Coalesce("last_synced_at", "created_at")).values("progress_at")[:1]
            ),
        )

        groups = {
            "open_orders": self._group(open_orders),
            "blocked_orders": self._group(failing_orders.filter(latest_push_is_blocked=True)),
            "stalled_orders": self._group(stalled_orders),
        }
        return {
            **groups,
            # Only show the panel if there are any (non-empty) groups.
            "has_orders": any(group["orders"] for group in groups.values()),
            # An order nobody may edit still opens, read-only, on its own screen.
            "open_order_url_name": (
                "wagtail_localize_smartling_jobs:edit"
                if self.user is not None and order_permission_policy.user_has_permission(self.user, "change")
                else "wagtail_localize_smartling_jobs:inspect"
            ),
        }

    def _group(self, orders):
        shown_orders = list(orders[: self.max_to_show])
        count_total = (
            orders.count()
            if self.max_to_show is not None and len(shown_orders) == self.max_to_show
            else len(shown_orders)
        )
        return {
            "orders": shown_orders,
            "count_total": count_total,
            "count_remaining": count_total - len(shown_orders),
        }
