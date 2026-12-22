"""
Module for generating notifications
"""
import logging
from email.utils import formataddr
from functools import cache
from urllib import parse

from django.conf import settings
from django.contrib.sites.shortcuts import get_current_site
from django.core.mail import EmailMessage, mail_admins, send_mail
from django.template import defaultfilters, loader
from django.utils import timezone
from django.urls import reverse

from notification.models import Notification, NotificationType
import project.models
import user.models

LOGGER = logging.getLogger(__name__)

RESPONSE_ACTIONS = {0:'rejected', 1:'accepted'}


def create_notification(recipient, notification_type, message, url='', actor=None):
    """
    Create an in-app notification for the given recipient.

    Args:
        recipient: User instance to receive the notification.
        notification_type: A NotificationType value.
        message: Short human-readable description.
        url: Optional relative URL the notification should link to.
        actor: Optional User who triggered the notification.
    """
    try:
        return Notification.objects.create(
            recipient=recipient,
            notification_type=notification_type,
            message=message,
            url=url,
            actor=actor,
        )
    except Exception:
        LOGGER.exception('Failed to create in-app notification for %s', recipient)


def mailto_url(*recipients, **params):
    """
    Generate a 'mailto:' URL.

    The recipient address(es) are specified as positional arguments.
    Additional header fields (such as 'subject') and the special
    pseudo-header 'body' may be specified as keyword arguments.

    Note that RFC 6068 requires each recipient to be a simple address
    ("root@example.org"), while the older RFC 2368 permits the full
    RFC 822 mailbox syntax ("Root <root@example.org>").  Many, but not
    all, clients will accept the latter syntax.

    >>> mailto_url('alice@example.com', 'bob@example.com')
    'mailto:alice@example.com,bob@example.com'

    >>> mailto_url('fred&wilma@example.org', subject='Hello world')
    'mailto:fred%26wilma@example.org?subject=Hello%20world'
    """
    encoded_addrs = (parse.quote(addr, safe='@') for addr in recipients)
    url = 'mailto:' + ','.join(encoded_addrs)
    if params:
        url += '?' + parse.urlencode(params, quote_via=parse.quote)
    return url


# ---------- Project App ---------- #

def get_url_prefix(request, bulk_download=False):
    """
    Return a URL protocol and host, such as 'https://example.com'.

    django.contrib.sites.shortcuts is used to look up a "canonical"
    hostname, if one is defined.

    If bulk_download is true, settings.BULK_DOWNLOAD_HOSTNAME (if
    defined) is used instead.
    """
    if bulk_download and settings.BULK_DOWNLOAD_HOSTNAME:
        hostname = settings.BULK_DOWNLOAD_HOSTNAME
    else:
        site = get_current_site(request)
        hostname = site.domain
    if request and not request.is_secure():
        return 'http://' + hostname
    else:
        return 'https://' + hostname


def email_project_info(project):
    """
    Header for the email. e.g. Project ID, Project title, Submitting Author.
    """
    header = ("Project title: {}\n"
        "Submission ID: {}\n"
        "Submitting author: {}"
        ).format(project.title, project.slug, project.submitting_author())

    return header


def email_event_info(event):
    """
    Header for the emails sending out events related information.
    e.g. Event title, Event host, etc.
    """
    header = ("Event title: {}\n"
              "Event ID: {}\n"
              "Event host: {}"
              ).format(event.title, event.slug, event.host.get_full_name())

    return header


def email_footer():
    """
    Footer for the email. e.g. for privacy policy, link to update profile, etc.
    """
    footer = ""

    return footer


def cohost_invitation_notify(request, invite_cohost_form, target_email):
    """
    Notify someone when they are invited to become a cohost of an event
    """
    inviter = request.user
    event = invite_cohost_form.event
    subject = 'Invitation to cohost event: {}'.format(event.title)
    email_context = {
        'inviter_name': inviter.get_full_name(),
        'inviter_email': inviter.email,
        'event': event,
        'domain': get_current_site(request),
        'url_prefix': get_url_prefix(request),
        'signature': settings.EMAIL_SIGNATURE,
        'event_info': email_event_info(event),
        'footer': email_footer(),
        'SITE_NAME': settings.SITE_NAME,
        'target_email': target_email,
        'sso_enabled': settings.ENABLE_SSO,
    }

    body = loader.render_to_string('notification/email/invite_cohost.html',
                                   email_context)

    send_mail(subject, body, settings.DEFAULT_FROM_EMAIL,
              [target_email], fail_silently=False)


def invitation_notify(request, invite_author_form, target_email):
    """
    Notify someone when they are invited to author a project
    """
    inviter = invite_author_form.inviter
    project = invite_author_form.project
    subject = 'Invitation to author project: {}'.format(project.title)
    email_context = {
        'inviter_name': inviter.get_full_name(),
        'inviter_email': inviter.email,
        'project': project,
        'domain': get_current_site(request),
        'url_prefix': get_url_prefix(request),
        'signature': settings.EMAIL_SIGNATURE,
        'project_info': email_project_info(project),
        'footer': email_footer(),
        'SITE_NAME': settings.SITE_NAME,
        'target_email': target_email,
        'sso_enabled': settings.ENABLE_SSO,
    }

    body = loader.render_to_string('notification/email/invite_author.html',
                                    email_context)

    send_mail(subject, body, settings.DEFAULT_FROM_EMAIL,
                  [target_email], fail_silently=False)

    # In-app notification for existing users
    target_user = user.models.User.objects.filter(email=target_email).first()
    if target_user:
        create_notification(
            recipient=target_user,
            notification_type=NotificationType.AUTHOR_INVITATION,
            message='You have been invited to author project: {}'.format(project.title),
            url=reverse('project_home'),
            actor=inviter,
        )


def cohost_response_notify(invitation, affected_emails):
    """
    Notify the host when an invitation to cohost an event is processed.
    """
    response = RESPONSE_ACTIONS[invitation.response]
    event = invitation.event
    subject = 'Cohost invitation {} for event: {}'.format(response,
                                                          event.title)
    name = event.host.get_full_name()
    email = event.host.email
    email_context = {
        'name': name,
        'event': event,
        'response': response,
        'signature': settings.EMAIL_SIGNATURE,
        'event_info': email_event_info(event),
        'footer': email_footer(),
        'SITE_NAME': settings.SITE_NAME,
    }

    # Send an email for each email belonging to the accepting user
    for cohost_email in affected_emails:
        email_context['cohost_email'] = cohost_email
        body = loader.render_to_string(
            'notification/email/cohost_response.html', email_context)

        send_mail(subject, body, settings.DEFAULT_FROM_EMAIL,
                  [email], fail_silently=False)


def invitation_response_notify(invitation, affected_emails, responding_user=None):
    """
    Notify the submitting author when an invitation to join a project
    is processed.
    """
    response = RESPONSE_ACTIONS[invitation.response]
    project = invitation.project

    subject = 'Authorship invitation {} for project: {}'.format(response,
                                                                project.title)
    email, name = project.author_contact_info(only_submitting=True)
    email_context = {
        'name': name,
        'project': project,
        'response': response,
        'signature': settings.EMAIL_SIGNATURE,
        'project_info': email_project_info(project),
        'footer': email_footer(),
        'SITE_NAME': settings.SITE_NAME,
    }

    # Send an email for each email belonging to the accepting user
    for author_email in affected_emails:
        email_context['author_email'] = author_email
        body = loader.render_to_string(
            'notification/email/author_response.html', email_context)

        send_mail(subject, body, settings.DEFAULT_FROM_EMAIL,
                  [email], fail_silently=False)

    submitting_user = project.submitting_author().user
    create_notification(
        recipient=submitting_user,
        notification_type=NotificationType.INVITATION_RESPONSE,
        message='Authorship invitation {} for project: {}'.format(response, project.title),
        url=reverse('project_authors', args=(project.slug,)),
        actor=responding_user,
    )


