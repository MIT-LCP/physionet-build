from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.conf import settings
from project.modelcomponents.generic import BaseInvitation
from project.validators import MAX_PROJECT_SLUG_LENGTH

class StorageRequest(BaseInvitation):
    """
    A request for storage capacity for a project
    """
    # Requested storage size in GB. Max = 10Tb
    request_allowance = models.SmallIntegerField(
        validators=[MaxValueValidator(10240), MinValueValidator(1)])
    responder = models.ForeignKey('user.User', null=True,
        on_delete=models.SET_NULL)
    response_message = models.CharField(max_length=10000, default='', blank=True)

    class Meta:
        default_permissions = ('change',)

    def __str__(self):
        return '{0}GB for project: {1}'.format(self.request_allowance,
                                               self.project.__str__())


class GCP(models.Model):
    """
    Store all of the Google Cloud information with a relation to a project.
    """
    project = models.OneToOneField('project.PublishedProject', related_name='gcp',
        on_delete=models.CASCADE)
    bucket_name = models.CharField(max_length=150, null=True)
    access_group = models.CharField(max_length=170, null=True)
    is_private = models.BooleanField(default=False)
    sent_zip = models.BooleanField(default=False)
    sent_files = models.BooleanField(default=False)
    managed_by = models.ForeignKey('user.User', related_name='gcp_manager',
        on_delete=models.CASCADE)
    creation_datetime = models.DateTimeField(auto_now_add=True)
    finished_datetime = models.DateTimeField(null=True)

    class Meta:
        default_permissions = ()

    def __str__(self):
        return self.bucket_name

    def cloud_uri(self):
        return f'gs://{self.bucket_name}/'


class AWS(models.Model):
    """
    Store all of the AWS information with a relation to a project.
    """
    project = models.OneToOneField(
        "project.PublishedProject", related_name="aws", on_delete=models.CASCADE
    )
    bucket_name = models.CharField(max_length=150, null=True)
    is_private = models.BooleanField(default=False)
    sent_zip = models.BooleanField(default=False)
    sent_files = models.BooleanField(default=False)
    creation_datetime = models.DateTimeField(auto_now_add=True)
    finished_datetime = models.DateTimeField(null=True)
    access_disabled = models.BooleanField(default=False, null=True)

    class Meta:
        default_permissions = ()

    def cloud_uri(self):
        return self.public_s3_uri()

    def public_s3_uri(self):
        """
        Construct the S3 URI for public projects.
        """
        return f's3://{self.bucket_name}/{self.project.slug}/{self.project.version}/'

    def user_in_access_point_policy(self, user):
        """
        Check if a user has access to this AWS project through any access point.

        Args:
            user (User): The user to check

        Returns:
            bool: True if user has access, False otherwise
        """
        if not user.is_authenticated:
            return False
        return AWSAccessPointUser.objects.filter(
            user=user,
            aws=self
        ).exists()

    def __str__(self):
        return f"AWS instance for project: {self.project.slug}"


class AWSStaging(models.Model):
    """
    A copy of an active project's files in S3, made before publication.

    The files are uploaded to the location the published project will
    use (bucket_name, then slug/version/), while nobody outside the
    team can read them: access points for private buckets are only
    created at publication, and the open bucket's policy denies reads
    of every location that has an AWSStaging row (see
    project.cloud.s3.create_open_bucket_policy). The row is deleted
    when the project is published, or once the files have been deleted
    (status REMOVING), so that a location is never opened while
    unpublished files are in it.

    project is cleared rather than the row deleted if the active
    project is deleted, so that the files stay closed.
    """
    class Status(models.IntegerChoices):
        UPLOADING = 0, 'Uploading'
        READY = 1, 'Ready'
        FAILED = 2, 'Failed'
        REMOVING = 3, 'Removing'

    project = models.ForeignKey(
        'project.ActiveProject', related_name='aws_stagings', null=True,
        on_delete=models.SET_NULL)
    bucket_name = models.CharField(max_length=150)
    slug = models.CharField(max_length=MAX_PROJECT_SLUG_LENGTH)
    version = models.CharField(max_length=15)
    is_private = models.BooleanField()
    status = models.PositiveSmallIntegerField(choices=Status.choices, default=Status.UPLOADING)
    # SHA-256 digest of the project's SHA256SUMS.txt when the upload
    # started, to tell whether the files have changed since
    checksums_digest = models.CharField(max_length=64, blank=True, default='')
    error = models.TextField(blank=True, default='')
    creation_datetime = models.DateTimeField(auto_now_add=True)
    finished_datetime = models.DateTimeField(null=True, blank=True)

    class Meta:
        default_permissions = ()
        constraints = [
            # A project has at most one copy that is not being removed
            models.UniqueConstraint(
                fields=['project'],
                condition=~models.Q(status=3),
                name='unique_current_aws_staging',
            ),
        ]

    def prefix(self):
        return f'{self.slug}/{self.version}/'

    def s3_uri(self):
        return f's3://{self.bucket_name}/{self.prefix()}'

    def __str__(self):
        return self.s3_uri()


class AWSAccessPoint(models.Model):
    aws = models.ForeignKey(AWS, related_name='access_points', on_delete=models.CASCADE)
    # See https://docs.aws.amazon.com/AmazonS3/latest/userguide/
    # access-points-restrictions-limitations-naming-rules.html
    name = models.CharField(max_length=50, unique=True)
    users = models.ManyToManyField(
        'user.User',
        through='AWSAccessPointUser',
        related_name='linked_access_points'
    )

    def private_s3_uri(self):
        """
        Construct the S3 URI for private projects using an access point.
        """
        return (
            f's3://arn:aws:s3:us-east-1:{settings.AWS_ACCOUNT_ID}:accesspoint/'
            f'{self.name}/{self.aws.project.slug}/{self.aws.project.version}/'
        )


class AWSAccessPointUser(models.Model):
    access_point = models.ForeignKey(
        AWSAccessPoint,
        related_name='linked_users',
        on_delete=models.CASCADE
    )
    user = models.ForeignKey(
        'user.User',
        related_name='aws_access_point_users',
        on_delete=models.CASCADE
    )
    aws = models.ForeignKey(
        AWS,
        related_name='access_point_users',
        on_delete=models.CASCADE
    )

    class Meta:
        unique_together = [('user', 'aws')]

    def __str__(self):
        return f"User: {self.user}, Access Point: {self.access_point}"
