import csv
import logging
import os
from collections import OrderedDict
from datetime import datetime
from itertools import chain
from urllib.parse import urlencode

import notification.utility as notification
from notification.utility import archive_notify
from background_task import background
from console.tasks import associated_task, get_associated_tasks
from console.access_trends import (
    ACCESS_PAGE_DESCRIPTION, access_record_dates, approved_user_trends, pending_request_trend,
)
from console.credential_charts import credential_chart_panels
from console.credential_metrics import (
    credential_annual_report, credential_annual_stats, credential_reapplication_csv, credential_summary_report,
)
from console.download_metrics import DOWNLOAD_DESCRIPTION, download_record_dates, download_report, import_coverage
from console.editorial_metrics import editorial_annual_stats, editorial_trend
from console.submission_profiles import CONTRIBUTOR_DEFINITION, submission_profile_sections
from console.training_metrics import (
    TRAINING_DESCRIPTION, approval_trend, expiry_summary, review_queue, review_time_trend, submission_trend,
    training_record_dates, type_summary,
)
from console.reporting import (
    access_pending_summary,
    access_pending_summary_csv,
    access_queue_rows,
    access_trend,
    date_bounds,
    partial_periods,
    pending_access_requests,
    queue_csv,
    report_csv,
)
from console.usage_trends import (
    usage_trends, usage_trends_csv, usage_country_trends, usage_monthly_demographics, usage_category_trend,
    usage_dataset_trends,
)
from console.usage import UsageDateForm, access_metrics, usage_csv, usage_metrics, usage_record_dates, usage_sections
from console.user_metrics import (
    USERS_PAGE_DESCRIPTION, credentialed_profile, last_login_summary, user_record_dates, user_trend,
)
from dal import autocomplete
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required, permission_required
from django.contrib.auth.models import Group, Permission
from django.contrib.contenttypes.forms import generic_inlineformset_factory
from django.contrib.contenttypes.models import ContentType
from django.contrib.redirects.models import Redirect
from django.db import transaction
from django.db.models import Count, F, OuterRef, Q, Prefetch, Subquery
from django.db.models.functions import TruncDate
from django.forms import Select, Textarea, modelformset_factory, inlineformset_factory
from django.forms.models import model_to_dict
from django.http import Http404, HttpResponse, JsonResponse, HttpResponseRedirect, StreamingHttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.decorators import method_decorator
from django.core.paginator import Paginator
from django.core.exceptions import PermissionDenied
from events.forms import EventAgreementForm, EventDatasetForm
from events.models import Event, EventAgreement, EventDataset, EventApplication
from html2text import html2text
from notification.models import News
from physionet.forms import set_saved_fields_cookie
from physionet.middleware.maintenance import ServiceUnavailable
from physionet.utility import paginate
from physionet.models import FrontPageButton, Section, StaticPage
from project import forms as project_forms
from project.models import (
    GCP,
    GCPLog,
    HoldLog,
    AWS,
    AccessLog,
    AccessPolicy,
    ActiveProject,
    Affiliation,
    Author,
    DataAccess,
    DUA,
    DataAccessRequest,
    DUASignature,
    EditLog,
    License,
    Publication,
    PublishedAuthor,
    PublishedProject,
    ReviewerAccessRequest,
    ReviewerInvitation,
    RevisionType,
    StorageRequest,
    SubmissionStatus,
    SubmissionMessage,
    Topic,
    DepositTermsAcceptance,
    DepositTermsVersion,
    deposit_terms_enabled,
    exists_project_slug,
    InternalNote
)
import project.tasks as project_tasks
from project.utility import readable_size
from project.validators import MAX_PROJECT_SLUG_LENGTH
from project.views import (
    get_file_forms, get_project_file_info, process_files_post,
    current_hold_log, submission_timeline_events,
)
from project.modelcomponents.activeproject import ArchiveConflictError, ArchiveReason
from user.forms import AssociatedEmailChoiceForm
from user.models import (
    AssociatedEmail,
    CredentialApplication,
    CredentialReview,
    LegacyCredential,
    User,
    Training,
    TrainingType,
    TrainingQuestion,
    CITIGroupMapping,
    CodeOfConduct,
    CloudInformation
)
from search.models import FederatedSite, FederatedProject
from physionet.enums import LogCategory
from user.citi_training_module import parse_completions_xml, parse_member_profile_xml
from user.enums import TrainingStatus
from console import forms, utility, services
from console.forms import ProjectFilterForm, UserFilterForm
from project.cloud.gcp import (
    add_email_bucket_access,
    bucket_info,
    check_bucket_exists,
    create_bucket,
    upload_files,
)
from project.cloud.s3 import (
    upload_project_to_S3,
    get_bucket_name,
    has_s3_credentials,
    delete_project_files_from_s3,
    disable_project_access_in_s3,
    restore_project_access_in_s3,
    create_s3_resource,
)

from django.core.management import call_command


LOGGER = logging.getLogger(__name__)


@associated_task(PublishedProject, 'pid')
@background()
def make_zip_background(pid):
    """
    Schedule a background task to make the zip file
    """
    project = PublishedProject.objects.get(id=pid)
    # Create zip file if there are files. Should always be the case.
    project.make_zip()
    project.set_storage_info()
    # Any copy of the zip file in the cloud is now out of date, so stop
    # sending downloads to it until it is uploaded again.
    AWS.objects.filter(project=project).update(sent_zip=False)


@associated_task(PublishedProject, 'pid')
@background()
def make_checksum_background(pid):
    """
    Schedule a background task to make the checksum file
    """
    project = PublishedProject.objects.get(id=pid)
    # Create checksum file if there are files. Should always be the case.
    project.make_checksum_file()
    project.set_storage_info()


def handling_editor(base_view):
    """
    Access decorator. The user must be the editor of the project.
    """
    @login_required
    def handling_view(request, *args, **kwargs):
        user = request.user
        try:
            project = ActiveProject.objects.get(slug=kwargs['project_slug'])
            if user.has_access_to_admin_console() and user == project.editor:
                kwargs['project'] = project
                return base_view(request, *args, **kwargs)
        except ActiveProject.DoesNotExist:
            raise Http404()
        raise Http404('Unable to access page')
    return handling_view


def console_permission_required(perm):
    """
    Decorator for a view that requires user permissions.

    If the client is not logged in, or the user doesn't have the
    specified permission, the view raises PermissionDenied.

    The required permission name is also stored as an attribute for
    introspection purposes.
    """
    def wrapper(view):
        view = permission_required(perm, raise_exception=True)(view)
        view.required_permission = perm
        return view
    return wrapper


# ------------------------- Views begin ------------------------- #


@console_permission_required('user.can_view_admin_console')
def console_home(request):
    if not request.user.is_authenticated or not request.user.has_access_to_admin_console():
        raise PermissionDenied
    return render(request, 'console/console_home.html')


@console_permission_required('project.change_activeproject')
def submitted_projects(request):
    """
    List of active submissions. Editors are assigned here.
    """
    user = request.user
    if request.method == 'POST' and 'assign_editor' in request.POST and user.has_perm('project.can_assign_editor'):
        assign_editor_form = forms.AssignEditorForm(request.POST)
        if assign_editor_form.is_valid():
            # Move this into project method
            project = ActiveProject.objects.get(id=assign_editor_form.cleaned_data['project'])
            project.assign_editor(assign_editor_form.cleaned_data['editor'])
            notification.assign_editor_notify(project)
            notification.editor_notify_new_project(project, user)
            messages.success(request, 'The editor has been assigned')
        else:
            for _, errors in assign_editor_form.errors.items():
                for error in errors:
                    messages.error(request, error)

    # Submitted projects
    projects = ActiveProject.objects.filter(submission_status__gt=SubmissionStatus.ARCHIVED).order_by(
        'submission_datetime')
    # Separate projects by submission status (exclude projects on hold)
    # Awaiting editor assignment
    assignment_projects = projects.filter(submission_status=SubmissionStatus.NEEDS_ASSIGNMENT, is_on_hold=False)
    # Awaiting reviewer assignment
    reviewer_assignment_projects = projects.filter(
        submission_status=SubmissionStatus.NEEDS_REVIEWER_ASSIGNMENT,
        is_on_hold=False)
    # Awaiting external review
    external_review_projects = projects.filter(
        submission_status=SubmissionStatus.NEEDS_EXTERNAL_REVIEW,
        is_on_hold=False)
    # Awaiting editor decision
    decision_projects = projects.filter(submission_status=SubmissionStatus.NEEDS_DECISION, is_on_hold=False)
    # Awaiting author revisions
    revision_projects = projects.filter(submission_status=SubmissionStatus.NEEDS_RESUBMISSION, is_on_hold=False)
    # Awaiting editor copyedit
    copyedit_projects = projects.filter(submission_status=SubmissionStatus.NEEDS_COPYEDIT, is_on_hold=False)
    # Awaiting author approval
    approval_projects = projects.filter(submission_status=SubmissionStatus.NEEDS_APPROVAL, is_on_hold=False)
    # Awaiting editor publish
    publish_projects = projects.filter(submission_status=SubmissionStatus.NEEDS_PUBLICATION, is_on_hold=False)
    # Projects on hold
    on_hold_projects = projects.filter(is_on_hold=True).exclude(
        submission_status=SubmissionStatus.ARCHIVED)

    assign_editor_form = forms.AssignEditorForm()

    # Time to check if the reminder email can be sent
    yesterday = timezone.now() + timezone.timedelta(days=-1)

    if request.method == "POST":
        try:
            if 'send_approval_reminder' in request.POST:
                pid = request.POST.get('send_approval_reminder', '')
                project = ActiveProject.objects.get(id=pid)
                notification.copyedit_complete_notify(request, project,
                                                      project.copyedit_logs.last(), reminder=True)
                project.latest_reminder = timezone.now()
                project.save()
                messages.success(request, 'The reminder email has been sent.')
            elif 'send_revision_reminder' in request.POST:
                pid = request.POST.get('send_revision_reminder', '')
                project = ActiveProject.objects.get(id=pid)
                notification.edit_decision_notify(request, project,
                                                  project.edit_logs.last(), reminder=True)
                project.latest_reminder = timezone.now()
                project.save()
                messages.success(request, 'The reminder email has been sent.')
        except (ValueError, ActiveProject.DoesNotExist):
            pass
    return render(request, 'console/submitted_projects.html',
                  {'assign_editor_form': assign_editor_form,
                   'assignment_projects': assignment_projects,
                   'reviewer_assignment_projects': reviewer_assignment_projects,
                   'external_review_projects': external_review_projects,
                   'decision_projects': decision_projects,
                   'revision_projects': revision_projects,
                   'copyedit_projects': copyedit_projects,
                   'approval_projects': approval_projects,
                   'publish_projects': publish_projects,
                   'on_hold_projects': on_hold_projects,
                   'yesterday': yesterday})


@console_permission_required('project.change_activeproject')
def editor_home(request):
    """
    List of submissions the editor is responsible for
    """
    projects = ActiveProject.objects.filter(editor=request.user).order_by(
        'submission_datetime')
    unread_editorial_message_projects = []
    for project in projects:
        project.unread_submission_message_count_for_user = project.unread_submission_message_count(request.user)
        if project.unread_submission_message_count_for_user:
            unread_editorial_message_projects.append(project)

    reviewer_access_requests = ReviewerAccessRequest.objects.filter(is_active=True)
    if not request.user.has_perm('project.can_assign_editor'):
        reviewer_access_requests = reviewer_access_requests.filter(project__editor=request.user)
    reviewer_access_requests = reviewer_access_requests.select_related(
        'project').order_by('request_datetime')

    # Awaiting reviewer assignment (exclude on hold)
    reviewer_assignment_projects = projects.filter(
        submission_status=SubmissionStatus.NEEDS_REVIEWER_ASSIGNMENT,
        is_on_hold=False)
    # Awaiting external review
    external_review_projects = projects.filter(
        submission_status=SubmissionStatus.NEEDS_EXTERNAL_REVIEW,
        is_on_hold=False)
    # Awaiting editor decision
    decision_projects = projects.filter(submission_status=SubmissionStatus.NEEDS_DECISION, is_on_hold=False)
    # Awaiting author revisions
    revision_projects = projects.filter(submission_status=SubmissionStatus.NEEDS_RESUBMISSION, is_on_hold=False)
    # Awaiting editor copyedit
    copyedit_projects = projects.filter(submission_status=SubmissionStatus.NEEDS_COPYEDIT, is_on_hold=False)
    # Awaiting author approval
    approval_projects = projects.filter(submission_status=SubmissionStatus.NEEDS_APPROVAL, is_on_hold=False)
    # Awaiting editor publish
    publish_projects = projects.filter(submission_status=SubmissionStatus.NEEDS_PUBLICATION, is_on_hold=False)
    # Projects on hold
    on_hold_projects = projects.filter(is_on_hold=True).exclude(
        submission_status=SubmissionStatus.ARCHIVED)

    # Time to check if the reminder email can be sent
    yesterday = timezone.now() + timezone.timedelta(days=-1)

    if request.method == "POST":
        try:
            if 'send_reminder' in request.POST:
                pid = request.POST.get('send_reminder', '')
                project = ActiveProject.objects.get(id=pid)
                notification.edit_decision_notify(request, project,
                                                  project.edit_logs.last(), reminder=True)
                project.latest_reminder = timezone.now()
                project.save()
                messages.success(request, 'The reminder email has been sent.')
        except (ValueError, ActiveProject.DoesNotExist):
            pass
    return render(request, 'console/editor_home.html',
                  {'reviewer_access_requests': reviewer_access_requests,
                   'unread_editorial_message_projects': unread_editorial_message_projects,
                   'reviewer_assignment_projects': reviewer_assignment_projects,
                   'external_review_projects': external_review_projects,
                   'decision_projects': decision_projects,
                   'revision_projects': revision_projects,
                   'copyedit_projects': copyedit_projects,
                   'approval_projects': approval_projects,
                   'publish_projects': publish_projects,
                   'on_hold_projects': on_hold_projects,
                   'yesterday': yesterday, 'editor_home': True})


@console_permission_required('project.change_activeproject')
def project_on_hold(request, project_slug):
    """
    Place a project on hold or remove it from hold.
    """
    if request.method != 'POST':
        raise Http404

    project = get_object_or_404(ActiveProject, slug=project_slug)
    user = request.user

    # Check permissions: admin or assigned editor
    if not (user.has_perm('project.can_assign_editor') or project.editor == user):
        messages.error(request, 'You do not have permission to change the on-hold status of this project.')
    elif 'place_on_hold' in request.POST:
        was_on_hold = project.is_on_hold
        project.place_on_hold()
        hold_message = request.POST.get('hold_message', '').strip()[:2000]
        if hold_message and not was_on_hold:
            HoldLog.objects.create(
                project=project,
                message=hold_message,
                created_by=user,
            )
            notification.project_on_hold_notify(request, project, hold_message, user)
            messages.success(
                request,
                f'Project "{project.title}" has been placed on hold and the authors have been notified.'
            )
        else:
            messages.success(request, f'Project "{project.title}" has been placed on hold.')
    elif 'remove_from_hold' in request.POST:
        old_deadline = project.revision_deadline
        if project.remove_from_hold():
            # The revision deadline was paused while the project was on hold
            new_deadline = date_format(timezone.localtime(project.revision_deadline))
            InternalNote.objects.create(
                project=project, created_by=user,
                content='Removed from hold. Revision deadline moved from {0} to {1}.'.format(
                    date_format(timezone.localtime(old_deadline)), new_deadline))
            notification.revision_deadline_changed_notify(request, project)
            messages.success(request, f'Project "{project.title}" has been removed from hold. Its revision '
                                      f'deadline has been moved to {new_deadline} and the authors have been notified.')
        else:
            messages.success(request, f'Project "{project.title}" has been removed from hold.')

    redirect_url = request.POST.get('redirect', '')
    if redirect_url:
        return HttpResponseRedirect(redirect_url)
    return redirect('submitted_projects')


def submission_info_redirect(request, project_slug):
    return redirect('submission_info', project_slug=project_slug)


def snapshot_files(metadata_snapshot):
    """Return a file manifest and whether it was truncated."""
    metadata_snapshot = metadata_snapshot or {}
    files = metadata_snapshot.get('files')
    if isinstance(files, dict):
        return files.get('entries', []), files.get('truncated', False)
    return None, False


def submission_file_changes(previous_files, current_files,
                            previous_truncated=False, current_truncated=False):
    """Compare two file manifests, avoiding false removals from capped data."""
    previous = {file_info['path']: file_info for file_info in previous_files}
    current = {file_info['path']: file_info for file_info in current_files}
    is_limited = previous_truncated or current_truncated
    shared_paths = current.keys() & previous.keys()
    return {
        # A capped manifest cannot establish that a path was added or removed.
        'added': [] if is_limited else sorted(current.keys() - previous.keys()),
        'removed': [] if is_limited else sorted(previous.keys() - current.keys()),
        'changed': sorted(
            path for path in shared_paths if current[path] != previous[path]
        ),
        'is_limited': is_limited,
    }


# Submission info actions that create, revoke or respond to requests for
# reviewer (anonymous access) links
REVIEWER_ACCESS_ACTIONS = (
    'generate_passphrase',
    'generate_passphrase_masked',
    'remove_passphrase',
    'grant_reviewer_access',
    'decline_reviewer_access',
)

ARCHIVABLE_SUBMISSION_STATUSES = (
    SubmissionStatus.NEEDS_RESUBMISSION,
    SubmissionStatus.NEEDS_COPYEDIT,
    SubmissionStatus.NEEDS_APPROVAL,
)


def can_manage_reviewer_access(user, project):
    """
    Whether the user may create or revoke a project's reviewer link, or
    grant or decline a request for one: the project's editor or a
    managing editor.
    """
    return user == project.editor or user.has_perm('project.can_assign_editor')


def can_reassign_editor(user, project):
    """Whether the user may assign a different handling editor."""
    return project.editor is not None and (
        user == project.editor or user.has_perm('project.can_assign_editor')
    )


def can_manage_revision_deadline(user, project):
    """
    Whether the user may extend a project's revision deadline, or reopen
    an archived project to the submission status it had when archived.
    """
    return user == project.editor or user.has_perm('project.can_archive_project')


def default_revision_deadline_date(project):
    """
    The date initially shown in the revision deadline form: the current
    deadline if it is in the future, otherwise the standard minor
    revision period from today.
    """
    if project.revision_deadline and project.revision_deadline > timezone.now():
        return timezone.localdate(project.revision_deadline)
    return timezone.localdate(project.default_revision_deadline(RevisionType.MINOR))


def submission_info_card_params(request,
                                project,
                                reassign_editor_form,
                                embargo_form,
                                internal_note_form,
                                bulk_download,
                                force_calculate,
                                revision_deadline_form=None):
    """
    Parameters used across submission_info_card.html pages, including:

    awaiting_authors.html
    copyedit_submission.html
    edit_submission.html
    publish_submission.html
    submission_info.html
    """
    authors, author_emails = project.get_author_info(include_emails=True)
    georestricted_affiliation_authors = (
        project.get_georestricted_affiliation_authors(authors=authors)
    )
    latest_version = project.core_project.latest_published_version()
    url_prefix = notification.get_url_prefix(request)
    bulk_url_prefix = notification.get_url_prefix(request, bulk_download=bulk_download)
    notes = project.internal_notes.all().order_by('-created_at')
    reviewer_invitations = project.reviewer_invitations.filter(
        is_active=True
    ).select_related('reviewer', 'review')
    if request.GET.get('tab') == 'conversation':
        project.mark_submission_messages_read(request.user)

    upload_agreement = getattr(project.submitting_author(), 'upload_agreement', None)

    edit_logs = project.edit_log_history()
    copyedit_logs = project.copyedit_log_history()
    hold_logs = project.hold_log_history()
    metadata_edit_logs = [
        edit_log for edit_log in edit_logs
        if (edit_log.metadata_snapshot or {}).get('sections')
    ]
    previous_files = None
    previous_files_truncated = False
    for edit_log in metadata_edit_logs:
        files, files_truncated = snapshot_files(edit_log.metadata_snapshot)
        if files is None:
            continue

        if previous_files is not None:
            edit_log.file_changes = submission_file_changes(
                previous_files, files, previous_files_truncated, files_truncated)
        previous_files = files
        previous_files_truncated = files_truncated

    anonymous = project.anonymous.first()
    pending_reviewer_access_request = (
        project.revieweraccessrequests.filter(is_active=True).select_related('requester').first()
    )

    return {
        'project': project,
        'authors': authors,
        'georestricted_affiliation_authors': georestricted_affiliation_authors,
        'georestricted_affiliation_author_names': ', '.join(
            author.get_full_name()
            for author in georestricted_affiliation_authors
        ),
        'author_emails': author_emails,
        'storage_info': project.get_storage_info(force_calculate=force_calculate),
        'edit_logs': edit_logs,
        'timeline_events': submission_timeline_events(
            project, edit_logs, copyedit_logs, hold_logs,
        ),
        'current_hold_log': current_hold_log(project),
        'metadata_edit_logs': metadata_edit_logs,
        'latest_version': latest_version,
        'url_prefix': url_prefix,
        'bulk_url_prefix': bulk_url_prefix,
        'reassign_editor_form': reassign_editor_form,
        'embargo_form': embargo_form,
        'notes': notes,
        'internal_note_form': internal_note_form,
        'reviewer_invitations': reviewer_invitations,
        'conversation_messages': project.submission_messages.select_related('sender'),
        'conversation_form': project_forms.SubmissionMessageForm(
            recipient_label='project authors'),
        'author_email_log_form': project_forms.LogAuthorEmailForm(project),
        'conversation_action_url': reverse('submission_info', args=(project.slug,)) + '?tab=conversation',
        'conversation_is_author_view': False,
        'active_console_tab': request.GET.get('tab'),
        'unread_submission_message_count': project.unread_submission_message_count(request.user),
        'upload_agreement': upload_agreement,
        'deposit_terms_acceptances': DepositTermsAcceptance.for_project(project),
        'deposit_terms_enabled': deposit_terms_enabled(),
        'anonymous': anonymous,
        'anonymous_url': anonymous.url if anonymous else '',
        'hide_authors': anonymous.hide_authors if anonymous else False,
        'pending_reviewer_access_request': pending_reviewer_access_request,
        'can_manage_reviewer_access': can_manage_reviewer_access(request.user, project),
        'can_reassign_editor': can_reassign_editor(request.user, project),
        'can_manage_revision_deadline': can_manage_revision_deadline(request.user, project),
        'reopen_requires_revision_deadline': (
            project.reopen_status() == SubmissionStatus.NEEDS_RESUBMISSION
        ),
        'reopen_status_label': ActiveProject.SUBMISSION_STATUS_LABELS[
            project.reopen_status()
        ].rstrip('.'),
        'archivable_submission_statuses': ARCHIVABLE_SUBMISSION_STATUSES,
        'revision_deadline_form': revision_deadline_form or forms.RevisionDeadlineForm(
            initial={'revision_deadline': default_revision_deadline_date(project)}),
        'revision_reminder_days': settings.REVISION_REMINDER_DAYS,
    }


@console_permission_required('project.change_activeproject')
def deposit_terms_version(request, version_id):
    """
    Show a stored copy of the deposit terms, as agreed to by authors.
    """
    version = get_object_or_404(DepositTermsVersion, id=version_id)
    return render(request, 'console/deposit_terms_version.html', {
        'version': version,
        'acceptance_count': version.acceptances.count(),
    })


