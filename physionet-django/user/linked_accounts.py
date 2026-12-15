"""
Mapping between the old per-provider link tables (Orcid, KhdpAccount) and
the shared LinkedAccount table.

Each provider has one small mapping class that knows its old model, its
identifier field and the other fields it keeps. Tokens are not copied: they
stay in the old tables.

sync_user() makes a user's LinkedAccount row match their old row; the
views that write the old rows and the backfill_linked_accounts command use
it, and check_linked_accounts and
restore_linked_accounts use the same mappings, so the three can't drift
apart.
"""
from user.models import KhdpAccount, LinkedAccount, Orcid

# Results of sync_user()
CREATED = 'created'
UPDATED = 'updated'
DELETED = 'deleted'
UNCHANGED = 'unchanged'


class LinkedAccountError(ValueError):
    """An old row that cannot be copied to LinkedAccount."""


class ProviderMapping:
    """How one provider's old table maps to LinkedAccount."""
    # The LinkedAccount.Provider value, as a plain string
    key = None
    # The old model, with a one-to-one `user` field and `datetime_added`
    old_model = None
    # The old field that holds the provider's identifier
    id_field = None
    # Other old fields copied into provider_data. Never list tokens here.
    kept_fields = ()

    def describe(self):
        return LinkedAccount.Provider(self.key).label

    def get_old_row(self, user_id):
        """Read the user's old row from the database (not a cached copy), locked."""
        # Locked until the caller's transaction ends, so the backfill and a view
        # that changes the same old row run one after the other: the backfill
        # can't save values it read before a relink, and the two can't both
        # create the user's first LinkedAccount row.
        return self.old_model.objects.select_for_update().filter(user_id=user_id).first()

    def values_from_old(self, old):
        """
        Return the LinkedAccount field values for an old row.

        Raises LinkedAccountError if the row cannot be copied.
        """
        external_id = getattr(old, self.id_field)
        if not external_id:
            raise LinkedAccountError(f'{self.describe()} identifier is empty')
        return {
            'external_id': external_id,
            'linked_at': old.datetime_added,
            'provider_data': {field: getattr(old, field) for field in self.kept_fields},
        }

    def values_to_old(self, linked):
        """
        Return the old model's field values for a LinkedAccount row.

        datetime_added is not included: the old models set it to the
        current time on creation, so it has to be written afterwards. Tokens
        are not included either, so they get the old models' defaults.
        """
        values = {self.id_field: linked.external_id}
        for field in self.kept_fields:
            values[field] = linked.provider_data.get(field, '')
        return values

    @staticmethod
    def differences(linked, values):
        """Return the names of the fields where `linked` differs from `values`."""
        return [field for field, value in values.items() if getattr(linked, field) != value]


class OrcidMapping(ProviderMapping):
    key = LinkedAccount.Provider.ORCID.value
    old_model = Orcid
    id_field = 'orcid_id'
    kept_fields = ('name',)


class KhdpMapping(ProviderMapping):
    key = LinkedAccount.Provider.KHDP.value
    old_model = KhdpAccount
    id_field = 'public_uuid'
    kept_fields = ('khdp_user_id', 'name', 'affiliation', 'email', 'orcid', 'physionet_id')


PROVIDERS = {mapping.key: mapping for mapping in (OrcidMapping(), KhdpMapping())}


def held_by_another_user(user, provider, external_id):
    """
    Return whether another user's old or LinkedAccount row has this identifier.

    `user` is None for a new user (sign-up): then any row counts. Linking
    and sign-up call this before saving, to refuse an identifier another
    user holds, and again after an IntegrityError, to tell a clash with
    another user's link from other failures.
    """
    mapping = PROVIDERS[provider]
    old_rows = mapping.old_model.objects.filter(**{mapping.id_field: external_id})
    linked_rows = LinkedAccount.objects.filter(provider=mapping.key, external_id=external_id)
    if user is not None:
        old_rows = old_rows.exclude(user_id=user.pk)
        linked_rows = linked_rows.exclude(user_id=user.pk)
    return old_rows.exists() or linked_rows.exists()


def sync_user(user, provider):
    """
    Make the user's LinkedAccount row for `provider` match their old row.

    The old row is read fresh from the database and locked until the end of
    the transaction, so callers must call this inside transaction.atomic().
    If the user has no old row, their LinkedAccount row (if any) is deleted.
    Returns CREATED, UPDATED, DELETED or UNCHANGED.

    Raises LinkedAccountError if the old row cannot be copied, and lets
    IntegrityError through if the database refuses the row (for example,
    another user already holds the identifier).
    """
    mapping = PROVIDERS[provider]
    old = mapping.get_old_row(user.pk)
    linked = LinkedAccount.objects.filter(user_id=user.pk, provider=mapping.key).first()

    if old is None:
        if linked is None:
            return UNCHANGED
        linked.delete()
        return DELETED

    values = mapping.values_from_old(old)
    if linked is None:
        LinkedAccount.objects.create(user_id=user.pk, provider=mapping.key, **values)
        return CREATED

    changed = mapping.differences(linked, values)
    if not changed:
        return UNCHANGED
    for field in changed:
        setattr(linked, field, values[field])
    linked.save(update_fields=changed)
    return UPDATED
