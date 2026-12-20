import datetime
import logging

import requests
from background_task import background
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from console.tasks import associated_task
import project.models as models
from project import openalex

LOGGER = logging.getLogger(__name__)


@associated_task('project.ActiveProject', 'project_id')
@background()
def prepare_active_project_files(project_id):
    """
    Prepare files in an active project for publication.

    This task is meant to be invoked after completing copyediting and
    before the project is published (i.e., it is expected to run while
    the project is in the NEEDS_APPROVAL and/or NEEDS_PUBLICATION
    states.)

    This function should be the final step performed on the project
    files before publication.  It includes:

    - making every file read-only

    - generating a checksum file (SHA256SUMS.txt)

    - calculating the total size of the files (main_storage_size)
    """
    project = models.ActiveProject.objects.get(id=project_id)
    modified_datetime = project.modified_datetime

    # Do nothing if checksums are already up-to-date.
    if project.checksums_valid_datetime == modified_datetime:
        return

    # Fix file permissions: make all files read-only, clear
    # set-uid/set-gid/sticky modes, make scripts executable
    # (r-xr-xr-x), and make non-scripts non-executable (r--r--r--).
    project.files.chmod_tree_files_readonly(project.file_root())

    # Generate the checksum file.
    project.make_checksum_file()

    # Calculate the main_storage_size (including the checksum file.)
    main_storage_size = project.files.published_project_storage_used(project)

    # Only save the main_storage_size and checksums_valid_datetime if
    # the project has not been modified since we started.
    project.refresh_from_db()
    if project.modified_datetime == modified_datetime:
        project.main_storage_size = main_storage_size
        project.checksums_valid_datetime = modified_datetime
        project.save(update_fields=[
            'main_storage_size',
            'checksums_valid_datetime',
        ])


@associated_task('project.PublishedProject', 'project_id')
@background()
def finalize_published_project_files(project_id):
    """
    Make the directories of a published project read-only.
    """
    project = models.PublishedProject.objects.get(id=project_id)
    project.files.chmod_tree_subdirs_readonly(project.file_root())


@associated_task('project.PublishedProject', 'project_id')
@background()
def create_published_project_zip(project_id):
    """
    Generate a ZIP archive of a published project.
    """
    project = models.PublishedProject.objects.get(id=project_id)
    project.make_zip()

    # If the files were copied to AWS before publication, send the zip
    # file too
    if models.AWS.objects.filter(project=project, sent_files=True).exists():
        send_zip_to_s3(project.id, verbose_name='Send zip file to AWS: {}'.format(project))


@background()
def stage_project_files_in_s3(staging_id):
    """
    Copy an active project's files to S3 before publication, with
    access closed. See project.cloud.staging.
    """
    from project.cloud.staging import stage_files
    stage_files(staging_id)


@background()
def remove_staged_files_from_s3(staging_id):
    """
    Delete files that were copied to S3 for a publication that is not
    going to happen. See project.cloud.staging.
    """
    from project.cloud.staging import remove_staged_files
    remove_staged_files(staging_id)


@associated_task('project.PublishedProject', 'project_id', read_only=True)
@background()
def send_zip_to_s3(project_id):
    """
    Upload a published project's zip file to S3.
    """
    from project.cloud.staging import send_zip
    send_zip(project_id)


@background()
def refresh_scholar_data(doi):
    """
    Fetch dataset statistics for a DOI from the ScholarData API and
    store them.

    On failure the previously stored data is kept, and the error is
    logged rather than raised so that the task is not retried; the next
    refresh is queued after ScholarData.REFRESH_INTERVAL.

    Does nothing if ENABLE_SCHOLAR_DATA_API has been turned off since
    the task was queued.
    """
    if not settings.ENABLE_SCHOLAR_DATA_API:
        return

    url = f'{settings.SCHOLAR_DATA_API_URL}/datasets/by-doi'
    try:
        response = requests.get(url, params={'doi': doi}, timeout=10)
        response.raise_for_status()
        data = response.json()
    except Exception as e:
        LOGGER.warning('Unable to fetch ScholarData for %s: %r', doi, e)
        return

    models.ScholarData.objects.filter(doi=doi).update(data=data)


def citing_work_dois(core_project):
    """
    Return the DOIs to look up when finding works that cite a project,
    as a pair (dataset_dois, publication_dois).

    The dataset DOIs are the project's own DOIs (one per version, plus
    the DOI for the latest version). The publication DOIs are taken from
    the URLs of the primary publications of every version.
    """
    versions = core_project.publishedprojects.all()
    dataset_dois = {
        doi.lower() for doi in [core_project.doi, *versions.values_list('doi', flat=True)] if doi
    }
    publication_dois = set()
    for url in models.PublishedPublication.objects.filter(
            project__core_project=core_project).values_list('url', flat=True):
        doi = openalex.extract_doi(url)
        if doi:
            publication_dois.add(doi)
    return dataset_dois, publication_dois - dataset_dois


