import logging
from contextlib import nullcontext
from datetime import datetime, date, timedelta
from collections import defaultdict

import django.contrib.auth.views as auth_views
import pytz
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login as auth_login
from django.contrib.auth import logout as auth_logout
from django.contrib.auth import authenticate
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import PasswordResetForm
from django.contrib.auth.tokens import default_token_generator
from django.contrib.sites.shortcuts import get_current_site
from django.core.exceptions import ObjectDoesNotExist, PermissionDenied, ValidationError
from django.core.mail import send_mail
from django.db import DatabaseError, IntegrityError, transaction
from django.http import Http404, HttpResponseRedirect
from django.shortcuts import get_object_or_404, redirect, render
from django.template import loader
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.crypto import constant_time_compare, get_random_string
from django.utils.decorators import method_decorator
from django.utils.encoding import force_bytes, force_str
from django.utils.http import urlsafe_base64_decode, urlsafe_base64_encode
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.debug import sensitive_post_parameters
from notification.utility import (
    credential_application_request,
    get_url_prefix,
    notify_account_registration,
    notify_primary_email,
    process_credential_complete,
    training_application_request,
)
from oauth2_provider.models import (
    get_access_token_model,
    get_application_model,
    get_device_grant_model,
    get_refresh_token_model,
)
from oauthlib.oauth2.rfc6749.errors import InvalidGrantError, OAuth2Error

from physionet import utility
from physionet.middleware.maintenance import (
    ServiceUnavailable,
    allow_post_during_maintenance,
    disallow_during_maintenance,
)
from physionet.models import Section
from physionet.settings.base import StorageTypes
from project.models import Author, DUASignature, PublishedProject
from training.forms import CourseForm
from training.models import Course
from requests_oauthlib import OAuth2Session
from user import forms, validators
from user.awsverification import aws_verification_available
from user.linked_accounts import LinkedAccountError, held_by_another_user, sync_user
from user.models import (
    AssociatedEmail,
    CodeOfConduct,
    CodeOfConductSignature,
    CloudInformation,
    CredentialApplication,
    LegacyCredential,
    LinkedAccount,
    Orcid,
    KhdpAccount,
    PersonalAccessToken,
    User,
    Training,
    TrainingType,
    CITIGroupMapping,
)
from user.tasks import run_citi_api_verification
from user.userfiles import UserFiles
from user.enums import RequiredField, ActivateUserType
from physionet.models import StaticPage
from django.db.models import F
import requests
from time import time
from urllib.parse import urlencode

logger = logging.getLogger(__name__)

ANNOTATION_SCOPES = {
    "annotations:collections:read": {
        "endpoint": "annotations/collections/",
        "name": "Annotation Collections",
        "method": "read",
    },
    "annotations:collections:write": {
        "endpoint": "annotations/collections/",
        "name": "Annotation Collections",
        "method": "write",
    },
    "annotations:types:read": {
        "endpoint": "annotations/types/",
        "name": "Annotation Types",
        "method": "read",
    },
    "annotations:types:write": {
        "endpoint": "annotations/types/",
        "name": "Annotation Types",
        "method": "write",
    },
    "annotations:annotations:read": {
        "endpoint": "annotations/collections/<collection_slug>/",
        "name": "Annotations",
        "method": "read",
    },
    "annotations:annotations:write": {
        "endpoint": "annotations/collections/<collection_slug>/",
        "name": "Annotations",
        "method": "write",
    },
}
SCOPE_TO_ENDPOINT = {
    scope: [data["endpoint"], data["name"]]
    for scope, data in ANNOTATION_SCOPES.items()
}

ENDPOINT_TO_SCOPE = {
    data["endpoint"] + data["method"]: scope
    for scope, data in ANNOTATION_SCOPES.items()
}

# Scopes outside the annotation API that a personal access token can have,
# with the label shown on the token settings page.
DATA_SCOPES = {
    "data:download": "Download files from projects you have access to",
}


def group_scopes_by_model(scopes):
    """
    Group OAuth scopes by their resource type for display purposes.

    Args:
        scopes: List of scope strings (e.g., ["annotations:collections:read"])

    Returns:
        Dict mapping resource names to permission lists
        Example: {"Annotation Collections": ["Read", "Write"]}
    """
    grouped = defaultdict(list)
    for scope in scopes:
        if scope == "data:download":
            grouped["Data"].append("Download")
            continue
        parts = scope.split(":")
        if len(parts) >= 3:
            model_type = parts[1]  # collections, types, annotations
            model_type = model_type.capitalize()
            if model_type != "Annotations":
                model_type = "Annotation " + model_type
            permission = parts[-1].capitalize()
            grouped[model_type].append(permission)
        else:
            grouped["other"].append(scope)
    return dict(grouped)


@method_decorator(allow_post_during_maintenance, 'dispatch')
class LoginView(auth_views.LoginView):
    template_name = 'user/login.html'
    authentication_form = forms.LoginForm
    redirect_authenticated_user = True

    def get_context_data(self, *args, **kwargs):
        context = super().get_context_data(*args, **kwargs)

        orcid_extra_context = {
            'enable_orcid_login': settings.ORCID_LOGIN_ENABLED,
            'orcid_login_button_text': settings.ORCID_LOGIN_BUTTON_TEXT,
        }
        return {**context, **orcid_extra_context}


@method_decorator(allow_post_during_maintenance, 'dispatch')
class SSOLoginView(auth_views.LoginView):
    template_name = 'sso/login.html'
    authentication_form = forms.LoginForm
    redirect_authenticated_user = True

    def get_context_data(self, *args, **kwargs):
        context = super().get_context_data(*args, **kwargs)
        try:
            login_static_page = StaticPage.objects.get(url='/about/login/')
            instruction_sections = Section.objects.filter(static_page=login_static_page)
        except StaticPage.DoesNotExist:
            instruction_sections = []

        sso_extra_context = {
            'sso_login_button_text': settings.SSO_LOGIN_BUTTON_TEXT,
            'orcid_login_button_text': settings.ORCID_LOGIN_BUTTON_TEXT,
            'login_instruction_sections': instruction_sections,
            'enable_orcid_login': settings.ORCID_LOGIN_ENABLED,
        }
        return {**context, **sso_extra_context}


class LogoutView(auth_views.LogoutView):
    http_method_names = ['get', 'post', 'options']

    def get(self, request, *args, **kwargs):
        return render(request, 'user/logout_confirm.html')


class CustomPasswordResetForm(PasswordResetForm):
    def clean_email(self):
        """
        Override the clean_email method to allow for secondary email checks.
        """
        email = self.cleaned_data['email']
        secondary_email = AssociatedEmail.objects.filter(is_verified=True, is_primary_email=False, email=email).first()

        if secondary_email:
            notify_primary_email(secondary_email)

        return email


# Request password reset
class PasswordResetView(auth_views.PasswordResetView):
    template_name = 'user/reset_password_request.html'
    success_url = reverse_lazy('reset_password_sent')
    email_template_name = 'user/email/reset_password_email.html'
    extra_email_context = {'SITE_NAME': settings.SITE_NAME}
    form_class = CustomPasswordResetForm

# Page shown after reset email has been sent
class PasswordResetDoneView(auth_views.PasswordResetDoneView):
    template_name = 'user/reset_password_sent.html'


# Prompt user to enter new password and carry out password reset (if
# url is valid)
@method_decorator(disallow_during_maintenance, 'dispatch')
class PasswordResetConfirmView(auth_views.PasswordResetConfirmView):
    template_name = 'user/reset_password_confirm.html'
    success_url = reverse_lazy('reset_password_complete')


# Password reset successfully carried out
class PasswordResetCompleteView(auth_views.PasswordResetCompleteView):
    template_name = 'user/reset_password_complete.html'


class PasswordChangeView(auth_views.PasswordChangeView):
    success_url = reverse_lazy('edit_password_complete')
    template_name = 'user/edit_password.html'


login = LoginView.as_view()
sso_login = SSOLoginView.as_view()
logout = LogoutView.as_view()
reset_password_request = PasswordResetView.as_view()
reset_password_sent = PasswordResetDoneView.as_view()
reset_password_confirm = PasswordResetConfirmView.as_view()
reset_password_complete = PasswordResetCompleteView.as_view()
edit_password = PasswordChangeView.as_view()


