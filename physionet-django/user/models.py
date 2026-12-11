import hashlib
import logging
import os
from datetime import timedelta
import uuid

from django.utils.crypto import get_random_string
from django.conf import settings
# from django.contrib.auth. import user_logged_in
from django.contrib.auth import signals
from django.contrib.auth.models import AbstractBaseUser, BaseUserManager, PermissionsMixin, Permission, Group
from django.core import signing
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.core.validators import EmailValidator, FileExtensionValidator
from django.db import models, transaction
from django.db.models.signals import post_save
from django.dispatch import receiver
from django.db.models import CharField, Q
from django.db.models.functions import Lower
from django.utils import timezone
from django.utils.text import slugify
from django.utils.crypto import constant_time_compare
from django.utils.translation import gettext as _

from physionet.utility import get_country_code
from project.enums import AccessPolicy
from project.fields import SafeHTMLField
from project.validators import validate_version
from user import validators
from user.userfiles import UserFiles
from user.enums import TrainingStatus, RequiredField
from user.managers import TrainingQuerySet

logger = logging.getLogger(__name__)

# Support the LOWER() keyword in querysets (e.g. 'Q(email__lower__in)')
CharField.register_lookup(Lower, "lower")

COUNTRIES = (
    ("AF", _("Afghanistan")),
    ("AX", _("Åland Islands")),
    ("AL", _("Albania")),
    ("DZ", _("Algeria")),
    ("AS", _("American Samoa")),
    ("AD", _("Andorra")),
    ("AO", _("Angola")),
    ("AI", _("Anguilla")),
    ("AQ", _("Antarctica")),
    ("AG", _("Antigua and Barbuda")),
    ("AR", _("Argentina")),
    ("AM", _("Armenia")),
    ("AW", _("Aruba")),
    ("AU", _("Australia")),
    ("AT", _("Austria")),
    ("AZ", _("Azerbaijan")),
    ("BS", _("Bahamas")),
    ("BH", _("Bahrain")),
    ("BD", _("Bangladesh")),
    ("BB", _("Barbados")),
    ("BY", _("Belarus")),
    ("BE", _("Belgium")),
    ("BZ", _("Belize")),
    ("BJ", _("Benin")),
    ("BM", _("Bermuda")),
    ("BT", _("Bhutan")),
    ("BO", _("Bolivia (Plurinational State of)")),
    ("BQ", _("Bonaire, Sint Eustatius and Saba")),
    ("BA", _("Bosnia and Herzegovina")),
    ("BW", _("Botswana")),
    ("BV", _("Bouvet Island")),
    ("BR", _("Brazil")),
    ("IO", _("British Indian Ocean Territory")),
    ("BN", _("Brunei Darussalam")),
    ("BG", _("Bulgaria")),
    ("BF", _("Burkina Faso")),
    ("BI", _("Burundi")),
    ("CV", _("Cabo Verde")),
    ("KH", _("Cambodia")),
    ("CM", _("Cameroon")),
    ("CA", _("Canada")),
    ("KY", _("Cayman Islands")),
    ("CF", _("Central African Republic")),
    ("TD", _("Chad")),
    ("CL", _("Chile")),
    ("CN", _("China")),
    ("CX", _("Christmas Island")),
    ("CC", _("Cocos (Keeling) Islands")),
    ("CO", _("Colombia")),
    ("KM", _("Comoros")),
    ("CD", _("Congo (the Democratic Republic of the)")),
    ("CG", _("Congo")),
    ("CK", _("Cook Islands")),
    ("CR", _("Costa Rica")),
    ("CI", _("Côte d'Ivoire")),
    ("HR", _("Croatia")),
    ("CU", _("Cuba")),
    ("CW", _("Curaçao")),
    ("CY", _("Cyprus")),
    ("CZ", _("Czechia")),
    ("DK", _("Denmark")),
    ("DJ", _("Djibouti")),
    ("DM", _("Dominica")),
    ("DO", _("Dominican Republic")),
    ("EC", _("Ecuador")),
    ("EG", _("Egypt")),
    ("SV", _("El Salvador")),
    ("GQ", _("Equatorial Guinea")),
    ("ER", _("Eritrea")),
    ("EE", _("Estonia")),
    ("SZ", _("Eswatini")),
    ("ET", _("Ethiopia")),
    ("FK", _("Falkland Islands  [Malvinas]")),
    ("FO", _("Faroe Islands")),
    ("FJ", _("Fiji")),
    ("FI", _("Finland")),
    ("FR", _("France")),
    ("GF", _("French Guiana")),
    ("PF", _("French Polynesia")),
    ("TF", _("French Southern Territories")),
    ("GA", _("Gabon")),
    ("GM", _("Gambia")),
    ("GE", _("Georgia")),
    ("DE", _("Germany")),
    ("GH", _("Ghana")),
    ("GI", _("Gibraltar")),
    ("GR", _("Greece")),
    ("GL", _("Greenland")),
    ("GD", _("Grenada")),
    ("GP", _("Guadeloupe")),
    ("GU", _("Guam")),
    ("GT", _("Guatemala")),
    ("GG", _("Guernsey")),
    ("GN", _("Guinea")),
    ("GW", _("Guinea-Bissau")),
    ("GY", _("Guyana")),
    ("HT", _("Haiti")),
    ("HM", _("Heard Island and McDonald Islands")),
    ("VA", _("Holy See")),
    ("HN", _("Honduras")),
    ("HK", _("Hong Kong")),
    ("HU", _("Hungary")),
    ("IS", _("Iceland")),
    ("IN", _("India")),
    ("ID", _("Indonesia")),
    ("IR", _("Iran (Islamic Republic of)")),
    ("IQ", _("Iraq")),
    ("IE", _("Ireland")),
    ("IM", _("Isle of Man")),
    ("IL", _("Israel")),
    ("IT", _("Italy")),
    ("JM", _("Jamaica")),
    ("JP", _("Japan")),
    ("JE", _("Jersey")),
    ("JO", _("Jordan")),
    ("KZ", _("Kazakhstan")),
    ("KE", _("Kenya")),
    ("KI", _("Kiribati")),
    ("KP", _("Korea (the Democratic People's Republic of)")),
    ("KR", _("Korea (the Republic of)")),
    ("KW", _("Kuwait")),
    ("KG", _("Kyrgyzstan")),
    ("LA", _("Lao People's Democratic Republic")),
    ("LV", _("Latvia")),
    ("LB", _("Lebanon")),
    ("LS", _("Lesotho")),
    ("LR", _("Liberia")),
    ("LY", _("Libya")),
    ("LI", _("Liechtenstein")),
    ("LT", _("Lithuania")),
    ("LU", _("Luxembourg")),
    ("MO", _("Macao")),
    ("MK", _("Macedonia (the former Yugoslav Republic of)")),
    ("MG", _("Madagascar")),
    ("MW", _("Malawi")),
    ("MY", _("Malaysia")),
    ("MV", _("Maldives")),
    ("ML", _("Mali")),
    ("MT", _("Malta")),
    ("MH", _("Marshall Islands")),
    ("MQ", _("Martinique")),
    ("MR", _("Mauritania")),
    ("MU", _("Mauritius")),
    ("YT", _("Mayotte")),
    ("MX", _("Mexico")),
    ("FM", _("Micronesia (Federated States of)")),
    ("MD", _("Moldova (the Republic of)")),
    ("MC", _("Monaco")),
    ("MN", _("Mongolia")),
    ("ME", _("Montenegro")),
    ("MS", _("Montserrat")),
    ("MA", _("Morocco")),
    ("MZ", _("Mozambique")),
    ("MM", _("Myanmar")),
    ("NA", _("Namibia")),
    ("NR", _("Nauru")),
    ("NP", _("Nepal")),
    ("NL", _("Netherlands")),
    ("NC", _("New Caledonia")),
    ("NZ", _("New Zealand")),
    ("NI", _("Nicaragua")),
    ("NE", _("Niger")),
    ("NG", _("Nigeria")),
    ("NU", _("Niue")),
    ("NF", _("Norfolk Island")),
    ("MP", _("Northern Mariana Islands")),
    ("NO", _("Norway")),
    ("OM", _("Oman")),
    ("PK", _("Pakistan")),
    ("PW", _("Palau")),
    ("PS", _("Palestine, State of")),
    ("PA", _("Panama")),
    ("PG", _("Papua New Guinea")),
    ("PY", _("Paraguay")),
    ("PE", _("Peru")),
    ("PH", _("Philippines")),
    ("PN", _("Pitcairn")),
    ("PL", _("Poland")),
    ("PT", _("Portugal")),
    ("PR", _("Puerto Rico")),
    ("QA", _("Qatar")),
    ("RE", _("Réunion")),
    ("RO", _("Romania")),
    ("RU", _("Russian Federation")),
    ("RW", _("Rwanda")),
    ("BL", _("Saint Barthélemy")),
    ("SH", _("Saint Helena, Ascension and Tristan da Cunha")),
    ("KN", _("Saint Kitts and Nevis")),
    ("LC", _("Saint Lucia")),
    ("MF", _("Saint Martin (French part)")),
    ("PM", _("Saint Pierre and Miquelon")),
    ("VC", _("Saint Vincent and the Grenadines")),
    ("WS", _("Samoa")),
    ("SM", _("San Marino")),
    ("ST", _("Sao Tome and Principe")),
    ("SA", _("Saudi Arabia")),
    ("SN", _("Senegal")),
    ("RS", _("Serbia")),
    ("SC", _("Seychelles")),
    ("SL", _("Sierra Leone")),
    ("SG", _("Singapore")),
    ("SX", _("Sint Maarten (Dutch part)")),
    ("SK", _("Slovakia")),
    ("SI", _("Slovenia")),
    ("SB", _("Solomon Islands")),
    ("SO", _("Somalia")),
    ("ZA", _("South Africa")),
    ("GS", _("South Georgia and the South Sandwich Islands")),
    ("SS", _("South Sudan")),
    ("ES", _("Spain")),
    ("LK", _("Sri Lanka")),
    ("SD", _("Sudan")),
    ("SR", _("Suriname")),
    ("SJ", _("Svalbard and Jan Mayen")),
    ("SE", _("Sweden")),
    ("CH", _("Switzerland")),
    ("SY", _("Syrian Arab Republic")),
    ("TW", _("Taiwan")),
    ("TJ", _("Tajikistan")),
    ("TZ", _("Tanzania, United Republic of")),
    ("TH", _("Thailand")),
    ("TL", _("Timor-Leste")),
    ("TG", _("Togo")),
    ("TK", _("Tokelau")),
    ("TO", _("Tonga")),
    ("TT", _("Trinidad and Tobago")),
    ("TN", _("Tunisia")),
    ("TR", _("Turkey")),
    ("TM", _("Turkmenistan")),
    ("TC", _("Turks and Caicos Islands")),
    ("TV", _("Tuvalu")),
    ("UG", _("Uganda")),
    ("UA", _("Ukraine")),
    ("AE", _("United Arab Emirates")),
    ("GB", _("United Kingdom of Great Britain and Northern Ireland")),
    ("UM", _("United States Minor Outlying Islands")),
    ("US", _("United States of America")),
    ("UY", _("Uruguay")),
    ("UZ", _("Uzbekistan")),
    ("VU", _("Vanuatu")),
    ("VE", _("Venezuela (Bolivarian Republic of)")),
    ("VN", _("Viet Nam")),
    ("VG", _("Virgin Islands (British)")),
    ("VI", _("Virgin Islands (U.S.)")),
    ("WF", _("Wallis and Futuna")),
    ("EH", _("Western Sahara")),
    ("YE", _("Yemen")),
    ("ZM", _("Zambia")),
    ("ZW", _("Zimbabwe")),
)