def submit_notify(project):
    """
    Notify authors when a project is submitted
    """
    subject = 'Submission of project: {}'.format(project.title)
    email_context = {
        'project': project,
        'signature': settings.EMAIL_SIGNATURE,
        'project_info': email_project_info(project),
        'footer': email_footer(),
        'SITE_NAME': settings.SITE_NAME,
    }

    for email, name in project.author_contact_info():
        email_context['name'] = name
        body = loader.render_to_string(
            'notification/email/submit_notify.html', email_context)

        send_mail(subject, body, settings.DEFAULT_FROM_EMAIL,
                  [email], fail_silently=False)

    submitting_author = project.submitting_author().user
    for author in project.authors.all():
        create_notification(
            recipient=author.user,
            notification_type=NotificationType.PROJECT_SUBMISSION,
            message='Project submitted: {}'.format(project.title),
            url=reverse('project_home'),
            actor=submitting_author,
        )

    # notify editorial team
    if project.core_project.publishedprojects.exists():
        subject = 'A new version has been submitted: {0}'.format(project.title)
    else:
        subject = 'A new project has been submitted: {0}'.format(project.title)
    email_context['name'] = "Colleague"
    body = loader.render_to_string(
        'notification/email/submit_notify_team.html', email_context)

    send_mail(subject, body, settings.DEFAULT_FROM_EMAIL,
          [settings.CONTACT_EMAIL], fail_silently=False)


def resubmit_notify(project, comments):
    """
    Notify authors and the editor when a project is resubmitted
    """
    subject = 'Resubmission of project: {}'.format(project.title)
    email_context = {
        'project': project,
        'signature': settings.EMAIL_SIGNATURE,
        'project_info': email_project_info(project),
        'footer': email_footer(),
        'SITE_NAME': settings.SITE_NAME,
    }

    for email, name in project.author_contact_info():
        email_context['name'] = name
        body = loader.render_to_string(
            'notification/email/resubmit_notify.html', email_context)

        send_mail(subject, body, settings.DEFAULT_FROM_EMAIL,
                          [email], fail_silently=False)

    # notify editorial team
    email_context['name'] = project.editor.get_full_name()
    email_context['author_comments'] = comments
    body = loader.render_to_string(
        'notification/email/resubmit_notify_editor.html', email_context)

    send_mail(subject, body, settings.DEFAULT_FROM_EMAIL,
              [project.editor.email], fail_silently=False)


def submission_message_notify(request, message):
    """Notify the other party when a message is posted to a submission."""
    project = message.project
    sender_is_author = message.sender_role == message.SenderRole.AUTHOR
    if sender_is_author:
        recipients = [project.editor] if project.editor else []
        if not recipients:
            # A project awaiting editor assignment still needs a route for an
            # author question, but it has no individual in-app recipient yet.
            recipient_emails = [settings.CONTACT_EMAIL]
        else:
            recipient_emails = [recipient.email for recipient in recipients]
        conversation_url = reverse('submission_info', args=(project.slug,)) + '?tab=conversation'
    else:
        recipients = [author.user for author in project.authors.select_related('user')]
        recipient_emails = [recipient.email for recipient in recipients]
        conversation_url = reverse('project_submission', args=(project.slug,)) + '?tab=conversation'

    portal_url = get_url_prefix(request) + conversation_url

    subject = 'New editorial message about project: {}'.format(project.title)
    context = {
        'project': project,
        'message': message,
        'sender_name': (
            message.sender.get_full_name() if sender_is_author else 'Editorial team'),
        'portal_url': portal_url,
        'signature': settings.EMAIL_SIGNATURE,
        'project_info': email_project_info(project),
        'footer': email_footer(),
        'SITE_NAME': settings.SITE_NAME,
    }
    for recipient_email in recipient_emails:
        body = loader.render_to_string('notification/email/submission_message_notify.html', context)
        send_mail(subject, body, settings.DEFAULT_FROM_EMAIL, [recipient_email], fail_silently=False)

    for recipient in recipients:
        if recipient != message.sender:
            create_notification(
                recipient=recipient,
                notification_type=NotificationType.GENERIC,
                message='New editorial message about project: {}'.format(project.title),
                url=conversation_url,
                actor=message.sender if sender_is_author else None,
            )

# ---------- Console App ---------- #


@cache
def example_credentialed_access_project():
    return project.models.PublishedProject.objects.filter(
        access_policy=project.models.AccessPolicy.CREDENTIALED,
        is_latest_version=True,
    ).first()


def assign_editor_notify(project):
    """
    Notify authors when an editor is assigned
    """
    subject = 'Editor assigned to submission of project: {0}'.format(
        project.title)

    for email, name in project.author_contact_info():
        body = loader.render_to_string(
            'notification/email/assign_editor_notify.html', {
                'name': name,
                'project': project,
                'editor': project.editor,
                'signature': settings.EMAIL_SIGNATURE,
                'project_info': email_project_info(project),
                'footer': email_footer(),
                'SITE_NAME': settings.SITE_NAME,
            })

        send_mail(subject, body, settings.DEFAULT_FROM_EMAIL,
                  [email], fail_silently=False)

    for author in project.authors.all():
        create_notification(
            recipient=author.user,
            notification_type=NotificationType.EDITOR_ASSIGNMENT,
            message='Editor assigned to project: {}'.format(project.title),
            url=reverse('project_home'),
            actor=project.editor,
        )


def project_on_hold_notify(request, project, hold_message, actor):
    """Notify authors that an editor has placed their project on hold."""
    subject = 'Project placed on hold: {}'.format(project.title)
    content = {
        'project': project,
        'hold_message': hold_message,
        'url_prefix': get_url_prefix(request),
        'signature': settings.EMAIL_SIGNATURE,
        'project_info': email_project_info(project),
        'footer': email_footer(),
        'SITE_NAME': settings.SITE_NAME,
    }

    for email, name in project.author_contact_info():
        content['name'] = name
        body = loader.render_to_string(
            'notification/email/project_on_hold_notify.html', content)
        send_mail(subject, body, settings.DEFAULT_FROM_EMAIL,
                  [email], fail_silently=False)

    for author in project.authors.all():
        create_notification(
            recipient=author.user,
            notification_type=NotificationType.PROJECT_HOLD,
            message=subject,
            url=reverse('project_submission', args=(project.slug,)),
            actor=actor,
        )


def editor_notify_new_project(project, assigner, reassigned=False):
    """
    Notify an editor when they are assigned a project.
    """
    subject = 'Assigned new project to review as editor ({0})'.format(
        project.title)

    body = loader.render_to_string(
        'notification/email/editor_notify_new_project.html', {
            'project': project,
            'editor': project.editor.get_full_name(),
            'signature': settings.EMAIL_SIGNATURE,
            'user': assigner.get_full_name(),
            'project_info': email_project_info(project),
            'footer': email_footer(),
            'SITE_NAME': settings.SITE_NAME,
        })
    send_mail(subject, body, settings.DEFAULT_FROM_EMAIL,
              [project.editor.email], fail_silently=False)


