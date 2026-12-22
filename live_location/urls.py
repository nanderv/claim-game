from django.urls import path

from . import owntracks, views

urlpatterns = [
    path("", views.live_location, name="live_location"),
    path("owntracks/config", views.owntracks_config_file, name="owntracks.config"),
    path("owntracks/pub", owntracks.publish, name="owntracks.publish"),
]
