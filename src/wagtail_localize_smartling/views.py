import logging

from typing import TYPE_CHECKING, Any

from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.functional import cached_property
from django.utils.html import format_html
from django.utils.translation import gettext, ngettext
from django.utils.translation import gettext_lazy as _
from django.views.generic import TemplateView
from laces.components import MediaContainer
from wagtail.admin.auth import permission_denied
from wagtail.admin.utils import get_valid_next_url_from_request
from wagtail.admin.views.generic import (
    PermissionCheckedMixin,
    WagtailAdminTemplateMixin,
)
from wagtail.models import Locale
from wagtail_localize.models import TranslationSource
from wagtail_localize.views.submit_translations import (
    SubmitPageTranslationView,
    SubmitSnippetTranslationView,
    SubmitTranslationView,
)

from .components import LandedTranslationsPanel
from .forms import JobForm, ResubmitOrderForm
from .models import Job, NothingToTranslateError, Order, Project, ResendScope
from .permissions import job_permission_policy, order_permission_policy, user_may_resubmit
from .templatetags.wagtail_localize_smartling_admin_tags import smartling_job_url
from .utils import (
    format_smartling_project_url,
    get_wagtail_source_locale,
    subtree_pages_arrive_later,
    suggest_source_locale,
)


logger = logging.getLogger(__name__)

NOTHING_LEFT_TO_SEND_MESSAGE = _(
    "'%(name)s' has nothing left to send: every page in it has been translated or is still with Smartling."
)
COULD_NOT_RESEND_MESSAGE = _("'%(name)s' could not be sent to Smartling. Nothing was sent; try again.")


class SmartlingStatusView(  # pyright: ignore[reportIncompatibleMethodOverride, reportGeneralTypeIssues]
    WagtailAdminTemplateMixin, TemplateView
):
    _show_breadcrumbs = True
    page_title = _("Smartling")
    template_name = "wagtail_localize_smartling/admin/smartling_status.html"

    def get_breadcrumbs_items(self):  # pyright: ignore[reportIncompatibleMethodOverride]
        return super().get_breadcrumbs_items() + [{"url": "", "label": _("Smartling")}]

    def get_context_data(self, **kwargs):
        try:
            project = Project.get_current()
        except Exception:
            logger.exception("Failed to get current Smartling project")
            project = None

        context: dict[str, Any] = {
            "project": project,
        }

        if project:
            # Link to the project in the Smartling dashboard
            context["project_url"] = format_smartling_project_url(project)

            # List the target locales of the Smartling project
            context["target_locales"] = [
                {
                    "description": tl.description,
                    "enabled": tl.enabled,
                }
                for tl in project.target_locales.all()
            ]

            # Source locale information
            context["wagtail_source_locale"] = get_wagtail_source_locale(project)
            suggested = suggest_source_locale(project)
            if suggested is not None:
                try:
                    locale = Locale.objects.get(language_code=suggested[0])
                except Locale.DoesNotExist:
                    locale = None
                context["suggested_source_locale_exists"] = locale is not None
                context["suggested_source_locale"] = {
                    "language_code": suggested[0],
                    "label": suggested[1],
                }
                if locale is not None:
                    context["suggested_source_locale"]["url"] = reverse("wagtaillocales:edit", kwargs={"pk": locale.pk})

            else:
                context["suggested_source_locale"] = None
                context["suggested_source_locale_exists"] = False

        return super().get_context_data(**context)