def editor_reassigned_notify(project, assigner, previous_editor):
    """Notify both editors when a project is reassigned."""
    editor_notify_new_project(project, assigner)

    subject = 'Project reassigned to another editor ({0})'.format(project.title)
    body = loader.render_to_string(
        'notification/email/editor_reassigned_notify.html', {
            'project': project,
            'editor': previous_editor.get_full_name(),
            'assigner_is_previous_editor': assigner == previous_editor,
            'signature': settings.EMAIL_SIGNATURE,
            'user': assigner.get_full_name(),
            'project_info': email_project_info(project),
            'footer': email_footer(),
            'SITE_NAME': settings.SITE_NAME,
        })
    send_mail(subject, body, settings.DEFAULT_FROM_EMAIL,
              [previous_editor.email], fail_silently=False)


def edit_decision_notify(request, project, edit_log, reminder=False):
    """
    Notify authors when an editor makes a decision
    """
    # Reject
    if edit_log.decision == 0:
        subject = 'Submission rejected for project {}'.format(project.title)
        template = 'notification/email/reject_submission_notify.html'
    # Resubmit with revisions
    elif edit_log.decision == 1:
        subject = 'Revisions requested for project {}'.format(project.title)
        template = 'notification/email/revise_submission_notify.html'
    # Accept
    else:
        subject = 'Submission accepted for project: {}'.format(project.title)
        template = 'notification/email/accept_submission_notify.html'
    # Prepend reminder to the subject if needed
    if reminder:
        subject = "Reminder - {}".format(subject)
        author_list = [project.author_contact_info(only_submitting=True)]
    else:
        author_list = project.author_contact_info()

    for email, name in author_list:
        body = loader.render_to_string(template, {
            'name': name,
            'project': project,
            'edit_log': edit_log,
            'domain': get_current_site(request),
            'url_prefix': get_url_prefix(request),
            'signature': settings.EMAIL_SIGNATURE,
            'project_info': email_project_info(project),
            'footer': email_footer(), 'SITE_NAME': settings.SITE_NAME
        })

        send_mail(subject, body, settings.DEFAULT_FROM_EMAIL,
                  [email], fail_silently=False)

    # In-app notifications for all authors
    for author in project.authors.all():
        create_notification(
            recipient=author.user,
            notification_type=NotificationType.EDITOR_DECISION,
            message=subject,
            url=reverse('project_home'),
            actor=project.editor,
        )


def copyedit_complete_notify(request, project, copyedit_log, reminder=False, reopened=False):
    """
    Notify authors when the project is awaiting their approval.
    """
    subject = 'Your approval needed to publish: {0}'.format(project.title)
    # Prepend reminder to the subject if needed
    if reminder:
        subject = "Reminder - {}".format(subject)

    for person in project.author_list():
        if not person.approval_datetime:
            body = loader.render_to_string(
                'notification/email/copyedit_complete_notify.html', {
                    'name': person.get_full_name(),
                    'project': project,
                    'copyedit_log': copyedit_log,
                    'reopened': reopened,
                    'domain': get_current_site(request),
                    'url_prefix': get_url_prefix(request),
                    'signature': settings.EMAIL_SIGNATURE,
                    'project_info': email_project_info(project),
                    'footer': email_footer(),
                    'SITE_NAME': settings.SITE_NAME,
                })
            send_mail(subject, body, settings.DEFAULT_FROM_EMAIL,
                      [person.user.email], fail_silently=False)
            create_notification(
                recipient=person.user,
                notification_type=NotificationType.COPYEDIT,
                message='Your approval needed to publish: {}'.format(project.title),
                url=reverse('project_home'),
                actor=project.editor,
            )


def reopen_copyedit_notify(request, project):
    """
    Notify authors when an editor reopens a project for copyediting
    """
    subject = 'Project reopened for copyediting: {0}'.format(project.title)

    for email, name in project.author_contact_info():
        body = loader.render_to_string(
            'notification/email/reopen_copyedit_notify.html', {
                'name': name,
                'project': project,
                'domain': get_current_site(request),
                'url_prefix': get_url_prefix(request),
                'signature': settings.EMAIL_SIGNATURE,
                'project_info': email_project_info(project),
                'footer': email_footer(),
                'SITE_NAME': settings.SITE_NAME,
            })

        send_mail(subject, body, settings.DEFAULT_FROM_EMAIL,
                  [email], fail_silently=False)


def authors_approved_notify(request, project):
    """
    Notify ...
    """
    subject = 'All authors approved publication of project: {0}'.format(
        project.title)

    for email, name in project.author_contact_info():
        body = loader.render_to_string(
            'notification/email/authors_approved_notify.html', {
                'name': name,
                'project': project,
                'domain': get_current_site(request),
                'url_prefix': get_url_prefix(request),
                'signature': settings.EMAIL_SIGNATURE,
                'project_info': email_project_info(project),
                'footer': email_footer(),
                'SITE_NAME': settings.SITE_NAME,
            })

        send_mail(subject, body, settings.DEFAULT_FROM_EMAIL,
                  [email], fail_silently=False)


def approved_on_behalf_notify(request, project, author, approver):
    """
    Tell an author that the submitting author approved publication, and
    agreed to the deposit terms, on their behalf.
    """
    subject = 'Publication of your project was approved on your behalf: {0}'.format(
        project.title)
    body = loader.render_to_string(
        'notification/email/approved_on_behalf_notify.html', {
            'name': author.user.get_full_name(),
            'approver_name': approver.get_full_name(),
            'project': project,
            'url_prefix': get_url_prefix(request),
            'deposit_terms_url': settings.DEPOSIT_TERMS_URL,
            'contact_email': project.editor_contact_email,
            'signature': settings.EMAIL_SIGNATURE,
            'project_info': email_project_info(project),
            'footer': email_footer(),
            'SITE_NAME': settings.SITE_NAME,
        })

    send_mail(subject, body, settings.DEFAULT_FROM_EMAIL,
              [author.user.email], fail_silently=False)


def publish_notify(request, published_project, actor=None):
    """
    Notify authors and administrators when a project is published

    request may be None (e.g. for a scheduled publication), in which
    case the actor shown on in-app notifications should be given.
    """
    if actor is None and request is not None:
        actor = request.user

    subject = 'Your project has been published: {0}'.format(
        published_project.title)

    content = {
        'published_project': published_project,
        'domain': get_current_site(request),
        'url_prefix': get_url_prefix(request),
        'signature': settings.EMAIL_SIGNATURE,
        'project_info': email_project_info(published_project),
        'footer': email_footer(),
        'SITE_NAME': settings.SITE_NAME,
    }

    for email, name in published_project.author_contact_info():
        content['name'] = name
        body = loader.render_to_string(
            'notification/email/publish_notify.html', content)
        send_mail(subject, body, settings.DEFAULT_FROM_EMAIL,
                  [email], fail_silently=False)

    # In-app notifications for all authors
    project_url = reverse('published_project',
                          args=(published_project.slug,
                                published_project.version))
    for author in published_project.authors.all():
        create_notification(
            recipient=author.user,
            notification_type=NotificationType.PROJECT_PUBLISHED,
            message='Your project has been published: {}'.format(published_project.title),
            url=project_url,
            actor=actor,
        )

    subject = 'A new project has been published: {0}'.format(
        published_project.title)
    content['name'] = "Colleague"
    body = loader.render_to_string(
        'notification/email/publish_notify_team.html', content)

    send_mail(subject, body, settings.DEFAULT_FROM_EMAIL,
          [settings.CONTACT_EMAIL], fail_silently=False)


