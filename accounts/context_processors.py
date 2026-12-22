from accounts import discord as discord_api


def discord(request):
    return {"discord_login_enabled": discord_api.is_enabled()}