@background()
def refresh_citing_works(core_project_id):
    """
    Fetch the works citing a project from OpenAlex and store them,
    replacing the previously stored list.

    On failure the previously stored list is kept, and the error is
    logged rather than raised so that the task is not retried; the next
    refresh is queued after CitingWorksRefresh.REFRESH_INTERVAL.

    Does nothing if ENABLE_OPENALEX_API has been turned off since the
    task was queued.
    """
    if not settings.ENABLE_OPENALEX_API:
        return

    core_project = models.CoreProject.objects.filter(id=core_project_id).first()
    if core_project is None:
        return

    dataset_dois, publication_dois = citing_work_dois(core_project)
    try:
        works = openalex.fetch_citing_works(dataset_dois, publication_dois)
    except Exception as e:
        # Request errors include the URL, which contains the API key
        error = repr(e)
        if settings.OPENALEX_API_KEY:
            error = error.replace(settings.OPENALEX_API_KEY, '[api_key]')
        LOGGER.warning('Unable to fetch citing works for core project %s: %s', core_project_id, error)
        return

    with transaction.atomic():
        models.CitingWork.objects.filter(core_project=core_project).delete()
        models.CitingWork.objects.bulk_create(
            [models.CitingWork(core_project=core_project, **fields) for fields in works.values()],
            batch_size=1000,
        )
        models.CitingWorksRefresh.objects.filter(core_project=core_project).update(
            fetch_datetime=timezone.now())


# How long to wait before trying a scheduled publication again, if it
# falls during system maintenance
SCHEDULED_PUBLISH_MAINTENANCE_DELAY = datetime.timedelta(minutes=15)

# How long to wait before checking again whether a project's files have
# been copied to AWS, if the scheduled publication time arrives first.
# (Publication also starts as soon as the copy is complete.)
SCHEDULED_PUBLISH_STAGING_DELAY = datetime.timedelta(minutes=30)


@background()
def publish_scheduled_project(project_id):
    """
    Publish an active project whose publication has been scheduled.

    This does nothing if the project no longer exists, if its
    publication has been cancelled, or if it has been rescheduled for a
    later time (a separate task is created for the new time.)

    During system maintenance, the publication is deferred and tried
    again after SCHEDULED_PUBLISH_MAINTENANCE_DELAY.

    If the project can no longer be published (for example, because it
    has been changed since publication was scheduled), the schedule is
    cleared and the handling editor is notified.
    """
    # Imported here to avoid circular imports
    from console.utility import publish_active_project
    from project.cloud import staging
    import notification.utility as notification

    project = models.ActiveProject.objects.filter(id=project_id).first()
    if project is None:
        return

    scheduled_datetime = project.scheduled_publish_datetime
    if scheduled_datetime is None or scheduled_datetime > timezone.now():
        return

    if settings.SYSTEM_MAINTENANCE_NO_UPLOAD:
        # Check again later. A new task is queued (rather than raising
        # to retry this one) so that a long maintenance period cannot
        # use up the task's attempts and leave the schedule orphaned.
        LOGGER.info('Scheduled publication of %s deferred: system maintenance', project)
        publish_scheduled_project(
            project_id,
            schedule=timezone.now() + SCHEDULED_PUBLISH_MAINTENANCE_DELAY,
            verbose_name='Scheduled publication: {}'.format(project),
        )
        return

    # The project cannot be published until its files are in AWS
    slug = project.scheduled_publish_slug or None
    staging_failure = None
    if (staging.aws_staging_required(project) and not project.is_on_hold
            and project.is_publishable() and staging.aws_staging_ready(project, slug) is None):
        current = staging.current_aws_staging(project)
        if (staging.staging_is_current(current, project, slug)
                and current.status == models.AWSStaging.Status.FAILED):
            staging_failure = 'The files could not be copied to AWS: {}'.format(current.error)
        else:
            staging.start_aws_staging(project, slug)
            LOGGER.info('Scheduled publication of %s deferred: copying files to AWS', project)
            publish_scheduled_project(
                project_id,
                schedule=timezone.now() + SCHEDULED_PUBLISH_STAGING_DELAY,
                verbose_name='Scheduled publication: {}'.format(project),
            )
            return

    # Claim the schedule, so that duplicate tasks do not publish twice
    claimed = models.ActiveProject.objects.filter(
        id=project_id, scheduled_publish_datetime=scheduled_datetime,
    ).update(scheduled_publish_datetime=None)
    if not claimed:
        return
    project.refresh_from_db()

    if project.is_on_hold:
        reason = 'The project has been placed on hold.'
    elif not project.is_publishable():
        reason = 'The project is no longer publishable.'
    else:
        reason = staging_failure
    if reason:
        LOGGER.warning('Scheduled publication of %s failed: %s', project, reason)
        notification.scheduled_publish_failed_notify(project, scheduled_datetime, reason)
        return

    try:
        publish_active_project(
            project,
            slug=project.scheduled_publish_slug or None,
            make_zip=project.scheduled_publish_make_zip,
            actor=project.editor,
        )
    except Exception as e:
        LOGGER.exception('Scheduled publication of %s failed', project)
        # Only notify the editor if the project was not published (the
        # error may have occurred in a follow-up step such as a DOI update)
        if models.ActiveProject.objects.filter(id=project_id).exists():
            notification.scheduled_publish_failed_notify(project, scheduled_datetime, repr(e))