@console_permission_required('project.change_activeproject')
def submission_info(request, project_slug):
    """
    View information about a project under submission
    """
    project = get_object_or_404(ActiveProject, slug=project_slug)

    user = request.user
    copyedit_logs = project.copyedit_log_history()

    data = request.POST or None
    reassign_editor_form = forms.ReassignEditorForm(project=project, data=data)
    internal_note_form = forms.InternalNoteForm(data)
    conversation_form = project_forms.SubmissionMessageForm(
        recipient_label='project authors')
    author_email_log_form = project_forms.LogAuthorEmailForm(project)
    embargo_form = forms.EmbargoFilesDaysForm()
    passphrase = ''

    if (
        any(action in request.POST for action in REVIEWER_ACCESS_ACTIONS)
        and not can_manage_reviewer_access(user, project)
    ):
        messages.error(request, 'Only the project editor or a managing editor can create, revoke or '
                                'respond to requests for reviewer links.')
    elif 'send_submission_message' in request.POST:
        conversation_form = project_forms.SubmissionMessageForm(
            request.POST, recipient_label='project authors')
        if not project.can_receive_submission_messages():
            messages.error(request, 'Messages can only be sent while the project is under submission.')
        elif conversation_form.is_valid():
            submission_message = conversation_form.save(commit=False)
            submission_message.project = project
            submission_message.sender = user
            submission_message.recorded_by = user
            submission_message.sender_role = SubmissionMessage.SenderRole.EDITORIAL
            with transaction.atomic():
                submission_message.save()
                notification.submission_message_notify(request, submission_message)
            messages.success(request, 'Your message has been sent to the project authors.')
            return redirect(f'{request.path}?tab=conversation')
        else:
            messages.error(request, 'Please enter a message before sending it.')
    elif 'log_author_email' in request.POST:
        author_email_log_form = project_forms.LogAuthorEmailForm(project, request.POST)
        if not project.can_receive_submission_messages():
            messages.error(request, 'Correspondence can only be logged while the project is under submission.')
        elif author_email_log_form.is_valid():
            author = author_email_log_form.cleaned_data['author']
            SubmissionMessage.objects.create(
                project=project,
                sender=author.user,
                sender_role=SubmissionMessage.SenderRole.AUTHOR,
                sent_at=author_email_log_form.cleaned_data['sent_at'],
                content=author_email_log_form.cleaned_data['content'],
                source=SubmissionMessage.Source.EMAIL,
                recorded_by=user,
            )
            messages.success(request, 'The author email has been added to the editorial conversation.')
            return redirect(f'{request.path}?tab=conversation')
        else:
            messages.error(request, 'Please correct the email log fields below.')
    elif 'generate_passphrase' in request.POST and not project.submission_status == SubmissionStatus.ARCHIVED:
        _, passphrase = project.generate_anonymous_access(hide_authors=False)
    elif 'generate_passphrase_masked' in request.POST and not project.submission_status == SubmissionStatus.ARCHIVED:
        _, passphrase = project.generate_anonymous_access(hide_authors=True)
    elif 'remove_passphrase' in request.POST:
        project.anonymous.all().delete()
        passphrase = 'revoked'
    elif 'grant_reviewer_access' in request.POST or 'decline_reviewer_access' in request.POST:
        access_request = get_object_or_404(
            ReviewerAccessRequest, project=project, id=request.POST.get('access_request_id'))
        response_message = request.POST.get('response_message', '').strip()[:2000]
        granting = 'grant_reviewer_access' in request.POST
        if not access_request.is_active:
            messages.error(request, 'This reviewer access request has already been answered or withdrawn.')
        elif granting and project.submission_status == SubmissionStatus.ARCHIVED:
            messages.error(request, 'Reviewer access cannot be granted for an archived project.')
        elif not granting and not response_message:
            messages.error(request, 'Please give the authors a reason for declining the request.')
        else:
            access_url = None
            if granting:
                hide_authors = request.POST.get('link_type') == 'masked'
                anonymous_url, passphrase = project.generate_anonymous_access(hide_authors=hide_authors)
                access_url = notification.get_url_prefix(request) + reverse('anonymous_login', args=(anonymous_url,))
            access_request.response = granting
            access_request.response_message = response_message
            access_request.responder = user
            access_request.response_datetime = timezone.now()
            access_request.is_active = False
            access_request.save()
            notification.reviewer_access_response_notify(request, access_request, access_url, passphrase)
            if granting:
                messages.success(request, 'A reviewer link was created and emailed to {0}.'.format(
                    access_request.requester.email))
            else:
                messages.success(request, 'The request was declined and {0} has been told.'.format(
                    access_request.requester.email))
    elif (
        'reassign_editor' in request.POST
        and can_reassign_editor(user, project)
        and not project.submission_status == SubmissionStatus.ARCHIVED
    ):
        if reassign_editor_form.is_valid():
            previous_editor = project.editor
            project.reassign_editor(reassign_editor_form.cleaned_data['editor'])
            notification.editor_reassigned_notify(project, user, previous_editor)
            messages.success(request, 'The editor has been reassigned')
            LOGGER.info("The editor for the project {0} has been reassigned from "
                        "{1} to {2} by {3}".format(
                            project, previous_editor, project.editor, user))
        else:
            messages.error(request, 'Invalid submission. See errors below.')
    elif (
        'embargo_files' in request.POST
        and user == project.editor
        and not project.submission_status == SubmissionStatus.ARCHIVED
    ):
        embargo_form = forms.EmbargoFilesDaysForm(data=request.POST)
        if settings.SYSTEM_MAINTENANCE_NO_UPLOAD:
            raise ServiceUnavailable()
        elif embargo_form.is_valid():
            days = embargo_form.cleaned_data['embargo_files_days']
            if days == 0:
                project.embargo_files_days = None
            else:
                project.embargo_files_days = days
            project.save()
            messages.success(request, f"An embargo was set for {project.embargo_files_days} day(s)")
    if 'add_internal_note' in request.POST:
        if internal_note_form.is_valid():
            note = internal_note_form.save(commit=False)
            note.project = project
            note.created_by = request.user
            note.save()
            messages.success(request, "Note added.")
            internal_note_form = forms.InternalNoteForm()
            return redirect(f'{request.path}?tab=notes')
    if 'delete_internal_note' in request.POST:
        note_id = request.POST['note_id']
        note = get_object_or_404(InternalNote, pk=note_id, project=project)
        if note.created_by == request.user:
            note.delete()
            messages.success(request, "Note deleted.")
        else:
            messages.error(request, "You are not authorized to delete this note.")
        return redirect(f'{request.path}?tab=notes')
    revision_deadline_form = None
    if ('reopen_project' in request.POST
            and project.reopen_status() != SubmissionStatus.NEEDS_RESUBMISSION):
        if not can_manage_revision_deadline(user, project):
            messages.error(request, 'Only the project editor or a managing editor can change the revision deadline.')
        elif not project.is_reopenable():
            messages.error(request, 'This project cannot be reopened.')
        else:
            archive_reason = project.get_archive_reason_display()
            restored_status = project.reopen()
            restored_status_label = ActiveProject.SUBMISSION_STATUS_LABELS[restored_status].rstrip('.')
            if restored_status == SubmissionStatus.NEEDS_APPROVAL:
                notification.copyedit_complete_notify(
                    request, project, project.copyedit_logs.last(), reopened=True)
            InternalNote.objects.create(
                project=project,
                created_by=user,
                content='Reopened to {0} (archived: {1}).'.format(
                    restored_status_label.lower(), archive_reason),
            )
            messages.success(request, 'The project has been reopened to {0}.'.format(
                restored_status_label.lower()))
            return redirect(request.path)

    if (
        'extend_revision_deadline' in request.POST
        or (
            'reopen_project' in request.POST
            and project.reopen_status() == SubmissionStatus.NEEDS_RESUBMISSION
        )
    ):
        reopening = 'reopen_project' in request.POST
        if not can_manage_revision_deadline(user, project):
            messages.error(request, 'Only the project editor or a managing editor can change the revision deadline.')
        elif reopening and not project.is_reopenable():
            messages.error(request, 'This project cannot be reopened.')
        elif not reopening and project.submission_status != SubmissionStatus.NEEDS_RESUBMISSION:
            messages.error(request, 'Only projects awaiting author revisions have a revision deadline.')
        else:
            revision_deadline_form = forms.RevisionDeadlineForm(data=request.POST)
            if revision_deadline_form.is_valid():
                deadline = revision_deadline_form.deadline_datetime()
                if reopening:
                    note = 'Reopened for revisions (archived: {0}). Revision deadline set to {1}.'.format(
                        project.get_archive_reason_display(), date_format(timezone.localtime(deadline)))
                    project.reopen(deadline)
                else:
                    old_deadline = project.revision_deadline
                    note = 'Revision deadline changed from {0} to {1}.'.format(
                        date_format(timezone.localtime(old_deadline)) if old_deadline else 'none',
                        date_format(timezone.localtime(deadline)))
                    project.extend_revision_deadline(deadline)
                InternalNote.objects.create(project=project, created_by=user, content=note)
                notification.revision_deadline_changed_notify(request, project, reopened=reopening)
                if reopening:
                    messages.success(request, 'The project has been reopened for revisions and the authors '
                                              'have been notified.')
                else:
                    messages.success(request, 'The revision deadline has been changed and the authors '
                                              'have been notified.')
                return redirect(f'{request.path}?tab=revision-deadline')
            messages.error(request, 'Invalid deadline. See the Revision Deadline tab.')

    if 'archive_project' in request.POST:
        if user != project.editor and not user.has_perm('project.can_archive_project'):
            messages.error(request, 'Only the project editor or a managing editor can archive a project.')
            return redirect(f'{request.path}?tab=archive')

        if project.submission_status not in ARCHIVABLE_SUBMISSION_STATUSES:
            messages.error(
                request,
                'Only projects awaiting author revisions, copyedit, or author approval '
                'can be archived.'
            )
            return redirect(f'{request.path}?tab=archive')

        archive_reason_text = request.POST.get('archive_reason', '').strip()
        send_email = request.POST.get('send_email', False)

        try:
            project.archive(
                archive_reason=ArchiveReason.ARCHIVED_BY_EDITOR,
                archive_reason_text=archive_reason_text)
        except ArchiveConflictError:
            messages.error(request, 'The project changed before it could be archived. Please try again.')
            return redirect(f'{request.path}?tab=archive')

        if send_email:
            archive_notify(request, project, archive_reason_text)

        messages.success(request, f'Project "{project.title}" has been archived successfully.')
        return redirect('submitted_projects')

    return render(request, 'console/submission_info.html',
                  {**submission_info_card_params(
                   request,
                   project,
                   reassign_editor_form,
                   embargo_form,
                   internal_note_form,
                   bulk_download=True,
                   force_calculate=False,
                   revision_deadline_form=revision_deadline_form,
                   ),
                   'copyedit_logs': copyedit_logs,
                   'passphrase': passphrase,
                   'conversation_form': conversation_form,
                   'author_email_log_form': author_email_log_form,
                   }
                  )


@handling_editor
def edit_submission(request, project_slug, *args, **kwargs):
    """
    Page to respond to a particular submission, as an editor.

    TODO: the way this page is implemented is muddled. fix it.
    Submitting forms returns the user to /info/
    """
    project = kwargs['project']

    try:
        edit_log = project.edit_logs.get(decision_datetime__isnull=True)
    except EditLog.DoesNotExist:
        return redirect('editor_home')

    reassign_editor_form = forms.ReassignEditorForm(project=project)
    embargo_form = forms.EmbargoFilesDaysForm()
    internal_note_form = forms.InternalNoteForm()

    # The user must be the editor
    if project.submission_status not in [SubmissionStatus.NEEDS_DECISION, SubmissionStatus.NEEDS_RESUBMISSION]:
        return redirect('editor_home')

    if request.method == 'POST':
        edit_submission_form = forms.EditSubmissionForm(
            resource_type=project.resource_type, instance=edit_log,
            data=request.POST)
        if edit_submission_form.is_valid():
            # This processes the resulting decision
            try:
                edit_log = edit_submission_form.save()
            except ArchiveConflictError:
                messages.error(request, 'The project changed before the decision could be recorded. Please try again.')
                return redirect(request.path)
            # Set the display labels for the quality assurance results
            edit_log.set_quality_assurance_results()
            # The original object will be deleted if the decision is reject
            if edit_log.decision == 0:
                project = ActiveProject.objects.get(slug=project_slug,
                                                    submission_status=SubmissionStatus.ARCHIVED)
            else:
                # Pick up the changes made by the form, such as the revision deadline
                project.refresh_from_db()
            # Notify the authors
            notification.edit_decision_notify(request, project, edit_log)
            return render(request, 'console/edit_complete.html',
                          {'decision': edit_log.decision, 'editor_home': True,
                           'project': project, 'edit_log': edit_log})
        messages.error(request, 'Invalid response. See form below.')
    else:
        edit_submission_form = forms.EditSubmissionForm(
            resource_type=project.resource_type, instance=edit_log)

    return render(request,
                  'console/edit_submission.html',
                  {**submission_info_card_params(
                   request,
                   project,
                   reassign_editor_form,
                   embargo_form,
                   internal_note_form,
                   bulk_download=True,
                   force_calculate=False
                   ),
                   'edit_submission_form': edit_submission_form,
                   'editor_home': True,
                   }
                  )


@handling_editor
def copyedit_submission(request, project_slug, *args, **kwargs):
    """
    Page to copyedit the submission

    TODO: the way this page is implemented is muddled. fix it.
    Submitting forms returns the user to /info/
    """
    project = kwargs['project']
    if project.submission_status != SubmissionStatus.NEEDS_COPYEDIT:
        return redirect('editor_home')

    author_edit_url = '{}#author-edit'.format(
        reverse('copyedit_submission', kwargs={'project_slug': project.slug})
    )

    EditorAffiliationFormSet, editor_affiliation_formsets = (
        _build_editor_affiliation_formsets(project)
    )
    open_modal_author_id = None

    copyedit_log = project.copyedit_logs.get(complete_datetime=None)
    reassign_editor_form = forms.ReassignEditorForm(project=project)
    embargo_form = forms.EmbargoFilesDaysForm()
    internal_note_form = forms.InternalNoteForm()
    author_order_form = forms.AuthorOrderForm(project=project)
    corresponding_author_form = project_forms.CorrespondingAuthorForm(project=project)
    corresponding_author = project.authors.filter(
        is_corresponding=True).select_related('user').first()
    if corresponding_author:
        corresponding_email_form = AssociatedEmailChoiceForm(
            user=corresponding_author.user,
            selection_type='corresponding',
            author=corresponding_author
        )
    else:
        corresponding_email_form = None

    # Metadata forms and formsets
    ReferenceFormSet = project_forms.reference_formset_factory()
    TopicFormSet = generic_inlineformset_factory(Topic,
                                                 fields=('description',), extra=0,
                                                 max_num=project_forms.TopicFormSet.max_forms,
                                                 can_delete=False,
                                                 formset=project_forms.TopicFormSet, validate_max=True)
    PublicationFormSet = generic_inlineformset_factory(Publication,
                                                       form=project_forms.PublicationForm,
                                                       fields=('citation', 'url'), extra=0,
                                                       max_num=project_forms.PublicationFormSet.max_forms,
                                                       can_delete=False,
                                                       formset=project_forms.PublicationFormSet, validate_max=True)

    description_form = project_forms.ContentForm(instance=project)
    ethics_form = project_forms.EthicsForm(instance=project)

    access_policy = request.GET.get('accessPolicy')
    if access_policy:
        access_form = project_forms.AccessMetadataForm(instance=project, access_policy=int(access_policy))
    else:
        access_form = project_forms.AccessMetadataForm(instance=project)

    discovery_form = project_forms.DiscoveryForm(resource_type=project.resource_type.id,
                                                 instance=project)
    description_form_saved = False
    reference_formset = ReferenceFormSet(instance=project)
    publication_formset = PublicationFormSet(instance=project)
    topic_formset = TopicFormSet(instance=project)
    FundingFormSet = project_forms.funding_formset_factory()
    funding_formset = FundingFormSet(instance=project)

    copyedit_form = forms.CopyeditForm(instance=copyedit_log)

    if request.method == 'POST':
        if 'edit_content' in request.POST:
            description_form = project_forms.ContentForm(
                data=request.POST,
                instance=project,
            )
            ethics_form = project_forms.EthicsForm(data=request.POST, instance=project)
            access_form = project_forms.AccessMetadataForm(data=request.POST,
                                                           instance=project)
            discovery_form = project_forms.DiscoveryForm(
                resource_type=project.resource_type, data=request.POST,
                instance=project)
            reference_formset = ReferenceFormSet(data=request.POST,
                                                 instance=project)
            publication_formset = PublicationFormSet(request.POST,
                                                     instance=project)
            topic_formset = TopicFormSet(request.POST, instance=project)
            funding_formset = FundingFormSet(request.POST, instance=project)
            all_valid = all([
                description_form.is_valid(),
                access_form.is_valid(),
                ethics_form.is_valid(),
                reference_formset.is_valid(),
                publication_formset.is_valid(),
                topic_formset.is_valid(),
                funding_formset.is_valid(),
                discovery_form.is_valid(),
            ])
            if all_valid:
                description_form.save()
                ethics_form.save()
                access_form.save()
                discovery_form.save()
                reference_formset.save()
                publication_formset.save()
                topic_formset.save()
                funding_formset.save()
                messages.success(request,
                                 'The project metadata has been updated.')
                description_form_saved = True
                description_form = project_forms.ContentForm(instance=project)
                ethics_form = project_forms.EthicsForm(instance=project)
                # Reload formsets
                reference_formset = ReferenceFormSet(instance=project)
                publication_formset = PublicationFormSet(instance=project)
                topic_formset = TopicFormSet(instance=project)
                funding_formset = FundingFormSet(instance=project)
            else:
                messages.error(request,
                               'Invalid submission. See errors below.')
        elif 'complete_copyedit' in request.POST:
            copyedit_form = forms.CopyeditForm(request.POST,
                                               instance=copyedit_log)
            if copyedit_form.is_valid():
                copyedit_log = copyedit_form.save()
                notification.copyedit_complete_notify(request, project,
                                                      copyedit_log)
                return render(request, 'console/copyedit_complete.html',
                              {'project': project, 'copyedit_log': copyedit_log,
                               'editor_home': True})
            else:
                messages.error(request, 'Invalid submission. See errors below.')
        elif 'edit_author_affiliation' in request.POST:
            try:
                author_id = int(request.POST['edit_author_affiliation'])
            except (TypeError, ValueError):
                raise Http404()
            target_author = get_object_or_404(project.authors, pk=author_id)
            prefix = f'aff_{author_id}'
            formset = EditorAffiliationFormSet(
                data=request.POST, instance=target_author, prefix=prefix
            )
            if formset.is_valid():
                formset.save()
                messages.success(request, f'Affiliations updated for {target_author.user}.')
                return redirect(author_edit_url)
            else:
                messages.error(request, 'Invalid affiliation data. See errors below.')
                # Keep the bound formset so errors render inside the reopened modal
                editor_affiliation_formsets[author_id] = formset
                open_modal_author_id = author_id
        elif 'corresponding_author' in request.POST:
            corresponding_author_form = project_forms.CorrespondingAuthorForm(
                project=project, data=request.POST)
            if corresponding_author_form.is_valid():
                old_corresponding_author = project.corresponding_author()
                corresponding_author_form.update_corresponder()
                # Editor-only: auto-set corresponding email to the new
                # corresponding author's primary email to avoid a validation
                # error when no email has been explicitly chosen yet
                new_corresponding_author = corresponding_author_form.cleaned_data['author']
                if old_corresponding_author != new_corresponding_author:
                    primary_email = new_corresponding_author.user.associated_emails.filter(
                        is_primary_email=True, is_verified=True).first()
                    if primary_email:
                        new_corresponding_author.corresponding_email = primary_email
                        new_corresponding_author.save()
                messages.success(request, 'The corresponding author has been updated.')
                return redirect(author_edit_url)
            else:
                messages.error(request, 'Update unsuccessful. See form for errors.')
        elif 'save_author_order' in request.POST:
            author_order_form = forms.AuthorOrderForm(
                project=project, data=request.POST)
            if not author_order_form.is_valid():
                messages.error(
                    request,
                    'The author order is no longer valid. Please review the author list and try again.'
                )
                return redirect(author_edit_url)

            author_ids = author_order_form.cleaned_data['author_order']
            # Move existing values out of the target range before assigning the
            # requested sequence, preserving the unique display_order constraint.
            with transaction.atomic():
                project.authors.update(
                    display_order=F('display_order') + len(author_ids))
                for display_order, author_id in enumerate(author_ids, start=1):
                    project.authors.filter(pk=author_id).update(
                        display_order=display_order)
            messages.success(request, 'The author order has been updated.')
            return redirect(author_edit_url)
        elif 'corresponding_email' in request.POST:
            corresponding_author = project.authors.filter(
                is_corresponding=True).select_related('user').first()
            if corresponding_author:
                corresponding_email_form = AssociatedEmailChoiceForm(
                    user=corresponding_author.user,
                    selection_type='corresponding',
                    author=corresponding_author,
                    data=request.POST
                )
                if corresponding_email_form.is_valid():
                    corresponding_author.corresponding_email = (
                        corresponding_email_form.cleaned_data['associated_email']
                    )
                    corresponding_author.save()
                    messages.success(request, 'The corresponding email has been updated.')
                    return redirect(author_edit_url)
                else:
                    messages.error(request, 'Submission unsuccessful. See form for errors.')
        else:
            # process the file manipulation post
            subdir = process_files_post(request, project)

    if 'subdir' not in vars():
        subdir = ''

    copyedit_logs = project.copyedit_log_history()

    (
        display_files,
        display_dirs,
        dir_breadcrumbs,
        _,
        file_error
    ) = get_project_file_info(project=project, subdir=subdir)

    (upload_files_form, create_folder_form, rename_item_form,
     move_items_form, delete_items_form) = get_file_forms(
         project=project, subdir=subdir, display_dirs=display_dirs)

    edit_url = reverse('edit_content_item', args=[project.slug])

    response = render(
        request,
        'console/copyedit_submission.html',
        {**submission_info_card_params(
         request,
         project,
         reassign_editor_form,
         embargo_form,
         internal_note_form,
         bulk_download=False,
         force_calculate=True,
         ),
         'description_form': description_form,
         'ethics_form': ethics_form,
         'individual_size_limit': readable_size(ActiveProject.INDIVIDUAL_FILE_SIZE_LIMIT),
         'access_form': access_form,
         'reference_formset': reference_formset,
         'publication_formset': publication_formset,
         'topic_formset': topic_formset, 'funding_formset': funding_formset,
         'storage_type': settings.STORAGE_TYPE,
         'upload_files_form': upload_files_form,
         'create_folder_form': create_folder_form,
         'rename_item_form': rename_item_form,
         'move_items_form': move_items_form,
         'delete_items_form': delete_items_form,
         'subdir': subdir,
         'display_files': display_files,
         'display_dirs': display_dirs,
         'dir_breadcrumbs': dir_breadcrumbs,
         'file_error': file_error,
         'editor_home': True,
         'is_editor': True,
         'files_editable': True,
         'can_upload_files': project.can_upload_files(request.user),
         'copyedit_form': copyedit_form,
         'copyedit_logs': copyedit_logs,
         'add_item_url': edit_url,
         'remove_item_url': edit_url,
         'discovery_form': discovery_form,
         'editor_affiliation_formsets': editor_affiliation_formsets,
         'open_modal_author_id': open_modal_author_id,
         'author_order_form': author_order_form,
         'corresponding_author_form': corresponding_author_form,
         'corresponding_email_form': corresponding_email_form,
         },
    )
    if description_form_saved:
        set_saved_fields_cookie(description_form, request.path, response)
    return response


def _build_editor_affiliation_formsets(project):
    EditorAffiliationFormSet = inlineformset_factory(
        parent_model=Author,
        model=Affiliation,
        form=project_forms.AffiliationForm,
        extra=1,
        max_num=Affiliation.MAX_AFFILIATIONS,
        min_num=1,
        can_delete=True,
        validate_max=True,
        validate_min=True,
        formset=project_forms.AffiliationFormSet,
    )
    authors_qs = project.authors.select_related('user').order_by('display_order')
    return (
        EditorAffiliationFormSet,
        {a.pk: EditorAffiliationFormSet(instance=a, prefix=f'aff_{a.pk}')
         for a in authors_qs},
    )


@handling_editor
def awaiting_authors(request, project_slug, *args, **kwargs):
    """
    View the authors who have and have not approved the project for
    publication.

    Also the page to reopen the project for copyediting.
    """
    project = kwargs['project']

    if project.submission_status != SubmissionStatus.NEEDS_APPROVAL:
        return redirect('editor_home')

    copyedit_logs = project.copyedit_log_history()
    authors = project.authors.all().order_by('display_order')

    outstanding_emails = ';'.join([a.user.email for a in authors.filter(
        approval_datetime=None)])
    reassign_editor_form = forms.ReassignEditorForm(project=project)
    embargo_form = forms.EmbargoFilesDaysForm()
    internal_note_form = forms.InternalNoteForm()

    if request.method == 'POST':
        if 'send_reminder' in request.POST:
            notification.copyedit_complete_notify(request, project,
                                                  project.copyedit_logs.last(), reminder=True)
            messages.success(request, 'The reminder email has been sent.')
            project.latest_reminder = timezone.now()
            project.save()

    yesterday = timezone.now() + timezone.timedelta(days=-1)

    return render(request,
                  'console/awaiting_authors.html',
                  {**submission_info_card_params(
                   request,
                   project,
                   reassign_editor_form,
                   embargo_form,
                   internal_note_form,
                   bulk_download=True,
                   force_calculate=False,
                   ),
                   'copyedit_logs': copyedit_logs,
                   'outstanding_emails': outstanding_emails,
                   'yesterday': yesterday,
                   'editor_home': True,
                   'reassign_editor_form': reassign_editor_form})


@handling_editor
def reopen_copyedit(request, project_slug, *args, **kwargs):
    """
    Re-open a project for another round of copyediting.
    """
    project = kwargs['project']

    if project.submission_status not in (
        SubmissionStatus.NEEDS_APPROVAL,
        SubmissionStatus.NEEDS_PUBLICATION,
    ):
        return redirect('submission_info', project_slug=project_slug)

    if request.method == 'POST':
        if 'reopen_copyedit' in request.POST:
            project.reopen_copyedit()
            notification.reopen_copyedit_notify(request, project)
            return render(request, 'console/reopen_copyedit_complete.html',
                          {'project': project})

    return redirect('submission_info', project_slug=project_slug)


