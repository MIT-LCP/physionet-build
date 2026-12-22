from enum import IntEnum
import logging
import os
import datetime
from datetime import timedelta
from html import unescape

from background_task import background
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.db import models, transaction
from django.forms.utils import ErrorList
from django.urls import reverse
from django.utils import timezone
from django.utils.html import strip_tags

from console.tasks import associated_task
from physionet.settings.base import StorageTypes
from project.enums import AccessPolicy
from project.modelcomponents.authors import PublishedAffiliation, PublishedAuthor
from project.modelcomponents.depositterms import (
    DepositTermsAcceptance,
    DepositTermsVersion,
    deposit_terms_enabled,
)
from project.modelcomponents.metadata import (
    Contact,
    Metadata,
    PublishedFunding,
    PublishedPublication,
    PublishedReference,
    UploadedDocument,
)
from project.modelcomponents.publishedproject import PublishedProject
from project.modelcomponents.submission import CopyeditLog, EditLog, RevisionType, SubmissionInfo
from project.modelcomponents.unpublishedproject import UnpublishedProject
from project.reference_citations import citation_problems
import project.tasks as tasks
from project.utility import COPYEDIT_CONTENT_FIELDS, copyedit_content_warnings
from project.validators import MAX_PROJECT_SLUG_LENGTH, validate_subdir

LOGGER = logging.getLogger(__name__)


@associated_task(PublishedProject, 'pid')
@background()
def move_files_as_readonly(pid, dir_from, dir_to, make_zip):
    """
    Schedule a background task to set the files as read only.
    If a file starts with a Shebang, then it will be set as executable.

    This function is obsolescent.  It can be deleted once there are no
    pending tasks that refer to it.
    """

    published_project = PublishedProject.objects.get(id=pid)

    published_project.make_checksum_file()

    if settings.STORAGE_TYPE == StorageTypes.LOCAL:
        quota = published_project.quota_manager()
        published_project.incremental_storage_size = quota.bytes_used
        published_project.save(update_fields=['incremental_storage_size'])

    published_project.set_storage_info()

    # Make the files read only
    if settings.STORAGE_TYPE == StorageTypes.LOCAL:
        file_root = published_project.project_file_root()
        for root, dirs, files in os.walk(file_root):
            for f in files:
                with open(os.path.join(root, f), 'rb') as file:
                    fline = file.read(2)
                    if fline == b'#!':
                        os.chmod(file.fileno(), 0o555)
                    else:
                        os.chmod(file.fileno(), 0o444)

            for d in dirs:
                os.chmod(os.path.join(root, d), 0o555)

    if make_zip:
        published_project.make_zip()


def end_of_day(date):
    """
    Return the last second of the given date, in the site time zone.

    Revision deadlines are shown to authors as dates, so they are stored as
    the end of the day, and a project is not archived until that day is over.
    """
    return timezone.make_aware(datetime.datetime.combine(date, datetime.time(23, 59, 59)))


class ArchiveReason(models.IntegerChoices):
    """
    Numeric codes to indicate the reason for archiving a project.

    These codes are stored in the archive_reason field of
    ActiveProject.
    """
    REJECTED = 0, 'Rejected by editor'
    DELETED_BY_AUTHOR = 1, 'Deleted by author'
    ARCHIVED_BY_EDITOR = 2, 'Archived by editor'
    REVISION_DEADLINE_PASSED = 3, 'Revision deadline passed'

    @classmethod
    def reopenable(cls):
        """
        Reasons for which an editor may reopen an archived project.

        Projects archived for these reasons retain their files and can be
        restored to the submission status recorded when they were archived.
        """
        return (cls.ARCHIVED_BY_EDITOR, cls.REVISION_DEADLINE_PASSED)


class ArchiveConflictError(Exception):
    """Raised when a project changes before an archive can be recorded."""


class SubmissionStatus(IntEnum):
    """
    Numeric codes to indicate submission status of a project.

    These codes are stored in the submission_status field of
    ActiveProject.

    0: UNSUBMITTED
    --------------
    The project has not been submitted.  In this stage, the
    submitting author may edit the project content.  When they are
    ready, the submitting author may submit the project, which moves
    it to NEEDS_ASSIGNMENT.

    5: ARCHIVED
    --------------
    The project has been archived.  In this stage, the project cannot be
    edited. To recover the project, it must be returned to UNSUBMITTED status.

    10: NEEDS_ASSIGNMENT ("Awaiting Editor Assignment")
    ---------------------------------------------------
    The project has been submitted, but has no editor assigned.  A
    managing editor may assign the project to an editor, which moves
    it to NEEDS_REVIEWER_ASSIGNMENT.

    15: NEEDS_REVIEWER_ASSIGNMENT ("Awaiting Reviewer Assignment")
    --------------------------------------------------------------
    An editor has been assigned.  The editor may invite external
    reviewers, which moves the project to NEEDS_EXTERNAL_REVIEW;
    or may skip external review and move directly to NEEDS_DECISION.

    20: NEEDS_DECISION ("Awaiting Decision")
    ----------------------------------------
    The editor reviews the project (and any external reviews).  The
    editor may accept the project, which moves it to NEEDS_COPYEDIT;
    may request resubmission, which moves the project to
    NEEDS_RESUBMISSION; or may reject the project, which sets the
    status of the ActiveProject to "Archived".

    25: NEEDS_EXTERNAL_REVIEW ("Awaiting External Review")
    ------------------------------------------------------
    The editor has sent the project for external peer review.  External
    reviewers submit structured reviews.  When the editor is satisfied,
    they complete the external review, moving the project to
    NEEDS_DECISION.

    30: NEEDS_RESUBMISSION ("Awaiting Author Revisions")
    -------------------------------------------------
    The editor has requested a resubmission with revisions.  In this
    stage, the submitting author may edit the project content.  When
    they are ready, the submitting author may resubmit the project,
    which moves it back to NEEDS_DECISION.

    The authors must resubmit before revision_deadline, which is set
    from the type of revisions requested (minor or major) and may be
    extended by an editor.  The manage_revision_deadlines command
    reminds authors as the deadline approaches, and archives projects
    that have not been resubmitted once it has passed.  An editor may
    reopen such a project, which returns it to NEEDS_RESUBMISSION with
    a new deadline.

    40: NEEDS_COPYEDIT ("Awaiting Copyedit")
    ----------------------------------------
    The editor has accepted the project.  In this stage, the editor
    may edit the project content.  When they are ready, the editor may
    complete copyediting, which moves the project to NEEDS_APPROVAL.

    50: NEEDS_APPROVAL ("Awaiting Author Approval")
    -----------------------------------------------
    The editor has copyedited the project.  Each author needs to
    approve the final version.  When all authors have done so, this
    moves the project to NEEDS_PUBLICATION; alternatively, the editor
    may reopen copyediting, which moves the project back to
    NEEDS_COPYEDIT.

    60: NEEDS_PUBLICATION ("Awaiting Publication")
    ----------------------------------------------
    All authors have approved the project.  The editor may publish the
    project, which deletes the ActiveProject and transfers its content
    to a PublishedProject.
    """
    UNSUBMITTED = 0
    ARCHIVED = 5
    NEEDS_ASSIGNMENT = 10
    NEEDS_REVIEWER_ASSIGNMENT = 15
    NEEDS_DECISION = 20
    NEEDS_EXTERNAL_REVIEW = 25
    NEEDS_RESUBMISSION = 30
    NEEDS_COPYEDIT = 40
    NEEDS_APPROVAL = 50
    NEEDS_PUBLICATION = 60

    do_not_call_in_templates = True


