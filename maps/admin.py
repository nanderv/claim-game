from django import forms
from django.contrib import admin

from maps.models import Landmark, Line, Map, MapVersion, RoutePoint, timezone_names


class MapForm(forms.ModelForm):
    class Meta:
        model = Map
        fields = "__all__"
        widgets = {"timezone": forms.Select(choices=[(name, name) for name in timezone_names()])}


@admin.register(Map)
class MapAdmin(admin.ModelAdmin):
    form = MapForm
    list_display = ("name", "timezone")


@admin.register(MapVersion)
class MapVersionAdmin(admin.ModelAdmin):
    # Make and delete versions on the map's versions page (maps/versions.py): it copies the places.
    list_display = ("map__name", "number", "note", "created_at")
    list_filter = ["map__name"]
    readonly_fields = ("map", "number", "based_on", "created_at")

    def has_add_permission(self, request):
        return False


class LineAdmin(admin.ModelAdmin):
    list_display = ('name', 'map__name', 'version__number', 'color', 'width', 'properties')
    list_filter = ["map__name"]


admin.site.register(Line, LineAdmin)


class RoutePointAdmin(admin.ModelAdmin):
    list_display = ('name', 'map__name', 'version__number', 'zone__name', 'zone__big_zone')
    list_filter = ["map__name", 'zone__name', 'zone__big_zone']


admin.site.register(RoutePoint, RoutePointAdmin)


class LandmarkAdmin(admin.ModelAdmin):
    list_display = ('name', 'category', 'map__name', 'version__number', 'zone__name', 'zone__big_zone')
    list_filter = ["map__name", 'category', 'zone__big_zone']


admin.site.register(Landmark, LandmarkAdmin)
