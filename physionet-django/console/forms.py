import logging
from datetime import timedelta
import re

from console.utility import generate_doi_payload, register_doi
from dal import autocomplete
from django import forms
from django.conf import settings
from django.core.validators import URLValidator, validate_email, validate_integer
from django.db import transaction
from django.utils import timezone
from notification.models import News
from physionet.models import FrontPageButton, Section, StaticPage
from project.models import (
    ActiveProject,
    AccessPolicy,
    Contact,
    CopyeditLog,
    DataAccess,
    DUA,
    EditLog,
    ExternalReview,
    License,
    PublishedAffiliation,
    PublishedAuthor,
    PublishedProject,
    PublishedPublication,
    RevisionType,
    SubmissionStatus,
    exists_project_slug,
    InternalNote,
)
from project.modelcomponents.activeproject import end_of_day
from project.utility import normalize_project_content
from search.models import FederatedSite
import project.tasks as project_tasks
from project.validators import MAX_PROJECT_SLUG_LENGTH, validate_slug
from user.models import CodeOfConduct, CredentialApplication, CredentialReview, User, TrainingQuestion


LOGGER = logging.getLogger(__name__)


RESPONSE_CHOICES = (
    (1, 'Accept'),
    (0, 'Reject')
)

SUBMISSION_RESPONSE_CHOICES = (
    ('', '-----------'),
    (2, 'Accept'),
    (1, 'Resubmit with revisions'),
    (0, 'Reject'),
)

REVIEW_RESPONSE_CHOICES = (
    (1, 'Pass to Next Stage'),
    (0, 'Reject'),
)

YES_NO = (
    ('', '-----------'),
    (1, 'Yes'),
    (0, 'No')
)

# See also RESPONSE_LABEL in project/models.py
YES_NO_UNDETERMINED = (
    ('', '-----------'),
    (1, 'Yes'),
    (0, 'No'),
    (None, 'Undetermined')
)

YES_NO_UNDETERMINED_REVIEW = (
    (True, 'Yes'),
    (False, 'No'),
    (None, 'Undetermined'),
)

YES_NO_NA_UNDETERMINED = (
    (1, 'Yes'),
    (0, 'No'),
    (None, 'N/A or Undetermined')
)


class InternalNoteForm(forms.ModelForm):
    class Meta:
        widgets = {
            'content': forms.Textarea(attrs={'class': 'form-control', 'rows': 2}),
        }
        model = InternalNote
        fields = ['content']


class AssignEditorForm(forms.Form):
    """
    Assign an editor to a project under submission
    """
    project = forms.IntegerField(widget=forms.HiddenInput())
    editor = forms.ModelChoiceField(queryset=None)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['editor'].queryset = \
            User.get_users_with_permission('project', 'can_edit_activeprojects') \
                .order_by('username')

    def clean_project(self):
        pid = self.cleaned_data["project"]
        validate_integer(pid)
        if ActiveProject.objects.get(id=pid) not in ActiveProject.objects.filter(
            submission_status=SubmissionStatus.NEEDS_ASSIGNMENT
        ):
            raise forms.ValidationError("Incorrect project selected.")
        return pid

    def clean(self):
        project = ActiveProject.objects.get(id=self.cleaned_data["project"])
        editor = self.cleaned_data["editor"]
        if project.authors.filter(user=editor).exists():
            raise forms.ValidationError(
                '%(name)s is an author of "%(project)s". '
                'Select an editor who is not one of the project authors.',
                code='assign_own_project',
                params={
                    'name': editor.get_full_name(),
                    'project': project.title,
                },
            )


class ReassignEditorForm(forms.Form):
    """
    Assign an editor to a project under submission
    """
    editor = forms.ModelChoiceField(queryset=None, widget=forms.Select(attrs={'onchange': 'set_editor_text()'}))

    def __init__(self, *args, project, **kwargs):
        """
        Set the appropriate queryset
        """
        super().__init__(*args, **kwargs)
        users = User.get_users_with_permission('project', 'can_edit_activeprojects') \
                    .order_by('username')
        if project.editor:
            users = users.exclude(id=project.editor.id)
        author_ids = project.authors.values_list('user__id', flat=True)
        users = users.exclude(id__in=author_ids)
        self.fields['editor'].queryset = users


class EmbargoFilesDaysForm(forms.Form):
    """
    For an editor to set the number of days a project's files should be under embargo.
    """
    embargo_files_days = forms.IntegerField(min_value=0, max_value=365)