@sensitive_post_parameters('password1', 'password2')
@disallow_during_maintenance
def activate_user(request, uidb64, token):
    """
    Page to active the account of a newly registered user.

    The user will create the password at this stage and then logged in.
    """
    activation_session_token = '_activation_reset_token'
    activation_url_token = 'user-activation'
    title = "Account activation"
    context = {'title': 'Invalid Activation Link', 'isvalid': False}

    try:
        uid = force_str(urlsafe_base64_decode(uidb64))
        user = User.objects.get(pk=uid)
    except (TypeError, ValueError, OverflowError, User.DoesNotExist):
        user = None

    if user and user.is_active:
        messages.success(request, 'The account is active.')
        return redirect('login')

    if request.method == 'GET':
        if token == activation_url_token:
            session_token = request.session.get(activation_session_token)
            if default_token_generator.check_token(user, session_token):
                # If the token is valid, display the password reset form.
                form = forms.ActivationForm(user=user)
                return render(request, 'user/activate_user.html', {
                    'form': form, 'title': title})
        else:
            if default_token_generator.check_token(user, token):
                # Store the token in the session and redirect to the
                # password reset form at a URL without the token. That
                # avoids the possibility of leaking the token in the
                # HTTP Referer header.
                request.session[activation_session_token] = token
                redirect_url = request.path.replace(token, activation_url_token)
                return HttpResponseRedirect(redirect_url)
    else:
        session_token = request.session.get(activation_session_token)
        # Check the activation token before the form, so that the password is
        # only validated for a valid activation link
        if (token == activation_url_token
                and default_token_generator.check_token(user, session_token)):
            form = forms.ActivationForm(user=user, data=request.POST)
            if form.is_valid():
                with transaction.atomic():
                    user.set_password(form.cleaned_data['password1'])
                    user.is_active = True
                    # Check legacy credentials
                    check_legacy_credentials(user, user.email)
                    user.save()
                    email = user.associated_emails.first()
                    email.verification_date = timezone.now()
                    email.is_verified = True
                    email.save()
                    request.session.pop(activation_session_token)
                    logger.info('User activated - {0}'.format(user.email))
                    messages.success(request, 'The account has been activated.')
                    login(request, user)
                    return redirect('project_home')
            return render(request, 'user/activate_user.html', {'form': form,
                'title': title})

    return render(request, 'user/activate_user_complete.html', context)


def check_legacy_credentials(user, email):
    """
    Check whether a user has already been credentialed on the old pn
    site. If so, credential their account and mark the migration.
    """
    legacy_credential = LegacyCredential.objects.filter(email=email,
        migrated=False)
    if legacy_credential:
        legacy_credential = legacy_credential.get()
        user.is_credentialed = True
        # All of them are mimic credentialed
        month, day, year = legacy_credential.mimic_approval_date.split('/')
        dt =  datetime(int(year), int(month), int(day))
        dt = pytz.timezone(timezone.get_default_timezone_name()).localize(dt)
        user.credential_datetime = dt
        legacy_credential.migrated = True
        legacy_credential.migration_date = timezone.now()
        legacy_credential.migrated_user = user
        legacy_credential.save()
        user.save()


def remove_email(request, email_id):
    "Remove a non-primary email associated with a user"
    user = request.user
    try:
        associated_email = AssociatedEmail.objects.get(id=email_id)
        if associated_email.user == user and not associated_email.is_primary_email:
            email = associated_email.email
            associated_email.delete()
            logger.info(f"Removed email {email} from user {user.id}")
            messages.success(request, f"The email address ({email}) has been removed from your account.")
    except AssociatedEmail.DoesNotExist:
        messages.success(request, "The email address has been removed from your account.")


def set_primary_email(request, primary_email_form):
    "Set the selected email as the primary email"
    user = request.user
    if primary_email_form.is_valid():
        associated_email = primary_email_form.cleaned_data['associated_email']
        # Only do something if they selected a different email
        if associated_email.email != user.email:
            logger.info('Primary email changed from: {0} to {1}'.format(user.email, associated_email.email))
            user.email = associated_email.email
            user.save(update_fields=['email'])
            # Change the email field of author objects belonging to
            # the user. Warn them if they are the corresponding
            # author of any projects
            authors = Author.objects.filter(user=user)
            authors.update(corresponding_email=associated_email)
            messages.success(request, 'Your email: {0} has been set as your new primary email.'.format(user.email))
            if authors.filter(is_corresponding=True):
                messages.info(request, 'The corresponding email in all your authoring projects has been set to your new primary email.')


def set_public_email(request, public_email_form):
    "Set the selected email as the public email"
    user = request.user
    if public_email_form.is_valid():
        associated_email = public_email_form.cleaned_data['associated_email']
        current_public_email = user.associated_emails.filter(is_public=True).first()
        # Only do something if they selected a different email
        if associated_email != current_public_email:
            if current_public_email:
                current_public_email.is_public = False
                current_public_email.save()
            # The selection may be None
            if associated_email:
                associated_email.is_public = True
                associated_email.save()
                messages.success(request, 'Your email: {0} has been set to public.'.format(associated_email.email))
            else:
                messages.success(request, 'Your email: {0} has been set to private.'.format(current_public_email.email))


def add_email(request, add_email_form):
    user = request.user
    # noinspection GrazieInspection
    if add_email_form.is_valid():
        token = get_random_string(20)
        associated_email = AssociatedEmail.objects.create(user=user,
            email=add_email_form.cleaned_data['email'],
            verification_token=token)

        # Send an email to the newly added email with a verification link
        uidb64 = force_str(urlsafe_base64_encode(force_bytes(associated_email.pk)))
        subject = f"{settings.SITE_NAME} Email Verification"
        context = {
            'name': user.get_full_name(),
            'domain': get_current_site(request),
            'url_prefix': get_url_prefix(request),
            'uidb64': uidb64,
            'token': token,
            'SITE_NAME': settings.SITE_NAME,
        }
        body = loader.render_to_string('user/email/verify_email_email.html', context)
        send_mail(subject, body, settings.DEFAULT_FROM_EMAIL,
            [add_email_form.cleaned_data['email']], fail_silently=False)
        messages.success(request, 'A verification link has been sent to: {0}'.format(associated_email.email))


@login_required
def edit_emails(request):
    """
    Edit emails page
    """
    user = request.user

    associated_emails = AssociatedEmail.objects.filter(
        user=user).order_by('-is_verified', '-is_primary_email')
    total_associated_emails = associated_emails.count()
    max_associated_emails_allowed = settings.MAX_EMAILS_PER_USER
    primary_email_form = forms.AssociatedEmailChoiceForm(user=user,
                                                   selection_type='primary')
    public_email_form = forms.AssociatedEmailChoiceForm(user=user,
                                                  selection_type='public')
    add_email_form = forms.AddEmailForm()

    if request.method == 'POST':
        if 'remove_email' in request.POST:
            # No form. Just get button value.
            email_id = int(request.POST['remove_email'])
            remove_email(request, email_id)

            # Update the associated_emails count after removing an email
            total_associated_emails = AssociatedEmail.objects.filter(user=user).count()
        elif 'set_primary_email' in request.POST:
            primary_email_form = forms.AssociatedEmailChoiceForm(user=user,
                selection_type='primary', data=request.POST)
            set_primary_email(request, primary_email_form)
        elif 'set_public_email' in request.POST:
            public_email_form = forms.AssociatedEmailChoiceForm(user=user,
                selection_type='public', data=request.POST)
            set_public_email(request, public_email_form)

        elif 'add_email' in request.POST:
            if associated_emails.count() >= settings.MAX_EMAILS_PER_USER:
                messages.error(
                    request,
                    'You have reached the maximum number of email addresses allowed.'
                )
            else:
                add_email_form = forms.AddEmailForm(request.POST)
                add_email(request, add_email_form)

                # Update the associated_emails count after adding a new email
                total_associated_emails = AssociatedEmail.objects.filter(user=user).count()

    context = {'associated_emails': associated_emails,
               'primary_email_form': primary_email_form,
               'add_email_form': add_email_form,
               'public_email_form': public_email_form,
               'total_associated_emails': total_associated_emails,
               'max_associated_emails_allowed': max_associated_emails_allowed}

    context['messages'] = messages.get_messages(request)

    return render(request, 'user/edit_emails.html', context)