def scheduled_publish_notify(request, project, scheduled_datetime, slug):
    """
    Notify authors that their project has been scheduled for publication.

    slug is the slug the project will be published under.
    """
    subject = 'Your project has been scheduled for publication: {0}'.format(
        project.title)

    content = {
        'project': project,
        'scheduled_datetime': timezone.localtime(scheduled_datetime),
        'time_zone': timezone.get_current_timezone_name(),
        'slug': slug,
        'url_prefix': get_url_prefix(request),
        'signature': settings.EMAIL_SIGNATURE,
        'project_info': email_project_info(project),
        'footer': email_footer(),
        'SITE_NAME': settings.SITE_NAME,
    }

    for email, name in project.author_contact_info():
        content['name'] = name
        body = loader.render_to_string(
            'notification/email/scheduled_publish_notify.html', content)
        send_mail(subject, body, settings.DEFAULT_FROM_EMAIL,
                  [email], fail_silently=False)


def scheduled_publish_failed_notify(project, scheduled_datetime, reason):
    """
    Notify the handling editor and administrators that a scheduled
    publication did not take place.
    """
    subject = 'Scheduled publication failed: {0}'.format(project.title)
    body = loader.render_to_string(
        'notification/email/scheduled_publish_failed_notify.html', {
            'project': project,
            'scheduled_datetime': scheduled_datetime,
            'reason': reason,
            'url_prefix': get_url_prefix(None),
            'signature': settings.EMAIL_SIGNATURE,
            'project_info': email_project_info(project),
            'footer': email_footer(),
            'SITE_NAME': settings.SITE_NAME,
        })
    recipients = [settings.CONTACT_EMAIL]
    if project.editor:
        recipients.insert(0, project.editor.email)
    send_mail(subject, body, settings.DEFAULT_FROM_EMAIL,
              recipients, fail_silently=False)


def archive_notify(request, project, archive_reason):
    """
    Notify authors when a project is archived by an editor
    """
    subject = 'Project archived: {}'.format(project.title)
    email_context = {
        'project': project,
        'archive_reason': archive_reason,
        'signature': settings.EMAIL_SIGNATURE,
        'project_info': email_project_info(project),
        'footer': email_footer(),
        'SITE_NAME': settings.SITE_NAME,
        'domain': get_current_site(request),
        'url_prefix': get_url_prefix(request),
    }

    for email, name in project.author_contact_info():
        email_context['name'] = name
        body = loader.render_to_string(
            'notification/email/archive_notify.html', email_context)

        send_mail(subject, body, settings.DEFAULT_FROM_EMAIL,
                  [email], fail_silently=False)


def revision_deadline_reminder_notify(project, recipients=None):
    """
    Email the authors a reminder that the revision deadline of a project
    is approaching.

    recipients, if given, limits the reminder to authors with these email
    addresses. Each author is emailed separately, so that one failure does
    not stop the others. Returns the set of addresses that could not be
    emailed.
    """
    days_remaining = max(project.revision_days_remaining(), 0)
    content = {
        'project': project,
        'days_remaining': days_remaining,
        'url_prefix': get_url_prefix(None),
        'signature': settings.EMAIL_SIGNATURE,
        'project_info': email_project_info(project),
        'footer': email_footer(),
        'SITE_NAME': settings.SITE_NAME,
    }
    failed = set()
    for email, name in project.author_contact_info():
        if recipients is not None and email not in recipients:
            continue
        content['name'] = name
        try:
            body = loader.render_to_string(
                'notification/email/revision_deadline_reminder_notify.html', content)
            send_mail(revision_deadline_reminder_subject(project), body,
                      settings.DEFAULT_FROM_EMAIL, [email], fail_silently=False)
        except Exception:
            LOGGER.exception('Could not send revision deadline reminder for project %s to %s',
                             project.slug, email)
            failed.add(email)
    return failed


def format_revision_deadline(deadline):
    """
    Format a revision deadline as a date in the site time zone.

    Deadlines are stored in UTC, and the end of a day in the site time zone
    may fall on the next day in UTC.
    """
    return defaultfilters.date(timezone.localtime(deadline), 'j F Y')


def revision_deadline_reminder_subject(project):
    return 'Reminder - revisions due by {0}: {1}'.format(
        format_revision_deadline(project.revision_deadline), project.title)


def revision_deadline_reminder_in_app_notify(project):
    """
    Create in-app notifications reminding the authors of the revision
    deadline.
    """
    for author in project.authors.all():
        create_notification(
            recipient=author.user,
            notification_type=NotificationType.EDITOR_DECISION,
            message=revision_deadline_reminder_subject(project),
            url=reverse('project_submission', args=(project.slug,)),
        )


def revision_deadline_passed_notify(project, deadline):
    """
    Notify the authors and the editor that a project has been archived
    because it was not resubmitted by its revision deadline.
    """
    archive_reason = 'The project was not resubmitted by the revision deadline of {0}.'.format(
        format_revision_deadline(deadline))
    archive_notify(None, project, archive_reason)

    if project.editor:
        subject = 'Revision deadline passed, project archived: {0}'.format(project.title)
        body = loader.render_to_string(
            'notification/email/revision_deadline_passed_editor_notify.html', {
                'name': project.editor.get_full_name(),
                'project': project,
                'deadline': deadline,
                'url_prefix': get_url_prefix(None),
                'signature': settings.EMAIL_SIGNATURE,
                'project_info': email_project_info(project),
                'footer': email_footer(),
                'SITE_NAME': settings.SITE_NAME,
            })
        send_mail(subject, body, settings.DEFAULT_FROM_EMAIL,
                  [project.editor.email], fail_silently=False)


def revision_deadline_changed_notify(request, project, reopened=False):
    """
    Notify the authors that the editor has set a new revision deadline,
    either by extending it or by reopening an archived project.
    """
    if reopened:
        subject = 'Project reopened for revisions: {0}'.format(project.title)
    else:
        subject = 'Revision deadline changed: {0}'.format(project.title)
    content = {
        'project': project,
        'reopened': reopened,
        'url_prefix': get_url_prefix(request),
        'signature': settings.EMAIL_SIGNATURE,
        'project_info': email_project_info(project),
        'footer': email_footer(),
        'SITE_NAME': settings.SITE_NAME,
    }
    for email, name in project.author_contact_info():
        content['name'] = name
        body = loader.render_to_string(
            'notification/email/revision_deadline_changed_notify.html', content)
        send_mail(subject, body, settings.DEFAULT_FROM_EMAIL,
                  [email], fail_silently=False)

    for author in project.authors.all():
        create_notification(
            recipient=author.user,
            notification_type=NotificationType.EDITOR_DECISION,
            message=subject,
            url=reverse('project_submission', args=(project.slug,)),
            actor=project.editor,
        )


