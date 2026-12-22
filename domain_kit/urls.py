from django.urls import path

from . import views

app_name = "domain_kit"

urlpatterns = [
    path("me/", views.self_service_profile_view, name="self_service"),
    path("persons/", views.persons_page_view, name="persons"),
    path("persons/vcard/", views.persons_bulk_vcard_view, name="persons_bulk_vcard"),
    path("persons/<int:pk>/drawer/", views.person_drawer_view, name="person_drawer"),
    path("persons/<int:pk>/vcard/", views.person_vcard_view, name="person_vcard"),
    path("persons/<int:pk>/photo/", views.person_photo_view, name="person_photo"),
    path("assets/", views.assets_page_view, name="assets"),
    path("documents/", views.documents_page_view, name="documents"),
    path("documents/<int:pk>/view/", views.view_document_view, name="document_view"),
    path("documents/<int:pk>/preview/", views.preview_document_view, name="document_preview"),
    path("documents/<int:pk>/edit-content/", views.edit_document_content_view, name="document_edit_content"),
    path("documents/<int:pk>/download/", views.download_document_view, name="document_download"),
    path("search/", views.global_search_view, name="search"),
    path("settings/", views.settings_page_view, name="settings"),
]
