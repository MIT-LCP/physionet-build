from django.urls import path
from annotation.views import (
    AnnotationCollectionCreateAPIView,
    AnnotationTypeCreateAPIView,
    AnnotationCreateAPIView,
)

app_name = "annotation"

urlpatterns = [
    path(
        "v1/annotations/collection/create/",
        AnnotationCollectionCreateAPIView.as_view(),
        name="annotation-collection-create",
    ),
    path(
        "v1/annotations/type/create/",
        AnnotationTypeCreateAPIView.as_view(),
        name="annotation-type-create",
    ),
    path(
        "v1/annotations/collections/<slug:collection_slug>/",
        AnnotationCreateAPIView.as_view(),
        name="annotation-create-view",
    ),
    # Legacy endpoints without a version (synonyms)
    path(
        "annotations/collection/create/",
        AnnotationCollectionCreateAPIView.as_view(),
        name="legacy-annotation-collection-create",
    ),
    path(
        "annotations/type/create/",
        AnnotationTypeCreateAPIView.as_view(),
        name="legacy-annotation-type-create",
    ),
    path(
        "annotations/collections/<slug:collection_slug>/",
        AnnotationCreateAPIView.as_view(),
        name="legacy-annotation-create-view",
    ),
]