@handling_editor
def publish_slug_available(request, project_slug, *args, **kwargs):
    """
    Return whether a slug is available to use to publish an active
    project.

    """
    desired_slug = request.GET['desired_slug']
    # Slug belongs to this project
    if desired_slug in kwargs['project'].reserved_slugs():
        result = True
    # Check if any project has claimed it
    else:
        result = not exists_project_slug(desired_slug)

    return JsonResponse({'available': result})


@handling_editor
def publish_submission(request, project_slug, *args, **kwargs):
    """
    Page to publish the submission
    """
    project = kwargs['project']

    if project.submission_status != SubmissionStatus.NEEDS_PUBLICATION:
        return redirect('editor_home')
    if settings.SYSTEM_MAINTENANCE_NO_UPLOAD:
        raise ServiceUnavailable()

    reassign_editor_form = forms.ReassignEditorForm(project=project)
    embargo_form = forms.EmbargoFilesDaysForm()
    internal_note_form = forms.InternalNoteForm()

    copyedit_logs = project.copyedit_log_history()

    if request.method == 'POST' and 'cancel_scheduled_publication' in request.POST:
        if project.scheduled_publish_datetime:
            project.cancel_scheduled_publication()
            messages.success(request, 'The scheduled publication has been cancelled.')
        return redirect('publish_submission', project_slug=project.slug)

    publish_form = None
    if request.method == 'POST':
        publish_form = forms.PublishForm(project=project, data=request.POST)
        if project.is_publishable() and publish_form.is_valid():

            project.georestricted = publish_form.cleaned_data['georestricted']
            project.save(update_fields=['georestricted'])

            if project.is_new_version:
                slug = project.get_previous_slug()
            else:
                slug = publish_form.cleaned_data['slug']
            make_zip = int(publish_form.cleaned_data['make_zip'])
            publish_datetime = publish_form.cleaned_data['publish_datetime']

            if publish_datetime:
                project.schedule_publication(publish_datetime, slug=slug, make_zip=make_zip)
                notification.scheduled_publish_notify(
                    request, project, publish_datetime, slug=slug or project.slug)
                messages.success(
                    request,
                    'The project will be published at {} ({}).'.format(
                        date_format(timezone.localtime(publish_datetime), 'DATETIME_FORMAT'),
                        timezone.get_current_timezone_name()))
                return redirect('publish_submission', project_slug=project.slug)

            published_project = utility.publish_active_project(
                project, slug=slug, make_zip=make_zip, request=request)

            return render(
                request,
                'console/publish_complete.html',
                {'published_project': published_project, 'editor_home': True},
            )

    publishable = project.is_publishable()
    if publish_form is None:
        publish_form = forms.PublishForm(project=project)
    tasks = [task for task, read_only in get_associated_tasks(project)]

    return render(request,
                  'console/publish_submission.html',
                  {**submission_info_card_params(
                   request,
                   project,
                   reassign_editor_form,
                   embargo_form,
                   internal_note_form,
                   bulk_download=True,
                   force_calculate=True
                   ),
                   'publishable': publishable,
                   'tasks': tasks,
                   'copyedit_logs': copyedit_logs,
                   'publish_form': publish_form,
                   'max_slug_length': MAX_PROJECT_SLUG_LENGTH,
                   'editor_home': True,
                   }
                  )


@handling_editor
def update_submission_checksums(request, project_slug, project, **kwargs):
    """
    Form handler to refresh checksums and storage information.

    In normal circumstances, the project checksum file should be
    generated automatically after the editor completes copyediting.
    In rare cases where this doesn't happen (for old projects that
    were copyedited before this was implemented, or if the task fails
    for some reason), the project's handling editor can re-trigger the
    task manually.
    """
    if request.method == 'POST':
        if any(get_associated_tasks(project)):
            messages.error(request, 'Project has tasks pending.')
        else:
            project_tasks.prepare_active_project_files(
                project_id=project.id,
                verbose_name='Prepare project files: {}'.format(project.slug),
                creator=request.user,
            )
            messages.success(request, 'Project checksum task has been scheduled.')

    url = request.POST.get('redirect', reverse('submission_info', args=[project_slug]))
    return HttpResponseRedirect(url)


@console_permission_required('project.change_storagerequest')
def process_storage_response(request, storage_response_formset):
    """
    Implement the response to a storage request.
    Helper function to view: storage_requests.
    """
    storage_request_id = int(request.POST['storage_response'])

    for storage_response_form in storage_response_formset:
        # Only process the response that was submitted
        if storage_response_form.instance.id == storage_request_id:
            if storage_response_form.is_valid() and storage_response_form.instance.is_active:
                storage_request = storage_response_form.instance
                storage_request.responder = request.user
                storage_request.response_datetime = timezone.now()
                storage_request.is_active = False
                storage_request.save()

                if storage_request.response:
                    core_project = storage_request.project.core_project
                    core_project.storage_allowance = storage_request.request_allowance * 1024 ** 3
                    core_project.save()

                notification.storage_response_notify(storage_request)
                messages.success(request,
                                 (f"The storage request has been "
                                  f"{notification.RESPONSE_ACTIONS[storage_request.response]}"))


@console_permission_required('project.change_storagerequest')
def storage_requests(request):
    """
    Page for listing and responding to project storage requests
    """
    StorageResponseFormSet = modelformset_factory(StorageRequest,
                                                  fields=('response', 'response_message'),
                                                  widgets={'response': Select(choices=forms.RESPONSE_CHOICES),
                                                           'response_message': Textarea()}, extra=0)

    if request.method == 'POST':
        storage_response_formset = StorageResponseFormSet(request.POST,
                                                          queryset=StorageRequest.objects.filter(is_active=True))
        process_storage_response(request, storage_response_formset)

    storage_response_formset = StorageResponseFormSet(
        queryset=StorageRequest.objects.filter(is_active=True))

    return render(request, 'console/storage_requests.html',
                  {'storage_response_formset': storage_response_formset})


@console_permission_required('project.change_activeproject')
def unsubmitted_projects(request):
    """
    List of unsubmitted projects
    """
    projects = ActiveProject.objects.filter(submission_status=SubmissionStatus.UNSUBMITTED).order_by(
        'creation_datetime')
    projects = paginate(request, projects, 50)
    return render(request, 'console/unsubmitted_projects.html',
                  {'projects': projects})


@console_permission_required('project.change_publishedproject')
def published_projects(request, project_slug=None):
    """
    List of published projects
    """
    if project_slug is None:
        projects = PublishedProject.objects.all()
    else:
        projects = PublishedProject.objects.filter(slug=project_slug)
        if projects.count() == 0:
            raise Http404

    projects = projects.order_by('-publish_datetime')
    projects = paginate(request, projects, 50)
    return render(request, 'console/published_projects.html', {
        'projects': projects,
        'project_slug': project_slug,
    })


@associated_task(PublishedProject, 'pid', read_only=True)
@background()
def send_files_to_gcp(pid):
    """
    Schedule a background task to send the files to GCP.
    This function can be run manually to force a re-send of all the files
    to GCP. It only requires the Project ID.
    """
    project = PublishedProject.objects.get(id=pid)
    exists = check_bucket_exists(project.slug, project.version)
    if exists:
        upload_files(project)
        project.gcp.sent_files = True
        project.gcp.finished_datetime = timezone.now()
        if project.compressed_storage_size:
            project.gcp.sent_zip = True
        project.gcp.save()


@associated_task(PublishedProject, "pid", read_only=True)
@background()
def send_files_to_aws(pid):
    """
    Upload project files to AWS S3 buckets.

    This function retrieves the project identified by 'pid' and uploads
    its files to the appropriate AWS S3 bucket. It utilizes the
    'upload_project_to_S3' function from the 'utility' module.

    Args:
        pid (int): The unique identifier (ID) of the project to upload.

    Returns:
        None

    Note:
    - Verify that AWS credentials and configurations are correctly set
    up for the S3 client.
    """
    project = PublishedProject.objects.get(id=pid)
    upload_project_to_S3(project)
    project.aws.sent_files = True
    project.aws.finished_datetime = timezone.now()
    if project.compressed_storage_size:
        project.aws.sent_zip = True
    project.aws.save()


@associated_task(PublishedProject, 'pid')
@background()
def delete_project_files_task(pid):
    """
    Background task to delete project files from S3.
    Called after access has already been revoked synchronously.
    """
    project = PublishedProject.objects.get(id=pid)

    s3 = create_s3_resource()
    bucket_name = get_bucket_name(project)
    prefix = f"{project.slug}/{project.version}/"
    bucket = s3.Bucket(bucket_name)
    bucket.objects.filter(Prefix=prefix).delete()

    # Delete the zip file.  This is done even if sent_zip is false,
    # since that is cleared when the zip file is regenerated, and
    # deleting a missing object is not an error.
    zip_key = os.path.join(f"{project.slug}/", project.zip_name(legacy=False))
    bucket.Object(zip_key).delete()

    # Delete the AWS record from the database
    project.aws.sent_zip = False
    project.aws.delete()


@console_permission_required('project.change_publishedproject')
def manage_doi_request(request, project):
    """
    Manage a request to register or update a Digital Object Identifier (DOI).

    Args:
        request (obj): The request object.
        project (obj): The project object.

    Returns:
        str: Message indicating outcome of the request.
    """

    # No action needed if (1) the user is trying to register a DOI when one
    # already exists or (2) if there is no DATACITE_PREFIX
    if not settings.DATACITE_PREFIX:
        return """No action taken. To register or update a DOI, add your
            DATACITE_PREFIX to the Django environment file."""
    elif project.core_project.doi and 'create_doi_core' in request.POST:
        return "The DOI was created."
    elif project.doi and 'create_doi_version' in request.POST:
        return "The DOI was created."

    if 'create_doi_core' in request.POST:
        if not project.is_latest_version:
            return "This is not the latest project version."
        payload = utility.generate_doi_payload(project, core_project=True,
                                               event="publish")
        utility.register_doi(payload, project.core_project)
        message = "The DOI was created."
    elif 'update_doi_core' in request.POST:
        if not project.is_latest_version:
            return "This is not the latest project version."
        payload = utility.generate_doi_payload(project, core_project=True,
                                               event="publish")
        utility.update_doi(project.core_project.doi, payload)
        message = "The DOI metadata was updated."
    elif 'create_doi_version' in request.POST:
        payload = utility.generate_doi_payload(project, event="publish")
        utility.register_doi(payload, project)
        message = "The DOI was created."
    elif 'update_doi_version' in request.POST:
        payload = utility.generate_doi_payload(project, event="publish")
        utility.update_doi(project.doi, payload)
        message = "The DOI metadata was updated."

    return message


def _handle_deprecate_files(request, project):
    if settings.SYSTEM_MAINTENANCE_NO_UPLOAD:
        raise ServiceUnavailable()
    project.deprecate_files()
    messages.success(request, 'The project files have been deprecated.')


def _handle_delete_files(request, project):
    if settings.SYSTEM_MAINTENANCE_NO_UPLOAD:
        raise ServiceUnavailable()
    project.remove_files()
    messages.success(request, 'The project files have been deleted.')


@console_permission_required('project.change_publishedproject')
def manage_published_project(request, project_slug, version):
    """
    Manage a published project
    - Set the DOI field (after doing it in datacite)
    - Create zip of files
    - Deprecate files
    - Create GCP bucket and send files
    """
    try:
        project = PublishedProject.objects.get(slug=project_slug, version=version)
    except PublishedProject.DoesNotExist:
        raise Http404()
    user = request.user
    passphrase = ''
    anonymous_url = project.get_anonymous_url()
    topic_form = forms.TopicForm(project=project)
    topic_form.set_initial()
    has_credentials = bool(settings.GOOGLE_APPLICATION_CREDENTIALS)
    data_access_form = forms.DataAccessForm(project=project)
    contact_form = forms.PublishedProjectContactForm(project=project,
                                                     instance=project.contact)
    legacy_author_form = forms.CreateLegacyAuthorForm(project=project)
    publication_form = forms.AddPublishedPublicationForm(project=project)

    if request.method == 'POST':
        if any(x in request.POST for x in ['create_doi_core',
                                           'create_doi_version',
                                           'update_doi_core',
                                           'update_doi_version']):
            message = manage_doi_request(request, project)
            messages.success(request, message)
        elif 'set_topics' in request.POST:
            topic_form = forms.TopicForm(project=project, data=request.POST)
            if topic_form.is_valid():
                project.set_topics(topic_form.topic_descriptions)
                # Set the topics
                messages.success(request, 'The topics have been set')
            else:
                messages.error(request, 'Invalid submission. See form below.')
        elif 'make_checksum_file' in request.POST:
            if any(get_associated_tasks(project)):
                messages.error(request, 'Project has tasks pending.')
            elif settings.SYSTEM_MAINTENANCE_NO_UPLOAD:
                raise ServiceUnavailable()
            else:
                make_checksum_background(
                    pid=project.id,
                    verbose_name='Making checksum file - {}'.format(project))
                messages.success(
                    request, 'The files checksum list has been scheduled.')
        elif 'make_zip' in request.POST:
            if any(get_associated_tasks(project)):
                messages.error(request, 'Project has tasks pending.')
            elif settings.SYSTEM_MAINTENANCE_NO_UPLOAD:
                raise ServiceUnavailable()
            else:
                make_zip_background(
                    pid=project.id,
                    verbose_name='Making zip file - {}'.format(project))
                messages.success(
                    request, 'The zip of the main files has been scheduled.')
        elif 'deprecate_files' in request.POST and not project.deprecated_files:
            _handle_deprecate_files(request, project)
        elif 'delete_files' in request.POST and project.deprecated_files:
            _handle_delete_files(request, project)
        elif 'remove_embargo' in request.POST:
            if settings.SYSTEM_MAINTENANCE_NO_UPLOAD:
                raise ServiceUnavailable()
            else:
                project.embargo_files_days = None
                project.save()
                messages.success(request, 'The project files are no longer under embargo.')
        elif 'bucket' in request.POST and has_credentials:
            if any(get_associated_tasks(project, read_only=False)):
                messages.error(request, 'Project has tasks pending.')
            else:
                gcp_bucket_management(request, project, user)
        elif 'aws-bucket' in request.POST and has_s3_credentials():
            if any(get_associated_tasks(project, read_only=False)):
                messages.error(request, 'Project has tasks pending.')
            else:
                aws_bucket_management(request, project, user)
        elif 'aws-delete-project-files' in request.POST and has_s3_credentials():
            if any(get_associated_tasks(project, read_only=False)):
                messages.error(request, 'Project has tasks pending.')
            else:
                delete_project_files_from_s3(project)
                messages.success(request, 'The project files are being deleted from S3')
                # Redirect is required after deletion to avoid rendering the page with
                # a stale AWS instance that no longer has a primary key in the database.
                return redirect('manage_published_project', project_slug=project_slug, version=version)
        elif 'aws-disable-access' in request.POST and has_s3_credentials():
            if any(get_associated_tasks(project, read_only=False)):
                messages.error(request, 'Project has tasks pending.')
            else:
                disable_project_access_in_s3(project)
                messages.success(request, 'Access to project files has been disabled.')
                # Redirect required to avoid rendering with stale AWS instance
                return redirect('manage_published_project', project_slug=project_slug, version=version)
        elif 'aws-restore-access' in request.POST and has_s3_credentials():
            if any(get_associated_tasks(project, read_only=False)):
                messages.error(request, 'Project has tasks pending.')
            else:
                restore_project_access_in_s3(project)
                messages.success(request, 'Access to project files has been restored.')
                return redirect('manage_published_project', project_slug=project_slug, version=version)
        elif 'platform' in request.POST:
            data_access_form = forms.DataAccessForm(project=project, data=request.POST)
            if data_access_form.is_valid():
                data_access_form.save()
                messages.success(request, "Stored method to access the files")
        elif 'data_access_removal' in request.POST and request.POST['data_access_removal'].isdigit():
            try:
                data_access = DataAccess.objects.get(project=project, id=request.POST['data_access_removal'])
                data_access.delete()
                # Deletes the object if it exists for that specific project.
            except DataAccess.DoesNotExist:
                pass
        elif 'generate_passphrase' in request.POST:
            anonymous_url, passphrase = project.generate_anonymous_access()
        elif 'remove_passphrase' in request.POST:
            project.anonymous.all().delete()
            anonymous_url = ''
        elif 'set_contact' in request.POST:
            contact_form = forms.PublishedProjectContactForm(
                instance=project.contact, project=project, data=request.POST)
            if contact_form.is_valid():
                contact_form.save()
                messages.success(request, 'The contact information has been updated')
        elif 'set_publication' in request.POST:
            publication_form = forms.AddPublishedPublicationForm(
                project=project, data=request.POST)
            if publication_form.is_valid():
                publication_form.save()
                messages.success(request, 'The associated publication has been added')
        elif 'set_legacy_author' in request.POST:
            legacy_author_form = forms.CreateLegacyAuthorForm(project=project,
                                                              data=request.POST)
            if legacy_author_form.is_valid():
                legacy_author_form.save()
                legacy_author_form = forms.CreateLegacyAuthorForm(project=project)

    data_access = DataAccess.objects.filter(project=project)
    authors, author_emails, storage_info, edit_logs, copyedit_logs, latest_version = project.info_card()
    hold_logs = project.hold_log_history()
    upload_agreement = getattr(project.submitting_author(), 'upload_agreement', None)
    deposit_terms_acceptances = DepositTermsAcceptance.for_project(project)

    tasks = list(get_associated_tasks(project))
    ro_tasks = [task for (task, read_only) in tasks if read_only]
    rw_tasks = [task for (task, read_only) in tasks if not read_only]

    task_names = [task.task_name for (task, read_only) in tasks]
    gcp_upload_pending = (send_files_to_gcp.name in task_names)
    aws_upload_pending = (send_files_to_aws.name in task_names)

    url_prefix = notification.get_url_prefix(request)
    bulk_url_prefix = notification.get_url_prefix(request)

    return render(
        request,
        'console/manage_published_project.html',
        {
            'project': project,
            'authors': authors,
            'author_emails': author_emails,
            'storage_info': storage_info,
            'edit_logs': edit_logs,
            'copyedit_logs': copyedit_logs,
            'timeline_events': submission_timeline_events(
                project, edit_logs, copyedit_logs, hold_logs,
            ),
            'latest_version': latest_version,
            'published': True,
            'upload_agreement': upload_agreement,
            'deposit_terms_acceptances': deposit_terms_acceptances,
            'topic_form': topic_form,
            'has_credentials': has_credentials,
            'has_s3_credentials': has_s3_credentials(),
            # 'aws_bucket_exists': s3_bucket_exists,
            # 's3_bucket_name': s3_bucket_name,
            'data_access_form': data_access_form,
            'data_access': data_access,
            'rw_tasks': rw_tasks,
            'ro_tasks': ro_tasks,
            'gcp_upload_pending': gcp_upload_pending,
            'aws_upload_pending': aws_upload_pending,
            'anonymous_url': anonymous_url,
            'passphrase': passphrase,
            'url_prefix': url_prefix,
            'bulk_url_prefix': bulk_url_prefix,
            'contact_form': contact_form,
            'legacy_author_form': legacy_author_form,
            'publication_form': publication_form,
            'can_make_zip': project.files.can_make_zip(),
            'can_make_checksum': project.files.can_make_checksum(),
        },
    )


@console_permission_required('project.change_publishedproject')
def gcp_bucket_management(request, project, user):
    """
    Create the database object and cloud bucket if they do not exist, and send
    the files to the bucket.
    """
    if any(get_associated_tasks(project, name=send_files_to_gcp.name)):
        messages.info(request, 'Project is already scheduled to be uploaded.')
        return

    is_private = True

    if project.access_policy == AccessPolicy.OPEN:
        is_private = False

    bucket_name, group = bucket_info(project.slug, project.version)

    try:
        GCP.objects.get(bucket_name=bucket_name)
        messages.success(request, "The bucket already exists. Resending the \
            files for the project {0}.".format(project))
    except GCP.DoesNotExist:
        if check_bucket_exists(project.slug, project.version):
            LOGGER.info("The bucket {0} already exists, skipping bucket and \
                group creation".format(bucket_name))
        else:
            create_bucket(project.slug, project.version, project.title, is_private)
            messages.success(request, "The GCP bucket for project {0} was \
                successfully created.".format(project))
        GCP.objects.create(project=project, bucket_name=bucket_name,
                           managed_by=user, is_private=is_private, access_group=group)
        if is_private:
            granted = add_email_bucket_access(project, group, True)
            DataAccess.objects.create(project=project, platform=3, location=group)
            if not granted:
                error = "The GCP bucket for project {0} was successfully created, \
                    but there was an error granting read permissions to the \
                    group: {1}".format(project, group)
                messages.success(request, error)
                raise Exception(error)
            messages.success(request, "The access group for project {0} was \
                successfully added.".format(project))

    send_files_to_gcp(project.id, verbose_name='GCP - {}'.format(project), creator=user)


@console_permission_required('project.change_publishedproject')
def aws_bucket_management(request, project, user):
    """
    Manage AWS S3 bucket for a project.

    This function is responsible for sending the project's files
    to that bucket. It orchestrates the necessary steps to set up
    the bucket and populate it with the project's data.

    Args:
        project (PublishedProject): The project for which to create and
        populate the AWS S3 bucket.

    Returns:
        None

    Note:
    - Ensure that AWS credentials and configurations are correctly set
    up for the S3 client.
    """
    if project.embargo_active():
        messages.error(request, 'Files cannot be uploaded to AWS while the project is under embargo.')
        return

    if any(get_associated_tasks(project, name=send_files_to_aws.name)):
        messages.info(request, 'Project is already scheduled to be uploaded.')
        return

    is_private = True

    if project.access_policy == AccessPolicy.OPEN and not project.georestricted:
        is_private = False

    bucket_name = get_bucket_name(project)
    if not AWS.objects.filter(project=project).exists():
        AWS.objects.create(
            project=project, bucket_name=bucket_name, is_private=is_private
        )

    send_files_to_aws(project.id, verbose_name='AWS - {}'.format(project), creator=user)


@console_permission_required('project.change_publishedproject')
def cloud_mirrors(request):
    """
    Page for viewing the status of cloud mirrors.
    """
    projects = PublishedProject.objects.order_by('-publish_datetime')

    group = request.GET.get('group', 'open')
    if group == 'open':
        projects = projects.filter(access_policy=AccessPolicy.OPEN)
    else:
        projects = projects.exclude(access_policy=AccessPolicy.OPEN)

    cloud_platforms = []
    if settings.GOOGLE_APPLICATION_CREDENTIALS:
        cloud_platforms.append({
            'field_name': 'gcp',
            'name': 'GCP',
            'long_name': 'Google Cloud Platform',
        })
    if has_s3_credentials():
        cloud_platforms.append({
            'field_name': 'aws',
            'name': 'AWS',
            'long_name': 'Amazon Web Services',
        })

    # Relevant fields for the status table (see
    # templates/console/cloud_mirrors.html)
    field_names = [platform['field_name'] for platform in cloud_platforms]
    projects = projects.select_related(*field_names).only(
        'slug',
        'title',
        'version',
        'access_policy',
        'allow_file_downloads',
        'deprecated_files',
        'embargo_files_days',
        *(f'{field}__is_private' for field in field_names),
        *(f'{field}__sent_files' for field in field_names),
    )

    project_mirrors = {
        project: [
            getattr(project, field, None) for field in field_names
        ] for project in projects
    }

    return render(request, 'console/cloud_mirrors.html', {
        'group': group,
        'cloud_platforms': cloud_platforms,
        'project_mirrors': project_mirrors,
    })


ARCHIVED_PROJECT_ORDERING = (
    # The archive date is displayed without a time, so sort projects archived
    # on the same displayed date by their creation time.
    TruncDate('archive_datetime').desc(nulls_last=True),
    '-creation_datetime',
    '-pk',
)


def _filter_archived(queryset, data):
    """Apply archived-project filters and return their active state."""
    has_assigned_editor = data.get('has_assigned_editor') == 'true'
    if has_assigned_editor:
        queryset = queryset.filter(editor__isnull=False)
    return queryset, has_assigned_editor


@console_permission_required('project.change_activeproject')
def archived_submissions(request):
    """
    List of archived submissions
    """
    projects = ActiveProject.objects.filter(
        submission_status=SubmissionStatus.ARCHIVED
    ).order_by(*ARCHIVED_PROJECT_ORDERING)
    projects, has_assigned_editor = _filter_archived(projects, request.GET)
    projects = paginate(request, projects, 50)
    params = request.GET.copy()
    params.pop('page', None)
    return render(request, 'console/archived_submissions.html',
                  {
                      'projects': projects,
                      'has_assigned_editor': has_assigned_editor,
                      'querystring': params.urlencode(),
                  })