class UserManager(BaseUserManager):
    """
    Manager object with methods to create
    User instances.
    """

    def create_user(self, email, password, username, is_active=False,
                    is_admin=False, first_names='', last_name=''):
        if is_admin:
            is_active = True

        user = self.model(email=self.normalize_email(email.lower()),
                          username=self.model.normalize_username(username.lower()),
                          is_active=is_active, is_admin=is_admin)
        user.set_password(password)
        user.save(using=self._db)

        Profile.objects.create(user=user, first_names=first_names, last_name=last_name)
        return user

    def create_superuser(self, email, password, username):
        user = self.create_user(email=email, password=password,
                                username=username, is_admin=True)
        return user

    def create_admin(self, email, password, username):
        user = self.create_user(email=email, password=password,
                                username=username, is_active=True)
        admin_group = Group.objects.get(name='Admin')
        user.groups.add(admin_group)
        return user


def validate_unique_email(email):
    """
    Add additional check to the non-primary AssociatedEmail objects.
    The email field in User should be in sync with primary AssociatedEmails.
    """
    if AssociatedEmail.objects.filter(email=email.lower(), is_primary_email=False):
        raise ValidationError(_("User with this email already exists."),
                              code='email_not_unique',)
    if User.objects.filter(email=email.lower()):
        raise ValidationError(_("User with this email already exists."),
                              code='email_not_unique',)


