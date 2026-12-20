"""
Copy a project's files to AWS before it is published.

When S3 is configured, a project can only be published once its files
are in S3. Submitting the publish form starts the upload (see
start_aws_staging), into the location the published project will use,
with access closed:

- Private buckets are only readable through access points, and those
  are created at publication.
- The open bucket's policy denies reads of every location that has an
  AWSStaging row (see project.cloud.s3.create_open_bucket_policy).

Publication waits until the copy is ready and matches the project's
current files (aws_staging_ready). Publishing then opens access
(release_aws_staging), instead of starting a long upload.

Projects whose files go nowhere near S3 today (embargoed projects,
projects with downloads turned off, or sites without S3) are not
affected (aws_staging_required).
"""
import hashlib
import logging
import os

from django.db import transaction
from django.utils import timezone

from project.cloud.s3 import (
    create_s3_client,
    delete_s3_prefix,
    get_bucket_name,
    has_s3_credentials,
    initialize_access_points,
    is_private_bucket_project,
    missing_s3_files,
    open_bucket_denies_prefix,
    prepare_project_bucket,
    send_files_to_s3,
    write_open_bucket_policy,
)
from project.models import AWS, AWSStaging, PublishedProject

LOGGER = logging.getLogger(__name__)


class StagingError(Exception):
    """
    The project's files could not be copied to S3.
    """


def aws_staging_required(project):
    """
    Whether an active project's files must be copied to S3 before it is
    published.
    """
    return bool(
        has_s3_credentials()
        and get_bucket_name(project)
        and project.allow_file_downloads
        and not project.embargo_files_days
    )


def checksums_digest(project):
    """
    Return the SHA-256 digest of the project's SHA256SUMS.txt, which
    changes if any of the files change. Empty if there is no checksum
    file.
    """
    path = os.path.join(project.file_root(), 'SHA256SUMS.txt')
    try:
        with open(path, 'rb') as f:
            return hashlib.sha256(f.read()).hexdigest()
    except FileNotFoundError:
        return ''


def current_aws_staging(project):
    """
    Return the project's copy in S3 that is not being removed, if any.
    """
    return project.aws_stagings.exclude(status=AWSStaging.Status.REMOVING).first()


def staging_location(project, slug):
    """
    Return the bucket, slug and version the project will be published
    to.
    """
    return get_bucket_name(project), slug or project.slug, project.version


def staging_is_current(staging, project, slug):
    """
    Whether a copy is in the location the project will be published to,
    and was made from the project's current files.
    """
    return (
        staging is not None
        and (staging.bucket_name, staging.slug, staging.version) == staging_location(project, slug)
        and staging.is_private == is_private_bucket_project(project)
        and project.checksums_valid()
        and staging.checksums_digest == checksums_digest(project)
    )


def aws_staging_ready(project, slug):
    """
    Return the project's copy in S3 if it is complete and current, so
    that the project can be published; otherwise None.
    """
    staging = current_aws_staging(project)
    if staging_is_current(staging, project, slug) and staging.status == AWSStaging.Status.READY:
        return staging
    return None


def start_aws_staging(project, slug):
    """
    Copy the project's files to S3 in the background, unless an
    up-to-date copy exists or is being made.

    A copy in another location (for example, if the slug has changed)
    is removed. Returns the project's current AWSStaging.
    """
    # Imported here to avoid circular imports
    from project import tasks

    bucket_name, slug, version = staging_location(project, slug)
    with transaction.atomic():
        staging = current_aws_staging(project)
        if staging_is_current(staging, project, slug) and staging.status != AWSStaging.Status.FAILED:
            return staging

        if staging is not None and (staging.bucket_name, staging.slug, staging.version) != (
                bucket_name, slug, version):
            _mark_for_removal(staging)
            staging = None

        if staging is None:
            # Reuse a copy in the same location that is waiting to be
            # removed, rather than deleting files that are about to be
            # uploaded again
            staging = AWSStaging.objects.filter(
                bucket_name=bucket_name, slug=slug, version=version,
                status=AWSStaging.Status.REMOVING,
            ).first() or AWSStaging(bucket_name=bucket_name, slug=slug, version=version)

        staging.project = project
        staging.is_private = is_private_bucket_project(project)
        staging.status = AWSStaging.Status.UPLOADING
        staging.checksums_digest = checksums_digest(project)
        staging.error = ''
        staging.finished_datetime = None
        staging.save()

        # (The task is queued in the same transaction, so it cannot run
        # before the row is saved)
        tasks.stage_project_files_in_s3(
            staging.id, verbose_name='Copy files to AWS before publication: {}'.format(project))
    return staging


def remove_aws_staging(project):
    """
    Remove the project's copy in S3, if it has one, because it is no
    longer going to be published from it.
    """
    staging = current_aws_staging(project)
    if staging is not None:
        _mark_for_removal(staging)


def _mark_for_removal(staging):
    # Imported here to avoid circular imports
    from project import tasks

    staging.status = AWSStaging.Status.REMOVING
    staging.save(update_fields=['status'])
    tasks.remove_staged_files_from_s3(
        staging.id, verbose_name='Remove files copied to AWS: {}'.format(staging))