PROJECT_SEARCH_BUCKETS = {
    'unsubmitted': (ActiveProject, SubmissionStatus.UNSUBMITTED, ('creation_datetime',),
                    'console/project_search_list.html'),
    'submitted': (ActiveProject, None, ('submission_datetime',),
                  'console/project_search_list.html'),
    'published': (PublishedProject, None, ('-publish_datetime',),
                  'console/published_projects_list.html'),
    'archived': (ActiveProject, SubmissionStatus.ARCHIVED, ARCHIVED_PROJECT_ORDERING,
                 'console/archived_submissions_list.html'),
}

# Mirrors the status/hold buckets built in submitted_projects(), so the
# tab badge counts can be updated live while searching that page.
SUBMITTED_STATUS_BUCKETS = {
    'assignment': SubmissionStatus.NEEDS_ASSIGNMENT,
    'reviewer_assignment': SubmissionStatus.NEEDS_REVIEWER_ASSIGNMENT,
    'external_review': SubmissionStatus.NEEDS_EXTERNAL_REVIEW,
    'decision': SubmissionStatus.NEEDS_DECISION,
    'revision': SubmissionStatus.NEEDS_RESUBMISSION,
    'copyedit': SubmissionStatus.NEEDS_COPYEDIT,
    'approval': SubmissionStatus.NEEDS_APPROVAL,
    'publish': SubmissionStatus.NEEDS_PUBLICATION,
}


def _project_search_filter(projects, search_field):
    """
    Filter a project queryset by a free-text search term, across title,
    resource type, and author name/username/email.
    """
    if not search_field:
        return projects
    author_q = (Q(authors__user__username__icontains=search_field)
                | Q(authors__user__profile__first_names__icontains=search_field)
                | Q(authors__user__profile__last_name__icontains=search_field)
                | Q(authors__user__email__icontains=search_field))
    return projects.filter(
        Q(title__icontains=search_field)
        | Q(resource_type__name__icontains=search_field)
        | author_q
    ).distinct()


@console_permission_required('project.change_activeproject')
def project_search(request, bucket):
    """
    Search projects within one of the console project-list buckets:
    unsubmitted, submitted, published, or archived.
    """
    if request.method != 'POST' or bucket not in PROJECT_SEARCH_BUCKETS:
        raise Http404()

    search_field = request.POST.get('search', '')
    model, status, order, template = PROJECT_SEARCH_BUCKETS[bucket]

    if bucket == 'submitted':
        base = model.objects.filter(submission_status__gt=SubmissionStatus.ARCHIVED)
    elif status is not None:
        base = model.objects.filter(submission_status=status)
    else:
        base = model.objects.all()

    matched = _project_search_filter(base, search_field)

    if bucket == 'archived':
        matched, _ = _filter_archived(matched, request.POST)

    if bucket == 'submitted':
        # The submitted-projects page keeps its existing tab tables and
        # just shows/hides rows by id, so only the matching ids and the
        # per-tab counts (for the badges) are needed here.
        counts = {key: matched.filter(submission_status=value, is_on_hold=False).count()
                  for key, value in SUBMITTED_STATUS_BUCKETS.items()}
        counts['on_hold'] = matched.filter(is_on_hold=True).count()
        return JsonResponse({'ids': list(matched.values_list('id', flat=True)), 'counts': counts})

    projects = matched.order_by(*order)
    if len(search_field) == 0:
        projects = paginate(request, projects, 50)

    params = request.POST.copy()
    for key in ('search', 'page', 'csrfmiddlewaretoken'):
        params.pop(key, None)
    return render(request, template, {
        'projects': projects,
        'bucket': bucket,
        'querystring': params.urlencode(),
    })


def _filter_users_by_group(queryset, group):
    """Filter a user queryset by activation group."""
    if group == 'active':
        return queryset.filter(is_active=True)
    elif group == 'inactive':
        return queryset.filter(is_active=False)
    return queryset


def _build_user_search_query(search_field):
    """
    Build a user queryset filtered by search terms.

    Splits the search string into individual terms and requires
    each term to match at least one of: username, first names, last name,
    primary email, or associated emails.
    """
    queryset = User.objects.select_related('profile').annotate(
        login_time_count=Count('login_time')
    )
    if not search_field:
        return queryset

    terms = search_field.split()
    for term in terms:
        # Match associated emails with a subquery rather than a join, so each
        # term doesn't multiply the login_time rows counted by login_time_count
        queryset = queryset.filter(
            Q(username__icontains=term)
            | Q(profile__first_names__icontains=term)
            | Q(profile__last_name__icontains=term)
            | Q(email__icontains=term)
            | Q(pk__in=AssociatedEmail.objects.filter(email__icontains=term).values('user'))
        )
    return queryset


@console_permission_required('user.view_user')
def users(request, group='all'):
    """
    List of users
    """
    user_list = User.objects.select_related('profile').annotate(
        login_time_count=Count('login_time')
    ).order_by('username')
    if group == 'admin':
        admin_users = user_list.filter(groups__name='Admin')
        return render(request, 'console/users_admin.html', {
            'admin_users': admin_users,
            'group': group,
        })

    user_list = _filter_users_by_group(user_list, group)
    users = paginate(request, user_list, 50)

    return render(request, 'console/users.html', {'users': users, 'group': group})


@console_permission_required('user.view_user')
def user_groups(request):
    """
    List of all user groups
    """
    groups = Group.objects.all().order_by('name')
    for group in groups:
        group.user_count = User.objects.filter(groups=group).count()
    return render(request, 'console/user_groups.html', {'groups': groups})


@console_permission_required('user.view_user')
def user_group(request, group):
    """
    Shows details of a user group, lists users in the group, lists permissions for the group
    """
    group = get_object_or_404(Group, name=group)
    users = User.objects.filter(groups=group).order_by('username').annotate(login_time_count=Count('login_time'))
    permissions = group.permissions.all().order_by('content_type__app_label', 'content_type__model')
    return render(
        request,
        'console/user_group.html',
        {'group': group, 'users': users, 'permissions': permissions}
    )


@console_permission_required('user.view_user')
def user_management(request, username):
    """
    Admin page for managing an individual user account.
    """
    user = get_object_or_404(User, username__iexact=username)

    if request.method == 'POST' and 'update_permission_groups' in request.POST:
        if not request.user.has_perm('user.change_user'):
            raise PermissionDenied
        if 'host' in request.POST:
            host_group, _ = Group.objects.get_or_create(name='host')
            host_group.permissions.add(*Permission.objects.filter(
                content_type__app_label='events',
                content_type__model='event',
                codename__in=['add_event', 'view_event_menu'],
            ))
            user.groups.add(host_group)
        else:
            user.groups.remove(*Group.objects.filter(name='host'))
        messages.success(request, 'Permission groups updated.')
        return redirect('user_management', username=user.username)

    try:
        aws_info = CloudInformation.objects.get(user=user).aws_id
    except CloudInformation.DoesNotExist:
        aws_info = None
    try:
        gcp_info = CloudInformation.objects.get(user=user).gcp_email
    except CloudInformation.DoesNotExist:
        gcp_info = None

    _training = Training.objects.select_related('training_type').filter(user=user).order_by('-status')

    training = {}
    training['Active'] = _training.get_valid()
    training['Under review'] = _training.get_review()
    training['Expired'] = _training.get_expired()
    training['Rejected'] = _training.get_rejected()

    emails = {}
    emails['primary'] = AssociatedEmail.objects.filter(user=user,
                                                       is_primary_email=True,
                                                       is_verified=True)
    emails['other'] = AssociatedEmail.objects.filter(user=user,
                                                     is_primary_email=False,
                                                     is_verified=True)
    emails['unverified'] = AssociatedEmail.objects.filter(user=user,
                                                          is_verified=False)

    projects = {}
    projects["Unsubmitted"] = ActiveProject.objects.filter(
        authors__user=user, submission_status=SubmissionStatus.UNSUBMITTED
    ).order_by("-creation_datetime")
    projects["Submitted"] = ActiveProject.objects.filter(
        authors__user=user, submission_status__gt=SubmissionStatus.ARCHIVED
    ).order_by("-submission_datetime")
    projects['Archived'] = ActiveProject.objects.filter(authors__user=user,
                                                        submission_status=SubmissionStatus.ARCHIVED
                                                        ).order_by('-creation_datetime')
    projects['Published'] = PublishedProject.objects.filter(authors__user=user).order_by('-publish_datetime')

    credentialing_app = CredentialApplication.objects.filter(user=user).order_by("application_datetime")
    associated_emails = {
        email.email.lower(): email
        for group in emails.values() for email in group
    }
    reference_applications = list(
        CredentialApplication.objects.select_related('user').filter(
            Q(reference_email__lower__in=associated_emails)
            | Q(reference_user=user)
        ).order_by('-application_datetime')
    )
    for application in reference_applications:
        application.matched_email = associated_emails.get(
            application.reference_email.lower()
        )

    groups = user.groups.all()
    has_host_permission = groups.filter(name='host').exists()

    is_restricted = user.is_from_restricted_country()

    return render(request, 'console/user_management.html', {'subject': user,
                                                            'profile': user.profile,
                                                            'groups': groups,
                                                            'has_host_permission': has_host_permission,
                                                            'emails': emails,
                                                            'projects': projects,
                                                            'training_list': training,
                                                            'credentialing_app': credentialing_app,
                                                            'reference_applications': reference_applications,
                                                            'aws_info': aws_info,
                                                            'gcp_info': gcp_info,
                                                            'is_restricted': is_restricted})


@console_permission_required('user.view_user')
def users_search(request, group):
    """
    Search user list.

    Args:
        group (str): group of users to filter search. Either 'all' for all users or
            'inactive' to filter to inactive users only.
    """

    if request.method == 'POST':
        search_field = request.POST.get('search', '').strip()

        users = _build_user_search_query(search_field)
        users = _filter_users_by_group(users, group)
        users = users.order_by('username')
        # Pagination links can't carry the search term, so only paginate the
        # full list, as the other console searches do
        if not search_field:
            users = paginate(request, users, 50)

        return render(request, 'console/users_list.html', {'users': users,
                                                           'group': group})

    raise Http404()


@console_permission_required('user.change_credentialapplication')
def known_references_search(request):
    """
    Search credential applications and user list.
    """

    if request.method == 'POST':
        search_field = request.POST.get('search', '')

        applications = CredentialApplication.objects.filter(
            Q(reference_email__icontains=search_field)
            | Q(reference_name__icontains=search_field)
            | Q(user__profile__last_name__icontains=search_field)
            | Q(user__profile__first_names__icontains=search_field))

        all_known_ref = applications.exclude(
            reference_contact_datetime__isnull=True).order_by(
            '-reference_contact_datetime')

        if len(search_field) == 0:
            all_known_ref = paginate(request, all_known_ref, 50)

        return render(request, 'console/known_references_list.html', {
            'all_known_ref': all_known_ref})

    raise Http404()


@console_permission_required('user.change_credentialapplication')
def complete_credential_applications(request):
    """
    Legacy page for processing credentialing applications.
    """
    return redirect(credential_processing)


@console_permission_required('user.change_credentialapplication')
def complete_list_credentialed_people(request):
    """
    Legacy page that displayed a list of all approved MIMIC users.
    """
    return redirect(credential_applications, "successful")


@console_permission_required('user.change_credentialapplication')
def process_credential_application(request, application_slug):
    """
    Process a credential application. View details, advance to next stage,
    contact reference, and make final decision.
    """
    try:
        application = CredentialApplication.objects.get(
            slug=application_slug, status=CredentialApplication.Status.PENDING)
        # create the review object if it does not exist
        CredentialReview.objects.get_or_create(application=application)
    except CredentialApplication.DoesNotExist:
        messages.error(request, """The application has already been
            processed. It may have been withdrawn by the applicant or
            handled by another administrator.""")
        return redirect('credential_applications', status='pending')

    # get training list
    _training = Training.objects.select_related('training_type').filter(user=application.user).order_by('-status')
    training = {}
    training['Active'] = _training.get_valid()
    training['Under review'] = _training.get_review()
    training['Expired'] = _training.get_expired()
    training['Rejected'] = _training.get_rejected()

    ref_email = notification.contact_reference(request, application,
                                               send=False, wordwrap=False)
    contact_cred_ref_form = forms.ContactCredentialRefForm(initial=ref_email)

    page_title = None
    title_dict = {a: k for a, k in CredentialReview.REVIEW_STATUS_LABELS}
    page_title = title_dict[application.credential_review.status]

    credential_review_form = forms.CredentialReviewForm()

    if application.credential_review.status == 10:
        intermediate_credential_form = forms.PersonalCredentialForm(responder=request.user, instance=application)
    if application.credential_review.status == 20:
        intermediate_credential_form = forms.ReferenceCredentialForm(responder=request.user, instance=application)
    if application.credential_review.status == 30:
        intermediate_credential_form = forms.ResponseCredentialForm(responder=request.user, instance=application)
    if application.credential_review.status == 40:
        intermediate_credential_form = forms.ProcessCredentialReviewForm(responder=request.user, instance=application)

    if request.method == 'POST':
        if 'reject' in request.POST:
            credential_review_form = forms.CredentialReviewForm(data=request.POST)
            if credential_review_form.is_valid():
                application.responder_comments = credential_review_form.cleaned_data['reviewer_comments']
                application.save()
                application.reject(request.user)
                notification.process_credential_complete(request, application)
                messages.success(request, 'The application was not approved.')
                return redirect(credential_processing)
        # PROCESS ID STAGE
        elif 'accept_id' in request.POST:
            credential_review_form = forms.CredentialReviewForm(data=request.POST)
            if credential_review_form.is_valid():
                application.responder_comments = credential_review_form.cleaned_data['reviewer_comments']
                application.save()
            application.update_review_status(20)
            messages.success(request, 'The ID was approved.')
            page_title = title_dict[application.credential_review.status]
            # reset form
            credential_review_form = forms.CredentialReviewForm()
        elif 'full_approve' in request.POST:
            credential_review_form = forms.CredentialReviewForm(data=request.POST)
            if credential_review_form.is_valid():
                application.responder_comments = credential_review_form.cleaned_data['reviewer_comments']
                application.save()
            application.accept(responder=request.user)
            messages.success(request, 'The application has been accepted')
            notification.process_credential_complete(request, application)
            return redirect(credential_processing)
        # PROCESS REFERENCE CHECK STAGE
        elif 'accept_ref' in request.POST:
            contact_cred_ref_form = forms.ContactCredentialRefForm(data=request.POST)
            if contact_cred_ref_form.is_valid():
                application.update_review_status(30)
                application.reference_contact_datetime = timezone.now()
                application.save()
                subject = contact_cred_ref_form.cleaned_data['subject']
                body = contact_cred_ref_form.cleaned_data['body']
                notification.contact_reference(request, application,
                                               subject=subject, body=body)
                messages.success(request, 'The reference was contacted.')
                page_title = title_dict[application.credential_review.status]
                # reset form
                contact_cred_ref_form = forms.ContactCredentialRefForm(initial=ref_email)
        elif 'skip_ref' in request.POST:
            credential_review_form = forms.CredentialReviewForm(data=request.POST)
            if credential_review_form.is_valid():
                application.responder_comments = credential_review_form.cleaned_data['reviewer_comments']
                application.save()
            application.update_review_status(40)
            messages.success(request, 'The reference was skipped.')
            page_title = title_dict[application.credential_review.status]
            # reset form
            credential_review_form = forms.CredentialReviewForm()
        # CONTACT REFERENCE AGAIN
        elif 'contact_reference' in request.POST:
            contact_cred_ref_form = forms.ContactCredentialRefForm(
                data=request.POST)
            if contact_cred_ref_form.is_valid():
                application.reference_contact_datetime = timezone.now()
                application.save()
                subject = contact_cred_ref_form.cleaned_data['subject']
                body = contact_cred_ref_form.cleaned_data['body']
                notification.contact_reference(request, application,
                                               subject=subject, body=body)
                messages.success(request, 'The reference was contacted.')
        # APPROVE THE RESPONSE FROM THE REFERENCE
        elif 'approve_response' in request.POST:
            intermediate_credential_form = forms.ResponseCredentialForm(
                responder=request.user, data=request.POST, instance=application)
            if intermediate_credential_form.is_valid():
                intermediate_credential_form.save()
                if intermediate_credential_form.cleaned_data['decision'] == '0':
                    notification.process_credential_complete(request,
                                                             application)
                    return render(request, 'console/process_credential_complete.html',
                                  {'application': application, 'CredentialApplication': CredentialApplication})
                page_title = title_dict[application.credential_review.status]
                intermediate_credential_form = forms.ProcessCredentialReviewForm(
                    responder=request.user, instance=application)
            else:
                messages.error(request, 'Invalid review. See form below.')
        # FINAL APPROVAL
        elif 'accept_final' in request.POST:
            credential_review_form = forms.CredentialReviewForm(data=request.POST)
            if credential_review_form.is_valid():
                application.responder_comments = credential_review_form.cleaned_data['reviewer_comments']
                application.save()
            application.accept(responder=request.user)
            notification.process_credential_complete(request, application)
            messages.success(request, 'The application was accepted')
            return redirect(credential_processing)
    return render(request, 'console/process_credential_application.html',
                  {'application': application, 'app_user': application.user,
                   'intermediate_credential_form': intermediate_credential_form,
                   'credential_review_form': credential_review_form,
                   'page_title': page_title,
                   'contact_cred_ref_form': contact_cred_ref_form,
                   'training_list': training})


@console_permission_required('user.change_credentialapplication')
def credential_processing(request):
    """
    Process applications for credentialed access.
    """
    applications = CredentialApplication.objects.filter(
        status=CredentialApplication.Status.PENDING).select_related('user__profile')

    # Allow filtering by event.
    if 'event' in request.GET:
        slug = request.GET['event']
        event = Event.objects.get(slug=slug)
        users = User.objects.filter(eventparticipant__event=event)
        applications = applications.filter(user__in=users)

    # Awaiting initial review
    initial_1 = Q(credential_review__isnull=True)
    initial_2 = Q(credential_review__status=10)
    personal_applications = applications.filter(
        initial_1 | initial_2).order_by('application_datetime')
    # Awaiting reference check
    reference_applications = applications.filter(credential_review__status=20).order_by('application_datetime')
    # Awaiting reference response
    response_applications = applications.filter(credential_review__status=30).order_by(
        '-reference_response', 'application_datetime'
    )
    # Awaiting final review
    final_applications = applications.filter(
        credential_review__status=40).order_by('application_datetime')

    if request.method == 'POST':
        if 'reset_application' in request.POST:
            try:
                application = CredentialApplication.objects.get(slug=request.POST['reset_application'])
            except CredentialApplication.DoesNotExist:
                raise Http404()
            application.credential_review.delete()
            messages.success(request, 'The application has been reset')

    return render(request, 'console/credential_processing.html',
                  {'applications': applications,
                   'personal_applications': personal_applications,
                   'reference_applications': reference_applications,
                   'response_applications': response_applications,
                   'final_applications': final_applications})


@console_permission_required('user.change_credentialapplication')
def view_credential_application(request, application_slug):
    """
    View a credential application in any status.
    """
    try:
        application = CredentialApplication.objects.get(slug=application_slug)
    except CredentialApplication.DoesNotExist:
        raise Http404()

    form = forms.AlterCommentsCredentialForm(initial={
        'responder_comments': application.responder_comments})
    if request.method == 'POST':
        form = forms.AlterCommentsCredentialForm(data=request.POST,
                                                 instance=application)
        if form.is_valid():
            form.save()

    return render(request, 'console/view_credential_application.html',
                  {'application': application, 'app_user': application.user,
                   'form': form, 'CredentialApplication': CredentialApplication})


@console_permission_required('user.change_credentialapplication')
def credential_applications(request, status):
    """
    Inactive credential applications. Split into successful and
    unsuccessful.
    """
    if request.method == 'POST':
        if 'remove_credentialing' in request.POST:
            if request.POST['remove_credentialing'].isdigit():
                cid = request.POST['remove_credentialing']
                c_application = CredentialApplication.objects.filter(id=cid)
                if c_application:
                    c_application = c_application.get()
                    c_application.revoke()
            else:
                l_application = LegacyCredential.objects.filter(email=request.POST['remove_credentialing'])
                if l_application:
                    l_application = l_application.get()
                    l_application.revoke()
        elif 'manage_credentialing' in request.POST and request.POST['manage_credentialing'].isdigit():
            cid = request.POST['manage_credentialing']
            c_application = CredentialApplication.objects.filter(id=cid)
            if c_application:
                c_application = c_application.get()
                c_application.status = CredentialApplication.Status.PENDING
                c_application.save()
        elif "search" in request.POST:
            (all_successful_apps, unsuccessful_apps,
                pending_apps) = search_credential_applications(request)
            if status == 'successful':
                return render(request, 'console/credential_successful_user_list.html',
                              {'applications': all_successful_apps,
                               'u_applications': unsuccessful_apps,
                               'p_applications': pending_apps})
            elif status == 'unsuccessful':
                return render(request, 'console/credential_unsuccessful_user_list.html',
                              {'applications': all_successful_apps,
                               'u_applications': unsuccessful_apps,
                               'p_applications': pending_apps})
            elif status == 'pending':
                return render(request, 'console/credential_pending_user_list.html',
                              {'applications': all_successful_apps,
                               'u_applications': unsuccessful_apps,
                               'p_applications': pending_apps})

    legacy_apps = (LegacyCredential.objects.filter(migrated=True,
                                                   migrated_user__is_credentialed=True)
                   .order_by('-migration_date')
                   .select_related('migrated_user__profile'))

    successful_apps = (CredentialApplication.objects.filter(
        status=CredentialApplication.Status.ACCEPTED).
                       order_by('-decision_datetime')
                       .select_related('user__profile', 'responder__profile'))

    unsuccessful_apps = CredentialApplication.objects.filter(
        status__in=[CredentialApplication.Status.REJECTED,
                    CredentialApplication.Status.WITHDRAWN,
                    CredentialApplication.Status.REVOKED]
    ).order_by('-decision_datetime').select_related('user__profile', 'responder')

    pending_apps = (CredentialApplication.objects.filter(
        status=CredentialApplication.Status.PENDING)
                    .order_by('-application_datetime')
                    .select_related('user__profile', 'credential_review'))

    # Merge legacy applications and new applications
    all_successful_apps = list(chain(successful_apps, legacy_apps))

    all_successful_apps = paginate(request, all_successful_apps, 50)
    unsuccessful_apps = paginate(request, unsuccessful_apps, 50)
    pending_apps = paginate(request, pending_apps, 50)

    return render(request, 'console/credential_applications.html',
                  {'applications': all_successful_apps,
                   'u_applications': unsuccessful_apps,
                   'p_applications': pending_apps})


@console_permission_required('user.change_credentialapplication')
def search_credential_applications(request):
    """
    Search past credentialing applications.

    Args:
        request (obj): Django WSGIRequest object.
    """
    if request.POST:
        search_field = request.POST.get('search', '')
        pending_status = CredentialApplication.Status.PENDING
        accepted_status = CredentialApplication.Status.ACCEPTED
        rejected_status = CredentialApplication.Status.REJECTED
        withdrawn_status = CredentialApplication.Status.WITHDRAWN

        legacy_apps = (LegacyCredential.objects.filter(
            Q(migrated=True)
            & Q(migrated_user__is_credentialed=True)
            & (Q(migrated_user__username__icontains=search_field)
               | Q(migrated_user__profile__first_names__icontains=search_field)
               | Q(migrated_user__profile__last_name__icontains=search_field)
               | Q(migrated_user__email__icontains=search_field))).order_by('-migration_date'))

        successful_apps = CredentialApplication.objects.filter(
            Q(status=accepted_status) & (Q(user__username__icontains=search_field)
                                         | Q(user__profile__first_names__icontains=search_field)
                           | Q(user__profile__last_name__icontains=search_field)
                           | Q(user__email__icontains=search_field))).order_by('-application_datetime')

        unsuccessful_apps = CredentialApplication.objects.filter(
            Q(status__in=[rejected_status, withdrawn_status])
            & (Q(user__username__icontains=search_field) | Q(user__profile__first_names__icontains=search_field)
                                    | Q(user__profile__last_name__icontains=search_field)
                                    | Q(user__email__icontains=search_field))).order_by('-application_datetime')

        pending_apps = CredentialApplication.objects.filter(
            Q(status=pending_status) & (Q(user__username__icontains=search_field)
                                        | Q(user__profile__first_names__icontains=search_field)
                           | Q(user__profile__last_name__icontains=search_field)
                           | Q(user__email__icontains=search_field))).order_by('-application_datetime')

        # Merge legacy applications with new applications
        all_successful_apps = list(chain(successful_apps, legacy_apps))

        if len(search_field) == 0:
            all_successful_apps = paginate(request, all_successful_apps, 50)
            unsuccessful_apps = paginate(request, unsuccessful_apps, 50)
            pending_apps = paginate(request, pending_apps, 50)

        return all_successful_apps, unsuccessful_apps, pending_apps


