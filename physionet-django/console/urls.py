from console import views
from training import views as training_views
from django.urls import path

urlpatterns = [
    path('', views.console_home,
         name='console_home'),
    path('editor-home/', views.editor_home,
         name='editor_home'),
    # Lists of projects
    path('unsubmitted-projects/', views.unsubmitted_projects,
         name='unsubmitted_projects'),
    path('submitted-projects/', views.submitted_projects,
         name='submitted_projects'),
    path('published-projects/', views.published_projects,
         name='published_projects'),
    path('published-projects/<project_slug>/', views.published_projects,
         name='published_projects_by_slug'),
    path('archived-submissions/', views.archived_submissions, name='archived_submissions'),
    path('projects/search/<bucket>/', views.project_search, name='project_search'),
    path('project-access-manage/<pid>/', views.project_access_manage,
         name='project_access_manage'),
    path('published-projects/<project_slug>/<version>/',
         views.manage_published_project, name='manage_published_project'),
    path('data-access-request/<int:pk>/', views.access_request, name='access_request'),
    path('cloud/mirrors/', views.cloud_mirrors,
         name='cloud_mirrors'),

    # Logs
    path('data-access-logs/', views.project_access_requests_list, name='project_access_requests_list'),
    path('data-access-logs/<int:pk>/', views.project_access_requests_detail, name='project_access_requests_detail'),
    path('project-access-logs/', views.project_access_logs, name='project_access_logs'),
    path('project-access-logs/<pid>/', views.project_access_logs_detail, name='project_access_logs_detail'),
    path('user-access-logs/', views.user_access_logs, name='user_access_logs'),
    path('user-access-logs/<pid>/', views.user_access_logs_detail, name='user_access_logs_detail'),
    path('download-project-accesses/<int:pk>/', views.download_project_accesses, name='download_project_accesses'),
    path('download-user-accesses/<int:pk>/', views.download_user_accesses, name='download_user_accesses'),
    path('gcp-signed-urls-logs/', views.gcp_signed_urls_logs, name='gcp_signed_urls_logs'),
    path('gcp-signed-urls-logs/<int:pk>/', views.gcp_signed_urls_logs_detail, name='gcp_signed_urls_logs_detail'),
    path('download-signed-urls-logs/<int:pk>/', views.download_signed_urls_logs, name='download_signed_urls_logs'),

    # DUA Logs
    path('dua-logs/', views.dua_logs, name='dua_logs'),
    path('dua-logs/<int:pk>/', views.dua_logs_detail, name='dua_logs_detail'),
    path('download-dua-signatures/<int:pk>/', views.download_dua_signatures, name='download_dua_signatures'),
    path('download-all-dua-signatures/', views.download_all_dua_signatures, name='download_all_dua_signatures'),

    # External review
    path('submitted-projects/<project_slug>/external-review/initiate/',
         views.initiate_external_review, name='initiate_external_review'),
    path('submitted-projects/<project_slug>/external-review/',
         views.manage_external_review, name='manage_external_review'),
    path('submitted-projects/<project_slug>/external-review/<int:invitation_id>/submit/',
         views.submit_external_review, name='submit_external_review'),
    path('submitted-projects/<project_slug>/external-review/complete/',
         views.complete_external_review, name='complete_external_review'),
    path('submitted-projects/<project_slug>/external-review/skip/',
         views.skip_external_review, name='skip_external_review'),

    # On hold
    path('submitted-projects/<project_slug>/on-hold/', views.project_on_hold, name='project_on_hold'),

    # Individual edit pages
    path('submitted-projects/<project_slug>/', views.submission_info_redirect, name='submission_info_redirect'),
    path('submitted-projects/<project_slug>/info/', views.submission_info, name='submission_info'),
    path('deposit-terms/<int:version_id>/', views.deposit_terms_version, name='deposit_terms_version'),
    path('submitted-projects/<project_slug>/edit/', views.edit_submission, name='edit_submission'),
    path('submitted-projects/<project_slug>/copyedit/', views.copyedit_submission, name='copyedit_submission'),
    path('submitted-projects/<project_slug>/reopen/', views.reopen_copyedit, name='reopen_copyedit'),
    path('submitted-projects/<project_slug>/awaiting-authors/', views.awaiting_authors, name='awaiting_authors'),
    path('submitted-projects/<project_slug>/publish/', views.publish_submission, name='publish_submission'),
    path('publish-slug-available/<project_slug>/', views.publish_slug_available, name='publish_slug_available'),
    path('submitted-projects/<project_slug>/update-checksums/',
         views.update_submission_checksums,
         name='update_submission_checksums'),

    path('storage-requests/', views.storage_requests,
         name='storage_requests'),

    path('complete-credential-applications/', views.complete_credential_applications,
         name='complete_credential_applications'),
    path('complete-list-credentialed-people/', views.complete_list_credentialed_people,
         name='complete_list_credentialed_people'),
    path('credential-applications/<status>', views.credential_applications,
         name='credential_applications'),
    path('known-references/', views.known_references,
         name='known_references'),
    path('known-references/search/', views.known_references_search,
         name='known_references_search'),
    path('credential_processing/', views.credential_processing,
         name='credential_processing'),

    path('credentialed-users/<username>/',
         views.credentialed_user_info, name='credentialed_user_info'),
    path('view-credential-applications/<application_slug>/',
         views.view_credential_application,
         name='view_credential_application'),
    path('credential-applications/<application_slug>/process/',
         views.process_credential_application,
         name='process_credential_application'),

    # Download a CSV of the people that have a credentialed DB access
    path('download_credentialed_users/',
         views.download_credentialed_users,
         name="download_credentialed_users"),

    path('training/<status>/', views.training_list, name='training_list'),
    path('training/view/<int:pk>/', views.training_detail, name='training_detail'),
    path('training/process/<int:pk>/', views.training_process, name='training_process'),
    path('users/search/<group>/', views.users_search, name='users_list_search'),
    path('users/groups/', views.user_groups, name='user_groups'),
    path('users/groups/<group>/', views.user_group, name='user_group'),
    path('users/<group>/', views.users, name='users'),
    path('user/manage/<username>/', views.user_management,
         name='user_management'),

    path('news/', views.news_console, name='news_console'),
    path('news/add/', views.news_add, name='news_add'),
    path('news/search/', views.news_search, name='news_search'),
    path('news/edit/<news_slug>/', views.news_edit, name='news_edit'),

    path('featured/', views.featured_content, name='featured_content'),
    path('featured/add', views.add_featured, name='add_featured'),

    # guidelines
    path('guidelines/review/', views.guidelines_review, name='guidelines_review'),
    path('guidelines/course/', views.guidelines_course, name='guidelines_course'),


    path('user-autocomplete/', views.UserAutocomplete.as_view(), name='user-autocomplete'),
    path('project-autocomplete/', views.ProjectAutocomplete.as_view(), name='project-autocomplete'),

    # editorial stats
    path('usage/stats/', views.usage_stats, name='usage_stats'),
    path('usage/access-requests/stats/', views.access_request_stats, name='access_request_stats'),
    path('usage/editorial/stats/', views.editorial_stats, name='editorial_stats'),
    path('usage/credentialing/stats/', views.credentialing_stats, name='credentialing_stats'),
    path('usage/training/stats/', views.training_stats, name='training_stats'),
    path('usage/submission/stats/', views.submission_stats, name='submission_stats'),
    path('usage/users/stats/', views.user_stats, name='user_stats'),
    path('usage/downloads/stats/', views.download_stats, name='download_stats'),
    path('usage/dataset-report/', views.dataset_report_stats, name='dataset_report_stats'),
    path('downloads/', views.downloads, name='downloads'),
    path('download/users/', views.download_users, name='download_users'),
    path('download/projects/', views.download_projects, name='download_projects'),
    path('download/projects_view_counts/', views.download_projects_view_counts, name='download_projects_view_counts'),
    path('download/published_authors/', views.download_published_authors, name='download_published_authors'),

    # redirects
    path('redirects/', views.view_redirects, name='redirects'),

    # front pages
    path('front-page-button/add/', views.frontpage_button_add, name='frontpage_button_add'),
    path('front-page-button/<int:button_pk>/edit/', views.frontpage_button_edit, name='frontpage_button_edit'),
    path('front-page-button/<int:button_pk>/delete/', views.frontpage_button_delete, name='frontpage_button_delete'),
    path('front-page-button/', views.frontpage_buttons, name='frontpage_buttons'),

    # static pages
    path('static-page/add/', views.static_page_add, name='static_page_add'),
    path('static-page/<int:page_pk>/edit/', views.static_page_edit, name='static_page_edit'),
    path('static-page/<int:page_pk>/delete/', views.static_page_delete, name='static_page_delete'),
    path('static-pages/', views.static_pages, name='static_pages'),
    path('static-pages/<int:page_pk>/', views.static_page_sections, name='static_page_sections'),
    path(
        'static-pages/<int:page_pk>/<int:section_pk>/delete/',
        views.static_page_sections_delete,
        name='static_page_sections_delete',
    ),
    path(
        'static-pages/<int:page_pk>/<int:section_pk>/edit/',
        views.static_page_sections_edit,
        name='static_page_sections_edit',
    ),
    path('licenses/', views.license_list, name='license_list'),
    path('licenses/<int:pk>/', views.license_detail, name='license_detail'),
    path('licenses/<int:pk>/delete/', views.license_delete, name='license_delete'),
    path('licenses/<int:pk>/new-version/', views.license_new_version, name='license_new_version'),
    path('duas/', views.dua_list, name='dua_list'),
    path('duas/<int:pk>/', views.dua_detail, name='dua_detail'),
    path('duas/<int:pk>/delete/', views.dua_delete, name='dua_delete'),
    path('duas/<int:pk>/new-version/', views.dua_new_version, name='dua_new_version'),
    path('code-of-conducts/', views.code_of_conduct_list, name='code_of_conduct_list'),
    path('code-of-conducts/<int:pk>/', views.code_of_conduct_detail, name='code_of_conduct_detail'),
    path('code-of-conducts/<int:pk>/delete/', views.code_of_conduct_delete, name='code_of_conduct_delete'),
    path(
        'code-of-conducts/<int:pk>/new-version/',
        views.code_of_conduct_new_version,
        name='code_of_conduct_new_version',
    ),
    path('code-of-conducts/<int:pk>/activate/', views.code_of_conduct_activate, name='code_of_conduct_activate'),
    # Lists of event components
    path('event/active/', views.event_active,
         name='event_active'),
    path('event/archived/', views.event_archive,
         name='event_archive'),
    path('event/manage/<event_slug>', views.event_management, name='event_management'),
    path('event_agreements/', views.event_agreement_list, name='event_agreement_list'),
    path('event_agreements/<int:pk>/', views.event_agreement_detail, name='event_agreement_detail'),
    path('event_agreements/<int:pk>/delete/', views.event_agreement_delete, name='event_agreement_delete'),
    path('event_agreements/<int:pk>/new-version/', views.event_agreement_new_version,
         name='event_agreement_new_version'),

    # Courses/On Platform Training
    path('courses/', training_views.courses, name='courses'),
    path('courses/<training_slug>/', training_views.course_details, name='course_details'),
    path('courses/<training_slug>/download/<str:version>',
         training_views.download_course, name='download_course_version'),
    path('courses/<training_slug>/archive/<str:version>',
         training_views.archive_course, name='archive_course_version'),

    # Federated Sites
    path('federated-sites/', views.federated_sites, name='federated_sites'),
    path('federated-sites/add/', views.federated_site_add, name='federated_site_add'),
    path('federated-sites/<int:site_id>/', views.federated_site_detail, name='federated_site_detail'),
    path('federated-sites/<int:site_id>/edit/', views.federated_site_edit, name='federated_site_edit'),
    path('federated-sites/<int:site_id>/sync/', views.federated_site_sync, name='federated_site_sync'),
    path('federated-sites/<int:site_id>/delete/', views.federated_site_delete, name='federated_site_delete'),
    path('federated-projects/', views.federated_projects, name='federated_projects'),
]