class User(AbstractBaseUser, PermissionsMixin):
    """
    The user authentication model
    """
    email = models.EmailField(max_length=255, unique=True,
                              validators=[validate_unique_email, EmailValidator()])
    username = models.CharField(max_length=50, unique=True,
                                help_text="Required. 4 to 50 characters. "
                                + "Letters, digits and - only. "
                                + "Must start with a letter.",
                                validators=[validators.UsernameValidator()],
                                error_messages={'unique': "A user with that username already exists."})
    sso_id = models.CharField(max_length=256, unique=True, null=True, blank=False)
    join_date = models.DateField(auto_now_add=True)
    last_login = models.DateTimeField(null=True, blank=True)

    public_user_uuid = models.UUIDField(
        default=uuid.uuid4,
        unique=True,
        editable=False,
        db_index=True,
        help_text="Persistent, public identifier for user accounts.",
    )

    # IP address used when account was registered
    registration_ip = models.CharField(max_length=40, db_index=True,
                                       blank=True, null=True)

    # Last time an activation email was sent (for rate limiting resends)
    last_activation_email_sent = models.DateTimeField(blank=True, null=True)

    # Mandatory fields for the default authentication backend
    is_active = models.BooleanField(default=False)
    is_admin = models.BooleanField(default=False)

    is_credentialed = models.BooleanField(default=False)
    credential_datetime = models.DateTimeField(blank=True, null=True)

    USERNAME_FIELD = 'username'
    EMAIL_FIELD = 'email'

    REQUIRED_FIELDS = ['email']
    # Where all the users' files are kept
    RELATIVE_FILE_ROOT = 'users'
    FILE_ROOT = os.path.join(UserFiles().file_root, RELATIVE_FILE_ROOT)

    objects = UserManager()

    class Meta:
        default_permissions = ('view',)
        permissions = [
            ("can_view_admin_console", "Can view the Admin Console"),
        ]

    # Mandatory methods for default authentication backend
    def get_full_name(self, ignore_missing_profile=False):
        try:
            return self.profile.get_full_name()
        except Profile.DoesNotExist:
            if ignore_missing_profile:
                return ''
            raise

    def get_short_name(self):
        return self.profile.first_names

    def __str__(self):
        return self.username

    @property
    def is_staff(self):
        "Is the user a member of staff?"
        return self.is_superuser

    # Custom fields and methods
    def get_emails(self, is_verified=True, include_primary=True):
        """
        Get list of email address strings.

        Args:
            is_verified (bool): If True, return verified email addresses only.
            include_primary (bool): If True, include the primary email address
                in the list.
        """
        if include_primary:
            emails = self.associated_emails.filter(is_verified=is_verified)
        else:
            emails = self.associated_emails.filter(is_verified=is_verified,
                                                   is_primary_email=False)
        return [ae.email for ae in emails]

    def get_primary_email(self):
        """
        Get the primary associated email
        """
        return self.associated_emails.get(is_primary_email=True)

    def get_names(self):
        return self.profile.get_names()

    def disp_name_email(self):
        return '{} --- {}'.format(self.get_full_name(), self.email)

    def can_delete_account(self):
        """
        Return (deletable: bool, reasons: list[str]) indicating whether
        the account can be self-service deleted.
        """
        from challenge.models import Submission
        from events.models import Event, EventParticipant
        from project.models import (
            Author,
            DataAccessRequest,
            DataAccessRequestReviewer,
            DUASignature,
            PublishedAuthor,
            ReviewerInvitation,
        )

        checks = [
            (
                # Staff such as handling editors get console access through
                # groups rather than is_admin
                lambda: self.is_admin or self.is_superuser or self.has_access_to_admin_console(),
                'Your account has admin privileges.',
            ),
            (
                lambda: self.is_credentialed,
                'Your account is credentialed.',
            ),
            (
                lambda: Author.objects.filter(user=self).exists()
                or PublishedAuthor.objects.filter(user=self).exists(),
                'You are an author on one or more projects.',
            ),
            (
                # Includes rejected and withdrawn applications, so that
                # deleting the account can't erase the credentialing history
                lambda: CredentialApplication.objects.filter(user=self).exists(),
                'You have a credential application.',
            ),
            (
                lambda: CredentialApplication.objects.filter(reference_user=self).exists(),
                'You have responded to a credential reference request.',
            ),
            (
                lambda: Training.objects.filter(user=self).exists(),
                'You have training records.',
            ),
            (
                lambda: DataAccessRequest.objects.filter(requester=self).exists(),
                'You have data access requests.',
            ),
            (
                lambda: DataAccessRequestReviewer.objects.filter(reviewer=self).exists(),
                'You are a reviewer of data access requests.',
            ),
            (
                lambda: ReviewerInvitation.objects.filter(reviewer=self).exists(),
                'You have been invited to review a project.',
            ),
            (
                lambda: DUASignature.objects.filter(user=self).exists(),
                'You have signed data use agreements.',
            ),
            (
                lambda: Event.objects.filter(host=self).exists()
                or EventParticipant.objects.filter(user=self, is_cohost=True).exists(),
                'You are hosting events.',
            ),
            (
                lambda: Submission.objects.filter(submitted_by=self).exists(),
                'You have challenge submissions.',
            ),
        ]

        reasons = [msg for check, msg in checks if check()]
        return (not reasons, reasons)

    def file_root(self, relative=False):
        "Where the user's files are stored"
        # GCSUserFiles expects trailing slash for directories
        if relative:
            return os.path.join(User.RELATIVE_FILE_ROOT, self.username, '')
        return os.path.join(User.FILE_ROOT, self.username, '')

    def has_access_to_admin_console(self):
        """
        Returns True if the user has access to the admin console.
        """
        return self.is_superuser or self.has_perm('user.can_view_admin_console')

    def _linked_orcid(self):
        """
        Returns the user's ORCID LinkedAccount row, or None. Uses the
        user's linked accounts if the caller prefetched them.
        """
        for account in self.linked_accounts.all():
            if account.provider == LinkedAccount.Provider.ORCID:
                return account
        return None

    def has_orcid(self):
        """
        Returns True if the user has linked an ORCID iD.
        """
        return self._linked_orcid() is not None

    def get_orcid_id(self):
        """
        Returns the user's ORCID iD, or None.
        """
        account = self._linked_orcid()
        return account.external_id if account else None

    def get_orcid_profile_url(self):
        """
        Returns the URL of the user's ORCID profile, or None.
        """
        orcid_id = self.get_orcid_id()
        return f'{settings.ORCID_DOMAIN}/{orcid_id}' if orcid_id else None

    def is_from_restricted_country(self):
        """
        Check if user registered from a geographically restricted country.
        Returns True if the registration IP is from a blocked region,
        False otherwise, or None if unable to determine.
        """
        if not self.registration_ip:
            return None

        country_code = get_country_code(self.registration_ip)
        return country_code in settings.BLOCKED_REGIONS if country_code else None

    @staticmethod
    def get_users_with_permission(app_label, permission_codename):
        """
        Returns a queryset of users who have the specified permission.
        If the Permission object does not exist, an empty queryset is returned.
        """
        try:
            perm = Permission.objects.get(codename=permission_codename,
                                          content_type__app_label=app_label)
        except Permission.DoesNotExist:
            perm = None

        if perm:
            users = User.objects.filter(Q(groups__permissions=perm)
                                        | Q(user_permissions=perm)).distinct()
        else:
            users = User.objects.none()

        return users

    def get_credentialing_status(self):
        """
        Returns the credentialing status of the user.
        If the user is not credentialed, returns the status of the user's credentialing application.
        """
        if self.is_credentialed:
            return 'Credentialed'
        else:
            application = self.credential_applications.last()
            if not application:
                return 'No application found'

            if application.status == CredentialApplication.Status.PENDING:
                return application.get_review_status()

            return 'No application found'


class UserLogin(models.Model):
    """Represent users' logins, one per record"""
    user = models.ForeignKey('user.User', related_name='login_time',
                             on_delete=models.CASCADE)
    login_date = models.DateTimeField(auto_now_add=True, null=True)
    ip = models.CharField(max_length=50, blank=True, default='', null=True)

    class Meta:
        default_permissions = ()


def update_user_login(sender, **kwargs):
    user = kwargs.pop('user', None)
    request = kwargs.pop('request', None)
    x_forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR')
    ip = ''
    if x_forwarded_for:
        ip = x_forwarded_for.split(',')[0]
    else:
        ip = request.META.get('REMOTE_ADDR')
    UserLogin.objects.create(user=user, ip=ip)
    logger.info('User logged in {0}'.format(user.email))


signals.user_logged_in.connect(update_user_login, sender=User)