@login_required
def edit_communications(request):
    """
    Edit communication preferences, such as the newsletter subscription
    """
    user = request.user
    form = forms.CommunicationsForm(user=user)

    if request.method == 'POST':
        form = forms.CommunicationsForm(user=user, data=request.POST)
        if form.is_valid():
            form.save()
            messages.success(request, 'Your communication preferences have been updated.')
            return redirect('edit_communications')

    has_verified_email = user.associated_emails.filter(is_verified=True).exists()
    # The saved subscription, shown as a status line above the form
    subscribed_email = user.associated_emails.filter(
        is_verified=True, newsletter_subscribed=True).first()
    return render(request, 'user/edit_communications.html',
                  {'form': form, 'has_verified_email': has_verified_email,
                   'subscribed_email': subscribed_email})


def mask_email(email):
    """
    Mask the local part of an email address, e.g. 'r***@example.com',
    so a public page can identify the address without revealing it.
    """
    local, _, domain = email.rpartition('@')
    return '{0}***@{1}'.format(local[:1], domain)


# The token authenticates the request, and mail clients that support
# one-click unsubscribe (RFC 8058) send a POST without a CSRF token.
@csrf_exempt
def newsletter_unsubscribe(request, token):
    """
    Unsubscribe an address from the newsletter without logging in.

    A GET shows a confirmation button rather than unsubscribing, because
    mail scanners follow links in messages automatically.
    """
    associated_email = AssociatedEmail.from_newsletter_unsubscribe_token(token)
    if associated_email is None:
        return render(request, 'user/newsletter_unsubscribe.html', {'isvalid': False}, status=404)

    # The page is public, so anyone holding a forwarded link can see it
    masked_email = mask_email(associated_email.email)

    if request.method == 'POST':
        associated_email.unsubscribe_from_newsletter()
        logger.info('Unsubscribed email {0} of user {1} from the newsletter'.format(
            associated_email.id, associated_email.user_id))
        return render(request, 'user/newsletter_unsubscribe.html',
                      {'isvalid': True, 'unsubscribed': True, 'email': masked_email})

    return render(request, 'user/newsletter_unsubscribe.html',
                  {'isvalid': True, 'unsubscribed': not associated_email.newsletter_subscribed,
                   'email': masked_email})


@login_required
def edit_profile(request):
    """
    Edit the profile fields
    """
    profile = request.user.profile
    form = forms.ProfileForm(instance=profile)

    if request.method == 'POST':
        if settings.SYSTEM_MAINTENANCE_NO_UPLOAD:
            # Allow submitting the form, but do not allow the photo to
            # be modified.
            if 'delete_photo' in request.POST or request.FILES:
                raise ServiceUnavailable()

        if 'edit_profile' in request.POST:
            # Update the profile and return to the same page. Place a message
            # at the top of the page: 'your profile has been updated'
            form = forms.ProfileForm(data=request.POST, files=request.FILES,
                               instance=profile)
            if form.is_valid():
                form.save()
                messages.success(request, 'Your profile has been updated.')
        elif 'delete_photo' in request.POST:
            profile.delete_photo()
            messages.success(request, 'Your profile photo has been deleted.')

        if not form.errors:
            form = forms.ProfileForm(instance=profile)

    return render(request, 'user/edit_profile.html', {'form':form})


def _available_token_endpoints():
    """
    Group the scopes a user can give a token by API endpoint, for the
    scope picker on the token settings page.
    """
    available_endpoints = {}
    for scope in settings.OAUTH2_PROVIDER["SCOPES"]:
        if scope not in SCOPE_TO_ENDPOINT:
            continue
        endpoint, name = SCOPE_TO_ENDPOINT[scope]
        if endpoint not in available_endpoints:
            available_endpoints[endpoint] = {"name": name, "scope_options": []}
        # The scope's last part is the access level, "read" or "write".
        scope_method = scope.split(":")[-1]
        available_endpoints[endpoint]["scope_options"].append({
            "value": endpoint + scope_method,
            "label": scope_method,
            "id": f"{endpoint.replace('/', '-')}{scope_method}",
        })
    return available_endpoints


def _create_personal_access_token(request):
    """
    Create a token with the scopes chosen in the request, and return the
    token, or None after adding an error message.
    """
    active_count = PersonalAccessToken.active().filter(user=request.user).count()
    if active_count >= PersonalAccessToken.MAX_ACTIVE_PER_USER:
        messages.error(
            request,
            f"You can only have up to {PersonalAccessToken.MAX_ACTIVE_PER_USER} active tokens. "
            "Please revoke one first.",
        )
        return None

    available_scopes = settings.OAUTH2_PROVIDER["SCOPES"]
    scopes = []
    for endpoint in request.POST.getlist("annotation_endpoints"):
        scope = ENDPOINT_TO_SCOPE.get(endpoint)
        if scope in available_scopes and scope not in scopes:
            scopes.append(scope)
    for scope in request.POST.getlist("data_scopes"):
        if scope in DATA_SCOPES and scope in available_scopes and scope not in scopes:
            scopes.append(scope)
    if not scopes:
        messages.error(request, "Please select at least one scope for the token.")
        return None

    _, token = PersonalAccessToken.create_for_user(request.user, scopes)
    return token


def _signed_in_applications(user):
    """
    Return the OAuth applications, such as the Python package, that can
    still act for the user: those with an unexpired access token or an
    unrevoked refresh token.
    """
    now = timezone.now()
    application_ids = set(
        get_access_token_model().objects.filter(user=user, expires__gt=now)
        .values_list("application_id", flat=True)
    )
    application_ids.update(
        get_refresh_token_model().objects.filter(user=user, revoked__isnull=True)
        .values_list("application_id", flat=True)
    )
    return get_application_model().objects.filter(id__in=application_ids).order_by("name")


def _sign_out_application(user, application_id):
    """
    Revoke all of the user's OAuth tokens for one application, and expire
    any device codes the user has entered or approved for it but that have
    not yet been exchanged for a token.
    """
    application = get_application_model().objects.filter(id=application_id).first()
    if application is not None:
        DeviceGrant = get_device_grant_model()
        DeviceGrant.objects.filter(
            user=user,
            client_id=application.client_id,
            status__in=[DeviceGrant.AUTHORIZATION_PENDING, DeviceGrant.AUTHORIZED],
        ).update(status=DeviceGrant.EXPIRED)
    for refresh_token in get_refresh_token_model().objects.filter(
        user=user, application_id=application_id, revoked__isnull=True
    ):
        refresh_token.revoke()
    get_access_token_model().objects.filter(user=user, application_id=application_id).delete()


@login_required
def edit_tokens(request):
    """
    Let users create and revoke personal access tokens.

    A new token is shown once, in the response to the request that
    creates it. Only its hash is stored, so it cannot be shown again.
    Both creating and revoking use POST, so they are protected against
    cross-site requests.
    """
    new_token = None
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "revoke":
            token_id = request.POST.get("token_id", "")
            if token_id.isdigit():
                PersonalAccessToken.objects.filter(user=request.user, id=token_id).delete()
            return redirect("edit_tokens")
        if action == "sign_out_application":
            application_id = request.POST.get("application_id", "")
            if application_id.isdigit():
                _sign_out_application(request.user, int(application_id))
                messages.success(request, "Signed out.")
            return redirect("edit_tokens")
        if action != "create":
            return redirect("edit_tokens")
        new_token = _create_personal_access_token(request)
        if new_token is None:
            return redirect("edit_tokens")

    tokens = PersonalAccessToken.objects.filter(user=request.user).order_by("-created")
    for token in tokens:
        token.grouped_scopes = group_scopes_by_model(sorted(token.scopes))

    response = render(
        request,
        "user/edit_tokens.html",
        {
            "tokens": tokens,
            "signed_in_applications": _signed_in_applications(request.user),
            "new_token": new_token,
            "available_endpoints": _available_token_endpoints(),
            "data_scopes": DATA_SCOPES,
            "max_tokens": PersonalAccessToken.MAX_ACTIVE_PER_USER,
            "lifetime_days": PersonalAccessToken.LIFETIME.days,
        },
    )
    if new_token:
        # Keep the page that shows the token out of browser and proxy caches.
        response["Cache-Control"] = "no-store"
    return response



