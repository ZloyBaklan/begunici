from django.urls import path

from . import views

app_name = "one_c"
urlpatterns = [
    path("", views.index, name="index"),
    path("catalog-review/", views.catalog_review, name="catalog-review"),
    path("feed-expenses/", views.feed_expenses, name="feed-expenses"),
    path("bshp-package/", views.bshp_package, name="bshp-package"),
    path("<slug:key>/new/", views.create, name="create"),
    path("documents/<int:pk>/", views.document, name="document"),
    path("documents/<int:pk>/revise/", views.revise, name="revise"),
    path("documents/<int:pk>/adjust/<slug:kind>/", views.adjust, name="adjust"),
    path("documents/<int:pk>/adjust/<slug:kind>/review/", views.review_adjustment, name="review-adjustment"),
    path("documents/<int:pk>/download/", views.download, name="download"),
    path("documents/<int:pk>/download-bshp-fields/", views.download_bshp_fields, name="download-bshp-fields"),
    path("documents/<int:pk>/archive-download/", views.archive_download, name="archive-download"),
    path("documents/<int:pk>/confirm-posting/", views.confirm_posting, name="confirm-posting"),
]
