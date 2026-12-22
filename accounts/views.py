from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login, update_session_auth_hash
from django.contrib.auth.decorators import login_required, user_passes_test
from django.contrib.auth.forms import SetPasswordForm, UserCreationForm
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from accounts.forms import InviteForm
from accounts.models import Invite

staff_required = user_passes_test(lambda u: u.is_active and u.is_staff)


def public_url(request, path: str) -> str:
    """The full URL of `path` as people outside see it, for sharing.

    Uses DJANGO_PUBLIC_URL when it is set. Without it the URL is built from
    the request; TLS ends at the proxy, so the request looks like plain http,
    and https is assumed when `https://<this host>` is a trusted origin.
    """
    if settings.PUBLIC_URL:
        return settings.PUBLIC_URL + path
    url = request.build_absolute_uri(path)
    if url.startswith("http://") and f"https://{request.get_host()}" in settings.CSRF_TRUSTED_ORIGINS:
        url = "https://" + url.removeprefix("http://")
    return url


@staff_required
def invite_list(request):
    """Staff create invite links here and see the ones they made."""
    if request.method == "POST":
        form = InviteForm(request.POST)
        if form.is_valid():
            invite = Invite.create(created_by=request.user, **form.cleaned_data)
            return redirect(f"{request.path}?new={invite.pk}")
    else:
        form = InviteForm()

    invites = Invite.objects.select_related("created_by").prefetch_related("used_by")[:100]
    return render(request, "accounts/invite_list.html", {
        "form": form,
        "invites": [
            {"invite": i, "url": public_url(request, i.get_absolute_url())}
            for i in invites
        ],
        "new_id": request.GET.get("new"),
    })


@staff_required
@require_POST
def invite_revoke(request, invite_id):
    Invite.objects.filter(pk=invite_id).update(revoked=True)
    return redirect("invite.list")


def signup(request, token):
    """Create an account with an invite link, then log in."""
    invite = get_object_or_404(Invite, token=token)
    if not invite.is_usable():
        return render(request, "accounts/invite_invalid.html", {"invite": invite}, status=410)
    if request.user.is_authenticated:
        return render(request, "accounts/signup.html", {"invite": invite, "already_logged_in": True})

    if request.method == "POST":
        form = UserCreationForm(request.POST)
        if form.is_valid():
            with transaction.atomic():
                # Lock the invite so two sign-ups cannot both take its last use.
                invite = Invite.objects.select_for_update().get(pk=invite.pk)
                if not invite.is_usable():
                    return render(request, "accounts/invite_invalid.html", {"invite": invite}, status=410)
                user = form.save()
                invite.used_by.add(user)
            login(request, user, backend="django.contrib.auth.backends.ModelBackend")
            return redirect(settings.LOGIN_REDIRECT_URL)
    else:
        form = UserCreationForm()
    return render(request, "accounts/signup.html", {"invite": invite, "form": form})


@login_required
def account(request):
    """The user's own account: their Discord account and password."""
    return render(request, "accounts/account.html", {
        "discord": getattr(request.user, "discord", None),
    })


@login_required
def set_password(request):
    """A first password, for users who signed up with Discord.

    Users who already have one change it with Django's password_change,
    which asks for the old one.
    """
    if request.user.has_usable_password():
        return redirect("password_change")
    if request.method == "POST":
        form = SetPasswordForm(request.user, request.POST)
        if form.is_valid():
            form.save()
            update_session_auth_hash(request, form.user)
            messages.success(request, "Password set. You can now also log in with it.")
            return redirect("account")
    else:
        form = SetPasswordForm(request.user)
    return render(request, "accounts/set_password.html", {"form": form})