class SmartlingResubmitJobView(  # pyright: ignore[reportIncompatibleMethodOverride, reportGeneralTypeIssues]
    PermissionCheckedMixin, WagtailAdminTemplateMixin, TemplateView
):
    _show_breadcrumbs = True
    page_title = _("Resubmit to Smartling")
    template_name = "wagtail_localize_smartling/admin/resubmit_job.html"
    header_icon = "wagtail-localize-language"
    object: Job
    permission_required = "view"
    orders_report_url: str = ""

    # Wagtail >= 8.0 declares permission_policy as a cached_property, so a plain
    # class attribute here fails type checking.
    @cached_property
    def permission_policy(self):
        return job_permission_policy

    @cached_property
    def resend_scope(self) -> ResendScope:
        """What a new job would carry, worked out once for the request."""
        return self.object.get_resend_scope()

    def get_breadcrumbs_items(self):  # pyright: ignore[reportIncompatibleMethodOverride]
        return super().get_breadcrumbs_items() + [
            {"url": self.orders_report_url, "label": _("Smartling orders")},
            {"url": "", "label": self.page_title},
        ]

    def get_object(self):
        return get_object_or_404(
            Job.objects.prefetch_related(*Job.RESUBMIT_SCOPE_PREFETCH), pk=self.kwargs.get("job_id")
        )

    def dispatch(self, request, *args, **kwargs):
        # PermissionCheckedMixin checks this too, but not until super().dispatch()
        # below, which the branches that name the order return before reaching.
        if not user_may_resubmit(request.user):
            return permission_denied(request)

        self.object = self.get_object()
        if not self.object.needs_a_new_job:
            return permission_denied(request)

        # A job carries a whole order of pages, so the order is what gets
        # resent.
        order = self.object.order
        if order is None:
            return permission_denied(request)

        self.orders_report_url = reverse("wagtail_localize_smartling_jobs:index")

        if not self.resend_scope.to_send_again:
            return self._report_nothing_left_to_send(request)

        return super().dispatch(request, *args, **kwargs)

    def get_form(self, data=None) -> ResubmitOrderForm:
        return ResubmitOrderForm(data, order=self.object.order)

    def get(self, request, *args, **kwargs):
        return self.render_to_response(self.get_context_data(form=self.get_form()))

    def post(self, request, *args, **kwargs):
        form = self.get_form(request.POST)
        if not form.is_valid():
            return self.render_to_response(self.get_context_data(form=form))

        order = self.object.order
        still_with_translators = self.resend_scope.still_with_translators
        taken_over = self.resend_scope.taken_over_by_a_later_send
        try:
            order.submit(
                user=request.user,
                job_name=form.cleaned_data["job_name"],
                # Excluded here rather than left for submit() to drop, which
                # would report them as already translated.
                items=order.order_items.exclude(
                    translation_source__in=still_with_translators + taken_over
                ).select_related("translation_source"),
                translations=self.resend_scope.to_send_again,
            )
        except NothingToTranslateError:
            # A locale stopped, or landed, between opening this screen and
            # confirming it.
            return self._report_nothing_left_to_send(request)
        except Exception:
            # A name taken between the form checking it and submit() checking
            # it again lands here, as does Project.get_current() reaching
            # Smartling on a cold cache.
            logger.exception("Could not resubmit order %s", order.pk)
            messages.error(
                request,
                COULD_NOT_RESEND_MESSAGE % {"name": order.name},
            )
            return redirect(self.get_success_url())

        messages.success(request, _("'%(name)s' was resent to Smartling.") % {"name": order.name})

        if order.dropped_order_items:
            messages.info(
                request,
                ngettext(
                    "%(count)d page had already been translated and was not sent again: %(pages)s.",
                    "%(count)d pages had already been translated and were not sent again: %(pages)s.",
                    len(order.dropped_order_items),
                )
                % {"count": len(order.dropped_order_items), "pages": order.dropped_page_names},
            )

        if taken_over:
            messages.info(
                request,
                ngettext(
                    "%(count)d page is already on a later send and was not sent again: %(pages)s.",
                    "%(count)d pages are already on a later send and were not sent again: %(pages)s.",
                    len(taken_over),
                )
                % {"count": len(taken_over), "pages": ", ".join(source.object_repr for source in taken_over)},
            )

        if still_with_translators:
            messages.info(
                request,
                ngettext(
                    "%(count)d page is still with Smartling from the previous send and was not sent again: %(pages)s.",
                    "%(count)d pages are still with Smartling from the previous send and were not sent again: "
                    "%(pages)s.",
                    len(still_with_translators),
                )
                % {
                    "count": len(still_with_translators),
                    "pages": ", ".join(source.object_repr for source in still_with_translators),
                },
            )

        return redirect(self.get_success_url())

    def get_success_url(self):
        return get_valid_next_url_from_request(self.request) or self.orders_report_url

    def _report_nothing_left_to_send(self, request):
        """Say why no new job was made, then redirect where a successful resend would."""
        messages.info(
            request,
            NOTHING_LEFT_TO_SEND_MESSAGE % {"name": self.object.order.name},
        )
        return redirect(self.get_success_url())

    def get_context_data(self, **kwargs):
        context = super().get_context_data(object=self.object, **kwargs)
        context["view"] = self
        pending = self.resend_scope.to_send_again
        context["order"] = self.object.order
        context["page_count"] = len(
            {
                translation.source_id  # pyright: ignore[reportAttributeAccessIssue]
                for translation in pending
            }
        )
        locale_ids = {
            translation.target_locale_id  # pyright: ignore[reportAttributeAccessIssue]
            for translation in pending
        }
        context["locale_names"] = ", ".join(str(locale) for locale in Locale.objects.filter(pk__in=locale_ids))
        if smartling_url := smartling_job_url(self.object):
            context["view_url"] = format_html(
                '<a href="{}" title="Reference {}" target="_blank">{}</a>',
                smartling_url,
                self.object.reference_number,
                _("View job in Smartling"),
            )

        return context