@console_permission_required('user.change_credentialapplication')
def credentialed_user_info(request, username):
    try:
        c_user = User.objects.get(username__iexact=username)
        application = CredentialApplication.objects.get(
            user=c_user, status=CredentialApplication.Status.ACCEPTED)
    except (User.DoesNotExist, CredentialApplication.DoesNotExist):
        raise Http404()
    return render(request, 'console/credentialed_user_info.html', {'c_user': c_user, 'application': application,
                                                                   'CredentialApplication': CredentialApplication})


@console_permission_required('user.can_review_training')
def training_list(request, status):
    """
    List all training applications.
    """
    trainings = (
        Training.objects.select_related("user__profile", "training_type")
        .annotate(application_date=TruncDate("application_datetime"))
        .order_by("application_date", "-user__is_credentialed", "application_datetime")
    )

    training_types = TrainingType.objects.values_list("name", flat=True)

    # Allow filtering by event.
    if 'event' in request.GET:
        slug = request.GET['event']
        event = Event.objects.get(slug=slug)
        users = User.objects.filter(eventparticipant__event=event)
        trainings = trainings.filter(user__in=users)

    review_training = trainings.get_review()
    valid_training = trainings.get_valid()
    expired_training = trainings.get_expired()
    rejected_training = trainings.get_rejected()

    training_by_status = {
        'review': review_training,
        'valid': valid_training.order_by('-process_datetime'),
        'expired': expired_training,
        'rejected': rejected_training.order_by('-process_datetime'),
    }

    display_training = training_by_status[status]

    if request.method == 'POST':
        if "search" in request.POST:
            display_training = search_training_applications(request, display_training)
            template_by_status = {
                'review': 'console/review_training_table.html',
                'valid': 'console/valid_training_table.html',
                'expired': 'console/expired_training_table.html',
                'rejected': 'console/rejected_training_table.html', }
            return render(request, template_by_status[status], {'trainings': display_training, 'status': status})

    return render(
        request,
        'console/training_list.html',
        {
            'trainings': paginate(request, display_training, 50),
            'training_types': training_types,
            'status': status,
            'review_count': review_training.count(),
            'valid_count': valid_training.count(),
            'expired_count': expired_training.count(),
            'rejected_count': rejected_training.count(),
        },
    )


def search_training_applications(request, display_training):
    """
    Search training applications.

    Args:
        request (obj): Django WSGIRequest object.
        display_training (obj): Training queryset.
    """
    search_field = request.POST.get('search', '')
    if search_field:
        display_training = display_training.filter(Q(user__username__icontains=search_field)
                                                   | Q(user__profile__first_names__icontains=search_field)
                                                   | Q(user__profile__last_name__icontains=search_field)
                                                   | Q(user__email__icontains=search_field)
                                                   | Q(training_type__name__iexact=search_field))

    # prevent formatting issue if search field is empty
    if len(search_field) == 0:
        display_training = paginate(request, display_training, 50)

    return display_training


def get_citi_verification_context(training):
    """
    Build the template context for the CITI API verification card.

    The data shown is what the CITI API returned when the training was
    submitted, so it remains available after the training is processed.
    """
    show_citi_verification = CITIGroupMapping.objects.filter(
        training_type=training.training_type
    ).exists()

    verification = getattr(training, 'citi_verification', None)

    if verification and (verification.member_profile_xml or verification.completions_xml):
        citi_api_data = parse_completions_xml(verification.completions_xml) or None
        citi_member_profile = parse_member_profile_xml(verification.member_profile_xml)
    else:
        citi_api_data = None
        citi_member_profile = None

    citi_email_still_verified = (
        verification
        and verification.lookup_email
        and training.user.associated_emails.filter(
            email=verification.lookup_email, is_verified=True
        ).exists()
    )

    return {
        'show_citi_verification': show_citi_verification,
        'citi_verification': verification,
        'citi_api_data': citi_api_data,
        'citi_member_profile': citi_member_profile,
        'citi_email_still_verified': citi_email_still_verified,
        'citi_auto_approval_failures': (
            verification.auto_approval_notes.splitlines() if verification else []
        ),
        'citi_awaiting_manual_review': (
            not settings.CITI_AUTO_APPROVE and training.status == TrainingStatus.REVIEW
        ),
    }


@console_permission_required('user.can_review_training')
def training_process(request, pk):
    training = get_object_or_404(Training.objects.select_related('training_type', 'user__profile').get_review(), pk=pk)

    TrainingQuestionFormSet = modelformset_factory(
        model=TrainingQuestion, form=forms.TrainingQuestionForm, formset=forms.TrainingQuestionFormSet, extra=0
    )

    if request.method == 'POST':
        if 'accept' in request.POST:
            questions_formset = TrainingQuestionFormSet(data=request.POST, queryset=training.training_questions.all())

            if questions_formset.is_valid():
                questions_formset.save()

                training_review_form = forms.TrainingReviewForm(data=request.POST)
                if training_review_form.is_valid():
                    training.reviewer_comments = training_review_form.cleaned_data['reviewer_comments']
                    training.save(update_fields=['reviewer_comments'])

                training.accept(reviewer=request.user)

                messages.success(request, 'The training was approved.')
                notification.process_training_complete(request, training)
                return redirect('training_list', status='review')

            training_review_form = forms.TrainingReviewForm()

        elif 'accept_all' in request.POST:

            # populate all answer fields with True
            data_copy = request.POST.copy()
            answer_fields = [key for key, val in data_copy.items() if "answer" in key]

            for field in answer_fields:
                data_copy[field] = 'True'

            questions_formset = TrainingQuestionFormSet(data=data_copy, queryset=training.training_questions.all())

            if questions_formset.is_valid():
                questions_formset.save()

                training_review_form = forms.TrainingReviewForm(data=request.POST)
                if training_review_form.is_valid():
                    training.reviewer_comments = training_review_form.cleaned_data['reviewer_comments']
                    training.save(update_fields=['reviewer_comments'])

                training.accept(reviewer=request.user)

                messages.success(request, 'The training was approved.')
                notification.process_training_complete(request, training)
                return redirect('training_list', status='review')

            training_review_form = forms.TrainingReviewForm()

        elif 'reject' in request.POST:
            training_review_form = forms.TrainingReviewForm(data=request.POST)

            if training_review_form.is_valid():
                training.reject(
                    reviewer=request.user, reviewer_comments=training_review_form.cleaned_data['reviewer_comments']
                )

                messages.success(request, 'The training was not approved.')
                notification.process_training_complete(request, training)
                return redirect('training_list', status='review')

            questions_formset = TrainingQuestionFormSet(queryset=training.training_questions.all())
    else:
        questions_formset = TrainingQuestionFormSet(queryset=training.training_questions.all())
        training_review_form = forms.TrainingReviewForm()

    # PDF document info
    if training.completion_report:
        parsed_training_pdf = services.get_info_from_certificate_pdf(training)
    else:
        parsed_training_pdf = None

    return render(
        request,
        'console/training_process.html',
        {
            'training': training,
            'questions_formset': questions_formset,
            'training_review_form': training_review_form,
            'parsed_training_pdf': parsed_training_pdf,
            **get_citi_verification_context(training),
        },
    )


@console_permission_required('user.can_review_training')
def training_detail(request, pk):
    training = get_object_or_404(
        Training.objects.select_related('training_type', 'user__profile', 'reviewer', 'citi_verification'), pk=pk
    )

    return render(
        request,
        'console/training_detail.html',
        {'training': training, **get_citi_verification_context(training)},
    )


@console_permission_required('notification.change_news')
def news_console(request):
    """
    List of news items
    """
    news_items = News.objects.all().order_by('-publish_datetime')
    news_items = paginate(request, news_items, 50)
    return render(request, 'console/news_console.html',
                  {'news_items': news_items})


@console_permission_required('notification.change_news')
def news_add(request):
    if request.method == 'POST':
        form = forms.NewsForm(data=request.POST)
        if form.is_valid():
            form.save()
            messages.success(request, 'The news item has been added')
            return set_saved_fields_cookie(form, request.path,
                                           redirect('news_console'))
    else:
        form = forms.NewsForm()

    return render(request, 'console/news_add.html', {'form': form})


@console_permission_required('notification.change_news')
def news_search(request):
    """
    Filtered list of news items
    """

    if request.method == 'POST':
        search = request.POST.get('search', '')
        news_items = News.objects.filter(title__icontains=search).order_by('-publish_datetime')

        return render(request, 'console/news_list.html', {'news_items': news_items})

    raise Http404()


@console_permission_required('notification.change_news')
def news_edit(request, news_slug):
    try:
        news = News.objects.get(slug=news_slug)
    except News.DoesNotExist:
        raise Http404()
    saved = False
    if request.method == 'POST':
        if 'update' in request.POST:
            form = forms.NewsForm(data=request.POST, instance=news)
            if form.is_valid():
                saved = True
                form.save()
                messages.success(request, 'The news item has been updated')
        elif 'delete' in request.POST:
            news.delete()
            messages.success(request, 'The news item has been deleted')
            return redirect('news_console')
    else:
        form = forms.NewsForm(instance=news)

    response = render(request, 'console/news_edit.html', {'news': news,
                                                          'form': form})
    if saved:
        set_saved_fields_cookie(form, request.path, response)
    return response


@console_permission_required('project.can_edit_featured_content')
def featured_content(request):
    """
    List of news items
    """

    if 'add' in request.POST:
        featured = PublishedProject.objects.filter(featured__isnull=False)
        mx = max(featured.values_list('featured', flat=True), default=1)
        PublishedProject.objects.filter(id=request.POST['id']).update(featured=mx + 1)
    elif 'remove' in request.POST:
        PublishedProject.objects.filter(id=request.POST['id']).update(featured=None)
    elif 'up' in request.POST:
        # Get project to be moved
        idx = int(request.POST['up'])
        move = PublishedProject.objects.get(featured=idx)

        # Sets featured to 0 (avoid constraint violation)
        move.featured = 0
        move.save()

        # Swap positions
        PublishedProject.objects.filter(featured=idx - 1).update(featured=idx)
        move.featured = idx - 1
        move.save()
    elif 'down' in request.POST:
        # Get project to be moved
        idx = int(request.POST['down'])
        move = PublishedProject.objects.get(featured=idx)

        # Sets featured to 0 (avoid constraint violation)
        move.featured = 0
        move.save()

        # Swap positions
        PublishedProject.objects.filter(featured=idx + 1).update(featured=idx)
        move.featured = idx + 1
        move.save()

    featured_content = PublishedProject.objects.select_related('resource_type').filter(
        featured__isnull=False
    ).order_by('featured')

    return render(request, 'console/featured_content.html',
                  {'featured_content': featured_content})


@console_permission_required('project.can_edit_featured_content')
def add_featured(request):
    """
    List of news items
    """
    title, valid_search, projects = '', False, None
    # If we get a form submission, redirect to generate the querystring
    # in the url
    if 'title' in request.GET:
        form = forms.FeaturedForm(request.GET)
        if form.is_valid():
            title = form.cleaned_data['title']
            valid_search = True

        # Word boundary for different database engines
        wb = r'\b'
        if 'postgresql' in settings.DATABASES['default']['ENGINE']:
            wb = r'\y'

        projects = PublishedProject.objects.filter(
            title__iregex=r'{0}{1}{0}'.format(wb, title),
            featured__isnull=True
        )
    else:
        form = forms.FeaturedForm()

    return render(request, 'console/add_featured.html', {'title': title,
                                                         'projects': projects,
                                                         'form': form,
                                                         'valid_search': valid_search})


@console_permission_required('project.can_view_project_guidelines')
def guidelines_review(request):
    """
    Guidelines for reviewers.
    """
    return render(request, 'console/guidelines_review.html',
                  {'guidelines_review_nav': True})


@permission_required('training.can_view_course_guidelines', raise_exception=True)
def guidelines_course(request):
    """
    Guidelines for course creators.
    """
    return render(request, 'console/guidelines_course.html',
                  {'guidelines_course_nav': True})


def _stats_csv_response(filename, headers, rows):
    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    writer = csv.writer(response)
    writer.writerow(headers)
    writer.writerows(rows)
    return response


def _editorial_trend_context(request):
    """Monthly time to first decision for the selected dates."""
    today = timezone.localdate()
    form = UsageDateForm({'start_date': today.replace(month=1, day=1), 'end_date': today, **request.GET.dict()})
    context = {'report_form': form}
    if not form.is_valid():
        return None, context
    start, end = form.cleaned_data['start_date'], form.cleaned_data['end_date']
    report = editorial_trend(start, end)
    if request.GET.get('export') == 'monthly':
        return report_csv(report), context
    context.update({'report': report, 'trend_export_query': urlencode(
        {'start_date': start.isoformat(), 'end_date': end.isoformat(), 'export': 'monthly'})})
    return None, context


@console_permission_required('project.can_view_stats')
def editorial_stats(request):
    """
    Editorial stats for reviewers.
    """
    stats = editorial_annual_stats()
    # The full annual history does not depend on the selected dates.
    if request.GET.get('export') == 'csv':
        return _stats_csv_response(
            'editorial-stats.csv',
            ['Year', 'Total publications', 'Submission to assignment of editor (median days)',
             'Submission to final publication (median days)', 'Submission to first decision (median days)'],
            ([year, *values] for year, values in sorted(stats.items())),
        )
    response, operational = _editorial_trend_context(request)
    if response is not None:
        return response
    form = operational['report_form']
    valid_dates = form.is_valid()
    period_stats = OrderedDict()
    period_query = ''
    start, end = None, None
    if valid_dates:
        start, end = form.cleaned_data['start_date'], form.cleaned_data['end_date']
        start_bound, end_bound = date_bounds(start, end)
        period_stats = editorial_annual_stats(start_bound, end_bound)
        period_query = urlencode({'start_date': start.isoformat(), 'end_date': end.isoformat(),
                                  'export': 'review-period'})
        if request.GET.get('export') == 'review-period':
            return _stats_csv_response(
                'editorial-selected-period-stats.csv',
                ['Year', 'Total publications', 'Submission to assignment of editor (median days)',
                 'Submission to final publication (median days)', 'Submission to first decision (median days)',
                 'Start date', 'End date'],
                ([year, *values, start, end] for year, values in period_stats.items()),
            )

    review_page = Paginator(list(reversed(stats.items())), 5).get_page(request.GET.get('review_page'))
    review_query = request.GET.copy()
    review_query.pop('review_page', None)
    review_query.pop('export', None)
    review_links = {}
    for direction, available, number in (
            ('previous', review_page.has_previous(), review_page.number - 1),
            ('next', review_page.has_next(), review_page.number + 1)):
        if available:
            review_query['review_page'] = number
            review_links[direction + '_url'] = f'?{review_query.urlencode()}#time-to-review'
    colors, markers = ['#2563eb', '#ea580c', '#15803d'], ['circle', 'square', 'triangle']
    chart_base = {'labels': [str(year) for year in period_stats], 'integer': False,
                  'partial': partial_periods([str(year) for year in period_stats], start, end, 'year')
                  if valid_dates else [],
                  'period_unit': 'year', 'partial_through': end.isoformat() if end else ''}
    duration_series = [
        {'name': name, 'values': [values[index] for values in period_stats.values()], 'color': color, 'marker': marker}
        for index, name, color, marker in zip(
            (1, 2, 3), ('Submission to assignment of editor', 'Submission to final publication',
                        'Submission to first decision'), colors, markers)
    ]
    review_charts = {
        'volume': {**chart_base, 'integer': True, 'legend': False, 'series': [
            {'name': 'Publications', 'values': [values[0] for values in period_stats.values()], 'color': '#475569'}]},
        'duration': {**chart_base, 'plot_height': 320, 'interactive_legend': True,
                     'legend_title': 'Visible processing intervals', 'series': duration_series},
    }
    return render(request, 'console/editorial_stats.html', {
                  'submenu': 'editorial', 'stats': stats, 'review_page': review_page,
                  'review_charts': review_charts, 'review_links': review_links,
                  'review_period_query': period_query, 'review_period_stats': period_stats,
                  'review_partial': any(chart_base['partial']), **operational},
                  status=200 if operational['report_form'].is_valid() else 400)


@console_permission_required('project.can_view_stats')
def credentialing_stats(request):
    """
    Credentialing metrics.
    """
    export = request.GET.get('export')
    if export == 'annual':
        return report_csv(credential_annual_report(credential_annual_stats()))
    if export == 'csv':
        response = report_csv(credential_summary_report(credential_annual_stats()))
        response['Content-Disposition'] = 'attachment; filename="credentialing-stats.csv"'
        return response
    today = timezone.localdate()
    form = UsageDateForm({'start_date': today.replace(month=1, day=1), 'end_date': today, **request.GET.dict()})
    context = {'submenu': 'credential', 'report_form': form}
    if not form.is_valid():
        return render(request, 'console/credentialing_stats.html', context, status=400)
    stats = credential_annual_stats()
    context['stats'] = stats
    start, end = form.cleaned_data['start_date'], form.cleaned_data['end_date']
    panels = credential_chart_panels(start, end, stats, timezone.now())
    annual = {panel['id']: panel for panel in panels['annual_panels']}
    annual['credentialing-annual-outcomes'].update(
        export='annual', table_template='console/credential_annual_outcomes_table.html')
    annual['credentialing-annual-days']['table_template'] = 'console/credential_annual_durations_table.html'
    all_panels = [*panels['monthly_panels'], panels['queue_panel'],
                  *panels['reapplication_panels'], *panels['annual_panels']]
    for panel in all_panels:
        dated = {'start_date': start.isoformat(), 'end_date': end.isoformat()} if panel['start_date'] else {}
        if panel.get('snapshot'):
            dated = {}
        panel['export_query'] = urlencode({**dated, 'export': panel['export']})
        if any(panel['chart'].get('partial', [])):
            panel['partial_note'] = 'Partial ' + panel['chart'].get('period_unit', 'month')
        if export == panel['export']:
            return report_csv(panel)
    if export == 'reapplication-summary':
        return credential_reapplication_csv(panels['reapplication_panels'])
    context.update(panels)
    context['report'] = panels['monthly_panels'][0]
    return render(request, 'console/credentialing_stats.html', context)


@console_permission_required('project.can_view_stats')
def submission_stats(request):
    export_table = request.GET.get('table', 'monthly')
    if request.GET.get('export') == 'csv' and export_table not in ('monthly', 'yearly'):
        raise Http404('Unknown statistics table')

    stats = OrderedDict()
    monthly_periods = {}
    todays_date = timezone.localdate()
    all_projects = [PublishedProject.objects.filter(is_legacy=False), ActiveProject.objects.all()]
    cur_year = todays_date.year
    cur_month = todays_date.month

    # Get last 18 months and initialize all counts to zero
    for i in range(0, 18):
        if cur_year not in stats:
            stats[cur_year] = OrderedDict()
        month = datetime(cur_year, cur_month, 1).strftime("%B")
        stats[cur_year][month] = [0, 0, 0, 0, 0]
        monthly_periods[(cur_year, month)] = f'{cur_year:04d}-{cur_month:02d}'
        cur_month -= 1
        if cur_month == 0:
            cur_month = 12
            cur_year -= 1

    # Initialize yearly counts for the last 6 years:
    # [created, submitted, resubmitted, published, rejected]
    yearly_stats = OrderedDict()
    for y in range(todays_date.year, todays_date.year - 6, -1):
        yearly_stats[y] = [0, 0, 0, 0, 0]

    # Get all active and published projects and store their milestone datetimes
    for project_set in all_projects:

        # Get times when projects were created
        for project in project_set:
            created = timezone.localtime(project.creation_datetime)
            create_yr = created.year
            create_mo = created.strftime("%B")
            if create_yr in stats and create_mo in stats[create_yr]:
                stats[create_yr][create_mo][0] += 1
            if create_yr in yearly_stats:
                yearly_stats[create_yr][0] += 1

            # Get times when projects were submitted and count unique submissions vs. resubmissions
            edit_logs = project.edit_log_history()
            for log in edit_logs:
                submitted = timezone.localtime(log.submission_datetime)
                sub_date_yr = submitted.year
                sub_date_mo = submitted.strftime("%B")
                idx = 2 if log.is_resubmission else 1
                if sub_date_yr in stats and sub_date_mo in stats[sub_date_yr]:
                    stats[sub_date_yr][sub_date_mo][idx] += 1
                if sub_date_yr in yearly_stats:
                    yearly_stats[sub_date_yr][idx] += 1

                # Get times when projects were rejected, if applicable
                if log.decision == 0 and log.decision_datetime:
                    decided = timezone.localtime(log.decision_datetime)
                    reject_yr = decided.year
                    reject_mo = decided.strftime("%B")
                    if reject_yr in stats and reject_mo in stats[reject_yr]:
                        stats[reject_yr][reject_mo][4] += 1
                    if reject_yr in yearly_stats:
                        yearly_stats[reject_yr][4] += 1

            # Get times when projects were published, if applicable
            try:
                published = timezone.localtime(project.publish_datetime)
                pub_yr = published.year
                pub_mo = published.strftime("%B")
                if pub_yr in stats and pub_mo in stats[pub_yr]:
                    stats[pub_yr][pub_mo][3] += 1
                if pub_yr in yearly_stats:
                    yearly_stats[pub_yr][3] += 1
            except AttributeError:
                pass

    if request.GET.get('export') == 'csv':
        headers = ['Year', 'Created', 'Submitted', 'Resubmitted', 'Published', 'Rejected']
        if export_table == 'yearly':
            return _stats_csv_response(
                f'submission-yearly-stats-{todays_date:%Y-%m-%d}.csv', [*headers, 'Period coverage'],
                ([year, *values, 'Partial year' if year == todays_date.year else 'Full year']
                 for year, values in sorted(yearly_stats.items())),
            )
        return _stats_csv_response(
            f'submission-monthly-stats-{todays_date:%Y-%m-%d}.csv',
            ['Period (YYYY-MM)', headers[0], 'Month', *headers[1:], 'Period coverage'],
            ([monthly_periods[(year, month)], year, month, *values,
              'Partial month' if monthly_periods[(year, month)] == todays_date.strftime('%Y-%m') else 'Full month']
             for year, months in reversed(stats.items()) for month, values in reversed(months.items())),
        )

    def activity_charts(rows, partial, unit):
        labels = [row[0] for row in rows]
        series = [
            {'name': name, 'values': [row[index + 1] for row in rows], 'color': color, 'marker': marker}
            for index, (name, color, marker) in enumerate([
                ('Created', '#475569', 'circle'), ('Submitted', '#2563eb', 'circle'),
                ('Resubmitted', '#ea580c', 'square'), ('Published', '#15803d', 'triangle'),
                ('Rejected', '#b91c1c', 'diamond'),
            ])
        ]
        base = {'labels': labels, 'partial': partial, 'integer': True, 'period_unit': unit,
                'partial_through': todays_date.isoformat()}
        return {'created': {**base, 'legend': False, 'series': series[:1]},
                'activity': {**base, 'series': series[1:], 'interactive_legend': True,
                             'legend_title': 'Visible project activities', 'plot_height': 320},
                'start_date': labels[0] + ('-01' if unit == 'month' else '-01-01')}

    monthly_rows = [[monthly_periods[(year, month)], *values]
                    for year, months in reversed(stats.items()) for month, values in reversed(months.items())]
    yearly_rows = [[str(year), *values] for year, values in sorted(yearly_stats.items())]
    monthly_charts = activity_charts(monthly_rows, [row[0] == todays_date.strftime('%Y-%m') for row in monthly_rows],
                                     'month')
    yearly_charts = activity_charts(yearly_rows, [row[0] == str(todays_date.year) for row in yearly_rows], 'year')

    form = UsageDateForm({'start_date': todays_date.replace(month=1, day=1),
                          'end_date': todays_date, **request.GET.dict()})
    sections = []
    if form.is_valid():
        start, end = form.cleaned_data['start_date'], form.cleaned_data['end_date']
        sections = submission_profile_sections(start, end)
        if request.GET.get('export') == 'contributor-data':
            section = next((item for item in sections if item['profile_id'] == request.GET.get('section')), None)
            if section is None:
                raise Http404('Unknown contributor chart')
            export_section = {**section, 'rows': section['export_rows']}
            response = usage_csv([export_section], start, end)
            response['Content-Disposition'] = f'attachment; filename="{section["profile_id"]}.csv"'
            return response

    return render(request, 'console/submission_stats.html',
                  {'submenu': 'submission', 'stats': stats, 'yearly_stats': yearly_stats,
                   'form': form, 'sections': sections, 'contributor_definition': CONTRIBUTOR_DEFINITION,
                   'snapshot_date': todays_date, 'current_month': todays_date.strftime('%B'),
                   'monthly_charts': monthly_charts, 'yearly_charts': yearly_charts,
                   'submission_definition': (
                       'Each column counts activity by its own date in the site time zone, not a creation cohort. '
                       'Created counts active and non-legacy published records, including unsubmitted drafts. '
                       'Submitted and Resubmitted count edit-log events by submission date, separated by the '
                       'resubmission flag. Rejected counts rejection decisions by decision date; Published counts '
                       'publication records by publication date. Contributor profiles instead count distinct versions '
                       'by their recorded first-submission date. '
                       'Milestones and edit-log events can differ in historical records; ratios between these '
                       'columns are not conversion rates. Charts run oldest to newest; tables run newest to oldest. '
                       'Legacy published projects are excluded from this report. '
                       'Changes in recorded activity may reflect '
                       'changes in recording practices; these reports do not establish the cause.')},
                  status=200 if form.is_valid() else 400)


