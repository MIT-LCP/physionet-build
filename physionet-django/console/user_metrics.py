"""New user accounts by join date, and current snapshots of last login and credentialed users."""
from collections import Counter
from datetime import timedelta

from django.core.cache import cache
from django.db.models import Count, Max, Min, Q
from django.db.models.functions import TruncMonth
from django.utils import timezone

from console.reporting import month_labels, trend_report
from console.usage import _demographics
from user.models import COUNTRIES, CredentialApplication, User

USER_DESCRIPTION = (
    'Accounts are grouped by join date in the site time zone. Activated means the account is active now, so '
    'accounts deactivated later are not counted as activated and recent months can still change as people '
    'confirm their email. Single sign-on accounts were created through an institutional login. Deleted accounts '
    'are not counted in any month. Registered accounts are a running total of every account that joined on or '
    'before the last day of the month, or the selected end date for a partial month, and still exists today.'
)

USERS_PAGE_DESCRIPTION = (
    'Selected period: accounts by join date between the chosen dates. Current snapshot: active accounts by last '
    'login as of now. ' + USER_DESCRIPTION
)

USER_DATES_CACHE_KEY = 'console:users:record-dates:v1'

# Researcher categories grouped by sector for the credentialed users profile. Edit here to regroup.
SECTORS = ('Academia', 'Clinical', 'Industry', 'Government', 'Independent')
SECTOR_BY_CATEGORY = {0: 'Academia', 7: 'Academia', 1: 'Academia', 2: 'Academia', 3: 'Clinical',
                      4: 'Industry', 5: 'Government', 6: 'Independent'}

# Most accounts last logged in over a year ago, so that group is split at five years.
LOGIN_BANDS = (('Within 30 days', 0, 30), ('30 days to 1 year', 30, 365), ('1–5 years', 365, 1826),
               ('5 years or more', 1826, None))


def user_record_dates():
    bounds = cache.get(USER_DATES_CACHE_KEY)
    if bounds is None:
        bounds = User.objects.aggregate(first=Min('join_date'), last=Max('join_date'))
        # Don't cache an empty site, so the first account shows up straight away
        if bounds['first'] is not None:
            cache.set(USER_DATES_CACHE_KEY, bounds, 300)
    return bounds


def user_trend(start_date, end_date):
    counts = {month: [0, 0, 0] for month in month_labels(start_date, end_date)}
    joined = (User.objects.filter(join_date__gte=start_date, join_date__lte=end_date).order_by()
              .annotate(month=TruncMonth('join_date')).values('month')
              .annotate(new=Count('pk'), active=Count('pk', filter=Q(is_active=True)),
                        sso=Count('pk', filter=Q(sso_id__isnull=False))))
    for row in joined:
        counts[row['month'].strftime('%Y-%m')] = [row['new'], row['active'], row['sso']]
    total = User.objects.filter(join_date__lt=start_date).count()
    rows = []
    for month, values in counts.items():
        total += values[0]
        rows.append([month, *values, total])
    report = trend_report(
        'users-monthly', 'New user accounts by month',
        'New accounts by join month, with those active now and those created through single sign-on. '
        + USER_DESCRIPTION,
        ['Period (YYYY-MM)', 'New accounts', 'Activated accounts', 'Single sign-on accounts',
         'Registered accounts (running total)'], rows,
        [('New accounts', 1), ('Activated accounts', 2), ('Single sign-on accounts', 3)],
        start_date, end_date, integer=True,
    )
    report['chart'].update({'period_unit': 'month', 'partial_through': end_date.isoformat(),
                            'interactive_legend': True, 'plot_height': 320,
                            'legend_title': 'Visible account series'})
    for series, color, marker in zip(report['chart']['series'],
                                     ('#2563eb', '#15803d', '#7c3aed'), ('circle', 'triangle', 'square')):
        series.update({'color': color, 'marker': marker})
    # Single sign-on accounts stay in the table and CSV, but only enter the chart when there are any.
    if not any(row[3] for row in rows):
        report['chart']['series'] = report['chart']['series'][:2]

    total_report = trend_report(
        'users-total-monthly', 'Registered accounts by month',
        'Running total of accounts that joined on or before the last day of each month, or the selected end date '
        'for a partial month, and still exist today. ' + USER_DESCRIPTION,
        ['Period (YYYY-MM)', 'Registered accounts (running total)'], [[row[0], row[4]] for row in rows],
        [('Registered accounts (running total)', 1)], start_date, end_date, integer=True,
    )
    total_report['chart'].update({'period_unit': 'month', 'partial_through': end_date.isoformat(), 'legend': False})
    total_report['chart']['series'][0]['color'] = '#475569'
    return report, total_report