def storage_request_notify(request, project):
    """
    Notify administrators when a storage request is received
    """
    subject = 'Storage request received: {0}'.format(
        project.title)

    content = {'project': project,
               'domain': get_current_site(request),
               'url_prefix': get_url_prefix(request),
               'signature': settings.EMAIL_SIGNATURE,
               'project_info': email_project_info(project),
               'footer': email_footer(), 'SITE_NAME': settings.SITE_NAME}

    content['name'] = "Colleague"
    body = loader.render_to_string(
        'notification/email/storage_request_notify_team.html', content)

    send_mail(subject, body, settings.DEFAULT_FROM_EMAIL,
              [settings.CONTACT_EMAIL], fail_silently=False)


def storage_response_notify(storage_request):
    """
    Notify submitting author when storage request is processed
    """
    project = storage_request.project
    response = RESPONSE_ACTIONS[storage_request.response]
    subject = 'Storage request {0} for project: {1}'.format(response,
        project.title)
    email, name = project.author_contact_info(only_submitting=True)
    body = loader.render_to_string(
        'notification/email/storage_response_notify.html', {
            'name': name,
            'project': project,
            'response': response,
            'allowance': storage_request.request_allowance,
            'response_message': storage_request.response_message,
            'signature': settings.EMAIL_SIGNATURE,
            'project_info': email_project_info(project),
            'footer': email_footer(), 'SITE_NAME': settings.SITE_NAME
        })

    send_mail(subject, body, settings.DEFAULT_FROM_EMAIL,
              [email], fail_silently=False)


def contact_applicant(request, application, comments):
    """
    Request applicant feedback regarding their credentialing application
    """
    applicant_name = ' '.join([application.first_names, application.last_name])
    subject = f'Feedback regarding your {settings.SITE_NAME} credentialing application'
    respond_email = settings.CREDENTIAL_EMAIL
    body = loader.render_to_string(
        'notification/email/contact_applicant.html', {
            'application': application,
            'applicant_name': applicant_name,
            'comments': comments,
            'url_prefix': get_url_prefix(request),
            'signature': settings.EMAIL_SIGNATURE
        })

    send_mail(subject, body, respond_email, [application.user.email],
              fail_silently=False)


def contact_reference(request, application, send=True, wordwrap=True,
                      subject="", body=""):
    """
    Request verification from a credentialing applicant's reference.

    Args:
        application : CredentialApplication object.
        send : If True, send the email.
        wordwrap : If True, wraps body at 70 characters.
        subject : Subject line.
        body : Body text.

    Returns:
        dict : email name, subject, body
    """
    applicant_name = ' '.join([application.first_names, application.last_name])

    if not subject:
        subject = 'Reference requested for {}'.format(
            applicant_name)
    if not body:
        body = loader.render_to_string(
            'notification/email/contact_reference.html', {
                'application': application,
                'applicant_name': applicant_name,
                'domain': get_current_site(request),
                'url_prefix': get_url_prefix(request),
                'signature': settings.EMAIL_SIGNATURE,
                'footer': email_footer(), 'SITE_NAME': settings.SITE_NAME
            })

    if wordwrap:
        body = defaultfilters.wordwrap(body, 70)

    if send:
        send_mail(subject, body, settings.CREDENTIAL_EMAIL,
                  [application.reference_email], fail_silently=False)

    return {"subject": subject, "body": body}


def contact_supervisor(request, application):
    """
    Request verification from a credentialing applicant's reference
    """
    applicant_name = ' '.join([application.first_names, application.last_name])
    subject = 'Please verify {} for {} credentialing'.format(
        applicant_name, settings.SITE_NAME)
    body = loader.render_to_string(
        'notification/email/contact_supervisor.html', {
            'application': application,
            'applicant_name': applicant_name,
            'domain': get_current_site(request),
            'url_prefix': get_url_prefix(request),
            'signature': settings.EMAIL_SIGNATURE,
            'footer': email_footer(), 'SITE_NAME': settings.SITE_NAME
        })

    send_mail(subject, body, settings.DEFAULT_FROM_EMAIL,
              [application.reference_email], fail_silently=False)


def mailto_reference(request, application):
    """
    Request verification from a credentialing applicant's reference
    """
    applicant_name = application.get_full_name()
    subject = '{} -- {} clinical database access request'.format(
        applicant_name, settings.SITE_NAME)
    body = loader.render_to_string(
        'notification/email/mailto_contact_reference.html', {
            'application': application,
            'applicant_name': applicant_name,
            'domain': get_current_site(request),
            'url_prefix': get_url_prefix(request),
            'signature': settings.EMAIL_SIGNATURE,
            'footer': email_footer(), 'SITE_NAME': settings.SITE_NAME
        })

    # rm comma to handle mailto issue with comma and special char.
    # ref https://github.com/MIT-LCP/physionet-build/issues/1028
    to = formataddr((application.reference_name.replace(',', ''),
                     application.reference_email))
    bcc = 'credential-reference+{0}@{1}'.format(
        application.id, get_current_site(request))
    return mailto_url(to, subject=subject, bcc=bcc, body=body)


def mailto_supervisor(request, application):
    """
    Request verification from a credentialing applicant's reference
    """
    applicant_name = application.get_full_name()
    subject = '{} -- {} clinical database access request'.format(
        applicant_name, settings.SITE_NAME)
    body = loader.render_to_string(
        'notification/email/mailto_contact_supervisor.html', {
            'application': application,
            'applicant_name': applicant_name,
            'domain': get_current_site(request),
            'url_prefix': get_url_prefix(request),
            'signature': settings.EMAIL_SIGNATURE,
            'footer': email_footer(), 'SITE_NAME': settings.SITE_NAME
        })

    # rm comma to handle mailto issue with comma and special char.
    # ref https://github.com/MIT-LCP/physionet-build/issues/1028
    to = formataddr((application.reference_name.replace(',', ''),
                     application.reference_email))
    bcc = 'credential-reference+{0}@{1}'.format(
        application.id, get_current_site(request))
    return mailto_url(to, subject=subject, bcc=bcc, body=body)


def mailto_process_credential_complete(request, application, comments=True):
    """
    Notify user of credentialing decision. Legacy, used by KP. Could be removed.
    """
    applicant_name = application.get_full_name()
    subject = '{} clinical database access request for {}'.format(settings.SITE_NAME, applicant_name)
    body = loader.render_to_string(
        'notification/email/mailto_contact_applicant.html', {
            'application': application,
        }).replace('\n', '\n> ')

    if comments:
        body = 'Dear {0},\n\n{1}\n\n{2}'.format(application.first_names,
          application.responder_comments, body)
    else:
        body = 'Dear {0},\n\n{1}'.format(application.first_names, body)

    # rm comma to handle mailto issue with comma and special char.
    # Ref https://github.com/MIT-LCP/physionet-build/issues/1028
    to = formataddr((application.get_full_name().replace(',', ''),
                     application.user.email))
    bcc = 'credential-reference+{0}@{1}'.format(
        application.id, get_current_site(request))
    return mailto_url(to, subject=subject, bcc=bcc, body=body)


def mailto_administrators(project, error):
    """
    Notify administrators of an error with Google Cloud Storage.
    """
    subject = 'Error sending files to GCP for {}'.format(project.slug)
    body = loader.render_to_string(
        'notification/email/contact_administrators.html', {
            'project': project,
            'error': error,
            'signature': settings.EMAIL_SIGNATURE,
            'footer': email_footer(), 'SITE_NAME': settings.SITE_NAME
        })

    send_mail(subject, body, settings.DEFAULT_FROM_EMAIL,
              [settings.CONTACT_EMAIL], fail_silently=False)


