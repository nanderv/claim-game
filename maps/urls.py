from django.urls import path

from . import views

urlpatterns = [
    path("", views.map_list, name="map.list"),
    path("import", views.import_files, name="map.import"),
    path("import/kml", views.import_kml, name="map.import_kml"),
    path("import/kml/<uuid:upload>", views.import_kml_layers, name="map.import_kml_layers"),
    path("view/<slug:id>", views.view_map, name="map.view"),
    path("view/<slug:id>/edit", views.edit_map, name="map.edit"),
    # The editor and the data without a version number are the latest version's.
    path("view/<slug:id>/editor", views.editor, name="map.editor"),
    path("view/<slug:id>/editor/edit", views.editor_edit, name="map.editor_edit"),
    path("view/<slug:id>/reimport", views.reimport_files, name="map.reimport"),
    path("view/<slug:id>/reimport/kml", views.import_kml, name="map.reimport_kml"),
    path("view/<slug:id>/copy", views.copy, name="map.copy"),
    path("view/<slug:id>/json", views.map_data, name="map.data"),
    path("view/<slug:id>/versions", views.versions, name="map.versions"),
    path("view/<slug:id>/versions/new", views.version_create, name="map.version_create"),
    path("view/<slug:id>/versions/<int:number>", views.view_map, name="map.version_view"),
    path("view/<slug:id>/versions/<int:number>/json", views.map_data, name="map.version_data"),
    path("view/<slug:id>/versions/<int:number>/editor", views.editor, name="map.version_editor"),
    path("view/<slug:id>/versions/<int:number>/editor/edit", views.editor_edit, name="map.version_editor_edit"),
    path("view/<slug:id>/versions/<int:number>/properties", views.properties, name="map.version_properties"),
    path("view/<slug:id>/versions/<int:number>/properties/sheet", views.properties_sheet,
         name="map.version_properties_sheet"),
    path("view/<slug:id>/versions/<int:number>/delete", views.version_delete, name="map.version_delete"),
]