def last_login_summary(now=None):
    """Current snapshot of active accounts by time since their last login."""
    now = now or timezone.now()
    bands = {}
    for index, (label, low, high) in enumerate(LOGIN_BANDS):
        band = Q(last_login__isnull=False)
        if low:
            band &= Q(last_login__lte=now - timedelta(days=low))
        if high is not None:
            band &= Q(last_login__gt=now - timedelta(days=high))
        bands[f'band_{index}'] = Count('pk', filter=band)
    counts = User.objects.filter(is_active=True).aggregate(
        **bands, never=Count('pk', filter=Q(last_login__isnull=True)))
    rows = [[label, counts[f'band_{index}']] for index, (label, _, _) in enumerate(LOGIN_BANDS)]
    rows.append(['Never logged in', counts['never']])
    total = sum(count for _, count in rows)
    shares = [round(100 * count / total, 1) if total else None for _, count in rows]
    return {
        'id': 'users-last-login', 'title': 'When did accounts last log in?', 'snapshot': now, 'total': total,
        'chart': {'type': 'horizontal-bar', 'integer': True, 'legend': False, 'row_height': 40,
                  'labels': [label if share is None else f'{label} ({share}%)'
                             for (label, _), share in zip(rows, shares)],
                  'series': [{'name': 'Active accounts', 'values': [count for _, count in rows], 'color': '#2563eb'}]},
        'headers': ['Last login', 'Accounts', 'Share (%)'],
        'rows': [[label, count, share] for (label, count), share in zip(rows, shares)],
        'description': ('Current snapshot of active accounts, independent of the selected dates. PhysioNet keeps '
                        'only the latest login of each account, so this cannot show how many people logged in '
                        'during past months. Logins in the future, from clock differences, count as within 30 days. '
                        'Downloads with wget or other tools that send a username and password do not update the '
                        'last login, so an account can download data without appearing as recently logged in.'),
    }


def _profile_rows(users, field, labels):
    """Count credentialed users by a field of their latest approved application, apart from unknown values."""
    counts, missing = {}, 0
    for group in users.order_by().values(field).annotate(count=Count('pk')):
        if group[field] in labels:
            counts[str(labels[group[field]])] = group['count']
        else:
            missing += group['count']
    rows = sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))
    known = sum(counts.values())
    return [[label, count, round(100 * count / known, 1)] for label, count in rows], known, missing


def _profile_chart(rows):
    return {'type': 'horizontal-bar', 'integer': True, 'legend': False,
            'row_height': 40, 'label_wrap': 44, 'label_font_size': 12, 'label_line_height': 14,
            'labels': [f'{label} ({share}%)' for label, _, share in rows],
            'series': [{'name': 'Credentialed users', 'values': [count for _, count, _ in rows], 'color': '#2563eb'}]}


def _share(count, base):
    return round(100 * count / base, 1) if base else None


def credentialed_profile():
    """Current snapshot of credentialed active accounts, using their latest approved application."""
    total = User.objects.filter(is_active=True).count()
    users = _demographics(User.objects.filter(is_active=True, is_credentialed=True))
    credentialed = users.count()
    labels = dict(CredentialApplication.RESEARCHER_CATEGORIES)
    countries, courses_labels = dict(COUNTRIES), dict(CredentialApplication.COURSE_CATEGORIES)
    categories, category_known, category_missing = _profile_rows(users, 'credential_category', labels)
    country_rows, country_known, country_missing = _profile_rows(users, 'credential_country', countries)
    courses, _, course_missing = _profile_rows(users, 'credential_course', courses_labels)
    outside_us = country_known - sum(row[1] for row in country_rows if row[0] == str(countries['US']))
    sector_of = {str(labels[code]): sector for code, sector in SECTOR_BY_CATEGORY.items()}
    sector_counts = Counter()
    for label, count, _ in categories:
        sector_counts[sector_of[label]] += count
    sectors = [[sector, sector_counts[sector], _share(sector_counts[sector], category_known)]
               for sector in SECTORS if sector_counts[sector]]
    return {
        'id': 'users-credentialed', 'title': 'What do our credentialed users look like?',
        'tiles': [
            {'label': 'Credentialed users', 'count': credentialed,
             'note': f'{_share(credentialed, total)}% of active accounts' if total else None},
            {'label': 'Outside the United States', 'count': outside_us,
             'note': f'{_share(outside_us, country_known)}% of those with a country' if country_known else None},
            {'label': 'Academia', 'count': sector_counts['Academia'],
             'note': f"{_share(sector_counts['Academia'], category_known)}% of those with a category"
             if category_known else None},
        ],
        'sector': {'id': 'users-credentialed-sector', 'title': 'Sector', 'rows': sectors,
                   'known': category_known, 'missing': category_missing, 'chart': _profile_chart(sectors)},
        'headers': ['Section', 'Value', 'Credentialed users', 'Share of those with this information (%)'],
        'rows': ([['Sector', *row] for row in sectors]
                 + [['Researcher category', *row] for row in categories]
                 + [['Researcher category', 'Missing or unrecognized', category_missing, None]]
                 + [['Country', *row] for row in country_rows]
                 + [['Country', 'Missing or unrecognized', country_missing, None]]
                 + [['Course use', *row] for row in courses]
                 + [['Course use', 'Missing or unrecognized', course_missing, None]]),
        'description': ('Current snapshot of active accounts with approved credentialing, independent of the '
                        'selected dates. Researcher category, institutional country and course use are '
                        'self-reported in the latest approved credential application, so credentialed users '
                        'without one on record have no values. Shares use only users with a recognized value. '
                        'Sectors group researcher categories: Academia includes students, graduate students, '
                        'postdocs and academic researchers, and Clinical includes hospital researchers. '
                        'Countries are institutional countries, not nationalities. The CSV also lists each '
                        'researcher category and country.'),
    }
