from rest_framework import generics, status
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated

from annotation.models import Annotation, AnnotationCollection, AnnotationType
from .serializers import (
    AnnotationSerializer,
    AnnotationCollectionSerializer,
    AnnotationTypeSerializer,
)
from oauth2_provider.contrib.rest_framework import OAuth2Authentication
from annotation.permissions import AnnotationsScope
from user.token_auth import PersonalAccessTokenAuthentication


class AnnotationCollectionCreateAPIView(generics.CreateAPIView):
    """
    POST: Create an AnnotationCollection
    """

    authentication_classes = [PersonalAccessTokenAuthentication, OAuth2Authentication]
    scope_resource = "collections"
    permission_classes = [AnnotationsScope, IsAuthenticated]
    serializer_class = AnnotationCollectionSerializer
    queryset = AnnotationCollection.objects.all()


class AnnotationTypeCreateAPIView(generics.CreateAPIView):
    """
    POST: Create an AnnotationType
    """

    authentication_classes = [PersonalAccessTokenAuthentication, OAuth2Authentication]
    scope_resource = "types"
    permission_classes = [AnnotationsScope, IsAuthenticated]
    serializer_class = AnnotationTypeSerializer
    queryset = AnnotationType.objects.all()


class AnnotationCreateAPIView(generics.CreateAPIView):
    """
    POST: Create an Annotation, return back the create Annotation ID

    Collections are shared, so users can add annotations to collections
    created by others. Each annotation records its contributor.
    """

    authentication_classes = [PersonalAccessTokenAuthentication, OAuth2Authentication]
    scope_resource = "annotations"
    permission_classes = [AnnotationsScope, IsAuthenticated]
    serializer_class = AnnotationSerializer
    queryset = Annotation.objects.all()

    def create(self, request, *args, **kwargs):
        collection = kwargs.get("collection_slug")
        if not collection:
            return Response(
                {"collection": ["This field is required."]},
                status=status.HTTP_400_BAD_REQUEST,
            )
        data = request.data.copy()
        data["collection"] = collection

        serializer = self.get_serializer(data=data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        headers = self.get_success_headers(serializer.data)
        return Response(
            serializer.data, status=status.HTTP_201_CREATED, headers=headers
        )
