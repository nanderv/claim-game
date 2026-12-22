"""
URL configuration for claim_game project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/6.1/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.contrib import admin
from django.contrib.auth import views as auth_views
from django.urls import include, path

from game import views as game_views

urlpatterns = [
    path("", game_views.home, name="home"),
    path("accounts/", include("accounts.urls")),
    # Django's account views without the password reset: the site sends no
    # mail, so a reset would only print its link in the server's log.
    path("accounts/login/", auth_views.LoginView.as_view(), name="login"),
    path("accounts/logout/", auth_views.LogoutView.as_view(), name="logout"),
    path("accounts/password_change/", auth_views.PasswordChangeView.as_view(), name="password_change"),
    path("accounts/password_change/done/", auth_views.PasswordChangeDoneView.as_view(),
         name="password_change_done"),
    path('admin/', admin.site.urls),
    path("map/", include("maps.urls")),
    path("game/", include("game.urls")),
    path("game/", include("bounties.urls")),
    path("game/", include("challenges.urls")),
    path("game/", include("goals.urls")),
    path("game/", include("quests.urls")),
    path("game/", include("photobook.urls")),
    path("game/", include("uploads.urls")),
    path("telegram/", include("telegram_bot.urls")),
    path("live-location/", include("live_location.urls")),

]