def process_credential_complete(request, application, include_comments=True):
    """
    Notify user of credentialing decision
    """
    applicant_name = application.get_full_name()
    subject = f'Your application for {settings.SITE_NAME} credentialing'
    body = loader.render_to_string(
        'notification/email/process_credential_complete.html', {
            'application': application,
            'CredentialApplication': user.models.CredentialApplication,
            'applicant_name': applicant_name,
            'domain': get_current_site(request),
            'example_project': example_credentialed_access_project(),
            'url_prefix': get_url_prefix(request),
            'include_comments': include_comments,
            'signature': settings.EMAIL_SIGNATURE,
            'footer': email_footer(), 'SITE_NAME': settings.SITE_NAME
        })

    message = EmailMessage(
        subject=subject,
        body=body,
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=[application.user.email],
        bcc=[settings.CREDENTIAL_EMAIL]
    )
    message.send(fail_silently=False)


def process_training_complete(request, training, include_comments=True):
    """
    Notify user of training decision
    """
    subject = f'Your application for {settings.SITE_NAME} training'
    estimated_time = 'one week'
    body = loader.render_to_string(
        'notification/email/process_training_complete.html', {
            'training': training,
            'applicant_name': training.user.get_full_name(),
            'domain': get_current_site(request),
            'estimated_time_for_credentialing': estimated_time,
            'example_project': example_credentialed_access_project(),
            'url_prefix': get_url_prefix(request),
            'include_comments': training.reviewer_comments,
            'signature': settings.EMAIL_SIGNATURE,
            'footer': email_footer(), 'SITE_NAME': settings.SITE_NAME
        })

    message = EmailMessage(
        subject=subject,
        body=body,
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=[training.user.email],
        bcc=[settings.CREDENTIAL_EMAIL]
    )
    message.send(fail_silently=False)


def training_application_request(request, training):
    """ Notify user of training submit """

    subject = f'{settings.SITE_NAME} training application notification'
    body = loader.render_to_string(
        'notification/email/notify_training_request.html', {
            'training': training,
            'applicant_name': training.user.get_full_name(),
            'domain': get_current_site(request),
            'url_prefix': get_url_prefix(request),
            'signature': settings.EMAIL_SIGNATURE,
            'footer': email_footer(), 'SITE_NAME': settings.SITE_NAME
        })
    send_mail(subject, body, settings.DEFAULT_FROM_EMAIL,
              [training.user.email], fail_silently=False)


def credential_application_request(request, application):
    """
    Notify user of credentialing decision
    """
    applicant_name = application.get_full_name()
    subject = f'{settings.SITE_NAME} credentialing application notification'
    estimated_time = 'one week'
    body = loader.render_to_string(
        'notification/email/notify_credential_request.html', {
            'application': application,
            'applicant_name': applicant_name,
            'domain': get_current_site(request),
            'estimated_time_for_credentialing': estimated_time,
            'url_prefix': get_url_prefix(request),
            'signature': settings.EMAIL_SIGNATURE,
            'footer': email_footer(), 'SITE_NAME': settings.SITE_NAME
        })

    send_mail(subject, body, settings.DEFAULT_FROM_EMAIL,
              [application.user.email], fail_silently=False)


def remind_reference_identity_check(request, application, auto_rejection_days):
    """
    Send reminder to user that we are waiting for their reference's response on their credentialing application
    """
    applicant_name = application.get_full_name()
    subject = f'{settings.SITE_NAME} credentialing application reminder'
    body = loader.render_to_string(
        'notification/email/notify_remind_reference_identity_check.html', {
            'application': application,
            'applicant_name': applicant_name,
            'domain': get_current_site(request),
            'url_prefix': get_url_prefix(request),
            'signature': settings.EMAIL_SIGNATURE,
            'footer': email_footer(), 'SITE_NAME': settings.SITE_NAME,
            'auto_rejection_days': auto_rejection_days
        })
    send_mail(subject, body, settings.DEFAULT_FROM_EMAIL,
              [application.user.email], fail_silently=False)


def notify_gcp_access_request(data_access, user, project, successful):
    """
    Notify user of GCP access
    """
    subject = f'{settings.SITE_NAME} Google Cloud Platform BigQuery access'
    email = user.cloud_information.gcp_email.email
    if data_access.platform == 3:
        subject = f'{settings.SITE_NAME} Google Cloud Platform storage read access'
    body = loader.render_to_string(
        'notification/email/notify_gcp_access_request.html', {
            'signature': settings.EMAIL_SIGNATURE,
            'data_access': data_access,
            'user': user,
            'project': project,
            'successful': successful,
            'footer': email_footer(),
            'SITE_NAME': settings.SITE_NAME,
        })

    send_mail(subject, body, settings.DEFAULT_FROM_EMAIL, [email], fail_silently=False)


def notify_aws_access_request(user, project, data_access, successful):
    subject = f'{settings.SITE_NAME} Amazon Web Service storage access'
    body = loader.render_to_string(
        'notification/email/notify_aws_access_request.html', {
            'user': user,
            'project': project,
            'successful': successful,
            'contact_email': settings.CONTACT_EMAIL,
            'signature': settings.EMAIL_SIGNATURE,
            'footer': email_footer(), 'SITE_NAME': settings.SITE_NAME,
            'data_access': data_access
        })

    send_mail(subject, body, settings.DEFAULT_FROM_EMAIL,
              [user.email], fail_silently=False)


def notify_owner_data_access_request(users, data_access_request,
                                     request_protocol, request_host):
    subject = f"{settings.SITE_NAME} New Data Access Request"

    for owner in users:
        body = loader.render_to_string(
            'notification/email/notify_owner_data_access_request.html', {
                'user': owner,
                'data_access_request': data_access_request,
                'signature': settings.EMAIL_SIGNATURE,
                'footer': email_footer(), 'SITE_NAME': settings.SITE_NAME,
                'request_host': request_host,
                'request_protocol': request_protocol
            })

        send_mail(subject, body, settings.DEFAULT_FROM_EMAIL,
                  [owner.email],
                  fail_silently=False)


def confirm_user_data_access_request(data_access_request, request_protocol,
                                     request_host):
    subject = f"{settings.SITE_NAME} Data Access Request"

    due_date = timezone.now() + timezone.timedelta(
        days=project.models.DataAccessRequest.DATA_ACCESS_REQUESTS_DAY_LIMIT)

    body = loader.render_to_string(
        'notification/email/confirm_user_data_access_request.html', {
            'data_access_request': data_access_request,
            'signature': settings.EMAIL_SIGNATURE,
            'footer': email_footer(), 'SITE_NAME': settings.SITE_NAME,
            'request_host': request_host,
            'request_protocol': request_protocol,
            'due_date': due_date
        })

    send_mail(subject, body, settings.DEFAULT_FROM_EMAIL,
              [data_access_request.requester.email],
              fail_silently=False)


def notify_user_data_access_request(data_access_request, request_protocol,
                                    request_host):
    subject = f"{settings.SITE_NAME} Data Access Request Decision"

    body = loader.render_to_string(
        'notification/email/notify_user_data_access_request.html', {
            'data_access_request': data_access_request,
            'signature': settings.EMAIL_SIGNATURE,
            'footer': email_footer(), 'SITE_NAME': settings.SITE_NAME,
            'request_host': request_host,
            'request_protocol': request_protocol,
        })

    send_mail(subject, body, settings.DEFAULT_FROM_EMAIL,
              [data_access_request.requester.email],
              fail_silently=False)