@console_permission_required('project.can_view_stats')
def downloads(request):
    """
    Display page in the console with a list of downloadable CSVs.
    """
    return render(request, 'console/downloads.html',
                  {'submenu': 'submission'})


class Echo:
    """
    Used in StreamingHttpResponse to deliver large CSVs without timeout.
    """
    def write(self, value):
        """
        Write the value by returning it, instead of storing in a buffer.
        """
        return value


@console_permission_required('user.change_credentialapplication')
def download_users(request):
    """
    Delivers a CSV file containing data on users.
    """
    users = User.objects.select_related('profile').prefetch_related(
        Prefetch('credential_applications',
                 queryset=CredentialApplication.objects.filter(
                     status=CredentialApplication.Status.ACCEPTED
                 ).order_by('decision_datetime'),
                 to_attr='accepted_credentials'))

    # Annotate the newsletter address rather than querying it per user
    newsletter_emails = AssociatedEmail.objects.filter(
        user=OuterRef('pk'), is_verified=True, newsletter_subscribed=True)
    users = users.annotate(
        newsletter_email=Subquery(newsletter_emails.values('email')[:1]),
        newsletter_subscribed_at=Subquery(newsletter_emails.values('newsletter_subscribed_at')[:1]))

    # Use StreamingHttpResponse to stream data
    response = StreamingHttpResponse(
        (csv.writer(Echo(), quoting=csv.QUOTE_ALL).writerow(row) for row in generate_user_csv_data(users)),
        content_type='text/csv'
    )

    response['Content-Disposition'] = 'attachment; filename="users.csv"'
    return response


def generate_user_csv_data(users):
    """
    Generates user data for download
    """
    csv_header = ["user_id",
                  "username",
                  "join_date",
                  "last_login",
                  "registration_ip",
                  "is_active_user",
                  "primary_email",
                  "all_emails",
                  "first_names",
                  "last_name",
                  "full_name",
                  "affiliation",
                  "location",
                  "website",
                  "orcid_id",
                  "credentialing_status",
                  "credentialing_decision_date",
                  "credentialing_organization_name",
                  "credentialing_job_title",
                  "credentialing_city",
                  "credentialing_state_or_province",
                  "credentialing_country",
                  "credentialing_webpage",
                  "credentialing_reference_name",
                  "credentialing_reference_email",
                  "credentialing_reference_org",
                  "credentialing_reference_response",
                  "credentialing_research_summary",
                  "newsletter_email",
                  "newsletter_subscribed_at"]

    yield csv_header

    for user in users:
        credentials = user.credential_applications.filter(
            status=CredentialApplication.Status.ACCEPTED).order_by('decision_datetime').last()

        yield [user.id,
               user.username,
               user.join_date,
               user.last_login,
               user.registration_ip,
               user.is_active,
               user.email,
               ', '.join(user.get_emails()),
               user.profile.first_names,
               user.profile.last_name,
               user.profile.get_full_name(),
               user.profile.affiliation,
               user.profile.location,
               user.profile.website,
               user.get_orcid_id(),
               user.get_credentialing_status(),
               credentials.decision_datetime if credentials else None,
               credentials.organization_name if credentials else None,
               credentials.job_title if credentials else None,
               credentials.city if credentials else None,
               credentials.state_province if credentials else None,
               credentials.country if credentials else None,
               credentials.webpage if credentials else None,
               credentials.reference_name if credentials else None,
               credentials.reference_email if credentials else None,
               credentials.reference_organization if credentials else None,
               credentials.reference_response_text if credentials else None,
               credentials.research_summary if credentials else None,
               user.newsletter_email,
               user.newsletter_subscribed_at,
               ]


@console_permission_required('user.change_credentialapplication')
def download_projects(request):
    """
    Delivers a CSV file containing data on published projects.
    """
    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = 'attachment; filename="projects.csv"'

    writer = csv.writer(response, quoting=csv.QUOTE_ALL)
    writer.writerow(["project_id",
                     "core_project_id",
                     "project_slug",
                     "resource_type_id",
                     "resource_type",
                     "version",
                     "publish_date",
                     "has_other_versions",
                     "version_order",
                     "is_latest_version",
                     "project_doi",
                     "core_project_doi",
                     "full_description",
                     "submitting_author_id",
                     "title",
                     "abstract",
                     "background",
                     "methods",
                     "content_description",
                     "usage_notes",
                     "installation",
                     "acknowledgements",
                     "conflicts_of_interest",
                     "release_notes",
                     "short_description",
                     "access_policy",
                     "license",
                     "data_use_agreement",
                     "signed_dua_count",
                     "storage_size_mb",
                     "project_home_page",
                     "ethics_statement",
                     "corresponding_author_id",
                     "author_ids",
                     "associated_paper",
                     "associated_paper_url",
                     ])

    projects = PublishedProject.objects.all()

    # Function to process and sanitize HTML content
    def clean_html(html_content):
        text = html2text(html_content)
        text = text.replace('\n', ' ').replace('"', '""')
        return text.strip()

    for project in projects:
        authors = project.authors.all().order_by('display_order')
        publication = project.publications.first()

        project_data = [project.id,
                        project.core_project.id,
                        project.slug,
                        project.resource_type_id,
                        project.resource_type.name,
                        project.version,
                        project.publish_datetime,
                        project.has_other_versions,
                        project.version_order,
                        project.is_latest_version,
                        project.doi,
                        project.core_project.doi,
                        clean_html(project.full_description),
                        ', '.join(str(author.id) for author in authors if author.is_submitting),
                        project.title,
                        clean_html(project.abstract),
                        clean_html(project.background),
                        clean_html(project.methods),
                        clean_html(project.content_description),
                        clean_html(project.usage_notes),
                        clean_html(project.installation),
                        clean_html(project.acknowledgements),
                        clean_html(project.conflicts_of_interest),
                        clean_html(project.release_notes),
                        project.short_description,
                        project.access_policy,
                        project.license,
                        project.dua,
                        DUASignature.objects.filter(project=project.id).count(),
                        round(project.main_storage_size / 1000000, 1),
                        project.project_home_page,
                        clean_html(project.ethics_statement),
                        ', '.join(str(author.id) for author in authors if author.is_corresponding),
                        ', '.join(str(author.id) for author in authors),
                        publication.citation if publication else None,
                        publication.url if publication else None,
                        ]

        writer.writerow(project_data)
    return response


@console_permission_required('user.change_credentialapplication')
def download_projects_view_counts(request):
    """
    Delivers a CSV file containing unique registered project views per published project.
    """
    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = 'attachment; filename="projects_views_counts.csv"'

    writer = csv.writer(response, quoting=csv.QUOTE_ALL)
    writer.writerow(["title",
                     "project_slug",
                     "resource_type",
                     "DOI (latest version)",
                     "current_version",
                     "count_current_version",
                     "count_all_versions",
                     ])

    projects = PublishedProject.objects.filter(is_latest_version=True).select_related(
        'resource_type', 'core_project',
    )
    current_counts = dict(projects.order_by().values('id').annotate(
        viewers=Count('logs__user', distinct=True, filter=Q(logs__category=LogCategory.ACCESS)),
    ).values_list('id', 'viewers'))
    # Count each registered user once across every published version of a slug.
    all_counts = dict(PublishedProject.objects.filter(
        slug__in=projects.values('slug'),
    ).order_by().values('slug').annotate(
        viewers=Count('logs__user', distinct=True, filter=Q(logs__category=LogCategory.ACCESS)),
    ).values_list('slug', 'viewers'))

    for project in projects:
        project_data = [project.title,
                        project.slug,
                        project.resource_type.name,
                        f"https://doi.org/{project.core_project.doi}" if project.core_project.doi else None,
                        project.version,
                        current_counts[project.id],
                        all_counts[project.slug],
                        ]

        writer.writerow(project_data)
    return response


@console_permission_required('user.change_credentialapplication')
def download_published_authors(request):
    """
    Delivers a CSV file containing data on published authors.
    """
    authors = PublishedAuthor.objects.all()
    response = StreamingHttpResponse(
        (csv.writer(Echo(), quoting=csv.QUOTE_ALL).writerow(row) for row in get_published_authors(authors)),
        content_type='text/csv'
    )

    response['Content-Disposition'] = 'attachment; filename="published_authors.csv"'
    return response


def get_published_authors(authors):
    """
    Generates published author data for download
    """
    csv_header = ["published_author_id",
                  "project_id",
                  "user_id",
                  "first_names",
                  "last_name",
                  "corresponding_email",
                  "all_emails",
                  "affiliations",
                  "approval_datetime",
                  "is_corresponding",
                  "is_submitting",
                  "display_order"
                  ]
    yield csv_header

    for author in authors:

        yield [author.id,
               author.project.id,
               author.user.id,
               author.first_names,
               author.last_name,
               author.corresponding_email,
               ', '.join(author.user.get_emails()),
               '; '.join([a.name for a in author.affiliations.all()]),
               author.approval_datetime,
               author.is_corresponding,
               author.is_submitting,
               author.display_order
               ]


@console_permission_required('project.can_view_access_logs')
def download_credentialed_users(request):
    """
    CSV create and download for database access.
    """
    # Create the HttpResponse object with the appropriate CSV header.
    project_access = DUASignature.objects.filter(project__access_policy=AccessPolicy.CREDENTIALED)
    added = []
    dua_info_csv = [[
        'First name',
        'Last name',
        'E-mail',
        'Institution',
        'Country',
        'MIMIC approval date',
        'eICU approval date',
        'General research area for which the data will be used'
    ]]
    for person in project_access:
        application = person.user.credential_applications.last()
        mimic_signature_date = eicu_signature_date = None
        if 'mimic' in person.project.slug:
            mimic_signature_date = person.sign_datetime
        elif 'eicu' in person.project.slug:
            eicu_signature_date = person.sign_datetime
        if person.user.id in added:
            for index, item in enumerate(dua_info_csv):
                if item[2] == person.user.email and item[5] == None:
                    dua_info_csv[index][5] = mimic_signature_date
                elif item[2] == person.user.email and item[6] == None:
                    dua_info_csv[index][6] = eicu_signature_date
        else:
            if application:
                dua_info_csv.append([person.user.profile.first_names,
                                     person.user.profile.last_name, person.user.email,
                                     application.organization_name, application.country,
                                     mimic_signature_date, eicu_signature_date,
                                     application.research_summary])
                added.append(person.user.id)
            else:
                legacy = LegacyCredential.objects.filter(migrated_user_id=person.user.id)
                if legacy:
                    legacy = legacy.get()
                    dua_info_csv.append([person.user.profile.first_names,
                                         person.user.profile.last_name, person.user.email,
                                         'Legacy User', legacy.country,
                                         legacy.mimic_approval_date, legacy.eicu_approval_date,
                                         legacy.info])
                    added.append(person.user.id)
                else:
                    LOGGER.info("Failed locating information of user {}".format(
                        person.user.id))

    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = 'attachment; filename="credentialed_users.csv"'
    writer = csv.writer(response)
    for item in dua_info_csv:
        writer.writerow(item)

    return response


@console_permission_required('project.can_view_access_logs')
def project_access_manage(request, pid):
    projects = PublishedProject.objects.prefetch_related('duasignature_set__user__profile')
    c_project = get_object_or_404(projects, id=pid, access_policy=AccessPolicy.CREDENTIALED)

    return render(request, 'console/project_access_manage.html', {
        'c_project': c_project, 'project_members': c_project.duasignature_set.all(),
    })


@console_permission_required('project.can_view_access_logs')
def project_access_requests_list(request):
    projects = PublishedProject.objects.filter(access_policy=AccessPolicy.CONTRIBUTOR_REVIEW).annotate(
        access_requests_count=Count('data_access_requests')
    ).order_by('-title')

    q = request.GET.get('q')
    if q:
        projects = projects.filter(title__icontains=q)

    projects = paginate(request, projects, 50)

    return render(request, 'console/project_access_requests_list.html', {
        'projects': projects
    })


@console_permission_required('project.can_view_access_logs')
def project_access_requests_detail(request, pk):
    project = get_object_or_404(PublishedProject, access_policy=AccessPolicy.CONTRIBUTOR_REVIEW, pk=pk)
    access_requests = DataAccessRequest.objects.filter(project=project)

    q = request.GET.get('q')
    if q:
        access_requests = access_requests.filter(requester__username__icontains=q)

    access_requests = access_requests.order_by('-request_datetime')
    access_requests = paginate(request, access_requests, 50)

    return render(request, 'console/project_access_requests_detail.html', {
        'project': project, 'access_requests': access_requests
    })


@console_permission_required('project.can_view_access_logs')
def access_request(request, pk):
    access_request = get_object_or_404(DataAccessRequest, pk=pk)

    return render(request, 'console/access_request.html', {'access_request': access_request})


@console_permission_required('project.can_view_access_logs')
def project_access_logs(request):
    c_projects = PublishedProject.objects.annotate(
        log_count=Count('logs', filter=Q(logs__category=LogCategory.ACCESS)))

    access_policy = request.GET.get('accessPolicy')
    if access_policy:
        c_projects = c_projects.filter(access_policy=access_policy)

    q = request.GET.get('q')
    if q is not None:
        c_projects = c_projects.filter(title__icontains=q)

    c_projects = paginate(request, c_projects, 50)

    return render(request, 'console/project_access_logs.html', {
        'c_projects': c_projects,
    })


@console_permission_required('project.can_view_access_logs')
def project_access_logs_detail(request, pid):
    c_project = get_object_or_404(PublishedProject, id=pid)
    logs = (
        c_project.logs.filter(category=LogCategory.ACCESS)
        .order_by("-creation_datetime")
        .select_related("user__profile")
        .annotate(duration=F("last_access_datetime") - F("creation_datetime"))
    )

    user = request.GET.get('user')
    if user:
        logs = logs.filter(user=user)

    start_date = request.GET.get('startDate')
    end_date = request.GET.get('endDate')
    if start_date and end_date:
        logs = logs.filter(creation_datetime__gte=start_date, creation_datetime__lte=end_date)

    logs = paginate(request, logs, 50)

    user_filter_form = UserFilterForm()

    return render(request, 'console/project_access_logs_detail.html', {
        'c_project': c_project, 'logs': logs,
        'user_filter_form': user_filter_form
    })


@console_permission_required('project.can_view_access_logs')
def download_project_accesses(request, pk):
    headers = ['User', 'Email address', 'First access', 'Last access', 'Duration', 'Count']

    data = (
        AccessLog.objects.filter(
            content_type=ContentType.objects.get_for_model(PublishedProject), object_id=pk
        )
        .select_related("user__profile")
        .annotate(duration=F("last_access_datetime") - F("creation_datetime"))
    )

    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = f'attachment; filename="project_{pk}_accesses.csv"'

    writer = csv.writer(response)
    writer.writerow(headers)

    for row in data:
        writer.writerow([
            row.user.get_full_name(),
            row.user.email,
            row.creation_datetime.strftime('%m/%d/%Y, %I:%M:%S %p'),
            row.last_access_datetime.strftime('%m/%d/%Y, %I:%M:%S %p'),
            str(row.duration).split('.')[0],
            row.count
        ])

    return response


@console_permission_required('project.can_view_access_logs')
def user_access_logs(request):
    users = (
        User.objects.filter(is_active=True)
        .select_related("profile")
        .annotate(logs_count=Count("logs", filter=Q(logs__category=LogCategory.ACCESS)))
    )

    q = request.GET.get('q')
    if q:
        for query in q.split('+'):
            users = users.filter(
                Q(username__icontains=query)
                | Q(profile__first_names__icontains=query)
                | Q(profile__last_name__icontains=query)
            )

    users = paginate(request, users, 50)

    return render(request, 'console/user_access_logs.html', {
        'users': users,
    })


@console_permission_required('project.can_view_access_logs')
def user_access_logs_detail(request, pid):
    user = get_object_or_404(User, id=pid, is_active=True)
    logs = (
        user.logs.filter(category=LogCategory.ACCESS)
        .order_by("-creation_datetime")
        .prefetch_related("project")
        .annotate(duration=F("last_access_datetime") - F("creation_datetime"))
    )

    project = request.GET.get('project')
    if project:
        logs = logs.filter(object_id=project, content_type=ContentType.objects.get_for_model(PublishedProject))

    start_date = request.GET.get('startDate')
    end_date = request.GET.get('endDate')
    if start_date and end_date:
        logs = logs.filter(creation_datetime__gte=start_date, creation_datetime__lte=end_date)

    logs = paginate(request, logs, 50)

    project_filter_form = ProjectFilterForm()

    return render(request, 'console/user_access_logs_detail.html', {
        'user': user, 'logs': logs,
        'project_filter_form': project_filter_form
    })


@console_permission_required('project.can_view_access_logs')
def download_user_accesses(request, pk):
    headers = ['Project name', 'First access', 'Last access', 'Duration', 'Count']

    data = (
        AccessLog.objects.filter(user=pk).select_related('user__profile')
        .annotate(duration=F('last_access_datetime') - F('creation_datetime'))
    )

    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = f'attachment; filename="user_{pk}_logs.csv"'

    writer = csv.writer(response)
    writer.writerow(headers)

    for row in data:
        writer.writerow([
            row.project,
            row.creation_datetime.strftime('%m/%d/%Y, %I:%M:%S %p'),
            row.last_access_datetime.strftime('%m/%d/%Y, %I:%M:%S %p'),
            str(row.duration).split('.')[0],
            row.count
        ])

    return response


@console_permission_required('project.can_view_access_logs')
def gcp_signed_urls_logs(request):
    projects = ActiveProject.objects.annotate(
        log_count=Count('logs', filter=Q(logs__category=LogCategory.GCP)))

    q = request.GET.get('q')
    if q:
        projects = projects.filter(title__icontains=q)

    projects = paginate(request, projects, 50)

    return render(request, 'console/gcp_logs.html', {
        'projects': projects,
    })


@console_permission_required('project.can_view_access_logs')
def gcp_signed_urls_logs_detail(request, pk):
    project = get_object_or_404(ActiveProject, pk=pk)
    logs = project.logs.order_by('-creation_datetime').prefetch_related('project').annotate(
        duration=F('last_access_datetime') - F('creation_datetime'))

    logs = paginate(request, logs, 50)

    return render(request, 'console/gcp_logs_detail.html', {
        'project': project, 'logs': logs,
    })


@console_permission_required('project.can_view_access_logs')
def download_signed_urls_logs(request, pk):
    headers = ['User', 'Email address', 'First access', 'Last access', 'Duration', 'Data', 'Count']

    data = GCPLog.objects.filter(
        content_type=ContentType.objects.get_for_model(ActiveProject),
        object_id=pk
    ).select_related('user__profile').annotate(
        duration=F('last_access_datetime') - F('creation_datetime')
    )

    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = f'attachment; filename="project_{pk}_signed_urls.csv"'

    writer = csv.writer(response)
    writer.writerow(headers)

    for row in data:
        writer.writerow([
            row.user.get_full_name(),
            row.user.email,
            row.creation_datetime.strftime('%m/%d/%Y, %I:%M:%S %p'),
            row.last_access_datetime.strftime('%m/%d/%Y, %I:%M:%S %p'),
            str(row.duration).split('.')[0],
            row.data,
            row.count
        ])

    return response


# ---------------------- DUA Logs Views ---------------------- #


@console_permission_required('project.can_view_access_logs')
def dua_logs(request):
    """
    List credentialed published projects with their DUA signature counts.
    """
    projects = PublishedProject.objects.filter(
        access_policy=AccessPolicy.CREDENTIALED
    ).annotate(
        dua_count=Count('duasignature')
    ).order_by('-publish_datetime')

    q = request.GET.get('q')
    if q:
        projects = projects.filter(title__icontains=q)

    projects = paginate(request, projects, 50)

    return render(request, 'console/dua_logs.html', {
        'projects': projects,
    })


@console_permission_required('project.can_view_access_logs')
def dua_logs_detail(request, pk):
    """
    Show DUA signatures for a specific credentialed project.
    """
    project = get_object_or_404(
        PublishedProject, pk=pk, access_policy=AccessPolicy.CREDENTIALED
    )
    signatures = (
        DUASignature.objects.filter(project=project)
        .select_related('user__profile')
        .order_by('-sign_datetime')
    )

    user = request.GET.get('user')
    if user:
        signatures = signatures.filter(user=user)

    start_date = request.GET.get('startDate')
    end_date = request.GET.get('endDate')
    if start_date and end_date:
        signatures = signatures.filter(
            sign_datetime__gte=start_date, sign_datetime__lte=end_date
        )

    signatures = paginate(request, signatures, 50)
    user_filter_form = UserFilterForm()

    return render(request, 'console/dua_logs_detail.html', {
        'project': project,
        'signatures': signatures,
        'user_filter_form': user_filter_form,
    })


@console_permission_required('project.can_view_access_logs')
def download_dua_signatures(request, pk):
    """
    Download CSV of DUA signatures for a specific project.
    """
    project = get_object_or_404(
        PublishedProject, pk=pk, access_policy=AccessPolicy.CREDENTIALED
    )
    headers = ['User', 'Email address', 'Sign datetime']

    signatures = (
        DUASignature.objects.filter(project=project)
        .select_related('user__profile')
        .order_by('-sign_datetime')
    )

    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = (
        f'attachment; filename="project_{pk}_dua_signatures.csv"'
    )

    writer = csv.writer(response)
    writer.writerow(headers)

    for sig in signatures:
        writer.writerow([
            sig.user.get_full_name(),
            sig.user.email,
            sig.sign_datetime.strftime('%m/%d/%Y, %I:%M:%S %p'),
        ])

    return response


@console_permission_required('project.can_view_access_logs')
def download_all_dua_signatures(request):
    """
    Download CSV of all DUA signatures across all credentialed projects.
    """
    headers = [
        'Project', 'Project slug', 'Version',
        'User', 'Email address', 'Sign datetime',
    ]

    signatures = (
        DUASignature.objects.filter(
            project__access_policy=AccessPolicy.CREDENTIALED
        )
        .select_related('user__profile', 'project')
        .order_by('project__title', '-sign_datetime')
    )

    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = (
        'attachment; filename="all_dua_signatures.csv"'
    )

    writer = csv.writer(response)
    writer.writerow(headers)

    for sig in signatures:
        writer.writerow([
            sig.project.title,
            sig.project.slug,
            sig.project.version,
            sig.user.get_full_name(),
            sig.user.email,
            sig.sign_datetime.strftime('%m/%d/%Y, %I:%M:%S %p'),
        ])

    return response


@method_decorator(console_permission_required('user.can_view_admin_console'), name='dispatch')
class UserAutocomplete(autocomplete.Select2QuerySetView):
    def get_queryset(self):
        """
        Get all active users with usernames that match the request string,
        excluding the user who is doing the search.
        """
        qs = User.objects.filter(is_active=True)

        if self.q:
            for query in self.q.split('+'):
                qs = qs.filter(
                    Q(username__icontains=query)
                    | Q(profile__first_names__icontains=query)
                    | Q(profile__last_name__icontains=query)
                )

        return qs


class ProjectAutocomplete(autocomplete.Select2QuerySetView):
    def get_queryset(self):
        """
        Get all active users with usernames that match the request string,
        excluding the user who is doing the search.
        """
        qs = PublishedProject.objects.all()

        if self.q:
            qs = qs.filter(title__icontains=self.q)

        return qs


@console_permission_required('user.change_credentialapplication')
def known_references(request):
    """
    List all known references with he option of removing the contact date
    """
    user = request.user

    if 'remove_known_ref' in request.POST and \
       request.POST['remove_known_ref'].isdigit():
        try:
            application = CredentialApplication.objects.get(
                id=request.POST['remove_known_ref'])
            application.remove_contact_reference()
            LOGGER.info('User {0} removed reference contacted for application \
                {1}'.format(user, application.id))
            messages.success(request, 'The reference contacted has been removed.')
        except CredentialApplication.DoesNotExist:
            pass

    all_known_ref = CredentialApplication.objects.select_related('user__profile').filter(
        reference_contact_datetime__isnull=False).order_by(
        '-reference_contact_datetime')

    all_known_ref = paginate(request, all_known_ref, 50)

    return render(request, 'console/known_references.html', {
        'all_known_ref': all_known_ref,
    })


@console_permission_required('redirects.view_redirect')
def view_redirects(request):
    """
    Display a list of redirected URLs.
    """
    redirects = Redirect.objects.all().order_by("old_path")
    return render(
        request,
        'console/redirects.html',
        {'redirects': redirects})


