from django.utils import timezone
from datetime import timedelta

from project.models import PublishedProject, AccessPolicy, ProjectType, CoreProject
from annotation.models import Annotation, AnnotationCollection, AnnotationType, BaseLocation
from user.models import User

from django.test import TestCase
from rest_framework.test import APIRequestFactory, APIClient
from oauth2_provider.models import get_access_token_model, get_application_model
from oauth2_provider.settings import oauth2_settings
from django.urls import reverse

Application = get_application_model()
AccessToken = get_access_token_model()

CLEARTEXT_SECRET = "1234567890abcdefghijklmnopqrstuvwxyz"


class BaseTest(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.factory = APIRequestFactory()
        self.user = User.objects.create_user(
            username="oauth_test_user",
            email="oauth_test@example.com",
            password="123456",
            is_active=True,
        )
        self.resource_type = ProjectType.objects.create(id="32707", name="TestType")
        self.application = Application.objects.create(
            name="Test Application",
            redirect_uris="http://localhost http://example.com http://example.org",
            user=self.user,
            client_type=Application.CLIENT_CONFIDENTIAL,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
            client_secret=CLEARTEXT_SECRET,
        )
        self.oauth2_settings = oauth2_settings
        self.core_project = CoreProject.objects.create()
        self.project = PublishedProject.objects.create(
            slug="test-project",
            version="1.0.0",
            title="Test Project",
            abstract="Test abstract",
            access_policy=AccessPolicy.CREDENTIALED,
            resource_type=self.resource_type,
            core_project=self.core_project,
        )

    def _create_authorization_header(self, token):
        return "Bearer {0}".format(token)

    def _create_annotation_collection(self):
        """
        Helper function to create annotation collection
        """
        data = {
            "slug": "test-collection",
            "name": "Test Annotation Collection",
            "description": "Base test collection",
        }

        response = self.client.post(
            reverse("annotation:annotation-collection-create"),
            data=data,
            format="json",
            HTTP_AUTHORIZATION=self.auth_header,
        )
        return response

    def _create_annotation_type(self):
        """
        Helper function to create annotation type
        """
        data = {
            "name": "Test Annotation Type",
            "description": "Base test type",
            "slug": "test-annotation-type",
            "label_schema": {
                "type": "object",
                "properties": {
                    "label": {"type": "string"},
                    "confidence": {"type": "number", "minimum": 0.0, "maximum": 1.0},
                },
                "required": ["label"],
            },
            "allowed_location_type": "text_span",
        }
        request = self.client.post(
            reverse("annotation:annotation-type-create"),
            data=data,
            format="json",
            HTTP_AUTHORIZATION=self.auth_header,
        )
        return request

    def _create_annotation(self, data):
        """
        Helper function to create annotation
        """
        response = self.client.post(
            reverse("annotation:annotation-create-view", args=[self.collection.slug]),
            data=data,
            format="json",
            HTTP_AUTHORIZATION=self.auth_header,
        )
        return response


class AnnotationAPITests(BaseTest):
    """
    Tests for the Annotation API endpoints, including creation of annotation collections,
    annotation types, and annotations using simulated API requests.
    These tests verify correct API behavior and data validation.
    """

    def test_create_annotation_collection_correct_scope(self):
        self.access_token = AccessToken.objects.create(
            user=self.user,
            scope="annotations:collections:write",
            expires=timezone.now() + timedelta(seconds=300),
            token="secret-access-token-key",
            application=self.application,
        )
        self.auth_header = self._create_authorization_header(self.access_token.token)
        response = self._create_annotation_collection()
        self.assertEqual(response.status_code, 201)
        response = response.json()
        self.assertEqual(response["slug"], "test-collection")
        self.assertEqual(response["name"], "Test Annotation Collection")
        self.assertEqual(response["description"], "Base test collection")
        self.assertEqual(response["created_by"], self.user.id)

    def test_urls_include_the_api_version_and_old_urls_still_work(self):
        self.assertEqual(reverse("annotation:annotation-collection-create"),
                         "/api/v1/annotations/collection/create/")
        self.assertEqual(reverse("annotation:annotation-type-create"), "/api/v1/annotations/type/create/")
        self.assertEqual(reverse("annotation:annotation-create-view", args=["example"]),
                         "/api/v1/annotations/collections/example/")
        self.access_token = AccessToken.objects.create(
            user=self.user,
            scope="annotations:collections:write",
            expires=timezone.now() + timedelta(seconds=300),
            token="secret-access-token-key",
            application=self.application,
        )
        response = self.client.post(
            "/api/annotations/collection/create/",
            data={"slug": "legacy-collection", "name": "Legacy collection"},
            format="json",
            HTTP_AUTHORIZATION=self._create_authorization_header(self.access_token.token),
        )
        self.assertEqual(response.status_code, 201)

    def test_create_annotation_collection_wrong_scope(self):
        self.access_token = AccessToken.objects.create(
            user=self.user,
            scope="annotations:collections:read",
            expires=timezone.now() + timedelta(seconds=300),
            token="secret-access-token-key",
            application=self.application,
        )
        self.auth_header = self._create_authorization_header(self.access_token.token)
        response = self._create_annotation_collection()
        self.assertEqual(response.status_code, 403)
        response = response.json()

    def test_create_annotation_collection_no_scope(self):
        self.access_token = AccessToken.objects.create(
            user=self.user,
            scope="",
            expires=timezone.now() + timedelta(seconds=300),
            token="secret-access-token-key",
            application=self.application,
        )
        self.auth_header = self._create_authorization_header(self.access_token.token)
        response = self._create_annotation_collection()
        self.assertEqual(response.status_code, 403)
        response = response.json()

    def test_create_annotation_type_correct_scope(self):
        self.access_token = AccessToken.objects.create(
            user=self.user,
            scope="annotations:types:write",
            expires=timezone.now() + timedelta(seconds=300),
            token="secret-access-token-key",
            application=self.application,
        )
        self.auth_header = self._create_authorization_header(self.access_token.token)
        response = self._create_annotation_type()
        self.assertEqual(response.status_code, 201)
        response = response.json()
        self.assertEqual(response["slug"], "test-annotation-type")
        self.assertEqual(
            response["label_schema"],
            {
                "type": "object",
                "properties": {
                    "label": {"type": "string"},
                    "confidence": {"type": "number", "minimum": 0.0, "maximum": 1.0},
                },
                "required": ["label"],
            },
        )
        self.assertEqual(response["allowed_location_type"], "text_span")

    def test_create_annotation_text_span_correct_scope(self):
        """
        Test create annotation with text span location
        """
        self.collection = AnnotationCollection.objects.create(
            slug="test-collection-text-span",
            name="Test Collection Text Span",
            description="Test Description",
            created_by=self.user,
        )
        self.annotation_type = AnnotationType.objects.create(
            slug="test-annotation-type-text-span",
            name="Test Annotation Type Text Span",
            description="Test Description",
            label_schema={
                "type": "object",
                "properties": {
                    "label": {"type": "string"},
                    "confidence": {"type": "number", "minimum": 0.0, "maximum": 1.0},
                },
                "required": ["label"],
            },
            allowed_location_type="text_span",
        )
        text_span_annotation_data = {
            "annotation_type": self.annotation_type.slug,
            "project": self.project.slug,
            "file_path": "../test-filepath.txt",
            "labels": {"label": "Test Label", "confidence": 0.5},
            "location": {
                "location_type": "text_span",
                "coord_system": "char_offset",
                "begin": 100,
                "end": 200,
            },
        }

        self.access_token = AccessToken.objects.create(
            user=self.user,
            scope="annotations:annotations:write",
            expires=timezone.now() + timedelta(seconds=300),
            token="secret-access-token-key",
            application=self.application,
        )
        self.auth_header = self._create_authorization_header(self.access_token.token)
        response = self._create_annotation(data=text_span_annotation_data)
        self.assertEqual(response.status_code, 201)
        response = response.json()
        self.assertEqual(response["file_path"], "../test-filepath.txt")
        self.assertEqual(response["labels"], {"label": "Test Label", "confidence": 0.5})
        # Testing text span setting
        self.assertEqual(response["location"]["location_type"], "text_span")
        self.assertEqual(response["location"]["coord_system"], "char_offset")
        self.assertEqual(response["location"]["begin"], 100)
        self.assertEqual(response["location"]["end"], 200)

    def test_create_annotation_image_bbox(self):
        """
        Test create annotation with image bbox location
        """
        self.collection = AnnotationCollection.objects.create(
            slug="test-collection-bbox",
            name="Test Collection BBox",
            description="Test Description",
            created_by=self.user,
        )
        self.annotation_type = AnnotationType.objects.create(
            slug="test-annotation-type-bbox",
            name="Test Annotation Type BBox",
            description="Test Description",
            label_schema={
                "type": "object",
                "properties": {
                    "label": {"type": "string"},
                    "confidence": {"type": "number", "minimum": 0.0, "maximum": 1.0},
                },
                "required": ["label"],
            },
            allowed_location_type="image_bbox",
        )
        image_bbox_annotation_data = {
            "annotation_type": self.annotation_type.slug,
            "project": self.project.slug,
            "file_path": "../test-image.png",
            "labels": {"label": "Test Label", "confidence": 0.8},
            "location": {
                "location_type": "image_bbox",
                "coord_system": "pixels",
                "x": 50,
                "y": 100,
                "width": 200,
                "height": 150,
            },
        }
        self.access_token = AccessToken.objects.create(
            user=self.user,
            scope="annotations:annotations:write",
            expires=timezone.now() + timedelta(seconds=300),
            token="secret-access-token-key",
            application=self.application,
        )
        self.auth_header = self._create_authorization_header(self.access_token.token)
        response = self._create_annotation(data=image_bbox_annotation_data)
        self.assertEqual(response.status_code, 201)
        response = response.json()
        self.assertEqual(response["file_path"], "../test-image.png")
        self.assertEqual(response["labels"], {"label": "Test Label", "confidence": 0.8})
        # Testing image bbox setting
        self.assertEqual(response["location"]["location_type"], "image_bbox")
        self.assertEqual(response["location"]["coord_system"], "pixels")
        self.assertEqual(response["location"]["x"], 50)
        self.assertEqual(response["location"]["y"], 100)
        self.assertEqual(response["location"]["width"], 200)
        self.assertEqual(response["location"]["height"], 150)

    def test_create_annotation_location_type_mismatch(self):
        """
        Test create annotation with timeseries interval location
        """
        self.collection = AnnotationCollection.objects.create(
            slug="test-collection-timeseries-interval",
            name="Test Collection Timeseries Interval",
            description="Test Description",
            created_by=self.user,
        )
        self.annotation_type = AnnotationType.objects.create(
            slug="test-annotation-type-timeseries-interval",
            name="Test Annotation Type Timeseries Interval",
            description="Test Description",
            label_schema={
                "type": "object",
                "properties": {
                    "label": {"type": "string"},
                    "confidence": {"type": "number", "minimum": 0.0, "maximum": 1.0},
                },
                "required": ["label"],
            },
            allowed_location_type="image_bbox",
        )
        timeseries_interval_annotation_data = {
            "annotation_type": self.annotation_type.slug,
            "project": self.project.slug,
            "file_path": "../test-ecg-record.wfdb",
            "labels": {"label": "Normal Sinus Rhythm", "confidence": 0.95},
            "location": {
                "location_type": "timeseries_interval",
                "coord_system": "samples",
                "channel": "II",
                "start": 1000,
                "end": 5000,
            },
        }
        self.access_token = AccessToken.objects.create(
            user=self.user,
            scope="annotations:annotations:write",
            expires=timezone.now() + timedelta(seconds=300),
            token="secret-access-token-key",
            application=self.application,
        )
        self.auth_header = self._create_authorization_header(self.access_token.token)
        response = self._create_annotation(data=timeseries_interval_annotation_data)
        self.assertEqual(response.status_code, 400)


class AnnotationValidationTests(BaseTest):
    """
    Tests for the validation of label schemas, labels and locations.
    """

    LABEL_SCHEMA = {
        "type": "object",
        "properties": {"label": {"type": "string"}},
        "required": ["label"],
    }

    def setUp(self):
        super().setUp()
        self.other_user = User.objects.create_user(
            username="collection_owner",
            email="collection_owner@example.com",
            password="123456",
            is_active=True,
        )
        self.collection = AnnotationCollection.objects.create(
            slug="shared-collection", name="Shared", created_by=self.other_user
        )
        token = AccessToken.objects.create(
            user=self.user,
            scope="annotations:types:write annotations:annotations:write",
            expires=timezone.now() + timedelta(seconds=300),
            token="secret-access-token-key",
            application=self.application,
        )
        self.auth_header = self._create_authorization_header(token.token)

    def create_type(self, label_schema):
        return self.client.post(
            reverse("annotation:annotation-type-create"),
            data={"slug": "new-type", "name": "New type", "label_schema": label_schema},
            format="json",
            HTTP_AUTHORIZATION=self.auth_header,
        )

    def annotate(self, label_schema=None, location=None, **kwargs):
        annotation_type = AnnotationType.objects.create(
            slug=f"type-{AnnotationType.objects.count()}",
            name="Type",
            label_schema=self.LABEL_SCHEMA if label_schema is None else label_schema,
            allowed_location_type="timeseries_interval",
        )
        if location is None:
            location = {"location_type": "timeseries_interval", "start": 1, "end": 2}
        return self._create_annotation({
            "annotation_type": annotation_type.slug,
            "project": self.project.slug,
            "file_path": "record.dat",
            "labels": {"label": "N"},
            "location": location,
            **kwargs,
        })

    def test_self_contained_label_schemas_are_accepted(self):
        schemas = {
            "definition": {
                "$ref": "#/$defs/labels", "$defs": {"labels": self.LABEL_SCHEMA},
            },
            "embedded": {
                "$ref": "labels", "$id": "https://example.com/root",
                "$defs": {"labels": {"$id": "labels", **self.LABEL_SCHEMA}},
            },
            "draft 7": {
                "$schema": "http://json-schema.org/draft-07/schema#",
                "$ref": "#/definitions/labels",
                "definitions": {"labels": self.LABEL_SCHEMA},
            },
            "meta-schema": {"$ref": "https://json-schema.org/draft/2020-12/schema"},
            "reference as data": {"properties": {"x": {"const": {"$ref": "other.json"}}}},
            "regex as data": {
                "properties": {"x": {"const": {"pattern": "^(a+)+$"}}},
            },
            "any labels": True,
        }
        for name, schema in schemas.items():
            with self.subTest(name):
                response = self.create_type(schema)
                self.assertEqual(response.status_code, 201, response.content)
                AnnotationType.objects.all().delete()
                response = self.annotate(schema)
                self.assertEqual(response.status_code, 201, response.content)
                Annotation.objects.all().delete()
                AnnotationType.objects.all().delete()

    def test_unusable_label_schemas_are_rejected(self):
        """Both for new types and for types that are already stored."""
        schemas = {
            "invalid type": {"type": "nonsense"},
            "invalid pattern": {"properties": {"label": {"pattern": "["}}},
            "not a schema": ["label"],
            "number": 1,
            "invalid $schema": {"$schema": ["draft"]},
            "external reference": {"$ref": "https://example.com/labels.json"},
            "nested external reference": {
                "properties": {"label": {"$ref": "https://example.com/label.json"}},
            },
            "missing definition": {"$ref": "#/$defs/missing"},
        }
        for name, schema in schemas.items():
            with self.subTest(name):
                response = self.create_type(schema)
                self.assertEqual(response.status_code, 400, response.content)
                self.assertIn("label_schema", response.json())
                response = self.annotate(schema)
                self.assertEqual(response.status_code, 400, response.content)
        self.assertFalse(Annotation.objects.exists())

    def test_recursive_label_schema_is_rejected_when_used(self):
        self.assertEqual(self.annotate({"$ref": "#"}).status_code, 400)

    def test_regex_constraints_are_rejected_for_new_and_stored_types(self):
        """Do not execute regexes supplied in an annotation label schema."""
        regex = "^(a+)+$"
        schemas = {
            "root pattern": {"pattern": regex},
            "nested pattern": {"properties": {"label": {"pattern": regex}}},
            "property names": {"patternProperties": {regex: {"type": "string"}}},
            "definition": {"$defs": {"danger": {"pattern": regex}}},
            "conditional": {"if": {"properties": {"label": {"pattern": regex}}}},
            "regex format": {"properties": {"label": {"format": "regex"}}},
            "draft 7": {
                "$schema": "http://json-schema.org/draft-07/schema#",
                "definitions": {"danger": {"pattern": regex}},
            },
        }
        for name, schema in schemas.items():
            with self.subTest(name):
                response = self.create_type(schema)
                self.assertEqual(response.status_code, 400, response.content)
                self.assertIn("label_schema", response.json())
                response = self.annotate(schema, labels={"label": "a" * 25 + "!"})
                self.assertEqual(response.status_code, 400, response.content)
        self.assertFalse(Annotation.objects.exists())

    def test_labels_must_match_the_schema(self):
        response = self.annotate(labels={"label": 1})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json(), {"non_field_errors": ["1 is not of type 'string'"]}
        )

    def test_invalid_locations_are_rejected(self):
        valid = {"location_type": "timeseries_interval", "start": 1, "end": 2}
        locations = {
            "missing field": {"location_type": "timeseries_interval", "start": 1},
            "wrong value": {**valid, "end": "later"},
            "wrong type": {"location_type": "text_span", "begin": 1, "end": 2},
            "unhashable type": {**valid, "location_type": []},
            "not an object": [1, 2],
        }
        for name, location in locations.items():
            with self.subTest(name):
                response = self.annotate(location=location)
                self.assertEqual(response.status_code, 400, response.content)
        self.assertFalse(BaseLocation.objects.exists())

    def test_read_only_location_fields_are_set_by_the_server(self):
        location_id = "11111111-1111-4111-8111-111111111111"
        response = self.annotate(location={
            "location_type": "timeseries_interval", "start": 1, "end": 2,
            "id": location_id,
            "created_by": self.other_user.id,
            "created_by_id": self.other_user.id,
        })
        self.assertEqual(response.status_code, 201, response.content)
        location = Annotation.objects.get().location
        self.assertNotEqual(str(location.id), location_id)
        self.assertEqual(location.created_by, self.user)
        self.assertEqual(response.json()["location"]["created_by"], self.user.id)

    def test_default_coord_system(self):
        response = self.annotate()
        self.assertEqual(response.json()["location"]["coord_system"], "samples")

    def test_users_can_contribute_to_shared_collections(self):
        self.assertEqual(self.annotate().status_code, 201)
        annotation = Annotation.objects.get()
        self.assertEqual(annotation.collection.created_by, self.other_user)
        self.assertEqual(annotation.created_by, self.user)