ORCID_LINK_STATE_KEY = 'orcid_link_state'
ORCID_LOGIN_STATE_KEY = 'orcid_login_state'


def _check_orcid_state(request, session_key):
    """
    Check that the state returned by ORCID matches the one stored in the
    session when the flow was started, so that an authorization code can
    only be used by the browser that requested it.
    """
    expected_state = request.session.pop(session_key, None)
    returned_state = request.GET.get('state')
    if not expected_state or not returned_state:
        return False
    return constant_time_compare(expected_state, returned_state)


@login_required
def edit_orcid(request):
    """
    Send a user to orcid.org for authorization to link to their ORCID account, then redirect them to
    views/auth_orcid to save their iD and other token information.  Also provide the option to unlink their
    ORCID account from their account.
    """

    if request.method == 'POST':
        if 'request_orcid' in request.POST:
            client_id = settings.ORCID_CLIENT_ID
            redirect_uri = settings.ORCID_REDIRECT_URI
            scope = list(settings.ORCID_SCOPE.split(","))
            oauth = OAuth2Session(client_id, redirect_uri=redirect_uri, scope=scope)
            authorization_url, state = oauth.authorization_url(settings.ORCID_AUTH_URL)
            request.session[ORCID_LINK_STATE_KEY] = state

            return redirect(authorization_url)

        if 'remove_orcid' in request.POST:
            try:
                with transaction.atomic():
                    Orcid.objects.get(user=request.user).delete()
                    sync_user(request.user, LinkedAccount.Provider.ORCID)
                orcid_html = None
            except ObjectDoesNotExist:
                messages.error(request, 'Object Does Not Exist Error: tried to unlink an object which does not exist.')
                orcid_html = None

    else:
        try:
            orcid_html = Orcid.objects.get(user=request.user)
        except ObjectDoesNotExist:
            orcid_html = None

    return render(request, 'user/edit_orcid.html', {'orcid': orcid_html})

@login_required
@disallow_during_maintenance
def auth_orcid(request):
    """
    Gets a users iD and token information from an ORCID redirect URI after their authorization. Saves the iD and other
    token information. The access_token / refresh_token can be used to make token exchanges for additional
    information in the users account.  Public information can be read without access to the member API at ORCID. Limited
    access information requires an institution account with ORCID for access to the member API. The member API can also
    be used to add new information to a users ORCID profile (ex: a PhysioNet dataset project).  See the .env file for
    an example of how to do token exchanges.
    """

    client_id = settings.ORCID_CLIENT_ID
    redirect_uri = settings.ORCID_REDIRECT_URI
    scope = list(settings.ORCID_SCOPE.split(","))
    oauth = OAuth2Session(client_id, redirect_uri=redirect_uri,
                          scope=scope)

    code = request.GET.get('code')
    if not _check_orcid_state(request, ORCID_LINK_STATE_KEY) or not code:
        messages.error(request, 'Invalid ORCID linking request. Please try linking your account again.')
        return redirect('edit_orcid')

    token_valid, token = _fetch_and_validate_token(request, code, oauth)

    if token_valid:
        orcid_id = token.get('orcid')
        orcid_profile = Orcid.objects.filter(orcid_id=orcid_id).first()
        if orcid_profile and orcid_profile.user != request.user:
            messages.error(request, 'This ORCID account is already in use by another account!')
            return redirect('edit_orcid')

        if orcid_profile is None:
            orcid_profile = Orcid.objects.filter(user=request.user).first() or Orcid(user=request.user)

        orcid_profile.orcid_id = orcid_id
        orcid_profile.name = token.get('name')
        orcid_profile.access_token = token.get('access_token')
        orcid_profile.refresh_token = token.get('refresh_token')
        orcid_profile.token_type = token.get('token_type')
        orcid_profile.token_scope = token.get('scope')
        orcid_profile.token_expiration = token.get('expires_at')
        # Validate before saving, so that a malformed iD saves nothing.
        orcid_profile.full_clean()
        try:
            with transaction.atomic():
                orcid_profile.save()
                sync_user(request.user, LinkedAccount.Provider.ORCID)
        except IntegrityError:
            # Caught outside the atomic block, so both saves are rolled back.
            if not held_by_another_user(request.user, LinkedAccount.Provider.ORCID, orcid_id):
                raise
            messages.error(request, 'This ORCID account is already in use by another account!')
        except LinkedAccountError as e:
            # For example an empty iD: the Orcid row is rolled back too.
            logger.error("ORCID account save failed: %s", str(e), exc_info=True)
            messages.error(request, 'Failed to save ORCID account.')

    return redirect('edit_orcid')


@disallow_during_maintenance
def auth_orcid_login(request):
    """
    Gets a users iD and token information from an ORCID redirect URI after their authorization. Saves the iD and other
    token information. Logs user in if the account already exists or redirects to register form. The access_token /
    refresh_token can be used to make token exchanges for additional information in the users account.  Public
    information can be read without access to the member API at ORCID. Limited access information requires an
    institution account with ORCID for access to the member API. The member API can also be used to add new
    information to a users ORCID profile (ex: a PhysioNet dataset project).  See the .env file for an example of how to
    do token exchanges.
    """
    if not settings.ORCID_LOGIN_ENABLED:
        return redirect('home')

    client_id = settings.ORCID_CLIENT_ID
    redirect_uri = settings.ORCID_LOGIN_REDIRECT_URI
    scope = list(settings.ORCID_SCOPE.split(","))
    oauth = OAuth2Session(client_id, redirect_uri=redirect_uri, scope=scope)

    code = request.GET.get('code')
    if not _check_orcid_state(request, ORCID_LOGIN_STATE_KEY) or not code:
        messages.error(request, 'Invalid ORCID login request. Please try logging in again.')
        return redirect('login')

    token_valid, token = _fetch_and_validate_token(request, code, oauth)

    if token_valid:
        orcid_id = token.get('orcid')
        orcid_profile = Orcid.objects.filter(orcid_id=orcid_id).first()

        if orcid_profile is None:
            request.session['orcid_token'] = token
            return redirect('orcid_register')

        user = authenticate(orcid_profile=orcid_profile)
        if user is None:
            return render(
                request,
                'user/register_done.html',
                {'email': orcid_profile.user.email, 'sso': False},
            )

        auth_login(request, user, backend='user.backends.OrcidAuthBackend')

    return redirect('login')


def _fetch_and_validate_token(request, code, oauth_session):
    """
    Exchange code retrieved from ORCID for token and validate it
    """
    # Keep ORCID's reply, so an unexpected one can be logged.
    reply = {}

    def remember_reply(response):
        reply['response'] = response
        return response

    oauth_session.register_compliance_hook('access_token_response', remember_reply)

    try:
        client_secret = settings.ORCID_CLIENT_SECRET
        token = oauth_session.fetch_token(
            settings.ORCID_TOKEN_URL,
            code=code,
            include_client_id=True,
            client_secret=client_secret,
            timeout=10,
        )
    except InvalidGrantError:
        messages.error(
            request,
            'Invalid Grant Error: authorization code may be expired or invalid.',
        )
        return False, None
    except (OAuth2Error, requests.RequestException) as e:
        # For example, an error page instead of a token, or ORCID can't be reached.
        logger.error('ORCID token request failed: %r. %s', e, _describe_orcid_reply(reply.get('response')))
        messages.error(
            request,
            'ORCID did not respond as expected. Please try again in a few minutes.',
        )
        return False, None

    try:
        validators.validate_orcid_token(token['access_token'])
        if settings.ORCID_LOGIN_ENABLED:
            validators.validate_orcid_id_token(token['id_token'])

        return True, token
    except ValidationError as e:
        logger.error(f'Validation Error: ORCID token validation failed. Error message: {e.message}')
        messages.error(request, 'Validation Error: ORCID token validation failed.')

    return False, None


