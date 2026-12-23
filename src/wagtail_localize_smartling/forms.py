from functools import cached_property
from typing import TYPE_CHECKING, Any, cast

from django import forms
from django.core.exceptions import ValidationError
from django.db.models import Count
from django.utils.html import format_html
from django.utils.text import format_lazy
from django.utils.timesince import timesince
from django.utils.translation import gettext, ngettext
from django.utils.translation import gettext_lazy as _
from wagtail.admin.forms import WagtailAdminModelForm
from wagtail.admin.staticfiles import versioned_static
from wagtail.models import Page

from .settings import settings as smartling_settings
from .utils import get_max_job_name_length, get_name_without_job_prefix, has_job_name_prefix


if TYPE_CHECKING:
    from .models import Order


class JobForm(WagtailAdminModelForm):
    """
    Custom ModelForm for the Job model. We need to add the "user" key to the
    validated data _and_ set the attribute on the instance because of the way
    wagtail-localize's translation components work.

    It also carries the choice between sending the object to Smartling now and
    collecting it into an order. The chosen order reaches the model as the
    `order` field.
    """

    SEND_NOW = "now"
    NEW_ORDER = "new"
    EXISTING_ORDER = "existing"

    how_to_send_choice = forms.ChoiceField(
        label=_("How to send this"),
        required=False,
        initial=SEND_NOW,
        widget=forms.RadioSelect,
    )
    new_order_notes = forms.CharField(label=_("Notes for translators"), required=False, widget=forms.Textarea)

    FIELDS_THAT_SHOULD_BE_EMPTY = {
        SEND_NOW: ("order", "new_order_name", "new_order_notes"),
        NEW_ORDER: ("order",),
        EXISTING_ORDER: ("new_order_name", "new_order_notes"),
    }

    def __init__(self, *args, user, source_object_instance=None, **kwargs):
        # Imported here because models.py imports this module, and
        # permissions.py imports models.py.
        from .models import Order
        from .permissions import user_may_see_orders

        super().__init__(*args, **kwargs)
        self.user = user
        self.user_may_see_orders = user_may_see_orders(user)
        self.descendant_count = (
            source_object_instance.get_descendants().count() if isinstance(source_object_instance, Page) else 0
        )
        self.fields["new_order_name"] = forms.CharField(
            label=_("Order name"),
            required=False,
            # This value is saved as Order.name, so it cannot be longer than that field.
            max_length=Order._meta.get_field("name").max_length,  # pyright: ignore[reportAttributeAccessIssue]
        )
        self.suggested_order_name = ""
        if self.descendant_count:
            # A page with descendants may be sent as a subtree, which has to go
            # into an order, so the page title is offered as the order name. A
            # second send of the same section would clash with the open order,
            # so a name _get_order_name_error refuses is not offered.
            suggested_order_name = str(source_object_instance)[: self.fields["new_order_name"].max_length]
            if not self._get_order_name_error(suggested_order_name):
                self.suggested_order_name = suggested_order_name
                self.fields["new_order_name"].help_text = _("Leave this empty to name the order '%(name)s'.") % {
                    "name": suggested_order_name
                }
        due_date_help_text = _("Applies to this job, or to the new order.")
        if self.user_may_see_orders:
            due_date_help_text = format_lazy(
                "{} {}",
                due_date_help_text,
                _("Adding to an open order leaves that order's due date alone. Change it on the order."),
            )
        self.fields["due_date"].help_text = due_date_help_text

        open_orders = (
            Order.objects.filter(submitted_at__isnull=True)
            .select_related("created_by")  # used in _describe_order
            .annotate(page_count=Count("order_items"))
        )
        if not self.user_may_see_orders:
            # Emptied rather than hidden: a posted order pk then matches no row
            # in the field's queryset.
            open_orders = open_orders.none()
        self.fields["order"].label = _("Open order")
        self.fields["order"].queryset = open_orders  # pyright: ignore[reportAttributeAccessIssue]
        self.fields["order"].label_from_instance = self._describe_order  # pyright: ignore[reportAttributeAccessIssue]

        how_to_send_choices = [
            (self.SEND_NOW, _("Send now as its own job")),
            (self.NEW_ORDER, _("Start a new order…")),
        ]
        # Keep the option when the chosen order was sent after rendering:
        # without it, how_to_send_choice fails as an invalid choice and the
        # message naming the sent order never reaches the screen.
        if open_orders.exists() or (self.user_may_see_orders and self.chosen_order_if_already_sent):
            how_to_send_choices.append((self.EXISTING_ORDER, _("Add to an open order…")))
        else:
            # Hide an empty dropdown
            self.fields["order"].widget = forms.HiddenInput()
        self.fields["how_to_send_choice"].choices = how_to_send_choices  # pyright: ignore[reportAttributeAccessIssue]
        if self.descendant_count:
            # _describe_order gives each order a page count, so the subtree is
            # stated in the same terms.
            subtree_page_count = self.descendant_count + 1
            subtree_size_text = ngettext(
                "This page and its subtree are %(count)s page.",
                "This page and its subtree are %(count)s pages.",
                subtree_page_count,
            ) % {"count": subtree_page_count}
            # order-choice.js finds this note by its data-subtree-order-note attribute
            # and unhides it once the subtree box is ticked.
            # It is built here, not in JavaScript, so makemessages collects it.
            subtree_note = _(
                "The pages in a subtree go to Smartling together, as one order, so they "
                "cannot be sent on their own. Send the order once every page has been collected."
            )
            self.fields["how_to_send_choice"].help_text = format_html(
                '{} <span data-subtree-order-note role="status" hidden>{}</span>',
                subtree_size_text,
                subtree_note,
            )

        # The "how_to_send_choice" field governs the fields below it, so it
        # should render before them.
        self.order_fields(["enabled", "how_to_send_choice", "new_order_name", "new_order_notes", "order", "due_date"])

    @property
    def media(self) -> forms.Media:
        """The form's media, plus order-choice.js, which tailors the order fields to the "How to send this" choice."""
        # A `class Media` body would resolve the path at import time, before
        # collectstatic has run.
        return super().media + forms.Media(js=[versioned_static("wagtail_localize_smartling/js/order-choice.js")])

    @cached_property
    def is_subtree_included(self) -> bool:
        """Whether this submission carries the object's descendants too."""
        # include_subtree belongs to wagtail-localize's form, which posts in
        # the same request without the component prefix.
        subtree_checkbox_value = forms.CheckboxInput().value_from_datadict(self.data, self.files, "include_subtree")
        return bool(subtree_checkbox_value) and self.descendant_count > 0

    @staticmethod
    def _describe_order(order: "Order") -> str:
        page_count = order.page_count  # pyright: ignore[reportAttributeAccessIssue]
        page_count_text = ngettext("%(count)s page", "%(count)s pages", page_count) % {"count": page_count}
        # created_by is set to NULL when the account is deleted.
        opened_by = order.created_by.get_username() if order.created_by else gettext("a deleted user")
        return gettext("%(name)s — %(pages)s, opened by %(user)s, %(age)s ago") % {
            "name": order.name,
            "pages": page_count_text,
            "user": opened_by,
            "age": timesince(order.created_at),
        }

    @staticmethod
    def _get_order_name_error(order_name: str) -> str | None:
        """Why this order cannot be given this name, or None if it can."""
        # Imported here because models.py imports this module.
        from .models import Order

        try:
            Order(name=order_name).clean()
        except ValidationError as error:
            # Overridden because Order._clean_name_unique opens with "Another
            # open order", which reads as a second order beside one being
            # edited. This screen names a new order rather than editing one.
            if Order.objects.filter(submitted_at__isnull=True, name__iexact=order_name).exists():
                return gettext("An order called '%(name)s' is already open. Pick another name.") % {"name": order_name}

            return error.message_dict["name"][0]

        return None

    @cached_property
    def chosen_order_if_already_sent(self) -> "Order | None":
        """The order that was picked, if it has since been sent to Smartling."""
        # Imported here because models.py imports this module.
        from .models import Order

        # Only open orders are offered, so one sent since this form was
        # rendered survives nowhere but the raw POST data.
        try:
            return Order.objects.filter(pk=self.data.get(self.add_prefix("order")), submitted_at__isnull=False).first()
        except (TypeError, ValueError):
            # Not a primary key at all, which the field itself reports.
            return None

    def clean(self) -> dict[str, Any]:
        # Imported here because models.py imports this module.
        from .models import Order

        cleaned_data = cast(dict[str, Any], super().clean())
        cleaned_data["user"] = self.user

        how_to_send_choice = cleaned_data.get("how_to_send_choice") or self.SEND_NOW

        if how_to_send_choice == self.SEND_NOW and self.is_subtree_included:
            # wagtail-localize submits the descendants from a background task,
            # so sending now would make a separate job for every page beneath
            # this one.
            if self.user_may_see_orders:
                advice = _(
                    "A subtree can not be sent right now. To send the subtree "
                    "with this page, either add the page and its subtree to an "
                    "open order, or start a new order for the page and its "
                    "subtree."
                )
            else:
                advice = _(
                    "A subtree can not be sent right now. To send the subtree "
                    "with this page, start a new order for the page and its subtree."
                )
            self.add_error("how_to_send_choice", advice)
            return cleaned_data

        # A filled-in field is refused when the chosen radio never reads it.
        # Dropping it silently would send a page to Smartling that the editor
        # meant for an order.
        fields_that_should_be_empty_but_are_not = [
            self.fields[field_name].label
            for field_name in self.FIELDS_THAT_SHOULD_BE_EMPTY[how_to_send_choice]
            if cleaned_data.get(field_name)
        ]
        if fields_that_should_be_empty_but_are_not:
            self.add_error(
                "how_to_send_choice",
                ngettext(
                    "The value of %(fields)s is not valid for this choice.",
                    "The values of %(fields)s are not valid for this choice.",
                    len(fields_that_should_be_empty_but_are_not),
                )
                % {"fields": ", ".join(f"'{label}'" for label in fields_that_should_be_empty_but_are_not)},
            )
            return cleaned_data

        if how_to_send_choice == self.EXISTING_ORDER and not cleaned_data.get("order"):
            if sent_order := self.chosen_order_if_already_sent:
                # The order was sent between rendering and submitting, so the
                # order field refused it as an invalid choice.
                self.errors.pop("order", None)
                if self.is_subtree_included:
                    # Sending a subtree as its own job is refused, so it is
                    # not advised here.
                    advice = _(
                        "%(name)s was sent to Smartling while you were on this page. "
                        "Start a new order for this page and its subtree."
                    )
                else:
                    advice = _(
                        "%(name)s was sent to Smartling while you were on this page. "
                        "Send this page as its own job, or start a new order."
                    )
                self.add_error("order", advice % {"name": sent_order.name})
            else:
                self.add_error("order", _("Choose an order, or start a new one."))
        elif how_to_send_choice == self.NEW_ORDER and not self.has_error("new_order_name"):
            # An empty field takes the name the help text offered. __init__
            # leaves that suggestion empty when the name is not free, so the
            # check below asks for a name instead.
            order_name = (cleaned_data.get("new_order_name") or "").strip() or self.suggested_order_name
            if not order_name:
                self.add_error("new_order_name", _("Give the order a name."))
            elif name_error := self._get_order_name_error(order_name):
                self.add_error("new_order_name", name_error)
            else:
                # Left unsaved. The order is written as the first page joins
                # it, so a submission that adds no page leaves no empty order.
                cleaned_data["order"] = Order(
                    name=order_name,
                    notes=cleaned_data.get("new_order_notes") or "",
                    due_date=cleaned_data.get("due_date"),
                    created_by=self.user,
                )

        return cleaned_data

    def save(self, commit=True):
        obj = super().save(commit=False)
        obj.user = self.user
        if commit:
            obj.save()
            self.save_m2m()
        return obj