class AssociatedEmail(models.Model):
    """
    An email the user associates with their account
    """
    user = models.ForeignKey('user.User', related_name='associated_emails',
                             on_delete=models.CASCADE)
    email = models.EmailField(max_length=255, unique=True,
                              validators=[validate_unique_email, EmailValidator()])
    is_primary_email = models.BooleanField(default=False)
    added_date = models.DateTimeField(auto_now_add=True, null=True)
    verification_date = models.DateTimeField(null=True)

    # Secret token sent to the user, which they must supply to prove
    # they control the email address
    verification_token = models.CharField(max_length=32, blank=True, null=True)

    is_verified = models.BooleanField(default=False)
    is_public = models.BooleanField(default=False)

    # Newsletter consent is recorded against a specific address, so it is
    # clear which address receives the newsletter and when consent was given.
    newsletter_subscribed = models.BooleanField(
        default=False, db_default=False,
        help_text='Whether this address receives the newsletter.')
    newsletter_subscribed_at = models.DateTimeField(
        null=True, blank=True,
        help_text='When the newsletter subscription was last turned on.')

    # Time limit for verification: maximum number of days after
    # 'added_date' during which 'verification_token' may be used.
    VERIFICATION_TIMEOUT_DAYS = 7

    NEWSLETTER_UNSUBSCRIBE_SALT = 'user.AssociatedEmail.newsletter_unsubscribe'

    class Meta:
        default_permissions = ()
        constraints = [
            # Each user receives the newsletter at no more than one address
            models.UniqueConstraint(
                fields=['user'],
                condition=Q(newsletter_subscribed=True),
                name='unique_newsletter_email_per_user',
            ),
        ]

    def __str__(self):
        return self.email

    def subscribe_to_newsletter(self):
        """
        Subscribe this address to the newsletter and record when.
        """
        if not self.newsletter_subscribed:
            self.newsletter_subscribed = True
            self.newsletter_subscribed_at = timezone.now()
            self.save(update_fields=['newsletter_subscribed', 'newsletter_subscribed_at'])

    def unsubscribe_from_newsletter(self):
        """
        Remove this address from the newsletter. The subscription date is
        kept as a record of the most recent consent.
        """
        if self.newsletter_subscribed:
            self.newsletter_subscribed = False
            self.save(update_fields=['newsletter_subscribed'])

    def get_newsletter_unsubscribe_token(self):
        """
        Return a signed token that identifies this address, for use in
        unsubscribe links that work without logging in.

        The token is signed, not encrypted, so it carries a hash of the
        address rather than the address itself. The hash ties the token to
        this address, so it stops working if the address is changed.
        """
        return signing.dumps([self.pk, self._newsletter_email_digest(self.email)],
                             salt=self.NEWSLETTER_UNSUBSCRIBE_SALT)

    @staticmethod
    def _newsletter_email_digest(email):
        return hashlib.sha256(email.lower().encode()).hexdigest()[:16]

    @classmethod
    def from_newsletter_unsubscribe_token(cls, token):
        """
        Return the address identified by an unsubscribe token, or None if
        the token is invalid or the address no longer exists.
        """
        try:
            pk, digest = signing.loads(token, salt=cls.NEWSLETTER_UNSUBSCRIBE_SALT)
        except (signing.BadSignature, TypeError, ValueError):
            return None
        associated_email = cls.objects.filter(pk=pk).first()
        if associated_email is None or not constant_time_compare(
                digest, cls._newsletter_email_digest(associated_email.email)):
            return None
        return associated_email

    def check_token(self, token):
        """
        Check whether the supplied verification token is valid.
        """
        if not token or not self.verification_token:
            return False
        if not constant_time_compare(token, self.verification_token):
            return False
        if self.is_verified:
            return False
        age = timezone.now() - self.added_date
        if age >= timedelta(days=AssociatedEmail.VERIFICATION_TIMEOUT_DAYS):
            return False
        return True


@receiver(post_save, sender=User)
def create_associated_email(sender, **kwargs):
    """
    Creates and attaches a primary AssociatedEmail when a User object is
    created.
    """
    user = kwargs['instance']
    if kwargs['created']:
        email = AssociatedEmail(user=user, email=user.email, is_primary_email=True)
        if user.is_active:
            email.verification_date = timezone.now()
            email.is_verified = True
        email.save()


@receiver(post_save, sender=User)
def update_associated_emails(sender, **kwargs):
    """
    Updates the primary/non-primary status of AssociatedEmails when the
    User object's email field is updated.
    """
    user = kwargs['instance']
    if not kwargs['created'] and kwargs['update_fields'] and 'email' in kwargs['update_fields']:
        old_primary_email = AssociatedEmail.objects.get(user=user, is_primary_email=True)
        new_primary_email = AssociatedEmail.objects.get(user=user, email=user.email)
        old_primary_email.is_primary_email = False
        new_primary_email.is_primary_email = True
        old_primary_email.save()
        new_primary_email.save()


def photo_path(instance, filename):
    """
    Storage path of profile photo relative to media root.
    Keep the original file extension only.
    """
    return 'users/{0}/{1}'.format(instance.user.username, '.'.join(['profile-photo', filename.split('.')[-1]]))


def get_training_path(instance, filename):
    """
    Storage path for training reports relative to media root.
    """
    return f'training/{instance.slug}/training-report.pdf'


class LegacyCredential(models.Model):
    """
    Stores instances of profiles that were credentialed on the old
    pn website.
    """
    first_names = models.CharField(max_length=100, blank=True, default='')
    last_name = models.CharField(max_length=100, blank=True, default='')
    email = models.EmailField(max_length=255, unique=True)
    country = models.CharField(max_length=100, blank=True, default='')
    # These dates are stored as strings in the legacy system.
    # All are credentialed for mimic
    mimic_approval_date = models.CharField(max_length=100)
    eicu_approval_date = models.CharField(max_length=100, blank=True,
                                          default='')
    # Their stated reason for using the data
    info = models.CharField(max_length=300, blank=True, default='')
    # Whether the credentialing has been migrated to an account on the
    # new site
    migrated = models.BooleanField(default=False)
    migration_date = models.DateTimeField(null=True)
    migrated_user = models.ForeignKey('user.User', null=True, on_delete=models.CASCADE)

    reference_email = models.CharField(max_length=255, blank=True, default='')

    revoked_datetime = models.DateTimeField(null=True)

    class Meta:
        default_permissions = ()

    def __str__(self):
        return self.email

    def is_legacy(self):
        return True

    def revoke(self):
        """
        Revokes a legacy application.
        """
        # Removes credentialing from the user
        with transaction.atomic():
            self.revoked_datetime = timezone.now()

            self.migrated_user.is_credentialed = False
            self.migrated_user.credential_datetime = None

            self.migrated_user.save()
            self.save()

        logger.info('Credentialing for user {0} has been removed.'.format(
            self.migrated_user.email))


class Profile(models.Model):
    """
    Class storing profile information which is
    not directly related to account activity
    or authentication.

    This model should contain some fields which help map
    projects to datacite:
    https://schema.datacite.org/
    https://schema.datacite.org/meta/kernel-4.0/doc/DataCite-MetadataKernel_v4.0.pdf
    """
    user = models.OneToOneField('user.User', related_name='profile',
                                on_delete=models.CASCADE)
    first_names = models.CharField(max_length=100, validators=[validators.validate_name])
    last_name = models.CharField(max_length=50, validators=[validators.validate_name])
    affiliation = models.CharField(max_length=250, blank=True, default='',
                                   validators=[validators.validate_affiliation])
    location = models.CharField(max_length=100, blank=True, default='',
                                validators=[validators.validate_location])
    website = models.URLField(default='', blank=True, null=True)
    photo = models.ImageField(upload_to=photo_path, blank=True, null=True,
                              validators=[FileExtensionValidator(['png', 'jpg', 'jpeg'],
                                                                 'Allowed filetypes are png and jpg only.')])

    MAX_PHOTO_SIZE = 2 * 1024 ** 2

    class Meta:
        default_permissions = ()

    def __str__(self):
        return self.get_full_name()

    def get_full_name(self):
        return ' '.join([self.first_names, self.last_name])

    def get_names(self):
        return self.first_names, self.last_name

    def delete_photo(self):
        """
        Delete the photo
        """
        if self.photo:
            UserFiles().remove_photo(UserFiles().get_photo_path(self))
            self.photo = None
            self.save()