def stage_files(staging_id):
    """
    Copy the files of an active project to S3, with access closed.

    Called by the background task stage_project_files_in_s3. Marks the
    copy READY or FAILED, and publishes the project if its publication
    time has passed.
    """
    # Imported here to avoid circular imports
    import notification.utility as notification
    from project import tasks

    staging = AWSStaging.objects.filter(id=staging_id).first()
    if staging is None or staging.status != AWSStaging.Status.UPLOADING or staging.project is None:
        return
    project = staging.project
    digest = staging.checksums_digest

    try:
        s3 = create_s3_client()
        prepare_project_bucket(s3, staging.bucket_name, project)
        if not staging.is_private:
            # Close the location before anything is uploaded to it
            write_open_bucket_policy(staging.bucket_name)
            if not open_bucket_denies_prefix(staging.bucket_name, staging.prefix()):
                raise StagingError('The bucket policy does not deny access to {}'.format(staging))

        folder_path = project.file_root()
        send_files_to_s3(folder_path, staging.prefix(), staging.bucket_name, project, include_zip=False)
        missing = missing_s3_files(folder_path, staging.prefix(), staging.bucket_name)
        if missing:
            # Files may have been deleted by an earlier removal of the
            # same location; send them again
            send_files_to_s3(folder_path, staging.prefix(), staging.bucket_name, project, include_zip=False)
            missing = missing_s3_files(folder_path, staging.prefix(), staging.bucket_name)
        if missing:
            raise StagingError('{} file(s) are missing from S3, such as {}'.format(len(missing), missing[0]))

        if not staging.is_private and not open_bucket_denies_prefix(staging.bucket_name, staging.prefix()):
            # Another change to the bucket policy left these files
            # open. Close them again, and report it.
            write_open_bucket_policy(staging.bucket_name)
            LOGGER.error('Files copied to AWS before publication were not closed: %s', staging)
    except Exception as e:
        LOGGER.exception('Copying files to AWS before publication failed: %s', staging)
        updated = AWSStaging.objects.filter(
            id=staging.id, status=AWSStaging.Status.UPLOADING, checksums_digest=digest,
        ).update(status=AWSStaging.Status.FAILED, error=repr(e), finished_datetime=timezone.now())
        if updated:
            project.refresh_from_db()
            scheduled_datetime = project.scheduled_publish_datetime
            if scheduled_datetime:
                project.cancel_scheduled_publication(remove_staging=False)
                notification.scheduled_publish_failed_notify(
                    project, scheduled_datetime,
                    'The files could not be copied to AWS: {!r}'.format(e))
        return

    updated = AWSStaging.objects.filter(
        id=staging.id, status=AWSStaging.Status.UPLOADING, checksums_digest=digest,
    ).update(status=AWSStaging.Status.READY, finished_datetime=timezone.now())
    if not updated:
        # The copy was restarted or abandoned while this ran
        return

    project.refresh_from_db()
    if project.scheduled_publish_datetime and project.scheduled_publish_datetime <= timezone.now():
        tasks.publish_scheduled_project(
            project.id, verbose_name='Scheduled publication: {}'.format(project))


def remove_staged_files(staging_id):
    """
    Delete files that were copied to S3 ahead of a publication that is
    not going to happen, then reopen the location.

    Called by the background task remove_staged_files_from_s3.
    """
    staging = AWSStaging.objects.filter(id=staging_id).first()
    if staging is None or staging.status != AWSStaging.Status.REMOVING:
        return

    in_use = PublishedProject.objects.filter(slug=staging.slug, version=staging.version).exists() or (
        AWSStaging.objects.filter(
            bucket_name=staging.bucket_name, slug=staging.slug, version=staging.version,
        ).exclude(id=staging.id).exclude(status=AWSStaging.Status.REMOVING).exists())
    if not in_use:
        delete_s3_prefix(staging.bucket_name, staging.prefix())

    deleted, _ = AWSStaging.objects.filter(id=staging.id, status=AWSStaging.Status.REMOVING).delete()
    if deleted and not staging.is_private:
        write_open_bucket_policy(staging.bucket_name)


def release_aws_staging(published_project, staging):
    """
    Open access to the copy of a project's files in S3, once the project
    has been published.

    If this fails, the files stay closed, and uploading the project to
    AWS from its management page opens them.
    """
    # Imported here to avoid circular imports
    from project import tasks

    aws, _ = AWS.objects.get_or_create(
        project=published_project,
        defaults={'bucket_name': staging.bucket_name, 'is_private': staging.is_private},
    )
    AWSStaging.objects.filter(id=staging.id).delete()

    if staging.is_private:
        initialize_access_points(published_project)
    else:
        write_open_bucket_policy(staging.bucket_name)

    aws.sent_files = True
    aws.finished_datetime = timezone.now()
    aws.save(update_fields=['sent_files', 'finished_datetime'])

    # The zip file is made after publication. If it is already made,
    # send it now; otherwise it is sent once it is made.
    published_project.refresh_from_db()
    if published_project.compressed_storage_size:
        tasks.send_zip_to_s3(
            published_project.id, verbose_name='Send zip file to AWS: {}'.format(published_project))


def send_zip(published_project_id):
    """
    Upload a published project's zip file to S3, if the project's files
    are there.

    Called by the background task send_zip_to_s3.
    """
    project = PublishedProject.objects.filter(id=published_project_id).first()
    if project is None or not project.compressed_storage_size:
        return
    aws = AWS.objects.filter(project=project, sent_files=True).first()
    if aws is None or aws.access_disabled or project.embargo_active():
        return
    send_files_to_s3(None, None, aws.bucket_name, project)
    AWS.objects.filter(id=aws.id).update(sent_zip=True)