class EditSubmissionForm(forms.ModelForm):
    """
    For an editor to make a decision regarding a submission.
    Fields are specified for each resource type

    The labels are stored in the model because it requires them to
    render results without using this form
    """
    class Meta:
        # Populated with fields and labels for both data and software
        # fields. The __init__ function removes unnecessary fields and
        # renames fields
        model = EditLog
        fields = (
            'soundly_produced',
            'well_described',
            'open_format',
            'data_machine_readable',
            'reusable',
            'no_phi',
            'pn_suitable',
            'ethics_included',
            'editor_comments',
            'auto_doi',
            'decision',
            'revision_type',
        )

        labels = {**EditLog.COMMON_LABELS, 'revision_type': 'Revision type'}

        auto_doi = forms.BooleanField(required=False, initial=True)

        widgets = {
            'soundly_produced': forms.Select(choices=YES_NO_UNDETERMINED),
            'well_described': forms.Select(choices=YES_NO_UNDETERMINED),
            'open_format': forms.Select(choices=YES_NO_UNDETERMINED),
            'data_machine_readable': forms.Select(choices=YES_NO_UNDETERMINED),
            'reusable': forms.Select(choices=YES_NO_UNDETERMINED),
            'no_phi': forms.Select(choices=YES_NO_UNDETERMINED),
            'pn_suitable': forms.Select(choices=YES_NO_UNDETERMINED),
            'editor_comments': forms.Textarea(),
            'decision': forms.Select(choices=SUBMISSION_RESPONSE_CHOICES),
            'revision_type': forms.Select(),
            'ethics_included': forms.Select(choices=YES_NO_UNDETERMINED),
            'auto_doi': forms.HiddenInput(),
        }

    def __init__(self, resource_type, *args, **kwargs):
        """
        Set the appropriate fields/labels for the given resource type,
        and make them required. Remove irrelevant fields.
        """
        super().__init__(*args, **kwargs)
        self.resource_type = resource_type

        self.fields['auto_doi'].disabled = True

        if not settings.DATACITE_PREFIX:
            self.initial['auto_doi'] = False

        # This will be used in clean
        self.quality_assurance_fields = [*EditLog.QUALITY_ASSURANCE_FIELDS[resource_type.id],
                                         *EditLog.INTERNAL_QUALITY_ASSURANCE_FIELDS]

        rm_fields = set(self.base_fields) - set(self.quality_assurance_fields) - set(EditLog.EDITOR_FIELDS)
        for f in rm_fields:
            del(self.fields[f])

        for (f, lbl) in EditLog.LABELS[resource_type.id].items():
            hints = EditLog.HINTS.get(f)
            if hints:
                lbl += '<ul><li>' + '</li><li>'.join(hints) + '</li></ul>'
            self.fields[f].label = lbl

        # Enforce the requirement of quality assurance fields
        for f in self.quality_assurance_fields:
            self.fields[f].required = True

        # Show how long the authors will have to resubmit
        self.fields['revision_type'].choices = [
            ('', '-----------'),
            (RevisionType.MINOR, '{} ({} days to resubmit)'.format(
                RevisionType.MINOR.label, settings.REVISION_DEADLINE_DAYS_MINOR)),
            (RevisionType.MAJOR, '{} ({} days to resubmit)'.format(
                RevisionType.MAJOR.label, settings.REVISION_DEADLINE_DAYS_MAJOR)),
        ]

    def clean(self):
        """
        May not accept if the quality assurance fields are not all True.
        The revision type is required when requesting revisions.
        """
        if self.errors:
            return

        if self.cleaned_data['decision'] == 1:
            if not self.cleaned_data.get('revision_type'):
                self.add_error('revision_type', 'Please choose whether minor or major revisions are needed.')
                return
        else:
            self.cleaned_data['revision_type'] = None

        if self.cleaned_data['decision'] == 2:
            for field in self.quality_assurance_fields:
                if not self.cleaned_data[field]:
                    raise forms.ValidationError(
                        'The quality assurance fields must all pass before you accept the project')

    def save(self):
        """
        Process the editor decision
        """
        with transaction.atomic():
            edit_log = super().save(commit=False)
            project = edit_log.project
            now = timezone.now()
            # This object has to be saved first before calling reject, which
            # edits the related EditLog objects (this).
            edit_log.decision_datetime = now
            edit_log.save()
            # Reject
            if edit_log.decision == 0:
                project.reject()
            # Resubmit with revisions
            elif edit_log.decision == 1:
                project.request_revisions(edit_log.revision_type, now)
                project.latest_reminder = now
                project.save()
            # Accept
            else:
                project.submission_status = SubmissionStatus.NEEDS_COPYEDIT
                project.editor_accept_datetime = now
                project.latest_reminder = now
                try:
                    normalization_changes = normalize_project_content(project)
                except Exception:
                    LOGGER.exception(
                        'Could not normalize copyedit content for project %s',
                        project.slug,
                    )
                    normalization_changes = {}

                summary = ''
                if normalization_changes:
                    summary = 'Automatically normalized:\n{}'.format('\n'.join(
                        '- {}: {}.'.format(
                            field.replace('_', ' ').capitalize(),
                            '; '.join(rules),
                        )
                        for field, rules in normalization_changes.items()
                    ))
                CopyeditLog.objects.create(
                    project=project,
                    made_changes=bool(normalization_changes),
                    changelog_summary=summary,
                )
                project.save()

                if self.cleaned_data['auto_doi']:
                    # register draft DOIs
                    if not project.doi:
                        payload = generate_doi_payload(project, event="draft")
                        register_doi(payload, project)
                    if not project.core_project.doi:
                        payload = generate_doi_payload(project, event="draft",
                                                       core_project=True)
                        register_doi(payload, project.core_project)

            return edit_log