class ResubmitOrderForm(forms.Form):
    """Names the Smartling job that resending an order will create."""

    def __init__(self, *args, order, **kwargs):
        kwargs.setdefault("initial", {"job_name": order.suggested_job_name()})
        super().__init__(*args, **kwargs)
        self.order = order
        self.fields["job_name"] = forms.CharField(
            label=_("Job name"),
            help_text=_("Smartling refuses a name one of its jobs already has."),
            max_length=get_max_job_name_length(),
        )

    def clean_job_name(self) -> str:
        # Imported here because models.py imports this module.
        from .models import Job, Order

        job_name = self.cleaned_data["job_name"]
        # Checked here because Smartling's own rejection arrives in a
        # background task, which a user won't see.
        if Job.name_is_taken(job_name):
            raise ValidationError(
                _("A Smartling job is already called '%(name)s'. Pick another name.") % {"name": job_name},
                code="job_name_taken",
            )

        if not has_job_name_prefix(job_name):
            raise ValidationError(
                _("Keep the '%(prefix)s ' that every job from here carries.")
                % {"prefix": smartling_settings.JOB_NAME_PREFIX},
                code="missing_prefix",
            )
        order_name = get_name_without_job_prefix(job_name)

        # An order's first send is named after the order, so taking that name
        # here would leave _clean_name_unique refusing to save that order.
        if Order.objects.exclude(pk=self.order.pk).filter(name__iexact=order_name).exists():
            raise ValidationError(
                _("An order is already called '%(name)s'. Pick another name.") % {"name": order_name},
                code="order_name_taken",
            )

        return job_name