@console_permission_required('physionet.change_frontpagebutton')
def frontpage_buttons(request):

    if request.method == 'POST':
        up = request.POST.get('up')
        if up:
            front_page_button = get_object_or_404(FrontPageButton, pk=up)
            front_page_button.move_up()

        down = request.POST.get('down')
        if down:
            front_page_button = get_object_or_404(FrontPageButton, pk=down)
            front_page_button.move_down()
        return HttpResponseRedirect(reverse('frontpage_buttons'))

    frontpage_buttons = FrontPageButton.objects.all()
    return render(
        request,
        'console/frontpage_button/index.html',
        {'frontpage_buttons': frontpage_buttons})


@console_permission_required('physionet.change_frontpagebutton')
def frontpage_button_add(request):
    if request.method == 'POST':
        frontpage_button_form = forms.FrontPageButtonForm(data=request.POST)
        if frontpage_button_form.is_valid():
            frontpage_button_form.save()
            messages.success(request, "The frontpage button was successfully created.")
            return HttpResponseRedirect(reverse('frontpage_buttons'))
    else:
        frontpage_button_form = forms.FrontPageButtonForm()

    return render(
        request,
        'console/frontpage_button/add.html',
        {'frontpage_button_form': frontpage_button_form},
    )


@console_permission_required('physionet.change_frontpagebutton')
def frontpage_button_edit(request, button_pk):

    frontpage_button = get_object_or_404(FrontPageButton, pk=button_pk)
    if request.method == 'POST':
        frontpage_button_form = forms.FrontPageButtonForm(instance=frontpage_button, data=request.POST)
        if frontpage_button_form.is_valid():
            frontpage_button_form.save()
            messages.success(request, "The front page was successfully edited.")
            return HttpResponseRedirect(reverse('frontpage_buttons'))
    else:
        frontpage_button_form = forms.FrontPageButtonForm(instance=frontpage_button)

    return render(
        request,
        'console/frontpage_button/edit.html',
        {
            'frontpage_button_form': frontpage_button_form,
            'button': frontpage_button
        }
    )


@console_permission_required('physionet.change_frontpagebutton')
def frontpage_button_delete(request, button_pk):
    frontpage_button = get_object_or_404(FrontPageButton, pk=button_pk)
    if request.method == 'POST':
        frontpage_button.delete()
        messages.success(request, "The front page button was successfully deleted.")

    return HttpResponseRedirect(reverse('frontpage_buttons'))


@console_permission_required('physionet.change_staticpage')
def static_pages(request):
    if request.method == 'POST':
        up = request.POST.get('up')
        if up:
            page = get_object_or_404(StaticPage, pk=up)
            page.move_up()

        down = request.POST.get('down')
        if down:
            page = get_object_or_404(StaticPage, pk=down)
            page.move_down()
        return HttpResponseRedirect(reverse('static_pages'))

    pages = StaticPage.objects.all().order_by("nav_order")
    return render(
        request,
        'console/static_page/index.html',
        {'pages': pages})


@console_permission_required('physionet.change_staticpage')
def static_page_add(request):
    if request.method == 'POST':
        static_page_form = forms.StaticPageForm(data=request.POST)
        if static_page_form.is_valid():
            static_page_form.save()
            messages.success(request, "The static page was successfully created.")
            return HttpResponseRedirect(reverse('static_pages'))
    else:
        static_page_form = forms.StaticPageForm()

    return render(
        request,
        'console/static_page/add.html',
        {'static_page_form': static_page_form},
    )


@console_permission_required('physionet.change_staticpage')
def static_page_edit(request, page_pk):

    static_page = get_object_or_404(StaticPage, pk=page_pk)
    if request.method == 'POST':
        static_page_form = forms.StaticPageForm(instance=static_page, data=request.POST)
        if static_page_form.is_valid():
            static_page_form.save()
            messages.success(request, "The static page was successfully edited.")
            return HttpResponseRedirect(reverse('static_pages'))
    else:
        static_page_form = forms.StaticPageForm(instance=static_page)

    return render(
        request,
        'console/static_page/edit.html',
        {'static_page_form': static_page_form, 'page': static_page},
    )


@console_permission_required('physionet.change_staticpage')
def static_page_delete(request, page_pk):
    static_page = get_object_or_404(StaticPage, pk=page_pk)
    if request.method == 'POST':
        static_page.delete()
        messages.success(request, "The static page was successfully deleted.")

    return HttpResponseRedirect(reverse('static_pages'))


@console_permission_required('physionet.change_staticpage')
def static_page_sections(request, page_pk):
    static_page = get_object_or_404(StaticPage, pk=page_pk)
    if request.method == 'POST':
        section_form = forms.SectionForm(data=request.POST, static_page=static_page)
        if section_form.is_valid():
            section_form.save()

        up = request.POST.get('up')
        if up is not None:
            section = get_object_or_404(Section, pk=up)
            section.move_up()

        down = request.POST.get('down')
        if down is not None:
            section = get_object_or_404(Section, pk=down)
            section.move_down()

    section_form = forms.SectionForm(static_page=static_page)

    sections = Section.objects.filter(static_page=static_page)

    return render(
        request,
        'console/static_page_sections.html',
        {'sections': sections, 'page': static_page, 'section_form': section_form,
         'is_deposit_terms_page': static_page.url == settings.DEPOSIT_TERMS_URL},
    )


@console_permission_required('physionet.change_staticpage')
def static_page_sections_delete(request, page_pk, section_pk):
    static_page = get_object_or_404(StaticPage, pk=page_pk)
    if request.method == 'POST':
        section = get_object_or_404(Section, static_page=static_page, pk=section_pk)
        section.delete()
        Section.objects.filter(static_page=static_page, order__gt=section.order).update(order=F('order') - 1)

    return redirect('static_page_sections', page_pk=static_page.pk)


@console_permission_required('physionet.change_staticpage')
def static_page_sections_edit(request, page_pk, section_pk):
    static_page = get_object_or_404(StaticPage, pk=page_pk)
    section = get_object_or_404(Section, static_page=static_page, pk=section_pk)
    if request.method == 'POST':
        section_form = forms.SectionForm(instance=section, data=request.POST, static_page=static_page)
        if section_form.is_valid():
            section_form.save()
            return redirect('static_page_sections', page_pk=static_page.pk)
    else:
        section_form = forms.SectionForm(instance=section, static_page=static_page)

    return render(
        request,
        'console/static_page_sections_edit.html',
        {'section_form': section_form, 'page': static_page, 'section': section,
         'is_deposit_terms_page': static_page.url == settings.DEPOSIT_TERMS_URL},
    )


@console_permission_required('project.add_license')
def license_list(request):
    if request.method == 'POST':
        license_form = forms.LicenseForm(data=request.POST)
        if license_form.is_valid():
            license_form.save()
            license_form = forms.LicenseForm()
            messages.success(request, "The license has been created.")
        else:
            messages.error(request, "Invalid submission. Check errors below.")
    else:
        license_form = forms.LicenseForm()

    licenses = License.objects.prefetch_related('project_types').order_by('access_policy', 'name', '-version')
    licenses = paginate(request, licenses, 20)

    return render(
        request,
        'console/license_list.html',
        {'licenses': licenses, 'license_form': license_form}
    )


@console_permission_required('project.add_license')
def license_detail(request, pk):
    license = get_object_or_404(License, pk=pk)

    if request.method == 'POST':
        license_form = forms.LicenseForm(data=request.POST, instance=license)
        if license_form.is_valid():
            license_form.save()
            messages.success(request, "The license has been updated.")
        else:
            messages.error(request, "Invalid submission. Check errors below.")

    else:
        license_form = forms.LicenseForm(instance=license)

    return render(
        request,
        'console/license_detail.html',
        {'license': license, 'license_form': license_form}
    )


@console_permission_required('project.add_license')
def license_delete(request, pk):
    if request.method == 'POST':
        license = get_object_or_404(License, pk=pk)
        license.delete()

    return redirect('license_list')


@console_permission_required('project.add_license')
def license_new_version(request, pk):
    license = get_object_or_404(License, pk=pk)

    if request.method == 'POST':
        license_form = forms.LicenseForm(data=request.POST)
        if license_form.is_valid():
            license_form.save()
            messages.success(request, "The license has been created.")
            return redirect("license_list")
        else:
            messages.error(request, "Invalid submission. Check errors below.")
    else:
        license_data = model_to_dict(license)
        license_data['id'] = None
        license_data['version'] = None
        license_form = forms.LicenseForm(initial=license_data)

    return render(
        request,
        'console/license_new_version.html',
        {'license': license, 'license_form': license_form}
    )


@console_permission_required('project.add_dua')
def dua_list(request):
    if request.method == 'POST':
        dua_form = forms.DUAForm(data=request.POST)
        if dua_form.is_valid():
            dua_form.save()
            dua_form = forms.DUAForm()
            messages.success(request, "The DUA has been created.")
        else:
            messages.error(request, "Invalid submission. Check errors below.")
    else:
        dua_form = forms.DUAForm()

    duas = DUA.objects.order_by('access_policy', 'name')
    duas = paginate(request, duas, 20)

    return render(request, 'console/dua_list.html', {'duas': duas, 'dua_form': dua_form})


@console_permission_required('project.add_dua')
def dua_detail(request, pk):
    dua = get_object_or_404(DUA, pk=pk)

    if request.method == 'POST':
        dua_form = forms.DUAForm(data=request.POST, instance=dua)
        if dua_form.is_valid():
            dua_form.save()
            messages.success(request, "The dua has been created.")
        else:
            messages.error(request, "Invalid submission. Check errors below.")

    else:
        dua_form = forms.DUAForm(instance=dua)

    return render(request, 'console/dua_detail.html', {'dua': dua, 'dua_form': dua_form})


@console_permission_required('project.add_dua')
def dua_delete(request, pk):
    if request.method == 'POST':
        dua = get_object_or_404(DUA, pk=pk)
        dua.delete()

    return redirect("dua_list")


@console_permission_required('project.add_dua')
def dua_new_version(request, pk):
    dua = get_object_or_404(DUA, pk=pk)

    if request.method == 'POST':
        dua_form = forms.DUAForm(data=request.POST)
        if dua_form.is_valid():
            dua_form.save()
            messages.success(request, "The DUA has been created.")
            return redirect("dua_list")
        else:
            messages.error(request, "Invalid submission. Check errors below.")
    else:
        dua_data = model_to_dict(dua)
        dua_data['id'] = None
        dua_data['version'] = None
        dua_form = forms.DUAForm(initial=dua_data)

    return render(request, 'console/dua_new_version.html', {'dua': dua, 'dua_form': dua_form})


@console_permission_required('project.add_codeofconduct')
def code_of_conduct_list(request):
    if request.method == 'POST':
        code_of_conduct_form = forms.CodeOfConductForm(data=request.POST)
        if code_of_conduct_form.is_valid():
            code_of_conduct_form.save()
            code_of_conduct_form = forms.CodeOfConductForm()
            messages.success(request, "The Code of Conduct has been created.")
            return redirect("code_of_conduct_list")
        else:
            messages.error(request, "Invalid submission. Check errors below.")
    else:
        code_of_conduct_form = forms.CodeOfConductForm()
    code_of_conducts = CodeOfConduct.objects.order_by('name', 'version')
    code_of_conducts = paginate(request, code_of_conducts, 20)

    return render(
        request,
        'console/code_of_conduct_list.html',
        {
            'code_of_conducts': code_of_conducts,
            'code_of_conduct_form': code_of_conduct_form,
        },
    )


@console_permission_required('project.add_codeofconduct')
def code_of_conduct_detail(request, pk):
    code_of_conduct = get_object_or_404(CodeOfConduct, pk=pk)
    if request.method == 'POST':
        code_of_conduct_form = forms.CodeOfConductForm(data=request.POST, instance=code_of_conduct)
        if code_of_conduct_form.is_valid():
            code_of_conduct_form.save()
            messages.success(request, "The Code of Conduct has been updated.")
        else:
            messages.error(request, "Invalid submission. Check errors below.")

    else:
        code_of_conduct_form = forms.CodeOfConductForm(instance=code_of_conduct)

    return render(
        request,
        'console/code_of_conduct_detail.html',
        {
            'code_of_conduct': code_of_conduct,
            'code_of_conduct_form': code_of_conduct_form,
        },
    )


@console_permission_required('project.add_codeofconduct')
def code_of_conduct_delete(request, pk):
    if request.method == 'POST':
        code_of_conduct = get_object_or_404(CodeOfConduct, pk=pk)
        code_of_conduct.delete()

    return redirect("code_of_conduct_list")


@console_permission_required('project.add_codeofconduct')
def code_of_conduct_new_version(request, pk):
    code_of_conduct = get_object_or_404(CodeOfConduct, pk=pk)
    if request.method == 'POST':
        code_of_conduct_form = forms.CodeOfConductForm(data=request.POST)
        if code_of_conduct_form.is_valid():
            code_of_conduct_form.save()
            messages.success(request, "The Code of Conduct has been created.")
            return redirect("code_of_conduct_list")
        else:
            messages.error(request, "Invalid submission. Check errors below.")
    else:
        code_of_conduct_data = model_to_dict(code_of_conduct)
        code_of_conduct_data['id'] = None
        code_of_conduct_data['version'] = None
        code_of_conduct_form = forms.CodeOfConductForm(initial=code_of_conduct_data)

    return render(
        request,
        'console/code_of_conduct_new_version.html',
        {
            'code_of_conduct': code_of_conduct,
            'code_of_conduct_form': code_of_conduct_form,
        },
    )


@console_permission_required('project.add_codeofconduct')
def code_of_conduct_activate(request, pk):
    CodeOfConduct.objects.filter(is_active=True).update(is_active=False)

    code_of_conduct = get_object_or_404(CodeOfConduct, pk=pk)
    code_of_conduct.is_active = True
    code_of_conduct.save()

    messages.success(request, f"The {code_of_conduct.name} has been activated.")

    return redirect("code_of_conduct_list")


@console_permission_required('user.view_all_events')
def event_active(request):
    """
    List of events
    """
    event_active = Event.objects.filter(end_date__gte=timezone.now())
    event_active = paginate(request, event_active, 50)

    return render(request, 'console/event_active.html',
                  {'event_active': event_active,
                   'nav_event_active': True
                   })


@console_permission_required('user.view_all_events')
def event_archive(request):
    """
    List of archived events
    """
    event_archive = Event.objects.filter(end_date__lte=timezone.now())
    event_archive = paginate(request, event_archive, 50)

    return render(request, 'console/event_archive.html',
                  {'event_archive': event_archive,
                   'nav_event_archive': True
                   })


@console_permission_required('event.add_event_dataset')
@console_permission_required('event.view_all_events')
def event_management(request, event_slug):
    """
    Admin page for managing an individual Event.
    """
    selected_event = get_object_or_404(Event, slug=event_slug)

    # handle the add dataset form(s)
    if request.method == "POST":
        if "add-event-dataset" in request.POST.keys():
            event_dataset_form = EventDatasetForm(request.POST, user=request.user)
            if event_dataset_form.is_valid():
                active_datasets = selected_event.datasets.filter(
                    dataset=event_dataset_form.cleaned_data["dataset"],
                    access_type=event_dataset_form.cleaned_data["access_type"],
                    is_active=True)
                if active_datasets.count() == 0:
                    event_dataset_form.instance.event = selected_event
                    event_dataset_form.save()
                    messages.success(
                        request, "The dataset has been added to the event."
                    )
                else:
                    messages.error(
                        request, "The dataset has already been added to the event."
                    )
            else:
                messages.error(request, event_dataset_form.errors)

            return redirect("event_management", event_slug=event_slug)
        elif "remove-event-dataset" in request.POST.keys():
            event_dataset_id = request.POST["remove-event-dataset"]
            event_dataset = get_object_or_404(EventDataset, pk=event_dataset_id)
            event_dataset.revoke_dataset_access()
            messages.success(request, "The dataset has been removed from the event.")

            return redirect("event_management", event_slug=event_slug)
    else:
        event_dataset_form = EventDatasetForm(user=request.user)

    participants = selected_event.participants.all()
    pending_applications = selected_event.applications.filter(
        status=EventApplication.EventApplicationStatus.WAITLISTED
    )
    rejected_applications = selected_event.applications.filter(
        status=EventApplication.EventApplicationStatus.NOT_APPROVED
    )
    withdrawn_applications = selected_event.applications.filter(
        status=EventApplication.EventApplicationStatus.WITHDRAWN
    )

    event_datasets = selected_event.datasets.filter(is_active=True)
    applicant_info = [
        {
            "id": "participants",
            "title": "Total participants:",
            "count": len(participants),
            "objects": participants,
        },
        {
            "id": "pending_applications",
            "title": "Pending applications:",
            "count": len(pending_applications),
            "objects": pending_applications,
        },
        {
            "id": "rejected_applications",
            "title": "Rejected applications:",
            "count": len(rejected_applications),
            "objects": rejected_applications,
        },
        {
            "id": "withdrawn_applications",
            "title": "Withdrawn applications:",
            "count": len(withdrawn_applications),
            "objects": withdrawn_applications,
        },
    ]

    return render(
        request,
        "console/event_management.html",
        {
            "event": selected_event,
            "event_dataset_form": event_dataset_form,
            "event_datasets": event_datasets,
            "applicant_info": applicant_info,
            "participants": participants,
        },
    )


@console_permission_required('events.add_eventagreement')
def event_agreement_list(request):
    if request.method == 'POST':
        event_agreement_form = EventAgreementForm(data=request.POST)
        if event_agreement_form.is_valid():
            event_agreement_form.instance.creator = request.user
            event_agreement_form.save()
            event_agreement_form = EventAgreementForm()
            messages.success(request, "The Event Agreement has been created.")
        else:
            messages.error(request, "Invalid submission. Check errors below.")
    else:
        event_agreement_form = EventAgreementForm()

    event_agreements = EventAgreement.objects.filter(creator=request.user).order_by('name')
    event_agreements = paginate(request, event_agreements, 20)

    return render(
        request,
        'console/event_agreement_list.html',
        {
            'event_agreements': event_agreements,
            'event_agreement_form': event_agreement_form
        }
    )


@console_permission_required('events.add_eventagreement')
def event_agreement_new_version(request, pk):
    event_agreement = get_object_or_404(EventAgreement, pk=pk)

    if request.method == 'POST':
        event_agreement_form = EventAgreementForm(data=request.POST)
        if event_agreement_form.is_valid():
            event_agreement_form.instance.creator = request.user
            event_agreement_form.save()
            messages.success(request, "The Event Agreement has been created.")
            return redirect("event_agreement_list")
        else:
            messages.error(request, "Invalid submission. Check errors below.")
    else:
        event_agreement_data = model_to_dict(event_agreement)
        event_agreement_data['id'] = None
        event_agreement_data['version'] = None
        event_agreement_form = EventAgreementForm(initial=event_agreement_data)

    return render(
        request,
        'console/event_agreement_new_version.html',
        {
            'event_agreement': event_agreement,
            'event_agreement_form': event_agreement_form
        }
    )


@console_permission_required('events.add_eventagreement')
def event_agreement_detail(request, pk):
    event_agreement = get_object_or_404(EventAgreement, pk=pk)

    if request.method == 'POST':
        event_agreement_form = EventAgreementForm(data=request.POST, instance=event_agreement)
        if event_agreement_form.is_valid():
            event_agreement_form.save()
            messages.success(request, "The Event Agreement has been updated.")
        else:
            messages.error(request, "Invalid submission. Check errors below.")

    else:
        event_agreement_form = EventAgreementForm(instance=event_agreement)

    return render(
        request,
        'console/event_agreement_detail.html',
        {
            'event_agreement': event_agreement,
            'event_agreement_form': event_agreement_form
        }
    )


@console_permission_required('events.add_eventagreement')
def event_agreement_delete(request, pk):
    if request.method == 'POST':
        event_agreement = get_object_or_404(EventAgreement, pk=pk)
        event_agreement.delete()
        messages.success(request, "The Event Agreement has been deleted.")

    return redirect("event_agreement_list")


# ------------------------- Federated Sites Views ------------------------- #

@console_permission_required('user.can_view_admin_console')
def federated_sites(request):
    """
    List all federated sites with their sync status
    """

    sites = FederatedSite.objects.all().order_by('site_name')

    # Get latest sync log for each site
    sites_with_logs = []
    for site in sites:
        latest_log = site.sync_logs.first()  # Already ordered by -started_at
        sites_with_logs.append({
            'site': site,
            'latest_log': latest_log,
        })

    return render(request, 'console/federated_sites.html', {
        'sites_with_logs': sites_with_logs,
    })


@console_permission_required('user.can_view_admin_console')
def federated_site_add(request):
    """
    Add a new federated site
    """

    if request.method == 'POST':
        form = forms.FederatedSiteForm(request.POST)
        if form.is_valid():
            FederatedSite.objects.create(
                site_identifier=form.cleaned_data['site_identifier'],
                site_name=form.cleaned_data['site_name'],
                api_base_url=form.cleaned_data['api_base_url'],
                is_active=form.cleaned_data['is_active'],
            )
            messages.success(request, f'Federated site "{form.cleaned_data["site_name"]}" has been added.')
            return redirect('federated_sites')
        else:
            for _, errors in form.errors.items():
                for error in errors:
                    messages.error(request, error)
    else:
        form = forms.FederatedSiteForm()

    return render(request, 'console/federated_site_form.html', {
        'form': form,
        'action': 'Add',
    })


@console_permission_required('user.can_view_admin_console')
def federated_site_edit(request, site_id):
    """
    Edit an existing federated site
    """

    site = get_object_or_404(FederatedSite, id=site_id)

    if request.method == 'POST':
        form = forms.FederatedSiteForm(request.POST, instance=site)
        if form.is_valid():
            site.site_name = form.cleaned_data['site_name']
            site.api_base_url = form.cleaned_data['api_base_url']
            site.is_active = form.cleaned_data['is_active']
            site.save()
            messages.success(request, f'Federated site "{site.site_name}" has been updated.')
            return redirect('federated_sites')
        else:
            for _, errors in form.errors.items():
                for error in errors:
                    messages.error(request, error)
    else:
        form = forms.FederatedSiteForm(instance=site)

    return render(request, 'console/federated_site_form.html', {
        'form': form,
        'site': site,
        'action': 'Edit',
    })


@console_permission_required('user.can_view_admin_console')
def federated_site_detail(request, site_id):
    """
    View details of a federated site including sync history
    """

    site = get_object_or_404(FederatedSite, id=site_id)

    # Get sync logs for this site
    sync_logs = site.sync_logs.all()[:20]  # Last 20 syncs

    # Get cached projects count
    cached_projects_count = site.cached_projects.count()

    return render(request, 'console/federated_site_detail.html', {
        'site': site,
        'sync_logs': sync_logs,
        'cached_projects_count': cached_projects_count,
    })


@console_permission_required('user.can_view_admin_console')
def federated_site_sync(request, site_id):
    """
    Trigger a manual sync for a specific site
    """

    site = get_object_or_404(FederatedSite, id=site_id)

    if request.method == 'POST':
        try:
            # Call the sync management command for this specific site
            call_command('sync_federated_sites', site=site.site_identifier, verbosity=0)
            messages.success(request, f'Sync initiated for "{site.site_name}". Check the sync logs for results.')
        except Exception as e:
            messages.error(request, f'Sync failed: {str(e)}')

        return redirect('federated_site_detail', site_id=site_id)

    return render(request, 'console/federated_site_sync_confirm.html', {
        'site': site,
    })


@console_permission_required('user.can_view_admin_console')
def federated_site_delete(request, site_id):
    """
    Delete a federated site and all its cached projects
    """

    site = get_object_or_404(FederatedSite, id=site_id)

    if request.method == 'POST':
        site_name = site.site_name
        site.delete()
        messages.success(request, f'Federated site "{site_name}" and all its cached projects have been deleted.')
        return redirect('federated_sites')

    return render(request, 'console/federated_site_delete_confirm.html', {
        'site': site,
        'cached_projects_count': site.cached_projects.count(),
    })


@console_permission_required('user.can_view_admin_console')
def federated_projects(request):
    """
    List all cached federated projects
    """

    # Get filter parameters
    site_filter = request.GET.get('site', '')

    projects = FederatedProject.objects.select_related('source_site').all()

    selected_site = None
    if site_filter:
        projects = projects.filter(source_site__site_identifier=site_filter)
        try:
            selected_site = FederatedSite.objects.get(site_identifier=site_filter)
        except FederatedSite.DoesNotExist:
            pass

    projects = projects.order_by('-publish_datetime')

    # Paginate
    projects = paginate(request, projects, 50)

    # Get all sites for filter dropdown
    sites = FederatedSite.objects.all().order_by('site_name')

    return render(request, 'console/federated_projects.html', {
        'projects': projects,
        'sites': sites,
        'site_filter': site_filter,
        'selected_site': selected_site,
    })


