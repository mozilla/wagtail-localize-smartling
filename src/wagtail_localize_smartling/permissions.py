from typing import TYPE_CHECKING

from wagtail.permission_policies import ModelPermissionPolicy

from .models import Job, Order


if TYPE_CHECKING:
    from django.contrib.auth.base_user import AbstractBaseUser
    from django.contrib.auth.models import AnonymousUser


class JobPermissionPolicy(ModelPermissionPolicy):
    def user_has_permission(self, user, action):
        if action in ["add", "change"]:
            return False

        return super().user_has_permission(user, action)


job_permission_policy = JobPermissionPolicy(Job)


class OrderPermissionPolicy(ModelPermissionPolicy):
    def user_has_permission(self, user, action):
        # An order is opened by adding a page to it from that page's own submit
        # form. The UI here does not offer a way to add an Order, since the user
        # is not given the ability to add pages to it.
        if action == "add":
            return False

        return super().user_has_permission(user, action)

    def user_has_permission_for_instance(self, user, action, instance):
        # Sent orders can not be edited, since they are the record of what is in
        # Smartling.
        if action in {"change", "delete"} and not instance.is_draft:
            return False

        return super().user_has_permission_for_instance(user, action, instance)


order_permission_policy = OrderPermissionPolicy(Order)


def user_may_resubmit(user: "AbstractBaseUser | AnonymousUser") -> bool:
    """Whether a user holds the permission SmartlingResubmitJobView requires."""
    return job_permission_policy.user_has_permission(user, "view")


def user_may_see_orders(user: "AbstractBaseUser | AnonymousUser") -> bool:
    return order_permission_policy.user_has_any_permission(user, ["view", "change"])