def _describe_orcid_reply(response):
    """
    Describe ORCID's reply to a token request for the log: the status, content
    type and the start of the body. The body is left out if it might hold a token,
    in any letter case.
    """
    if response is None:
        return 'No reply from ORCID.'
    description = 'ORCID replied HTTP {} ({}).'.format(
        response.status_code, response.headers.get('Content-Type', 'no content type'))
    body = response.text
    if 'token' not in body.lower():
        description += ' Body: {!r}'.format(body[:300])
    return description


@disallow_during_maintenance
def orcid_register(request):
    """
    ORCID Registration view
    GET renders the registration form.
    POST submits the registration form.
    """
    if not settings.ORCID_LOGIN_ENABLED:
        return redirect('home')

    user = request.user
    if user.is_authenticated:
        return redirect('project_home')

    orcid_token = request.session.get('orcid_token')
    if orcid_token is None:
        messages.error(request, 'Please log in with ORCID before creating an account.')
        return redirect('login')

    if request.method == 'POST':
        form = forms.OrcidRegistrationForm(request.POST, orcid_token=orcid_token)

        if form.is_valid():
            try:
                user = form.save()
            except IntegrityError:
                # Two sign-ups with the same iD at the same moment both pass the form's
                # check; the database refuses the second, and nothing of it is saved.
                if not held_by_another_user(None, LinkedAccount.Provider.ORCID, orcid_token.get('orcid')):
                    raise
                form.add_error(None, forms.ORCID_ID_LINKED_MESSAGE)
                return render(request, 'user/orcid_register.html', {'form': form})

            request.session.pop('orcid_token', None)
            uidb64 = force_str(urlsafe_base64_encode(force_bytes(user.pk)))
            token = default_token_generator.make_token(user)
            notify_account_registration(request, user, uidb64, token, activation_type=ActivateUserType.ORCID)

            return render(
                request, 'user/register_done.html', {'email': user.email, 'sso': settings.ENABLE_SSO}
            )
    else:
        form = forms.OrcidRegistrationForm()

    return render(request, 'user/orcid_register.html', {'form': form})


@disallow_during_maintenance
def orcid_init_login(request):
    """
    Builds redirect url and redirects to ORCID authorization page
    """
    if not settings.ORCID_LOGIN_ENABLED:
        return redirect('home')

    client_id = settings.ORCID_CLIENT_ID
    redirect_uri = settings.ORCID_LOGIN_REDIRECT_URI
    scope = settings.ORCID_SCOPE
    auth_url = settings.ORCID_AUTH_URL
    state = get_random_string(32)
    request.session[ORCID_LOGIN_STATE_KEY] = state

    return redirect(
        f'{auth_url}?response_type=code&redirect_uri={redirect_uri}&client_id={client_id}&scope={scope}'
        f'&state={state}'
    )


@disallow_during_maintenance
def activate_orcid_user(request, uidb64, token):
    """Orcid Registration view

    This view activates user and initiate orcid log in flow automatically.
    """
    if not settings.ORCID_LOGIN_ENABLED:
        return redirect('home')

    context = {'title': 'Invalid Activation Link', 'isvalid': False}

    try:
        uid = force_str(urlsafe_base64_decode(uidb64))
        user = User.objects.get(pk=uid)
    except (TypeError, ValueError, OverflowError, User.DoesNotExist):
        user = None

    if user and user.is_active:
        messages.success(request, 'The account is active.')
        return redirect('login')

    if default_token_generator.check_token(user, token):
        with transaction.atomic():
            user.is_active = True
            user.save()
            email = user.associated_emails.first()
            email.verification_date = timezone.now()
            email.is_verified = True
            email.save()
            logger.info('User activated - {0}'.format(user.email))
            messages.success(request, 'The account has been activated.')

        return redirect('orcid_init_login')

    return render(request, 'user/activate_user_complete.html', context)


@login_required
def edit_password_complete(request):
    """
    After password has successfully been changed. Need this view because
    we can't control the edit password view to show a success message.
    """
    return render(request, 'user/edit_password_complete.html')


def public_profile(request, username):
    """
    A user's public profile
    """
    if User.objects.filter(username__iexact=username, is_active=True).exists():
        public_user = User.objects.get(username__iexact=username)
        public_email = public_user.associated_emails.filter(is_public=True).first()
    else:
        raise Http404()

    # get list of projects
    projects = PublishedProject.objects.filter(authors__user=public_user).order_by('-publish_datetime')


    return render(request, 'user/public_profile.html', {
        'public_user':public_user, 'profile':public_user.profile,
        'public_email':public_email, 'projects':projects})


def profile_photo(request, username):
    """
    Serve a user's profile photo
    """
    try:
        user = User.objects.get(username__iexact=username)
    except ObjectDoesNotExist:
        raise Http404()

    if not user.profile.photo:
        raise Http404()

    return UserFiles().serve_photo(user)


def register(request):
    """
    User registration page
    """
    user = request.user
    if user.is_authenticated:
        return redirect('home')

    if request.method == 'POST':
        form = forms.RegistrationForm(request=request, data=request.POST)
        if form.is_valid():
            # Create the new user
            try:
                user = form.save()
            except IntegrityError:
                form.full_clean()
                if form.is_valid():
                    raise
                user = User.objects.get(username=form.data['username'])
            else:
                uidb64 = force_str(urlsafe_base64_encode(force_bytes(
                    user.pk)))
                token = default_token_generator.make_token(user)
                notify_account_registration(request, user, uidb64, token, activation_type=ActivateUserType.DEFAULT)

            return render(request, 'user/register_done.html', {
                'email': user.email})
    else:
        form = forms.RegistrationForm(request=request)

    response = render(request, 'user/register.html', {'form': form})
    form.set_response_cookies(response)
    return response


RESEND_ACTIVATION_COOLDOWN = timedelta(seconds=60)


def resend_activation(request):
    """
    Resend activation email for users who haven't activated their account.
    """
    success = False
    if request.method == 'POST':
        form = forms.ResendActivationForm(request.POST)
        if form.is_valid():
            email = form.cleaned_data['email'].lower()
            try:
                user = User.objects.get(
                    email=email, is_active=False, last_login__isnull=True,
                )
            except User.DoesNotExist:
                user = None

            # During the cooldown, skip sending but show the same message, so
            # a second request doesn't reveal that the account exists
            now = timezone.now()
            if user is not None and not (
                    user.last_activation_email_sent
                    and now - user.last_activation_email_sent < RESEND_ACTIVATION_COOLDOWN):
                uidb64 = force_str(urlsafe_base64_encode(force_bytes(user.pk)))
                token = default_token_generator.make_token(user)
                notify_account_registration(
                    request, user, uidb64, token,
                    activation_type=ActivateUserType.DEFAULT,
                )
                user.last_activation_email_sent = now
                user.save(update_fields=['last_activation_email_sent'])
            success = True
    else:
        form = forms.ResendActivationForm()

    return render(request, 'user/resend_activation.html', {
        'form': form,
        'success': success,
    })


@login_required
def user_settings(request):
    """
    Settings. Redirect to default - settings/profile
    Don't call this 'settings' because there's an import called 'settings'
    """
    return redirect('edit_profile')


@login_required
@disallow_during_maintenance
def verify_email(request, uidb64, token):
    """
    Page to verify an associated email
    """
    user = request.user
    try:
        uid = force_str(urlsafe_base64_decode(uidb64))
        associated_email = AssociatedEmail.objects.get(pk=uid)
    except (TypeError, ValueError, OverflowError, AssociatedEmail.DoesNotExist):
        associated_email = None

    if associated_email is not None and associated_email.user == user:
        # Test that the token is correct
        if associated_email.check_token(token):
            associated_email.verification_date = timezone.now()
            associated_email.is_verified = True
            associated_email.save()
            if not user.is_credentialed:
                check_legacy_credentials(user, associated_email.email)
            logger.info('User {0} verified another email {1}'.format(user.id, associated_email))
            messages.success(request, 'The email address {} has been verified.'.format(
                associated_email))
            return redirect('edit_emails')

    logger.warning('Invalid Verification Link')
    return render(request, 'user/verify_email.html',
        {'title':'Invalid Verification Link', 'isvalid':False})


