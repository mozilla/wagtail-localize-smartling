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
from .models import Job, Order, Project
from .permissions import job_permission_policy
from .templatetags.wagtail_localize_smartling_admin_tags import smartling_job_url
from .utils import (
    format_smartling_project_url,
    get_wagtail_source_locale,
    suggest_source_locale,
)
from .viewsets import OrderPermissionPolicy


logger = logging.getLogger(__name__)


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
        self.object = self.get_object()
        if not self.object.needs_a_new_job:
            return permission_denied(request)

        # A job carries a whole order of pages, so the order is what gets
        # resent.
        order = self.object.order
        if order is None:
            return permission_denied(request)

        self.orders_report_url = reverse("wagtail_localize_smartling_jobs:index")

        if not self.object.translations_a_new_job_must_carry():
            return self.nothing_left_to_send(request)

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
        still_with_translators = list(self.object.pages_still_with_translators())
        taken_over = self.object.pages_a_later_send_took_over()
        try:
            order.submit(
                user=request.user,
                job_name=form.cleaned_data["job_name"],
                # Held back rather than dropped by submit(), so that they are
                # not reported as pages that have already been translated.
                items=order.order_items.exclude(
                    translation_source__in=still_with_translators + taken_over
                ).select_related("translation_source"),
                translations=self.object.translations_a_new_job_must_carry(),
            )
        except ValueError:
            # A locale stopped, or landed, between opening this screen and
            # confirming it.
            return self.nothing_left_to_send(request)
        except Exception:
            logger.exception("Could not resubmit order %s", order.pk)
            messages.error(
                request,
                _("'%(name)s' could not be sent to Smartling. Nothing was sent; try again.") % {"name": order.name},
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

    def nothing_left_to_send(self, request):
        messages.info(
            request,
            _("'%(name)s' has nothing left to send: every page in it has been translated or is still with Smartling.")
            % {"name": self.object.order.name},
        )
        return redirect(self.get_success_url())

    def get_context_data(self, **kwargs):
        context = super().get_context_data(object=self.object, **kwargs)
        context["view"] = self
        pending = self.object.translations_a_new_job_must_carry()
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


class SmartlingSubmitTranslationMixin(SubmitTranslationView if TYPE_CHECKING else object):
    """
    Give the user a success message that states that the object joined an order.

    wagtail_localize's success message is generic, but a little misleading for
    what happens in this library, since translating a page doesn't necessarily
    submit the translation to smartling; it may only create an order and need
    the user to submit the order to smartling.
    """

    def get_order_success_message(self, order: Order) -> str:
        raise NotImplementedError

    def get_success_message(self, locales):
        order = self._order_joined()
        if order is None:
            return super().get_success_message(locales)  # pyright: ignore[reportAttributeAccessIssue]

        message = self.get_order_success_message(order)
        if not OrderPermissionPolicy(Order).user_has_permission_for_instance(self.request.user, "change", order):
            return f"{message} {gettext('Someone who manages Smartling orders will need to send it.')}"

        return format_html(
            '{} <a href="{}">{}</a>',
            message,
            reverse("wagtail_localize_smartling_jobs:edit", args=(order.pk,)),
            gettext("Review and send the order."),
        )

    def form_valid(self, form):
        # Worked out before the pages join: afterwards the order holds some of
        # what it counts. A subtree's descendants arrive from a background task
        # that never comes back through this view, so this is the only place
        # that can say how many are still coming.
        page_count_when_complete = self._page_count_when_complete()

        response = super().form_valid(form)  # pyright: ignore[reportAttributeAccessIssue]

        if page_count_when_complete is not None:
            try:
                if (order := self._order_joined()) is not None:
                    order.record_page_count_when_complete(page_count_when_complete)
            except Exception:
                # The submission is committed by now, and this only feeds a
                # line on the order screen. Losing it is not worth a 500 on
                # work that succeeded.
                logger.exception("Could not record what the order still has to collect")

        return response

    def _page_count_when_complete(self) -> int | None:
        """What the chosen order will hold, or None when this submission promises nothing."""
        component_form = self._smartling_component_form()
        if component_form is None:
            return None

        order = component_form.cleaned_data.get("order")
        if order is None:
            return None

        if not component_form.adds_a_subtree and not (order.pk and order.page_count_when_complete):
            return None

        return component_form.page_count_when_complete

    def _smartling_component_form(self) -> JobForm | None:
        """This library's own form on the submit page, once it has been cleaned."""
        for component, _instance, form in self.components.components:
            if component["model"] is Job:
                # A disabled component is never cleaned, so it has no cleaned_data.
                return form if hasattr(form, "cleaned_data") else None
        return None

    def _order_joined(self) -> Order | None:
        """The order this object was just added to, or None if it was not."""
        component_form = self._smartling_component_form()
        if component_form is None:
            return None

        order = component_form.cleaned_data.get("order")

        # A new order is written only once a page joins it, so one still
        # unsaved means nothing joined it.
        if order is None or order.pk is None:
            return None

        # An order that already existed proves nothing either: a submission
        # that ends up with nothing to translate adds no page to it.
        source = TranslationSource.objects.get_for_instance_or_none(self.object)  # pyright: ignore[reportAttributeAccessIssue]
        if source is None or not order.order_items.filter(translation_source=source).exists():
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
