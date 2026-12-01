from django.db import transaction
from rest_framework import serializers
from annotation.models import (
    Annotation,
    AnnotationCollection,
    AnnotationType,
    BaseLocation,
    TimeseriesIntervalLocation,
    ImageBBoxLocation,
    TextSpanLocation,
    AllowedLocationType,
)
from annotation.schemas import (
    InvalidLabels,
    InvalidLabelSchema,
    check_label_schema,
    check_labels,
)
from project.models import PublishedProject


class AnnotationCollectionSerializer(serializers.ModelSerializer):
    class Meta:
        model = AnnotationCollection
        fields = [
            "id",
            "slug",
            "name",
            "description",
            "created_by",
            "created_datetime",
            "updated_datetime",
        ]
        read_only_fields = ["created_by", "created_datetime", "updated_datetime"]

    def create(self, validated_data):
        request = self.context.get("request")
        if request and request.user and request.user.is_authenticated:
            validated_data["created_by"] = request.user
        return super().create(validated_data)


class AnnotationTypeSerializer(serializers.ModelSerializer):
    class Meta:
        model = AnnotationType
        fields = [
            "id",
            "slug",
            "name",
            "description",
            "label_schema",
            "allowed_location_type",
            "version",
            "created_datetime",
        ]
        read_only_fields = ["created_datetime"]

    def validate_label_schema(self, value):
        try:
            check_label_schema(value)
        except InvalidLabelSchema as e:
            raise serializers.ValidationError(str(e)) from e
        return value


class BaseLocationSerializer(serializers.ModelSerializer):
    class Meta:
        model = BaseLocation
        fields = "__all__"
        read_only_fields = ["created_by", "created_datetime"]


class TimeseriesIntervalLocationSerializer(serializers.ModelSerializer):
    class Meta:
        model = TimeseriesIntervalLocation
        fields = "__all__"
        read_only_fields = ["created_by", "created_datetime"]


class ImageBBoxLocationSerializer(serializers.ModelSerializer):
    class Meta:
        model = ImageBBoxLocation
        fields = "__all__"
        read_only_fields = ["created_by", "created_datetime"]


class TextSpanLocationSerializer(serializers.ModelSerializer):
    class Meta:
        model = TextSpanLocation
        fields = "__all__"
        read_only_fields = ["created_by", "created_datetime"]


LOCATION_SERIALIZERS = {
    AllowedLocationType.TIMESERIES_INTERVAL.value: TimeseriesIntervalLocationSerializer,
    AllowedLocationType.IMAGE_BBOX.value: ImageBBoxLocationSerializer,
    AllowedLocationType.TEXT_SPAN.value: TextSpanLocationSerializer,
}


class AnnotationSerializer(serializers.ModelSerializer):
    annotation_type = serializers.SlugRelatedField(
        queryset=AnnotationType.objects.all(), slug_field="slug"
    )
    collection = serializers.SlugRelatedField(
        queryset=AnnotationCollection.objects.all(), slug_field="slug"
    )
    project = serializers.SlugRelatedField(
        queryset=PublishedProject.objects.all(), slug_field="slug"
    )
    location = serializers.JSONField(write_only=True)

    class Meta:
        model = Annotation
        fields = [
            "id",
            "collection",
            "annotation_type",
            "project",
            "file_path",
            "labels",
            "location",
            "created_by",
            "created_datetime",
            "updated_datetime",
        ]
        read_only_fields = ["created_by", "created_datetime", "updated_datetime"]

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if instance.location:
            if instance.location.location_type == "text_span":  # TextSpanLocation
                data["location"] = TextSpanLocationSerializer(instance.location).data
            elif instance.location.location_type == "timeseries_interval":
                data["location"] = TimeseriesIntervalLocationSerializer(
                    instance.location
                ).data
            elif instance.location.location_type == "image_bbox":  # ImageBBoxLocation
                data["location"] = ImageBBoxLocationSerializer(instance.location).data
            else:
                raise serializers.ValidationError(
                    f"Unknown location_type: {instance.location.location_type}"
                )
        return data

    def create(self, validated_data):
        user = self.context["request"].user
        location_data = validated_data.pop("location")
        location_model = LOCATION_SERIALIZERS[location_data["location_type"]].Meta.model
        with transaction.atomic():
            location = location_model.objects.create(**location_data, created_by=user)
            return super().create(
                {**validated_data, "location": location, "created_by": user}
            )

    def validate_location(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError("The location must be a JSON object.")
        return value

    def validate(self, data):
        annotation_type = data["annotation_type"]
        try:
            check_labels(data.get("labels"), annotation_type.label_schema)
        except (InvalidLabels, InvalidLabelSchema) as e:
            raise serializers.ValidationError(str(e)) from e

        location_type = data["location"].get("location_type")
        if location_type != annotation_type.allowed_location_type:
            raise serializers.ValidationError(
                f"Location type must be '{annotation_type.allowed_location_type}' "
                f"for annotation type '{annotation_type.slug}' but got '{location_type}'"
            )
        location = LOCATION_SERIALIZERS[location_type](data=data["location"])
        if not location.is_valid():
            raise serializers.ValidationError({"location": location.errors})
        data["location"] = location.validated_data
        return data