class ActiveProject(Metadata, UnpublishedProject, SubmissionInfo):
    """
    The project used for submitting

    The submission_status field is a number indicating the current
    "phase" of submission; see SubmissionStatus.
    """
    submission_status = models.PositiveSmallIntegerField(default=0)
    required_reviews = models.PositiveSmallIntegerField(default=0, null=True)
    is_on_hold = models.BooleanField(default=False)
    # When the project was last placed on hold. While a project awaiting
    # revisions is on hold, its revision deadline is paused.
    on_hold_datetime = models.DateTimeField(null=True, blank=True)
    archive_reason = models.PositiveSmallIntegerField(choices=ArchiveReason.choices, null=True, blank=True)
    archive_reason_text = models.TextField(null=True, blank=True)
    # Submission status at the time of archiving; used to restore the project on reopen
    archive_submission_status = models.PositiveSmallIntegerField(null=True, blank=True)

    # Deadline for the authors to resubmit, while awaiting revisions.
    revision_deadline = models.DateTimeField(null=True, blank=True)
    # Number of deadline reminders (settings.REVISION_REMINDER_DAYS) that
    # have been sent, or skipped, for the current revision deadline.
    revision_reminders_sent = models.PositiveSmallIntegerField(default=0, db_default=0)
    # Authors who have not yet received the latest deadline reminder,
    # because sending it to them failed. The reminder is retried for them.
    revision_reminder_retry_emails = models.JSONField(default=list, null=True, blank=True)

    # Scheduled publication. When scheduled_publish_datetime is set, the
    # project will be published automatically at that time, using the
    # slug and zip settings chosen by the editor. db_default lets the
    # previous version's code create projects while migrations are
    # applied during an upgrade.
    scheduled_publish_datetime = models.DateTimeField(null=True, blank=True)
    scheduled_publish_slug = models.CharField(
        max_length=MAX_PROJECT_SLUG_LENGTH, blank=True, default='', db_default='')
    scheduled_publish_make_zip = models.BooleanField(default=True, db_default=True)

    # Max number of active submitting projects a user is allowed to have
    INDIVIDUAL_FILE_SIZE_LIMIT = 10 * 1024**3

    # Subdirectory (under self.files.file_root) where files are stored
    FILE_STORAGE_SUBDIR = 'active-projects'

    REQUIRED_META_FIELDS = (
        'title',
        'version',
        'license',
        'short_description',
    )

    # Bound the database storage and submission-time work for file snapshots.
    SUBMISSION_FILE_MANIFEST_MAX_FILES = 1000

    # Formats that are generally unsuitable for publication as project data.
    # These are warnings, rather than restrictions, because there can be valid
    # reasons for an author to include them in a project.
    DISCOURAGED_FILE_EXTENSIONS = (
        '.pkl', '.pickle', '.xlsx', '.docx', '.mat', '.sav', '.xpt',
        '.sas7bdat', '.pth', '.pt', '.joblib', '.pkl.gz', '.joblib.gz',
        '.xls', '.doc',
    )

    SUBMISSION_STATUS_LABELS = {
        SubmissionStatus.UNSUBMITTED: 'Not submitted.',
        SubmissionStatus.ARCHIVED: 'Archived.',
        SubmissionStatus.NEEDS_ASSIGNMENT: 'Awaiting editor assignment.',
        SubmissionStatus.NEEDS_REVIEWER_ASSIGNMENT: 'Awaiting reviewer assignment.',
        SubmissionStatus.NEEDS_DECISION: 'Awaiting editor decision.',
        SubmissionStatus.NEEDS_EXTERNAL_REVIEW: 'Awaiting external review.',
        SubmissionStatus.NEEDS_RESUBMISSION: 'Revisions requested.',
        SubmissionStatus.NEEDS_COPYEDIT: 'Submission accepted; awaiting editor copyedits.',
        SubmissionStatus.NEEDS_APPROVAL: 'Awaiting authors to approve publication.',
        SubmissionStatus.NEEDS_PUBLICATION: 'Awaiting editor to publish.',
    }

    class Meta:
        default_permissions = ('change',)
        permissions = [
            ('can_assign_editor', 'Can assign editor'),
            ('can_edit_activeprojects', 'Can edit ActiveProjects'),
            ('can_archive_project', 'Can archive ActiveProjects')
        ]
        ordering = ('title', 'creation_datetime')

    def storage_used(self):
        """
        Total storage used in bytes.

        This includes the total size of new files uploaded to this
        project, as well as the total size of files published in past
        versions of this CoreProject.  (The QuotaManager should ensure
        that the same file is not counted twice in this total.)
        """
        current = self.quota_manager().bytes_used
        published = self.core_project.total_published_size

        return current + published

    def storage_allowance(self):
        """
        Storage allowed in bytes
        """
        return self.core_project.storage_allowance

    def get_inspect_dir(self, subdir):
        """
        Return the folder to inspect if valid. subdir joined onto
        the file root of this project.
        """
        # Sanitize subdir for illegal characters
        validate_subdir(subdir)
        # Folder must be a subfolder of the file root
        # (but not necessarily exist or be a directory)
        inspect_dir = os.path.join(self.file_root(), subdir)
        if inspect_dir.startswith(self.file_root()):
            return inspect_dir
        else:
            raise Exception('Invalid directory request')

    def file_url(self, subdir, file):
        """
        Url of a file to download in this project
        """
        return reverse('serve_active_project_file',
            args=(self.slug, os.path.join(subdir, file)))

    def file_display_url(self, subdir, file):
        """
        URL of a file to display in this project
        """
        return reverse('display_active_project_file',
            args=(self.slug, os.path.join(subdir, file)))

    def under_submission(self):
        """
        Whether the project is under submission
        """
        return bool(self.submission_status)

    def get_georestricted_affiliation_authors(self, authors=None):
        """Return authors whose recorded affiliations are all restricted.

        Affiliations without a country are ignored. An author is flagged when
        they have at least one recorded country and every recorded country is
        in ``settings.BLOCKED_REGIONS``.
        """
        if authors is None:
            authors = self.authors.all().order_by(
                'display_order'
            ).prefetch_related('affiliations')
        georestricted_authors = []
        for author in authors:
            countries = {
                affiliation.country for affiliation in author.affiliations.all()
                if affiliation.country
            }
            if countries and countries.issubset(
                    settings.BLOCKED_REGIONS):
                georestricted_authors.append(author)
        return georestricted_authors

    def submission_deadline(self):
        return self.creation_datetime + timedelta(days=180)

    def submission_days_remaining(self):
        return (self.submission_deadline() - timezone.now()).days

    def revision_days_remaining(self):
        """
        Whole days left until the revision deadline, or None if there is no
        deadline. Negative once the deadline has passed.
        """
        if not self.revision_deadline:
            return None
        return (self.revision_deadline - timezone.now()).days

    @staticmethod
    def revision_reminders_due(deadline, now=None):
        """
        Return the number of deadline reminders that are due by now, for a
        project with the given revision deadline.
        """
        now = now or timezone.now()
        return sum(1 for days in settings.REVISION_REMINDER_DAYS
                   if deadline - timedelta(days=days) <= now)

    def default_revision_deadline(self, revision_type, now=None):
        """
        Return the revision deadline for the given type of revisions: the
        end of the day, in the site time zone, after the revision period.
        """
        now = now or timezone.now()
        if revision_type == RevisionType.MAJOR:
            days = settings.REVISION_DEADLINE_DAYS_MAJOR
        else:
            days = settings.REVISION_DEADLINE_DAYS_MINOR
        return end_of_day(timezone.localdate(now + timedelta(days=days)))

    def fallback_revision_deadline(self, now=None):
        """
        Return a deadline for a project that is awaiting revisions but has
        none, such as one that entered revisions before deadlines existed.

        This is the end of the day after the minor revision period from now,
        so that authors have time to respond, or after the major revision
        period from the revision request, if that is later. Migration 0117
        applies the same rule to existing projects.
        """
        now = now or timezone.now()
        deadline = now + timedelta(days=settings.REVISION_DEADLINE_DAYS_MINOR)
        if self.revision_request_datetime:
            deadline = max(deadline, self.revision_request_datetime
                           + timedelta(days=settings.REVISION_DEADLINE_DAYS_MAJOR))
        return end_of_day(timezone.localdate(deadline))

    def set_revision_deadline(self, deadline, now=None):
        """
        Set a new revision deadline.

        Reminders that would already be due under the new deadline are
        marked as sent, because the authors are told about the new deadline
        when it is set.
        """
        self.revision_deadline = deadline
        self.revision_reminders_sent = self.revision_reminders_due(deadline, now)
        self.revision_reminder_retry_emails = []

    def request_revisions(self, revision_type, now=None):
        """
        Move the project to NEEDS_RESUBMISSION, with a deadline for the
        authors to resubmit. Does not save the project.
        """
        now = now or timezone.now()
        self.submission_status = SubmissionStatus.NEEDS_RESUBMISSION
        self.revision_request_datetime = now
        self.set_revision_deadline(self.default_revision_deadline(revision_type, now), now)

    def extend_revision_deadline(self, deadline):
        """
        Change the revision deadline of a project awaiting revisions.
        """
        if self.submission_status != SubmissionStatus.NEEDS_RESUBMISSION:
            raise Exception('ActiveProject is not awaiting revisions')
        self.set_revision_deadline(deadline)
        self.save(update_fields=['revision_deadline', 'revision_reminders_sent', 'revision_reminder_retry_emails'])

    def is_reopenable(self):
        """
        Whether an editor may restore an archived project to the
        submission status it had when archived
        """
        return (self.submission_status == SubmissionStatus.ARCHIVED
                and self.archive_reason in ArchiveReason.reopenable())

    def reopen_status(self):
        """Return the submission status that reopening will restore."""
        # Archives created before archive_submission_status was introduced
        # were only reopenable from the revisions workflow.
        if self.archive_submission_status is None:
            return SubmissionStatus.NEEDS_RESUBMISSION
        return self.archive_submission_status

    def reopen(self, deadline=None):
        """Restore an archived project to the submission status it had when archived."""
        if not self.is_reopenable():
            raise Exception('ActiveProject cannot be reopened')

        restored_status = self.reopen_status()
        if restored_status == SubmissionStatus.NEEDS_RESUBMISSION:
            if deadline is None:
                raise Exception('A revision deadline is required when reopening for revisions')
            self.set_revision_deadline(deadline)
        else:
            self.revision_deadline = None
            self.revision_reminders_sent = 0
            self.revision_reminder_retry_emails = []

        self.submission_status = restored_status
        self.archive_reason = None
        self.archive_reason_text = None
        self.archive_datetime = None
        self.archive_submission_status = None
        self.save()
        return restored_status

    def submission_status_label(self):
        return ActiveProject.SUBMISSION_STATUS_LABELS[self.submission_status]

    def can_request_reviewer_access(self):
        """
        Whether authors may ask for a private link for journal reviewers.
        This is only possible while the project is with the editors.
        """
        return self.under_submission() and self.submission_status != SubmissionStatus.ARCHIVED

    def can_receive_submission_messages(self):
        """Whether author-editor correspondence may be added to this project."""
        return self.under_submission() and self.submission_status != SubmissionStatus.ARCHIVED

    def unread_submission_message_count(self, user):
        """Return author-editor messages not yet read by ``user``."""
        return self.submission_messages.exclude(sender=user).exclude(
            read_receipts__user=user).count()

    def mark_submission_messages_read(self, user):
        """Mark project correspondence and its notifications as read for ``user``."""
        unread_messages = self.submission_messages.exclude(sender=user).exclude(
            read_receipts__user=user)
        SubmissionMessageRead.objects.bulk_create(
            [SubmissionMessageRead(message=message, user=user)
             for message in unread_messages],
            ignore_conflicts=True,
        )
        # Import at call time to avoid the notification app's model import
        # creating an application-startup dependency cycle.
        from notification.models import Notification

        conversation_urls = (
            reverse('project_submission', args=(self.slug,)) + '?tab=conversation',
            reverse('submission_info', args=(self.slug,)) + '?tab=conversation',
        )
        Notification.objects.filter(
            recipient=user, is_read=False, url__in=conversation_urls,
        ).update(is_read=True)

    def author_editable(self):
        """
        Whether the project can be edited by its authors
        """
        if self.submission_status in [SubmissionStatus.UNSUBMITTED, SubmissionStatus.NEEDS_RESUBMISSION]:
            return True

    def copyeditable(self):
        """
        Whether the project can be copyedited
        """
        if self.submission_status == SubmissionStatus.NEEDS_COPYEDIT:
            return True

    def archive(self, archive_reason, archive_reason_text='', clear_files=False):
        """
        Archive the project. Sets the status of the project to "Archived" object.

        Raises ArchiveConflictError if the submission status changed since this
        instance was loaded, so a concurrent workflow update is never
        overwritten.
        """
        archived_status = self.submission_status
        archive_datetime = timezone.now()
        updated = type(self).objects.filter(
            pk=self.pk, submission_status=archived_status
        ).update(
            archive_submission_status=archived_status,
            submission_status=SubmissionStatus.ARCHIVED,
            archive_reason=archive_reason,
            archive_reason_text=archive_reason_text,
            archive_datetime=archive_datetime,
        )
        if not updated:
            raise ArchiveConflictError('Project changed before it could be archived')

        self.archive_submission_status = archived_status
        self.submission_status = SubmissionStatus.ARCHIVED
        self.archive_reason = archive_reason
        self.archive_reason_text = archive_reason_text
        self.archive_datetime = archive_datetime

        # Reviewers should no longer be able to see the project
        self.anonymous.all().delete()
        self.revieweraccessrequests.filter(is_active=True).update(is_active=False)

        if clear_files:
            self.clear_files()

    def place_on_hold(self):
        """Place the submission on hold without changing its status."""
        if not self.is_on_hold:
            self.is_on_hold = True
            self.on_hold_datetime = timezone.now()
            self.save(update_fields=['is_on_hold', 'on_hold_datetime'])

    def remove_from_hold(self):
        """
        Remove a submission from on-hold status, returning it to the active
        queues.

        The revision deadline of a project awaiting revisions is paused while
        it is on hold, so it is moved later by the time spent on hold.
        Returns True if the revision deadline was changed.
        """
        if not self.is_on_hold:
            return False
        now = timezone.now()
        deadline_changed = False
        fields = ['is_on_hold', 'on_hold_datetime']
        if (self.submission_status == SubmissionStatus.NEEDS_RESUBMISSION
                and self.revision_deadline and self.on_hold_datetime):
            # Only count the time on hold since revisions were requested
            paused_since = self.on_hold_datetime
            if self.revision_request_datetime:
                paused_since = max(paused_since, self.revision_request_datetime)
            if now > paused_since:
                deadline = end_of_day(timezone.localdate(self.revision_deadline + (now - paused_since)))
                if deadline != self.revision_deadline:
                    self.set_revision_deadline(deadline, now)
                    fields += ['revision_deadline', 'revision_reminders_sent', 'revision_reminder_retry_emails']
                    deadline_changed = True
        self.is_on_hold = False
        self.on_hold_datetime = None
        self.save(update_fields=fields)
        return deadline_changed

    def upload_agreement_accepted(self):
        """Check whether the upload agreement requirement is satisfied.

        Returns True if the submitting author has accepted the upload
        agreement, or if the project was created before
        UPLOAD_AGREEMENT_START_DATE (in which case no agreement exists,
        but the requirement is considered satisfied).
        """
        start_date = settings.UPLOAD_AGREEMENT_START_DATE
        if start_date and self.creation_datetime < start_date:
            return True
        agreement = getattr(self.submitting_author(), 'upload_agreement', None)
        return agreement is not None and agreement.accepted

    def can_upload_files(self, user):
        """Check whether the given user is allowed to upload files.

        Editors are exempt from the upload agreement requirement
        during copyediting. All other users must have an accepted
        upload agreement.
        """
        if user == self.editor:
            return self.copyeditable()
        return self.upload_agreement_accepted()

    def check_integrity(self):
        """
        Run integrity tests on metadata fields and return whether the
        project passes the checks
        """
        self.integrity_errors = ErrorList()
        self.integrity_warnings = ErrorList()

        # Invitations
        for invitation in self.authorinvitations.filter(is_active=True):
            self.integrity_errors.append(
                'Outstanding author invitation to {0}'.format(invitation.email))

        # Storage requests
        for storage_request in self.storagerequests.filter(
                is_active=True):
            self.integrity_errors.append('Outstanding storage request')

        # Authors
        for author in self.authors.all().order_by('display_order'):
            if not author.get_full_name():
                self.integrity_errors.append('Author {0} has not fill in name'.format(author.user.username))
            if not author.affiliations.all():
                self.integrity_errors.append('Author {0} has not filled in affiliations'.format(author.user.username))
            if author.is_corresponding:
                if not author.user.associated_emails.filter(
                        is_verified=True,
                        email=author.corresponding_email).exists():
                    self.integrity_errors.append(
                        f'Corresponding author {author.user.username} '
                        'has not set a corresponding email')

        # Metadata
        for attr in ActiveProject.REQUIRED_META_FIELDS:
            value = getattr(self, attr)
            if not value:
                label = attr.title().replace('_', ' ')
                self.integrity_errors.append('Missing required field: {0}'.format(label))

        # Required content sections
        for section in self.content_sections():
            if section.required:
                text = unescape(strip_tags(section.body))
                if not text or text.isspace():
                    label = section.title
                    self.integrity_errors.append('Missing required field: {0}'.format(label))

        # References
        if not self.has_valid_reference_order():
            self.integrity_errors.append('Order of references may be incorrect')

        if not self.references.exists():
            self.integrity_warnings.append(
                'No references have been added to this project.')

        copyedit_warnings = {}
        for field in COPYEDIT_CONTENT_FIELDS:
            for warning in copyedit_content_warnings(getattr(self, field)):
                copyedit_warnings.setdefault(warning, []).append(
                    field.replace('_', ' ').capitalize())
        for warning, fields in copyedit_warnings.items():
            self.integrity_warnings.append(
                'The following fields {}: {}.'.format(warning, ', '.join(fields)))
        references = list(self.references.order_by('order', 'id'))
        for number, reference in enumerate(references, start=1):
            for warning in reference.quality_warnings():
                self.integrity_warnings.append(f'Reference {number} {warning}.')

        errors, warnings = citation_problems(
            [section.body for section in self.content_sections()], references)
        self.integrity_errors.extend(errors)
        self.integrity_warnings.extend(warnings)

        published_projects = self.core_project.publishedprojects.all()
        if published_projects:
            published_versions = [p.version for p in published_projects]
            if self.version in published_versions:
                self.integrity_errors.append('The version matches a previously published version.')
                self.version_clash = True
            else:
                self.version_clash = False

        if self.access_policy != AccessPolicy.OPEN and self.dua is None:
            self.integrity_errors.append('You have to choose one of the data use agreements.')

        if self.access_policy in {AccessPolicy.CREDENTIALED,
                                  AccessPolicy.CONTRIBUTOR_REVIEW} and self.required_trainings is None:
            self.integrity_errors.append('You have to choose a required training.')

        # Upload agreement (only check during author-editable phases)
        if self.author_editable() and not self.upload_agreement_accepted():
            self.integrity_errors.append('You must accept the upload agreement before submitting.')

        # Challenge-specific validation. Only projects set up as hosted
        # challenges have a configuration; other Challenge-type projects
        # (e.g. data for a challenge run elsewhere) are checked as before.
        if self.resource_type_id == 2 and hasattr(self, 'challenge_config'):
            config = self.challenge_config
            if not config.start_datetime:
                self.integrity_errors.append('Challenge start date is required.')
            if not config.end_datetime:
                self.integrity_errors.append('Challenge end date is required.')
            if not config.primary_metric.get('name'):
                self.integrity_errors.append('Primary metric name is required.')
            if not config.validation_data_gcs_uri:
                self.integrity_errors.append(
                    'Validation data must be uploaded for scoring.')
            if not config.test_data_gcs_uri:
                self.integrity_errors.append(
                    'Test data must be uploaded for scoring.')
            if not config.validation_labels_gcs_uri:
                self.integrity_errors.append(
                    'Validation labels must be uploaded for scoring.')
            if not config.test_labels_gcs_uri:
                self.integrity_errors.append(
                    'Test labels must be uploaded for scoring.')
            if not config.evaluation_script_gcs_uri:
                self.integrity_errors.append(
                    'An evaluation script must be uploaded for scoring.')

        if self.integrity_errors:
            return False
        else:
            return True

    def discouraged_file_extensions(self, manifest):
        """Return discouraged extensions found in a submission manifest."""
        paths = [entry['path'].lower() for entry in manifest]
        return [
            extension for extension in self.DISCOURAGED_FILE_EXTENSIONS
            if any(path.endswith(extension) for path in paths)
        ]

    def file_integrity_warnings(self, manifest):
        """Return non-blocking warnings based on a bounded file manifest.

        A truncated manifest is only a partial scan, so formats beyond its
        cap are not considered here.
        """
        entries = manifest['entries']
        warnings = ErrorList()
        discouraged_file_extensions = self.discouraged_file_extensions(entries)
        if discouraged_file_extensions:
            warning = (
                'This project contains files in formats that are typically '
                'not published: {}.'.format(
                    ', '.join(discouraged_file_extensions)))
            warnings.append(warning)
        if not entries:
            warnings.append('This project has no files.')
        return warnings

    def has_valid_reference_order(self):
        """
        Check whether order of references is valid.

        Past bugs in the project editing forms can result in
        references having 'order' set to None, or the order of 'order'
        not matching the order displayed in the content/copyedit page.
        It is impractical to repair all existing projects
        automatically since that requires guessing the author's
        intent.

        Therefore, if a project's reference order is undefined or
        inconsistent, we want to require the author or editor to
        address it before the project can be submitted or published.
        """
        references = self.references.order_by('id')
        order_list = [r.order for r in references]

        for order1, order2 in zip(order_list, order_list[1:]):
            if order1 is None or order2 is None or order1 >= order2:
                return False

        return True

    def is_submittable(self):
        """
        Whether the project can be submitted
        """
        return (not self.under_submission() and self.check_integrity())

    def submit(self, author_comments):
        """
        Submit the project for review.
        """
        if not self.is_submittable():
            raise Exception('ActiveProject is not submittable')

        snapshot = self.submission_metadata_snapshot()
        with transaction.atomic():
            self.submission_status = SubmissionStatus.NEEDS_ASSIGNMENT
            self.submission_datetime = timezone.now()
            self.author_comments = author_comments
            self.save()
            # Create the first edit log.
            EditLog.objects.create(
                project=self,
                author_comments=author_comments,
                metadata_snapshot=snapshot,
            )

    def set_submitting_author(self):
        """
        Used to save query time in templates
        """
        self.submitting_author = self.submitting_author()

    def assign_editor(self, editor):
        """
        Assign an editor to the project and set the submission status to the
        reviewer assignment stage.
        """
        self.editor = editor
        self.submission_status = SubmissionStatus.NEEDS_REVIEWER_ASSIGNMENT
        self.editor_assignment_datetime = timezone.now()
        self.save()

    def reassign_editor(self, editor):
        """
        Reassign the current project editor with new editor
        """
        self.editor = editor
        self.save()

    def reject(self):
        """
        Reject a project under submission
        """
        self.archive(archive_reason=ArchiveReason.REJECTED)

    def is_resubmittable(self):
        """
        Submit the project for review.
        """
        return (self.submission_status == SubmissionStatus.NEEDS_RESUBMISSION and self.check_integrity())

    def resubmit(self, author_comments):
        """
        """
        if not self.is_resubmittable():
            raise Exception('ActiveProject is not resubmittable')

        snapshot = self.submission_metadata_snapshot()
        with transaction.atomic():
            self.submission_status = SubmissionStatus.NEEDS_DECISION
            self.resubmission_datetime = timezone.now()
            self.revision_deadline = None
            self.revision_reminders_sent = 0
            self.revision_reminder_retry_emails = []
            self.save()
            # Create a new edit log
            EditLog.objects.create(
                project=self,
                is_resubmission=True,
                author_comments=author_comments,
                metadata_snapshot=snapshot,
            )

    def submission_metadata_snapshot(self):
        """Return the author-facing metadata as it appears at submission."""
        return {
            'sections': [
                {
                    'title': section.title,
                    'html_id': section.html_id,
                    'body': section.body,
                }
                for section in self.content_sections()
            ],
            'files': self.submission_file_manifest(),
            'references': [
                {
                    'order': reference.order,
                    'description': reference.description,
                    'doi': reference.doi,
                }
                for reference in self.references.order_by('order', 'id')
            ],
            'funding': [
                {
                    'funder_name': funding.funder_name,
                    'funder_identifier': funding.funder_identifier,
                    'award_number': funding.award_number,
                    'award_title': funding.award_title,
                    'award_uri': funding.award_uri,
                }
                for funding in self.funding.all()
            ],
        }

    def submission_file_manifest(self):
        """Return file metadata needed to compare two submissions.

        This intentionally records file-system metadata rather than reading file
        contents, so submitting a large project does not require checksumming it.
        The manifest is capped; callers must treat a truncated manifest as a
        partial view of the project's files.
        """
        manifest = self.files.submission_file_manifest(
            self.file_root(), self.SUBMISSION_FILE_MANIFEST_MAX_FILES)
        return {
            'entries': manifest[:self.SUBMISSION_FILE_MANIFEST_MAX_FILES],
            'truncated': len(manifest) > self.SUBMISSION_FILE_MANIFEST_MAX_FILES,
        }

    def reopen_copyedit(self):
        """
        Reopen the project for copyediting
        """
        if self.submission_status in (
            SubmissionStatus.NEEDS_APPROVAL,
            SubmissionStatus.NEEDS_PUBLICATION,
        ):
            with transaction.atomic():
                self.submission_status = SubmissionStatus.NEEDS_COPYEDIT
                self.copyedit_completion_datetime = None
                self.author_approval_datetime = None
                # Any scheduled publication no longer applies
                self.scheduled_publish_datetime = None
                self.save()
                CopyeditLog.objects.create(project=self, is_reedit=True)
                self.authors.all().update(approval_datetime=None)

    def approve_author(self, author):
        """
        Approve an author. Move the project into the next state if the
        author is the final outstanding one. Return whether the
        process was successful.
        """
        with transaction.atomic():
            project = type(self).objects.select_for_update().get(pk=self.pk)
            if project.submission_status != SubmissionStatus.NEEDS_APPROVAL:
                return False

            author = project.authors.select_for_update().get(pk=author.pk)
            if author.approval_datetime:
                return False

            now = timezone.now()
            author.approval_datetime = now
            author.save()
            if project.all_authors_approved():
                project.author_approval_datetime = now
                project.submission_status = SubmissionStatus.NEEDS_PUBLICATION
                project.save(update_fields=['author_approval_datetime', 'submission_status'])

            # Keep the caller's instance current without saving its possibly
            # stale fields over a concurrent workflow change.
            self.author_approval_datetime = project.author_approval_datetime
            self.submission_status = project.submission_status
            return True

    def authors_missing_deposit_terms(self):
        """
        Return the authors who approved publication without agreeing to
        the deposit terms.

        Authors who approved before the deposit terms were first shown
        (before any version of them was stored) are not included, since
        they had nothing to agree to.
        """
        if not deposit_terms_enabled():
            return []
        first_version = DepositTermsVersion.objects.order_by('created_datetime').first()
        if first_version is None:
            return []

        acceptances = DepositTermsAcceptance.for_project(self).filter(
            stage=DepositTermsAcceptance.Stage.APPROVAL)
        if self.copyedit_completion_datetime:
            acceptances = acceptances.filter(
                accepted_datetime__gte=self.copyedit_completion_datetime)
        accepted_users = set(acceptances.values_list('author_user', flat=True))

        return [
            author for author in self.authors.all().order_by('display_order')
            if author.approval_datetime
            and author.approval_datetime >= first_version.created_datetime
            and author.user_id not in accepted_users
        ]

    def all_authors_approved(self):
        """
        Whether all authors have approved the publication
        """
        authors = self.authors.all()
        return len(authors) == len(authors.filter(
            approval_datetime__isnull=False))

    def checksums_valid(self):
        """
        Check whether project files are ready for publication.

        The checksums_valid_datetime field indicates that the
        prepare_active_project_files task has run successfully and
        that the project content has not changed since the task
        started.  If checksums_valid_datetime doesn't equal
        modified_datetime, then the task needs to be run again.
        """
        return self.checksums_valid_datetime == self.modified_datetime

    def is_publishable(self):
        """
        Check whether a project may be published
        """
        if (
            self.submission_status == SubmissionStatus.NEEDS_PUBLICATION
            and self.check_integrity()
            and self.all_authors_approved()
            and not self.authors_missing_deposit_terms()
            and self.checksums_valid()
        ):
            return True
        return False

    def schedule_publication(self, publish_datetime, slug, make_zip):
        """
        Schedule the project to be published automatically at the given
        time.

        Any previously scheduled publication is replaced. The publication
        task checks the stored schedule when it runs, so tasks created by
        earlier schedules do nothing.
        """
        if not self.is_publishable():
            raise Exception('The project is not publishable')

        self.scheduled_publish_datetime = publish_datetime
        self.scheduled_publish_slug = slug or ''
        self.scheduled_publish_make_zip = bool(make_zip)
        self.save(update_fields=[
            'scheduled_publish_datetime',
            'scheduled_publish_slug',
            'scheduled_publish_make_zip',
        ])
        tasks.publish_scheduled_project(
            self.id,
            schedule=publish_datetime,
            verbose_name='Scheduled publication: {}'.format(self),
        )

    def reserved_slugs(self):
        """
        Return the slugs held by this project: its own slug, and the
        slug chosen for a scheduled publication, if any.
        """
        slugs = {self.slug}
        if self.scheduled_publish_datetime and self.scheduled_publish_slug:
            slugs.add(self.scheduled_publish_slug)
        return slugs

    def cancel_scheduled_publication(self):
        """
        Cancel a scheduled publication of the project.
        """
        self.scheduled_publish_datetime = None
        self.save(update_fields=['scheduled_publish_datetime'])

    def clear_files(self):
        """
        Delete the project file directory
        """
        self.files.rmtree(self.file_root())

    def publish(self, slug=None, make_zip=True):
        """
        Create a published version of this project and update the
        submission status.

        Parameters
        ----------
        slug : the desired custom slug of the published project.
        make_zip : whether to make a zip of all the files.
        """
        if not self.is_publishable():
            raise Exception('The project is not publishable')

        published_project = PublishedProject(has_wfdb=self.has_wfdb())

        # Direct copy over fields
        for field in [f.name for f in Metadata._meta.fields] + [f.name for f in SubmissionInfo._meta.fields]:
            setattr(published_project, field, getattr(self, field))

        published_project.slug = slug or self.slug
        published_project.submission_slug = self.slug

        # Create project file root if this is first version or the first
        # version with a different access policy

        self.files.publish_initial(self, published_project)

        try:
            with transaction.atomic():
                # If this is a new version, previous fields need to be updated
                # and slug needs to be carried over
                if self.is_new_version:
                    previous_published_projects = self.core_project.publishedprojects.all()

                    slug = previous_published_projects.first().slug
                    if slug != published_project.slug:
                        raise ValueError(
                            {"message": "The published project has different slugs."})

                # Set the slug if specified
                published_project.slug = slug or self.slug
                published_project.title = self.title
                published_project.doi = self.doi

                # Change internal links (that point to files within
                # the active project) to point to their new locations
                # in the published project
                published_project.update_internal_links(old_project=self)

                published_project.is_latest_version = False

                published_project.save()

                # If this is a new version, all version fields have to be updated
                published_project.set_version_order()

                # Same content, different objects.
                # References are published in the order they are cited
                for number, reference in enumerate(self.ordered_references(), start=1):
                    PublishedReference.objects.create(
                        description=reference.description,
                        doi=reference.doi,
                        key=reference.key,
                        url=reference.url,
                        order=number,
                        project=published_project)

                for publication in self.publications.all():
                    PublishedPublication.objects.create(
                        citation=publication.citation, url=publication.url,
                        project=published_project)

                for funding in self.funding.all():
                    PublishedFunding.objects.create(
                        project=published_project,
                        funder_name=funding.funder_name,
                        funder_identifier=funding.funder_identifier,
                        award_number=funding.award_number,
                        award_title=funding.award_title,
                        award_uri=funding.award_uri,
                        order=funding.order,
                    )

                published_project.set_topics([t.description for t in self.topics.all()])

                for parent_project in self.parent_projects.all():
                    published_project.parent_projects.add(parent_project)

                if self.resource_type.id == 1:
                    languages = self.programming_languages.all()
                    if languages:
                        published_project.programming_languages.add(*list(languages))

                for author in self.authors.all():
                    author_profile = author.user.profile
                    published_author = PublishedAuthor.objects.create(
                        project=published_project, user=author.user,
                        is_submitting=author.is_submitting,
                        is_corresponding=author.is_corresponding,
                        approval_datetime=author.approval_datetime,
                        display_order=author.display_order,
                        first_names=author_profile.first_names,
                        last_name=author_profile.last_name,
                    )

                    # Keep the upload agreement, which would otherwise be
                    # deleted with the active project's authors
                    upload_agreement = getattr(author, 'upload_agreement', None)
                    if upload_agreement:
                        upload_agreement.published_author = published_author
                        upload_agreement.author = None
                        upload_agreement.save(update_fields=['author', 'published_author'])

                    affiliations = author.affiliations.all()
                    for affiliation in affiliations:
                        PublishedAffiliation.objects.create(
                            name=affiliation.name,
                            country=affiliation.country,
                            author=published_author,
                        )

                    UploadedDocument.objects.filter(
                        object_id=self.pk, content_type=ContentType.objects.get_for_model(ActiveProject)
                    ).update(
                        object_id=published_project.pk,
                        content_type=ContentType.objects.get_for_model(PublishedProject),
                    )

                    if author.is_corresponding:
                        published_author.corresponding_email = author.corresponding_email.email
                        published_author.save()
                        Contact.objects.create(
                            name=author.get_full_name(),
                            affiliations='; '.join(a.name for a in affiliations),
                            email=author.corresponding_email, project=published_project
                        )

                # Move the deposit terms agreements
                DepositTermsAcceptance.for_project(self).update(
                    content_type=ContentType.objects.get_for_model(PublishedProject),
                    object_id=published_project.pk,
                )

                # Move the submission history logs
                for edit_log in self.edit_logs.all():
                    edit_log.project = published_project
                    edit_log.save()
                for copyedit_log in self.copyedit_logs.all():
                    copyedit_log.project = published_project
                    copyedit_log.save()
                for hold_log in self.hold_logs.all():
                    hold_log.project = published_project
                    hold_log.save()

                published_project.required_trainings.set(self.required_trainings.all())

                # Set directories read only to prevent accidental changes
                tasks.finalize_published_project_files(
                    published_project.id,
                    verbose_name='Finalize publication: {}'.format(published_project),
                )

                # Generate zip file, if requested (this can happen in
                # parallel with finalize_published_project_files)
                if make_zip:
                    tasks.create_published_project_zip(
                        published_project.id,
                        verbose_name='Create zip archive: {}'.format(published_project),
                    )

                # Create or update Challenge + SubmissionSpec from config
                if self.resource_type_id == 2 and hasattr(self, 'challenge_config'):
                    config = self.challenge_config
                    from challenge.models import Challenge, SubmissionSpec
                    challenge_fields = dict(
                        published_project=published_project,
                        organizer=self.submitting_author().user,
                        organizer_name=config.organizer_name,
                        registration_open_datetime=config.registration_open_datetime,
                        start_datetime=config.start_datetime,
                        official_start_datetime=config.official_start_datetime,
                        end_datetime=config.end_datetime,
                        max_submissions_per_day=config.max_submissions_per_day,
                        max_total_submissions=config.max_total_submissions,
                        max_submissions_to_advance=config.max_submissions_to_advance,
                        teams_enabled=config.teams_enabled,
                        validation_data_gcs_uri=config.validation_data_gcs_uri,
                        test_data_gcs_uri=config.test_data_gcs_uri,
                        validation_labels_gcs_uri=config.validation_labels_gcs_uri,
                        test_labels_gcs_uri=config.test_labels_gcs_uri,
                    )
                    challenge, created = Challenge.objects.update_or_create(
                        slug=published_project.slug,
                        defaults=challenge_fields,
                    )
                    spec_fields = dict(
                        base_image=config.base_image,
                        entrypoint_command=config.entrypoint_command,
                        max_runtime_seconds=config.max_runtime_seconds,
                        max_memory_mb=config.max_memory_mb,
                        gpu_enabled=config.gpu_enabled,
                        gpu_type=config.gpu_type,
                        cpu_count=config.cpu_count,
                        input_format=config.input_format,
                        output_format=config.output_format,
                        evaluation_script_gcs_uri=config.evaluation_script_gcs_uri,
                        primary_metric=config.primary_metric,
                        additional_metrics=config.additional_metrics,
                    )
                    SubmissionSpec.objects.update_or_create(
                        challenge=challenge,
                        defaults=spec_fields,
                    )

                # Remove the ActiveProject
                self.delete()

        except BaseException:
            self.files.publish_rollback(self, published_project)

            raise

        self.files.publish_complete(self, published_project)

        return published_project

    def is_editable_by(self, user):
        """
        Whether the user can edit the project
        """
        author_submitting = self.author_editable() and self.authors.filter(is_submitting=True, user=user).exists()
        editor_copyediting = self.copyeditable() and user == self.editor

        return author_submitting or editor_copyediting