class Orcid(models.Model):
    """
    Class for storing ORCID account information.
    Here are examples of expected formats from a sandbox account:
    orcid_id: 0000-0002-8983-9907
    access_token: c4548597-e368-4acb-bd06-1d8bcf13de46
    refresh_token: 3c68e7a9-7418-4d8d-bf31-1afcd2b7c742
    token_expiration: 2242899965.166591
    where the token_expiration is in unix timestamp format (seconds since Jan 1st 1970)
    """
    user = models.OneToOneField('user.User', related_name='orcid',
                                on_delete=models.CASCADE)
    orcid_id = models.CharField(max_length=50, default='', blank=True,
                                validators=[validators.validate_orcid_id])
    # The ORCID side name field has a max of 150 characters - 200 gives a buffer for
    # potential expansion on their side.
    name = models.CharField(max_length=200, default='', blank=True)
    access_token = models.CharField(max_length=50, default='', blank=True,
                                    validators=[validators.validate_orcid_token])
    refresh_token = models.CharField(max_length=50, default='', blank=True,
                                     validators=[validators.validate_orcid_token])
    token_type = models.CharField(max_length=50, default='', blank=True)
    token_scope = models.CharField(max_length=512, default='', blank=True)
    token_expiration = models.DecimalField(max_digits=50, decimal_places=40, default=0)
    datetime_added = models.DateTimeField(auto_now_add=True)

    class Meta:
        default_permissions = ()

    @staticmethod
    def get_orcid_url():
        return settings.ORCID_DOMAIN


class KhdpAccount(models.Model):
    """Stores KHDP OAuth linkage and tokens.

    KHDP provides the following user info fields:
    - publicUuid (required): Persistent UUID for cross-system identification
    - userId: KHDP login ID
    - userName: Full name
    - affiliation: Institution/organization
    - mail: Email address
    - orcid: ORCID iD (if linked)
    - physionetId: PhysioNet public user UUID (if previously shared)
    """

    user = models.OneToOneField(
        'user.User',
        related_name='khdp',
        on_delete=models.CASCADE,
    )

    # Primary identifier from KHDP (publicUuid)
    public_uuid = models.CharField(
        max_length=128,
        default='',
        blank=True,
        unique=True,
        help_text='KHDP publicUuid - persistent identifier',
    )

    # Additional KHDP user info fields (userId may change; store if provided)
    khdp_user_id = models.CharField(max_length=128, blank=True, default='')
    name = models.CharField(max_length=100)
    affiliation = models.CharField(max_length=250)
    email = models.EmailField(max_length=255)
    orcid = models.CharField(max_length=50, blank=True, default='')
    physionet_id = models.CharField(
        max_length=128,
        blank=True,
        default='',
        help_text='PhysioNet public user UUID shared with KHDP',
    )

    # OAuth token information
    access_token = models.CharField(max_length=1024, default='', blank=True)
    token_type = models.CharField(max_length=50, default='', blank=True)
    token_expiration = models.DecimalField(
        max_digits=50,
        decimal_places=40,
        default=0,
    )
    datetime_added = models.DateTimeField(auto_now_add=True)

    class Meta:
        default_permissions = ()

    def __str__(self):
        identifier = self.public_uuid or self.khdp_user_id
        return f"KHDP Account: {self.name} ({identifier})"


class LinkedAccount(models.Model):
    """
    An account at an outside identity provider (ORCID or KHDP) linked to a user.

    This table is meant to replace Orcid and KhdpAccount. For now it is
    filled from them (see user/linked_accounts.py); User.has_orcid() and
    User.get_orcid_id() read the ORCID row.

    external_id is the provider's identifier for the account: the ORCID iD,
    or the KHDP publicUuid. provider_data holds the other fields kept from
    the provider. Tokens are not copied: they stay in the old tables.
    """
    class Provider(models.TextChoices):
        ORCID = 'orcid', 'ORCID'
        KHDP = 'khdp', 'KHDP'

    user = models.ForeignKey('user.User', related_name='linked_accounts', on_delete=models.CASCADE)
    provider = models.CharField(max_length=20, choices=Provider.choices)
    external_id = models.CharField(max_length=255)
    # Copied from the old tables, so this is set explicitly and not
    # auto_now_add.
    linked_at = models.DateTimeField()
    provider_data = models.JSONField(default=dict, blank=True)

    class Meta:
        default_permissions = ()
        constraints = [
            models.UniqueConstraint(
                fields=['provider', 'external_id'],
                name='linkedaccount_unique_provider_external_id',
            ),
            models.UniqueConstraint(
                fields=['user', 'provider'],
                name='linkedaccount_unique_user_provider',
            ),
            models.CheckConstraint(
                condition=~Q(external_id=''),
                name='linkedaccount_external_id_not_blank',
            ),
        ]

    def __str__(self):
        return f"{self.get_provider_display()} account {self.external_id} of user {self.user_id}"