# At runtime this is a plain mixin. The real base arrives through
# SmartlingSubmitPageTranslationView and SmartlingSubmitSnippetTranslationView.
# The TYPE_CHECKING base only gives the type checker the method signatures.
class SmartlingSubmitTranslationMixin(SubmitTranslationView if TYPE_CHECKING else object):
    """
    Replace wagtail-localize's success message when the object joined an order.

    wagtail-localize reports that the object was submitted for translation. An
    object that joined an order has not reached Smartling, so wagtail-localize's
    message is misleading (the order must be sent first).
    Subclasses must implement get_order_success_message.
    """

    def get_order_success_message(self, order: Order) -> str:
        raise NotImplementedError

    def get_success_message(self, locales):
        order = self._get_joined_order()
        if order is None:
            return super().get_success_message(locales)  # pyright: ignore[reportAttributeAccessIssue]

        message = self.get_order_success_message(order)
        if self._subtree_is_still_arriving():
            message = "{} {}".format(
                message,
                gettext(
                    "The pages in its subtree are being added in the background and will appear on the order shortly."
                ),
            )

        if not order_permission_policy.user_has_permission_for_instance(self.request.user, "change", order):
            return f"{message} {gettext('Someone who manages Smartling orders will need to send it.')}"

        return format_html(
            '{} <a href="{}">{}</a>',
            message,
            reverse("wagtail_localize_smartling_jobs:edit", args=(order.pk,)),
            gettext("Review and send the order."),
        )

    def _subtree_is_still_arriving(self) -> bool:
        """Whether this submission left a subtree for a worker to add to the order."""
        if not subtree_pages_arrive_later():
            return False

        component_form = self._smartling_component_form()
        return component_form is not None and component_form.is_subtree_included

    def _smartling_component_form(self) -> JobForm | None:
        """The Smartling job component's form, or None when that component is absent or was not cleaned."""
        for component, _instance, form in self.components.components:
            if component["model"] is Job:
                # A disabled component is never cleaned, so it has no cleaned_data.
                return form if hasattr(form, "cleaned_data") else None
        return None

    def _get_joined_order(self) -> Order | None:
        """The order this object was just added to, or None if it was not."""
        component_form = self._smartling_component_form()
        if component_form is None:
            return None

        order = component_form.cleaned_data.get("order")

        # A new order is written only once a page joins it, so one still
        # unsaved means nothing joined it.
        if order is None or order.pk is None:
            return None

        # An order that already existed needs the check too. A submission with
        # nothing to translate adds no page to it.
        translation_source = TranslationSource.objects.get_for_instance_or_none(self.object)  # pyright: ignore[reportAttributeAccessIssue]
        if translation_source is None or not order.order_items.filter(translation_source=translation_source).exists():
            return None
        return order


class SmartlingSubmitPageTranslationView(SmartlingSubmitTranslationMixin, SubmitPageTranslationView):
    def get_order_success_message(self, order: Order) -> str:
        return gettext(
            "The page '%(page_title)s' was added to order '%(order)s'. It has not been sent to Smartling yet."
        ) % {"page_title": self.object.get_admin_display_title(), "order": order.name}


class SmartlingSubmitSnippetTranslationView(SmartlingSubmitTranslationMixin, SubmitSnippetTranslationView):
    def get_order_success_message(self, order: Order) -> str:
        return gettext(
            "The %(model_name)s '%(object)s' was added to order '%(order)s'. It has not been sent to Smartling yet."
        ) % {"model_name": self.object._meta.verbose_name, "object": self.object, "order": order.name}


def landed_translations_list(request):
    components = MediaContainer(
        [
            LandedTranslationsPanel(),
        ]
    )

    return render(
        request,
        "wagtail_localize_smartling/admin/landed_translation_tasks.html",
        {
            "components": components,
        },
    )