@handling_editor
def initiate_external_review(request, project_slug, *args, **kwargs):
    """
    Initiate external review for a project submission.
    Sets the required number of reviews and changes status.
    """
    project = kwargs['project']

    if project.submission_status != SubmissionStatus.NEEDS_REVIEWER_ASSIGNMENT:
        messages.error(request, 'External review can only be initiated for '
                       'projects awaiting reviewer assignment.')
        return redirect('submission_info', project_slug=project.slug)

    if request.method == 'POST':
        form = forms.InitiateExternalReviewForm(request.POST)
        if form.is_valid():
            project.required_reviews = form.cleaned_data['required_reviews']
            project.submission_status = SubmissionStatus.NEEDS_EXTERNAL_REVIEW
            project.save(update_fields=['required_reviews', 'submission_status'])
            messages.success(request, 'External review has been initiated.')
            return redirect('manage_external_review',
                            project_slug=project.slug)
    else:
        form = forms.InitiateExternalReviewForm()

    return render(request, 'console/initiate_external_review.html', {
        'project': project,
        'form': form,
    })


@handling_editor
def manage_external_review(request, project_slug, *args, **kwargs):
    """
    View and manage external reviewers for a project.
    Lists current reviewers and allows inviting new ones.
    """
    project = kwargs['project']

    if project.submission_status != SubmissionStatus.NEEDS_EXTERNAL_REVIEW:
        messages.error(request, 'This project is not in external review.')
        return redirect('submission_info', project_slug=project.slug)

    invitations = project.reviewer_invitations.filter(
        is_active=True
    ).select_related('reviewer', 'review')
    completed_reviews = invitations.filter(review__isnull=False).count()

    if request.method == 'POST' and 'remove_reviewer' in request.POST:
        invitation_id = request.POST.get('remove_reviewer')
        try:
            invitation = project.reviewer_invitations.get(
                id=invitation_id, is_active=True, review__isnull=True
            )
        except ReviewerInvitation.DoesNotExist:
            messages.error(request, 'Invalid invitation or review already submitted.')
        else:
            invitation.is_active = False
            invitation.save(update_fields=['is_active'])
            notification.reviewer_removed_notify(invitation)
            messages.success(
                request,
                f'{invitation.reviewer.get_full_name()} has been removed as a reviewer.'
            )
        return redirect('manage_external_review',
                        project_slug=project.slug)

    if request.method == 'POST':
        invite_form = forms.InviteReviewerForm(request.POST, project=project)
        if invite_form.is_valid():
            reviewer = invite_form.cleaned_data['reviewer_user']
            existing_invitation = project.reviewer_invitations.filter(
                is_active=True
            ).first()
            # Use the deadline from the first invitation, or a default
            if existing_invitation:
                deadline = existing_invitation.review_deadline
            else:
                deadline = (timezone.now() + timezone.timedelta(days=30)).date()

            invitation = ReviewerInvitation.objects.create(
                project=project,
                reviewer=reviewer,
                invited_by=request.user,
                review_deadline=deadline,
            )
            notification.reviewer_invitation_notify(
                request, invitation
            )
            messages.success(
                request,
                f'{reviewer.get_full_name()} has been invited to review.'
            )
            return redirect('manage_external_review',
                            project_slug=project.slug)
    else:
        invite_form = forms.InviteReviewerForm(project=project)

    return render(request, 'console/manage_external_review.html', {
        'project': project,
        'invitations': invitations,
        'completed_reviews': completed_reviews,
        'invite_form': invite_form,
    })


@login_required
def submit_external_review(request, project_slug, invitation_id):
    """
    Submit an external review for a project.
    Only the invited reviewer can access this page.
    """
    invitation = get_object_or_404(
        ReviewerInvitation,
        id=invitation_id,
        project__slug=project_slug,
        is_active=True,
    )

    if request.user != invitation.reviewer:
        raise Http404()

    if hasattr(invitation, 'review'):
        messages.info(request, 'You have already submitted your review.')
        return redirect('home')

    if request.method == 'POST':
        form = forms.ExternalReviewForm(request.POST)
        if form.is_valid():
            review = form.save(commit=False)
            review.invitation = invitation
            review.save()
            invitation.response_datetime = timezone.now()
            invitation.save(update_fields=['response_datetime'])

            notification.review_submitted_notify(review)

            # Check if all required reviews are in
            project = invitation.project
            completed = project.reviewer_invitations.filter(
                is_active=True, review__isnull=False
            ).count()
            if completed >= project.required_reviews:
                notification.all_reviews_complete_notify(project)

            messages.success(request, 'Your review has been submitted. Thank you for your contribution.')
            return redirect('home')
    else:
        form = forms.ExternalReviewForm()

    return render(request, 'console/submit_external_review.html', {
        'project': invitation.project,
        'invitation': invitation,
        'form': form,
    })


@handling_editor
def complete_external_review(request, project_slug, *args, **kwargs):
    """
    Complete the external review process and return the project to
    NEEDS_DECISION status.
    """
    project = kwargs['project']

    if project.submission_status != SubmissionStatus.NEEDS_EXTERNAL_REVIEW:
        messages.error(request, 'This project is not in external review.')
        return redirect('submission_info', project_slug=project.slug)

    if request.method == 'POST':
        project.submission_status = SubmissionStatus.NEEDS_DECISION
        project.save(update_fields=['submission_status'])
        messages.success(request, 'External review has been completed. '
                         'You can now make your decision.')
        return redirect('edit_submission', project_slug=project.slug)

    return redirect('manage_external_review', project_slug=project.slug)


@handling_editor
def skip_external_review(request, project_slug, *args, **kwargs):
    """
    Skip external review and move directly to NEEDS_DECISION.
    """
    project = kwargs['project']

    if project.submission_status != SubmissionStatus.NEEDS_REVIEWER_ASSIGNMENT:
        messages.error(request, 'This action is only available for projects '
                       'awaiting reviewer assignment.')
        return redirect('submission_info', project_slug=project.slug)

    if request.method == 'POST':
        project.submission_status = SubmissionStatus.NEEDS_DECISION
        project.save(update_fields=['submission_status'])
        messages.success(request, 'External review skipped. '
                         'You can now make your decision.')
        return redirect('edit_submission', project_slug=project.slug)

    return redirect('submission_info', project_slug=project.slug)


USAGE_DESCRIPTION = (
    'Counts registered users viewing dataset file-access pages. Cards, tables and monthly charts all count '
    'sessions that started within the selected dates, in the site time zone. Published versions are combined '
    'except in the per-version table. Anonymous views and direct cloud downloads are excluded. These counts do '
    'not establish confirmed downloads or research use. Demographic definitions and coverage are explained '
    'beside each metric.')


def _metrics_form(request, record_dates):
    today = timezone.localdate()
    default_start = max(today.replace(month=1, day=1), record_dates['first'] or today.replace(month=1, day=1))
    data = {'start_date': default_start, 'end_date': today, **request.GET.dict()}
    return UsageDateForm(data, first_record_date=record_dates['first'])


def _export_query(start, end, export):
    return urlencode({'start_date': start.isoformat(), 'end_date': end.isoformat(), 'export': export})


def _sections_csv(sections, start, end, filename):
    response = usage_csv(sections, start, end)
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response


def _page_params(request, start, end):
    """Query strings for the full CSV, the monthly CSV and in-page links."""
    params = request.GET.copy()
    params['start_date'] = start.isoformat()
    params['end_date'] = end.isoformat()
    params['export'] = 'csv'
    export_query = params.urlencode()
    params['export'] = 'monthly'
    trend_export_query = params.urlencode()
    params.pop('export')
    return params, export_query, trend_export_query


def _split_coverage(section):
    """Separate rows without a recognized value from the table rows."""
    section['unavailable_rows'] = [row for row in section['rows'] if not row.get('information_available', True)]
    section['rows'] = [row for row in section['rows'] if row.get('information_available', True)]


def _country_table(request, section, params, anchor):
    """Show the top countries with an 'Other' row, or every country five per page when expanded."""
    limit = 10
    section['anchor'] = anchor
    expanded = request.GET.get('show_all_countries') == '1' or 'country_page' in request.GET
    rows = section['rows']
    if len(rows) > limit or expanded:
        query = params.copy()
        query.pop('country_page', None)
        if expanded:
            query.pop('show_all_countries', None)
        else:
            query['show_all_countries'] = '1'
        section['toggle_url'] = f'?{query.urlencode()}#{anchor}'
        section['toggle_label'] = f'Show top {limit}' if expanded else 'View complete list'
    if not expanded:
        section['rows'] = rows[:limit]
        section['table_note'] = f'Top {limit} countries with available information; the CSV contains every country.'
        if len(rows) > limit:
            count = sum(row['count'] for row in rows[limit:])
            total = section.get('coverage_total') or sum(row['count'] for row in rows)
            known = section.get('coverage_count') or total
            section['rows'].append({
                'label': f'Other countries ({len(rows) - limit})', 'count': count,
                'percentage': round(100 * count / total, 2),
                'available_percentage': round(100 * count / known, 2),
            })
        return
    page = Paginator(rows, 5).get_page(request.GET.get('country_page'))
    section.update({'rows': page.object_list, 'page': page})
    for direction, available, number in (
            ('previous', page.has_previous(), page.number - 1),
            ('next', page.has_next(), page.number + 1)):
        if available:
            query = params.copy()
            query['country_page'] = number
            section[f'{direction}_url'] = f'?{query.urlencode()}#{anchor}'


def _period_bar_chart(section, start, end, limit=None, other_label='Other', prefix='usage'):
    """Chart the period totals of the rows with information, before the table is paginated."""
    rows = section['rows']
    if limit and len(rows) > limit:
        rows = rows[:limit] + [{'label': f'{other_label} ({len(rows) - limit})',
                                'count': sum(row['count'] for row in rows[limit:])}]
    section['period_chart_id'] = f"{prefix}-{section['key']}-period"
    section['period_chart_query'] = _export_query(start, end, f"{section['key']}-period")
    section['period_chart'] = {
        'type': 'horizontal-bar', 'integer': True, 'legend': False,
        'row_height': 40, 'label_wrap': 44, 'label_font_size': 12, 'label_line_height': 14,
        'labels': [row['label'] for row in rows],
        'series': [{'name': section['count_header'], 'values': [row['count'] for row in rows],
                    'color': '#2563eb'}],
    }


def _approved_country_group(section, start, end):
    """Report viewers without an approved application beside the country table, not inside it."""
    no_approval = sum(row['count'] for row in section['unavailable_rows']
                      if row['label'] == 'No approved credential application')
    section['display_title'] = 'Registered viewers with an approved credential application'
    section['approved_group_total'] = section['coverage_total'] - no_approval
    section['approved_group_coverage'] = (
        round(100 * section['coverage_count'] / section['approved_group_total'], 2)
        if section['approved_group_total'] else None)
    section['unavailable_rows'] = [row for row in section['unavailable_rows']
                                   if row['label'] != 'No approved credential application']
    section['without_approval'] = {
        **section['country_trend']['without_approval'], 'total': no_approval,
        'export_query': _export_query(start, end, 'unapproved-monthly')}


@console_permission_required('project.can_view_stats')
def usage_stats(request):
    record_dates = usage_record_dates()
    form = _metrics_form(request, record_dates)
    context = {'form': form, 'sections': None, 'usage_record_dates': record_dates, 'report_title': 'Usage',
               'report_description': USAGE_DESCRIPTION, 'report_group': 'usage'}
    if not form.is_valid():
        return render(request, 'console/usage_stats.html', context, status=400)
    start, end = form.cleaned_data['start_date'], form.cleaned_data['end_date']
    export = request.GET.get('export')
    usage_trend = usage_trends(start, end)
    if export == 'monthly':
        return usage_trends_csv(usage_trend)
    if export == 'category-monthly':
        return usage_trends_csv(usage_category_trend(start, end, usage_trend), 'usage-category-monthly-stats.csv')
    if export in ('country-monthly', 'unapproved-monthly'):
        country = usage_country_trends(start, end, usage_trend)
        if export == 'unapproved-monthly':
            return usage_trends_csv(country['without_approval'], 'usage-without-approval-monthly-stats.csv')
        return usage_trends_csv(country['export'], 'usage-country-monthly-stats.csv')

    sections = usage_sections(usage_metrics(start, end), 'usage')
    by_key = {section['key']: section for section in sections}

    def rankings(key):
        return by_key[key]['rows'] if key in by_key else []

    if export in ('datasets-monthly', 'versions-monthly'):
        trends = usage_dataset_trends(start, end, usage_trend, rankings('top_datasets'), rankings('versions'))
        key = 'versions' if export == 'versions-monthly' else 'datasets'
        return usage_trends_csv(trends[key], f'usage-{key}-monthly-stats.csv')
    if export in ('category-period', 'country-period', 'top_datasets-period', 'versions-period',
                  'viewed_resource_types-period', 'access_policy-period', 'citation_kinds-period',
                  'cited_datasets-period'):
        key = export.removesuffix('-period')
        return _sections_csv([by_key[key]], start, end, f'usage-{key}-period-stats.csv')
    if export == 'csv':
        return _sections_csv(sections, start, end, 'usage-stats.csv')

    params, export_query, trend_export_query = _page_params(request, start, end)
    order = {'top_datasets': 1, 'account_age': 2, 'citation_kinds': 3, 'cited_datasets': 3}
    sections = sorted(sections, key=lambda section: order.get(section['key'], 0))
    dataset_trends = usage_dataset_trends(start, end, usage_trend, rankings('top_datasets'), rankings('versions'))
    demographics = usage_monthly_demographics(start, end, usage_trend)
    for section in sections:
        key = section['key']
        if key in ('top_datasets', 'versions'):
            trend = 'versions' if key == 'versions' else 'datasets'
            section['dataset_trend'] = dataset_trends[trend]
            section['dataset_trend_query'] = _export_query(start, end, trend + '-monthly')
            section['rows'] = section['rows'][:10]
            if key == 'versions':
                section['anchor'] = 'viewers-by-version'
            section['display_title'] = (
                'Top 10 dataset versions by unique registered viewers' if key == 'versions'
                else 'Top 10 datasets by unique registered viewers')
            _period_bar_chart(section, start, end)
        if key in ('viewed_resource_types', 'access_policy', 'citation_kinds', 'cited_datasets'):
            _period_bar_chart(section, start, end)
        if key == 'category':
            section['category_trend'] = usage_category_trend(start, end, usage_trend, demographics)
            section['category_export_query'] = _export_query(start, end, 'category-monthly')
        if section['has_coverage']:
            _split_coverage(section)
        if key in ('category', 'country'):
            if key == 'country':
                _period_bar_chart(section, start, end, limit=10, other_label='Other countries')
            else:
                _period_bar_chart(section, start, end)
        if key == 'country':
            section['country_trend'] = usage_country_trends(start, end, usage_trend, demographics)
            section['country_trend_query'] = _export_query(start, end, 'country-monthly')
            if section['has_coverage']:
                _approved_country_group(section, start, end)
            _country_table(request, section, params, 'viewers-by-country')
    return render(request, 'console/usage_stats.html', {
        **context, 'sections': sections, 'usage_trend': usage_trend, 'export_query': export_query,
        'trend_export_query': trend_export_query, 'date_query': urlencode(
            {'start_date': start.isoformat(), 'end_date': end.isoformat()}),
    })


def _access_queue_context(request, queue, now):
    queue_trend = pending_request_trend(queue, now)
    summary = access_pending_summary(queue, now)
    page = paginate(request, queue, 5)
    summary_page = Paginator(summary['datasets'], 5).get_page(request.GET.get('dataset_page'))
    query = request.GET.copy()
    query.pop('page', None)
    query.pop('export', None)
    context = {
        'queue_title': 'Current pending dataset access requests',
        'queue_hide_status': True, 'queue_item_label': 'Dataset / version',
        'queue_hide_snapshot': True, 'queue_date_only': True, 'queue_show_range': True,
        'queue_id': 'current-access-queue', 'queue_anchor': 'current-access-queue',
        'queue_description': 'Oldest requests first. Elapsed days since the request, not a service deadline. '
                             'Individual ages are completed 24-hour days (floor), not rounded. '
                             'This queue is current and is not filtered by the selected historical dates.',
        'queue_now': now, 'queue_total': page.paginator.count, 'queue_page': page,
        'queue_rows': access_queue_rows(page, now), 'queue_query': query.urlencode(),
        'queue_trend': queue_trend,
        'access_summary': summary,
        'access_summary_rows': summary_page.object_list, 'access_summary_page': summary_page,
        'queue_links': request.user.has_perm('project.can_view_access_logs'),
    }
    summary_query = request.GET.copy()
    summary_query.pop('export', None)
    for direction, available, number in (
            ('previous', summary_page.has_previous(), summary_page.number - 1),
            ('next', summary_page.has_next(), summary_page.number + 1)):
        if available:
            summary_query['dataset_page'] = number
            context[f'access_summary_{direction}_url'] = f'?{summary_query.urlencode()}#pending-by-dataset'
    return context


@console_permission_required('project.can_view_stats')
def access_request_stats(request):
    export = request.GET.get('export')
    # The pending queue is a current snapshot, independent of the selected dates.
    if export in ('pending', 'pending-monthly', 'pending-datasets', 'pending-versions'):
        now = timezone.now()
        queue = list(pending_access_requests(now).only(
            'id', 'request_datetime', 'requester_id', 'status', 'project_id', 'project__slug', 'project__version'))
        if export == 'pending':
            return queue_csv('pending-access', access_queue_rows(iter(queue), now), snapshot=now)
        if export == 'pending-monthly':
            return report_csv(pending_request_trend(queue, now))
        return access_pending_summary_csv(access_pending_summary(queue, now), versions=export == 'pending-versions')

    record_dates = access_record_dates()
    form = _metrics_form(request, record_dates)
    context = {'form': form, 'sections': None, 'record_dates': record_dates, 'report_title': 'Access requests',
               'access_description': ACCESS_PAGE_DESCRIPTION, 'report_group': 'access'}
    if not form.is_valid():
        return render(request, 'console/access_stats.html', context, status=400)
    start, end = form.cleaned_data['start_date'], form.cleaned_data['end_date']
    report = access_trend(start, end)
    if export == 'monthly':
        return report_csv(report)
    if export in ('country-monthly', 'category-monthly'):
        return report_csv(approved_user_trends(start, end)[export.split('-')[0]])

    sections = usage_sections(access_metrics(start, end), 'access')
    by_key = {section['key']: section for section in sections}
    period_exports = {f'{key}-period': key for key in by_key if key != 'overview'}
    if export in period_exports:
        key = period_exports[export]
        return _sections_csv([by_key[key]], start, end, f'access-{key}-period-stats.csv')
    if export == 'csv':
        return _sections_csv(sections, start, end, 'access-request-stats.csv')
    demographics = approved_user_trends(start, end)

    params, export_query, trend_export_query = _page_params(request, start, end)
    coverage_references = {}
    for section in sections:
        key = section['key']
        if key in ('country', 'category'):
            section['access_trend'] = demographics[key]
            section['access_trend_query'] = _export_query(start, end, key + '-monthly')
        if section['has_coverage']:
            _split_coverage(section)
            # Sections over the same population share the same people without an approved application.
            if [row['label'] for row in section['unavailable_rows']] == ['No approved credential application']:
                if section['population'] in coverage_references:
                    section['coverage_reference'] = coverage_references[section['population']]
                else:
                    coverage_references[section['population']] = section['title']
        if key in ('country', 'category') and section['has_coverage']:
            share = ('percentage unavailable' if section.get('coverage_percentage') is None
                     else f"{section['coverage_percentage']:.2f}%")
            section['period_note'] = (
                f"Each approved user is counted once over the whole period. Information available for "
                f"{section['coverage_count']} / {section['coverage_total']} approved users ({share}); "
                'users without it are not shown.')
            section['chart_label'] = ('Unique approved users over the selected period. '
                                      'Exact values are in the table below.')
        if key != 'overview':
            limits = {'country': (10, 'Other countries'), 'requested_datasets': (10, 'Other datasets')}
            limit, other_label = limits.get(key, (None, 'Other'))
            _period_bar_chart(section, start, end, limit=limit, other_label=other_label, prefix='access')
        if key in ('outcomes', 'decision_time', 'requested_datasets'):
            section['collapse_table'] = True
        if key == 'decision_time':
            # The chart shows median days per dataset, which are rarely whole numbers.
            datasets = [row for row in section['rows'] if not row.get('is_total')]
            section['period_chart'].update({'integer': False, 'labels': [row['label'] for row in datasets]})
            section['period_chart']['series'][0].update(
                {'name': 'Median days to decision', 'values': [row['extra'] for row in datasets]})
        if key == 'requested_datasets' and len(section['rows']) > 10:
            section['rows'] = section['rows'][:10]
            section['table_note'] = 'Top 10 datasets; the CSV includes every dataset.'
        if key == 'country':
            _country_table(request, section, params, 'approved-users-by-country')
    now = timezone.now()
    queue = list(pending_access_requests(now).only(
        'id', 'request_datetime', 'requester_id', 'status', 'project_id', 'project__slug', 'project__version'))
    return render(request, 'console/access_stats.html', {
        **context, 'sections': sections, 'export_query': export_query, 'trend_export_query': trend_export_query,
        'report': report, 'date_query': urlencode({'start_date': start.isoformat(), 'end_date': end.isoformat()}),
        **_access_queue_context(request, queue, now),
    })


@console_permission_required('project.can_view_stats')
def training_stats(request):
    export = request.GET.get('export')
    # The review queue and expirations are current snapshots, independent of the selected dates.
    snapshots = {'queue': review_queue, 'expiry': expiry_summary}
    if export in snapshots:
        summary = snapshots[export]()
        return report_csv({'id': summary['id'], 'headers': ['Snapshot', *summary['headers']],
                           'rows': [[timezone.localtime(summary['snapshot']).isoformat(), *row]
                                    for row in summary['rows']]})
    record_dates = training_record_dates()
    form = _metrics_form(request, record_dates)
    context = {'form': form, 'record_dates': record_dates, 'training_description': TRAINING_DESCRIPTION}
    if not form.is_valid():
        # The snapshots don't depend on the dates, so keep showing them
        return render(request, 'console/training_stats.html', {
            **context, 'queue': review_queue(), 'expiry': expiry_summary()}, status=400)
    start, end = form.cleaned_data['start_date'], form.cleaned_data['end_date']
    reports = {'monthly': submission_trend, 'approvals': approval_trend, 'review-time': review_time_trend,
               'types': type_summary}
    if export in reports:
        return report_csv(reports[export](start, end))
    return render(request, 'console/training_stats.html', {
        **context, 'queue': review_queue(), 'expiry': expiry_summary(),
        'trends': [(build(start, end), _export_query(start, end, key)) for key, build in reports.items()
                   if key != 'types'],
        'types': type_summary(start, end), 'types_query': _export_query(start, end, 'types'),
    })


@console_permission_required('project.can_view_stats')
def user_stats(request):
    if request.GET.get('export') == 'last-login':
        summary = last_login_summary()
        return report_csv({'id': 'users-last-login', 'headers': ['Snapshot', *summary['headers']],
                           'rows': [[timezone.localtime(summary['snapshot']).isoformat(), *row]
                                    for row in summary['rows']]})
    if request.GET.get('export') == 'credentialed':
        return report_csv(credentialed_profile())
    record_dates = user_record_dates()
    form = _metrics_form(request, record_dates)
    context = {'form': form, 'record_dates': record_dates, 'user_description': USERS_PAGE_DESCRIPTION}
    if not form.is_valid():
        return render(request, 'console/user_stats.html', context, status=400)
    start, end = form.cleaned_data['start_date'], form.cleaned_data['end_date']
    report, total_report = user_trend(start, end)
    export = request.GET.get('export')
    if export == 'monthly':
        return report_csv(report)
    if export == 'total-monthly':
        return report_csv(total_report)
    return render(request, 'console/user_stats.html', {
        **context, 'report': report, 'total_report': total_report, 'login_summary': last_login_summary(),
        'credentialed_profile': credentialed_profile(),
        'trend_export_query': _export_query(start, end, 'monthly'),
        'total_export_query': _export_query(start, end, 'total-monthly'),
    })


@console_permission_required('project.can_view_stats')
def download_stats(request):
    record_dates = download_record_dates()
    form = _metrics_form(request, record_dates)
    context = {'form': form, 'record_dates': record_dates, 'download_description': DOWNLOAD_DESCRIPTION}
    if not form.is_valid():
        return render(request, 'console/download_stats.html', context, status=400)
    start, end = form.cleaned_data['start_date'], form.cleaned_data['end_date']
    report = download_report(start, end)
    exports = {'csv': 'ranking', 'monthly': 'trend', 'total-monthly': 'downloads_monthly',
               'clients-monthly': 'clients_monthly', 'volume-monthly': 'volume_monthly', 'buckets': 'by_bucket'}
    export = request.GET.get('export')
    if export in exports:
        return report_csv(report[exports[export]])
    params, export_query, trend_export_query = _page_params(request, start, end)
    return render(request, 'console/download_stats.html', {
        **context, 'report': report, 'coverage': import_coverage(start, end),
        'export_query': export_query, 'trend_export_query': trend_export_query,
        'total_export_query': _export_query(start, end, 'total-monthly'),
        'clients_export_query': _export_query(start, end, 'clients-monthly'),
        'volume_export_query': _export_query(start, end, 'volume-monthly'),
        'bucket_export_query': _export_query(start, end, 'buckets'),
    })