class CredentialApplication(models.Model):
    """
    An application to become credentialed
    """
    RESEARCHER_CATEGORIES = (
        (0, 'Student'),
        (7, 'Graduate Student'),
        (1, 'Postdoc'),
        (2, 'Academic Researcher'),
        (3, 'Hospital Researcher'),
        (4, 'Industry Researcher'),
        (5, 'Government Researcher'),
        (6, 'Independent Researcher'),
    )

    REFERENCE_CATEGORIES = (
        (0, 'Supervisor (required for students and Postdocs)'),
        (1, 'Colleague'),
        (2, 'Coauthor'),
        (3, 'Other'),
    )

    COURSE_CATEGORIES = (
        (0, 'Not for a course'),
        (1, 'I am taking a course using the data'),
    )

    REFERENCE_RESPONSES = (
        ('', '-----------'),
        (1, 'No'),
        (2, 'Yes')
    )

    class Status(models.IntegerChoices):
        PENDING = 0, 'Pending'
        REJECTED = 1, 'Rejected'
        ACCEPTED = 2, 'Accepted'
        WITHDRAWN = 3, 'Withdrawn'
        REVOKED = 4, 'Revoked'

        @classmethod
        def choices_process_application(cls):
            return ((cls.REJECTED, cls.REJECTED.label),
                    (cls.ACCEPTED, cls.ACCEPTED.label),
                    (cls.WITHDRAWN, cls.WITHDRAWN.label))

    class AutoRejectionReason(models.TextChoices):
        NO_RESPONSE_FROM_REFERENCE = 'NRFR', _('No response from reference')

    auto_rejection_reason = models.CharField(
        blank=True, null=True, choices=AutoRejectionReason.choices, max_length=4
    )
    # Maximum size for training_completion_report
    MAX_REPORT_SIZE = 2 * 1024 * 1024

    # Location for storing files associated with the application
    FILE_ROOT = os.path.join(UserFiles().file_root, 'credential-applications')

    slug = models.SlugField(max_length=20, unique=True, db_index=True)
    application_datetime = models.DateTimeField(auto_now_add=True)
    user = models.ForeignKey('user.User', related_name='credential_applications',
                             on_delete=models.CASCADE)
    # Personal fields
    first_names = models.CharField(max_length=100, validators=[validators.validate_name])
    last_name = models.CharField(max_length=50, validators=[validators.validate_name])
    researcher_category = models.PositiveSmallIntegerField(choices=RESEARCHER_CATEGORIES)
    # Organization fields
    organization_name = models.CharField(max_length=200,
                                         validators=[validators.validate_organization])
    job_title = models.CharField(max_length=60,
                                 validators=[validators.validate_job_title])
    city = models.CharField(max_length=100,
                            validators=[validators.validate_city])
    state_province = models.CharField(max_length=100,
                                      validators=[validators.validate_state], default='', blank=True)
    country = models.CharField(max_length=2, choices=COUNTRIES)
    webpage = models.URLField(default='', blank=True)
    zip_code = models.CharField(max_length=60,
                                validators=[validators.validate_zipcode])
    suffix = models.CharField(max_length=60,
                              validators=[validators.validate_suffix], default='', blank=True)
    # Course info
    course_category = models.PositiveSmallIntegerField(choices=COURSE_CATEGORIES,
                                                       null=True, blank=True)
    course_info = models.CharField(max_length=100, default='', blank=True,
                                   validators=[validators.validate_course])
    # Reference
    reference_category = models.PositiveSmallIntegerField(null=True, choices=REFERENCE_CATEGORIES)
    reference_name = models.CharField(max_length=202, default='', validators=[validators.validate_reference_name])
    reference_email = models.EmailField(default='')
    reference_organization = models.CharField(max_length=200, validators=[validators.validate_organization])
    reference_title = models.CharField(max_length=60, default='', validators=[validators.validate_reference_title])
    # 0 1 2 3 = pending, rejected, accepted, withdrawn
    status = models.PositiveSmallIntegerField(default=Status.PENDING,
                                              choices=Status.choices)
    reference_contact_datetime = models.DateTimeField(null=True)
    reference_response_datetime = models.DateTimeField(null=True)
    # Whether reference verifies the applicant. 0 1 2 = null, no, yes
    reference_response = models.PositiveSmallIntegerField(default=0, choices=REFERENCE_RESPONSES)
    reference_response_text = models.CharField(max_length=2000, validators=[validators.validate_reference_response])
    reference_verification_token = models.CharField(max_length=32, blank=True, null=True)
    reference_user = models.ForeignKey(
        'user.User', null=True, blank=True, related_name='reference_responses',
        on_delete=models.SET_NULL,
    )
    research_summary = models.CharField(max_length=1000, validators=[validators.validate_research_summary])
    project_of_interest = models.ForeignKey(
        'project.PublishedProject',
        null=True,
        on_delete=models.SET_NULL,
        limit_choices_to={'access_policy': AccessPolicy.CREDENTIALED},
    )
    decision_datetime = models.DateTimeField(null=True)
    responder = models.ForeignKey('user.User', null=True,
                                  related_name='responded_applications', on_delete=models.SET_NULL)
    responder_comments = models.CharField(max_length=500, default='',
                                          blank=True)
    revoked_datetime = models.DateTimeField(null=True)
    reference_reminder_datetime = models.DateTimeField(null=True)

    class Meta:
        default_permissions = ('change',)

    def get_traffic_status(self):
        has_inst_email = any(validators.is_institutional_email(uemail) for uemail in self.user.get_emails())
        has_orcid = self.user.has_orcid()
        has_webpage = bool(self.webpage)

        if has_inst_email and has_orcid:
            return 'green'
        elif has_inst_email or has_orcid or has_webpage:
            return 'orange'
        else:
            return 'red'

    def file_root(self):
        """Location for storing files associated with the application"""
        return os.path.join(CredentialApplication.FILE_ROOT, self.slug)

    def get_full_name(self):
        return ' '.join([self.first_names, self.last_name])

    def get_latest_by_user(self):
        return CredentialApplication.objects.filter(user=self.user).last()

    def is_latest_by_user(self):
        if self == CredentialApplication.objects.filter(user=self.user).last():
            return True
        else:
            return False

    def is_legacy(self):
        return False

    def time_elapsed(self):
        return (timezone.now() - self.application_datetime).days

    def _apply_decision(self, decision, responder):
        """
        Reject, accept, or withdraw a credentialing application.

        Args:
            decision (int): 1 = reject, 2 = accept, 3 = withdraw.
            responder (str): User object
        """
        self.responder = responder
        self.status = decision
        self.decision_datetime = timezone.now()
        self.save()

    def reject(self, responder):
        """
        Reject a credentialing application.
        """
        self._apply_decision(self.Status.REJECTED, responder)

    def accept(self, responder):
        """
        Reject a credentialing application.
        """
        with transaction.atomic():
            self._apply_decision(self.Status.ACCEPTED, responder)
            # update the user credentials
            user = self.user
            user.is_credentialed = True
            user.credential_datetime = timezone.now()
            user.save()

    def withdraw(self, responder):
        """
        Reject a credentialing application.
        """
        self._apply_decision(self.Status.WITHDRAWN, responder)

    def ref_known_flag(self):
        """
        Returns True if the reference is known, else False. By "Known" we mean
        that the reference has been previously contacted.
        """
        if CredentialApplication.objects.filter(
                reference_email__iexact=self.reference_email,
                reference_contact_datetime__isnull=False).exclude(
                reference_email=''):
            return True
        elif LegacyCredential.objects.filter(
                reference_email__iexact=self.reference_email).exclude(
                reference_email=''):
            return True
        else:
            return False

    def ref_user_flag(self):
        """
        Returns True if the reference is a registered user, else False.
        """
        return self.get_reference_user() is not None

    def get_reference_user(self):
        """
        Return the recorded responder if there is one. Otherwise, for pending
        requests and responses recorded before the responder was stored, look
        up the account associated with the invitation email.
        """
        if self.reference_user is not None:
            return self.reference_user
        try:
            ref = User.objects.get(
                associated_emails__email__iexact=self.reference_email,
                associated_emails__is_verified=True)
            return ref
        except ObjectDoesNotExist:
            return None

    def ref_credentialed_flag(self):
        """
        Returns True if the reference is a credentialed registered user,
        else False.
        """
        ref = self.get_reference_user()
        return ref.is_credentialed if ref is not None else False

    def revoke(self):
        """
        Revokes an approved application.
        """
        # Set the application as unsuccessful with the current datetime
        self.status = self.Status.REVOKED
        self.revoked_datetime = timezone.now()

        # Removes credentialing from the user
        self.user.is_credentialed = False
        self.user.credential_datetime = None

        with transaction.atomic():
            self.user.save()
            self.save()

        logger.info('Credentialing for user {0} has been removed.'.format(
            self.user.email))

    def remove_contact_reference(self):
        """
        Remove the date that indicates when the reference was contacted.
        Note that this may also affect the "known" status of the reference.
        """
        self.reference_contact_datetime = None
        self.save()

    def update_review_status(self, review_status):
        """
        Update the review status of a credentialing application.

        Args:

        """
        self.credential_review.status = review_status
        self.credential_review.save()

    def get_review_status(self):
        """
        Get the current review status of a credentialing application. Hacky.
        Could be simplified to return self.credential_review.status later.
        """
        if not hasattr(self, 'credential_review'):
            status = 'Awaiting review'
        elif self.credential_review.status <= 20:
            status = 'Awaiting review'
        elif self.credential_review.status == 30:
            status = 'Awaiting a response from reference'
        elif self.credential_review.status >= 40:
            status = 'Awaiting final approval'

        return status

    def get_progress_steps(self):
        """
        Return a list of progress steps for the credentialing application.

        Completion follows the review stage, so a skipped reference or a
        reset review doesn't show later steps as complete.
        """
        stage = self.credential_review.status if hasattr(self, 'credential_review') else 0
        steps = [
            {
                'label': 'Application submitted',
                'complete': True,
            },
            {
                'label': 'Identity check',
                'complete': stage >= 20,
            },
        ]
        # The reviewer can skip the reference and go straight to final review
        if not (stage >= 40 and self.reference_contact_datetime is None):
            steps += [
                {
                    'label': 'Reference contacted',
                    'complete': stage >= 30 and self.reference_contact_datetime is not None,
                    'datetime': self.reference_contact_datetime,
                },
                {
                    'label': 'Reference responded',
                    'complete': stage >= 40,
                },
            ]
        steps.append({
            'label': 'Final review',
            'complete': False,
        })
        return steps

    def auto_reject(self, reason):
        """
        Automatically reject this application.
        A reason for rejection (AutoRejectionReason) must be provided.
        """
        self.auto_rejection_reason = reason
        self.reject(responder=None)