@login_required
def edit_username(request):
    """
    Edit username settings page
    """
    user = request.user

    form = forms.UsernameChangeForm(instance=user)
    if request.method == 'POST':
        form = forms.UsernameChangeForm(instance=user, data=request.POST)

        if form.is_valid():
            form.save()
            messages.success(request, 'Your username has been updated.')
        else:
            user = User.objects.get(id=user.id)

    return render(request, 'user/edit_username.html', {'form':form,
        'user':user})


@login_required
def edit_credentialing(request):
    """
    Credentials settings page.
    """
    if settings.PAUSE_CREDENTIALING:
        pause_applications = True
        pause_message = settings.PAUSE_CREDENTIALING_MESSAGE or (
            "We are not currently accepting new applications "
            "for credentialed access."
        )
    else:
        pause_applications = False
        pause_message = None

    if settings.TICKET_SYSTEM_URL:
        ticket_system_url = settings.TICKET_SYSTEM_URL
    else:
        ticket_system_url = None

    applications = CredentialApplication.objects.filter(user=request.user)
    current_application = applications.filter(status=CredentialApplication.Status.PENDING).first()
    estimated_time = 'one week'

    if request.method == 'POST' and 'withdraw_credentialing' in request.POST:
        if current_application:
            current_application.withdraw(responder=request.user)
            return render(request, 'user/withdraw_credentialing_success.html')
        else:
            messages.error(request, 'The application has already been processed.')

    progress_steps = current_application.get_progress_steps() if current_application else None

    return render(request, 'user/edit_credentialing.html', {
        'applications': applications,
        'pause_applications': pause_applications,
        'estimated_time_for_credentialing': estimated_time,
        'pause_message': pause_message,
        'current_application': current_application,
        'progress_steps': progress_steps,
        'ticket_system_url': ticket_system_url})


@login_required
def user_credential_applications(request):
    """
    All the credential applications made by a user
    """
    applications = CredentialApplication.objects.filter(
        user=request.user).order_by('-application_datetime')

    return render(request, 'user/user_credential_applications.html',
                  {'applications': applications, 'CredentialApplication': CredentialApplication})


@login_required
def credential_application(request):
    """
    Page to apply for credentialing
    """
    user = request.user
    if user.is_credentialed or CredentialApplication.objects.filter(
            user=user, status=CredentialApplication.Status.PENDING):
        return redirect('edit_credentialing')

    if settings.SYSTEM_MAINTENANCE_NO_UPLOAD:
        raise ServiceUnavailable()

    if request.method == 'POST':
        # We use the individual forms to render the errors in the template
        # if not all valid
        personal_form = forms.PersonalCAF(user=user, data=request.POST, prefix="application")
        research_form = forms.ResearchCAF(data=request.POST, prefix="application")
        reference_form = forms.ReferenceCAF(data=request.POST, prefix="application", user=user)

        form = forms.CredentialApplicationForm(user=user, data=request.POST,
            files=request.FILES,  prefix="application")

        if (personal_form.is_valid() and reference_form.is_valid() and form.is_valid()) and research_form.is_valid():
            application = form.save()
            credential_application_request(request, application)

            CodeOfConductSignature.objects.get_or_create(
                code_of_conduct=CodeOfConduct.objects.filter(is_active=True).first(),
                user=request.user,
            )

            return render(request, 'user/credential_application_complete.html')
        else:
            messages.error(request, 'Invalid submission. See errors below.')
    else:
        personal_form = forms.PersonalCAF(user=user, prefix="application")
        reference_form = forms.ReferenceCAF(prefix="application", user=user)
        research_form = forms.ResearchCAF(prefix="application")
        form = None

    code_of_conduct = CodeOfConduct.objects.filter(is_active=True).first()

    return render(
        request,
        'user/credential_application.html',
        {
            'form': form,
            'personal_form': personal_form,
            'reference_form': reference_form,
            'research_form': research_form,
            'code_of_conduct': code_of_conduct,
        },
    )


@login_required
def edit_training(request):
    """
    Trainings settings page.
    """
    if settings.TICKET_SYSTEM_URL:
        ticket_system_url = settings.TICKET_SYSTEM_URL
    else:
        ticket_system_url = None

    if request.method == "POST":
        if len(request.FILES) == 0 and request.POST.get("training_type") is not None:
            training_slug = TrainingType.objects.get(
                id=request.POST.get("training_type")
            ).slug
            return redirect("platform_training", training_slug)
        training_form = forms.TrainingForm(
            user=request.user,
            data=request.POST,
            files=request.FILES,
            training_type=request.POST.get("training_type"),
        )
        take_course_form = CourseForm(
            training_type=request.POST.get("training_type"), auto_id="op_%s"
        )
        if training_form.is_valid():
            training = training_form.save()
            if CITIGroupMapping.objects.filter(training_type=training.training_type).exists():
                run_citi_api_verification(training.id)
            messages.success(request, "The training has been submitted successfully.")
            training_application_request(request, training_form)
            return redirect('edit_training_detail', training.id)
        else:
            messages.error(request, "Invalid submission. Check the errors below.")
    else:
        training_type = request.GET.get("trainingType")
        take_course_form = None
        if training_type:
            training_form = forms.TrainingForm(
                user=request.user, training_type=training_type
            )
            if Course.objects.filter(
                    training_type__required_field=RequiredField.PLATFORM,
                    is_active=True
            ).exists():
                take_course_form = CourseForm(training_type=training_type, auto_id="op_%s")
        else:
            training_form = forms.TrainingForm(user=request.user)
            if Course.objects.filter(
                    training_type__required_field=RequiredField.PLATFORM,
                    is_active=True
            ).exists():
                take_course_form = CourseForm(auto_id="op_%s")

        expiring_trainings = Training.objects.filter(
            user=request.user,
            process_datetime__lte=date.today() - F('training_type__valid_duration') + timedelta(days=30),
            process_datetime__gt=date.today() - F('training_type__valid_duration')
        )
        if expiring_trainings:
            for training in expiring_trainings:
                days_until_expiry = (
                    training.process_datetime.date() + training.training_type.valid_duration - date.today()
                ).days
                message = f"Your {training.training_type.name} training will expire in {days_until_expiry} days."
                messages.warning(request, message)

    training_qs = Training.objects.select_related("training_type").filter(user=request.user)
    training_by_status = {}
    for label, qs in [
        ("under review", training_qs.get_review()),
        ("in progress", training_qs.get_in_progress()),
        ("active", training_qs.get_valid()),
        ("expired", training_qs.get_expired()),
        ("rejected", training_qs.get_rejected()),
    ]:
        items = list(qs)
        if items:
            training_by_status[label] = items

    return render(
        request,
        "user/edit_training.html",
        {
            "training_form": training_form,
            "ticket_system_url": ticket_system_url,
            "take_course_form": take_course_form,
            "training_by_status": training_by_status,
        },
    )


@login_required
def edit_certification(request):
    """
    Certifications page. Redirects to the training page.
    """
    return redirect("edit_training")


@login_required
def edit_training_detail(request, training_id):
    training = get_object_or_404(Training, pk=training_id, user=request.user)

    if request.method == 'POST':
        if request.POST.get('withdraw') is not None and not training.is_withdrawn():
            training.withdraw()
            messages.success(request, 'The training has been withdrawn.')

    return render(request, 'user/edit_training_detail.html', {'training': training})


@login_required
def training_report(request, training_id):
    """
    Serve a training report file
    """
    trainings = Training.objects.all()
    if not request.user.has_perm('user.change_credentialapplication'):
        trainings = trainings.filter(user=request.user)

    training = get_object_or_404(trainings, id=training_id)

    if settings.STORAGE_TYPE == StorageTypes.GCP:
        return redirect(training.completion_report.url)

    return utility.serve_file(training.completion_report.path, attach=False)


def credential_reference(request, application_slug):
    """
    Support older reference links that do not include a verification token.
    """
    return _credential_reference(request, application_slug)


def credential_reference_verification(request, application_slug, verification_token):
    """
    Page for a reference to verify or reject a credential application.
    """
    return _credential_reference(request, application_slug, verification_token)


