"""Report of who was granted access to one published dataset and how they used it, to share with its authors."""
import csv
from collections import Counter
from datetime import datetime, time, timedelta

from django import forms
from django.db.models import Count
from django.http import HttpResponse
from django.utils import timezone

from console.reporting import month_labels, trend_report
from console.usage import _account_age, _demographics, _institution_count, _viewer_demographic, project_logs
from console.user_metrics import SECTOR_BY_CATEGORY, SECTORS
from project.cloud.access_logs import month_counts
from project.models import DataAccessRequest, DUASignature, PublishedProject
from user.models import COUNTRIES, CredentialApplication, User

DATASET_REPORT_DESCRIPTION = (
    'Report for one dataset, with all its versions or a single version. Access is granted by signing the data '
    'use agreement (credentialed and restricted datasets) or by an approved request (contributor-reviewed '
    'datasets); open datasets have no access grants. Demographics use the latest approved credential application '
    'of each person granted access. Site visits are registered users who opened the dataset page with access to '
    'its files; downloads with tools such as wget are not recorded. AWS downloads come from the S3 access logs '
    'imported so far, and only downloads made with an AWS account linked to PhysioNet are attributed to a user. '
    'Research purposes and which files are downloaded are not recorded per dataset.'
)

# Counts below this are hidden in the CSV meant to be shared outside the team.
SMALL_COUNT = 5


def _limit_to_today(form):
    """Stop the date pickers from offering future dates, as on the other metrics pages."""
    for name in ('start_date', 'end_date'):
        form.fields[name].widget.attrs['max'] = timezone.localdate().isoformat()


