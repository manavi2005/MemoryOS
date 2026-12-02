"""Workspace scoping and role checks used by every view."""

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import F
from django.utils import timezone
from django.utils.text import slugify

from .models import Membership, Workspace

SESSION_KEY = "workspace_id"


def ensure_personal_workspace(user):
    """
    The workspace a session opens when it names none: the one the user used last (then the first by name).
    Gives a user their own workspace (as owner) if they have no membership yet.
    """
    membership = (
        Membership.objects.filter(user=user)
        .select_related("workspace")
        .order_by(F("last_used_at").desc(nulls_last=True), "workspace__name")
        .first()
    )
    if membership:
        return membership
    with transaction.atomic():
        base = slugify(f"{user.username}-fleet") or "fleet"
        slug, n = base, 1
        while Workspace.objects.filter(slug=slug).exists():
            n += 1
            slug = f"{base}-{n}"
        workspace = Workspace.objects.create(name=f"{user.username}'s fleet", slug=slug, owner=user)
        return Membership.objects.create(user=user, workspace=workspace, role=Membership.Role.OWNER)


def get_membership(request):
    """The requesting user's membership in their current workspace (created on first use)."""
    cached = getattr(request, "_memoryos_membership", None)
    if cached is not None:
        return cached
    user = request.user
    membership = None
    workspace_id = request.session.get(SESSION_KEY)
    if workspace_id:
        membership = (
            Membership.objects.filter(user=user, workspace_id=workspace_id)
            .select_related("workspace")
            .first()
        )
    if membership is None:
        membership = ensure_personal_workspace(user)
        request.session[SESSION_KEY] = membership.workspace_id
    request._memoryos_membership = membership
    return membership


def mark_used(membership):
    """Remember that the user chose this workspace, so their next fresh sign-in opens it."""
    Membership.objects.filter(pk=membership.pk).update(last_used_at=timezone.now())


def get_current_workspace(request):
    return get_membership(request).workspace


def require_editor(request):
    """Return the membership if the user may change things, else raise 403."""
    membership = get_membership(request)
    if not membership.can_edit:
        raise PermissionDenied("Viewers cannot change this workspace.")
    return membership


class WorkspaceMixin:
    """For class-based views: exposes self.workspace / self.membership and scopes querysets."""

    workspace_field = "workspace"

    def dispatch(self, request, *args, **kwargs):
        self.membership = get_membership(request)
        self.workspace = self.membership.workspace
        return super().dispatch(request, *args, **kwargs)

    def scope(self, queryset):
        return queryset.filter(**{self.workspace_field: self.workspace})
