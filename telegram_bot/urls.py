from django.urls import path
from django.views.generic import RedirectView

urlpatterns = [
    # Linking Telegram moved to the live location page; old links keep working.
    path("", RedirectView.as_view(pattern_name="live_location", permanent=False)),
]