class CredentialReview(models.Model):
    """
    Reviews for the CredentialApplications.

    NOTES
    -----
    This relational model will be deleted in the case that a credential
    reviewer decides to "reset" the application, meaning reset it back to the
    "Not in review" stage.

    """
    REVIEW_STATUS_LABELS = (
        ('', '-----------'),
        (0, 'Not in review'),
        (10, 'ID check'),
        (20, 'Reference'),
        (30, 'Reference response'),
        (40, 'Final review'),
    )

    application = models.OneToOneField('user.CredentialApplication',
                                       related_name='credential_review',
                                       on_delete=models.CASCADE)

    status = models.PositiveSmallIntegerField(default=10,
                                              choices=REVIEW_STATUS_LABELS)

    # Log skipped reference
    ref_skipped = models.BooleanField(null=True)

    # Reference response check questions
    responder_comments = models.CharField(max_length=500, default='',
                                          blank=True)

    class Meta:
        default_permissions = ()


class Question(models.Model):
    content = models.CharField(max_length=256)

    class Meta:
        default_permissions = ()

    def __str__(self):
        return self.content


class TrainingType(models.Model):
    """Represents a type of training. For example, CITI training -
    which can be on-platform or off-platform.
    The training type if off-platform, will have a set of questions that
    the admin uses to make sure that the training was properly validated.
    If the training type is on-platform, there will be attached
    courses. Each Course is a version of the training type, and has modules,
    which the user can complete to get the accredition (Training) for
    the particular training type.

    Attributes:
        name (str): The name of the training type.
        description (SafeHTMLField): The description of the training type.
        valid_duration (DurationField, optional): The valid duration of the training type.
        questions (ManyToManyField): The questions associated with the training type.
        required_field (PositiveSmallIntegerField): The required field for the training type.
        home_page (URLField, optional): The home page URL for the training type.

    Meta:
        default_permissions (tuple): The default permissions for the training type.
        permissions (list): The additional permissions for the training type.

    Methods:
        __str__(): Returns a string representation of the training type.
    """
    name = models.CharField(max_length=128)
    description = SafeHTMLField()
    valid_duration = models.DurationField(null=True)
    questions = models.ManyToManyField(Question, related_name='training_types')
    slug = models.SlugField(max_length=128, null=True, unique=True)
    required_field = models.PositiveSmallIntegerField(choices=RequiredField.choices(), default=RequiredField.DOCUMENT)
    home_page = models.URLField(blank=True)

    class Meta:
        default_permissions = ()
        permissions = [
            ("can_review_training", "Can Review Training"),
        ]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if not self.slug:
            slug = slugify(self.name)
            unique_slug = slug
            num = 1
            while TrainingType.objects.filter(slug=unique_slug).exists():
                unique_slug = f'{slug}-{num}'
                num += 1
            self.slug = unique_slug
        return super().save(*args, **kwargs)


class TrainingRegex(models.Model):
    name = models.CharField(max_length=48)
    regex = models.CharField(max_length=128)
    display_order = models.PositiveSmallIntegerField()
    training_type = models.ForeignKey(TrainingType, related_name='certificate_regexes', on_delete=models.CASCADE)

    class Meta:
        default_permissions = ()
        unique_together = ('display_order', 'training_type')

    def __str__(self):
        return self.name


class CITIGroupMapping(models.Model):
    training_type = models.ForeignKey(TrainingType, related_name='citi_group_mappings', on_delete=models.CASCADE)
    citi_group_id = models.IntegerField(unique=True)
    citi_group_name = models.CharField(max_length=256, blank=True)

    class Meta:
        default_permissions = ()

    def __str__(self):
        return f'{self.citi_group_name} ({self.citi_group_id})'


class Training(models.Model):
    slug = models.SlugField(max_length=20, unique=True)
    training_type = models.ForeignKey(TrainingType, on_delete=models.CASCADE)
    user = models.ForeignKey(User, related_name='trainings', on_delete=models.CASCADE)
    status = models.PositiveSmallIntegerField(choices=TrainingStatus.choices(), default=TrainingStatus.REVIEW)
    completion_report = models.FileField(
        upload_to=get_training_path, validators=[FileExtensionValidator(['pdf'], 'File must be a pdf.')], blank=True
    )
    completion_report_url = models.URLField(blank=True)
    application_datetime = models.DateTimeField(auto_now_add=True)
    process_datetime = models.DateTimeField(null=True)
    reviewer = models.ForeignKey(User, related_name='reviewed_trainings', null=True, on_delete=models.SET_NULL)
    reviewer_comments = models.CharField(max_length=512)
    course = models.ForeignKey('training.Course', related_name='trainings', null=True, on_delete=models.SET_NULL)

    objects = TrainingQuerySet.as_manager()

    class Meta:
        default_permissions = ()

    def delete(self, *args, **kwargs):
        if self.completion_report is not None:
            self.completion_report.delete()

        return super().delete(*args, **kwargs)

    def withdraw(self):
        self.status = TrainingStatus.WITHDRAWN
        self.save(update_fields=['status'])

    def accept(self, reviewer):
        self.status = TrainingStatus.ACCEPTED
        self.reviewer = reviewer
        self.process_datetime = timezone.now()
        self.save(update_fields=['status', 'reviewer', 'process_datetime'])

    def reject(self, reviewer, reviewer_comments):
        self.status = TrainingStatus.REJECTED
        self.reviewer = reviewer
        self.reviewer_comments = reviewer_comments
        self.process_datetime = timezone.now()
        self.save(update_fields=['status', 'reviewer', 'reviewer_comments', 'process_datetime'])

    def is_withdrawn(self):
        return self.status == TrainingStatus.WITHDRAWN

    def is_valid(self):
        if self.status == TrainingStatus.ACCEPTED:
            if self.training_type.required_field == RequiredField.PLATFORM:
                if not self.course.valid_duration:
                    return False
                else:
                    return self.process_datetime + self.course.valid_duration >= timezone.now()
            else:
                if not self.training_type.valid_duration:
                    return False
                else:
                    return self.process_datetime + self.training_type.valid_duration >= timezone.now()

    def is_expired(self):
        """checks if it has exceeded the valid period (process_time + duration)
        if no valid duration, its not expired.
        """

        if self.status == TrainingStatus.ACCEPTED:
            if self.training_type.required_field == RequiredField.PLATFORM:
                if not self.course.valid_duration:
                    return False
                else:
                    return self.process_datetime + self.course.valid_duration < timezone.now()
            else:
                if not self.training_type.valid_duration:
                    return False
                else:
                    return self.process_datetime + self.training_type.valid_duration < timezone.now()

    def is_rejected(self):
        return self.status == TrainingStatus.REJECTED

    def is_review(self):
        return self.status == TrainingStatus.REVIEW


