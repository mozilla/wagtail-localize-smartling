from typing import TYPE_CHECKING

from wagtail.permission_policies import ModelPermissionPolicy

from .models import Job


if TYPE_CHECKING:
    from django.contrib.auth.base_user import AbstractBaseUser
    from django.contrib.auth.models import AnonymousUser


class JobPermissionPolicy(ModelPermissionPolicy):
    def user_has_permission(self, user, action):
        if action in ["add", "change"]:
            return False

        return super().user_has_permission(user, action)


job_permission_policy = JobPermissionPolicy(Job)


def user_may_resubmit(user: "AbstractBaseUser | AnonymousUser") -> bool:
    """Whether a user holds the permission SmartlingResubmitJobView requires."""
    return job_permission_policy.user_has_permission(user, "view")
