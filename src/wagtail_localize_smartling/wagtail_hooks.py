from django.urls import include, path, reverse
from django.utils.html import format_html
from django.utils.translation import gettext as _
from wagtail import hooks
from wagtail.admin.menu import MenuItem
from wagtail.admin.staticfiles import versioned_static

from . import admin_urls
from .bulk_actions import PendingTranslationUnpublishBulkAction
from .components import LandedTranslationsPanel, OpenOrdersPanel
from .models import Job
from .permissions import job_permission_policy
from .settings import settings as smartling_settings
from .views import (
    SmartlingResubmitJobView,
    SmartlingSubmitPageTranslationView,
    SmartlingSubmitSnippetTranslationView,
)
from .viewsets import smartling_order_viewset


try:
    # The register_permission_policy is added in Wagtail 8.
    from wagtail.permissions import register_permission_policy
except ImportError:
    # Wagtail < 8.0 has no permission policy registry. This branch can be
    # removed when we drop support for Wagtail 7.
    pass
else:
    # Registering here stops Wagtail 8.0+ from auto-registering the viewset's
    # permission_policy, which it does with a RemovedInWagtail90Warning.
    register_permission_policy(Job, job_permission_policy, exact_class=True)


# Registered at order 100 so this action replaces Wagtail's, which registers at
# the default order 0. The bulk-action registry keys on action_type and keeps
# the last hook it is given, and get_hooks() sorts by order.
hooks.register("register_bulk_action", PendingTranslationUnpublishBulkAction, order=100)


@hooks.register("register_admin_urls")  # pyright: ignore[reportOptionalCall]
def register_admin_urls():
    return [
        path("smartling/", include(admin_urls)),
        path(
            "smartling-jobs/resubmit/<int:job_id>/",
            SmartlingResubmitJobView.as_view(),
            name="wagtail_localize_smartling_retry_job",
        ),
    ]


# Registered ahead of every other app's URLs so that these paths, which
# wagtail-localize also claims, resolve to the views below. Reversing
# wagtail-localize's own URL names still works and still points here.
@hooks.register("register_admin_urls", order=-1)  # pyright: ignore[reportOptionalCall]
def register_submit_translation_urls():
    return [
        path(
            "localize/submit/page/<int:page_id>/",
            SmartlingSubmitPageTranslationView.as_view(),
            name="smartling_submit_page_translation",
        ),
        path(
            "localize/submit/snippet/<slug:app_label>/<slug:model_name>/<str:pk>/",
            SmartlingSubmitSnippetTranslationView.as_view(),
            name="smartling_submit_snippet_translation",
        ),
    ]


@hooks.register("register_settings_menu_item")  # pyright: ignore[reportOptionalCall]
def register_smartling_settings_menu_item():
    return MenuItem(
        _("Smartling"),
        reverse("wagtail_localize_smartling:status"),
        icon_name="wagtail-localize-language",
    )


@hooks.register("register_admin_viewset")  # pyright: ignore[reportOptionalCall]
def register_viewset():
    return smartling_order_viewset


@hooks.register("construct_homepage_panels")  # pyright: ignore[reportOptionalCall]
def add_landed_translations_panel(request, panels):
    _group_name = smartling_settings.TRANSLATION_APPROVER_GROUP_NAME
    if _group_name in request.user.groups.all().values_list("name", flat=True):
        panels.append(LandedTranslationsPanel(max_to_show=smartling_settings.MAX_APPROVAL_TASKS_ON_DASHBOARD))


@hooks.register("construct_homepage_panels")  # pyright: ignore[reportOptionalCall]
def add_open_orders_panel(request, panels):
    # Show only to users with the view_order permission.
    if request.user.has_perm("wagtail_localize_smartling.view_order"):
        panels.append(OpenOrdersPanel(user=request.user, max_to_show=smartling_settings.MAX_ORDERS_ON_DASHBOARD))


@hooks.register("insert_global_admin_js")  # pyright: ignore[reportOptionalCall]
def default_send_to_smartling_js():
    """
    Pre-tick the "Send to Smartling" checkbox on wagtail-localize's
    submit/update-translation forms when the host project has opted in
    via `SEND_TO_SMARTLING_BY_DEFAULT`.

    wagtail-localize hardcodes the checkbox's initial state to
    unchecked, with no parameter, hook, or settable attribute to
    override it. Rather than patching upstream internals at runtime,
    we ship a small static script that ticks the checkbox client-side.
    Loading via `<script src>` (rather than inline) keeps the script
    compatible with hosts running a `script-src 'self'` CSP without
    needing `'unsafe-inline'`.
    """
    if not smartling_settings.SEND_TO_SMARTLING_BY_DEFAULT:
        return ""

    return format_html(
        '<script src="{src}"></script>',
        src=versioned_static("wagtail_localize_smartling/js/default-send-to-smartling.js"),
    )


@hooks.register("insert_global_admin_js")  # pyright: ignore[reportOptionalCall]
def order_choice_js():
    """
    Show only the order fields that the chosen "How to send this" option uses,
    on wagtail-localize's submit/update-translation forms.
    """
    return format_html(
        '<script src="{src}"></script>',
        src=versioned_static("wagtail_localize_smartling/js/order-choice.js"),
    )