def _credential_reference(request, application_slug, verification_token=None):
    application_filter = {
        'slug': application_slug,
    }
    if verification_token is not None:
        application_filter['reference_verification_token'] = verification_token
    submitted = False
    # Lock the application on POST so another response cannot pass the
    # unanswered check before this one is saved.
    with transaction.atomic() if request.method == 'POST' and request.user.is_authenticated else nullcontext():
        applications = CredentialApplication.objects.filter(**application_filter)
        if request.method == 'POST' and request.user.is_authenticated:
            applications = applications.select_for_update()
        application = applications.first()

        # A bad link and a closed request get pages that explain why there is
        # nothing to answer, rather than a redirect to the home page.
        if not application:
            return render(request, 'user/credential_reference_closed.html', {'found': False}, status=404)

        if application.reference_response_datetime is not None:
            return render(request, 'user/credential_reference_already_responded.html')

        if application.status != CredentialApplication.Status.PENDING:
            return render(request, 'user/credential_reference_closed.html', {'found': True})

        if not request.user.is_authenticated:
            return auth_views.redirect_to_login(request.get_full_path(), settings.LOGIN_URL)

        # Applicants cannot act as their own reference, even after adding the
        # reference's address to their account.
        if request.user == application.user:
            raise PermissionDenied

        if not AssociatedEmail.objects.filter(
            user=request.user, email__iexact=application.reference_email, is_verified=True
        ).exists():
            return render(request, 'user/credential_reference_email_mismatch.html',
                          {'reference_email': application.reference_email}, status=403)

        form = forms.CredentialReferenceForm(instance=application)
        if request.method == 'POST':
            form = forms.CredentialReferenceForm(data=request.POST, instance=application)
            if form.is_valid():
                application = form.save(reference_user=request.user)
                submitted = True
            else:
                messages.error(request, 'Invalid submission. See errors below.')

    if submitted:
        # Send email after the response is committed and the lock is released.
        if application.reference_response == 1:
            process_credential_complete(request, application, include_comments=False)

        response = 'verifying' if application.reference_response == 2 else 'denying'
        return render(request, 'user/credential_reference_complete.html',
                      {'response': response, 'application': application})

    return render(request, 'user/credential_reference.html', {'form': form, 'application': application})


@login_required
def edit_cloud(request):
    """
    Page to add the information for cloud usage.

    This page allows the user to specify their credentials for
    accessing cloud services, of which two are currently supported:

    - Google Cloud Platform authentication is based on the email
      address associated with the person's GCP account.  They must
      verify this address through the usual AssociatedEmail
      verification process, after which they can select it as their
      GCP address on this page.

    - Amazon Web Services authentication is based on the AWS "userid"
      (a mostly-random string of alphanumeric characters.)  This
      identity is verified through a two-step process: this page asks
      the person who they are, and the 'edit_cloud_aws' page asks them
      to enter a code to prove it.
    """
    user = request.user
    cloud_info = CloudInformation.objects.get_or_create(user=user)[0]
    form = forms.CloudForm(instance=cloud_info)
    if request.method == 'POST' and 'save-gcp' in request.POST:
        form = forms.CloudForm(instance=cloud_info, data=request.POST)
        if form.is_valid():
            form.save()
            messages.success(request, 'Your cloud information has been saved.')
        else:
            messages.error(request, 'Invalid submission. See errors below.')

    if request.method == 'POST' and 'delete-aws' in request.POST:
        cloud_info.aws_id = None
        cloud_info.aws_userid = None
        cloud_info.aws_user_arn = None
        cloud_info.aws_verification_datetime = None
        cloud_info.save()

    aws_form = forms.AWSIdentityForm()
    if request.method == 'POST' and 'save-aws' in request.POST:
        aws_form = forms.AWSIdentityForm(data=request.POST)
        if aws_form.is_valid():
            request.session['new_aws_account'] = \
                aws_form.cleaned_data['aws_account']
            request.session['new_aws_userid'] = \
                aws_form.cleaned_data['aws_userid']
            request.session['new_aws_user_arn'] = \
                aws_form.cleaned_data['aws_user_arn']
            return redirect('edit_cloud_aws')
        else:
            messages.error(request, 'Invalid submission. See errors below.')

    return render(request, 'user/edit_cloud.html', {
        'user': user,
        'gcp_form': form,
        'aws_form': aws_form,
        'aws_verification_available': aws_verification_available(),
    })


@login_required
def edit_cloud_aws(request):
    """
    Page to submit a code for AWS identity verification.

    Verifying AWS identity is a two-step process.  After entering your
    AWS identity information (account and userid) on the 'edit_cloud'
    page, this page asks you to enter a code (a signed URL) that
    proves you have the appropriate credentials (AWS access key).
    """
    if not aws_verification_available():
        return redirect('edit_cloud')

    site_domain = get_current_site(request).domain
    aws_account = request.session.get('new_aws_account', '')
    aws_userid = request.session.get('new_aws_userid', '')
    aws_user_arn = request.session.get('new_aws_user_arn', '')
    if not (aws_account and aws_userid and aws_user_arn):
        return redirect('edit_cloud')
    form = forms.AWSVerificationForm(user=request.user,
                                     site_domain=site_domain,
                                     aws_account=aws_account,
                                     aws_userid=aws_userid,
                                     aws_user_arn=aws_user_arn)
    if request.method == 'POST' and 'signed_url' in request.POST:
        form = forms.AWSVerificationForm(user=request.user,
                                         site_domain=site_domain,
                                         aws_account=aws_account,
                                         aws_userid=aws_userid,
                                         aws_user_arn=aws_user_arn,
                                         data=request.POST)
        if form.is_valid():
            form.save()
            request.session.pop('new_aws_account')
            request.session.pop('new_aws_userid')
            request.session.pop('new_aws_user_arn')
            messages.success(request, 'Your cloud information has been saved.')
            return redirect('edit_cloud')
        else:
            messages.error(request, 'Invalid submission. See errors below.')

    return render(request, 'user/edit_cloud_aws.html', {'form': form})


@login_required
def view_agreements(request):
    """
    View a list of signed agreements in the user profile.
    """
    user = request.user
    signed_agreements = DUASignature.objects.filter(user=user).order_by('-sign_datetime')
    signed_code_of_conducts = CodeOfConductSignature.objects.filter(user=user).order_by('-sign_datetime')

    return render(
        request,
        'user/view_agreements.html',
        {
            'user': user,
            'signed_agreements': signed_agreements,
            'signed_code_of_conducts': signed_code_of_conducts,
        },
    )

@login_required
def view_signed_agreement(request, dua_signature_id):
    """
    View a printable agreement in the user profile.
    """
    user = request.user
    signed = get_object_or_404(DUASignature, user=user, id=dua_signature_id)

    return render(request, 'user/view_signed_agreement.html',
                  {'user': user, 'signed': signed})


@disallow_during_maintenance
@login_required
def edit_khdp(request):
    """
    KHDP account linking settings page.
    """
    if request.method == 'POST':
        if request.POST.get('request_khdp'):
            client_id = getattr(settings, 'KHDP_CLIENT_ID', None)
            khdp_auth_url = getattr(settings, 'KHDP_AUTH_URL', None)

            if not client_id or not khdp_auth_url:
                logger.error(
                    'KHDP config missing: client_id=%s, khdp_auth_url=%s',
                    bool(client_id), bool(khdp_auth_url),
                )
                messages.error(
                    request,
                    'KHDP configuration is incomplete. Please contact support.',
                )
                return redirect('edit_khdp')

            # Generate callback URL dynamically using reverse + build_absolute_uri
            redirect_uri = request.build_absolute_uri(reverse('auth_khdp'))

            # Generate random nonce for security (stored in session for CSRF/session validation)
            # Note: KHDP does not implement OAuth2 state parameter in callback, so we only use nonce
            nonce = get_random_string(32)

            # Store nonce in session for CSRF validation
            request.session['khdp_nonce'] = nonce
            request.session.modified = True  # Ensure session is saved

            # KHDP expects appId and redirectUrl instead of standard OAuth2 params
            params = {
                'appId': client_id,
                'redirectUrl': redirect_uri,
                'nonce': nonce,
            }
            final_url = f"{khdp_auth_url}?{urlencode(params)}"
            return redirect(final_url)

        elif request.POST.get('remove_khdp'):
            try:
                with transaction.atomic():
                    KhdpAccount.objects.get(user=request.user).delete()
                    sync_user(request.user, LinkedAccount.Provider.KHDP)
                messages.success(request, 'Your KHDP account has been unlinked.')
            except KhdpAccount.DoesNotExist:
                messages.error(
                    request,
                    'No KHDP account currently linked.',
                )
            return redirect('edit_khdp')

    return render(request, 'user/edit_khdp.html')