# Parameters for testing URLs (see physionet/test_urls.py)
TEST_DEFAULTS = {
    '_user_': 'admin',
    'button_pk': 1,
    'event_slug': 'iLII4L9jSDFh',
    'page_pk': 2,
    'pk': 1,
    'pid': 1,
    'section_pk': 1,
    'news_id': 1,
    'username': 'rgmark',
    'news_slug': 'cloud-migration',
    'version': '1.0',
    'training_slug': 'world-101-introduction-to-continents-and-countries',
    'site_id': 1,
}
TEST_CASES = {
    'published_projects_by_slug': {
        'project_slug': 'demoeicu',
    },
    'manage_published_project': {
        'project_slug': 'demoeicu',
        'version': '2.0.0',
    },

    'project_access_requests_detail': {
        # id of a PublishedProject with access_policy=CONTRIBUTOR_REVIEW
        'pk': 4,
    },

    'initiate_external_review': {
        'project_slug': 'xxxxxxxxxxxxxxxxxxxx',
        '_skip_': True,
    },
    'manage_external_review': {
        'project_slug': 'xxxxxxxxxxxxxxxxxxxx',
        '_skip_': True,
    },
    'submit_external_review': {
        'project_slug': 'xxxxxxxxxxxxxxxxxxxx',
        'invitation_id': 1,
        '_skip_': True,
    },
    'complete_external_review': {
        'project_slug': 'xxxxxxxxxxxxxxxxxxxx',
        '_skip_': True,
    },
    'skip_external_review': {
        'project_slug': 'xxxxxxxxxxxxxxxxxxxx',
        '_skip_': True,
    },
    'project_on_hold': {
        'project_slug': 'p7TCIMkltNswuOB9FZH1',
        '_skip_': True,
    },
    'submission_info_redirect': {
        'project_slug': 'p7TCIMkltNswuOB9FZH1',
    },
    'submission_info': {
        'project_slug': 'p7TCIMkltNswuOB9FZH1',
    },
    # No deposit terms versions in the demo data
    'deposit_terms_version': {
        'version_id': 1,
        '_skip_': True,
    },
    # Missing demo data (projects in appropriate submission states)
    'edit_submission': {
        'project_slug': 'xxxxxxxxxxxxxxxxxxxx',
        '_skip_': True,
    },
    'copyedit_submission': {
        'project_slug': 'xxxxxxxxxxxxxxxxxxxx',
        '_skip_': True,
    },
    'awaiting_authors': {
        'project_slug': 'xxxxxxxxxxxxxxxxxxxx',
        '_skip_': True,
    },
    'reopen_copyedit': {
        'project_slug': 'xxxxxxxxxxxxxxxxxxxx',
        '_skip_': True,
    },
    'publish_submission': {
        'project_slug': 'xxxxxxxxxxxxxxxxxxxx',
        '_skip_': True,
    },
    'publish_slug_available': {
        '_user_': 'tompollard',
        'project_slug': 'p7TCIMkltNswuOB9FZH1',
        '_query_': {'desired_slug': 'note-parser'},
    },
    'update_submission_checksums': {
        '_user_': 'tompollard',
        'project_slug': 'p7TCIMkltNswuOB9FZH1',
    },

    'credential_applications': [
        # categories defined in views.credential_applications()
        {'status': 'successful'},
        {'status': 'unsucccessful'},
        {'status': 'pending'},
    ],

    'view_credential_application': {
        # slug of a CredentialApplication with any status
        'application_slug': '5rDeC8Om9dBJTeJN91y2',
    },
    'process_credential_application': {
        # slug of a CredentialApplication with status=PENDING
        'application_slug': '5rDeC8Om9dBJTeJN91y2',
    },

    'training_list': [
        # categories defined in views.training_list()
        {'status': 'review'},
        {'status': 'valid'},
        {'status': 'expired'},
        {'status': 'rejected'},
    ],
    'training_process': {
        # id of a Training with status=REVIEW
        'pk': 2,
    },

    'user_group': {
        # name of a Group
        'group': 'Managing%20Editor',
    },
    'users': [
        # categories defined in views.users()
        {'group': 'all'},
        {'group': 'admin'},
        {'group': 'active'},
        {'group': 'inactive'},
    ],

    # Missing demo data
    'event_agreement_detail': {'_skip_': True},
    'event_agreement_delete': {'_skip_': True},
    'event_agreement_new_version': {'_skip_': True},

    # DUA Logs: pk must be a credentialed project
    'dua_logs_detail': {
        # id of a PublishedProject with access_policy=CREDENTIALED
        'pk': 1,
    },
    'download_dua_signatures': {
        'pk': 1,
    },

    # Broken views: POST required for no reason
    'users_list_search': {'group': 'all', '_skip_': True},
    'project_search': {'bucket': 'unsubmitted', '_skip_': True},
    'known_references_search': {'_skip_': True},
    'news_search': {'_skip_': True},
}
