from django.urls import path

from . import discord_views, views

urlpatterns = [
    path("me/", views.account, name="account"),
    path("me/password/", views.set_password, name="account.set_password"),
    path("discord/login/", discord_views.start, name="discord.login"),
    path("discord/callback/", discord_views.callback, name="discord.callback"),
    path("discord/unlink/", discord_views.unlink, name="discord.unlink"),
    path("invites/", views.invite_list, name="invite.list"),
    path("invites/<int:invite_id>/revoke", views.invite_revoke, name="invite.revoke"),
    path("join/<str:token>/", views.signup, name="invite.signup"),
]