@disallow_during_maintenance
def auth_khdp(request):
    """
    Handle KHDP OAuth callback and link the account.

    Note: KHDP does not return the 'state' parameter in the callback, so we validate
    CSRF protection through session state instead. The presence of stored state/nonce
    in the session proves the user initiated the flow from PhysioNet.
    """
    # Ensure user is logged in
    if not request.user.is_authenticated:
        messages.error(request, 'You must be logged in to link a KHDP account.')
        return redirect('login')

    # Log all GET parameters for debugging
    logger.info("KHDP callback received with GET parameters: %s", dict(request.GET))

    # We validate CSRF protection by checking that nonce exists in session
    # (meaning user initiated the flow from PhysioNet)
    expected_nonce = request.session.pop('khdp_nonce', None)

    if not expected_nonce:
        logger.warning(
            "KHDP callback received but no nonce in session. "
            "User may not have initiated linking from PhysioNet."
        )
        messages.error(request, 'Invalid linking session. Please try linking your account again.')
        return redirect('edit_khdp')

    # Nonce validation will be done if KHDP returns an ID token in the token response

    client_id = getattr(settings, 'KHDP_CLIENT_ID', None)
    client_secret = getattr(settings, 'KHDP_CLIENT_SECRET', None)
    token_url = getattr(settings, 'KHDP_TOKEN_URL', None)
    userinfo_url = getattr(settings, 'KHDP_USERINFO_URL', None)
    redirect_uri = getattr(settings, 'KHDP_LINK_REDIRECT_URI', None)

    if not all([client_id, client_secret, token_url, userinfo_url, redirect_uri]):
        messages.error(request, 'KHDP configuration is incomplete. Please contact support.')
        return redirect('edit_khdp')

    code = request.GET.get('code')
    if not code:
        messages.error(request, 'Missing authorization code from KHDP.')
        return redirect('edit_khdp')

    # Exchange code for token via direct POST (KHDP expects explicit params)
    try:
        payload = {
            'code': code,
            'appId': client_id,
            'secretKey': client_secret,
        }
        resp = requests.post(
            token_url,
            json=payload,
            headers={'Content-Type': 'application/json'},
            timeout=10,
        )
        # KHDP returns 201 Created, not 200 OK
        if resp.status_code not in (200, 201):
            logger.error("KHDP token exchange failed with status %s: %s", resp.status_code, resp.text)
            messages.error(request, 'Failed to exchange authorization code with KHDP.')
            return redirect('edit_khdp')
        token = resp.json()
    except (requests.RequestException, ValueError) as e:
        logger.error("KHDP token exchange exception: %s", str(e), exc_info=True)
        messages.error(request, 'Failed to exchange authorization code with KHDP.')
        return redirect('edit_khdp')

    # Validate ID token if present (OpenID Connect)
    id_token = token.get('id_token') or token.get('idToken')
    if id_token and expected_nonce:
        try:
            import jwt
            # Decode without verification first to check nonce
            # Full verification would require JWKS endpoint from KHDP
            decoded = jwt.decode(id_token, options={"verify_signature": False})
            token_nonce = decoded.get('nonce')

            if not token_nonce or token_nonce != expected_nonce:
                logger.warning(
                    "KHDP nonce validation failed: expected=%s, received=%s",
                    bool(expected_nonce), bool(token_nonce)
                )
                messages.error(request, 'Invalid ID token nonce. Please try linking your account again.')
                return redirect('edit_khdp')
        except (jwt.DecodeError, jwt.InvalidTokenError, KeyError) as e:
            logger.warning("Failed to validate KHDP ID token: %s", str(e))
            # Don't fail completely if ID token validation fails, but log it
            # This allows fallback to userinfo endpoint

    # Call userinfo with Bearer token
    try:
        access_token = token.get('accessToken') or token.get('access_token')
        resp = requests.get(
            userinfo_url,
            headers={'Authorization': f"Bearer {access_token}"},
            timeout=10,
        )
        if resp.status_code != 200:
            logger.error("KHDP userinfo failed with status %s: %s", resp.status_code, resp.text)
            messages.error(request, 'Failed to retrieve KHDP user information.')
            return redirect('edit_khdp')
        data = resp.json()
    except (requests.RequestException, ValueError) as e:
        logger.error("Error parsing KHDP user information: %s", str(e), exc_info=True)
        messages.error(request, 'Error parsing KHDP user information.')
        return redirect('edit_khdp')

    # Extract KHDP user info (publicUuid is the stable identifier)
    public_uuid = data.get('publicUuid')
    if not public_uuid:
        logger.error("KHDP publicUuid not found in response. Available keys: %s", list(data.keys()))
        messages.error(request, 'KHDP public identifier not found in response.')
        return redirect('edit_khdp')

    khdp_user_id = data.get('userId') or ''

    # Ensure this KHDP account isn't already linked to someone else
    existing = KhdpAccount.objects.filter(public_uuid=public_uuid).first()
    if existing and existing.user != request.user:
        messages.error(request, 'This KHDP account is already linked to another user.')
        return redirect('edit_khdp')

    # Get or create the KhdpAccount for this user
    try:
        account = KhdpAccount.objects.get(user=request.user)
    except KhdpAccount.DoesNotExist:
        account = KhdpAccount(user=request.user)

    # Update fields from KHDP response
    account.public_uuid = public_uuid
    account.khdp_user_id = khdp_user_id
    account.name = data.get('userName', '')
    account.affiliation = data.get('affiliation', '')
    account.email = data.get('mail', '')
    account.orcid = data.get('orcid') or ''
    physionet_id = data.get('physionetId')
    account.physionet_id = physionet_id or ''

    # Store OAuth token information
    account.access_token = access_token or ''
    account.token_type = token.get('tokenType') or token.get('token_type', '')
    expires_in = token.get('expires_in', 0)
    if expires_in:
        account.token_expiration = time() + int(expires_in)

    try:
        account.full_clean()
        with transaction.atomic():
            account.save()
            sync_user(request.user, LinkedAccount.Provider.KHDP)
        logger.info(
            "KHDP account linked for user %s (khdp_user_id=%s)",
            request.user.username,
            account.khdp_user_id,
        )
        messages.success(request, 'Your KHDP account has been linked.')
    except ValidationError as e:
        logger.error("KHDP account validation failed: %s", str(e), exc_info=True)
        messages.error(request, 'Invalid KHDP account data received.')
    except IntegrityError as e:
        # Caught outside the atomic block, so both saves are rolled back.
        if held_by_another_user(request.user, LinkedAccount.Provider.KHDP, public_uuid):
            messages.error(request, 'This KHDP account is already linked to another user.')
        else:
            logger.error("KHDP account save failed: %s", str(e), exc_info=True)
            messages.error(request, 'Failed to save KHDP account.')
    except (DatabaseError, LinkedAccountError) as e:
        logger.error("KHDP account save failed: %s", str(e), exc_info=True)
        messages.error(request, 'Failed to save KHDP account.')

    return redirect('edit_khdp')


@login_required
def delete_account(request):
    """
    Allow users to delete their own account if it has no significant data.
    """
    user = request.user
    deletable, reasons = user.can_delete_account()

    if not deletable:
        return render(request, 'user/delete_account.html', {
            'form': None,
            'deletable': False,
            'reasons': reasons,
        })

    if request.method == 'POST':
        form = forms.DeleteAccountForm(user, data=request.POST)
        if form.is_valid():
            username = user.username
            email = user.email
            logger.info(
                'User deleted their account: username=%s, email=%s',
                username, email,
            )
            # Cascade deletes don't remove files, so remove the photo first
            if hasattr(user, 'profile'):
                user.profile.delete_photo()
            user.delete()
            auth_logout(request)
            return redirect('home')
    else:
        form = forms.DeleteAccountForm(user)

    return render(request, 'user/delete_account.html', {
        'form': form,
        'deletable': True,
        'reasons': reasons,
    })
