from django.conf import settings
from django.db import models
from django.db.models import Q


class Workspace(models.Model):
    """
    A team's fleet: the unit that owns hosts, policies, and benchmark runs.

    Every query in the app is scoped to the requesting user's workspace, which is
    how one operator's fleet stays invisible to another's.
    """

    name = models.CharField(max_length=80)
    slug = models.SlugField(max_length=90, unique=True)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,  # deleting a user must not silently delete a team's fleet
        related_name="owned_workspaces",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class Membership(models.Model):
    """
    A user's role in a workspace. Owners and operators may change policies and
    run simulations; viewers can only read.
    """

    class Role(models.TextChoices):
        OWNER = "owner", "Owner"
        OPERATOR = "operator", "Operator"
        VIEWER = "viewer", "Viewer"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="memberships"
    )
    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name="memberships")
    role = models.CharField(max_length=16, choices=Role.choices, default=Role.OPERATOR)
    joined_at = models.DateTimeField(auto_now_add=True)
    # Set when the user switches to this workspace; a fresh sign-in opens the most recently used one.
    last_used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["workspace__name", "user__username"]
        constraints = [
            models.UniqueConstraint(fields=["user", "workspace"], name="unique_membership"),
            models.CheckConstraint(
                condition=Q(role__in=["owner", "operator", "viewer"]), name="membership_role_valid"
            ),
        ]

    def __str__(self):
        return f"{self.user} in {self.workspace} ({self.role})"

    @property
    def can_edit(self):
        return self.role in (self.Role.OWNER, self.Role.OPERATOR)