def notify_user_data_access_revoked(data_access_request, request_protocol,
                                    request_host):
    subject = f"{settings.SITE_NAME} Data Access Revoked"

    body = loader.render_to_string(
        'notification/email/notify_user_data_access_revoked.html', {
            'data_access_request': data_access_request,
            'signature': settings.EMAIL_SIGNATURE,
            'footer': email_footer(), 'SITE_NAME': settings.SITE_NAME,
            'request_host': request_host,
            'request_protocol': request_protocol,
        })

    send_mail(subject, body, settings.DEFAULT_FROM_EMAIL,
              [data_access_request.requester.email],
              fail_silently=False)


def notify_user_invited_managing_requests(reviewer_invitation, request_protocol, request_host):
    subject = f"{settings.SITE_NAME} Invitation to Review Requests"

    body = loader.render_to_string(
        'notification/email/notify_user_invited_managing_requests.html', {
            'invitation': reviewer_invitation,
            'signature': settings.EMAIL_SIGNATURE,
            'footer': email_footer(), 'SITE_NAME': settings.SITE_NAME,
            'request_host': request_host,
            'request_protocol': request_protocol,
        })

    send_mail(subject, body, settings.DEFAULT_FROM_EMAIL,
              [reviewer_invitation.reviewer.email],
              fail_silently=False)


def notify_owner_data_access_review_withdrawal(reviewer_invitation):
    subject = f"{settings.SITE_NAME} Data Request Reviewer Withdrawal"

    project = reviewer_invitation.project
    for owner in set([project.submitting_author().user, project.corresponding_author().user]):
        body = loader.render_to_string(
            'notification/email/notify_owner_data_access_review_withdrawal.html', {
                'owner': owner,
                'user': reviewer_invitation.reviewer,
                'project': project,
                'signature': settings.EMAIL_SIGNATURE,
                'footer': email_footer(), 'SITE_NAME': settings.SITE_NAME,
            })

        send_mail(subject, body, settings.DEFAULT_FROM_EMAIL,
                  [owner.email],
                  fail_silently=False)


def task_failed_notify(name, attempts, last_error, date_time, task_name, task_params):
    """
    Notify when a task has failed and not rescheduled
    """
    name = name or task_name
    body = loader.render_to_string(
        'notification/email/notify_failed_task.html', {
            'name': name,
            'attempts': attempts,
            'last_error': last_error,
            'date_time': date_time.strftime("%Y-%m-%d %H:%M:%S"),
            'task_name': task_name,
            'task_params': task_params,
            'signature': settings.EMAIL_SIGNATURE
        })
    subject = name + " has failed"
    # This runs inside background_task's Task.reschedule(), before the task
    # is saved or deleted. If sending raised an error, the task would be
    # stuck in the queue, so log email errors instead of raising them.
    try:
        mail_admins(subject, body)
    except Exception:
        LOGGER.exception('Could not send task alert email: %s', subject)


def task_rescheduled_notify(name, attempts, last_error, date_time, task_name, task_params):
    """
    Notify when a task has been rescheduled
    """
    name = name or task_name
    body = loader.render_to_string(
        'notification/email/notify_rescheduled_task.html', {
            'name': name,
            'attempts': attempts,
            'last_error': last_error,
            'date_time': date_time.strftime("%Y-%m-%d %H:%M:%S"),
            'task_name': task_name,
            'task_params': task_params,
            'signature': settings.EMAIL_SIGNATURE
        })
    subject = name + " has been rescheduled"
    # This runs inside background_task's Task.reschedule(), before the task
    # is saved or deleted. If sending raised an error, the task would be
    # stuck in the queue, so log email errors instead of raising them.
    try:
        mail_admins(subject, body)
    except Exception:
        LOGGER.exception('Could not send task alert email: %s', subject)


def notify_account_registration(request, user, uidb64, token, activation_type):
    """
    Send the registration email.
    """
    # Send an email with the activation link
    subject = f"{settings.SITE_NAME} Account Activation"
    activation_link = _get_activation_link(request, uidb64, token, activation_type)
    context = {
        'name': user.get_full_name(),
        'domain': get_current_site(request),
        'uidb64': uidb64,
        'token': token,
        'activation_link': activation_link,
        'SITE_NAME': settings.SITE_NAME,
    }
    body = loader.render_to_string('user/email/register_email.html', context)
    # Not resend the email if there was an integrity error
    send_mail(subject, body, settings.DEFAULT_FROM_EMAIL, [user.email], fail_silently=False)


def _get_activation_link(request, uidb64, token, activation_type):
    url_prefix = get_url_prefix(request)

    return f"{url_prefix}{reverse(activation_type.value, kwargs={'uidb64': uidb64, 'token': token})}"


def notify_participant_event_waitlist(request, user, event):
    """
    Send the event registration email to participant.
    """
    # Send email to the participant to confirm their that their registration request was received

    subject = f"{settings.SITE_NAME} Event Registration"
    context = {
        'name': user.get_full_name(),
        'domain': get_current_site(request),
        'url_prefix': get_url_prefix(request),
        'event_title': event.title,
        'event_url': reverse('event_detail', args=[event.slug]),
        'SITE_NAME': settings.SITE_NAME,
    }
    body = loader.render_to_string('events/email/event_participation_waitlist.html', context)
    # Not resend the email if there was an integrity error
    send_mail(subject, body, settings.DEFAULT_FROM_EMAIL, [user.email], fail_silently=False)


def notify_participant_event_withdraw(request, user, event):
    """
    Send the withdraw email to participant(when participant withdraw their request).
    """

    subject = f"{settings.SITE_NAME} Event Registration Withdrawn"
    context = {
        'name': user.get_full_name(),
        'domain': get_current_site(request),
        'url_prefix': get_url_prefix(request),
        'event_title': event.title,
        'event_url': reverse('event_detail', args=[event.slug]),
        'SITE_NAME': settings.SITE_NAME,
    }
    body = loader.render_to_string('events/email/event_participation_withdraw.html', context)
    # Not resend the email if there was an integrity error
    send_mail(subject, body, settings.DEFAULT_FROM_EMAIL, [user.email], fail_silently=False)


def notify_participant_event_decision(request, user, event, decision, comment_to_applicant):
    """
    Send email to participant about update on their application status.
    """

    subject = f"{settings.SITE_NAME} Event Registration Decision"
    context = {
        'name': user.get_full_name(),
        'domain': get_current_site(request),
        'url_prefix': get_url_prefix(request),
        'event_title': event.title,
        'event_url': reverse('event_detail', args=[event.slug]),
        'decision': decision,
        'comment_to_applicant': comment_to_applicant,
        'SITE_NAME': settings.SITE_NAME,
    }
    body = loader.render_to_string('events/email/event_participation_decision.html', context)
    # Not resend the email if there was an integrity error
    send_mail(subject, body, settings.DEFAULT_FROM_EMAIL, [user.email], fail_silently=False)


def notify_event_participant_application(request, user, registered_user, event):
    """
    Send email to host and co-host about new registration request on event.
    """

    subject = f"{settings.SITE_NAME} {event.title} New Participant Registration"
    context = {
        'name': user.get_full_name(),
        'registered_user_name': registered_user.get_full_name(),
        'url_prefix': get_url_prefix(request),
        'events_home': reverse('event_home'),
        'event_title': event.title,
        'SITE_NAME': settings.SITE_NAME,
    }
    body = loader.render_to_string('events/email/event_registration.html', context)
    # Not resend the email if there was an integrity error
    send_mail(subject, body, settings.DEFAULT_FROM_EMAIL, [user.email], fail_silently=False)