class DatasetReportForm(forms.Form):
    """A dataset, as all its versions (``slug``) or one version (``slug/version``), and the report dates."""
    dataset = forms.ChoiceField(widget=forms.Select(attrs={'class': 'form-control'}))
    start_date = forms.DateField(required=False,
                                 widget=forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}))
    end_date = forms.DateField(required=False,
                               widget=forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        _limit_to_today(self)
        choices, seen = [('', 'Select a dataset')], set()
        for slug, version in PublishedProject.objects.order_by('slug', '-publish_datetime').values_list(
                'slug', 'version'):
            if slug not in seen:
                seen.add(slug)
                choices.append((slug, f'{slug} (all versions)'))
            choices.append((f'{slug}/{version}', f'{slug} {version}'))
        self.fields['dataset'].choices = choices

    def clean(self):
        data = super().clean()
        if not data.get('dataset'):
            return data
        slug, _, version = data['dataset'].partition('/')
        projects = PublishedProject.objects.filter(slug=slug, **({'version': version} if version else {}))
        data['projects'] = list(projects.order_by('publish_datetime'))
        today = timezone.localdate()
        # By default the report runs from the first release of the selected versions to today.
        data['start_date'] = data.get('start_date') or timezone.localdate(data['projects'][0].publish_datetime)
        data['end_date'] = data.get('end_date') or today
        if data['start_date'] > data['end_date']:
            raise forms.ValidationError('Start date must be on or before end date.')
        if data['end_date'] > today:
            self.add_error('end_date', 'End date cannot be in the future.')
        return data


def _grants(projects, start, end):
    """(user id, date) of each access grant: data use agreement signatures and approved requests."""
    signatures = DUASignature.objects.filter(project__in=projects, sign_datetime__gte=start,
                                             sign_datetime__lt=end).values_list('user_id', 'sign_datetime')
    # Revoked requests were approved first and keep their decision date.
    approvals = DataAccessRequest.objects.filter(
        project__in=projects, decision_datetime__gte=start, decision_datetime__lt=end,
        status__in=(DataAccessRequest.ACCEPT_REQUEST_VALUE, DataAccessRequest.REVOKED_VALUE),
    ).values_list('requester_id', 'decision_datetime')
    return [*signatures, *approvals]


def _aws_downloads(projects, start_date, end_date):
    """S3 downloads per project version, summed over the months that overlap the dates."""
    ids = {project.pk for project in projects}
    totals = {pk: Counter() for pk in ids}
    month = start_date.replace(day=1)
    while month <= end_date:
        for (pk, _bucket), counts in month_counts(month).items():
            if pk in ids:
                totals[pk].update({'downloads': counts['downloads'], 'user_downloads': counts['user_downloads']})
        month = (month + timedelta(days=32)).replace(day=1)
    return totals


def _sectors(category_section):
    """Group the researcher category rows into sectors, keeping the rows without information apart."""
    labels = dict(CredentialApplication.RESEARCHER_CATEGORIES)
    sector_of = {str(labels[code]): sector for code, sector in SECTOR_BY_CATEGORY.items()}
    counts = Counter()
    for row in category_section['rows']:
        if row['information_available']:
            counts[sector_of[row['label']]] += row['count']
    total, known = category_section['coverage_total'], category_section['coverage_count']
    rows = [{'label': sector, 'count': counts[sector], 'percentage': round(100 * counts[sector] / total, 2),
             'information_available': True, 'available_percentage': round(100 * counts[sector] / known, 2)}
            for sector in SECTORS if counts[sector]]
    rows += [row for row in category_section['rows'] if not row['information_available']]
    return {**category_section, 'key': 'sector', 'title': 'Users granted access by sector',
            'description': ('Researcher categories grouped by sector: Academia includes students, graduate '
                            'students, postdocs and academic researchers, and Clinical includes hospital '
                            'researchers. ' + category_section['description']),
            'rows': rows}


def dataset_report(projects, start_date, end_date):
    start = timezone.make_aware(datetime.combine(start_date, time.min))
    end = timezone.make_aware(datetime.combine(end_date + timedelta(days=1), time.min))
    grants = _grants(projects, start, end)
    granted = _demographics(User.objects.filter(pk__in={user_id for user_id, _ in grants}))
    logs = project_logs(PublishedProject.objects.filter(pk__in=[project.pk for project in projects]),
                        start_date, end_date)
    downloads = _aws_downloads(projects, start_date, end_date)

    overview = [
        ('Unique users granted access', granted.count()),
        ('Users granted access who opened the dataset page (site)',
         logs.filter(user_id__in=granted.values('pk')).values('user_id').distinct().count()),
        ('Registered users who opened the dataset page (site)', logs.values('user_id').distinct().count()),
        ('Distinct declared institution names among users granted access', _institution_count(granted)),
        ('AWS downloads', sum(counts['downloads'] for counts in downloads.values())),
        ('AWS downloads by users with a linked AWS account', sum(counts['user_downloads']
                                                                 for counts in downloads.values())),
    ]
    category = _viewer_demographic(granted, 'credential_category', dict(CredentialApplication.RESEARCHER_CATEGORIES),
                                   'Users granted access by researcher category', population='approved users')
    visits = dict(logs.order_by().values('object_id').annotate(users=Count('user_id', distinct=True))
                  .values_list('object_id', 'users'))
    sections = [
        {'key': 'overview', 'title': 'Overview', 'description': '',
         'rows': [{'label': label, 'count': count, 'percentage': None} for label, count in overview]},
        _viewer_demographic(granted, 'credential_country', dict(COUNTRIES), 'Users granted access by country',
                            population='approved users'),
        _sectors(category),
        category,
        {'key': 'account_age', 'title': 'New and existing PhysioNet users',
         'description': ('Users granted access during the selected dates. New means the account was created '
                         'during those dates.'),
         'label_header': 'Account creation period', 'rows': _account_age(granted, start_date, end_date)},
        {'key': 'version_visits', 'title': 'Site visits by version',
         'description': ('Registered users who opened each version page with access to its files during the '
                         'selected dates. Downloads with tools such as wget are not recorded.'),
         'label_header': 'Version', 'count_header': 'Registered users', 'show_percentage': False,
         'rows': [{'label': project.version, 'count': visits.get(project.pk, 0), 'percentage': None}
                  for project in projects]},
        {'key': 'version_downloads', 'title': 'AWS downloads by version',
         'description': 'AWS downloads of each version from the S3 access logs imported so far.',
         'label_header': 'Version', 'count_header': 'AWS downloads', 'show_percentage': False,
         'rows': [{'label': project.version, 'count': downloads[project.pk]['downloads'], 'percentage': None}
                  for project in projects]},
    ]
    return {'sections': sections, 'trend': _grant_trend(grants, start_date, end_date)}


def _grant_trend(grants, start_date, end_date):
    counts = {month: [0, set()] for month in month_labels(start_date, end_date)}
    for user_id, when in grants:
        month = timezone.localtime(when).strftime('%Y-%m')
        if month in counts:
            counts[month][0] += 1
            counts[month][1].add(user_id)
    rows = [[month, grants_count, len(users)] for month, (grants_count, users) in counts.items()]
    report = trend_report(
        'dataset-grants-monthly', 'Access grants by month',
        'Data use agreement signatures and approved requests by month, from the selected start date. A person '
        'who signs for several versions is counted once per signature, and once per month among unique users.',
        ['Period (YYYY-MM)', 'Access grants', 'Unique users granted access'], rows,
        [('Access grants', 1), ('Unique users granted access', 2)], start_date, end_date, integer=True,
    )
    report['chart'].update({'period_unit': 'month', 'partial_through': end_date.isoformat(),
                            'interactive_legend': True, 'legend_title': 'Visible series'})
    for series, color in zip(report['chart']['series'], ('#2563eb', '#15803d')):
        series['color'] = color
    return report


# Parts of the report about people granted access, which are always empty for open datasets.
GRANT_SECTIONS = ('country', 'sector', 'category', 'account_age')
GRANT_OVERVIEW = ('Unique users granted access', 'Users granted access who opened the dataset page (site)',
                  'Distinct declared institution names among users granted access')


def without_access_grants(report):
    """The report of an open dataset: only site visits and AWS downloads."""
    sections = []
    for section in report['sections']:
        if section['key'] == 'overview':
            section = {**section, 'rows': [row for row in section['rows'] if row['label'] not in GRANT_OVERVIEW]}
        if section['key'] not in GRANT_SECTIONS:
            sections.append(section)
    return {'sections': sections, 'trend': None}


def dataset_report_csv(sections, start_date, end_date, filename, shared=False):
    """Every row of the report; the shared version hides counts below SMALL_COUNT."""
    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    writer = csv.writer(response)
    writer.writerow(['Start date', 'End date', 'Section', 'Metric', 'Count', 'Percentage'])
    for section in sections:
        for row in section['rows']:
            count, percentage = row['count'], row.get('percentage')
            if shared and 0 < count < SMALL_COUNT:
                count, percentage = f'<{SMALL_COUNT}', None
            writer.writerow([start_date, end_date, section['title'], row['label'], count, percentage])
    return response


class ReportPeriodForm(forms.Form):
    """Optional report dates; by default the report runs from the first release of the projects to today."""
    start_date = forms.DateField(required=False,
                                 widget=forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}))
    end_date = forms.DateField(required=False,
                               widget=forms.DateInput(attrs={'type': 'date', 'class': 'form-control'}))

    def __init__(self, *args, projects, **kwargs):
        super().__init__(*args, **kwargs)
        _limit_to_today(self)
        self.projects = projects

    def clean(self):
        data = super().clean()
        today = timezone.localdate()
        data['start_date'] = data.get('start_date') or timezone.localdate(self.projects[0].publish_datetime)
        data['end_date'] = data.get('end_date') or today
        if data['start_date'] > data['end_date']:
            raise forms.ValidationError('Start date must be on or before end date.')
        if data['end_date'] > today:
            self.add_error('end_date', 'End date cannot be in the future.')
        return data