class CITIVerification(models.Model):
    training = models.OneToOneField(Training, on_delete=models.CASCADE, related_name='citi_verification')
    lookup_email = models.EmailField(blank=True, default='')
    member_id = models.CharField(max_length=32, blank=True, default='')
    completion_report_id = models.CharField(max_length=32, blank=True, default='')
    member_profile_xml = models.TextField(blank=True, default='')
    completions_xml = models.TextField(blank=True, default='')
    api_error = models.CharField(max_length=512, blank=True, default='')
    auto_approved = models.BooleanField(default=False, db_default=False)
    auto_approval_checked_datetime = models.DateTimeField(null=True, blank=True)
    # Reasons the submission was not eligible for automatic approval, one per line.
    auto_approval_notes = models.TextField(blank=True, default='', db_default='')

    class Meta:
        default_permissions = ()

    def __str__(self):
        return f'CITI verification for training {self.training_id}'


class TrainingQuestion(models.Model):
    question = models.ForeignKey(Question, on_delete=models.CASCADE)
    training = models.ForeignKey(Training, related_name='training_questions', on_delete=models.CASCADE)
    answer = models.BooleanField(null=True)

    class Meta:
        default_permissions = ()


class CloudInformation(models.Model):
    """
    Location where the cloud accounts for the user will be stored
    """
    user = models.OneToOneField('user.User', related_name='cloud_information',
                                on_delete=models.CASCADE)
    gcp_email = models.OneToOneField('user.AssociatedEmail', related_name='gcp_email',
                                     on_delete=models.SET_NULL, null=True)

    # AWS account ID.  For historical reasons this field may be
    # non-null even if the account is not verified.  This field is
    # mainly informational and should not generally be used.
    aws_id = models.CharField(
        max_length=60,
        null=True,
        blank=True,
        default=None,
        validators=[validators.validate_aws_id],
    )
    # AWS unique user ID.  This is a (typically) 21-character string
    # starting with AIDA and uniquely identifies the user.  Not to be
    # confused with access key ID (one user may have multiple access
    # keys.)  This field is verified and should be used for
    # authentication.
    aws_userid = models.CharField(
        max_length=30, null=True, blank=True, unique=True,
        validators=[validators.validate_aws_userid],
    )
    # Structured, readable name (ARN) for the user in AWS.  This field
    # is not necessarily stable (users can be renamed, for example.)
    # Note that only the account and username are verified.
    aws_user_arn = models.CharField(
        max_length=2048, null=True, blank=True, unique=True,
        validators=[validators.validate_aws_user_arn],
    )
    # Date and time that the 'aws_id', 'aws_userid', and
    # 'aws_user_arn' values were verified.
    aws_verification_datetime = models.DateTimeField(null=True)

    class Meta:
        default_permissions = ()


class CodeOfConduct(models.Model):
    name = models.CharField(max_length=100)
    slug = models.SlugField(max_length=120, unique=True)
    version = models.CharField(max_length=15, default='', validators=[validate_version])
    is_active = models.BooleanField(default=False)
    html_content = SafeHTMLField(default='')

    class Meta:
        default_permissions = ('add',)
        unique_together = (('name', 'version'),)

    def __str__(self):
        return self.name


class CodeOfConductSignature(models.Model):
    code_of_conduct = models.ForeignKey(CodeOfConduct, on_delete=models.CASCADE)
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    sign_datetime = models.DateTimeField(auto_now_add=True)

    class Meta:
        default_permissions = ()


class PersonalAccessToken(models.Model):
    """
    A token that a user creates to call the API from scripts.

    The token is shown to the user once, when it is created. Only its
    SHA-256 hash is stored, along with its first few characters so the
    user can tell their tokens apart. Every token starts with PREFIX, so
    leaked tokens are easy to recognize (for example by secret scanners).

    A token grants only its scopes, and only while it has not expired and
    its owner's account is active.
    """
    PREFIX = 'pnpat_'
    RANDOM_LENGTH = 40
    LIFETIME = timedelta(days=60)
    MAX_ACTIVE_PER_USER = 3
    # Number of characters shown in listings, including the prefix.
    DISPLAY_LENGTH = 12
    # last_used is updated at most this often, to avoid a write per request.
    LAST_USED_RESOLUTION = timedelta(hours=1)

    user = models.ForeignKey(User, related_name='personal_access_tokens', on_delete=models.CASCADE)
    token_hash = models.CharField(max_length=64, unique=True)
    display_prefix = models.CharField(max_length=DISPLAY_LENGTH)
    scope = models.CharField(max_length=1000)
    created = models.DateTimeField(auto_now_add=True)
    expires = models.DateTimeField()
    last_used = models.DateTimeField(null=True, blank=True)

    class Meta:
        default_permissions = ()

    def __str__(self):
        return f'{self.display_prefix}... ({self.user})'

    @staticmethod
    def hash_token(token):
        return hashlib.sha256(token.encode()).hexdigest()

    @classmethod
    def create_for_user(cls, user, scopes):
        """
        Create a token and return (instance, token). The token itself is
        not stored, so it must be shown to the user now.
        """
        token = cls.PREFIX + get_random_string(cls.RANDOM_LENGTH)
        instance = cls.objects.create(
            user=user,
            token_hash=cls.hash_token(token),
            display_prefix=token[:cls.DISPLAY_LENGTH],
            scope=' '.join(scopes),
            expires=timezone.now() + cls.LIFETIME,
        )
        return instance, token

    @classmethod
    def active(cls):
        """Tokens that have not expired."""
        return cls.objects.filter(expires__gt=timezone.now())

    @classmethod
    def authenticate(cls, token):
        """
        Return the token's record if it is valid, or None. A token is valid
        if it exists, has not expired, and belongs to an active account.
        """
        if not token.startswith(cls.PREFIX):
            return None
        record = cls.active().select_related('user').filter(token_hash=cls.hash_token(token)).first()
        if record is None or not record.user.is_active:
            return None
        record.record_use()
        return record

    @property
    def scopes(self):
        return set(self.scope.split())

    def has_scopes(self, required):
        return set(required) <= self.scopes

    def is_expired(self):
        return self.expires <= timezone.now()

    def record_use(self):
        now = timezone.now()
        if self.last_used is None or self.last_used < now - self.LAST_USED_RESOLUTION:
            PersonalAccessToken.objects.filter(pk=self.pk).update(last_used=now)
            self.last_used = now