class RevisionDeadlineForm(forms.Form):
    """
    For an editor to set a new revision deadline, either to extend the
    deadline of a project awaiting revisions or to reopen an archived
    project for revisions.
    """
    revision_deadline = forms.DateField(
        label='New revision deadline',
        widget=forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}),
        help_text='The project will be archived if it has not been resubmitted by the end of this day.')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        today = timezone.localdate()
        widget_attrs = self.fields['revision_deadline'].widget.attrs
        widget_attrs['min'] = (today + timedelta(days=1)).isoformat()
        widget_attrs['max'] = (today + timedelta(days=settings.REVISION_DEADLINE_MAX_DAYS)).isoformat()

    def clean_revision_deadline(self):
        date = self.cleaned_data['revision_deadline']
        today = timezone.localdate()
        if date <= today:
            raise forms.ValidationError('The deadline must be in the future.')
        if date > today + timedelta(days=settings.REVISION_DEADLINE_MAX_DAYS):
            raise forms.ValidationError(
                'The deadline must be no more than {} days from today.'.format(settings.REVISION_DEADLINE_MAX_DAYS))
        return date

    def deadline_datetime(self):
        """
        Return the deadline as the end of the chosen day, in the site time zone.
        """
        return end_of_day(self.cleaned_data['revision_deadline'])


