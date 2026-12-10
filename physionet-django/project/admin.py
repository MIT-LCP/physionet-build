from background_task.models import Task
from background_task.models import CompletedTask
from django.contrib import admin
from django.db.models import CharField, TextField
from django.forms import Textarea, TextInput
from project import models
from project.modelcomponents.log import AccessLog, GCPLog


class LicenseAdmin(admin.ModelAdmin):
    prepopulated_fields = {'slug': ('name',)}


class LegacyProjectModelAdmin(admin.ModelAdmin):
    formfield_overrides = {
        CharField: {'widget': TextInput(attrs={'size':'200'})},
        TextField: {'widget': Textarea(attrs={'rows':4, 'cols':40})},
    }


class PublishedPublicationInline(admin.TabularInline):
    """
    Used to add/edit the publication of a published project
    """
    model = models.PublishedPublication
    max_num = 1


class PublishedAuthorInline(admin.StackedInline):
    """
    Used to add/edit the authors of a published project
    """
    model = models.PublishedAuthor


class ContactInline(admin.TabularInline):
    """
    Used to add/edit the contact of a published project
    """
    model = models.Contact


class PublishedFundingInline(admin.TabularInline):
    """
    Used to add/edit funding sources of published projects
    """
    model = models.PublishedFunding
    extra = 0


class PublishedProjectAdmin(admin.ModelAdmin):
    fields = ('title', 'abstract', 'background', 'methods',
        'content_description', 'usage_notes', 'installation',
        'acknowledgements', 'conflicts_of_interest', 'release_notes',
        'short_description', 'project_home_page', 'doi')

    readonly_fields = ('publish_datetime',)
    inlines = [PublishedPublicationInline, ContactInline,
               PublishedAuthorInline, PublishedFundingInline]
    list_display = ('title', 'version', 'is_legacy', 'publish_datetime')


class PublishedAffiliationInline(admin.TabularInline):
    """
    Used to add/edit affiliations of published authors
    """
    model = models.PublishedAffiliation
    max_num = 3


class PublishedAuthorAdmin(admin.ModelAdmin):
    list_display = ('project', 'user')
    inlines = [PublishedAffiliationInline]

class TaskAdmin(admin.ModelAdmin):
    display_filter = ['verbose_name']
    list_display = ['verbose_name', 'task_params', 'run_at', 'priority',
        'attempts', 'has_error', 'locked_by', 'locked_by_pid_running', ]


class CompletedTaskAdmin(admin.ModelAdmin):
    display_filter = ['verbose_name']
    list_display = ['verbose_name', 'task_params', 'run_at', 'priority',
        'attempts', 'has_error', 'locked_by', 'locked_by_pid_running', ]


class LogAdmin(admin.ModelAdmin):
    def get_queryset(self, request):
        return super().get_queryset(request).select_related('user').prefetch_related('project')


class UploadAgreementAdmin(admin.ModelAdmin):
    list_display = ('__str__', 'accepted', 'accepted_datetime', 'created_datetime')
    list_filter = ('accepted', 'no_human_subjects', 'derived_data', 'human_subjects_deidentified')
    search_fields = ('author__user__username', 'published_author__user__username')
    raw_id_fields = ('author', 'published_author')
    readonly_fields = ('created_datetime', 'updated_datetime')

    fieldsets = (
        ('Author Information', {
            'fields': ('author', 'published_author')
        }),
        ('Agreement Status', {
            'fields': ('accepted', 'accepted_datetime')
        }),
        ('Data Type Options', {
            'fields': ('no_human_subjects', 'derived_data', 'human_subjects_deidentified'),
            'description': 'At least one option must be selected.'
        }),
        ('Timestamps', {
            'fields': ('created_datetime', 'updated_datetime'),
            'classes': ('collapse',)
        }),
    )


# Unregister the tasks to add the custom tasks to the amdin page
admin.site.unregister(Task)
admin.site.unregister(CompletedTask)


admin.site.register(models.ActiveProject)
admin.site.register(models.ReviewerInvitation)
admin.site.register(models.ExternalReview)
admin.site.register(models.AuthorInvitation)
admin.site.register(models.CoreProject)
admin.site.register(models.LegacyProject, LegacyProjectModelAdmin)
admin.site.register(models.License, LicenseAdmin)
admin.site.register(models.PublishedAuthor, PublishedAuthorAdmin)
admin.site.register(models.PublishedProject, PublishedProjectAdmin)
admin.site.register(models.PublishedTopic)
admin.site.register(models.ProgrammingLanguage)
admin.site.register(models.Reference)
admin.site.register(models.Topic)
admin.site.register(models.Affiliation)
admin.site.register(models.Contact)
admin.site.register(models.ContentType)
admin.site.register(models.CopyeditLog)
admin.site.register(models.DUASignature)
admin.site.register(models.EditLog)
admin.site.register(models.SubmissionMessage)
admin.site.register(models.SubmissionMessageRead)
admin.site.register(models.Publication)
admin.site.register(models.Funding)
admin.site.register(models.PublishedAffiliation)
admin.site.register(models.PublishedPublication)
admin.site.register(models.PublishedReference)
admin.site.register(models.StorageRequest)
admin.site.register(models.GCP)
admin.site.register(AccessLog, LogAdmin)
admin.site.register(GCPLog, LogAdmin)

# Add the custom tasks to the admin page
admin.site.register(Task, TaskAdmin)
admin.site.register(CompletedTask, CompletedTaskAdmin)
admin.site.register(models.UploadAgreement, UploadAgreementAdmin)


class ReadOnlyAdmin(admin.ModelAdmin):
    """
    Records that must not be changed or deleted.
    """
    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class DepositTermsVersionAdmin(ReadOnlyAdmin):
    list_display = ('title', 'number', 'url', 'created_datetime', 'content_hash')


class DepositTermsAcceptanceAdmin(ReadOnlyAdmin):
    list_display = ('author_name', 'stage', 'on_behalf', 'accepted_by_name', 'accepted_datetime',
                    'content_type', 'object_id')
    list_filter = ('stage', 'on_behalf')
    search_fields = ('author_name', 'author_email', 'accepted_by_name')


admin.site.register(models.DepositTermsVersion, DepositTermsVersionAdmin)
admin.site.register(models.DepositTermsAcceptance, DepositTermsAcceptanceAdmin)