def notify_primary_email(associated_email):
    """
    Inform a user of the primary email address linked to their account.
    Must only be used when the email address is verified.
    """
    if associated_email.is_verified:
        subject = f"Primary email address on {settings.SITE_NAME}"
        context = {
            'name': associated_email.user.get_full_name(),
            'primary_email': associated_email.user.email,
            'SITE_NAME': settings.SITE_NAME,
        }
        body = loader.render_to_string('user/email/notify_primary_email.html', context)
        send_mail(subject, body, settings.DEFAULT_FROM_EMAIL, [associated_email.email], fail_silently=False)


def notify_submitting_author(request, project):
    """
    Notify a user that they have been made submitting author for a project.
    """
    author = project.authors.get(is_submitting=True)
    subject = f"{settings.SITE_NAME}: You are now a submitting author"
    context = {
        'name': author.get_full_name(),
        'project': project,
        'url_prefix': get_url_prefix(request),
        'SITE_NAME': settings.SITE_NAME,
        'signature': settings.EMAIL_SIGNATURE,
        'footer': email_footer()
    }
    body = loader.render_to_string('notification/email/notify_submitting_author.html', context)
    # Not resend the email if there was an integrity error
    send_mail(subject, body, settings.DEFAULT_FROM_EMAIL, [author.user.email], fail_silently=False)


def reviewer_invitation_notify(request, invitation):
    """
    Notify a reviewer that they have been invited to review a project.
    """
    project = invitation.project
    subject = 'Invitation to review project: {}'.format(project.title)

    url_prefix = get_url_prefix(request)
    review_url = url_prefix + reverse(
        'submit_external_review',
        args=[project.slug, invitation.id],
    )
    project_preview_url = url_prefix + reverse(
        'project_preview', args=[project.slug]
    )

    body = loader.render_to_string(
        'notification/email/reviewer_invitation.html', {
            'name': invitation.reviewer.get_full_name(),
            'project': project,
            'review_url': review_url,
            'project_preview_url': project_preview_url,
            'deadline': invitation.review_deadline,
            'editor': invitation.invited_by.get_full_name(),
            'signature': settings.EMAIL_SIGNATURE,
            'project_info': email_project_info(project),
            'footer': email_footer(),
            'SITE_NAME': settings.SITE_NAME,
        })

    message = EmailMessage(
        subject=subject,
        body=body,
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=[invitation.reviewer.email],
        cc=[invitation.invited_by.email],
    )
    message.send(fail_silently=False)


def reviewer_removed_notify(invitation):
    """
    Notify a reviewer that their review is no longer needed.
    """
    project = invitation.project
    subject = 'Review no longer needed: {}'.format(project.title)

    body = loader.render_to_string(
        'notification/email/reviewer_removed.html', {
            'name': invitation.reviewer.get_full_name(),
            'project_title': project.title,
            'signature': settings.EMAIL_SIGNATURE,
            'footer': email_footer(),
            'SITE_NAME': settings.SITE_NAME,
        })

    send_mail(subject, body, settings.DEFAULT_FROM_EMAIL,
              [invitation.reviewer.email], fail_silently=False)


def review_submitted_notify(review):
    """
    Notify the editor that a review has been submitted.
    """
    invitation = review.invitation
    project = invitation.project
    subject = 'External review submitted for project: {}'.format(project.title)

    body = loader.render_to_string(
        'notification/email/review_submitted.html', {
            'name': project.editor.get_full_name(),
            'project': project,
            'reviewer': invitation.reviewer.get_full_name(),
            'recommendation': review.get_recommendation_display(),
            'signature': settings.EMAIL_SIGNATURE,
            'project_info': email_project_info(project),
            'footer': email_footer(),
            'SITE_NAME': settings.SITE_NAME,
        })

    send_mail(subject, body, settings.DEFAULT_FROM_EMAIL,
              [project.editor.email], fail_silently=False)


def all_reviews_complete_notify(project):
    """
    Notify the editor that all required reviews have been submitted.
    """
    subject = 'All external reviews received for project: {}'.format(
        project.title)

    body = loader.render_to_string(
        'notification/email/all_reviews_complete.html', {
            'name': project.editor.get_full_name(),
            'project': project,
            'required_reviews': project.required_reviews,
            'signature': settings.EMAIL_SIGNATURE,
            'project_info': email_project_info(project),
            'footer': email_footer(),
            'SITE_NAME': settings.SITE_NAME,
        })

    send_mail(subject, body, settings.DEFAULT_FROM_EMAIL,
              [project.editor.email], fail_silently=False)


def reviewer_access_request_notify(request, access_request):
    """
    Tell the editor that an author would like a private link for
    journal reviewers. If no editor is assigned yet, tell the
    editorial team instead.
    """
    project = access_request.project
    editor = project.editor
    subject = 'Reviewer access requested: {0}'.format(project.title)
    body = loader.render_to_string(
        'notification/email/reviewer_access_request_notify_editor.html', {
            'name': editor.get_full_name() if editor else 'Colleague',
            'project': project,
            'access_request': access_request,
            'url_prefix': get_url_prefix(request),
            'signature': settings.EMAIL_SIGNATURE,
            'project_info': email_project_info(project),
            'footer': email_footer(),
            'SITE_NAME': settings.SITE_NAME,
        })
    recipient = editor.email if editor else settings.CONTACT_EMAIL
    send_mail(subject, body, settings.DEFAULT_FROM_EMAIL, [recipient], fail_silently=False)

    if editor:
        create_notification(
            recipient=editor,
            notification_type=NotificationType.REVIEWER_ACCESS,
            message='Reviewer access requested: {}'.format(project.title),
            url=reverse('submission_info', args=(project.slug,)) + '?tab=anonymous',
            actor=access_request.requester,
        )


def reviewer_access_response_notify(request, access_request, access_url=None, passphrase=None):
    """
    Tell the author who asked for a reviewer link whether it was
    granted. A granted request includes the link and passphrase.
    """
    project = access_request.project
    requester = access_request.requester
    granted = bool(access_request.response)
    subject = 'Reviewer access {0}: {1}'.format('granted' if granted else 'declined', project.title)
    body = loader.render_to_string(
        'notification/email/reviewer_access_response_notify.html', {
            'name': requester.get_full_name(),
            'project': project,
            'access_request': access_request,
            'granted': granted,
            'access_url': access_url,
            'passphrase': passphrase,
            'expiry_datetime': project.anonymous.first().expiry_datetime if granted else None,
            'url_prefix': get_url_prefix(request),
            'signature': settings.EMAIL_SIGNATURE,
            'project_info': email_project_info(project),
            'footer': email_footer(),
            'SITE_NAME': settings.SITE_NAME,
        })
    send_mail(subject, body, settings.DEFAULT_FROM_EMAIL, [requester.email], fail_silently=False)

    create_notification(
        recipient=requester,
        notification_type=NotificationType.REVIEWER_ACCESS,
        message='Reviewer access {0}: {1}'.format('granted' if granted else 'declined', project.title),
        url=reverse('project_submission', args=(project.slug,)) + '#reviewer-access',
        actor=access_request.responder,
    )
