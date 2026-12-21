from django.urls import path

from . import views

app_name = "one_c"
urlpatterns = [
    path("", views.index, name="index"),
    path("setup/", views.index, name="setup"),
    path("links/<uuid:uid>/", views.save_link, name="link"),
    path("receipts/", views.receipts, name="receipts"),
    path("preview/<slug:kind>/", views.upload, name="preview"),
    path("apply/<uuid:pk>/", views.apply_batch, name="apply"),
    path("reports/", views.reports, name="reports"),
    path("reports/<slug:kind>.xlsx", views.download, name="download"),
    path("<slug:key>/new/", views.legacy_feed, name="create"),
]