class CopyeditForm(forms.ModelForm):
    """
    Submit form to complete copyedit
    """
    class Meta:
        model = CopyeditLog
        fields = ('made_changes', 'changelog_summary')
        widgets = {
            'made_changes': forms.Select(choices=YES_NO),
            'changelog_summary': forms.Textarea()
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['made_changes'].required = True

    def clean(self):
        if self.errors:
            return
        project = self.instance.project
        if not project.check_integrity():
            raise forms.ValidationError(project.integrity_errors)
        automatic_summary = self.instance.changelog_summary
        is_automatic_summary = automatic_summary.startswith(
            'Automatically normalized:\n')
        # Browsers submit textarea line breaks as CRLF, while generated
        # summaries are stored with LF line breaks.
        editor_summary = self.cleaned_data['changelog_summary'].replace(
            '\r\n', '\n').replace('\r', '\n')
        if is_automatic_summary:
            if editor_summary.startswith(automatic_summary):
                editor_summary = editor_summary[len(automatic_summary):].lstrip('\n')
            self.cleaned_data['changelog_summary'] = '\n'.join(
                part for part in (automatic_summary, editor_summary) if part)
            self.cleaned_data['made_changes'] = True
        if self.cleaned_data['made_changes'] and not self.cleaned_data['changelog_summary']:
            raise forms.ValidationError('Describe the changes you made.')
        if not self.cleaned_data['made_changes'] and self.cleaned_data['changelog_summary']:
            raise forms.ValidationError('If you describe changes, you must state that changes were made.')

    def save(self):
        """
        Complete the copyedit
        """
        with transaction.atomic():
            copyedit_log = super().save(commit=False)
            project = copyedit_log.project
            now = timezone.now()
            copyedit_log.complete_datetime = now
            project.submission_status = SubmissionStatus.NEEDS_APPROVAL
            project.copyedit_completion_datetime = now
            project.latest_reminder = now
            project.checksums_valid_datetime = None
            copyedit_log.save()
            project.save()
            project.create_license_file()
            project_tasks.prepare_active_project_files(
                project_id=project.id,
                verbose_name='Prepare project files: {}'.format(project.slug),
                creator=project.editor,
                remove_existing_tasks=True,
            )
            return copyedit_log


class AuthorOrderForm(forms.Form):
    """Validate a complete ordering of a project's authors."""
    author_order = forms.MultipleChoiceField(
        choices=(), widget=forms.MultipleHiddenInput)

    def __init__(self, project, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.project = project
        author_ids = list(project.authors.order_by('display_order').values_list(
            'pk', flat=True))
        self.fields['author_order'].choices = [
            (str(author_id), str(author_id)) for author_id in author_ids
        ]
        self.initial['author_order'] = author_ids

    def clean_author_order(self):
        author_ids = self.cleaned_data['author_order']
        expected_ids = {
            str(author_id) for author_id in self.project.authors.values_list(
                'pk', flat=True)
        }
        if (len(author_ids) != len(expected_ids)
                or len(set(author_ids)) != len(author_ids)
                or set(author_ids) != expected_ids):
            raise forms.ValidationError(
                'Author order must include each project author exactly once.')
        return [int(author_id) for author_id in author_ids]


class PublishForm(forms.Form):
    """
    Form for publishing a project
    """
    georestricted = forms.ChoiceField(
        choices=[(True, 'True'), (False, 'False')],
        label='Georestricted',
        help_text='If True, georestriction rules will be applied to the dataset.'
    )
    slug = forms.CharField(max_length=MAX_PROJECT_SLUG_LENGTH,
                           validators=[validate_slug])
    make_zip = forms.ChoiceField(choices=YES_NO, label='Make zip of all files')
    publish_datetime = forms.DateTimeField(
        required=False,
        label='Scheduled publication time',
        widget=forms.DateTimeInput(attrs={'type': 'datetime-local'}, format='%Y-%m-%dT%H:%M'),
        help_text=(
            'Optional. Leave blank to publish immediately, or choose a future '
            'time (' + settings.TIME_ZONE + ') to publish the project automatically.'
        ),
    )

    # Furthest ahead that a publication may be scheduled
    MAX_SCHEDULE_DAYS = 365

    def __init__(self, project, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.project = project

        if project.scheduled_publish_datetime:
            self.fields['publish_datetime'].initial = timezone.localtime(
                project.scheduled_publish_datetime)
            self.fields['make_zip'].initial = int(project.scheduled_publish_make_zip)

        # Set initial value for georestricted field
        self.fields['georestricted'].initial = self.project.georestricted

        # No option to set slug if publishing new version
        if self.project.is_new_version:
            del(self.fields['slug'])
        elif project.scheduled_publish_datetime and project.scheduled_publish_slug:
            self.fields['slug'].initial = project.scheduled_publish_slug
        else:
            self.fields['slug'].initial = project.slug

        if not project.files.can_make_zip():
            self.fields['make_zip'].disabled = True
            self.fields['make_zip'].required = False
            self.fields['make_zip'].initial = 0

    def clean_slug(self):
        """
        Ensure that the slug is valid and not taken.
        """
        data = self.cleaned_data['slug']
        if data not in self.project.reserved_slugs():
            if exists_project_slug(data):
                raise forms.ValidationError('The slug is already taken by another project.')
        return data

    def clean_publish_datetime(self):
        """
        Ensure that a scheduled publication time is in the future.
        """
        data = self.cleaned_data['publish_datetime']
        if data is None:
            return data
        now = timezone.now()
        if data <= now:
            raise forms.ValidationError('The scheduled publication time must be in the future.')
        if data > now + timedelta(days=self.MAX_SCHEDULE_DAYS):
            raise forms.ValidationError(
                'Publication may not be scheduled more than {} days ahead.'.format(self.MAX_SCHEDULE_DAYS))
        return data


class TopicForm(forms.Form):
    """
    Form to set tags for a published project
    """
    topics = forms.CharField(required=False, max_length=800,
                             label='Comma delimited topics')

    def __init__(self, project, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.project = project

    def set_initial(self):
        """
        Set the initial topics char field from the project's existing
        topics.
        """
        self.fields['topics'].initial = ','.join(
            t.description for t in self.project.topics.all())

    def clean_topics(self):
        data = self.cleaned_data['topics']
        # It is allowed to be blank, but not have multiple items
        # that include a blank
        if data == '':
            return data

        topics = [x.strip() for x in data.split(',')]

        if len(topics) != len(set(topics)):
            raise forms.ValidationError('Topics must be unique')

        for t in topics:
            if not re.fullmatch(r'[\w][\w\ -]*', t):
                raise forms.ValidationError('Each topic must contain letters, '
                                            'numbers, spaces, underscores, and hyphens only, and '
                                            'begin with a letter or number.')

        self.topic_descriptions = [t.lower() for t in topics]
        return data


class ContactCredentialRefForm(forms.Form):
    """
    Contact the reference for a credentialing application.
    """
    subject = forms.CharField(required=True)
    body = forms.CharField(widget=forms.Textarea)


class ContactCredentialRefAutoApprovalForm(ContactCredentialRefForm):
    """
    Contact the reference of a student applicant, with the option to approve
    the application automatically if the supervisor confirms.
    """
    auto_approve = forms.BooleanField(
        required=False, label='Approve automatically if the supervisor confirms',
        help_text='Use only when the applicant and supervisor have academic emails at the same '
                  'institution and nothing in the application needs a closer look. Any concern '
                  'from the supervisor sends the application to final review.')


class ProcessCredentialForm(forms.ModelForm):
    """
    Form to respond to a credential application
    """

    class Meta:
        model = CredentialApplication
        fields = ('responder_comments', 'status')
        labels = {
            'responder_comments': 'Comments (required for rejected applications). This will be sent to the applicant.',
            'status': 'Decision',
        }
        # widgets = {
        #     'responder_comments': forms.Textarea(attrs={'rows': 5}),
        # }

    def __init__(self, responder, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.responder = responder
        self.fields['status'].choices = CredentialApplication.Status.choices_process_application

    def clean(self):
        if self.errors:
            return

        if (self.cleaned_data['status'] == CredentialApplication.Status.REJECTED
                and not self.cleaned_data['responder_comments']):
            raise forms.ValidationError('If you reject, you must explain why.')

    def save(self):
        application = super().save()

        if application.status == CredentialApplication.Status.REJECTED:
            application.reject(self.responder)
        elif application.status == CredentialApplication.Status.ACCEPTED:
            application.accept(self.responder)
        elif application.status == CredentialApplication.Status.WITHDRAWN:
            application.withdraw(self.responder)
        else:
            raise forms.ValidationError('Application status not valid.')

        return application


class ProcessCredentialReviewForm(forms.ModelForm):
    """
    Form to respond to a credential application review
    """

    class Meta:
        model = CredentialApplication
        fields = ('responder_comments', 'status')
        labels = {
            'responder_comments': 'Comments (required for rejected applications). This will be sent to the applicant.',
            'status': 'Decision',
        }
        widgets = {
            'responder_comments': forms.Textarea(attrs={'rows': 5}),
        }

    def __init__(self, responder, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.responder = responder
        self.fields['status'].choices = CredentialApplication.Status.choices_process_application

    def clean(self):
        if self.errors:
            return

        if (self.cleaned_data['status'] == CredentialApplication.Status.REJECTED
                and not self.cleaned_data['responder_comments']):
            raise forms.ValidationError('If you reject, you must explain why.')

    def save(self):
        application = super().save()

        if application.status == CredentialApplication.Status.REJECTED:
            application.reject(self.responder)
        elif application.status == CredentialApplication.Status.ACCEPTED:
            application.accept(self.responder)
        elif application.status == CredentialApplication.Status.WITHDRAWN:
            application.withdraw(self.responder)
        else:
            raise forms.ValidationError('Application status not valid.')

        return application


class PersonalCredentialForm(forms.ModelForm):
    """
    Form to respond to a credential application in the ID check stage
    """
    decision = forms.ChoiceField(choices=REVIEW_RESPONSE_CHOICES,
                                 widget=forms.RadioSelect)

    class Meta:
        model = CredentialReview
        fields = ('responder_comments', 'decision')

        labels = {
            'responder_comments': 'Comments (required for rejected applications). This will be sent to the applicant.',
            'decision': 'Decision',
        }

        widgets = {
            'responder_comments': forms.Textarea(attrs={'rows': 5}),
            'decision': forms.RadioSelect(choices=REVIEW_RESPONSE_CHOICES)
        }

    def __init__(self, responder, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self.responder = responder
        self.fields['decision'].choices = REVIEW_RESPONSE_CHOICES

    def clean(self):
        if self.errors:
            return

        if self.cleaned_data['decision'] == '0' and not self.cleaned_data['responder_comments']:
            raise forms.ValidationError('If you reject, you must explain why.')

    def save(self):
        application = super().save()
        if self.cleaned_data['decision'] == '0':
            application.reject(self.responder)
        elif self.cleaned_data['decision'] == '1':
            application.update_review_status(20)
        else:
            raise forms.ValidationError('Application status not valid.')

        return application


class ReferenceCredentialForm(forms.ModelForm):
    """
    Form to respond to a credential application in the reference check stage
    """

    decision = forms.ChoiceField(choices=REVIEW_RESPONSE_CHOICES,
                                 widget=forms.RadioSelect)

    class Meta:
        model = CredentialReview
        fields = ('responder_comments', 'decision')

        labels = {
            'responder_comments': 'Comments (required for rejected applications). This will be sent to the applicant.',
            'decision': 'Decision',
        }

        widgets = {
            'responder_comments': forms.Textarea(attrs={'rows': 5}),
            'decision': forms.RadioSelect(choices=REVIEW_RESPONSE_CHOICES)
        }

    def __init__(self, responder, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.responder = responder
        self.fields['decision'].choices = REVIEW_RESPONSE_CHOICES

    def clean(self):
        if self.errors:
            return

        if self.cleaned_data['decision'] == '0' and not self.cleaned_data['responder_comments']:
            raise forms.ValidationError('If you reject, you must explain why.')

    def save(self):
        application = super().save()
        if self.cleaned_data['decision'] == '0':
            application.reject(self.responder)
        elif self.cleaned_data['decision'] == '1':
            application.update_review_status(30)
        else:
            raise forms.ValidationError('Application status not valid.')

        return application


class ResponseCredentialForm(forms.ModelForm):
    """
    Form to respond to a credential application in the reference response
    check stage
    """

    decision = forms.ChoiceField(choices=REVIEW_RESPONSE_CHOICES,
                                 widget=forms.RadioSelect)

    class Meta:
        model = CredentialReview
        fields = ('responder_comments', 'decision')

        labels = {
            'responder_comments': 'Comments (required for rejected applications). This will be sent to the applicant.',
            'decision': 'Decision',
        }

        widgets = {
            'ref_knows_applicant': forms.RadioSelect(choices=YES_NO_UNDETERMINED_REVIEW),
            'ref_approves': forms.RadioSelect(choices=YES_NO_UNDETERMINED_REVIEW),
            'ref_understands_privacy': forms.RadioSelect(choices=YES_NO_UNDETERMINED_REVIEW),
            'responder_comments': forms.Textarea(attrs={'rows': 5}),
            'decision': forms.RadioSelect(choices=REVIEW_RESPONSE_CHOICES)
        }

    def __init__(self, responder, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.responder = responder
        self.fields['decision'].choices = REVIEW_RESPONSE_CHOICES

    def clean(self):
        if self.errors:
            return

        if self.cleaned_data['decision'] == '0' and not self.cleaned_data['responder_comments']:
            raise forms.ValidationError('If you reject, you must explain why.')

    def save(self):
        application = super().save()
        if self.cleaned_data['decision'] == '0':
            application.reject(self.responder)
        elif self.cleaned_data['decision'] == '1':
            application.update_review_status(40)
        else:
            raise forms.ValidationError('Application status not valid.')

        return application


class AlterCommentsCredentialForm(forms.ModelForm):
    """
    Change the response comments on a processed application
    """
    class Meta:
        model = CredentialReview
        fields = ('responder_comments',)
        labels = {
            'responder_comments': 'Comments',
        }


class NewsForm(forms.ModelForm):
    """
    To add and edit news items
    """
    project = forms.ModelChoiceField(queryset=PublishedProject.objects.order_by('title'), required=False)

    class Meta:
        model = News
        fields = ('slug', 'title', 'content', 'url', 'project', 'link_all_versions', 'front_page_banner')


class FeaturedForm(forms.Form):
    """
    To add featured projects
    """
    title = forms.CharField(max_length=50, required=False, label='Title')


class DataAccessForm(forms.ModelForm):
    """
    To add all of the forms to access the data for a project.
    """
    class Meta:
        model = DataAccess
        fields = ('platform', 'location')
        help_texts = {
            'platform': 'Form to access the data.',
            'location': """URL for aws-open-data:<br> https://URL<br><br>
                           Bucket name for aws-s3:<br> s3://BUCKET_NAME<br><br>
                           Organizational Google Group managing access for gcp-bucket:<br> EMAIL@ORGANIZATION<br><br>
                           Organizational Google Group managing access for gcp-bigquery:<br> EMAIL@ORGANIZATION""",
        }

    def __init__(self, project, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.project = project

    def clean_location(self):
        platform = self.cleaned_data['platform']
        location = self.cleaned_data['location']
        if platform == 1:
            validate = URLValidator()
            validate(location)
        elif platform == 2:
            bucket = location.split('s3://')
            if len(bucket) != 2 or bucket[0] != '':
                raise forms.ValidationError('The AWS Bucket name is not valid')
            if not re.fullmatch(r'[\da-z][\da-z-.]+[\da-z]', bucket[1]):
                raise forms.ValidationError('The AWS Bucket name is not valid')
        elif platform in [3, 4]:
            validate_email(location)
        return location

    def save(self):
        data_access = super(DataAccessForm, self).save(commit=False)
        data_access.project = self.project
        data_access.save()
        return data_access


class PublishedProjectContactForm(forms.ModelForm):
    class Meta:
        model = Contact
        fields = ('name', 'affiliations', 'email')

    def __init__(self, project, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.project = project

    def save(self):
        contact = super().save(commit=False)
        contact.project = self.project
        contact.save()
        return contact


class AddPublishedPublicationForm(forms.ModelForm):
    class Meta:
        model = PublishedPublication
        fields = ('citation', 'url')

    def __init__(self, project, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.project = project

    def clean(self):
        cleaned_data = super().clean()
        existing_publication = PublishedPublication.objects.filter(project=self.project).first()

        if existing_publication:
            raise forms.ValidationError("A publication already exists for this project.")

        return cleaned_data

    def save(self, commit=True):
        publication = super().save(commit=False)
        publication.project = self.project
        if commit:
            publication.save()
        return publication


class CreateLegacyAuthorForm(forms.ModelForm):
    """
    Create an author for a legacy project.
    """
    author = forms.ModelChoiceField(
        queryset=User.objects.filter(is_active=True).order_by('username'),
        widget=autocomplete.ModelSelect2(url='user-autocomplete'),
        required=True,
        label="Author's username")

    class Meta:
        model = PublishedAffiliation
        fields = ('name',)
        labels = {'name': 'Affiliation', }

    def __init__(self, project, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.project = project

    def clean_author(self):
        author = self.cleaned_data['author']

        if self.project.authors.filter(user=author):
            raise forms.ValidationError('The person is already an author.')
        return author

    def save(self):
        if self.errors:
            return

        author = self.cleaned_data['author']
        affiliation = super().save(commit=False)
        display_order = self.project.authors.count() + 1
        is_submitting = False
        is_corresponding = False
        corresponding_email = None
        if display_order == 1:
            is_submitting = True
            is_corresponding = True
            corresponding_email = author.email

        affiliation.author = PublishedAuthor.objects.create(
            first_names=author.profile.first_names, project=self.project,
            last_name=author.profile.last_name, user=author,
            display_order=display_order, is_submitting=is_submitting,
            is_corresponding=is_corresponding,
            corresponding_email=corresponding_email)

        affiliation.save()
        return affiliation


class SectionForm(forms.ModelForm):
    class Meta:
        model = Section
        fields = ('title', 'content')

    def __init__(self, static_page, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.static_page = static_page

    def save(self):
        section = super().save(commit=False)
        section.static_page = self.static_page
        if not section.order:
            section.order = Section.objects.filter(static_page=self.static_page).count() + 1
        section.save()
        return section


class StaticPageForm(forms.ModelForm):
    """ Form for creating a dynamic static page."""

    url = forms.CharField(
        help_text=(
            "URL should be unique. If the new URL clashes with a static url, "
            "the static url will take precedence. URL must start with /about/ "
            "for example /about/publish/"
        )
    )

    class Meta:
        model = StaticPage
        fields = ["title", "url", "nav_bar"]

    def clean_url(self):
        """ This is redundant, regex in regex field does the same.
        Validate that URL starts with /about/, append trailing / if not exist
        """

        url = self.cleaned_data.get("url")
        if not url.startswith("/about/"):
            raise forms.ValidationError(
                "URL must start with /about/, (eg) /about/publish/")
        if not re.compile(r"^[-\w/\.~]+$").search(url):
            raise forms.ValidationError(
                "Can only contain letters, numbers, dots, underscores, dashes or tildes.")
        if not url.endswith("/"):
            url = f"{url}/"
        return url

    def clean(self):
        """ Validate that the new url does not exists"""

        url = self.cleaned_data.get("url")

        same_url = StaticPage.objects.filter(url=url)
        if self.instance.pk:
            same_url = same_url.exclude(pk=self.instance.pk)

        if same_url.exists():
            raise forms.ValidationError(f"Static page with URL: {url} already exists")

        return super().clean()

    def save(self):
        static_page = super().save(commit=False)
        if not self.initial:
            static_page.nav_order = StaticPage.objects.count() + 1
        static_page.save()
        return static_page


class FrontPageButtonForm(forms.ModelForm):
    """ Form for creating a front page button."""

    url = forms.CharField(
        help_text="If you are pointing to a page within the website, "
        'you can start the urls with "/" eg "/about/us/" ; and for an'
        'external website, it must start with "http:// or "https://'
    )

    class Meta:
        model = FrontPageButton
        fields = ["label", "url", "associated_image_path", "description"]

    def clean_url(self):
        """
        Validate that URL is in the appropriate format.
        """

        url = self.cleaned_data.get("url")
        if url.startswith("/"):
            if not re.compile(r"^[-\w/\.~]+$").search(url):
                raise forms.ValidationError(
                    "Can only contain letters, numbers, dots, underscores, dashes or tildes.")
        else:
            validate = URLValidator()
            validate(url)
        if not url.endswith("/"):
            url = f"{url}/"

        return url

    def save(self):
        front_page_button = super().save(commit=False)
        front_page_button.order = FrontPageButton.objects.count() + 1
        front_page_button.save()
        return front_page_button


class TrainingQuestionForm(forms.ModelForm):
    class Meta:
        model = TrainingQuestion
        fields = ('answer',)
        widgets = {'answer': forms.RadioSelect(choices=YES_NO_UNDETERMINED_REVIEW)}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self.fields['answer'].label = self.instance.question.content


class TrainingQuestionFormSet(forms.BaseModelFormSet):
    def clean(self):
        if any(self.errors):
            return

        for form in self.forms:
            if not form.cleaned_data['answer']:
                raise forms.ValidationError(
                    'The quality assurance fields must all pass before you approve the application.'
                )


class CredentialReviewForm(forms.Form):
    reviewer_comments = forms.CharField(max_length=500, widget=forms.Textarea(attrs={'rows': 5}), required=False)

    def clean(self):
        if self.errors:
            return

        if not self.cleaned_data['reviewer_comments']:
            raise forms.ValidationError('If you reject, you must explain why.')


class TrainingReviewForm(forms.Form):
    reviewer_comments = forms.CharField(widget=forms.Textarea(attrs={'rows': 5}), required=False)

    def clean(self):
        if self.errors:
            return

        if not self.cleaned_data['reviewer_comments']:
            raise forms.ValidationError('If you reject, you must explain why.')


class LicenseForm(forms.ModelForm):
    class Meta:
        model = License
        fields = (
            'name',
            'version',
            'slug',
            'is_active',
            'html_content',
            'home_page',
            'access_policy',
            'project_types',
        )
        labels = {'html_content': 'Content'}


class DUAForm(forms.ModelForm):
    class Meta:
        model = DUA
        fields = (
            'name',
            'version',
            'slug',
            'is_active',
            'html_content',
            'access_template',
            'access_policy',
            'project_types',
        )
        labels = {'html_content': 'Content'}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self.fields['access_policy'].choices = AccessPolicy.choices(gte_value=AccessPolicy.RESTRICTED)


class UserFilterForm(forms.ModelForm):
    class Meta:
        model = User
        fields = ('username',)
        widgets = {
            'username': autocomplete.ListSelect2(url='user-autocomplete', attrs={
                'class': 'border', 'data-placeholder': 'Search...'
            })
        }


class ProjectFilterForm(forms.ModelForm):
    class Meta:
        model = PublishedProject
        fields = ('title',)
        widgets = {
            'title': autocomplete.ListSelect2(url='project-autocomplete', attrs={
                'class': 'border', 'data-placeholder': 'Search...'
            })
        }


class CodeOfConductForm(forms.ModelForm):
    class Meta:
        model = CodeOfConduct
        fields = ('name', 'version', 'slug', 'html_content')
        labels = {'html_content': 'Content'}


class FederatedSiteForm(forms.Form):
    """
    Form for adding or editing a federated site
    """

    site_identifier = forms.SlugField(
        max_length=50,
        label='Site Identifier',
        help_text='Unique identifier for this site (e.g., "physionet-mit", "hdnx-uoft")'
    )
    site_name = forms.CharField(
        max_length=200,
        label='Site Name',
        help_text='Display name for this site (e.g., "PhysioNet", "HealthDataNexus")'
    )
    api_base_url = forms.URLField(
        max_length=500,
        assume_scheme='https',
        label='API Base URL',
        help_text='Base URL for the federation API (e.g., "https://healthdatanexus.ai")'
    )
    is_active = forms.BooleanField(
        required=False,
        initial=True,
        label='Active',
        help_text='Whether to sync data from this site'
    )

    def __init__(self, *args, **kwargs):
        self.site_instance = kwargs.pop('instance', None)
        super().__init__(*args, **kwargs)
        if self.site_instance:
            self.fields['site_identifier'].initial = self.site_instance.site_identifier
            self.fields['site_identifier'].widget.attrs['readonly'] = True
            self.fields['site_name'].initial = self.site_instance.site_name
            self.fields['api_base_url'].initial = self.site_instance.api_base_url
            self.fields['is_active'].initial = self.site_instance.is_active

    def clean_site_identifier(self):
        site_identifier = self.cleaned_data['site_identifier']

        # If editing, allow the current identifier
        if self.site_instance and self.site_instance.site_identifier == site_identifier:
            return site_identifier

        # Check if identifier already exists
        if FederatedSite.objects.filter(site_identifier=site_identifier).exists():
            raise forms.ValidationError('A site with this identifier already exists.')
        return site_identifier


class InitiateExternalReviewForm(forms.Form):
    """
    Form to initiate external review for a project submission.
    """
    required_reviews = forms.IntegerField(
        min_value=1,
        max_value=10,
        label='Number of required reviews',
        widget=forms.NumberInput(attrs={'class': 'form-control'}),
    )
    review_deadline = forms.DateField(
        label='Review deadline',
        widget=forms.DateInput(attrs={'class': 'form-control', 'type': 'date'}),
    )

    def clean_review_deadline(self):
        deadline = self.cleaned_data['review_deadline']
        if deadline <= timezone.now().date():
            raise forms.ValidationError('The deadline must be in the future.')
        return deadline


class InviteReviewerForm(forms.Form):
    """
    Form to invite a reviewer by email address.
    """
    reviewer_email = forms.EmailField(
        label='Reviewer email',
        widget=forms.EmailInput(attrs={'class': 'form-control'}),
    )

    def __init__(self, *args, project=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.project = project

    def clean_reviewer_email(self):
        email = self.cleaned_data['reviewer_email']
        try:
            user = User.objects.get(email=email)
        except User.DoesNotExist:
            raise forms.ValidationError(
                'No PhysioNet account found with this email address.'
            )
        if self.project and self.project.authors.filter(user=user).exists():
            raise forms.ValidationError(
                'This user is an author of the project.'
            )
        if self.project and self.project.reviewer_invitations.filter(
            reviewer=user, is_active=True
        ).exists():
            raise forms.ValidationError(
                'This reviewer has already been invited.'
            )
        self.cleaned_data['reviewer_user'] = user
        return email


class ExternalReviewForm(forms.ModelForm):
    """
    Form for an external reviewer to submit their review.
    """
    class Meta:
        model = ExternalReview
        fields = (
            'recommendation',
            'comments_to_editor',
            'comments_to_author',
            'quality_of_writing',
            'significance',
            'technical_validity',
        )
        widgets = {
            'recommendation': forms.Select(attrs={'class': 'form-control'}),
            'comments_to_editor': forms.Textarea(
                attrs={'class': 'form-control', 'rows': 5}
            ),
            'comments_to_author': forms.Textarea(
                attrs={'class': 'form-control', 'rows': 5}
            ),
            'quality_of_writing': forms.Select(attrs={'class': 'form-control'}),
            'significance': forms.Select(attrs={'class': 'form-control'}),
            'technical_validity': forms.Select(attrs={'class': 'form-control'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['quality_of_writing'].required = False
        self.fields['significance'].required = False
        self.fields['technical_validity'].required = False