# Breakdowns of people that could identify someone when a group is small.
CONTRIBUTOR_BREAKDOWNS = ('country', 'sector', 'category', 'account_age')


def _bar_chart(name, rows):
    return {'type': 'horizontal-bar', 'integer': True, 'legend': False,
            'row_height': 40, 'label_wrap': 44, 'label_font_size': 12, 'label_line_height': 14,
            'labels': [label for label, _ in rows],
            'series': [{'name': name, 'values': [count for _, count in rows], 'color': '#2563eb'}]}


def contributor_report(report):
    """
    The report as shown to a project's authors: totals and trends as they are, and the breakdowns of people
    with counts from 1 to SMALL_COUNT - 1 hidden, and left out of their charts.
    """
    by_key = {section['key']: section for section in report['sections']}
    breakdowns = []
    # Open datasets have no access grants, so their report has no breakdowns of people.
    for key in (key for key in CONTRIBUTOR_BREAKDOWNS if key in by_key):
        section = by_key[key]
        rows = [(row['label'], row['count']) for row in section['rows'] if row['count']]
        breakdowns.append({
            'id': f'project-usage-{key}', 'title': section['title'], 'description': section['description'],
            'rows': [(label, count if count >= SMALL_COUNT else f'<{SMALL_COUNT}') for label, count in rows],
            'chart': _bar_chart('Users granted access',
                                [(label, count) for label, count in rows if count >= SMALL_COUNT]),
        })
    versions = [(visit['label'], visit['count'], download['count'])
                for visit, download in zip(by_key['version_visits']['rows'], by_key['version_downloads']['rows'])]
    totals = by_key['overview']['rows']
    return {'totals': totals, 'trend': report['trend'], 'breakdowns': breakdowns, 'versions': versions,
            'has_activity': any(row['count'] for row in totals)}