class InternalNote(models.Model):
    """
    Allow notes to be created for active projects. These notes should only be viewable by people with editor status.
    """
    project = models.ForeignKey('project.ActiveProject', on_delete=models.CASCADE, related_name='internal_notes')
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    created_at = models.DateTimeField(auto_now_add=True)
    content = models.TextField()

    def __str__(self):
        return f"Note by {self.created_by} on {self.created_at}"


class SubmissionMessage(models.Model):
    """Author-visible correspondence associated with an active submission."""
    class SenderRole(models.TextChoices):
        AUTHOR = 'author', 'Author'
        EDITORIAL = 'editorial', 'Editorial team'

    class Source(models.TextChoices):
        PORTAL = 'portal', 'Submission portal'
        EMAIL = 'email', 'Email logged by an editor'

    project = models.ForeignKey(
        'project.ActiveProject', on_delete=models.CASCADE,
        related_name='submission_messages')
    sender = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    sender_role = models.CharField(max_length=16, choices=SenderRole.choices)
    created_at = models.DateTimeField(auto_now_add=True)
    sent_at = models.DateTimeField(default=timezone.now)
    content = models.TextField()
    source = models.CharField(max_length=16, choices=Source.choices, default=Source.PORTAL)
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='recorded_submission_messages')

    class Meta:
        ordering = ('sent_at', 'created_at')

    def __str__(self):
        return f"Message by {self.sender} on {self.created_at}"


class SubmissionMessageRead(models.Model):
    """Tracks when a conversation participant has read a message."""
    message = models.ForeignKey(
        SubmissionMessage, on_delete=models.CASCADE, related_name='read_receipts')
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    read_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ('message', 'user')
