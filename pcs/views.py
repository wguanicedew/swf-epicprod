"""
PCS web UI views and DataTable AJAX endpoints.

Views are generic across tag types (p/e/s/r) where possible, parameterized by tag_type.
Tag list views use server-side DataTables via monitor_app._datatable_base.html.
Read operations are public; create/edit/lock require login.
"""
import json
import copy
import logging
import re
import time
import hashlib
from functools import wraps
from zoneinfo import ZoneInfo

_ET = ZoneInfo('America/New_York')
from urllib.request import urlopen
from urllib.parse import quote as urlquote, urlencode
from django.utils.html import escape
from django.shortcuts import render, get_object_or_404, redirect
from django.template.loader import render_to_string
from django.contrib.auth.decorators import login_required
from django.urls import reverse
from django.http import HttpResponse, JsonResponse, Http404
from django.contrib import messages
from django.core.cache import cache
from django.db.models import Count, Max, Q, Sum
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from monitor_app.models import UserPreference
from ai.assessments import ai_content_summary
from monitor_app.epicprod_logging import log_epicprod_action

# ---------------------------------------------------------------------------
# Auth / method-guard decorators that flash instead of silently redirecting.
# Project-wide NO-SILENT-FAILURES rule: an action-button click that hits a
# guard must tell the user what happened, never just refresh the page.
# ---------------------------------------------------------------------------

def _login_required_flash(view):
    """Like @login_required but flashes an explicit error before the redirect."""
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            messages.error(request, 'Sign in required for this action.')
            return redirect(f"{reverse('login')}?next={request.get_full_path()}")
        return view(request, *args, **kwargs)
    return wrapped


def _post_only_redirect(request, fallback_url, action_label='This action'):
    """Helper used by POST-only views: flash a warning, redirect to fallback.

    Use at the top of any POST-only handler instead of a bare
    ``if request.method != 'POST': return redirect(...)`` block.
    """
    messages.warning(request, f'{action_label} only responds to POST submissions.')
    return redirect(fallback_url)

from monitor_app.utils import DataTablesProcessor, get_filter_params, format_datetime

from .models import (
    PhysicsCategory, PhysicsTag, EvgenTag, SimuTag, RecoTag, BackgroundTag,
    Dataset, PhysicsConfig, ProdConfig, ProdTask,
    Campaign, Questionnaire, ProdRequest, EvgenMark,
    PRODTASK_STATUS_CHOICES, annotate_pwg_priority,
)
from .serializers import _redact_contact
from . import services
from .physics_match import NUM, background_setting_words

PROD_CONFIG_SCOUT_MODE_PREF = 'prod_config_scout_mode'


def _prod_config_scout_mode_pref(username):
    return bool(UserPreference.get_prefs(username).get(PROD_CONFIG_SCOUT_MODE_PREF, False))


CATALOG_TASK_LIST_CACHE_VERSION = 5  # 5: the Queue column (ready buffer)
CATALOG_BUILD_TIMING_ENABLED = False

from .working_groups import PWG_OPTIONS, pwg_short  # noqa: E402  (pcs/working_groups.py)

# The official ePIC detector subsystem collaborations
# (https://www.epic-eic.org/detector/dsc.html), grouped for the request
# composer pulldown.
DSC_OPTION_GROUPS = (
    ('Particle Identification', (
        'dRICH',
        'hpDIRC',
        'Backwards RICH (pfRICH)',
    )),
    ('Tracking & Timing', (
        'Si Trackers (SVT)',
        'Gaseous Trackers (MPGD)',
        'AC-LGAD TOF',
    )),
    ('Calorimetry', (
        'Backwards ECAL (BECAL)',
        'Backwards HCAL (BHCAL)',
        'Barrel ECAL',
        'Barrel HCAL',
        'Forward ECAL',
        'Forward HCAL',
    )),
    ('Auxiliary & Beamline', (
        'Far-Forward (FF)',
        'Luminosity (Lumi)',
        'Far Backward High Rate Tracker (FB-HRT)',
    )),
)
DSC_OPTIONS = tuple(o for _, opts in DSC_OPTION_GROUPS for o in opts)

# Seed list of known requestor labels (PWGs + DSCs). Catalog pulldown
# surfaces these plus any distinct values already in the DB.
REQUESTOR_SEED_OPTIONS = PWG_OPTIONS + DSC_OPTIONS


def _timing_ms(seconds):
    return round(seconds * 1000.0, 1)


def _timing_record(timings, label, start, *, detail=''):
    if timings is not None:
        ms = _timing_ms(time.perf_counter() - start)
        timings.append({
            'label': label,
            'ms': ms,
            'ms_display': f'{ms} ms',
            'detail': detail,
        })


def _timing_note(timings, label, *, detail=''):
    if timings is not None:
        timings.append({'label': label, 'ms': None, 'ms_display': '', 'detail': detail})


def _timed(timings, label, fn, *, detail_fn=None):
    if timings is None:
        return fn()
    start = time.perf_counter()
    result = fn()
    detail = detail_fn(result) if detail_fn else ''
    _timing_record(timings, label, start, detail=detail)
    return result


def _requestor_options():
    """Distinct existing requestors ∪ seed options, sorted."""
    cache_key = 'pcs:catalog:requestor-options:v1'
    cached = cache.get(cache_key)
    if cached is not None:
        return cached
    seen = set(REQUESTOR_SEED_OPTIONS)
    seen.update(
        ProdRequest.objects.exclude(requestor='')
        .values_list('requestor', flat=True).distinct()
    )
    seen.update(
        ProdTask.objects.exclude(requestor='')
        .values_list('requestor', flat=True).distinct()
    )
    options = sorted(seen)
    cache.set(cache_key, options, 300)
    return options


def _generator_display_case():
    """Map lowercased generator identities to the proper-case spelling
    recorded on evgen tags ('beagle' -> 'BeAGLE'). Physics-configuration
    keys lowercase the generator for stable comparison
    (pcs/physics_config.py); displays map back through this."""
    return {
        str(g).lower(): str(g)
        for g in EvgenTag.objects.values_list('parameters__generator',
                                              flat=True)
        if g
    }


def _parse_catalog_filters(request):
    """Parse catalog filter query params into a dict of clean values."""
    return {
        'q': (request.GET.get('q') or '').strip(),
        'status': (request.GET.get('status') or '').strip(),
        'requestor': (request.GET.get('requestor') or '').strip(),
        'submission_path': (request.GET.get('submission_path') or '').strip(),
        'pre_tdr_use': request.GET.get('pre_tdr_use') == '1',
        'early_science_use': request.GET.get('early_science_use') == '1',
        'other_use': request.GET.get('other_use') == '1',
        'queue': (request.GET.get('queue') or '').strip(),
        'site': (request.GET.get('site') or '').strip(),
    }


def _apply_catalog_filters(qs, filters):
    """Apply a parsed-filters dict to a ProdTask queryset."""
    if filters['q']:
        qs = qs.filter(Q(name__icontains=filters['q'])
                       | Q(description__icontains=filters['q']))
    if filters['status']:
        qs = qs.filter(status=filters['status'])
    if filters['requestor']:
        qs = qs.filter(requestor=filters['requestor'])
    if filters['submission_path']:
        # submission_path lives in ProdConfig.data JSON; default 'condor'
        if filters['submission_path'] == 'condor':
            # Match rows where data is null/missing the key (default) OR key='condor'
            qs = qs.filter(
                Q(prod_config__data__submission_path='condor')
                | Q(prod_config__data__submission_path__isnull=True)
                | Q(prod_config__data__isnull=True)
            )
        else:
            qs = qs.filter(prod_config__data__submission_path=filters['submission_path'])
    if filters['pre_tdr_use']:
        qs = qs.filter(pre_tdr_use=True)
    if filters['early_science_use']:
        qs = qs.filter(early_science_use=True)
    if filters['other_use']:
        qs = qs.filter(other_use=True)
    return qs


def _catalog_view_url(request, active_lifecycle, view_mode):
    q = request.GET.copy()
    q['lifecycle'] = active_lifecycle
    if view_mode == 'progress':
        q['view'] = 'progress'
    else:
        q.pop('view', None)
    q.pop('refresh', None)
    encoded = q.urlencode()
    return '?' + encoded if encoded else '?'


def _annotate_task_progress(tasks, snapshot):
    rows = (snapshot or {}).get('rows') or {}
    empty = {'outputs': [], 'configured_jobs': None, 'has_processing': False}
    empty_processing = {
        'jeditaskid': '', 'status': '', 'total_jobs': '', 'nfailed': '',
        'nactive': '', 'nfinished': '', 'nfinalfailed': '',
        'processing_percent': None, 'final_failure_rate': None,
    }
    empty_output = {
        'completion_percent': None, 'expected_jobs': '', 'link': '',
        'processing': empty_processing,
    }
    for task in tasks:
        task.progress = rows.get(str(task.pk), empty)
        outputs = task.progress.get('outputs') or []
        if outputs:
            first = dict(empty_output)
            first.update(outputs[0])
            processing = dict(empty_processing)
            processing.update(first.get('processing') or {})
            first['processing'] = processing
            task.progress_first = first
        else:
            task.progress_first = empty_output
        linked = []
        completion_values = []
        job_values = []
        for output in outputs:
            if output.get('completion_percent') is not None:
                completion_values.append(output.get('completion_percent'))
            processing = output.get('processing') or {}
            total_jobs = processing.get('total_jobs') or output.get('expected_jobs')
            if total_jobs not in (None, ''):
                try:
                    job_values.append(int(total_jobs))
                except (TypeError, ValueError):
                    pass
            if processing.get('jeditaskid'):
                linked.append(output)
        failure_values = []
        for output in linked:
            try:
                failure_values.append(int((output.get('processing') or {}).get('nfailed') or 0))
            except (TypeError, ValueError):
                failure_values.append(0)
        task.progress_sort = {
            'completion': max(completion_values) if completion_values else -1,
            'jobs': max(job_values) if job_values else '',
            'processing': (
                '1:' + str((linked[0].get('processing') or {}).get('status') or '')
                if linked else '0:'
            ),
            'failures': (
                f'1:{max(failure_values):09d}' if failure_values else '0:'
            ),
            'link': '1:' + str(linked[0].get('link') or '') if linked else '0:',
        }
    return tasks


def _catalog_cache_dt(value):
    return value.isoformat() if value else ''


def _catalog_task_list_cache_signature(campaign, catalog_view, progress_snapshot):
    from ai.models import Proposal

    task_meta = ProdTask.objects.filter(campaign=campaign).aggregate(
        count=Count('id'), updated=Max('updated_at'))
    # AI proposal activity changes the rendered rows (pending badges and
    # filters, executed marks) without touching any ProdTask, so it is
    # part of the signature: creation adds rows, decide stamps
    # decided_at, undo stamps undone_at.
    proposal_meta = Proposal.objects.aggregate(
        count=Count('id'), created=Max('created_at'),
        decided=Max('decided_at'), undone=Max('undone_at'))
    return {
        'version': CATALOG_TASK_LIST_CACHE_VERSION,
        'view': catalog_view,
        'campaign_id': campaign.pk,
        'campaign_name': campaign.name,
        'task_count': task_meta['count'] or 0,
        'task_updated_at': _catalog_cache_dt(task_meta['updated']),
        # A PWG priority change re-renders the table (the PWG column).
        'pwg_priority_set_at': _catalog_cache_dt(
            EvgenMark.objects.aggregate(m=Max('priority_set_at'))['m']),
        'proposal_count': proposal_meta['count'] or 0,
        'proposal_created_at': _catalog_cache_dt(proposal_meta['created']),
        'proposal_decided_at': _catalog_cache_dt(proposal_meta['decided']),
        'proposal_undone_at': _catalog_cache_dt(proposal_meta['undone']),
        'progress_generated_at': (
            (progress_snapshot or {}).get('generated_at') or ''
            if catalog_view == 'progress' else ''
        ),
    }


def _executed_proposal_names():
    """Composed names carrying an executed AI proposal — the catalog's
    'AI: executed' filter reads this (pending proposals ride the render
    projection instead)."""
    from ai.models import Proposal
    return set(Proposal.objects.filter(status='executed')
               .values_list('subject_key', flat=True))


def _version_tuple(name):
    """Campaign version as a comparable tuple ('26.4.1' < '26.7'), or
    None when the name is not a dotted-integer version."""
    try:
        return tuple(int(p) for p in str(name or '').split('.'))
    except ValueError:
        return None


def _promotion_forward(candidate_name, current_name):
    """Rotation must move forward: a producing campaign earns its
    promote/populate affordances only when strictly newer than current
    (or when no current campaign exists). An older campaign still
    producing beside current — the 26.06 long tail — gets neither."""
    candidate = _version_tuple(candidate_name)
    if not candidate:
        return False
    if not current_name:
        return True
    current = _version_tuple(current_name)
    return bool(current and candidate > current)


def _next_campaign_hint():
    """The likely next campaign, derived from pending campaign-propagation
    proposal batches named '<next-campaign>-dispositions-<date>' (PCS.md).
    Returns {'name', 'pending', 'batches'} for the newest such version, or
    None when no batch names one."""
    import re

    from ai.models import Proposal
    hints = {}
    pending = (Proposal.objects
               .filter(action='propagation', status='proposed')
               .exclude(batch_id='')
               .values_list('batch_id')
               .annotate(Count('id')).order_by())
    for batch_id, count in pending:
        m = re.match(r'^(\d+(?:\.\d+)*)-dispositions-', batch_id)
        if not m or _version_tuple(m.group(1)) is None:
            continue
        hint = hints.setdefault(m.group(1), {'pending': 0, 'batches': []})
        hint['pending'] += count
        hint['batches'].append(batch_id)
    if not hints:
        return None
    # A hint is only "next" while its family is beyond the current
    # campaign: once that campaign exists and is current, a leftover
    # pending-proposal batch must not resurrect it on the Future tab.
    from .name_tokens import campaign_family
    current = Campaign.objects.filter(lifecycle='current').first()
    if current:
        current_key = _version_tuple(campaign_family(current.name))
        if current_key:
            hints = {
                name: hint for name, hint in hints.items()
                if (_version_tuple(campaign_family(name)) or (0,)) > current_key
            }
    if not hints:
        return None
    name = max(hints, key=_version_tuple)
    return {'name': name, **hints[name]}


def _campaign_last_activity(campaign):
    """The most recent Rucio arrival known for a campaign, as an ISO
    string ready for the ``fmt_dt`` filter (Eastern display everywhere):
    the arrivals sweep's record when present, else the last cumulative
    increase in the campaign's Rucio timeline (kept for current/last
    campaigns), else ''."""
    arrivals = (campaign.data or {}).get('arrivals') or {}
    value = arrivals.get('last_arrival_at') or ''
    if value:
        return value
    from .services import load_rucio_timeline
    timeline = load_rucio_timeline(campaign.name) or {}
    dates = timeline.get('dates') or []
    best = ''
    for key in ('reco', 'simu'):
        cum = (timeline.get(key) or {}).get('cum_files') or []
        for i in range(1, min(len(cum), len(dates))):
            if cum[i] > cum[i - 1] and dates[i] > best:
                best = dates[i]
    # Timeline bins are naive UTC; stamp the zone so display converts.
    return (best + '+00:00') if best else ''


def _promote_cascade_note(campaigns_by_lifecycle, target_name):
    """Human line stating what the promote rotation will do."""
    steps = [f'{c.name} becomes last'
             for c in campaigns_by_lifecycle['current']
             if c.name != target_name]
    steps += [f'{c.name} becomes past'
              for c in campaigns_by_lifecycle['last']
              if c.name != target_name]
    return ('; '.join(steps) + '.') if steps else ''


def _campaigns_with_inflow():
    """Campaigns with fresh Rucio arrivals — the derived 'producing'
    status. Single source: swf_epicprod.analytics.rollup.producing_campaigns
    (also behind the campaign status rollup and the assessment trigger).
    """
    from swf_epicprod.analytics.rollup import producing_campaigns
    return producing_campaigns()


def _catalog_table_cache_key(campaign_id, catalog_view, signature):
    payload = json.dumps(signature, sort_keys=True, separators=(',', ':'))
    digest = hashlib.sha256(payload.encode('utf-8')).hexdigest()
    return f'pcs:catalog-table:{campaign_id}:{catalog_view}:{digest}'


def _catalog_table_latest_key(campaign_id, catalog_view):
    return f'pcs:catalog-table:latest:{campaign_id}:{catalog_view}'


def _campaign_data(campaign):
    if campaign is None:
        return {}
    return (
        Campaign.objects
        .filter(pk=campaign.pk)
        .values_list('data', flat=True)
        .first()
    ) or {}


def _current_catalog_tasks(campaign, catalog_view, progress_snapshot, timings=None, task_ids=None):
    """The catalog's annotated rows: a campaign's tasks, or with ``task_ids``
    those tasks, whatever their campaign (the queue view)."""
    def load_tasks():
        rows = ProdTask.objects.select_related(
            'campaign', 'dataset', 'prod_config', 'request',
            'dataset__physics_tag', 'dataset__evgen_tag', 'dataset__simu_tag',
            'dataset__reco_tag', 'dataset__background_tag',
        )
        rows = rows.filter(pk__in=task_ids) if task_ids is not None else rows.filter(campaign=campaign)
        return list(rows.order_by('-updated_at'))
    tasks = _timed(
        timings,
        'task query',
        load_tasks,
        detail_fn=lambda rows: f'{len(rows)} rows',
    )
    tasks = _timed(
        timings,
        'questionnaire match cache hydrate',
        lambda: _annotate_task_questionnaire_matches(tasks),
        detail_fn=lambda rows: f'{len(rows)} task-local cached match lists',
    )
    tasks = _timed(
        timings,
        'pc request projection',
        lambda: _annotate_task_pc_requests(tasks),
        detail_fn=lambda rows: f'{len(rows)} rows',
    )
    tasks = _timed(
        timings,
        'pwg priority preload',
        lambda: annotate_pwg_priority(tasks),
        detail_fn=lambda rows: f'{len(rows)} rows',
    )
    tasks = _timed(
        timings,
        'queue (ready buffer, PanDA, placed)',
        lambda: annotate_task_queue(tasks),
        detail_fn=lambda rows: f'{len(rows)} rows',
    )
    if catalog_view == 'progress':
        tasks = _timed(
            timings,
            'progress row annotation',
            lambda: _annotate_task_progress(tasks, progress_snapshot),
            detail_fn=lambda rows: f'{len(rows)} rows',
        )
    return tasks


def prod_tasks_in_flight(request):
    """The production tasks in flight: those sent to a queue and not ended,
    paused ones included (swf-monitor census.sent_production_tasks_by_queue,
    the production front's own selection), grouped by allocation as the
    dashboard names its sites, with the PCS tasks behind them in the catalog's
    rows. ``?site=NAME`` shows one allocation; the dashboard's TASKS link under
    each site's name opens it so (docs/EPICPROD_TASK_CATALOG.md)."""
    from monitor_app.comp_snapshot import get_snapshot
    from monitor_app.panda.census import sent_production_tasks_by_queue
    from monitor_app.short_names import short_name
    from .models import PandaTasks
    from swf_epicprod import queues as registry
    by_queue = sent_production_tasks_by_queue()
    allocation, site_names = {}, {}
    try:
        for site in get_snapshot().get('sites') or []:
            site_names[site.get('id')] = site.get('name')
            for queue in site.get('queues') or []:
                allocation[queue.get('id')] = site.get('name')
    except Exception as exc:                                   # noqa: BLE001
        logging.getLogger(__name__).warning(
            f'tasks in flight: no site names from the comp snapshot ({exc}); queues named instead')

    def allocation_of(queue):
        # A queue the dashboard does not show, a retired one, still belongs
        # to its site in the queue registry (OSG's BNL_OSG_EPIC_PROD_1).
        entry = registry.get(queue) or {}
        return allocation.get(queue) or site_names.get(entry.get('site')) or short_name(queue)

    # Each PCS task once, as its newest PanDA attempt in flight shows it: the
    # allocation, the queue and PanDA's own state ("Past Output" and the
    # other PCS record states say nothing about a task in flight).
    newest, unassociated = {}, {}
    jedi_all = [task_id for sent in by_queue.values() for task_id, _ in sent]
    by_jedi = {}
    for jedi_id, prod_id in (PandaTasks.objects.filter(jedi_task_id__in=jedi_all)
                             .values_list('jedi_task_id', 'prod_task_id')):
        by_jedi.setdefault(jedi_id, prod_id)
    # A page for physicists: trials are left out by the rule every production
    # metric applies (compute_efficiency.trial_tasks): a task on the trial
    # list, relabelled a trial or never production, or a PCS trial by name.
    from monitor_app.compute_efficiency import trial_tasks
    trials = trial_tasks(jedi_all)
    from swf_epicprod.quiet_end import quiet_task_ids
    quiet = quiet_task_ids()
    for queue, sent in by_queue.items():
        name = allocation_of(queue)
        for task_id, status in sent:
            prod_id = by_jedi.get(task_id)
            if task_id in trials or task_id in quiet:
                continue
            if prod_id is None:
                unassociated.setdefault(name, []).append(task_id)
            elif prod_id not in newest or task_id > newest[prod_id]['jedi']:
                newest[prod_id] = {'jedi': task_id, 'status': status, 'queue': queue, 'site': name}
    groups = {}
    for info in newest.values():
        group = groups.setdefault(info['site'], {'name': info['site'], 'count': 0, 'paused': 0})
        group['count'] += 1
        group['paused'] += info['status'] == 'paused'
    for name in unassociated:
        groups.setdefault(name, {'name': name, 'count': 0, 'paused': 0})
    site = (request.GET.get('site') or '').strip()
    prod_ids = [pid for pid, info in newest.items() if not site or info['site'] == site]
    tasks = _current_catalog_tasks(None, 'catalog', None, task_ids=prod_ids)
    for t in tasks:
        info = newest[t.pk]
        t.status = info['status']
        t.queue_cell = {'kind': 'panda', 'label': info['site'], 'site': info['site'],
                        'title': f"PanDA task {info['jedi']} on {info['queue']}"}
        # A page for physicists: a person's address shows as its name.
        if t.requestor and '@' in t.requestor:
            t.requestor = t.requestor.split('@', 1)[0]
        requests = []
        for record in getattr(t, 'pc_requests', None) or []:
            who = getattr(record, 'requestor', None)
            if who and '@' in who:
                record = copy.copy(record)      # the projection's own records stay whole
                record.requestor = who.split('@', 1)[0]
            requests.append(record)
        if requests:
            t.pc_requests = requests
    task_list_html = render_to_string('pcs/_task_list_filter.html', {
        'tasks': tasks, 'catalog_view': 'catalog', 'columns_mode': 'full', 'in_flight': True,
        'status_choices': PRODTASK_STATUS_CHOICES, 'ai_executed_names': _executed_proposal_names()})
    ordered = sorted(groups.values(), key=lambda g: (-g['count'], g['name']))
    return render(request, 'pcs/prod_tasks_in_flight.html', {
        'site': site, 'groups': ordered, 'total': len(newest), 'task_list_html': task_list_html,
        'unassociated': [j for name, ids in unassociated.items() if not site or name == site for j in ids],
    })


def _cached_current_task_list_html(campaign, catalog_view, context,
                                   progress_snapshot, timings=None,
                                   rebuild_on_miss=False):
    """``rebuild_on_miss`` skips the stale-serve suppression: low-traffic
    views (past/last/producing tabs) accept the inline rebuild cost
    rather than serving a stale table with no other rebuilder."""
    if campaign is None or catalog_view not in ('catalog', 'progress'):
        return None, False, {}
    signature = _timed(
        timings,
        'table cache signature',
        lambda: _catalog_task_list_cache_signature(campaign, catalog_view, progress_snapshot),
    )
    cache_key = _catalog_table_cache_key(campaign.pk, catalog_view, signature)
    latest_key = _catalog_table_latest_key(campaign.pk, catalog_view)
    cached = _timed(
        timings,
        'table cache lookup',
        lambda: cache.get(cache_key),
        detail_fn=lambda value: (
            f'cache hit, {len(value.get("html", ""))} html bytes'
            if value and value.get('html') else 'miss'
        ),
    )
    if cached and cached.get('html'):
        cache.set(latest_key, cache_key, None)
        _timing_note(
            timings,
            'table render',
            detail='Django cache hit',
        )
        return cached['html'], True, cached

    latest_cache_key = cache.get(latest_key)
    if rebuild_on_miss:
        latest_cache_key = None
    if latest_cache_key and latest_cache_key != cache_key:
        stale = _timed(
            timings,
            'table stale cache lookup',
            lambda: cache.get(latest_cache_key),
            detail_fn=lambda value: (
                f'stale cache hit, {len(value.get("html", ""))} html bytes'
                if value and value.get('html') else 'miss'
            ),
        )
        if stale and stale.get('html'):
            _timing_note(
                timings,
                'table render',
                detail='stale Django cache used; page-load rebuild suppressed',
            )
            return stale['html'], True, {**stale, 'stale': True}

    tasks = _timed(
        timings,
        'table cache miss task query',
        lambda: _current_catalog_tasks(campaign, catalog_view, progress_snapshot),
        detail_fn=lambda rows: f'{len(rows)} rows',
    )
    html = _timed(
        timings,
        'table cache miss render',
        lambda: render_to_string(
            'pcs/_task_list_filter.html',
            {
                'tasks': tasks,
                'catalog_view': catalog_view,
                'columns_mode': 'full',
                'status_choices': PRODTASK_STATUS_CHOICES,
                'ai_executed_names': _executed_proposal_names(),
            },
        ),
        detail_fn=lambda value: f'{len(value)} html bytes',
    )
    entry = {
        'signature': signature,
        'html': html,
        'rendered_at': timezone.now().isoformat(),
    }
    cache.set(cache_key, entry, None)
    cache.set(latest_key, cache_key, None)
    _timing_note(
        timings,
        'table render',
        detail='cache miss rebuilt and cached',
    )
    return html, False, entry


def rebuild_current_task_list_html_cache(campaign, catalog_view='catalog', progress_snapshot=None):
    """Rebuild the current-campaign table fragment outside the page GET path."""
    if campaign is None or catalog_view not in ('catalog', 'progress'):
        raise ValueError('campaign and catalog/progress view are required')
    signature = _catalog_task_list_cache_signature(campaign, catalog_view, progress_snapshot)
    tasks = _current_catalog_tasks(campaign, catalog_view, progress_snapshot)
    html = render_to_string(
        'pcs/_task_list_filter.html',
        {
            'tasks': tasks,
            'catalog_view': catalog_view,
            'columns_mode': 'full',
            'status_choices': PRODTASK_STATUS_CHOICES,
            'ai_executed_names': _executed_proposal_names(),
        },
    )
    entry = {
        'signature': signature,
        'html': html,
        'rendered_at': timezone.now().isoformat(),
    }
    cache_key = _catalog_table_cache_key(campaign.pk, catalog_view, signature)
    cache.set(cache_key, entry, None)
    cache.set(_catalog_table_latest_key(campaign.pk, catalog_view), cache_key, None)
    return {
        'campaign': campaign.name,
        'view': catalog_view,
        'tasks': len(tasks),
        'html_bytes': len(html),
        'rendered_at': entry['rendered_at'],
    }


from .schemas import TAG_SCHEMAS, get_tag_model, get_param_defs, save_param_defs
from .forms import PhysicsTagForm, SimpleTagForm, DatasetForm, PhysicsCategoryForm, ProdConfigForm


def pcs_hub_counts():
    """PCS entity counts — shared by PCS hub and production hub."""
    return {
        'categories_count': PhysicsCategory.objects.count(),
        'physics_tags_count': PhysicsTag.objects.count(),
        'evgen_tags_count': EvgenTag.objects.count(),
        'simu_tags_count': SimuTag.objects.count(),
        'reco_tags_count': RecoTag.objects.count(),
        'background_tags_count': BackgroundTag.objects.count(),
        'datasets_count': Dataset.objects.values('dataset_name').distinct().count(),
        'questionnaires_count': Questionnaire.objects.count(),
        'prod_configs_count': ProdConfig.objects.count(),
        'prod_tasks_count': ProdTask.objects.count(),
    }


def pcs_hub(request):
    return render(request, 'pcs/pcs_hub.html', pcs_hub_counts())


# ── Questionnaire intake ───────────────────────────────────────────

def _questionnaire_contact_display(questionnaire, *, authenticated):
    if not authenticated:
        return _redact_contact(questionnaire.contact)

    contacts = (questionnaire.data or {}).get('contacts') or []
    parts = []
    for contact in contacts:
        if not isinstance(contact, dict):
            continue
        name = (contact.get('name') or '').strip()
        emails = [
            str(email).strip()
            for email in (contact.get('emails') or [])
            if str(email).strip()
        ]
        if name and emails:
            parts.append(f"{name} ({', '.join(emails)})")
        elif name:
            parts.append(name)
        elif emails:
            parts.append(', '.join(emails))
    return ', '.join(parts) or questionnaire.contact


def _questionnaire_contacts(questionnaire):
    return [
        contact for contact in ((questionnaire.data or {}).get('contacts') or [])
        if isinstance(contact, dict)
    ]


def _questionnaire_contact_names(questionnaire):
    names = []
    seen = set()
    for contact in _questionnaire_contacts(questionnaire):
        name = (contact.get('name') or '').strip()
        key = name.lower()
        if name and key not in seen:
            seen.add(key)
            names.append(name)
    return names


def _questionnaire_has_email(questionnaire):
    return any(contact.get('emails') for contact in _questionnaire_contacts(questionnaire))


def _questionnaire_data_label(questionnaire, key):
    value = (questionnaire.data or {}).get(key) or {}
    return (value.get('label') or '').strip() if isinstance(value, dict) else ''


def _questionnaire_prod_matches(questionnaire, *, status=None):
    matches = []
    for match in (questionnaire.data or {}).get('prod_matches') or []:
        if not isinstance(match, dict):
            continue
        if status and (match.get('status') or 'accepted') != status:
            continue
        match = dict(match)
        matched_at = match.get('matched_at')
        if matched_at:
            dt = parse_datetime(str(matched_at))
            match['matched_at_display'] = format_datetime(dt) if dt else matched_at
        else:
            match['matched_at_display'] = ''
        matches.append(match)
    return matches


def _task_display_name(task):
    return task.composed_name or task.name


def _resolve_questionnaire_match_task(match):
    from .services import resolve_prodtask
    qs = ProdTask.objects.select_related('campaign', 'dataset', 'prod_config')
    for key in (match.get('task_name'), match.get('legacy_name'), match.get('task_id')):
        if not key:
            continue
        try:
            return resolve_prodtask(str(key), qs)
        except ProdTask.DoesNotExist:
            continue
    return None


def _annotate_questionnaire_matches(questionnaires):
    for questionnaire in questionnaires:
        matches = _questionnaire_prod_matches(questionnaire, status='accepted')
        questionnaire.prod_match_count = len(matches)
        questionnaire.prod_matches = matches


def _instancing_context(source_name, target_name):
    """The instancing box context — the recomputed plan, the last
    population run, the class layout — shared by the producing and
    future tabs (CAMPAIGN_CONTINUUM.md). The plan tolerates a target
    campaign with no row yet (the batch-derived next campaign): every
    continuing configuration classifies as mint, so the box lays out
    what a population would do before the campaign exists."""
    from monitor_app.models import AppLog

    from .instancing import plan_campaign_instancing
    plan = plan_campaign_instancing(source_name, target_name)
    last_run_row = (AppLog.objects
                    .filter(app_name='epicprod',
                            extra_data__action='campaign_instancing',
                            extra_data__subject_key=target_name)
                    .order_by('-timestamp').first())
    last_run = None
    if last_run_row is not None:
        message = last_run_row.message or ''
        last_run = {
            'at': last_run_row.timestamp,
            'by': (last_run_row.extra_data or {}).get('username', ''),
            'outcome': (last_run_row.extra_data or {}).get('outcome', ''),
            'summary': message.split(': ', 1)[-1],
        }
    return {
        'source': source_name,
        'target': target_name,
        'last_run': last_run,
        'plan': plan,
        'classes': [
            ('Adopt (already produced)', 'merge', plan['merge']),
            ('Mint (planned, not yet produced)', 'mint',
             plan['mint']),
            ('Aligned (already instanced, nothing to do)',
             'aligned', plan['aligned']),
            ('No request context — curation supplies it',
             'no_context', plan['no_context']),
            ('Name collision — anchor-tag ambiguity, curation',
             'name_collision', plan['name_collision']),
            ('Hold', 'hold', plan['hold']),
            ('Final', 'final', plan['final']),
            ('Unresolved — curation pool', 'unresolved',
             plan['unresolved']),
            ('Conflicting dispositions', 'conflict',
             plan['conflict']),
            ('Only in this campaign', 'target_only',
             plan['target_only']),
        ],
    }


def _annotate_task_pc_requests(tasks):
    """Attach PC-projected production requests as ``task.pc_requests``:
    a task points to requests through its physics configuration
    (CAMPAIGN_CONTINUUM.md), never a per-task binding."""
    from .services import pc_request_projection
    projection = pc_request_projection(
        [t.dataset for t in tasks if t.dataset_id])
    for task in tasks:
        task.pc_requests = (projection.get(task.dataset.composed_name, [])
                            if task.dataset_id else [])
    return tasks


def _annotate_task_questionnaire_matches(tasks):
    tasks = list(tasks)
    qids = set()
    for task in tasks:
        task.questionnaire_matches = []
        for match in (task.overrides or {}).get('questionnaire_matches') or []:
            if not isinstance(match, dict):
                continue
            qid = match.get('questionnaire_id')
            if isinstance(qid, int) or str(qid).isdigit():
                qids.add(int(qid))
    questionnaires = {
        q.pk: q for q in Questionnaire.objects.filter(pk__in=qids)
    } if qids else {}
    for task in tasks:
        for match in (task.overrides or {}).get('questionnaire_matches') or []:
            if not isinstance(match, dict):
                continue
            qid = match.get('questionnaire_id')
            questionnaire = questionnaires.get(int(qid)) if str(qid).isdigit() else None
            if questionnaire is None:
                continue
            task.questionnaire_matches.append({
                'questionnaire': questionnaire,
                'confidence': match.get('confidence') or '',
                'reason': match.get('reason') or '',
            })
    return tasks


def questionnaires_list(request):
    rows = list(Questionnaire.objects.all())
    authenticated = request.user.is_authenticated
    for row in rows:
        row.contact_display = _questionnaire_contact_display(
            row, authenticated=authenticated)
        row.repository_display = _questionnaire_data_label(
            row, 'repository_curated')
        row.generator_display = _questionnaire_data_label(row, 'generator')
        row.generator_filter = row.generator_display or '__undefined__'
        row.has_contact = bool(_questionnaire_contacts(row))
        row.has_email = _questionnaire_has_email(row)
        row.contact_filter = '||'.join(_questionnaire_contact_names(row))
        row.search_text = ' '.join([
            row.description or '',
            row.repository or '',
            row.repository_display or '',
            row.generator_display or '',
            row.contact_display or '',
            row.nevents or '',
            row.benchmark or '',
            row.estimate or '',
        ]).lower()
    _annotate_questionnaire_matches(rows)
    return render(request, 'pcs/questionnaires_list.html', {
        'questionnaires': rows,
        'total_count': len(rows),
    })


def questionnaire_detail(request, pk):
    questionnaire = get_object_or_404(Questionnaire, pk=pk)
    authenticated = request.user.is_authenticated
    questionnaire.contact_display = _questionnaire_contact_display(
        questionnaire, authenticated=authenticated)
    questionnaire.repository_display = _questionnaire_data_label(
        questionnaire, 'repository_curated')
    questionnaire.generator_display = _questionnaire_data_label(
        questionnaire, 'generator')
    matches = []
    for match in _questionnaire_prod_matches(questionnaire):
        resolved = _resolve_questionnaire_match_task(match)
        matches.append({'match': match, 'task': resolved})
    return render(request, 'pcs/questionnaire_detail.html', {
        'questionnaire': questionnaire,
        'matches': matches,
        'confidence_choices': ('high', 'medium', 'low'),
    })


@_login_required_flash
def questionnaire_match_add(request, pk):
    questionnaire = get_object_or_404(Questionnaire, pk=pk)
    if request.method != 'POST':
        return _post_only_redirect(
            request, reverse('pcs:questionnaire_detail', kwargs={'pk': pk}),
            action_label='Questionnaire match')
    task_key = (request.POST.get('task') or '').strip()
    confidence = (request.POST.get('confidence') or '').strip()
    reason = (request.POST.get('reason') or '').strip()
    if confidence not in {'high', 'medium', 'low'}:
        confidence = 'medium'
    if not task_key:
        messages.error(request, 'Provide a production task name.')
        return redirect('pcs:questionnaire_detail', pk=pk)
    from .services import resolve_prodtask
    try:
        task = resolve_prodtask(
            task_key, ProdTask.objects.select_related('dataset', 'campaign'))
    except ProdTask.DoesNotExist:
        messages.error(request, f'No production task matches {task_key!r}.')
        return redirect('pcs:questionnaire_detail', pk=pk)

    data = dict(questionnaire.data or {})
    matches = [
        match for match in (data.get('prod_matches') or [])
        if isinstance(match, dict) and match.get('task_id') != task.pk
    ]
    matches.append({
        'task_id': task.pk,
        'task_name': _task_display_name(task),
        'legacy_name': task.name,
        # The match binds to the physics configuration through this
        # name reference; the cache rebuild projects it onto every
        # edition of the same physics (CAMPAIGN_CONTINUUM.md).
        'pc_anchor': task.composed_name if task.dataset_id else '',
        'confidence': confidence,
        'status': 'accepted',
        'reason': reason,
        'matched_by': getattr(request.user, 'username', '') or 'web',
        'matched_at': timezone.now().isoformat(),
    })
    data['prod_matches'] = matches
    questionnaire.data = data
    questionnaire.save(update_fields=['data', 'updated_at'])
    messages.success(request, f'Matched request #{pk} to {_task_display_name(task)}.')
    log_epicprod_action(
        'web', 'questionnaire_match_add',
        subject_type='campaign_task', subject_key=task.composed_name,
        username=getattr(request.user, 'username', ''),
        sublevel='normal', live_default=True, questionnaire=pk)
    return redirect('pcs:questionnaire_detail', pk=pk)


@_login_required_flash
def questionnaire_match_remove(request, pk, task_id):
    questionnaire = get_object_or_404(Questionnaire, pk=pk)
    if request.method != 'POST':
        return _post_only_redirect(
            request, reverse('pcs:questionnaire_detail', kwargs={'pk': pk}),
            action_label='Questionnaire match removal')
    data = dict(questionnaire.data or {})
    before = len(data.get('prod_matches') or [])
    data['prod_matches'] = [
        match for match in (data.get('prod_matches') or [])
        if not (isinstance(match, dict) and str(match.get('task_id')) == str(task_id))
    ]
    questionnaire.data = data
    questionnaire.save(update_fields=['data', 'updated_at'])
    removed = before - len(data['prod_matches'])
    if removed:
        messages.success(request, f'Removed {removed} production match.')
        log_epicprod_action(
            'web', 'questionnaire_match_remove',
            username=getattr(request.user, 'username', ''),
            sublevel='normal', live_default=True,
            questionnaire=pk, task_id=task_id)
    else:
        messages.warning(request, 'No matching production task link was present.')
    return redirect('pcs:questionnaire_detail', pk=pk)


@_login_required_flash
def questionnaire_import(request):
    if request.method != 'POST':
        return _post_only_redirect(
            request, reverse('pcs:questionnaires_list'),
            action_label='Questionnaire import')
    from .services import questionnaire_intake_csv, ServiceError
    csv_url = (request.POST.get('csv_url') or '').strip()
    if not csv_url:
        messages.error(request, 'Provide a questionnaire CSV import URL.')
        return redirect(reverse('pcs:questionnaires_list'))
    try:
        with urlopen(csv_url, timeout=30) as response:
            csv_text = response.read().decode('utf-8-sig')
    except Exception as e:
        messages.error(request, f'Questionnaire CSV fetch failed: {e}')
        return redirect(reverse('pcs:questionnaires_list'))
    if not csv_text.strip():
        messages.error(request, 'Questionnaire CSV import URL returned no CSV text.')
        return redirect(reverse('pcs:questionnaires_list'))
    try:
        summary = questionnaire_intake_csv(
            csv_text,
            source_url=csv_url,
            created_by=getattr(request.user, 'username', '') or 'questionnaire_import',
        )
    except ServiceError as e:
        messages.error(request, f'Questionnaire import failed: {e.detail}')
        return redirect(reverse('pcs:questionnaires_list'))
    messages.success(
        request,
        f'Questionnaire import: {summary["created"]} new, '
        f'{summary["updated"]} updated, {summary["unchanged"]} unchanged.'
    )
    log_epicprod_action(
        'web', 'questionnaire_import',
        username=getattr(request.user, 'username', ''),
        sublevel='normal', live_default=True,
        created=summary['created'], updated=summary['updated'],
        unchanged=summary['unchanged'])
    return redirect(reverse('pcs:questionnaires_list'))


# ── Physics Categories ────────────────────────────────────────────

def physics_categories_list(request):
    categories = PhysicsCategory.objects.annotate(tag_count=Count('tags')).order_by('digit')
    return render(request, 'pcs/physics_categories_list.html', {'categories': categories})


@_login_required_flash
def physics_category_create(request):
    if request.method == 'POST':
        form = PhysicsCategoryForm(request.POST)
        if form.is_valid():
            form.save()
            messages.success(request, f"Category {form.instance.digit}: {form.instance.name} created.")
            log_epicprod_action(
                'web', 'category_create',
                subject_key=f'{form.instance.digit} {form.instance.name}',
                username=getattr(request.user, 'username', ''),
                sublevel='normal', live_default=True)
            return redirect('pcs:physics_categories_list')
    else:
        form = PhysicsCategoryForm()
    return render(request, 'pcs/physics_category_create.html', {'form': form})


# ── Tag list/detail/create (generic across p/e/s/r) ──────────────

TAG_MODELS = {
    'p': PhysicsTag,
    'e': EvgenTag,
    's': SimuTag,
    'r': RecoTag,
    'k': BackgroundTag,
}


def _tag_schema_or_404(tag_type):
    """An unknown tag type in the URL is a 404, never a server error."""
    if tag_type not in TAG_SCHEMAS:
        raise Http404(f'Unknown tag type {tag_type!r}')
    return TAG_SCHEMAS[tag_type]


def tags_list(request, tag_type):
    schema = _tag_schema_or_404(tag_type)
    model = TAG_MODELS[tag_type]

    status_filter = request.GET.get('status', '')
    category_filter = request.GET.get('category', '')

    columns = [
        {'name': 'tag_label', 'title': 'Tag', 'orderable': True},
        {'name': 'description', 'title': 'Description', 'orderable': True},
        {'name': 'status', 'title': 'Status', 'orderable': True},
        {'name': 'created_by', 'title': 'Created By', 'orderable': True},
        {'name': 'created_at', 'title': 'Created', 'orderable': True},
        {'name': 'actions', 'title': '', 'orderable': False},
    ]
    if tag_type == 'p':
        columns.insert(1, {'name': 'category__name', 'title': 'Category', 'orderable': True})

    statuses = ['draft', 'locked']
    categories = list(PhysicsCategory.objects.values_list('name', flat=True)) if tag_type == 'p' else []

    context = {
        'table_title': f'{schema["label"]} Tags',
        'table_description': f'All {schema["label"].lower()} tags registered in PCS.',
        'ajax_url': reverse('pcs:tags_datatable_ajax', args=[tag_type]),
        'columns': columns,
        'tag_type': tag_type,
        'schema': schema,
        'statuses': statuses,
        'categories': categories,
        'selected_status': status_filter,
        'selected_category': category_filter,
    }
    return render(request, 'pcs/tag_list.html', context)


def tags_datatable_ajax(request, tag_type):
    _tag_schema_or_404(tag_type)
    model = TAG_MODELS[tag_type]

    if tag_type == 'p':
        col_names = ['tag_label', 'category__name', 'description', 'status', 'created_by', 'created_at', 'actions']
    else:
        col_names = ['tag_label', 'description', 'status', 'created_by', 'created_at', 'actions']

    dt = DataTablesProcessor(request, col_names, default_order_column=0, default_order_direction='desc')

    qs = model.objects.all()
    if tag_type == 'p':
        qs = qs.select_related('category')

    filters = get_filter_params(request, ['status', 'category'])
    if filters['status']:
        qs = qs.filter(status=filters['status'])
    if tag_type == 'p' and filters.get('category'):
        qs = qs.filter(category__name=filters['category'])

    records_total = model.objects.count()
    search_fields = ['tag_label', 'description', 'created_by']
    if tag_type == 'p':
        search_fields.append('category__name')
    qs = dt.apply_search(qs, search_fields)
    records_filtered = qs.count()

    qs = qs.order_by(dt.get_order_by())
    page = dt.apply_pagination(qs)

    data = []
    for tag in page:
        compose_url = reverse('pcs:tag_compose', args=[tag_type])
        tag_url = f'{compose_url}?selected={urlquote(tag.tag_label)}'
        tag_link = f'<a href="{tag_url}">{tag.tag_label}</a>'
        if getattr(tag, 'lifecycle', 'active') != 'active':
            # A retired or superseded identity reads as such, not as a draft.
            successor = getattr(tag, 'superseded_by', None)
            label = tag.lifecycle + (f' by {successor.tag_label}' if successor else '')
            status_badge = (f'<span class="badge bg-dark" title="{escape(tag.lifecycle_reason)}">'
                            f'{escape(label)}</span>')
        elif tag.status == 'draft':
            status_badge = f'<span class="badge bg-secondary">{tag.status}</span>'
        else:
            status_badge = f'<span class="badge bg-success">{tag.status}</span>'
        row = [tag_link]
        if tag_type == 'p':
            row.append(tag.category.name)
        row += [
            tag.description[:80] + ('...' if len(tag.description) > 80 else ''),
            status_badge,
            tag.created_by,
            format_datetime(tag.created_at),
            f'<a href="{tag_url}">View</a>',
        ]
        data.append(row)

    return dt.create_response(data, records_total, records_filtered)


def tag_detail(request, tag_type, tag_number):
    model = TAG_MODELS[tag_type]
    schema = _tag_schema_or_404(tag_type)
    tag = get_object_or_404(model, tag_number=tag_number)

    datasets = []
    if tag.status == 'locked':
        field_map = {'p': 'physics_tag', 'e': 'evgen_tag', 's': 'simu_tag', 'r': 'reco_tag', 'k': 'background_tag'}
        datasets = Dataset.objects.filter(**{field_map[tag_type]: tag}).order_by('-created_at')

    defs = get_param_defs(tag_type)
    context = {
        'tag': tag,
        'tag_type': tag_type,
        'schema': schema,
        'datasets': datasets,
        'required_fields': [d['name'] for d in defs if d.get('required')],
        'optional_fields': [d['name'] for d in defs if not d.get('required')],
    }
    return render(request, 'pcs/tag_detail.html', context)


@_login_required_flash
def tag_create(request, tag_type):
    schema = _tag_schema_or_404(tag_type)

    if tag_type == 'p':
        FormClass = PhysicsTagForm
        form_kwargs = {}
    else:
        FormClass = SimpleTagForm
        form_kwargs = {'tag_type': tag_type}

    if request.method == 'POST':
        form = FormClass(request.POST, **form_kwargs)
        if form.is_valid():
            model = TAG_MODELS[tag_type]
            params = form.get_parameters()

            if tag_type == 'p':
                category = form.cleaned_data['category']
                tag_number = PhysicsTag.allocate_next(category)
                tag = PhysicsTag(
                    tag_number=tag_number,
                    category=category,
                    description=form.cleaned_data['description'],
                    parameters=params,
                    created_by=form.cleaned_data['created_by'],
                )
            else:
                tag_number = model.allocate_next()
                tag = model(
                    tag_number=tag_number,
                    description=form.cleaned_data['description'],
                    parameters=params,
                    created_by=form.cleaned_data['created_by'],
                )
            tag.save()
            messages.success(request, f"Tag {tag.tag_label} created.")
            log_epicprod_action(
                'web', 'tag_create', subject_key=tag.tag_label,
                username=getattr(request.user, 'username', ''))
            compose_url = reverse('pcs:tag_compose', kwargs={'tag_type': tag_type})
            return redirect(f'{compose_url}?selected={urlquote(tag.tag_label)}')
    else:
        form = FormClass(**form_kwargs)

    context = {
        'form': form,
        'tag_type': tag_type,
        'schema': schema,
    }
    template = 'pcs/tag_create_physics.html' if tag_type == 'p' else 'pcs/tag_create.html'
    return render(request, template, context)


def _may_edit_tag(tag, user):
    """A draft tag may be edited or locked by its creator or by a holder
    of the ops role (PCS.md, Tag Lifecycle)."""
    from monitor_app.authority import get_authority, is_ops
    username = getattr(user, 'username', '') or ''
    if not username:
        return False
    return tag.created_by == username or is_ops(get_authority(username))


def _user_is_ops(user):
    from monitor_app.authority import get_authority, is_ops
    username = getattr(user, 'username', '') or ''
    return bool(username) and is_ops(get_authority(username))


def tag_compose(request, tag_type):
    """Split-panel browse + compose UI for physics tags."""
    schema = _tag_schema_or_404(tag_type)
    model = TAG_MODELS[tag_type]

    if tag_type == 'p':
        FormClass = PhysicsTagForm
        form_kwargs = {}
    else:
        FormClass = SimpleTagForm
        form_kwargs = {'tag_type': tag_type}

    selected_tag = None
    if request.method == 'POST':
        if not request.user.is_authenticated:
            from django.contrib.auth.views import redirect_to_login
            return redirect_to_login(request.get_full_path())
        form = FormClass(request.POST, **form_kwargs)
        if form.is_valid():
            params = form.get_parameters()
            if tag_type == 'p':
                category = form.cleaned_data['category']
                tag_number = PhysicsTag.allocate_next(category)
                tag = PhysicsTag(
                    tag_number=tag_number,
                    category=category,
                    description=form.cleaned_data['description'],
                    parameters=params,
                    created_by=form.cleaned_data['created_by'],
                )
            else:
                tag_number = model.allocate_next()
                tag = model(
                    tag_number=tag_number,
                    description=form.cleaned_data['description'],
                    parameters=params,
                    created_by=form.cleaned_data['created_by'],
                )
            tag.save()
            messages.success(request, f"Tag {tag.tag_label} created.")
            log_epicprod_action(
                'web', 'tag_create', subject_key=tag.tag_label,
                username=getattr(request.user, 'username', ''))
            compose_url = reverse('pcs:tag_compose', kwargs={'tag_type': tag_type})
            return redirect(f'{compose_url}?selected={urlquote(tag.tag_label)}')
    else:
        form = FormClass(**form_kwargs)
        selected_tag = request.GET.get('selected')

    qs = model.objects.order_by('-tag_number')
    if tag_type == 'p':
        qs = qs.select_related('category')
    tags_data = []
    for t in qs:
        entry = {
            'tag_number': t.tag_number,
            'tag_label': t.tag_label,
            'status': t.status,
            'lifecycle': t.lifecycle,
            'lifecycle_reason': t.lifecycle_reason,
            'disposition_url': reverse('pcs:identity_detail', args=[tag_type, t.tag_label]),
            'description': t.description,
            'parameters': t.parameters,
            'created_by': t.created_by,
            'created_at': t.created_at.strftime('%Y-%m-%d %H:%M'),
            'updated_at': t.updated_at.strftime('%Y-%m-%d %H:%M'),
        }
        if tag_type == 'p':
            entry['category_digit'] = t.category.digit
            entry['category_name'] = t.category.name
        tags_data.append(entry)

    param_defs = get_param_defs(tag_type)
    choices_from_defs = {d['name']: d['choices'] for d in param_defs if d.get('choices')}
    filter_fields = [d['name'] for d in param_defs
                     if d['name'] not in ('notes', 'description')]

    # Peek at next tag suffix from PersistentState (read-only, no increment)
    from monitor_app.models import PersistentState
    state_keys = {'p': 'pcs_next_physics', 'e': 'pcs_next_evgen',
                  's': 'pcs_next_simu', 'r': 'pcs_next_reco',
                  'k': 'pcs_next_background'}
    try:
        ps = PersistentState.objects.get(id=1)
        next_suffix = ps.state_data.get(state_keys[tag_type], 1)
    except PersistentState.DoesNotExist:
        next_suffix = 1

    context = {
        'form': form,
        'tag_type': tag_type,
        'schema': schema,
        'tags_json': json.dumps(tags_data, default=str),
        'choices_json': json.dumps(choices_from_defs),
        'filter_fields_json': json.dumps(filter_fields),
        'param_defs_json': json.dumps(param_defs),
        'next_suffix': next_suffix,
        'username': request.user.username if request.user.is_authenticated else '',
        'is_ops': _user_is_ops(request.user),
        'selected_tag_json': json.dumps(selected_tag),
    }
    return render(request, 'pcs/tag_compose.html', context)


def tag_datasets(request, tag_type, tag_number):
    """On-demand 'used by' for a tag: the datasets composed with it, each with a
    representative task so the tag detail can link into the compose page (the
    task anchors the campaign). GET JSON, read-only."""
    if tag_type not in TAG_SCHEMAS:
        return JsonResponse({'error': 'Invalid tag type'}, status=400)
    model = get_tag_model(tag_type)
    tag = get_object_or_404(model, tag_number=tag_number)
    datasets = tag.datasets.select_related(
        'physics_tag', 'evgen_tag', 'simu_tag', 'reco_tag', 'background_tag',
    ).prefetch_related('prod_tasks').order_by('-created_at')
    out = []
    for ds in datasets:
        tasks = list(ds.prod_tasks.all())
        # A live (non-archive) task is the better link target; fall back to any.
        rep = [t for t in tasks if t.status != 'past_output'] or tasks
        out.append({
            'composed_name': ds.build_dataset_name(),
            'dataset_id': ds.id,
            'task_name': rep[0].name if rep else '',
            'task_count': len(tasks),
        })
    return JsonResponse({'datasets': out})


def param_defs_api(request, tag_type):
    if tag_type not in TAG_SCHEMAS:
        return JsonResponse({'error': 'Invalid tag type'}, status=400)
    if request.method == 'GET':
        return JsonResponse({'defs': get_param_defs(tag_type)})
    if not request.user.is_authenticated:
        return JsonResponse({'error': 'Login required'}, status=403)
    if request.method == 'POST':
        try:
            data = json.loads(request.body)
        except json.JSONDecodeError:
            return JsonResponse({'error': 'Invalid JSON'}, status=400)
        defs = data.get('defs')
        if not isinstance(defs, list):
            return JsonResponse({'error': 'defs must be a list'}, status=400)
        names_seen = set()
        for i, d in enumerate(defs):
            if not isinstance(d, dict) or not d.get('name'):
                return JsonResponse({'error': f'Invalid param def at index {i}'}, status=400)
            name = d['name'].strip()
            if name in names_seen:
                return JsonResponse({'error': f'Duplicate param name: {name}'}, status=400)
            names_seen.add(name)
            d['name'] = name
            d.setdefault('type', 'string')
            d.setdefault('required', False)
            d.setdefault('choices', [])
            d.setdefault('allow_other', True)
            d['sort_order'] = i
        save_param_defs(tag_type, defs)
        return JsonResponse({'ok': True, 'defs': defs})
    return JsonResponse({'error': 'Method not allowed'}, status=405)


def tag_delete(request, tag_type, tag_number):
    return JsonResponse({'error': 'Issued tags are permanent. Use the disposition page with a reason.'}, status=405)


def identity_detail(request, kind, label):
    """Stable identity, explicit disposition and database-recorded history."""
    from django.core.exceptions import ValidationError
    from django.core.paginator import Paginator
    from django.http import Http404
    from .models import IdentityHistory
    from .permanence import LIFECYCLES, set_lifecycle

    model = PhysicsConfig if kind == 'pc' else TAG_MODELS.get(kind)
    if model is None:
        raise Http404('Unknown identity type')
    label_field = 'label' if kind == 'pc' else 'tag_label'
    instance = get_object_or_404(model, **{label_field: label})
    can_change = request.user.is_authenticated and (
        request.user.is_staff or request.user.username == instance.created_by)
    if request.method == 'POST':
        if not can_change:
            return JsonResponse({'error': 'Only the creator or staff can change this disposition.'}, status=403)
        try:
            replacement = None
            replacement_label = request.POST.get('replacement', '').strip()
            if replacement_label:
                replacement = model.objects.filter(**{label_field: replacement_label}).first()
                if replacement is None:
                    raise ValidationError('Replacement identity not found.')
            instance = set_lifecycle(instance, request.POST.get('lifecycle'),
                                     reason=request.POST.get('reason'),
                                     changed_by=request.user.username, replacement=replacement)
        except ValidationError as exc:
            messages.error(request, ' '.join(exc.messages))
        else:
            messages.success(request, f'{label}: {instance.lifecycle} recorded.')
            return redirect('pcs:identity_detail', kind=kind, label=label)
    elif request.method != 'GET':
        return JsonResponse({'error': 'Method not allowed'}, status=405)
    history = Paginator(IdentityHistory.objects.filter(
        table_name=model._meta.db_table, record_id=instance.pk).order_by('-id'), 25
    ).get_page(request.GET.get('page'))
    for event in history:
        event.before_display = json.dumps(event.before, indent=2, ensure_ascii=False)
        event.after_display = json.dumps(event.after, indent=2, ensure_ascii=False)
    if kind == 'pc':
        source_url = reverse('pcs:pcs_config_detail', args=[label])
    else:
        source_url = reverse('pcs:tag_compose', args=[kind]) + '?selected=' + urlquote(label)
    return render(request, 'pcs/identity_detail.html', {
        'identity': instance, 'kind': kind, 'label': label, 'source_url': source_url,
        'can_change': can_change, 'lifecycles': LIFECYCLES, 'identity_history': history,
    })


@_login_required_flash
def tag_lock(request, tag_type, tag_number):
    compose_url = reverse('pcs:tag_compose', kwargs={'tag_type': tag_type})
    selected_url = f'{compose_url}?selected={tag_number}'
    if request.method != 'POST':
        return _post_only_redirect(request, selected_url, action_label='Tag lock')
    model = TAG_MODELS[tag_type]
    tag = get_object_or_404(model, tag_number=tag_number)
    if not _may_edit_tag(tag, request.user):
        messages.error(request, f"Only the creator ({tag.created_by}) or an ops role holder can lock this tag.")
    elif tag.lifecycle != 'active':
        messages.error(request, 'Reactivate this tag before locking it.')
    elif tag.status == 'locked':
        messages.warning(request, f"Tag {tag.tag_label} is already locked.")
    else:
        from .permanence import identity_change
        with identity_change(request.user.username, 'Tag locked'):
            tag.status = 'locked'
            tag.save(update_fields=['status', 'updated_at'])
        messages.success(request, f"Tag {tag.tag_label} locked. It can now be used in datasets.")
        log_epicprod_action(
            'web', 'tag_lock', subject_key=tag.tag_label,
            username=getattr(request.user, 'username', ''),
            sublevel='normal', live_default=True)
    return redirect(selected_url)


@_login_required_flash
def tag_edit(request, tag_type, tag_number):
    model = TAG_MODELS[tag_type]
    schema = _tag_schema_or_404(tag_type)
    tag = get_object_or_404(model, tag_number=tag_number)

    compose_url = reverse('pcs:tag_compose', kwargs={'tag_type': tag_type})
    selected_url = f'{compose_url}?selected={tag_number}'
    if tag.status == 'locked' or tag.lifecycle != 'active':
        messages.error(request, f"Tag {tag.tag_label} must be an active draft to be edited.")
        return redirect(selected_url)
    if not _may_edit_tag(tag, request.user):
        messages.error(request, f"Only the creator ({tag.created_by}) or an ops role holder can edit this tag.")
        return redirect(selected_url)

    if tag_type == 'p':
        FormClass = PhysicsTagForm
        form_kwargs = {}
    else:
        FormClass = SimpleTagForm
        form_kwargs = {'tag_type': tag_type}

    if request.method == 'POST':
        form = FormClass(request.POST, **form_kwargs)
        if form.is_valid():
            if tag_type == 'p' and form.cleaned_data['category'].pk != tag.category_id:
                messages.error(request, 'Category is part of the permanent identity. Create a new tag.')
                return redirect(selected_url)
            tag.description = form.cleaned_data['description']
            # The stored background sources JSON is not a form field; it
            # stays, and counts only while it matches the tag's bg_files.
            from .background_files import CONTENT_KEY
            kept = {k: v for k, v in (tag.parameters or {}).items() if k == CONTENT_KEY}
            tag.parameters = {**kept, **form.get_parameters()}
            if tag_type == 'p':
                tag.category = form.cleaned_data['category']
            from .permanence import identity_change
            with identity_change(request.user.username, 'Draft tag correction'):
                tag.save()
            messages.success(request, f"Tag {tag.tag_label} updated.")
            log_epicprod_action(
                'web', 'tag_edit', subject_key=tag.tag_label,
                username=getattr(request.user, 'username', ''))
            return redirect(selected_url)
    else:
        initial = {
            'description': tag.description,
            'created_by': tag.created_by,
        }
        if tag_type == 'p':
            initial['category'] = tag.category
        for k, v in tag.parameters.items():
            initial[f'param_{k}'] = v
        form = FormClass(initial=initial, **form_kwargs)

    context = {
        'form': form,
        'tag': tag,
        'tag_type': tag_type,
        'schema': schema,
        'editing': True,
    }
    template = 'pcs/tag_create_physics.html' if tag_type == 'p' else 'pcs/tag_create.html'
    return render(request, template, context)


# ── Datasets ──────────────────────────────────────────────────────

def _dataset_evgen_paths(ds):
    """An evgen-stage dataset's EVGEN paths: its matched Rucio DIDs, else
    the request's /EVGEN/ tail."""
    from .models import evgen_paths_for
    metadata = ds.metadata or {}
    if metadata.get('stage') != 'evgen':
        return []
    return evgen_paths_for((metadata.get('rucio') or {}).get('matched'),
                           (metadata.get('source') or {}).get('location'))


def _dataset_evgen_priority(ds, marks, tag_map=None):
    """The EVGEN paths a dataset resolves to with the PWG priority mark on
    each. An evgen-stage dataset resolves its own paths; any other stage
    (RECO, FULL editions) resolves through the evgen dataset carrying the
    same physics and evgen tags (``tag_map``: models.evgen_paths_by_tags).
    Empty when nothing resolves."""
    paths = _dataset_evgen_paths(ds)
    if not paths and tag_map:
        from .models import evgen_paths_for_tags
        paths = evgen_paths_for_tags(ds, tag_map)
    out = []
    for path in paths:
        mark = marks.get(path)
        out.append({
            'path': path,
            'priority': int(mark.priority) if mark else 0,
            'set_by': mark.priority_set_by if mark else '',
            'set_at': (timezone.localtime(mark.priority_set_at)
                       .strftime('%Y-%m-%d %H:%M')
                       if mark and mark.priority_set_at else ''),
        })
    return out


def datasets_compose(request):
    """Two-pane browse/create UI for datasets."""
    if request.method == 'POST' and request.user.is_authenticated:
        form = DatasetForm(request.POST)
        if form.is_valid():
            cd = form.cleaned_data
            ds = Dataset(
                scope=cd['scope'],
                detector_version=cd['detector_version'],
                detector_config=cd['detector_config'],
                physics_tag=cd['physics_tag'],
                evgen_tag=cd['evgen_tag'],
                simu_tag=cd['simu_tag'],
                reco_tag=cd['reco_tag'],
                background_tag=cd.get('background_tag'),
                description=cd.get('description', ''),
                metadata=cd.get('metadata') or None,
                created_by=cd['created_by'],
            )
            ds.save()
            messages.success(request, f"Dataset created: {ds.did}")
            log_epicprod_action(
                'web', 'dataset_create', subject_key=ds.composed_name or ds.dataset_name,
                username=getattr(request.user, 'username', ''),
                sublevel='normal', live_default=True)
            return redirect(f"{reverse('pcs:datasets_compose')}?selected={urlquote(ds.dataset_name)}")

    # Every edition, light: the page's JS resolves a tag's description and
    # parameters from allTags by id, so the entry carries the tag's id and
    # label only; embedding each tag's document per edition made the blob
    # 7 MB for 6,500 editions (2026-09-16), the same tags repeated
    # thousands of times. The tag documents are not read here either, so
    # they are not loaded.
    qs = Dataset.objects.filter(block_num=1).select_related(
        'physics_tag', 'evgen_tag', 'simu_tag', 'reco_tag', 'background_tag',
    ).defer(
        'physics_tag__parameters', 'physics_tag__description',
        'evgen_tag__parameters', 'evgen_tag__description',
        'simu_tag__parameters', 'simu_tag__description',
        'reco_tag__parameters', 'reco_tag__description',
        'background_tag__parameters', 'background_tag__description',
    ).order_by('-created_at')
    # PWG priority of an evgen dataset's EVGEN input(s), keyed by the
    # /EVGEN/... path as on the EVGEN inputs page (EPICPROD_EVGEN_INPUTS.md,
    # PWG marks); the detail panel shows and sets it.
    evgen_marks = {m.path: m for m in EvgenMark.objects.exclude(priority=0)}
    # Tags -> the EVGEN paths of the evgen dataset, so a RECO or FULL
    # edition resolves the same input as its evgen sibling.
    from .models import evgen_paths_by_tags
    tag_map = evgen_paths_by_tags()
    datasets_data = []
    for ds in qs:
        datasets_data.append({
            'id': ds.id,
            'evgen_priority': _dataset_evgen_priority(ds, evgen_marks, tag_map),
            'dataset_name': ds.dataset_name,
            'composed_name': ds.build_dataset_name(),
            'did': ds.did,
            'scope': ds.scope,
            'detector_version': ds.detector_version,
            'detector_config': ds.detector_config,
            'sample_name': ds.sample_name,
            'description': ds.description,
            'blocks': ds.blocks,
            'created_by': ds.created_by,
            'created_at': ds.created_at.strftime('%Y-%m-%d %H:%M'),
            'physics_tag': {'id': ds.physics_tag_id, 'label': ds.physics_tag.tag_label},
            'evgen_tag': {'id': ds.evgen_tag_id, 'label': ds.evgen_tag.tag_label},
            'simu_tag': {'id': ds.simu_tag_id, 'label': ds.simu_tag.tag_label},
            'reco_tag': {'id': ds.reco_tag_id, 'label': ds.reco_tag.tag_label},
            'background_tag': ({'id': ds.background_tag_id, 'label': ds.background_tag.tag_label}
                               if ds.background_tag_id else None),
        })

    # Full tag data for browsing and diffs
    tags_data = {}
    for ttype, model in TAG_MODELS_MAP.items():
        tag_list = []
        qs_tags = model.objects.order_by('tag_number')
        if ttype == 'p':
            qs_tags = qs_tags.select_related('category')
        for t in qs_tags:
            entry = {'id': t.id, 'tag_number': t.tag_number, 'label': t.tag_label,
                     'description': t.description, 'status': t.status,
                     'parameters': t.parameters, 'created_by': t.created_by,
                     'updated_at': t.updated_at.strftime('%Y-%m-%d %H:%M')}
            if ttype == 'p':
                entry['category_name'] = t.category.name
            tag_list.append(entry)
        tags_data[ttype] = tag_list

    context = {
        'datasets_json': json.dumps(datasets_data),
        'tags_json': json.dumps(tags_data),
        'selected_item_json': json.dumps(request.GET.get('selected') or None),
        'username': request.user.username if request.user.is_authenticated else '',
    }
    return render(request, 'pcs/dataset_compose.html', context)


def evgen_inputs(request):
    """EVGEN inputs: every epic:/EVGEN dataset in the recorded JLab Rucio
    inventory, with file counts, sizes, replicas, and the PCS evgen dataset
    each realizes. A pure read of the recorded inventory (the evgen-rucio
    snapshot plus the matched refs the EVGEN update writes) — no Rucio call
    in the render path. See docs/EPICPROD_EVGEN_INPUTS.md.
    """
    import json as _json
    import os as _os
    from .services import (RUCIO_SNAPSHOT_DIR, EVGEN_RUCIO_SNAPSHOT_NAME,
                           _rucio_evgen_entry)

    snap_path = _os.path.join(RUCIO_SNAPSHOT_DIR, EVGEN_RUCIO_SNAPSHOT_NAME)
    error = ''
    fetched_at = None
    records = []
    try:
        with open(snap_path) as f:
            snap = _json.load(f)
        fetched_at = snap.get('fetched_at')
        records = snap.get('datasets') or []
    except FileNotFoundError:
        error = ('No EVGEN inventory recorded yet — run Update EVGEN from '
                 'Rucio to fetch it.')
    except (OSError, ValueError) as e:
        error = f'EVGEN inventory unreadable: {e}'

    # Matched DID -> PCS evgen Dataset (written by refresh_evgen_rucio).
    matched = {}
    for ds in Dataset.objects.filter(metadata__stage='evgen',
                                     metadata__has_key='rucio'):
        for entry in (ds.metadata.get('rucio') or {}).get('matched') or []:
            did = entry.get('did')
            if did and did not in matched:
                matched[did] = ds
    # The edition a matched sample is represented by: the EVGEN-stage
    # record is what the match is written against (s0.r0, request
    # material), and a production edition of the same physics
    # configuration is what carries the request and the task. Editions
    # of later campaigns sit on other releases than the record (lAger
    # 3.6.1: record on 26.02.0, production on 26.07.1 and 26.07.3), so
    # they are found through the configuration; a record bound to none
    # falls back to the edition composed beside it on its own release
    # (ingest._production_edition; "no default sits on s0.r0"). The
    # edition with a task wins, then the newest release. Read only:
    # nothing is composed here.
    production = {}
    evgen_records = list({ds.pk: ds for ds in matched.values()}.values())
    if evgen_records:
        def _identity(d):
            return (d.scope, d.detector_version, d.detector_config, d.physics_tag_id,
                    d.evgen_tag_id, d.background_tag_id, d.sample_name)

        def _release(d):
            parts = str(d.detector_version or '').split('.')
            return tuple(int(p) for p in parts) if all(p.isdigit() for p in parts) else ()
        by_pc, by_identity = {}, {}
        for d in evgen_records:
            if d.physics_config_id:
                by_pc.setdefault(d.physics_config_id, []).append(d)
            else:
                by_identity.setdefault(_identity(d), []).append(d)
        from django.db.models import Q
        siblings = (Dataset.objects
                    .filter(Q(physics_config_id__in=list(by_pc))
                            | Q(physics_tag_id__in={d.physics_tag_id for d in evgen_records},
                                evgen_tag_id__in={d.evgen_tag_id for d in evgen_records}))
                    .exclude(pk__in=[d.pk for d in evgen_records])
                    .exclude(metadata__contains={'stage': 'evgen'})
                    .prefetch_related('prod_tasks').order_by('pk'))
        for sib in siblings:
            recs = by_pc.get(sib.physics_config_id) or by_identity.get(_identity(sib), ())
            tasks = list(sib.prod_tasks.all())
            rank = (bool(tasks), _release(sib), sib.pk)
            for rec in recs:
                held = production.get(rec.pk)
                if held is None or rank > held[2]:
                    production[rec.pk] = (sib, tasks[-1] if tasks else None, rank)
        production = {pk: held[:2] for pk, held in production.items()}

    from datetime import datetime as _dt

    def _replica_stamp(value):
        # Snapshot replicas carry Rucio's 'Thu, 04 Jun 2026 19:10:37 UTC'.
        try:
            return _dt.strptime(value, '%a, %d %b %Y %H:%M:%S %Z')
        except (TypeError, ValueError):
            return None

    rows = []
    for record in records:
        entry = _rucio_evgen_entry(record)
        ds = matched.get(entry['did'])
        stamps = [_replica_stamp(r.get('updated_at'))
                  for r in record.get('rse_replicas') or []]
        stamps = [s for s in stamps if s]
        rows.append({
            'did': entry['did'],
            'files': entry['file_count'],
            'bytes': entry['bytes'],
            'events': entry.get('events'),
            'updated': max(stamps) if stamps else None,
            'rses': ', '.join(r['rse'] for r in entry['rses']),
            'complete': entry['complete'],
            'dataset': ds,
            # the production edition and its task, or None: the s0.r0 record
            # is never shown, a matched sample without a production edition
            # says so
            'edition': production[ds.pk][0] if ds is not None and ds.pk in production else None,
            'task': production[ds.pk][1] if ds is not None and ds.pk in production else None,
        })
    # Newest Rucio update first — the standing question this page answers;
    # every column stays click-sortable.
    rows.sort(key=lambda r: r['updated'] or _dt.min, reverse=True)

    totals = {
        'datasets': len(rows),
        'files': sum(r['files'] for r in rows),
        'bytes': sum(r['bytes'] for r in rows),
        'matched': sum(1 for r in rows if r['dataset'] is not None),
    }

    # PWG triage marks, keyed by the /EVGEN/... path — the vocabulary
    # shared by the inventory DIDs and the coverage worklist paths.
    from .models import EvgenMark
    marks = {m.path: m for m in EvgenMark.objects.all()}

    def _evgen_path(did):
        did = str(did or '')
        tail = did.partition(':')[2] if ':' in did else did
        return '/' + tail.lstrip('/')

    for row in rows:
        path = _evgen_path(row['did'])
        segs = [s for s in path.split('/') if s]
        row['path'] = path
        row['cls'] = segs[1] if len(segs) > 1 else ''
        mark = marks.get(path)
        row['obsolete'] = bool(mark and mark.obsolete)
        row['mark'] = mark if row['obsolete'] else None
        row['priority'] = int(mark.priority) if mark else 0
        row['pmark'] = mark if row['priority'] else None

    # The pending intake proposals of samples nobody asked for, on their
    # rows (EPICPROD_EVGEN_INPUTS.md § From a registered sample to a
    # task): the reviewer completes requestor, target and priority there.
    try:
        from ai.models import Proposal
        pending = {p.subject_key: p for p in Proposal.objects.filter(
            action='registered_sample', status='proposed')}
    except Exception as e:                                    # noqa: BLE001
        logging.getLogger(__name__).error('evgen_inputs: registered-sample proposals unread: %s', e)
        pending = {}
    for row in rows:
        p = pending.get(row['did'])
        row['proposal'] = None
        if p is not None:
            payload = p.payload or {}
            row['proposal'] = {
                'id': p.pk, 'ref': p.ref, 'comment': p.comment,
                'campaign': payload.get('campaign', ''),
                'physics_tag': payload.get('physics_tag') or 'new',
                'pc': payload.get('pc') or '', 'events': payload.get('events'),
                'proposer': p.proposer,
                'proposed_at': p.created_at,
            }

    # Registration coverage of produced data: the convention-side EVGEN
    # path of every recorded RECO/FULL output (the payload's physics-path
    # law), diffed against the recorded inventory — a registration
    # worklist. Served as stored: a cached product the EVGEN sweep
    # refreshes as its last step (docs/CACHED_PRODUCTS.md). The page
    # never builds it, and an absent product is stated as such, never
    # rendered as an empty worklist.
    from .services import evgen_coverage_cached

    coverage = {'missing': [], 'total': 0}
    coverage_state = 'ready'
    coverage_built_at = None
    try:
        product = evgen_coverage_cached()
        if product.get('value') is None:
            coverage_state = 'building'
        else:
            coverage = product['value']
            coverage_built_at = product.get('built_at')
    except Exception as exc:  # noqa: BLE001
        logging.getLogger(__name__).error(
            'EVGEN coverage product read failed: %s', exc)
        coverage_state = 'failed'

    view = 'coverage' if request.GET.get('view') == 'coverage' \
        else 'inventory'

    # Marks attach after the cached-product read: the worklist build is
    # cacheable, the triage state is live.
    for entry in coverage['missing']:
        path = entry['evgen_path']
        segs = [s for s in path.split('/') if s]
        entry['cls'] = segs[1] if len(segs) > 1 else ''
        mark = marks.get(path)
        entry['obsolete'] = bool(mark and mark.obsolete)
        entry['mark'] = mark if entry['obsolete'] else None
        entry['priority'] = int(mark.priority) if mark else 0
        entry['pmark'] = mark if entry['priority'] else None
    # The worklist reads priority-first: the PWG's ordering is the
    # operations team's ordering; within a level, by path.
    coverage['missing'].sort(
        key=lambda e: (e['priority'] or 4, e['evgen_path']))
    # Obsolete-marked paths leave the registration worklist and its
    # count — the point of the triage; the Validity filter still
    # reaches them for review.
    coverage_missing_total = sum(
        1 for e in coverage['missing'] if not e['obsolete'])

    # Natural filters over the active view: physics class, PCS match and
    # completeness (inventory only), and validity — everything shows by
    # default, obsolete entries muted with attribution.
    from collections import Counter
    from urllib.parse import urlencode

    selected = {
        'cls': (request.GET.get('cls') or '').strip(),
        'matched': (request.GET.get('matched') or '').strip(),
        'complete': (request.GET.get('complete') or '').strip(),
        'validity': (request.GET.get('validity') or '').strip(),
        'priority': (request.GET.get('priority') or '').strip(),
        'needed': (request.GET.get('needed') or '').strip(),
        'q': (request.GET.get('q') or '').strip(),
    }
    if selected['needed'] not in ('', 'blocking', 'other'):
        selected['needed'] = ''
    if selected['validity'] not in ('', 'current', 'obsolete'):
        selected['validity'] = ''
    if selected['priority'] not in ('', '1', '2', '3', 'unset'):
        selected['priority'] = ''
    # Search: any part of the path, case-insensitive. A pasted door path
    # or root:// URL matches by its /EVGEN/ tail.
    needle = selected['q'].lower()
    if needle.find('/evgen/') > 0:
        needle = needle[needle.find('/evgen/'):]

    def _qs(**over):
        params = {}
        if view == 'coverage':
            params['view'] = 'coverage'
        for key in ('cls', 'matched', 'complete', 'validity', 'priority',
                    'needed', 'q'):
            value = over.get(key, selected[key])
            if value:
                params[key] = value
        return '?' + urlencode(params) if params else request.path

    population = rows if view != 'coverage' else coverage['missing']

    # The registrations that are actually in the way: EVGEN paths declared by a
    # production task that is waiting to run and cannot, because its input is
    # not matched. Registering these turns drafts into runnable tasks;
    # registering the rest tidies the catalogue. One pass over the waiting
    # tasks, and only for the coverage view that offers the filter.
    blocking_paths = set()
    if view == 'coverage':
        from .models import (evgen_paths_by_tags, evgen_paths_for_tags,
                             evgen_paths_for)
        # The tag map is one query and must be built ONCE: reading it through
        # the task property instead rebuilt it per task and took this page to
        # fifteen seconds.
        tag_map = evgen_paths_by_tags()
        waiting = (ProdTask.objects
                   .select_related('dataset', 'dataset__simu_tag',
                                   'dataset__reco_tag')
                   .filter(status__in=('draft', 'ready'),
                           panda_task_id__isnull=True))
        for wt in waiting:
            wds = wt.dataset
            if wds is None or not wds.simu_tag_id or not wds.reco_tag_id:
                continue
            # Generator-stage catalogue rows are not production tasks and are
            # not waiting on anything.
            if (wds.simu_tag.tag_label or '') == 's0' \
                    or (wds.reco_tag.tag_label or '') == 'r0':
                continue
            if wt.inputs:
                continue
            paths = (evgen_paths_for(wt.inputs, wt.input_source_location)
                     or evgen_paths_for_tags(wds, tag_map))
            blocking_paths.update(paths or [])
    filters = []
    cls_counts = Counter(x['cls'] for x in population if x.get('cls'))
    filters.append({
        'key': 'cls', 'label': 'Physics class', 'selected': selected['cls'],
        'all_url': _qs(cls=''),
        'options': [{'value': v, 'count': cls_counts[v], 'url': _qs(cls=v)}
                    for v in sorted(cls_counts)]})
    if view != 'coverage':
        matched_counts = Counter(
            'matched' if r['dataset'] else 'unmatched' for r in rows)
        filters.append({
            'key': 'matched', 'label': 'PCS match',
            'selected': selected['matched'], 'all_url': _qs(matched=''),
            'options': [{'value': v, 'count': matched_counts[v],
                         'url': _qs(matched=v)}
                        for v in sorted(matched_counts)]})
        complete_counts = Counter(
            'complete' if r['complete'] else 'partial' for r in rows)
        filters.append({
            'key': 'complete', 'label': 'Complete datasets',
            'selected': selected['complete'], 'all_url': _qs(complete=''),
            'options': [{'value': v, 'count': complete_counts[v],
                         'url': _qs(complete=v)}
                        for v in sorted(complete_counts)]})
    validity_counts = Counter(
        'obsolete' if x['obsolete'] else 'current' for x in population)
    filters.append({
        'key': 'validity', 'label': 'Validity',
        'selected': selected['validity'], 'all_url': _qs(validity=''),
        'options': [{'value': v, 'count': validity_counts[v],
                     'url': _qs(validity=v)}
                    for v in ('current', 'obsolete')
                    if validity_counts.get(v)]})
    priority_counts = Counter(
        str(x['priority']) if x['priority'] else 'unset' for x in population)
    filters.append({
        'key': 'priority', 'label': 'Priority',
        'selected': selected['priority'], 'all_url': _qs(priority=''),
        'options': [{'value': v, 'count': priority_counts[v],
                     'url': _qs(priority=v)}
                    for v in ('1', '2', '3', 'unset')
                    if priority_counts.get(v)]})
    if view == 'coverage':
        blocking_counts = Counter(
            'blocking' if x['evgen_path'] in blocking_paths else 'other'
            for x in population)
        filters.append({
            'key': 'needed', 'label': 'Blocking a task',
            'selected': selected['needed'], 'all_url': _qs(needed=''),
            'options': [{'value': v, 'count': blocking_counts[v],
                         'url': _qs(needed=v)}
                        for v in ('blocking', 'other')
                        if blocking_counts.get(v)]})

    def _keep(x, is_row):
        if needle and needle not in (x['path'] if is_row
                                     else x['evgen_path']).lower():
            return False
        if selected['priority'] == 'unset' and x['priority']:
            return False
        if selected['priority'] in ('1', '2', '3') \
                and str(x['priority']) != selected['priority']:
            return False
        if selected['cls'] and x['cls'] != selected['cls']:
            return False
        if selected['needed'] and not is_row:
            blocks = x['evgen_path'] in blocking_paths
            if selected['needed'] == 'blocking' and not blocks:
                return False
            if selected['needed'] == 'other' and blocks:
                return False
        if is_row:
            if selected['matched'] == 'matched' and not x['dataset']:
                return False
            if selected['matched'] == 'unmatched' and x['dataset']:
                return False
            if selected['complete'] == 'complete' and not x['complete']:
                return False
            if selected['complete'] == 'partial' and x['complete']:
                return False
        if effective_validity == 'current' and x['obsolete']:
            return False
        if effective_validity == 'obsolete' and not x['obsolete']:
            return False
        return True

    effective_validity = selected['validity']
    if view == 'coverage' and not effective_validity:
        effective_validity = 'current'
    if view != 'coverage':
        rows = [r for r in rows if _keep(r, True)]
    else:
        coverage['missing'] = [e for e in coverage['missing']
                               if _keep(e, False)]

    active_filters = [
        {'label': f['label'], 'value': f['selected']}
        for f in filters if f['selected']]
    if selected['q']:
        active_filters.append({'label': 'Search', 'value': selected['q']})

    return render(request, 'pcs/evgen_inputs.html', {
        'rows': rows, 'totals': totals, 'fetched_at': fetched_at,
        'error': error, 'view': view,
        'q': selected['q'], 'clear_q_url': _qs(q=''),
        'coverage_missing': coverage['missing'],
        'coverage_missing_total': coverage_missing_total,
        'coverage_total': coverage['total'],
        'coverage_state': coverage_state,
        'coverage_built_text': (
            coverage_built_at.astimezone(_ET).strftime('%Y-%m-%d %H:%M ET')
            if coverage_built_at else ''),
        'filters': filters,
        'active_filters': active_filters,
        'clear_all_url': ('?view=coverage' if view == 'coverage'
                          else request.path),
        'any_filter': bool(active_filters),
    })


def evgen_inputs_update(request):
    """No-JS POST fallback for the EVGEN inputs page's update button — the
    pcs_catalog_evgen_update twin, returning here. POST-only."""
    if request.method != 'POST':
        return _post_only_redirect(
            request, reverse('pcs:evgen_inputs'),
            action_label='Update EVGEN from Rucio')
    from .services import evgen_rucio_update_request, ServiceError
    user = getattr(request.user, 'username', '') or 'evgen_rucio'
    try:
        evgen_rucio_update_request(created_by=user)
    except ServiceError as e:
        messages.error(request, e.detail)
        return redirect(reverse('pcs:evgen_inputs'))
    messages.success(request,
                     'EVGEN update queued — refreshing in the background.')
    return redirect(reverse('pcs:evgen_inputs'))


def pcs_plan_withdraw_edition(request):
    """Mark or clear a withdrawn (test-only) edition from the campaign
    plan page. POST-only; a write, so login-gated."""
    from .services import ServiceError, campaign_edition_set_withdrawn

    from monitor_app.middleware import is_tunnel_request

    campaign_name = (request.POST.get('campaign')
                     or request.GET.get('campaign') or '').strip()
    url = reverse('pcs:pcs_campaign_plan') + (
        f'?campaign={campaign_name}' if campaign_name else '')
    if request.method != 'POST':
        return _post_only_redirect(request, url,
                                   action_label='Withdraw edition')
    if is_tunnel_request(request):
        logger.warning('withdraw-edition POST refused on the tunnel face '
                       '(campaign %s)', campaign_name)
        return redirect(url)
    if not request.user.is_authenticated:
        messages.error(request, 'Login required to withdraw an edition.')
        return redirect(url)
    try:
        campaign_edition_set_withdrawn(
            campaign_name, request.POST.get('edition'),
            request.POST.get('withdrawn') == 'yes',
            note=(request.POST.get('note') or '').strip(),
            changed_by=request.user.username)
    except ServiceError as e:
        messages.error(request, e.detail)
        return redirect(url)
    messages.success(request, 'Edition mark saved.')
    return redirect(url)


def _build_find_corpus():
    """Search corpus for the find-data page: every produced Rucio DID on
    the task records, every registered EVGEN dataset in the recorded
    inventory, and every convention-implied EVGEN path the inventory
    lacks. Entries carry scope/name for render-time URL building (never
    a baked path) and a lowercase match blob. Local state only — no
    Rucio call.
    """
    import json as _json
    import os as _os
    from .services import (RUCIO_SNAPSHOT_DIR, EVGEN_RUCIO_SNAPSHOT_NAME,
                           _rucio_evgen_entry, XROOTD_EPIC_BASE,
                           _extract_past_filters, _extract_evgen_did_filters)

    def _did_parts(did):
        scope, _, name = str(did).partition(':')
        return scope, name.lstrip('/')

    generator_re = re.compile(r'^[A-Za-z].*\d.*[.-]\d')

    def _augment_facets(facets, segs):
        # Fields the shared axes leave empty on these name shapes: the
        # species segment after BEAMGAS, and the generator-version
        # segment (pythia8.306-1.0, GETaLM1.0.0-1.1).
        if not facets.get('species') and 'BEAMGAS' in segs:
            i = segs.index('BEAMGAS')
            if len(segs) > i + 1:
                facets['species'] = segs[i + 1]
        facets['generator'] = next(
            (s for s in segs if generator_re.match(s)), '')
        return facets

    entries = []
    seen_dids = set()
    produced_paths = {}
    # PWG priority marks keyed by /EVGEN/ path (EPICPROD_EVGEN_INPUTS.md);
    # produced entries carry their task's resolved priority, EVGEN
    # entries the mark on their own path.
    pwg_marks = {m.path: int(m.priority)
                 for m in EvgenMark.objects.filter(priority__gt=0)}
    # Only the columns the corpus and the priority preload read: a task's
    # inputs and source location come from its dataset's metadata, the
    # tag fallback from the dataset's physics/evgen tags and sample.
    for t in annotate_pwg_priority(
            ProdTask.objects.select_related('campaign', 'dataset',
                                            'dataset__physics_config')
            .only('overrides', 'name', 'description', 'csv_file',
                  'campaign__name', 'dataset__composed_name',
                  'dataset__metadata', 'dataset__physics_tag',
                  'dataset__evgen_tag', 'dataset__sample_name',
                  'dataset__physics_config__label')):
        camp = t.campaign.name if t.campaign else ''
        for out in (t.overrides or {}).get('outputs') or []:
            did = str(out.get('did') or '')
            if not did or ':' not in did:
                continue
            scope, name = _did_parts(did)
            path = '/' + name
            produced_paths.setdefault(path, did)
            kind = str(out.get('stage') or 'output')
            blob = ' '.join([did, camp, t.composed_name or '',
                             t.description or '', kind]).lower()
            if did in seen_dids:
                continue
            seen_dids.add(did)
            segs = [s for s in name.split('/') if s]
            facets = _augment_facets(_extract_past_filters(did), segs)
            facets['version'] = (str(out.get('version') or '')
                                 or (segs[1] if len(segs) > 1 else ''))
            entries.append({
                'kind': kind,
                'did': did, 'scope': scope, 'name': name,
                'campaign': camp,
                'files': out.get('file_count'), 'bytes': out.get('bytes'),
                'facets': facets,
                'pwg_priority': t.pwg_priority,
                'pwg_resolved': bool(t.evgen_paths),
                # The configuration, for "like this one" (docs/JEV.md).
                'pc': (t.dataset.physics_config.label
                       if t.dataset and t.dataset.physics_config_id else ''),
                'blob': blob + (f' pwg priority {t.pwg_priority}'
                                if t.pwg_priority else ''),
            })

    registered_paths = set()
    try:
        with open(_os.path.join(RUCIO_SNAPSHOT_DIR,
                                EVGEN_RUCIO_SNAPSHOT_NAME)) as f:
            snap = _json.load(f)
    except (OSError, ValueError) as e:
        logging.getLogger(__name__).error(
            'find corpus: EVGEN snapshot unreadable: %s', e)
        snap = {}
    for record in snap.get('datasets') or []:
        entry = _rucio_evgen_entry(record)
        did = str(entry['did'] or '')
        if not did or ':' not in did:
            continue
        scope, name = _did_parts(did)
        registered_paths.add('/' + name)
        facets = _augment_facets(_extract_evgen_did_filters(did),
                                 [s for s in name.split('/') if s])
        facets['version'] = ''
        pwg = pwg_marks.get('/' + name, 0)
        entries.append({
            'kind': 'EVGEN',
            'did': did, 'scope': scope, 'name': name,
            'campaign': '',
            'files': entry['file_count'], 'bytes': entry['bytes'],
            'facets': facets,
            'pwg_priority': pwg, 'pwg_resolved': True,
            'blob': (did + ' evgen registered'
                     + (f' pwg priority {pwg}' if pwg else '')).lower(),
        })

    # Convention-implied EVGEN paths absent from the registered inventory
    # (the registration-coverage population): the answer for these is the
    # direct xrootd path, plus a produced dataset whose page states it.
    implied = {}
    for path, did in produced_paths.items():
        segs = [s for s in path.split('/') if s]
        if len(segs) > 3 and segs[0] in ('RECO', 'FULL'):
            epath = '/EVGEN/' + '/'.join(segs[3:])
            implied.setdefault(epath, did)
    for epath in sorted(set(implied) - registered_paths):
        reco_did = implied[epath]
        scope, name = _did_parts(reco_did)
        facets = _augment_facets(
            _extract_evgen_did_filters('epic:' + epath),
            [s for s in epath.split('/') if s])
        facets['version'] = ''
        pwg = pwg_marks.get(epath, 0)
        entries.append({
            'kind': 'EVGEN (unregistered)',
            'did': '', 'scope': scope, 'name': name,
            'campaign': '',
            'evgen_path': epath,
            'xrootd_path': XROOTD_EPIC_BASE + epath,
            'files': None, 'bytes': None,
            'facets': facets,
            'pwg_priority': pwg, 'pwg_resolved': True,
            'blob': (epath + ' ' + reco_did + ' evgen unregistered'
                     + (f' pwg priority {pwg}' if pwg else '')).lower(),
        })
    return entries


def _find_corpus():
    """The cached find corpus (empty list on build failure, error logged)."""
    from monitor_app.cached_product import get_product
    # A PWG mark change re-keys the corpus, so the badges follow at once.
    marks_stamp = EvgenMark.objects.aggregate(m=Max('priority_set_at'))['m']
    key = f"pcs_find_corpus:v7:{marks_stamp.isoformat() if marks_stamp else 'none'}"
    product = get_product(key, _build_find_corpus, ttl_seconds=900)
    return product.get('value') or []


def _find_hits(corpus, q):
    """Match a find query against the corpus: words are ANDed as
    substrings; a word prefixed with '-' excludes entries containing it."""
    tokens = q.lower().split()
    include = [t for t in tokens if not t.startswith('-')]
    exclude = [t[1:] for t in tokens if t.startswith('-') and len(t) > 1]
    return [e for e in corpus
            if all(t in e['blob'] for t in include)
            and not any(t in e['blob'] for t in exclude)]


def pc_ingest(request):
    """PC ingest: legacy submission lines pasted into one box, analyzed
    into physics configurations (identified, new, near miss, unresolved,
    unparsed) with family context per row, and accepted individually or
    in bulk. The page holds no logic: analysis and acceptance are the
    /pcs/api/ingest/ endpoints (pcs.ingest), so the page works alike on
    the internal face and through the swf-remote proxy. See
    docs/PCS_INGEST.md.
    """
    from .ingest import _definitions_by_path
    _defs, stamp = _definitions_by_path()
    # The sweep stamps the snapshot in UTC; the page shows Eastern through
    # the house filter, which treats a naive time as Eastern.
    stamp_dt = ''
    if stamp:
        try:
            from datetime import datetime as _dt, timezone as _tz
            stamp_dt = _dt.fromisoformat(stamp).replace(tzinfo=_tz.utc)
        except ValueError:
            stamp_dt = stamp
    return render(request, 'pcs/pc_ingest.html', {
        'definitions_count': len(_defs),
        'definitions_stamp': stamp_dt,
        # The house relative-time ticker takes an aware ISO stamp.
        'definitions_stamp_iso': (stamp_dt.isoformat()
                                  if hasattr(stamp_dt, 'isoformat') else ''),
    })


def _grid_cells(campaigns):
    """{campaign: {configuration: its status-grid cell}} for the named
    campaigns, from the stored grids alone
    (``status_grids.cells_by_configuration``): a campaign whose grids are
    not stored has no entry, and nothing is built here."""
    from monitor_app.models import CachedProduct
    from swf_epicprod.analytics.status_grids import PRODUCT_KEY, cells_by_configuration
    # Only the campaigns the grids page serves (those of the completion
    # record), so a link never opens another campaign's grids.
    completion = CachedProduct.objects.filter(key='prod_hub_campaign_completion').first()
    served = {e.get('campaign') for e in ((completion.value if completion else None) or [])}
    keys = {PRODUCT_KEY.format(campaign=c): c for c in campaigns if c and c in served}
    return {keys[p.key]: cells_by_configuration(p.value)
            for p in CachedProduct.objects.filter(key__in=list(keys))}


def _current_grid_cells():
    """(current campaign, {configuration: its status-grid cell}): the
    cells a page with no campaign of its own links."""
    current = (Campaign.objects.filter(lifecycle='current')
               .values_list('name', flat=True).first()) or ''
    return current, _grid_cells([current]).get(current) or {}


def find_data(request):
    """Find data: one search field over everything recorded — produced
    Rucio DIDs across all campaigns, the registered EVGEN inventory, and
    unregistered convention-implied EVGEN paths. Words are ANDed as
    substrings and '-word' excludes; a single hit redirects straight to
    its dataset page. The corpus is a cached product; the render path
    makes no Rucio call. A produced dataset's row links its
    configuration's cell on the status grids of its campaign and, where
    the cell has events delivered, the files that count is based on
    (``_grid_cells``). The Brains dialog runs on the DISpatcher
    engine over the same bar.
    """
    q = (request.GET.get('q') or '').strip()
    engine = (request.GET.get('engine') or '').strip()
    hits = None
    if q:
        corpus = []
        try:
            corpus = _find_corpus()
        except Exception as exc:  # noqa: BLE001
            logging.getLogger(__name__).error(
                'find corpus build failed: %s', exc)
            messages.error(request, f'Search index unavailable: {exc}')
        hits = _find_hits(corpus, q)
        kind_rank = {'EVGEN (unregistered)': 2}
        hits.sort(key=lambda e: (kind_rank.get(e['kind'], 1),
                                 e.get('did') or e.get('evgen_path') or ''))
        if len(hits) == 1 and hits[0]['did'] and engine != 'brains':
            return redirect(reverse('pcs:rucio_did_detail',
                                    args=[hits[0]['scope'], hits[0]['name']]))
        # The corpus entries are shared, so a hit with a cell is a copy.
        cells = _grid_cells({e['campaign'] for e in hits if e.get('pc') and e.get('campaign')})
        hits = [dict(e, grid=cells[e['campaign']][e['pc']])
                if e.get('pc') and e['pc'] in cells.get(e.get('campaign'), {}) else e
                for e in hits]
    from monitor_app.panda.constants import AI_MODEL
    family = next((f for f in ('sonnet', 'opus', 'haiku', 'fable')
                   if f in AI_MODEL.lower()), '')
    brains_id = (request.GET.get('brains') or '').strip()
    if brains_id and not _BRAINS_ID_RE.match(brains_id):
        brains_id = ''
    return render(request, 'pcs/find.html', {
        'q': q, 'hits': hits, 'engine': engine,
        'has_unregistered': bool(hits) and any(
            e['kind'] == 'EVGEN (unregistered)' for e in hits),
        'brains_model': family.capitalize() or AI_MODEL,
        'brains_id': brains_id,
    })


_BRAINS_ID_RE = re.compile(r'^brains-[a-f0-9]{12}$')


def find_jev_post(request):
    """Ask Jev for the configurations matching the find bar's words
    (docs/JEV.md, Plain-language search). POST JSON {q}; returns {key,
    answer} with the stored answer, or {key, answer: null} when the agent
    is ranking it; the page then waits for the jev_like_ready event and
    reads find_jev_result. ``grid`` carries the current campaign and its
    status-grid cells by configuration, for the answer's rows to link."""
    if request.method != 'POST':
        return JsonResponse({'error': 'POST only'}, status=405)
    try:
        body = json.loads(request.body or b'{}')
    except ValueError as e:
        return JsonResponse({'error': f'unparseable body: {e}'}, status=400)
    # Crawler-bill insurance, as for Brains: a per-session ceiling.
    rl_key = 'jev-rl:' + (request.session.session_key
                          or request.META.get('REMOTE_ADDR', 'unknown'))
    asked = cache.get(rl_key, 0)
    if asked >= 60:
        return JsonResponse({'error': 'Jev search limit reached, try again later.'},
                            status=429)
    cache.set(rl_key, asked + 1, 600)
    from .services import ServiceError, jev_like_request
    try:
        out = jev_like_request(text=str(body.get('q') or ''),
                               created_by=getattr(request.user, 'username', '') or 'web user')
    except ServiceError as e:
        return JsonResponse({'error': str(e)}, status=getattr(e, 'status', 400))
    return JsonResponse(dict(out, grid=_jev_grid(out.get('answer'))))


def _jev_grid(answer):
    """{campaign, cells} for a Jev answer's rows: the current campaign's
    status-grid cells of the configurations it ranks."""
    labels = {n.get('label') for n in ((answer or {}).get('ranked') or [])}
    if not labels:
        return {'campaign': '', 'cells': {}}
    campaign, cells = _current_grid_cells()
    return {'campaign': campaign,
            'cells': {pc: cell for pc, cell in cells.items() if pc in labels}}


def find_jev_result(request, key):
    """The stored Jev answer for a find query key, or {pending: true}."""
    from swf_epicprod import jev_like
    if not re.fullmatch(r'[0-9a-f]{16}', key or ''):
        return JsonResponse({'error': 'bad key'}, status=400)
    answer = jev_like.stored(key)
    return JsonResponse({'key': key, 'answer': answer, 'pending': answer is None,
                         'grid': _jev_grid(answer)})


def find_brains_post(request):
    """Queue one turn of a Brains dialog from the find page. POST JSON
    {conversation_id?, message}; returns {conversation_id}. The answer
    arrives via the brains_answer SSE event and the conversation GET."""
    if request.method != 'POST':
        return JsonResponse({'error': 'POST only'}, status=405)
    try:
        body = json.loads(request.body or b'{}')
    except ValueError as e:
        return JsonResponse({'error': f'unparseable body: {e}'}, status=400)
    message = str(body.get('message') or '').strip()
    if not message:
        return JsonResponse({'error': 'empty message'}, status=400)
    conversation_id = str(body.get('conversation_id') or '').strip()
    if conversation_id and not _BRAINS_ID_RE.match(conversation_id):
        return JsonResponse({'error': 'bad conversation id'}, status=400)
    if not conversation_id:
        import uuid
        conversation_id = f'brains-{uuid.uuid4().hex[:12]}'
    # Crawler-bill insurance: modest per-session ceiling on engine turns.
    rl_key = 'brains-rl:' + (request.session.session_key
                             or request.META.get('REMOTE_ADDR', 'unknown'))
    turns = cache.get(rl_key, 0)
    if turns >= 30:
        return JsonResponse(
            {'error': 'Brains turn limit reached — try again later.'},
            status=429)
    cache.set(rl_key, turns + 1, 600)
    username = (getattr(request.user, 'username', '') or 'web user')
    # Ground the engine in what the page currently shows: the applied
    # search and its kind breakdown ride into the turn's context.
    page_state = ''
    page_q = str(body.get('page_q') or '').strip()
    if page_q:
        try:
            hits = _find_hits(_find_corpus(), page_q)
            kinds = {}
            for e in hits:
                kinds[e['kind']] = kinds.get(e['kind'], 0) + 1
            breakdown = ', '.join(f'{k} {n}' for k, n in sorted(kinds.items()))
            page_state = (f"applied search '{page_q}': {len(hits)} matches"
                          + (f' ({breakdown})' if breakdown else ''))
        except Exception as exc:  # noqa: BLE001
            logging.getLogger(__name__).error(
                'brains page-state build failed: %s', exc)
    from .services import brains_query_request, ServiceError
    try:
        brains_query_request(conversation_id=conversation_id,
                             username=username, message=message,
                             page_state=page_state)
    except ServiceError as e:
        return JsonResponse({'error': e.detail}, status=e.status)
    return JsonResponse({'conversation_id': conversation_id})


def find_brains_event(request):
    """Record an applied search into a Brains dialog's durable narrative.
    POST JSON {conversation_id, q}; record-only, no LLM run."""
    if request.method != 'POST':
        return JsonResponse({'error': 'POST only'}, status=405)
    try:
        body = json.loads(request.body or b'{}')
    except ValueError as e:
        return JsonResponse({'error': f'unparseable body: {e}'}, status=400)
    conversation_id = str(body.get('conversation_id') or '').strip()
    query = str(body.get('q') or '').strip()
    if not _BRAINS_ID_RE.match(conversation_id):
        return JsonResponse({'error': 'bad conversation id'}, status=400)
    if not query:
        return JsonResponse({'error': 'empty query'}, status=400)
    username = (getattr(request.user, 'username', '') or 'web user')
    from .services import brains_event_request, ServiceError
    try:
        brains_event_request(conversation_id=conversation_id,
                             username=username, query=query)
    except ServiceError as e:
        return JsonResponse({'error': e.detail}, status=e.status)
    return JsonResponse({'ok': True})


def find_brains_conversation(request, conversation_id):
    """Serve a Brains conversation record (bot-written, web-read)."""
    if not _BRAINS_ID_RE.match(conversation_id):
        return JsonResponse({'error': 'bad conversation id'}, status=400)
    from django.conf import settings as dj_settings
    import os as _os
    path = _os.path.join(
        getattr(dj_settings, 'SWF_TMP_DIR', '/data/swf-tmp'), 'brains',
        f'{conversation_id}.json')
    try:
        with open(path) as f:
            return JsonResponse(json.load(f))
    except FileNotFoundError:
        return JsonResponse({'conversation_id': conversation_id, 'turns': []})
    except (OSError, ValueError) as e:
        logging.getLogger(__name__).error(
            'brains conversation read failed (%s): %s', path, e)
        return JsonResponse({'error': 'conversation unreadable'}, status=500)


def datasets_list(request):
    columns = [
        {'name': 'dataset_name', 'title': 'Dataset Name', 'orderable': True},
        {'name': 'physics_tag__tag_label', 'title': 'Physics', 'orderable': True},
        {'name': 'evgen_tag__tag_label', 'title': 'EvGen', 'orderable': True},
        {'name': 'simu_tag__tag_label', 'title': 'Simu', 'orderable': True},
        {'name': 'reco_tag__tag_label', 'title': 'Reco', 'orderable': True},
        {'name': 'background_tag__tag_label', 'title': 'Background', 'orderable': True},
        {'name': 'blocks', 'title': 'Blocks', 'orderable': True},
        {'name': 'created_at', 'title': 'Created', 'orderable': True},
    ]
    context = {
        'table_title': 'Datasets',
        'table_description': 'All datasets registered in PCS.',
        'ajax_url': reverse('pcs:datasets_datatable_ajax'),
        'columns': columns,
    }
    return render(request, 'pcs/datasets_list.html', context)


def datasets_datatable_ajax(request):
    col_names = [
        'dataset_name', 'physics_tag__tag_label', 'evgen_tag__tag_label',
        'simu_tag__tag_label', 'reco_tag__tag_label', 'background_tag__tag_label',
        'blocks', 'created_at',
    ]
    dt = DataTablesProcessor(request, col_names, default_order_column=7, default_order_direction='desc')

    # Only show block 1 rows (one row per logical dataset)
    qs = Dataset.objects.filter(block_num=1).select_related(
        'physics_tag', 'evgen_tag', 'simu_tag', 'reco_tag', 'background_tag'
    )

    records_total = Dataset.objects.filter(block_num=1).count()
    search_fields = ['dataset_name', 'physics_tag__tag_label', 'evgen_tag__tag_label',
                     'simu_tag__tag_label', 'reco_tag__tag_label', 'background_tag__tag_label']
    qs = dt.apply_search(qs, search_fields)
    records_filtered = qs.count()
    qs = qs.order_by(dt.get_order_by())
    page = dt.apply_pagination(qs)

    data = []
    for ds in page:
        detail_url = (f"{reverse('pcs:datasets_compose')}"
                      f"?selected={urlquote(ds.dataset_name)}")
        p_url = f"{reverse('pcs:tag_compose', args=['p'])}?selected={ds.physics_tag.tag_number}"
        e_url = f"{reverse('pcs:tag_compose', args=['e'])}?selected={ds.evgen_tag.tag_number}"
        s_url = f"{reverse('pcs:tag_compose', args=['s'])}?selected={ds.simu_tag.tag_number}"
        r_url = f"{reverse('pcs:tag_compose', args=['r'])}?selected={ds.reco_tag.tag_number}"
        # Name: the tag-composed name (build_dataset_name); the internal
        # csv_import.<hash> dataset_name is plumbing and is never shown.
        if ds.background_tag_id:
            k_url = f"{reverse('pcs:tag_compose', args=['k'])}?selected={ds.background_tag.tag_number}"
            k_cell = f'<a href="{k_url}" title="{ds.background_tag.description}">{ds.background_tag.tag_label}</a>'
        else:
            k_cell = '-'
        data.append([
            f'<a href="{detail_url}">{ds.composed_name}</a>',
            f'<a href="{p_url}" title="{ds.physics_tag.description}">{ds.physics_tag.tag_label}</a>',
            f'<a href="{e_url}" title="{ds.evgen_tag.description}">{ds.evgen_tag.tag_label}</a>',
            f'<a href="{s_url}" title="{ds.simu_tag.description}">{ds.simu_tag.tag_label}</a>',
            f'<a href="{r_url}" title="{ds.reco_tag.description}">{ds.reco_tag.tag_label}</a>',
            k_cell,
            str(ds.blocks),
            format_datetime(ds.created_at),
        ])

    return dt.create_response(data, records_total, records_filtered)


def dataset_detail(request, pk):
    dataset = get_object_or_404(
        Dataset.objects.select_related('physics_tag', 'evgen_tag', 'simu_tag', 'reco_tag'),
        pk=pk,
    )
    blocks = Dataset.objects.filter(dataset_name=dataset.dataset_name).order_by('block_num')

    # Reverse references — tasks that use this dataset and in what role.
    # Output: legacy FK or override list contains DID. Input: legacy single
    # override or list contains DID. Intermediate: list only.
    did = dataset.did
    output_tasks = (ProdTask.objects
                    .filter(Q(dataset=dataset)
                            | Q(overrides__output_dataset_dids__contains=[did]))
                    .distinct().order_by('name'))
    input_tasks = (ProdTask.objects
                   .filter(Q(overrides__input_dataset_did=did)
                           | Q(overrides__input_dataset_dids__contains=[did]))
                   .distinct().order_by('name'))
    intermediate_tasks = (ProdTask.objects
                          .filter(overrides__intermediate_dataset_dids__contains=[did])
                          .order_by('name'))

    family = services.campaign_family(dataset.detector_version)
    edition_withdrawn = (services.campaign_withdrawn_editions(family)
                         .get(dataset.detector_version) if family else None)

    context = {
        'dataset': dataset,
        'blocks': blocks,
        'output_tasks': output_tasks,
        'input_tasks': input_tasks,
        'intermediate_tasks': intermediate_tasks,
        'edition_withdrawn': edition_withdrawn,
    }
    return render(request, 'pcs/dataset_detail.html', context)


@_login_required_flash
def dataset_create(request):
    if request.method == 'POST':
        form = DatasetForm(request.POST)
        if form.is_valid():
            cd = form.cleaned_data
            ds = Dataset(
                scope=cd['scope'],
                detector_version=cd['detector_version'],
                detector_config=cd['detector_config'],
                physics_tag=cd['physics_tag'],
                evgen_tag=cd['evgen_tag'],
                simu_tag=cd['simu_tag'],
                reco_tag=cd['reco_tag'],
                background_tag=cd.get('background_tag'),
                description=cd.get('description', ''),
                metadata=cd.get('metadata') or None,
                created_by=cd['created_by'],
            )
            ds.save()
            messages.success(request, f"Dataset created: {ds.did}")
            log_epicprod_action(
                'web', 'dataset_create', subject_key=ds.composed_name or ds.dataset_name,
                username=getattr(request.user, 'username', ''),
                sublevel='normal', live_default=True)
            return redirect('pcs:dataset_detail', pk=ds.pk)
    else:
        form = DatasetForm()
    return render(request, 'pcs/dataset_create.html', {'form': form})


@_login_required_flash
def dataset_add_block(request, pk):
    if request.method != 'POST':
        return _post_only_redirect(
            request, reverse('pcs:dataset_detail', kwargs={'pk': pk}),
            action_label='Add-block')
    dataset = get_object_or_404(Dataset, pk=pk)
    new_block_num = dataset.blocks + 1
    Dataset.objects.filter(dataset_name=dataset.dataset_name).update(blocks=new_block_num)
    new_block = Dataset.objects.create(
        dataset_name=dataset.dataset_name,
        scope=dataset.scope,
        detector_version=dataset.detector_version,
        detector_config=dataset.detector_config,
        physics_tag=dataset.physics_tag,
        evgen_tag=dataset.evgen_tag,
        simu_tag=dataset.simu_tag,
        reco_tag=dataset.reco_tag,
        background_tag=dataset.background_tag,
        block_num=new_block_num,
        blocks=new_block_num,
        did=f"{dataset.scope}:{dataset.dataset_name}.b{new_block_num}",
        description=dataset.description,
        metadata=dataset.metadata,
        created_by=request.user.username if request.user.is_authenticated else 'unknown',
    )
    messages.success(request, f"Block {new_block_num} added: {new_block.did}")
    log_epicprod_action(
        'web', 'dataset_block_add', subject_key=new_block.did,
        username=getattr(request.user, 'username', ''))
    return redirect('pcs:dataset_detail', pk=dataset.pk)


# ── Production Configs ────────────────────────────────────────────

def prod_configs_compose(request):
    """Two-pane browse/create/edit UI for production configs."""
    if request.method == 'POST' and request.user.is_authenticated:
        editing_pk = request.POST.get('editing_pk')
        if editing_pk:
            instance = get_object_or_404(ProdConfig, pk=editing_pk)
            form = ProdConfigForm(request.POST, instance=instance)
        else:
            form = ProdConfigForm(request.POST)
        if form.is_valid():
            pc = form.save()
            messages.success(request, f"Config '{pc.name}' {'updated' if editing_pk else 'created'}.")
            log_epicprod_action(
                'web', 'config_edit' if editing_pk else 'config_create',
                subject_key=pc.name,
                username=getattr(request.user, 'username', ''))
            return redirect(f"{reverse('pcs:prod_configs_compose')}?selected={urlquote(pc.name)}")

    qs = ProdConfig.objects.order_by('-updated_at')
    configs_data = []
    for pc in qs:
        configs_data.append({
            'id': pc.id,
            'name': pc.name,
            'description': pc.description,
            'bg_mixing': pc.bg_mixing,
            'bg_cross_section': pc.bg_cross_section,
            'bg_evtgen_file': pc.bg_evtgen_file,
            'copy_reco': pc.copy_reco,
            'copy_full': pc.copy_full,
            'copy_log': pc.copy_log,
            'use_rucio': pc.use_rucio,
            'jug_xl_tag': pc.jug_xl_tag,
            'container_image': pc.container_image,
            'target_hours_per_job': str(pc.target_hours_per_job) if pc.target_hours_per_job else '',
            'events_per_task': pc.events_per_task,
            'panda_site': pc.panda_site,
            'panda_queue': pc.panda_queue,
            'panda_working_group': pc.panda_working_group,
            'panda_resource_type': pc.panda_resource_type,
            'rucio_rse': pc.rucio_rse,
            'rucio_replication_rules': pc.rucio_replication_rules,
            'condor_template': pc.condor_template,
            'data': pc.data or {},
            'created_by': pc.created_by,
            'created_at': pc.created_at.strftime('%Y-%m-%d %H:%M'),
            'updated_at': pc.updated_at.strftime('%Y-%m-%d %H:%M'),
        })

    context = {
        'configs_json': json.dumps(configs_data),
        'selected_item_json': json.dumps(request.GET.get('selected') or None),
        'username': request.user.username if request.user.is_authenticated else '',
        'prod_config_scout_mode_json': json.dumps(
            _prod_config_scout_mode_pref(
                request.user.username if request.user.is_authenticated else ''
            )
        ),
    }
    return render(request, 'pcs/prod_config_compose.html', context)


def prod_configs_list(request):
    columns = [
        {'name': 'name', 'title': 'Name', 'orderable': True},
        {'name': 'description', 'title': 'Description', 'orderable': True},
        {'name': 'jug_xl_tag', 'title': 'JUG_XL', 'orderable': True},
        {'name': 'target_hours_per_job', 'title': 'Hours/Job', 'orderable': True},
        {'name': 'events_per_task', 'title': 'Events/Task', 'orderable': True},
        {'name': 'created_by', 'title': 'Created By', 'orderable': True},
        {'name': 'updated_at', 'title': 'Updated', 'orderable': True},
    ]
    context = {
        'table_title': 'Production Configs',
        'table_description': 'Reusable production configuration templates for job submission.',
        'ajax_url': reverse('pcs:prod_configs_datatable_ajax'),
        'columns': columns,
    }
    return render(request, 'pcs/prod_configs_list.html', context)


def prod_configs_datatable_ajax(request):
    col_names = ['name', 'description', 'jug_xl_tag', 'target_hours_per_job',
                 'events_per_task', 'created_by', 'updated_at']
    dt = DataTablesProcessor(request, col_names, default_order_column=6, default_order_direction='desc')

    qs = ProdConfig.objects.all()
    records_total = qs.count()
    search_fields = ['name', 'description', 'created_by', 'jug_xl_tag']
    qs = dt.apply_search(qs, search_fields)
    records_filtered = qs.count()
    qs = qs.order_by(dt.get_order_by())
    page = dt.apply_pagination(qs)

    data = []
    for pc in page:
        detail_url = reverse('pcs:prod_config_detail', args=[pc.pk])
        data.append([
            f'<a href="{detail_url}">{pc.name}</a>',
            pc.description[:80] + ('...' if len(pc.description) > 80 else ''),
            pc.jug_xl_tag or '-',
            str(pc.target_hours_per_job) if pc.target_hours_per_job else '-',
            str(pc.events_per_task) if pc.events_per_task else '-',
            pc.created_by,
            format_datetime(pc.updated_at),
        ])

    return dt.create_response(data, records_total, records_filtered)


def prod_config_detail(request, pk):
    config = get_object_or_404(ProdConfig, pk=pk)
    return render(request, 'pcs/prod_config_detail.html', {'config': config})


@_login_required_flash
def prod_config_create(request):
    if request.method == 'POST':
        form = ProdConfigForm(request.POST)
        if form.is_valid():
            form.save()
            messages.success(request, f"Production config '{form.instance.name}' created.")
            log_epicprod_action(
                'web', 'config_create', subject_key=form.instance.name,
                username=getattr(request.user, 'username', ''))
            return redirect('pcs:prod_config_detail', pk=form.instance.pk)
    else:
        form = ProdConfigForm()
    return render(request, 'pcs/prod_config_form.html', {
        'form': form,
        'username': request.user.username if request.user.is_authenticated else '',
        'prod_config_scout_mode_json': json.dumps(
            _prod_config_scout_mode_pref(request.user.username)
        ),
    })


@_login_required_flash
def prod_config_edit(request, pk):
    config = get_object_or_404(ProdConfig, pk=pk)
    if request.method == 'POST':
        form = ProdConfigForm(request.POST, instance=config)
        if form.is_valid():
            form.save()
            messages.success(request, f"Production config '{config.name}' updated.")
            log_epicprod_action(
                'web', 'config_edit', subject_key=config.name,
                username=getattr(request.user, 'username', ''))
            return redirect('pcs:prod_config_detail', pk=config.pk)
    else:
        form = ProdConfigForm(instance=config)
    return render(request, 'pcs/prod_config_form.html', {
        'form': form,
        'editing': True,
        'config': config,
        'username': request.user.username if request.user.is_authenticated else '',
        'prod_config_scout_mode_json': json.dumps(
            _prod_config_scout_mode_pref(request.user.username)
        ),
    })


# ── Production Tasks ─────────────────────────────────────────────

TAG_MODELS_MAP = {'p': PhysicsTag, 'e': EvgenTag, 's': SimuTag, 'r': RecoTag, 'k': BackgroundTag}


LIFECYCLE_KEYS = ('past', 'last', 'current', 'future')


@_login_required_flash
def pcs_catalog_csv_update(request):
    """POST handler for the 'Update from CSV' button on the catalog.

    Runs the default-datasets CSV import service and redirects back to
    the catalog with a flash summary. POST-only.
    """
    if request.method != 'POST':
        return _post_only_redirect(
            request, reverse('pcs:pcs_catalog'),
            action_label='Update from CSV')
    from .services import import_default_datasets_csv, ServiceError
    try:
        summary = import_default_datasets_csv(
            created_by=getattr(request.user, 'username', '') or 'csv_import',
        )
    except (ServiceError, FileNotFoundError, OSError) as e:
        messages.error(request, f'CSV import failed: {e}')
        return redirect(reverse('pcs:pcs_catalog'))
    msg = (f'CSV import: {summary["created"]} new, '
           f'{summary["updated"]} updated, '
           f'{summary["requests_created"]} new / '
           f'{summary["requests_updated"]} updated requests, '
           f'{len(summary["errors"])} errors '
           f'(of {summary["rows"]} rows)')
    if summary['errors']:
        messages.warning(request, msg)
    else:
        messages.success(request, msg)
    return redirect(reverse('pcs:pcs_catalog'))


@_login_required_flash
def pcs_catalog_set_current(request):
    """POST handler for the 'Make current' button.

    Renames the existing PCS lifecycle='current' Campaign to whatever
    target the operator selected on the banner. AI never auto-flips
    this — humans switch.
    """
    if request.method != 'POST':
        return _post_only_redirect(
            request, reverse('pcs:pcs_catalog'),
            action_label='Make current')
    target = (request.POST.get('name') or '').strip()
    from .services import (rename_pcs_current_campaign,
                           import_jlab_rucio_current_snapshot, ServiceError)
    try:
        result = rename_pcs_current_campaign(
            target,
            created_by=getattr(request.user, 'username', '') or 'operator',
        )
    except ServiceError as e:
        messages.error(request, f'Switch failed: {e}')
        return redirect(reverse('pcs:pcs_catalog'))
    if not result.get('changed'):
        messages.info(request, f"PCS current campaign already {target}.")
        return redirect(reverse('pcs:pcs_catalog'))
    log_epicprod_action(
        'web', 'campaign_set_current',
        subject_type='campaign', subject_key=result['name'],
        username=getattr(request.user, 'username', '') or 'operator',
        sublevel='high', live_default=True, previous=result.get('old_name', ''))
    # Pull the snapshot for the new current as part of the same click —
    # operator already consented by clicking 'Make current'; no point
    # making them hunt for 'Update from Rucio' next.
    try:
        snap = import_jlab_rucio_current_snapshot(
            created_by=getattr(request.user, 'username', '') or 'operator',
        )
        counts = ', '.join(f'{k}={v}' for k, v in snap['paths'].items())
        messages.success(
            request,
            f"PCS current: {result['old_name']} -> {result['name']}. "
            f"Snapshot pulled: {counts}. {len(snap['errors'])} errors.")
    except (ServiceError, OSError) as e:
        messages.warning(
            request,
            f"PCS current renamed to {result['name']} but snapshot pull "
            f"failed: {e}. Click 'Update from Rucio' to retry.")
    return redirect(reverse('pcs:pcs_catalog'))


@_login_required_flash
def pcs_catalog_set_last(request):
    """POST handler for 'Make last' button (Last tab selector).

    Sets the PCS lifecycle='last' Campaign to the named release and
    pulls its Rucio snapshot in the same click.
    """
    if request.method != 'POST':
        return _post_only_redirect(
            request, reverse('pcs:pcs_catalog') + '?lifecycle=last',
            action_label='Make last')
    target = (request.POST.get('name') or '').strip()
    from .services import (set_pcs_campaign_lifecycle,
                           import_jlab_rucio_current_snapshot, ServiceError)
    try:
        result = set_pcs_campaign_lifecycle(
            target, 'last',
            created_by=getattr(request.user, 'username', '') or 'operator')
    except ServiceError as e:
        messages.error(request, f'Make last failed: {e}')
        return redirect(reverse('pcs:pcs_catalog') + '?lifecycle=last')
    log_epicprod_action(
        'web', 'campaign_set_last',
        subject_type='campaign', subject_key=result['name'],
        username=getattr(request.user, 'username', '') or 'operator',
        sublevel='high', live_default=True)
    try:
        snap = import_jlab_rucio_current_snapshot(
            campaign_name=target,
            created_by=getattr(request.user, 'username', '') or 'operator')
        counts = ', '.join(f'{k}={v}' for k, v in snap['paths'].items())
        messages.success(
            request,
            f"PCS last set to {result['name']}. Snapshot: {counts}.")
    except (ServiceError, OSError) as e:
        messages.warning(
            request,
            f"PCS last set to {result['name']} but snapshot pull failed: {e}")
    return redirect(reverse('pcs:pcs_catalog') + '?lifecycle=last')


@_login_required_flash
def pcs_catalog_rucio_update(request):
    """No-JS POST fallback for the catalog 'Update from Rucio' button.

    The button's JavaScript posts to the /pcs/api/ endpoint (the external-safe
    trigger that survives the swf-remote proxy — see docs/EPICPROD_OPS_AGENT.md);
    this page-view handles the no-JavaScript case only and is reachable on the
    internal face. Both publish the same rucio_snapshot_update via
    services.rucio_snapshot_update_request. POST-only.
    See docs/EPICPROD_DATA_LINEAGE.md, docs/EPICPROD_OPS_AGENT.md.
    """
    if request.method != 'POST':
        return _post_only_redirect(
            request, reverse('pcs:pcs_catalog'),
            action_label='Update from Rucio')
    # Return to the tab the button lives on (last or producing) — the
    # URL is rebuilt server-side from the posted fields, never echoed.
    back = reverse('pcs:pcs_catalog')
    lifecycle = (request.POST.get('lifecycle') or '').strip()
    campaign = (request.POST.get('campaign') or '').strip()
    if lifecycle == 'producing' and campaign:
        back += f'?lifecycle=producing&campaign={campaign}'
    elif lifecycle == 'last':
        back += '?lifecycle=last'
    from .services import rucio_snapshot_update_request, ServiceError
    user = getattr(request.user, 'username', '') or 'rucio_snapshot'
    try:
        rucio_snapshot_update_request(created_by=user)
    except ServiceError as e:
        messages.error(request, e.detail)
        return redirect(back)
    messages.success(request, 'Rucio update queued — refreshing in the background.')
    return redirect(back)


@_login_required_flash
def pcs_catalog_evgen_update(request):
    """No-JS POST fallback for the catalog 'Update EVGEN from Rucio' button.

    The button's JavaScript posts to the /pcs/api/ endpoint (the external-safe
    trigger); this page-view handles the no-JavaScript case on the internal
    face. Both publish the same evgen_rucio_update via
    services.evgen_rucio_update_request. POST-only.
    See docs/EPICPROD_EVGEN_INPUTS.md, docs/EPICPROD_OPS_AGENT.md.
    """
    if request.method != 'POST':
        return _post_only_redirect(
            request, reverse('pcs:pcs_catalog'),
            action_label='Update EVGEN from Rucio')
    from .services import evgen_rucio_update_request, ServiceError
    user = getattr(request.user, 'username', '') or 'evgen_rucio'
    try:
        evgen_rucio_update_request(created_by=user)
    except ServiceError as e:
        messages.error(request, e.detail)
        return redirect(reverse('pcs:pcs_catalog'))
    messages.success(request, 'EVGEN update queued — refreshing in the background.')
    return redirect(reverse('pcs:pcs_catalog'))


@_login_required_flash
def pcs_catalog_questionnaire_match_update(request):
    """No-JS fallback for the catalog questionnaire-match cache button.

    The JavaScript path posts to /pcs/api/ and waits for the prod-ops
    questionnaire_match_ready event. This page-view only queues the same
    background agent work when JavaScript is unavailable.
    """
    if request.method != 'POST':
        return _post_only_redirect(
            request, reverse('pcs:pcs_catalog'),
            action_label='Update questionnaire matches')
    from .services import questionnaire_match_update_request, ServiceError
    user = getattr(request.user, 'username', '') or 'questionnaire_match'
    try:
        questionnaire_match_update_request(created_by=user)
    except ServiceError as e:
        messages.error(request, e.detail)
        return redirect(reverse('pcs:pcs_catalog'))
    messages.success(
        request,
        'Questionnaire match update queued — refreshing in the background.')
    return redirect(reverse('pcs:pcs_catalog'))


@_login_required_flash
def pcs_catalog_progress_refresh(request):
    """Refresh the cached current-campaign progress snapshot.

    This is intentionally a manual refresh path. The catalog page reads the
    cached snapshot from Campaign.data and does not query Rucio or scan PanDA on
    every page load.
    """
    target_url = reverse('pcs:pcs_catalog') + '?lifecycle=current&view=progress'
    if request.method != 'POST':
        return _post_only_redirect(
            request, target_url,
            action_label='Refresh progress')
    from .services import campaign_progress_refresh_request, ServiceError
    user = getattr(request.user, 'username', '') or 'progress_refresh'
    try:
        campaign_progress_refresh_request(created_by=user)
    except ServiceError as e:
        messages.error(request, e.detail)
        return redirect(target_url)
    messages.success(request, 'Progress refresh queued — updating in the background.')
    return redirect(target_url)


@_login_required_flash
def pcs_catalog_cache_refresh(request):
    """Manually rebuild cached current-campaign catalog/progress table HTML."""
    if request.method != 'POST':
        return _post_only_redirect(
            request, reverse('pcs:pcs_catalog'),
            action_label='Refresh catalog table')
    view = (request.POST.get('view') or 'catalog').strip()
    if view not in ('catalog', 'progress'):
        view = 'catalog'
    target_url = reverse('pcs:pcs_catalog') + '?lifecycle=current'
    if view == 'progress':
        target_url += '&view=progress'
    campaign = Campaign.objects.filter(lifecycle='current').order_by('name').first()
    if campaign is None:
        messages.error(request, 'No current campaign is available.')
        return redirect(target_url)
    progress_snapshot = None
    if view == 'progress':
        from .services import load_campaign_progress_snapshot
        progress_snapshot = load_campaign_progress_snapshot(campaign)
    rebuild_current_task_list_html_cache(
        campaign, view, progress_snapshot=progress_snapshot)
    return redirect(target_url)


def rucio_did_detail(request, scope, name):
    """Self-hosted Rucio DID detail — a live, read-only browser for any DID,
    since ePIC has no public Rucio webui. GET page-view → external-safe through
    the swf-remote proxy (no write, no redirect, no agent credential; reads use
    the public eicread userpass). Generic over DID type — input EVGEN and output
    RECO render identically; only the links into it differ. The file list loads
    on demand (rucio_did_files). A back-link to associated ProdTasks is a planned
    phase-1.5 add (reverse lookup over overrides['outputs'] / input DIDs).
    See docs/EPICPROD_DATA_LINEAGE.md."""
    from .services import fetch_jlab_rucio_did, ServiceError
    norm = '/' + name.lstrip('/')
    ctx = {'scope': scope, 'name': norm, 'name_url': norm.lstrip('/'),
           'did': f'{scope}:{norm}'}
    try:
        ctx['r'] = fetch_jlab_rucio_did(scope, norm)
    except ServiceError as e:
        ctx['error'] = e.detail
        return render(request, 'pcs/rucio_did_detail.html', ctx, status=e.status)
    # Provenance panel (docs/EPICPROD_DATA_LINEAGE.md): recorded and
    # convention-resolved links between produced data and EVGEN inputs.
    # This page is the live Rucio browser, so its one extra existence
    # check rides the same read; a failure shows in the panel, never
    # kills the page.
    from .services import data_provenance
    try:
        ctx['prov'] = data_provenance(f'{scope}:{norm}')
    except ServiceError as e:
        ctx['prov_error'] = e.detail
    return render(request, 'pcs/rucio_did_detail.html', ctx)


def rucio_did_files(request, scope, name):
    """On-demand JSON file list for the DID detail page (can be thousands)."""
    from .services import fetch_jlab_rucio_did_files, ServiceError
    if not request.user.is_authenticated:
        return JsonResponse({'error': 'Login required'}, status=403)
    try:
        files = fetch_jlab_rucio_did_files(scope, name)
    except ServiceError as e:
        return JsonResponse({'error': e.detail}, status=e.status)
    return JsonResponse({'files': files, 'count': len(files)})


def pcs_config_detail(request, label):
    """The physics-configuration page: identity (read-only — identity
    flows only through composition), associations (requestors, edited
    here with the required comment), editions across campaigns, and
    anchored requests. The PC's home; the plan and physics lists link
    into it."""
    from .physics_config import physics_config_key

    config = get_object_or_404(PhysicsConfig, label=label)
    editions = list(
        Dataset.objects.filter(physics_config=config)
        .select_related('campaign', 'simu_tag', 'reco_tag')
        .order_by('-composed_name', 'block_num', 'pk')
        .distinct('composed_name'))
    projection = services.pc_request_projection(editions)
    requests_seen = {}
    for reqs in projection.values():
        for req in reqs:
            requests_seen[req.pk] = req
    known_labels = sorted({
        value for values in PhysicsConfig.objects.exclude(requestors=[])
        .values_list('requestors', flat=True) for value in values})
    history = list(reversed(
        ((config.metadata or {}).get('requestors') or {})
        .get('history') or []))[:10]
    return render(request, 'pcs/config_detail.html', {
        'config': config,
        'editions': editions,
        'requests': sorted(requests_seen.values(), key=lambda r: r.pk),
        'known_labels': known_labels,
        'history': history,
        'neighbors': _config_neighbors(config.label),
    })


def _config_neighbors(label):
    """Configurations like this one, as the agent last ranked them with
    Jev (docs/JEV.md, Neighbours): read from the stored product, never
    computed here. None when this configuration has not been ranked."""
    from swf_epicprod import config_neighbors as cn
    from swf_epicprod.jev import CITATION
    entry = (cn.stored().get('computed') or {}).get(label)
    if not entry:
        return {'rows': [], 'citation': CITATION}
    levels = cn.SHORT_LEVELS
    labels = [n['label'] for n in entry.get('neighbors') or []]
    configs = {pc.label: pc for pc in PhysicsConfig.objects.filter(label__in=labels)
               .select_related('physics_tag')}
    rows = []
    for n in entry.get('neighbors') or []:
        pc = configs.get(n['label'])
        if pc is None:
            continue
        rows.append({'label': n['label'], 'text': cn.config_text(pc),
                     'level': levels[n['level']] if 0 <= n['level'] < len(levels) else '',
                     'score': n['score'], 'confidence': n['confidence'],
                     'duplicate': n['level'] == len(levels) - 1})
    return {'rows': rows, 'at': entry.get('at'), 'citation': CITATION}


def _plan_embed_pc_prefixes(campaign):
    """The curve-id prefixes of the campaign's per-configuration
    delivery curves; the id's remainder is the configuration label.
    The plan filter narrows the delivery map by these, on the server
    for the first render and in the browser on every click."""
    tag = campaign.name.replace('.', '_')
    return [f'{p}{tag}_' for p in ('dlvq_', 'dlvqf_', 'dlvpc_', 'dlvpcf_')]


def _plan_delivery_embed(campaign, state):
    """The campaign's last-7-day arrivals quilt and accrued-files stack
    for the plan page (CAMPAIGN_DELIVERY.md surface 1): the factorized
    snapper embed as a cached product, built unfiltered from the
    delivery component's snaps. The plan filter narrows it in the
    browser: the context carries the first render's hidden curves and
    the click-through's query fragment, and the page script updates
    both on each click through the embed's hooks. None when nothing is
    in the window or the build fails (failure is logged, never fatal to
    the plan page)."""
    import logging
    from datetime import timedelta
    from urllib.parse import quote, urlencode

    from django.utils import timezone as dj_timezone

    from monitor_app.cached_product import get_product
    from snapper_ai.embed import embed_context

    def build():
        now = dj_timezone.now()
        ctx = embed_context(
            'epicprod', now - timedelta(days=7), now,
            families=(
                f'Arrivals {campaign.name} files',
                # The registered physics-category rollup — the same
                # stacked cumulative the campaign view shows, one band
                # per category.
                f'Cumulative {campaign.name} files category',
            ),
            snap_components=('delivery',))
        if ctx.get('error'):
            raise RuntimeError(ctx['error'])
        for panel in ctx['data']['panels']:
            if str(panel.get('name', '')).startswith('Arrivals'):
                panel['empty_note'] = 'No arrivals in this window'
            elif str(panel.get('name', '')).startswith('Cumulative'):
                panel['empty_note'] = 'No accrued files in this window'
        ctx['report_focus_slug'] = 'campaign'
        ctx['report_query'] += f'&campaign={quote(campaign.name)}'
        ctx['panel_px'] = 220
        return ctx

    try:
        product = get_product(
            f'snapper_embed:v4:pcs_plan:{campaign.name}', build,
            ttl_seconds=300)
    except Exception as exc:  # noqa: BLE001
        logging.getLogger(__name__).error(
            'plan delivery embed failed for %s: %s', campaign.name, exc)
        return None
    ctx = product.get('value')
    if not ctx or not ctx.get('has_points'):
        return None
    echo = state.get('filter_echo') or {}
    ctx['report_query_extra'] = urlencode(echo) if echo else ''
    if echo:
        # The first render's hidden curves, by the rule the page script
        # applies on every click (the value is deserialized fresh per
        # request, so in-place is safe). The category rollup cannot be
        # sliced per configuration, so under a selection it is hidden.
        pc_set = {r['pc_label'] for r in state['rows'] if r['pc_label']}
        prefixes = _plan_embed_pc_prefixes(campaign)

        def keep(curve_id):
            for prefix in prefixes:
                if curve_id.startswith(prefix):
                    return curve_id[len(prefix):] in pc_set
            return False

        ctx['data']['hidden_ids'] = [curve_id for curve_id in ctx['data']['curves']
                                     if not keep(curve_id)]
    return ctx


PLAN_STATUS_SLUGS = (('complete', 'complete'),
                     ('below-target', 'below target'),
                     ('not-started', 'not started'),
                     ('no-target', 'no target'))

# The plan's filter parameters — the vocabulary the plan page, its
# snapper embed, and the campaign Time history filter carry-through all
# share. The filter state rides `f` (monitor_app.inclusive_filter: the
# selections as facet:value pairs, the shown rows their union, or their
# intersection under `match=all`) and `n` (the frame every row must
# carry); the rest are the former one-per-facet parameters, still read
# from old links.
PLAN_FILTER_PARAMS = ('f', 'match', 'n', 'requestor', 'process', 'generator',
                      'beam', 'q2', 'sample', 'nev', 'priority', 'status',
                      'dispo', 'astate')

# Reader-facing wording for the campaign-plan recommendation values
# (the internal identifiers stay stable in payloads and the executor).
CAMPAIGN_PLAN_DISPO_LABELS = {
    'include': 'include',
    'defer': 'defer',
    'retire': 'retire',
}


# The plan's former one-parameter-per-facet URL vocabulary, read as
# selections so old links keep working (monitor_app.inclusive_filter).
PLAN_LEGACY_PARAMS = {key: key for key in PLAN_FILTER_PARAMS if key not in ('f', 'match', 'n')}


def _plan_facets(assembly=False, has_completion=True):
    """The plan's filter axes as inclusive-filter facets. Priority and
    Status exist only where the completion record covers the campaign;
    Disposition and State only on the assembly view."""
    from monitor_app.inclusive_filter import Facet

    slug_of = {label: slug for slug, label in PLAN_STATUS_SLUGS}
    label_of = dict(PLAN_STATUS_SLUGS)
    facets = [
        # Requestor is multi-membership: a row carries each of its labels;
        # a row with none carries 'Unassigned'.
        Facet('requestor', 'Requestor',
              lambda r: r['requestors'] or ['Unassigned']),
        Facet('process', 'Process', lambda r: r['process']),
        Facet('generator', 'Generator', lambda r: r['generator']),
        Facet('beam', 'Beam', lambda r: r['beam']),
        Facet('q2', 'Q²', lambda r: r['q2']),
        Facet('sample', 'Sample', lambda r: r['sample']),
        Facet('nev', 'Target events',
              lambda r: ('specified' if r['expected_events'] is not None
                         else 'unspecified'),
              order=['specified', 'unspecified']),
    ]
    if has_completion:
        facets.append(Facet(
            'priority', 'Priority',
            lambda r: (str(r['priority']) if r['priority'] is not None
                       else 'none'),
            order=lambda v: (v == 'none', int(v) if v.isdigit() else 0)))
        if not assembly:
            facets.append(Facet(
                'status', 'Status',
                lambda r: slug_of.get(r['status']),
                display=lambda v: label_of.get(v, v),
                order=[slug for slug, _label in PLAN_STATUS_SLUGS]))
    if assembly:
        facets.append(Facet(
            'dispo', 'Disposition', lambda r: r['disposition'],
            display=lambda v: CAMPAIGN_PLAN_DISPO_LABELS.get(v, v),
            order=list(CAMPAIGN_PLAN_DISPO_LABELS)))
        facets.append(Facet(
            'astate', 'State', lambda r: r['state'],
            display=lambda v: 'applied' if v == 'approved' else v,
            order=['proposed', 'approved', 'denied']))
    return facets


def _plan_filter(query):
    """The plan's inclusive filter over ``query`` (a QueryDict or a plain
    mapping): the shown rows match any selected value, or every one
    under ``match=all``."""
    from monitor_app.inclusive_filter import InclusiveFilter

    return InclusiveFilter(query, legacy=PLAN_LEGACY_PARAMS, noun='configurations')


def _campaign_plan_state(campaign, query, pc_view):
    """Rows and filter state of the campaign plan — the single source
    for the plan page and the snapper campaign-view filter
    carry-through. Builds the per-head rows with the completion join,
    collapses to one row per PC when ``pc_view``, applies every plan
    filter in ``query`` (a plain mapping), and names the active
    filters."""
    heads = []
    requested = {}
    request_ids = {}
    if campaign is not None:
        heads = list(
            Dataset.objects.filter(campaign=campaign)
            .select_related('physics_tag', 'evgen_tag', 'background_tag',
                            'physics_config')
            .order_by('composed_name', 'block_num', 'pk')
            .distinct('composed_name'))
        # Requested-tier fallback via the PC-request anchor (the
        # CAMPAIGN_DELIVERY.md denominator chain: included -> requested
        # -> absent). Several requests can anchor to one configuration;
        # the largest single ask stands in, never a sum of possible
        # duplicates.
        projection = services.pc_request_projection(heads)
        for name, reqs in projection.items():
            values = [r.nevents for r in reqs if r.nevents]
            if values:
                requested[name] = max(values)
            # The requests whose priority the row's priority is the best
            # of; the row's priority control writes them.
            request_ids[name] = [r.pk for r in reqs]

    # Completion join (CAMPAIGN_DELIVERY.md, Completion): per-PC rows
    # from the shared campaign-completion cached product — the panel's
    # source, never a build in the request path. Empty for campaigns
    # outside the product (future, not yet producing).
    completion_by_pc = {}
    if campaign is not None:
        from monitor_app.cached_product import get_product
        from swf_epicprod.analytics.completion import completion_product_value
        product = get_product('prod_hub_campaign_completion',
                              completion_product_value, ttl_seconds=600)
        entry = next((e for e in (product['value'] or [])
                      if e.get('campaign') == campaign.name), None)
        if entry:
            completion_by_pc = {r['pc']: r for r in (entry.get('pcs') or [])}

    gen_case = _generator_display_case()
    withdrawn_marks = (services.campaign_withdrawn_editions(campaign.name)
                       if campaign is not None else {})
    task_by_pc = _campaign_task_by_pc(campaign)
    task_by_edition = _campaign_task_by_edition(campaign)
    task_priorities = _campaign_task_priorities(campaign)
    rows = []
    for head in heads:
        params = (head.physics_tag.parameters or {}) if head.physics_tag_id \
            else {}
        evgen_params = (head.evgen_tag.parameters or {}) if head.evgen_tag_id \
            else {}
        generator = evgen_params.get('generator', '')
        generator = gen_case.get(generator, generator)
        version = evgen_params.get('generator_version', '')
        be = str(params.get('beam_energy_electron', '') or '')
        bh = str(params.get('beam_energy_hadron', '') or '')
        if be.upper() == 'N/A':
            be = ''
        if bh.upper() == 'N/A':
            bh = ''
        other_settings = services.physics_other_settings(params)
        comp = (completion_by_pc.get(head.physics_config.label)
                if head.physics_config_id else None) or {}
        row_requests = request_ids.get(head.composed_name, [])
        own = (task_priorities.get(head.physics_config.label)
               if head.physics_config_id else None) or {}
        rows.append({
            # The best anchored request's priority; with no request, the
            # configuration's tasks' own (what their submission reads).
            'priority': comp.get('priority') if row_requests else own.get('priority'),
            'task_ids': [] if row_requests else own.get('ids', []),
            'delivered_events': comp.get('delivered_events'),
            # The per-edition split, shown when delivery is spread across
            # editions or a withdrawn edition holds a share.
            'delivered_split': [
                e for e in (comp.get('delivered_editions') or [])
            ] if (len(comp.get('delivered_editions') or []) > 1
                  or any(e.get('withdrawn')
                         for e in (comp.get('delivered_editions') or []))) else [],
            'completion_pct': (round(100 * comp['completion'])
                               if comp.get('completion') is not None
                               else None),
            'status': comp.get('status', ''),
            'name': head.composed_name,
            # An EVGEN-stage record (s0.r0) never represents its
            # configuration when a production edition exists.
            'evgen_stage': head.stage == 'evgen',
            'physics': head.physics_tag.tag_label if head.physics_tag_id
                       else '',
            'process': params.get('process', ''),
            # Every identity setting of the physics tag without a column
            # of its own (the coating, a channel, a gun's particle), so
            # two tags of one process, beams and Q2 read apart.
            'settings': ', '.join(v for _, v in other_settings),
            'settings_title': '; '.join(f'{k}: {v}' for k, v in other_settings),
            'beam': f'{be}x{bh}' if be and bh else (be or bh),
            'q2': params.get('q2_range', ''),
            # A generator recorded as unrecorded carries an unrecorded
            # version too; the row says it once.
            'generator': (' '.join(p for p in (generator, version) if p)
                          if version != generator else generator),
            'sample': head.sample_name,
            'pc_label': (head.physics_config.label
                         if head.physics_config_id else ''),
            # A background tag is part of the configuration's identity
            # (PCS.md, Datasets): the row names it, so a background-mixed
            # sample reads apart from its unmixed sibling.
            'background': (head.background_tag.tag_label
                           if head.background_tag_id else ''),
            'background_title': (head.background_tag.description
                                  if head.background_tag_id else ''),
            'task': (task_by_edition.get(head.composed_name)
                     or (task_by_pc.get(head.physics_config.label)
                         if head.physics_config_id else None)),
            'requestors': (list(head.physics_config.requestors or [])
                           if head.physics_config_id else []),
            'propagation': head.propagation,
            'expected_events': head.expected_events,
            'expected_source': head.expected_events_source,
            'requested_events': requested.get(head.composed_name),
            'request_ids': request_ids.get(head.composed_name, []),
            'edition': head.detector_version,
            'withdrawn': head.detector_version in withdrawn_marks,
        })
    if str(query.get('user_view') or '') == '1':
        # The user view shows each configuration once, as its newest
        # edition with a task of its own (USER_VIEW.md, Pages): a
        # production edition over an EVGEN-stage record, a current one
        # over a withdrawn one, one with its own task over one without,
        # then the newest release. Heads without a configuration are
        # left out, as in the per-configuration view.
        def _release(edition):
            parts = str(edition or '').split('.')
            return tuple(int(p) for p in parts) if all(p.isdigit() for p in parts) else ()

        newest = {}
        for r in rows:
            label = r['pc_label']
            if not label:
                continue
            rank = (not r['evgen_stage'], not r['withdrawn'],
                    r['name'] in task_by_edition, _release(r['edition']))
            keep = newest.get(label)
            if keep is None or rank > keep[0]:
                newest[label] = (rank, r)
        rows = [r for _rank, r in newest.values()]

    if pc_view:
        # One row per physics configuration — the completion table the
        # home panel's counts link into. The representative edition is
        # a production edition over an EVGEN-stage record, then the
        # first head carrying a target, else the first head (the
        # pc_targets rule); heads without a configuration are outside
        # the completion record and are not shown in this view.
        by_pc = {}
        for r in rows:
            label = r['pc_label']
            if not label:
                continue
            keep = by_pc.get(label)
            if keep is not None and keep['evgen_stage'] != r['evgen_stage']:
                if keep['evgen_stage']:
                    by_pc[label] = r
                continue
            if (keep is None
                    or (keep['withdrawn'] and not r['withdrawn'])
                    or (keep['withdrawn'] == r['withdrawn']
                        and keep['expected_events'] is None
                        and r['expected_events'] is not None)):
                by_pc[label] = r
        rows = list(by_pc.values())
        # The row opens the configuration's current work, its newest task
        # that is not a past-output record, wherever its edition sits; the
        # representative edition above carries the target and the
        # delivery. Without this a configuration continued on a patched
        # release (lAger 3.6.1, 26.07.1 delivered, 26.07.3 composed) opened
        # the delivered task and the new one was unreachable from the plan.
        live = _campaign_live_task_by_pc(campaign)
        for r in rows:
            r['task'] = live.get(r['pc_label']) or r['task']

    # Default order: the physics configuration's number, the table's
    # first column, so the page opens sorted by what it lists and the
    # table's own sort arrow says so.
    def _label_number(label):
        digits = ''.join(ch for ch in (label or '') if ch.isdigit())
        return int(digits) if digits else 0

    rows.sort(key=lambda r: (_label_number(r['pc_label']),
                             _label_number(r['physics']), r['sample']))

    rows_all = rows
    facets = _plan_facets(has_completion=bool(completion_by_pc))
    flt = _plan_filter(query)
    rows = flt.apply(rows_all, facets)

    # The named active filters (the page's filter statement and the
    # Time-history carry-through statement) and their parameter echo
    # (the query fragment that reproduces this slice).
    return {'rows_all': rows_all, 'rows': rows,
            'facets': facets, 'filter': flt,
            'active_filters': flt.active_filters(facets),
            'filter_echo': flt.echo,
            'has_completion': bool(completion_by_pc)}


def campaign_plan_pc_filter(campaign_name, query):
    """The snapper campaign view's filter carry-through: resolve the
    plan filter parameters in ``query`` against ``campaign_name`` and
    return ``(active_filters, pc label set)`` — or ``(None, None)``
    when no plan filter is active or the campaign is unknown."""
    if not _plan_filter(query).active:
        return None, None
    campaign = Campaign.objects.filter(name=campaign_name).first()
    if campaign is None:
        return None, None
    state = _campaign_plan_state(campaign, query, pc_view=True)
    if not state['active_filters']:
        return None, None
    return (state['active_filters'],
            {r['pc_label'] for r in state['rows'] if r['pc_label']})


def _campaign_task_priorities(campaign):
    """{pc label: {'ids': [task pk, ...], 'priority': best own level or
    None}} over the campaign's tasks: the priority of a configuration no
    request is anchored to is its tasks' own (submission reads a task's
    own value first; commands.prodtask_priority_level)."""
    out = {}
    if campaign is None:
        return out
    rows = (ProdTask.objects.filter(campaign=campaign,
                                    dataset__physics_config__isnull=False)
            .values_list('pk', 'priority', 'dataset__physics_config__label')
            .order_by('pk'))
    for pk, priority, label in rows:
        entry = out.setdefault(label, {'ids': [], 'priority': None})
        entry['ids'].append(pk)
        if priority in (1, 2, 3) and (entry['priority'] is None or priority < entry['priority']):
            entry['priority'] = priority
    return out


def _campaign_task_by_pc(campaign):
    """The campaign's task per physics configuration, by composed name:
    the thing to open from a plan row, since a configuration in the plan
    is worked on through its task on the compose page, not through the
    configuration's own page. One task per configuration is the rule;
    where several exist the first by pk stands in."""
    out = {}
    if campaign is None:
        return out
    rows = (ProdTask.objects.filter(campaign=campaign,
                                    dataset__physics_config__isnull=False)
            .select_related('dataset', 'dataset__physics_config')
            .order_by('pk'))
    for t in rows:
        out.setdefault(t.dataset.physics_config.label, t.composed_name)
    return out


def _campaign_live_task_by_pc(campaign):
    """The campaign's newest task per physics configuration that is not a
    past-output record, by composed name: the configuration's current
    work, which the plan row opens."""
    out = {}
    if campaign is None:
        return out
    rows = (ProdTask.objects.filter(campaign=campaign,
                                    dataset__physics_config__isnull=False)
            .exclude(status='past_output')
            .select_related('dataset', 'dataset__physics_config')
            .order_by('pk'))
    for t in rows:
        out[t.dataset.physics_config.label] = t.composed_name
    return out


def _campaign_task_by_edition(campaign):
    """The campaign's task per edition, by the edition's composed name:
    a plan row opens its own edition's task, so an edition made for a
    patched release opens its own task, not the configuration's first.
    Past-output records are not tasks to work on and are left out; such
    a row falls back to its configuration's task."""
    out = {}
    if campaign is None:
        return out
    rows = (ProdTask.objects.filter(campaign=campaign,
                                    dataset__isnull=False)
            .exclude(status='past_output')
            .select_related('dataset')
            .order_by('pk'))
    for t in rows:
        out.setdefault(t.dataset.composed_name, t.composed_name)
    return out


def _campaign_assembly_context(campaign):
    """The assembly (proposal-build) context for a future campaign with
    no editions (CONTINUOUS_PRODUCTION.md, Campaign assembly): the
    union of pending campaign-plan proposals and approved plan entries,
    one row per physics configuration. None when neither exists."""
    from ai.models import Proposal

    plan = services.campaign_plan_get(campaign.name)
    pending = {row.subject_key: row for row in Proposal.objects.filter(
        action='campaign_plan', counterpart_key=campaign.name,
        status='proposed')}
    # The latest executed proposal per configuration backs the in-place
    # Undo on approved rows.
    executed = {}
    for prow in Proposal.objects.filter(
            action='campaign_plan', counterpart_key=campaign.name,
            status='executed').order_by('decided_at'):
        executed[prow.subject_key] = prow
    # Denied configurations stay visible so a denial can be undone.
    denied = {}
    for prow in Proposal.objects.filter(
            action='campaign_plan', counterpart_key=campaign.name,
            status='denied').order_by('decided_at'):
        denied[prow.subject_key] = prow
    labels = sorted(set(plan) | set(pending) | set(denied))
    if not labels:
        return None
    rows = []
    counts = {'proposed': 0, 'approved': 0, 'denied': 0}
    by_disposition = {}
    for label in labels:
        proposal = pending.get(label)
        if proposal is None and label not in plan:
            drow = denied[label]
            payload = drow.payload or {}
            rows.append({
                'pc': label,
                'state': 'denied',
                'proposal_id': None,
                'ref': drow.ref,
                'undo_id': drow.pk,
                'disposition': payload.get('disposition', ''),
                'disposition_label': '',
                'target_events': payload.get('target_events'),
                'priority': payload.get('priority'),
                'evidence': payload.get('evidence', ''),
            })
            counts['denied'] += 1
            continue
        if proposal is not None:
            payload = proposal.payload or {}
            row = {
                'pc': label,
                'state': 'proposed',
                'proposal_id': proposal.pk,
                'ref': proposal.ref,
                'disposition': payload.get('disposition', ''),
                'target_events': payload.get('target_events'),
                'priority': payload.get('priority'),
                'evidence': payload.get('evidence', ''),
            }
            counts['proposed'] += 1
        else:
            entry = plan[label]
            done = executed.get(label)
            row = {
                'pc': label,
                'state': 'approved',
                'proposal_id': None,
                'ref': done.ref if done else '',
                'undo_id': done.pk if done else None,
                'disposition': entry.get('disposition', ''),
                'target_events': entry.get('target_events'),
                'priority': entry.get('priority'),
                'evidence': entry.get('evidence', ''),
            }
            counts['approved'] += 1
        by_disposition[row['disposition']] = (
            by_disposition.get(row['disposition'], 0) + 1)
        rows.append(row)
    task_by_pc = _campaign_task_by_pc(campaign)
    for row in rows:
        row['task'] = task_by_pc.get(row['pc'])
    rows.sort(key=lambda r: (r['priority'] if r['priority'] is not None
                             else 99, r['pc']))
    return {
        'rows': rows,
        'total': len(rows),
        'proposed': counts['proposed'],
        'approved': counts['approved'],
        'denied': counts['denied'],
        'by_disposition': sorted(by_disposition.items()),
    }


def user_view_home(request):
    """The user view home is the production root in the user view,
    https://epic-devcloud.org/prod/?user_view=1 (swf-monitor
    docs/USER_VIEW.md); this earlier address redirects there."""
    from django.urls import reverse
    return redirect(reverse('monitor_app:prod_hub') + '?user_view=1')


def pcs_campaign_plan(request):
    """The campaign plan list (CAMPAIGN_DELIVERY.md surface 1): one
    active or future campaign's physics configurations with the
    campaign-included target-events column — filled where set, visibly
    missing where not. The curation surface for the delivery
    denominator: per-row entry saved in bulk through the
    expected-events REST endpoint with one required comment. A future
    campaign with no editions renders the assembly (proposal-build)
    view instead (CONTINUOUS_PRODUCTION.md, Campaign assembly).
    Read-open; deciding requires login.
    """
    # Current campaign first, the future ones to its right.
    plan_campaigns = list(
        Campaign.objects.filter(lifecycle__in=('current', 'future'))
        .order_by('name'))
    selected_name = (request.GET.get('campaign') or '').strip()
    campaign = None
    if selected_name:
        campaign = Campaign.objects.filter(name=selected_name).first()
    if campaign is None:
        campaign = next((c for c in plan_campaigns
                         if c.lifecycle == 'current'), None)
    if campaign is None and plan_campaigns:
        campaign = plan_campaigns[0]
    if campaign is not None and campaign not in plan_campaigns:
        plan_campaigns.append(campaign)

    # One row per physics configuration is the page (Torre, 2026-09-10:
    # "the things in this table don't give a shit about the .02"). The
    # per-edition rows are no longer a view of this page; the code path
    # stays for the state builder's other callers.
    view_mode = 'pc'
    state = _campaign_plan_state(campaign, request.GET, True)
    withdrawn_editions = (services.campaign_withdrawn_editions(campaign.name)
                          if campaign is not None else {})
    campaign_editions = sorted({r.get('edition') for r in state['rows_all']
                                if r.get('edition')})
    from monitor_app.middleware import is_tunnel_request
    withdraw_operable = (request.user.is_authenticated
                         and not is_tunnel_request(request))

    # Assembly view (CONTINUOUS_PRODUCTION.md, Campaign assembly): a
    # future campaign with no editions renders its plan build. The full
    # filter machinery carries over — identity attributes join from the
    # current campaign's PC spine, the standard plan filters apply, and
    # the assembly-only recommendation and review-state axes join them.
    assembly = None
    if campaign is not None and not state['rows_all']:
        assembly = _campaign_assembly_context(campaign)
    if assembly:
        source = next((c for c in plan_campaigns
                       if c.lifecycle == 'current' and c != campaign), None)
        attr_map = {}
        if source is not None:
            attr_state = _campaign_plan_state(source, {}, True)
            attr_map = {r['pc_label']: r for r in attr_state['rows_all']}
        for row in assembly['rows']:
            attrs = attr_map.get(row['pc'], {})
            for key in ('physics', 'process', 'beam', 'q2', 'settings',
                        'settings_title', 'generator', 'sample'):
                row[key] = attrs.get(key, '')
            row['requestors'] = attrs.get('requestors') or []
            row['pc_label'] = row['pc']
            row['expected_events'] = row['target_events']
            row['status'] = ''
            row['disposition_label'] = CAMPAIGN_PLAN_DISPO_LABELS.get(
                row['disposition'], row['disposition'])
        # The assembly axes, Disposition and State, join the plan facets
        # in the one inclusive filter: a selection on any of them adds
        # its rows to the shown set like every other.
        # Assembly rows carry a priority from the proposal payload, so the
        # Priority facet is present here whatever the completion record.
        facets = _plan_facets(assembly=True, has_completion=True)
        flt = _plan_filter(request.GET)
        # Every row is rendered; the selection hides in the browser.
        assembly['shown'] = flt.annotate(assembly['rows'], facets)
        arows = [r for r in assembly['rows'] if not r['if_hidden']]
        assembly['by_disposition'] = [
            (CAMPAIGN_PLAN_DISPO_LABELS.get(d, d), n)
            for d, n in assembly['by_disposition']]
        state = dict(state)
        state['rows_all'] = assembly['rows']
        state['rows'] = arows
        state['has_completion'] = True
        state['facets'] = facets
        state['filter'] = flt
        state['active_filters'] = flt.active_filters(facets)
        state['filter_echo'] = flt.echo

    rows_all = state['rows_all']
    rows = state['rows']
    facets = state['facets']
    flt = state['filter']
    # Every row goes to the page with its facet values and its initial
    # hidden state; the browser applies the selection from there.
    flt.annotate(rows_all, facets)

    with_target = sum(1 for r in rows_all
                      if r['expected_events'] is not None)
    target_total = sum(r['expected_events'] for r in rows_all
                       if r['expected_events'] is not None)

    def url_with(**updates):
        params = request.GET.copy()
        for key, value in updates.items():
            if value:
                params[key] = value
            else:
                params.pop(key, None)
        encoded = params.urlencode()
        return f'{request.path}?{encoded}' if encoded else request.path

    # The inclusive filter's rows: every value of every facet with its
    # count over all rows, selected values bold, the shown rows matching
    # any selection, or every one under Match all (monitor_app.inclusive_filter).
    inclusive_filter = flt.context(rows_all, facets, request)

    # Registered EVGEN samples no request names reach the plan only when
    # their intake proposal is approved on the EVGEN inputs page
    # (EPICPROD_EVGEN_INPUTS.md, From a registered sample to a task), so
    # the plan says how many wait for this campaign.
    registered_pending = 0
    if campaign is not None:
        from ai.models import Proposal
        registered_pending = Proposal.objects.filter(
            proposer='registered-sample', status='proposed',
            payload__campaign=campaign.name).count()

    return render(request, 'pcs/campaign_plan.html', {
        'campaign': campaign,
        'registered_pending': registered_pending,
        'assembly': assembly,
        'withdrawn_editions': withdrawn_editions,
        'campaign_editions': campaign_editions,
        'withdraw_operable': withdraw_operable,
        'active_filters': state['active_filters'],
        'view_mode': view_mode,
        'view_edition_url': url_with(view='edition'),
        'view_pc_url': url_with(view=''),
        'plan_campaigns': plan_campaigns,
        # The user view (?user_view=1) is the plan without the delivery
        # map; the embed is neither built nor rendered there.
        'snapper_embed': (_plan_delivery_embed(campaign, state)
                          if campaign is not None
                          and request.GET.get('user_view', '') != '1'
                          else None),
        'rows': rows_all,
        'total': len(rows_all),
        'shown': len(rows),
        'inclusive_filter': inclusive_filter,
        'embed_pc_prefixes': json.dumps(
            _plan_embed_pc_prefixes(campaign) if campaign is not None else []),
        'with_target': with_target,
        'without_target': len(rows_all) - with_target,
        'target_total': target_total,
        'target_total_m': f'{target_total / 1e6:.1f}',
    })


def _build_physics_rows(years):
    """The physics-configuration assembly — the expensive whole-catalog
    build behind the physics page and its cached product: campaigns for
    the year selection and one plain-data row per configuration with
    its editions along the campaign axis."""
    from .physics_config import group_editions

    # Newest first, left to right — the eye lands on the most recent.
    campaigns = sorted(
        (c.name for c in Campaign.objects.all()
         if years == 'all' or c.name.startswith(years[2:] + '.')),
        key=lambda n: _version_tuple(n) or (0,), reverse=True)

    heads = list(
        Dataset.objects.filter(campaign__name__in=campaigns)
        .select_related('physics_tag', 'evgen_tag', 'background_tag',
                        'campaign', 'physics_config')
        .order_by('composed_name', 'block_num', 'pk')
        .distinct('composed_name'))
    groups = group_editions(heads)
    requests_by_anchor = services.pc_anchored_requests()

    # One working task per identity decides the edition's state; sibling
    # output records don't override it. Matched requests ride along.
    task_status = {}
    task_requests = {}
    for name, status, overrides in (
            ProdTask.objects.filter(campaign__name__in=campaigns)
            .values_list('dataset__composed_name', 'status', 'overrides')):
        if name not in task_status or task_status[name] == 'past_output':
            task_status[name] = status
        for match in (overrides or {}).get('questionnaire_matches') or []:
            qid = match.get('questionnaire_id') if isinstance(match, dict) else None
            if isinstance(qid, int) or str(qid).isdigit():
                task_requests.setdefault(name, set()).add(int(qid))

    # Produced data per identity, summed over ALL its physical rows —
    # the head row alone undercounts multi-row identities.
    produced = {
        row['composed_name']: row
        for row in Dataset.objects.filter(campaign__name__in=campaigns)
        .values('composed_name')
        .annotate(n_datasets=Count('id'), files=Sum('file_count'),
                  size=Sum('data_size'))
    }

    gen_case = _generator_display_case()
    rows = []
    for key, group in groups.items():
        head, detail = group['editions'][0]
        params = (head.physics_tag.parameters or {}) if head.physics_tag else {}
        evgen = detail['evgen']
        generator = gen_case.get(evgen[0], evgen[0]) if evgen else ''
        species = params.get('beam_species', '')
        gen_display = ((' '.join(part for part in (generator, evgen[1]) if part)
                        + (f' {species}' if species else '')
                        + (' noRad' if evgen[2] == 'off' else '')
                        + (' Rad' if evgen[2] == 'on' else '')
                        + (f' {evgen[3]}' if len(evgen) > 3 and evgen[3] else ''))
                       if evgen else '')
        be = str(params.get('beam_energy_electron', '') or '')
        bh = str(params.get('beam_energy_hadron', '') or '')
        if be.upper() == 'N/A':
            be = ''
        if bh.upper() == 'N/A':
            bh = ''
        beam = f'{be}x{bh}' if be and bh else (be or bh)
        row = {
            'physics': head.physics_tag.tag_label if head.physics_tag else '',
            'pc_label': (head.physics_config.label
                         if head.physics_config_id else ''),
            'process': params.get('process', ''),
            'beam': beam,
            'species': species,
            'q2': params.get('q2_range', ''),
            'generator': generator,
            'gen_display': gen_display,
            'sample': detail['sample'],
            'editions': {},
        }
        row['requests'] = sorted(set().union(*(
            task_requests.get(d.composed_name, set())
            for d, _ in group['editions'])))
        # PC-anchored production requests: a request whose anchor is any
        # of this configuration's editions belongs to the configuration.
        # Plain data — the row set is a cached product.
        row['prod_requests'] = [
            {'pk': req.pk, 'requestor': req.requestor,
             'nevents': req.nevents,
             'anchor': (req.data or {}).get('physics_config_anchor', '')}
            for req in sorted(
                {req.pk: req for d, _ in group['editions']
                 for req in requests_by_anchor.get(d.composed_name, ())
                 }.values(), key=lambda r: r.pk)]
        for dataset, edition_detail in group['editions']:
            camp = dataset.campaign.name if dataset.campaign_id else ''
            data = produced.get(dataset.composed_name) or {}
            row['editions'][camp] = {
                'name': dataset.composed_name,
                'status': task_status.get(dataset.composed_name, ''),
                'n_datasets': data.get('n_datasets') or 0,
                'files': data.get('files') or 0,
                'size': data.get('size') or 0,
                'propagation': dataset.propagation,
                'replaced_by': dataset.replaced_by,
                'proposal': bool((dataset.metadata or {}).get('proposal')),
            }
        # Template-friendly: one cell per campaign column, aligned.
        row['cells'] = [row['editions'].get(c) for c in campaigns]
        row['search_blob'] = ' '.join(
            [row['physics'], row['process'], row['beam'], row['species'],
             row['q2'], row['gen_display'], row['sample']]
            + [e['name'] for e in row['editions'].values()]).lower()
        rows.append(row)
    return {'campaigns': campaigns, 'rows': rows, 'total': len(groups)}


def pcs_physics_configs(request):
    """The physics-configuration view (CAMPAIGN_CONTINUUM.md): physics
    first, fulfillment through time. One row per physics configuration,
    its editions along the campaign axis — presentation only, no
    compose, no editing; anything actionable cross-links to the
    catalog. Read-open. The whole-catalog assembly serves as a cached
    product (swf-monitor docs/CACHED_PRODUCTS.md): the stored result
    immediately, staleness rebuilding behind, Update rebuilding now.
    Filters, facets, and totals are cheap projections applied to the
    cached rows per request.
    """
    from monitor_app.cached_product import get_product

    def url_with(**updates):
        params = request.GET.copy()
        params.pop('refresh', None)
        for key, value in updates.items():
            if value:
                params[key] = value
            else:
                params.pop(key, None)
        encoded = params.urlencode()
        return f'{request.path}?{encoded}' if encoded else request.path

    years = (request.GET.get('years') or '2026').strip()
    if years not in ('2026', '2025', 'all'):
        years = '2026'
    refresh = request.GET.get('refresh') == '1'
    product = get_product(f'pcs_physics:v1:{years}',
                          lambda: _build_physics_rows(years),
                          ttl_seconds=300, refresh=refresh)
    cached = product['value'] or {'campaigns': [], 'rows': [], 'total': 0}
    campaigns = cached['campaigns']
    total_groups = cached.get('total') or 0

    filters = {key: (request.GET.get(key) or '').strip()
               for key in ('process', 'generator', 'beam', 'species', 'q2',
                           'sample')}
    q = (request.GET.get('q') or '').strip().lower()
    produced_in = (request.GET.get('produced') or '').strip()

    rows_all = cached['rows']
    rows = rows_all
    for key, value in filters.items():
        if value:
            rows = [r for r in rows if r[key] == value]
    if q:
        rows = [r for r in rows if q in r['search_blob']]
    if produced_in in campaigns:
        produced_index = campaigns.index(produced_in)
        rows = [r for r in rows
                if r['cells'][produced_index]
                and r['cells'][produced_index]['files']]
    matched = (request.GET.get('matched') or '').strip()
    if matched == 'matched':
        rows = [r for r in rows if r['requests']]
    elif matched == 'unmatched':
        rows = [r for r in rows if not r['requests']]

    # Per-campaign fulfillment totals over the filtered set — the
    # dataset/file/volume picture the view exists to surface.
    campaign_totals = []
    for index, camp in enumerate(campaigns):
        total = {'configs': 0, 'produced': 0, 'n_datasets': 0,
                 'files': 0, 'size': 0}
        for r in rows:
            cell = r['cells'][index]
            if not cell:
                continue
            total['configs'] += 1
            total['n_datasets'] += cell['n_datasets']
            if cell['files']:
                total['produced'] += 1
                total['files'] += cell['files']
                total['size'] += cell['size']
        campaign_totals.append(total)

    def facet(param):
        counts = {}
        for r in rows_all:
            value = r[param]
            if value:
                counts[value] = counts.get(value, 0) + 1
        return {'param': param,
                'items': [{'value': v, 'count': n,
                           'url': url_with(**{param: v}),
                           'active': filters[param] == v}
                          for v, n in sorted(counts.items())],
                'all_url': url_with(**{param: ''}),
                'all_active': not filters[param]}

    facet_rows = [
        ('Process', facet('process')),
        ('Generator', facet('generator')),
        ('Beam', facet('beam')),
        ('Species', facet('species')),
        ('Q²', facet('q2')),
        ('Sample', facet('sample')),
    ]
    produced_counts = {
        camp: sum(1 for r in rows_all
                  if r['cells'][i] and r['cells'][i]['files'])
        for i, camp in enumerate(campaigns)
    }
    matched_count = sum(1 for r in rows_all if r['requests'])
    facet_rows.append(('Request', {
        'param': 'matched',
        'items': [
            {'value': 'matched', 'count': matched_count,
             'url': url_with(matched='matched'),
             'active': matched == 'matched'},
            {'value': 'unmatched', 'count': len(rows_all) - matched_count,
             'url': url_with(matched='unmatched'),
             'active': matched == 'unmatched'},
        ],
        'all_url': url_with(matched=''),
        'all_active': not matched,
    }))
    facet_rows.append(('Has data', {
        'param': 'produced',
        'items': [{'value': camp, 'count': n,
                   'url': url_with(produced=camp),
                   'active': produced_in == camp}
                  for camp, n in produced_counts.items() if n],
        'all_url': url_with(produced=''),
        'all_active': not produced_in,
    }))

    # Default order: physics tag ascending (numeric within the p prefix).
    def _physics_sort_key(row):
        label = row['physics']
        number = (int(label[1:]) if label[1:].isdigit() else 0) if label else 0
        return (number, row['sample'])
    rows.sort(key=_physics_sort_key)
    return render(request, 'pcs/physics_configs.html', {
        'rows': rows,
        'campaigns': campaigns,
        'campaign_totals': campaign_totals,
        'years': years,
        'years_urls': {y: url_with(years=y) for y in ('2026', '2025', 'all')},
        'facet_rows': facet_rows,
        'q': request.GET.get('q', ''),
        'clear_url': request.path,
        'total': total_groups,
        'shown': len(rows),
        'product_built_at_text': (
            product['built_at'].astimezone(_ET)
            .strftime('%Y-%m-%d %H:%M ET')
            if product['built_at'] else ''),
        'product_refreshing': product['refreshing'],
        'product_update_url': url_with(refresh='1'),
    })


def _build_composer_configs():
    """The composer's configuration list — the whole-catalog assembly
    behind the request composer, served as a cached product."""
    from .physics_config import group_editions
    select = ('physics_tag', 'evgen_tag', 'background_tag', 'campaign')
    heads = list(Dataset.objects.select_related(*select)
                 .order_by('composed_name', 'block_num', 'pk')
                 .distinct('composed_name'))
    groups = group_editions(heads)
    produced = {
        row['composed_name']: row['files'] or 0
        for row in Dataset.objects.values('composed_name')
        .annotate(files=Sum('file_count'))
    }
    configs = []
    gen_case = _generator_display_case()
    for key, group in groups.items():
        head, detail = group['editions'][0]
        params = (head.physics_tag.parameters or {}) if head.physics_tag else {}
        evgen = detail['evgen']
        be = str(params.get('beam_energy_electron', '') or '')
        bh = str(params.get('beam_energy_hadron', '') or '')
        be = '' if be.upper() == 'N/A' else be
        bh = '' if bh.upper() == 'N/A' else bh
        configs.append({
            'process': params.get('process', ''),
            'beam': f'{be}x{bh}' if be and bh else (be or bh),
            'species': params.get('beam_species', ''),
            'q2': params.get('q2_range', ''),
            'generator': (gen_case.get(evgen[0], evgen[0]) if evgen else ''),
            'gen_version': (evgen[1] if evgen else ''),
            'sample': detail['sample'],
            'background_tag': (head.background_tag.tag_label
                               if head.background_tag_id else ''),
            'physics': head.physics_tag.tag_label if head.physics_tag else '',
            'anchor': head.composed_name,
            'campaigns': sorted(group['campaigns']),
            'files': sum(produced.get(d.composed_name, 0)
                         for d, _ in group['editions']),
        })
    configs.sort(key=lambda c: (c['process'], c['beam'], c['q2']))
    return {'configs': configs}


_BG_MECHANISMS = {'brems': 'bremsstrahlung', 'coulomb': 'Coulomb scattering',
                  'touschek': 'Touschek scattering'}


def _rate_text(khz):
    """A mixing rate given in kHz, in the unit that reads best."""
    try:
        value = float(khz)
    except (TypeError, ValueError):
        return ''
    for limit, unit, scale in ((1e6, 'GHz', 1e6), (1e3, 'MHz', 1e3)):
        if value >= limit:
            return f'{value / scale:,.3g} {unit}'
    return f'{value:,.4g} kHz'


def _background_sources(params):
    """What an overlay tag mixes, one line per source, from the sources
    JSON PCS holds for it (docs/PCS_BACKGROUND_TAG.md, The sources JSON is
    held in PCS): the kind of background read from the source's path under
    EVGEN/BACKGROUNDS/, and its mixing rate. Empty when PCS holds no
    contents for the tag's current file."""
    content = params.get('bg_files_content') or {}
    if not isinstance(content, dict) or content.get('file') != params.get('bg_files'):
        return []
    out = []
    for src in content.get('sources') or []:
        if not isinstance(src, dict):
            continue
        path = str(src.get('file') or '')
        parts = path.split('/BACKGROUNDS/', 1)[-1].split('/')
        kind = parts[0].upper() if parts else ''
        if kind == 'SYNRAD':
            label = 'Synchrotron radiation'
        elif kind == 'BEAMGAS' and len(parts) > 1:
            beam = parts[1].lower()
            label = f'{beam.capitalize()} beam gas'
            mechanism = _BG_MECHANISMS.get(parts[2].lower()) if len(parts) > 2 else None
            if mechanism:
                label += f', {mechanism}'
            elif beam == 'electron':
                label += ', bremsstrahlung'
        else:
            label = kind.capitalize() or 'Source'
        out.append({'label': label, 'rate': _rate_text(src.get('freq')),
                    'file': path.rsplit('/', 1)[-1]})
    return out


def _request_physics_key(req, pc_by_anchor):
    """What a production request asks for, as the key its duplicates share:
    the physics configuration of the edition it is anchored to, else the
    physics the form recorded (process, beams, species, Q², generator and
    sample, compared without case or punctuation) with its background."""
    data = req.data or {}
    anchor = data.get('physics_config_anchor')
    if anchor and pc_by_anchor.get(anchor):
        return f'pc:{pc_by_anchor[anchor]}'
    filters = data.get('filters') or {}
    axes = [re.sub(r'[^a-z0-9]', '', str(filters.get(k) or '').lower())
            for k in ('process', 'beam', 'species', 'q2', 'generator', 'sample')]
    if not any(axes):
        return ''
    return 'f:' + '|'.join(axes) + '|' + (req.background or '').lower()


# Where a production request came from, as the request list names it.
_REQUEST_SOURCES = (
    ('form', 'request form'),
    ('sheet', 'campaign sheet'),
    ('registered', 'sample registration'),
    ('ingest', 'legacy submission'),
)

# The list's two kinds of request (Torre Wenaus, 2026-12-03: "requests has
# two types, oldf and new form. all the other iknfo ist status of one form or
# another."; "no redundancy."). The old form is the campaign sheet, the
# sample registrations and the legacy submissions. Review and every other
# state is a Status selection, counted within the kind chosen.
_FORM_CATEGORIES = (
    ('old', 'old form', 'The campaign sheet, sample registrations and legacy submissions'),
    ('new', 'new form', 'Every request made on the request form'),
)

# A request's production state on the list: the completion status of the
# configuration it is anchored to in the campaign-completion product
# (CAMPAIGN_DELIVERY.md, The estimate), or none when no current or
# producing campaign holds it. The labels and order of the list's
# Production filter.
_REQUEST_COMPLETENESS = (
    ('complete', 'Complete'),
    ('below', 'Below target'),
    ('not_started', 'Not started'),
    ('no_target', 'Delivering, no target'),
    ('none', 'Not in a campaign'),
)
_COMPLETION_STATE = {'not started': 'not_started', 'below target': 'below',
                     'no target': 'no_target', 'complete': 'complete'}


def _request_source(req):
    """The key of where a production request came from (_REQUEST_SOURCES)."""
    data = req.data or {}
    if data.get('composer'):
        return 'form'
    if data.get('registered_sample') or (req.source_row or '').startswith('rucio:'):
        return 'registered'
    if data.get('ingest'):
        return 'ingest'
    return 'sheet'


def pcs_requests_list(request):
    """GET /pcs/requests/: every production request, newest first, as the
    physics coordinators and conveners read them (PCS_DATASET_REQUEST_WORKFLOW.md,
    The request list). At the top, what waits on someone (missing
    information, an open issue, no priority, not yet reviewed, possible
    duplicates), each a filter; then the filter rows. Per request: its working groups, the physics it asks
    for, its priority, its events requested and delivered (the
    campaign-completion cached product, CAMPAIGN_DELIVERY.md, never built
    here), its issue, the conveners' reviews, and the other requests that
    ask for the same physics."""
    from monitor_app.authority import is_convener, may_set_priority
    from monitor_app.cached_product import get_product
    from swf_epicprod.analytics.completion import completion_product_value

    from .physics_config import summary as pc_summary
    from .services import (CONVENER_VERDICTS, PWG_REQUIRED, may_revise_request,
                           request_generator_version, request_pwgs,
                           request_requested_or_tested_warning,
                           request_review_warning)

    username = getattr(request.user, 'username', '') or ''
    authenticated = request.user.is_authenticated
    coordinator = bool(username) and may_set_priority(username)
    convener = bool(username) and is_convener(username)
    rows = list(ProdRequest.objects.order_by('-created_at', '-pk'))
    anchors = {(r.data or {}).get('physics_config_anchor') for r in rows} - {None, ''}
    pc_by_anchor = {}
    pc_of_anchor = {}
    campaign_of_anchor = {}
    for ds in (Dataset.objects.filter(composed_name__in=anchors,
                                      physics_config__isnull=False)
               .select_related('campaign', 'physics_config__physics_tag',
                               'physics_config__background_tag')
               .order_by('composed_name', 'pk')):
        pc_by_anchor.setdefault(ds.composed_name, ds.physics_config_id)
        pc_of_anchor.setdefault(ds.composed_name, ds.physics_config)
        campaign_of_anchor.setdefault(ds.composed_name,
                                      ds.campaign.name if ds.campaign_id else '')
    # Each request's trials: those of its configuration and those composed
    # from its own tasks (docs/PCS.md, Trials).
    trials_by_pc, trials_by_request = _request_trials(
        set(pc_by_anchor.values()), [r.pk for r in rows])

    # Production state per (campaign, configuration), from the product
    # the campaign plan and the production home read.
    product = get_product('prod_hub_campaign_completion',
                          completion_product_value, ttl_seconds=600)
    completion = {}
    for entry in product['value'] or []:
        for pc_row in entry.get('pcs') or []:
            completion[(entry.get('campaign'), pc_row.get('pc'))] = pc_row
    delivery_campaigns = sorted({e.get('campaign') for e in (product['value'] or [])
                                 if e.get('pcs')}, reverse=True)

    groups = {}
    for r in rows:
        key = _request_physics_key(r, pc_by_anchor)
        if key:
            groups.setdefault(key, []).append(r.pk)
    out = []
    for r in rows:
        data = r.data or {}
        filters = data.get('filters') or {}
        pwgs = request_pwgs(r)
        source = _request_source(r)
        # The request's groups: its working groups, then a detector group
        # it names (the form's DSC, or the sheet's code when it is no PWG).
        # A requestor that is a person's address is the contact, not a group.
        requestor = r.requestor or ''
        dsc = data.get('dsc') or ('' if pwgs or '@' in requestor else requestor)
        group_names = pwgs + ([dsc] if dsc else [])
        contact = data.get('contact_name') or (requestor if '@' in requestor else '')
        anchor = data.get('physics_config_anchor') or ''
        pc = pc_of_anchor.get(anchor)
        request_trials = {t['name']: t for t in
                          trials_by_pc.get(pc.pk if pc is not None else None, [])
                          + trials_by_request.get(r.pk, [])}
        if pc is not None:
            physics = pc_summary(pc, requestors=False)
        else:
            physics = ' · '.join(str(filters.get(k)) for k in
                                 ('process', 'beam', 'species', 'q2', 'generator', 'sample')
                                 if filters.get(k))
            if r.background:
                physics += (' · ' if physics else '') + f'background {r.background}'
        # A registered sample's description is its input path, which the
        # inputs column shows.
        description = r.description or ''
        if source == 'registered' and r.simu_path and description.endswith(r.simu_path):
            description = ''
        generator_version = request_generator_version(r)
        revisions = [v for v in (data.get('revisions') or []) if isinstance(v, dict)]
        revised_at = parse_datetime(revisions[-1].get('at') or '') if revisions else None
        # Required of a working group's request made on the form
        # (PCS_DATASET_REQUEST_WORKFLOW.md, Request Composer); the campaign
        # sheet's requests came with their campaign.
        if pwgs and source == 'form':
            given = {'generator_version': generator_version,
                     'simu_path': r.simu_path or '',
                     'repository': data.get('repository') or '',
                     'repository_ref': data.get('repository_ref') or ''}
            missing = [label for key, label in PWG_REQUIRED if not given[key]]
        else:
            missing = []
        reviews = [v for v in (data.get('convener_reviews') or []) if isinstance(v, dict)]
        issue = data.get('issue') if isinstance(data.get('issue'), dict) else None
        if issue and not issue.get('text'):
            issue = None
        issue_at = parse_datetime(issue.get('at') or '') if issue else None
        key = _request_physics_key(r, pc_by_anchor)
        same = [pk for pk in groups.get(key, []) if pk != r.pk] if key else []
        campaign = campaign_of_anchor.get(anchor, '')
        comp = completion.get((campaign, pc.label)) if pc is not None else None
        if comp:
            state = _COMPLETION_STATE.get(comp.get('status'), 'none')
            # The delivered count's files: the edition that delivered most.
            editions = [e for e in comp.get('delivered_editions') or []
                        if not e.get('withdrawn') and e.get('events')]
            top = max(editions, key=lambda e: e['events']) if editions else None
            production = {
                'campaign': campaign,
                'delivered': comp.get('delivered_events') or 0,
                'target': comp.get('target'),
                'target_source': comp.get('target_source') or '',
                'pct': (round(100 * comp['completion'])
                        if comp.get('completion') is not None else None),
                'in_flight': bool(comp.get('in_flight')),
                'basis_edition': top['edition'] if top else '',
                'order': (comp['completion'] if comp.get('completion') is not None
                          else -0.5),
            }
        else:
            state = 'none'
            production = None
        out.append({
            'pk': r.pk,
            'created': r.created_at.astimezone(_ET),
            'contact': contact if authenticated else '',
            'pwgs': pwgs,
            'pwg_labels': [(g, pwg_short(g)) for g in pwgs],
            'dsc': dsc,
            'source': source,
            'source_label': dict(_REQUEST_SOURCES)[source],
            'anchor': anchor,
            'pc_label': pc.label if pc is not None else '',
            'physics': physics,
            'description': description,
            'nevents': r.nevents,
            'generator_version': generator_version,
            'revisable': may_revise_request(r, username, coordinator=coordinator),
            'revised': ({'at': revised_at.astimezone(_ET) if revised_at else None,
                         'by': revisions[-1].get('by') or '', 'count': len(revisions)}
                        if revisions else None),
            'simu_path': r.simu_path,
            'repository': data.get('repository') or '',
            'repository_ref': data.get('repository_ref') or '',
            'missing': missing,
            'review': (dict(reviews[-1], who=services.review_signer(reviews[-1]))
                       if reviews else None),
            'review_count': len(reviews),
            # Convener review is of a working group's request made on the
            # request form, the physics analysis coordinators' process (Charlotte
            # Van Hulse and Salvatore Fazio, 2026-11-23); the campaign sheet's,
            # the sample registrations' and the legacy requests are not asked
            # for one. A review is informational; nothing is gated on it (Torre
            # Wenaus, 2026-12-01).
            'unreviewed': bool(pwgs) and source == 'form' and not reviews,
            'review_warning': request_review_warning(r),
            'confirm_warning': request_requested_or_tested_warning(r),
            'trials': list(request_trials.values()),
            'may_review': convener and source == 'form' and bool(pwgs),
            'issue': issue,
            'issue_at': issue_at.astimezone(_ET) if issue_at else None,
            'priority': r.priority,
            'prio_key': str(r.priority) if r.priority is not None else 'none',
            'state': state,
            'production': production,
            'duplicates': same,
            'group_filter': '||'.join(group_names),
            'form_filter': 'new' if source == 'form' else 'old',
            # A new-form request naming no working group is asked for no
            # review; a reviewed one has at least one.
            'nopwg': source == 'form' and not pwgs,
            'reviewed': bool(reviews),
        })

    def _count(field):
        counts = {}
        for row in out:
            for value in (row[field].split('||') if field in ('group_filter', 'form_filter')
                          else [row[field]]):
                if value:
                    counts[value] = counts.get(value, 0) + 1
        return counts

    group_counts = _count('group_filter')
    # Working groups first in their official order, then detector groups
    # by size.
    group_order = ([g for g in PWG_OPTIONS if g in group_counts]
                   + sorted((g for g in group_counts if g not in PWG_OPTIONS),
                            key=lambda g: (-group_counts[g], g)))
    source_counts = _count('source')
    form_counts = _count('form_filter')
    state_counts = _count('state')
    prio_counts = _count('prio_key')
    # Priority 1 first; a level below 1 the campaign sheet recorded (-1)
    # after the ordinary ones; then no priority.
    prio_keys = sorted((k for k in prio_counts if k != 'none'),
                       key=lambda k: (int(k) < 1, int(k)))
    return render(request, 'pcs/requests_list.html', {
        'requests': out,
        'total_count': len(out),
        'groups': [(g, pwg_short(g), group_counts[g]) for g in group_order],
        'sources': [(k, label, source_counts[k]) for k, label in _REQUEST_SOURCES
                    if k in source_counts],
        'completeness': [(k, label, state_counts.get(k, 0)) for k, label in _REQUEST_COMPLETENESS],
        'form_categories': [(k, label, title, form_counts.get(k, 0))
                            for k, label, title in _FORM_CATEGORIES],
        'priorities': ([(k, k, prio_counts[k]) for k in prio_keys]
                       + ([('none', 'none', prio_counts['none'])] if 'none' in prio_counts else [])),
        'delivery_campaigns': delivery_campaigns,
        'may_set_priority': coordinator,
        'convener': convener,
        'verdicts': CONVENER_VERDICTS,
    })


def pcs_request_composer(request):
    """The request composer — a friendly front door for asking for
    production, and the first 'my epicprod' surface: the signed-in
    user's past requests and remembered defaults guide the next one.
    The mapping to PCS is deterministic (axes → the request's filter
    block; adopting an existing configuration sets the same anchor the
    CSV import writes). Read-open; submission is login-gated. The
    whole-catalog configuration list serves as a cached product
    (swf-monitor docs/CACHED_PRODUCTS.md); the user's own requests and
    preferences build per request. ``?revise=<pk>`` opens the form on a
    request made with it, to revise it.
    """
    from monitor_app.cached_product import get_product

    from .services import may_revise_request, request_generator_version, request_pwgs

    refresh = request.GET.get('refresh') == '1'
    product = get_product('pcs_composer_configs:v1',
                          _build_composer_configs,
                          ttl_seconds=300, refresh=refresh)
    configs = (product['value'] or {}).get('configs') or []

    def _options(field):
        return sorted({c[field] for c in configs if c[field]})

    username = getattr(request.user, 'username', '') or ''
    prefs = UserPreference.get_prefs(username) if username else {}
    background_tags = list(BackgroundTag.objects.order_by('tag_number'))
    background_labels = {tag.tag_label for tag in background_tags}
    backgrounds = []
    for tag in background_tags:
        params = tag.parameters or {}
        # The chooser offers overlays, the configurations a signal is
        # mixed with; the single-source samples they are built from
        # (BEAMGAS, SYNRAD) are not offered on their own.
        if params.get('background_type') != 'OVERLAY' and not params.get('bg_files'):
            continue
        electron = str(params.get('beam_energy_electron') or '')
        hadron = str(params.get('beam_energy_hadron') or '')
        electron = '' if electron.upper() == 'N/A' else electron
        hadron = '' if hadron.upper() == 'N/A' else hadron
        sources = _background_sources(params)
        backgrounds.append({
            'tag': tag.tag_label,
            'type': params.get('background_type') or '',
            'beam': (f'{electron}x{hadron}' if electron and hadron
                     else electron or hadron),
            'electron': electron,
            'hadron': hadron,
            'sources': sources,
            'mixable': bool(params.get('bg_files') and params.get('bg_tag_prefix')
                            and sources),
            'source': params.get('bg_source') or '',
            'mechanism': params.get('bg_mechanism') or '',
            'generator': params.get('bg_generator') or '',
            'description': tag.description or '',
        })
    def background_choice(row):
        """A request's background as the form chooses it: mode, tag,
        other, and the text shown."""
        background_request = (row.data or {}).get('background_request')
        if not isinstance(background_request, dict):
            if row.background in background_labels:
                background_request = {'mode': 'registered', 'tag': row.background}
            elif row.background:
                background_request = {'mode': 'other', 'other': row.background}
            else:
                background_request = {'mode': 'none'}
        mode = background_request.get('mode') or 'none'
        tag = background_request.get('tag') or ''
        other = background_request.get('other') or ''
        display = tag if mode == 'registered' else other if mode == 'other' else 'None'
        return mode, tag, other, display

    # Revising a request: the form opens filled in from it, and saving
    # updates it (PCS_DATASET_REQUEST_WORKFLOW.md, Revising a request).
    revise = None
    revise_pk = request.GET.get('revise') or ''
    if revise_pk.isdigit():
        row = ProdRequest.objects.filter(pk=int(revise_pk)).first()
        if row is not None and (row.data or {}).get('composer'):
            row_data = row.data or {}
            mode, tag, other, _display = background_choice(row)
            revise = {
                'id': row.pk,
                'created': row.created_at.astimezone(_ET).strftime('%Y-%m-%d'),
                'created_by': row.created_by,
                'may_revise': may_revise_request(row, username),
                'filters': row_data.get('filters') or {},
                'generator_version': request_generator_version(row),
                'pwgs': request_pwgs(row),
                'dsc': row_data.get('dsc') or '',
                'contact_name': row_data.get('contact_name') or '',
                'contact_email': row_data.get('contact_email') or '',
                'intended_use': row_data.get('intended_use') or '',
                'requested_or_tested': bool(row_data.get('requested_or_tested')),
                'simu_path': row.simu_path or '',
                'repository': row_data.get('repository') or '',
                'repository_ref': row_data.get('repository_ref') or '',
                'description': row.description or '',
                'nevents': row.nevents,
                'anchor': row_data.get('physics_config_anchor') or '',
                'background_mode': mode,
                'background_tag': tag,
                'background_other': other,
                'revisions': len(row_data.get('revisions') or []),
            }
    my_requests = []
    if username and revise is None:
        for row in (ProdRequest.objects.filter(created_by=username)
                    .order_by('-created_at')[:10]):
            row_data = row.data or {}
            filters = row_data.get('filters') or {}
            (background_mode, background_tag, background_other,
             background_display) = background_choice(row)
            my_requests.append({
                'id': row.pk,
                'created': row.created_at.strftime('%Y-%m-%d'),
                'requestor': row.requestor,
                'status': row.status,
                'nevents': row.nevents,
                'description': row.description,
                'filters': filters,
                'anchor': row_data.get('physics_config_anchor', ''),
                'background_mode': background_mode,
                'background_tag': background_tag,
                'background_other': background_other,
                'background_display': background_display,
            })
    default_pwg = prefs.get('composer_pwg', '')
    default_pwgs = prefs.get('composer_pwgs')
    if not isinstance(default_pwgs, list):
        default_pwgs = [default_pwg] if default_pwg else []
    default_dsc = prefs.get('composer_dsc', '')
    full_name = ''
    if username:
        full_name = (request.user.get_full_name() or '').strip()
    default_contact_name = prefs.get('composer_contact_name', '') or full_name
    user_email = (getattr(request.user, 'email', '') or '')
    if user_email.lower().rpartition('@')[2] in ('example.com', 'example.org'):
        # Synthetic placeholder from an old account-creation flow —
        # never offer it as real contact data.
        user_email = ''
    default_contact_email = (prefs.get('composer_contact_email', '')
                             or user_email)

    return render(request, 'pcs/request_composer.html', {
        'configs_json': json.dumps(configs),
        'process_options': _options('process'),
        'beam_options': _options('beam'),
        'species_options': _options('species'),
        'q2_options': _options('q2'),
        'generator_options': _options('generator'),
        'sample_options': _options('sample'),
        'backgrounds': backgrounds,
        'backgrounds_json': json.dumps(backgrounds),
        'pwg_options': PWG_OPTIONS,
        'dsc_option_groups': DSC_OPTION_GROUPS,
        'default_pwg': default_pwg,
        'default_pwgs_json': json.dumps(default_pwgs),
        'default_dsc': default_dsc,
        'my_requests': my_requests,
        'my_requests_json': json.dumps(my_requests),
        'default_contact_name': default_contact_name,
        'default_contact_email': default_contact_email,
        'revise': revise,
        'revise_json': json.dumps(revise),
        'product_built_at_text': (
            product['built_at'].astimezone(_ET)
            .strftime('%Y-%m-%d %H:%M ET')
            if product['built_at'] else ''),
        'product_refreshing': product['refreshing'],
    })


def pcs_edition_data(request, name):
    """Rucio data per campaign for one physics configuration: reached
    from any of its editions, the page resolves the configuration and
    lists every physical Rucio dataset across campaigns — real DIDs
    linked to the live detail page, files, volume, per-RSE replica
    status. Read-open.

    Past/ingested rows carry their real Rucio DID in
    ``metadata.source.location`` (the ``did`` column is the PCS-internal
    name); PanDA-produced rows carry it in ``did``. Both shapes render;
    a row with no real DID shows its internal name unlinked.
    """
    from .physics_config import physics_config_key

    select = ('campaign', 'physics_tag', 'evgen_tag', 'background_tag')
    anchor = (Dataset.objects.filter(composed_name=name)
              .select_related(*select).order_by('block_num', 'pk').first())
    if anchor is None:
        raise Http404(f'No dataset identity {name!r}')
    anchor_detail = physics_config_key(anchor)
    # Sibling editions across campaigns: same-physics-tag heads (a cheap
    # prefilter) resolved to the same configuration key. An unresolved
    # anchor keys uniquely, so it matches only itself.
    edition_names = [
        head.composed_name
        for head in (Dataset.objects.filter(physics_tag=anchor.physics_tag)
                     .select_related(*select)
                     .order_by('composed_name', 'block_num', 'pk')
                     .distinct('composed_name'))
        if physics_config_key(head)['key'] == anchor_detail['key']
    ] or [name]

    rows = sorted(
        Dataset.objects.filter(composed_name__in=edition_names)
        .select_related('campaign').order_by('composed_name', 'block_num', 'pk'),
        key=lambda d: (_version_tuple(d.campaign.name if d.campaign_id else '')
                       or (0,), d.block_num, d.pk),
        reverse=True)

    params = (anchor.physics_tag.parameters or {}) if anchor.physics_tag else {}
    evgen = anchor_detail['evgen']
    gen_case = _generator_display_case()
    be = str(params.get('beam_energy_electron', '') or '')
    bh = str(params.get('beam_energy_hadron', '') or '')
    be = '' if be.upper() == 'N/A' else be
    bh = '' if bh.upper() == 'N/A' else bh
    spec_parts = [
        params.get('process', ''),
        f'{be}x{bh}' if be and bh else (be or bh),
        params.get('beam_species', ''),
        params.get('q2_range', ''),
        (' '.join(part for part in (gen_case.get(evgen[0], evgen[0]),
                                    evgen[1]) if part) if evgen else ''),
        anchor_detail['sample'],
        anchor.physics_tag.tag_label if anchor.physics_tag else '',
    ]
    pc_spec = ' · '.join(part for part in spec_parts if part)

    request_ids = set()
    for overrides in (ProdTask.objects
                      .filter(dataset__composed_name__in=edition_names)
                      .values_list('overrides', flat=True)):
        for match in (overrides or {}).get('questionnaire_matches') or []:
            qid = match.get('questionnaire_id') if isinstance(match, dict) else None
            if isinstance(qid, int) or str(qid).isdigit():
                request_ids.add(int(qid))

    # PC-anchored production requests: this page is the configuration's
    # home, so its requests render in full — a request whose anchor is
    # any of the configuration's editions belongs here.
    requests_by_anchor = services.pc_anchored_requests()
    prod_requests = sorted(
        {req.pk: req for edition in edition_names
         for req in requests_by_anchor.get(edition, ())}.values(),
        key=lambda r: r.pk)

    items = []
    total_files = 0
    total_bytes = 0
    for dataset in rows:
        metadata = dataset.metadata or {}
        location = (metadata.get('source') or {}).get('location', '')
        did = ''
        if ':' in location and '/' not in location.split(':', 1)[0]:
            did = location
        elif (dataset.did or '').startswith('group.EIC:group.EIC'):
            did = dataset.did
        scope, _, did_name = did.partition(':')
        past = metadata.get('past_output') or {}
        items.append({
            'campaign': dataset.campaign.name if dataset.campaign_id else '',
            'name': dataset.composed_name,
            'stage': (past.get('stage')
                      or str(metadata.get('stage', '')).upper()),
            'did': did,
            'did_scope': scope,
            'did_name': did_name.lstrip('/'),
            'internal': dataset.did,
            'files': dataset.file_count or 0,
            'size': dataset.data_size or 0,
            'rses': past.get('rses') or [],
            'source': location,
        })
        total_files += dataset.file_count or 0
        total_bytes += dataset.data_size or 0

    return render(request, 'pcs/edition_data.html', {
        'name': name,
        'pc_spec': pc_spec,
        'requests': sorted(request_ids),
        'prod_requests': prod_requests,
        'items': items,
        'total_files': total_files,
        'total_bytes': total_bytes,
    })


# ---------------------------------------------------------------------------
# Storage exceptions: the storage record's listings (docs/STORAGE.md,
# Retrieval) as a page under Data.
# ---------------------------------------------------------------------------

_STORAGE_LISTING_TITLES = (
    ('ghosts', 'Ghosts'),
    ('stuck_rules', 'Stuck rules'),
    ('stalled_datasets', 'Stalled datasets'),
)
_STORAGE_PAGE_LIMIT = 500
_STORAGE_CSV_COLUMNS = {
    'ghosts': ('name', 'dataset', 'campaign', 'root', 'bytes', 'created_at',
               'age_s', 'holders'),
    'stuck_rules': ('dataset', 'campaign', 'rse', 'rule_id', 'state',
                    'rse_expression', 'copies', 'stuck_at', 'stuck_age_s',
                    'locks_stuck', 'locks_ok', 'locks_replicating',
                    'created_at', 'expires_at'),
    'stalled_datasets': ('dataset', 'campaign', 'last_arrival',
                         'quiet_age_s', 'task_state', 'files', 'bytes'),
}


def _age_text(seconds):
    """A duration in seconds as the largest two units: 3d 4h, 5h 12m, 42m."""
    if seconds is None:
        return ''
    seconds = int(seconds)
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days:
        return f'{days}d {hours}h'
    if hours:
        return f'{hours}h {minutes}m'
    return f'{minutes}m'


def _stamp_text(value):
    """An ISO stamp from the store as 'YYYY-MM-DD HH:MM'."""
    return (value or '')[:16].replace('T', ' ')


def _storage_url(listing, **params):
    from urllib.parse import urlencode
    url = reverse('pcs:storage_listings', kwargs={'listing': listing})
    query = urlencode({k: v for k, v in params.items() if v not in (None, '', 0)})
    return f'{url}?{query}' if query else url


def storage_listings_home(request):
    return redirect('pcs:storage_listings', listing='ghosts')


def storage_listings(request, listing):
    """Storage exceptions: the ghost, stuck-rule and stalled-dataset
    listings from the storage record's store (docs/STORAGE.md,
    Retrieval), filtered by RSE, campaign and state carried in the URL,
    with the by-RSE account of the ghosts and the filtered list as a CSV
    or as bare names for the Rucio administrators. Reads the store only;
    no Rucio call in the render path.
    """
    from swf_epicprod.analytics.storage_listings import (
        LISTINGS, ghost_product, listing as _base_listing)

    if listing not in LISTINGS:
        raise Http404('no such storage listing')
    q = request.GET
    rse = q.get('rse') or ''
    campaign = q.get('campaign') or ''
    state = q.get('state') or ''
    try:
        offset = max(0, int(q.get('offset') or 0))
    except ValueError:
        offset = 0
    if q.get('format') in ('csv', 'names'):
        return _storage_download(listing, rse, campaign, state, q['format'])

    # The Update button passes refresh=1: the ghost population product
    # rebuilds synchronously, the user chose to wait (CACHED_PRODUCTS.md).
    # The product is read once here and handed to every listing call the
    # page makes (tabs, filter chips, rows).
    refresh = q.get('refresh') == '1'
    product = ghost_product(refresh=refresh)

    def _listing(kind, **kw):
        return _base_listing(kind, product=product, **kw)

    doc = _listing(listing, rse=rse, campaign=campaign, state=state,
                   limit=_STORAGE_PAGE_LIMIT, offset=offset)
    error = doc.get('error') or ''
    titles = dict(_STORAGE_LISTING_TITLES)
    tabs = []
    for key, title in _STORAGE_LISTING_TITLES:
        total = None if error else _listing(key, limit=1).get('total')
        tabs.append({'key': key, 'title': title, 'total': total,
                     'url': _storage_url(key), 'active': key == listing})

    # Filter chips: each row's options are counted over the population
    # under the other filters, so a chip's count is what selecting it
    # shows. Stalled datasets carry no RSE or state.
    filters = []
    if not error:
        for_rse = _listing(listing, campaign=campaign, limit=1).get('facets') or {}
        for_campaign = _listing(listing, rse=rse, state=state, limit=1).get('facets') or {}
        for_state = _listing(listing, rse=rse, campaign=campaign, limit=1).get('facets') or {}
        for key, label, selected, counts, others in (
                ('rse', 'RSE', rse, for_rse.get('rse') or {},
                 {'campaign': campaign}),
                ('campaign', 'Campaign', campaign, for_campaign.get('campaign') or {},
                 {'rse': rse, 'state': state}),
                ('state', 'State', state, for_state.get('state') or {},
                 {'rse': rse, 'campaign': campaign})):
            if not counts and not selected:
                continue
            options = [{'value': value, 'count': n,
                        'url': _storage_url(listing, **dict(others, **{key: value}))}
                       for value, n in sorted(counts.items(),
                                              key=lambda kv: (-kv[1], kv[0]))]
            filters.append({'key': key, 'label': label, 'selected': selected,
                            'options': options,
                            'all_url': _storage_url(listing, **others)})
    active_filters = [
        {'label': label, 'value': value,
         'remove_url': _storage_url(listing, **{k: v for k, v in
                                               (('rse', rse), ('campaign', campaign),
                                                ('state', state)) if k != key})}
        for key, label, value in (('rse', 'RSE', rse), ('campaign', 'Campaign', campaign),
                                  ('state', 'State', state)) if value]

    rows = []
    for r in doc.get('rows') or []:
        row = dict(r)
        row['dataset_url_name'] = (r.get('dataset') or '').lstrip('/')
        if listing == 'ghosts':
            row['file'] = r['name'].rsplit('/', 1)[-1]
            row['holders_text'] = ', '.join(
                f'{h} {s}' for h, s in sorted((r.get('holders') or {}).items()))
            row['created_text'] = _stamp_text(r.get('created_at'))
            row['age_text'] = _age_text(r.get('age_s'))
        elif listing == 'stuck_rules':
            row['stuck_text'] = _stamp_text(r.get('stuck_at'))
            row['age_text'] = _age_text(r.get('stuck_age_s'))
            row['expires_text'] = _stamp_text(r.get('expires_at'))
        else:
            row['last_text'] = _stamp_text(r.get('last_arrival'))
            row['age_text'] = _age_text(r.get('quiet_age_s'))
        rows.append(row)
    by_rse = []
    for holder, block in sorted((doc.get('by_rse') or {}).items(),
                                key=lambda kv: (-kv[1]['files'], kv[0])):
        by_rse.append({
            'rse': holder, 'files': block['files'], 'bytes': block['bytes'],
            'states': ', '.join(f'{s} {n:,}' for s, n in sorted(
                block['by_state'].items(), key=lambda kv: -kv[1])),
            'campaigns': ', '.join(f'{c} {n:,}' for c, n in sorted(
                block['by_campaign'].items(), key=lambda kv: -kv[1])),
            'oldest_text': _stamp_text(block.get('oldest')),
            'oldest_age_text': _age_text(block.get('oldest_age_s')),
        })
    total = doc.get('total') or 0
    shown_from = offset + 1 if rows else 0
    shown_to = offset + len(rows)
    as_of = doc.get('as_of') or {}
    completed = as_of.get('completed_pass') or {}
    running = as_of.get('running_pass') or {}
    params = {'rse': rse, 'campaign': campaign, 'state': state}
    return render(request, 'pcs/storage_listings.html', {
        'listing': listing,
        'title': titles[listing],
        'tabs': tabs,
        'filters': filters,
        'active_filters': active_filters,
        'clear_all_url': _storage_url(listing),
        'rows': rows,
        'by_rse': by_rse,
        'total': total,
        'shown_from': shown_from,
        'shown_to': shown_to,
        'prev_url': (_storage_url(listing, offset=max(0, offset - _STORAGE_PAGE_LIMIT), **params)
                     if offset > 0 else ''),
        'next_url': (_storage_url(listing, offset=doc['next_offset'], **params)
                     if doc.get('next_offset') else ''),
        'csv_url': _storage_url(listing, format='csv', **params),
        'names_url': _storage_url(listing, format='names', **params),
        'completed_pass': completed,
        'running_pass': running,
        'population_built_at': doc.get('population_built_at'),
        'population_age_text': _age_text(doc.get('population_age_s')),
        'population_refreshing': doc.get('population_refreshing'),
        'population_pass': ((doc.get('population_as_of') or {}).get('completed_pass')
                            or {}).get('id'),
        'update_url': _storage_url(listing, refresh=1, **params),
        'threshold_hours': doc.get('threshold_hours'),
        'error': error,
    })


def _storage_download(listing, rse, campaign, state, fmt):
    """The whole filtered listing as a CSV, or as bare DID names one per
    line (ghosts), the form handed to the Rucio administrators."""
    import csv
    import io
    from django.http import HttpResponse
    from swf_epicprod.analytics.storage_listings import listing as _listing

    rows, offset = [], 0
    while True:
        doc = _listing(listing, rse=rse, campaign=campaign, state=state,
                       limit=1000, offset=offset)
        if doc.get('error'):
            return HttpResponse(doc['error'], status=503,
                                content_type='text/plain')
        rows.extend(doc.get('rows') or [])
        if not doc.get('next_offset'):
            break
        offset = doc['next_offset']
    stem = '-'.join(p for p in ('storage', listing, rse, campaign, state) if p)
    if fmt == 'names':
        key = 'name' if listing == 'ghosts' else 'dataset'
        body = ''.join(f"epic:{r[key]}\n" for r in rows)
        response = HttpResponse(body, content_type='text/plain; charset=utf-8')
        response['Content-Disposition'] = f'attachment; filename="{stem}.txt"'
        return response
    columns = _STORAGE_CSV_COLUMNS[listing]
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(columns)
    for r in rows:
        values = []
        for c in columns:
            v = r.get(c)
            if isinstance(v, dict):
                v = ';'.join(f'{k}:{x}' for k, x in sorted(v.items()))
            values.append('' if v is None else v)
        writer.writerow(values)
    response = HttpResponse(out.getvalue(), content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = f'attachment; filename="{stem}.csv"'
    return response


@_login_required_flash
def pcs_catalog_promote_current(request):
    """POST handler for the producing tab's 'Make <campaign> current'
    button — the lifecycle rotation, one atomic operator action: the
    named campaign becomes current, the incumbent current becomes last,
    the incumbent last becomes past. Detection is automatic (the derived
    producing status); the transition is always this human click.
    """
    from django.db import transaction

    from monitor_app.epicprod_logging import log_epicprod_action

    if request.method != 'POST':
        return _post_only_redirect(
            request, reverse('pcs:pcs_catalog'),
            action_label='Make current')
    name = (request.POST.get('name') or '').strip()
    target = Campaign.objects.filter(name=name).first()
    if target is None:
        messages.error(request, f'No campaign named {name!r}.')
        return redirect(reverse('pcs:pcs_catalog'))
    if target.lifecycle == 'current':
        messages.info(request, f'{name} is already current.')
        return redirect(reverse('pcs:pcs_catalog'))
    incumbent = (Campaign.objects.filter(lifecycle='current')
                 .exclude(pk=target.pk).first())
    if incumbent and not _promotion_forward(name, incumbent.name):
        messages.error(
            request,
            f'{name} is not newer than current campaign {incumbent.name}; '
            'rotation only moves forward.')
        return redirect(reverse('pcs:pcs_catalog'))
    moves = []
    with transaction.atomic():
        for camp in Campaign.objects.filter(lifecycle='last').exclude(pk=target.pk):
            camp.lifecycle = 'past'
            camp.save(update_fields=['lifecycle', 'updated_at'])
            moves.append(f'{camp.name} -> past')
        for camp in Campaign.objects.filter(lifecycle='current').exclude(pk=target.pk):
            camp.lifecycle = 'last'
            camp.save(update_fields=['lifecycle', 'updated_at'])
            moves.append(f'{camp.name} -> last')
        target.lifecycle = 'current'
        target.save(update_fields=['lifecycle', 'updated_at'])
        moves.append(f'{name} -> current')
    summary = '; '.join(reversed(moves))
    log_epicprod_action(
        'web', 'campaign_promoted',
        subject_type='campaign', subject_key=name,
        username=getattr(request.user, 'username', '') or '',
        sublevel='high', live_default=True,
        message=f'campaign lifecycle rotation: {summary}')
    messages.success(request, f'Campaign rotation: {summary}')
    return redirect(reverse('pcs:pcs_catalog'))


@_login_required_flash
def pcs_catalog_instancing_execute(request):
    """POST handler for the producing tab's instancing action: populate
    the target campaign's working catalog from the source campaign. The
    plan is recomputed at execution — the page's rendering is the review,
    the fresh computation is the guard."""
    from .instancing import execute_campaign_instancing

    if request.method != 'POST':
        return _post_only_redirect(
            request, reverse('pcs:pcs_catalog'),
            action_label='Campaign instancing')
    source = (request.POST.get('source') or '').strip()
    target = (request.POST.get('target') or '').strip()
    return_lifecycle = (request.POST.get('return_lifecycle') or '').strip()
    if return_lifecycle not in ('producing', 'future'):
        return_lifecycle = 'producing'
    back = (reverse('pcs:pcs_catalog')
            + f'?lifecycle={return_lifecycle}&campaign={target}')
    # The target may have no row yet only when it is the batch-derived
    # next campaign (the future tab's plan); execution creates that row.
    target_known = (
        Campaign.objects.filter(name=target).exists()
        or (_next_campaign_hint() or {}).get('name') == target)
    if not (Campaign.objects.filter(name=source).exists() and target_known):
        messages.error(request, f'Unknown campaign in {source!r} -> {target!r}.')
        return redirect(reverse('pcs:pcs_catalog'))
    if not _promotion_forward(target, source):
        messages.error(
            request,
            f'Instancing {source} -> {target} refused: the target campaign '
            'must be newer than the source.')
        return redirect(reverse('pcs:pcs_catalog'))
    result = execute_campaign_instancing(
        source, target,
        created_by=getattr(request.user, 'username', '') or '')
    s = result['summary']
    msg = (f"Instancing {source} -> {target}: {s['minted_editions']} "
           f"edition(s) minted, {s['merged_tasks']} task(s) adopted; "
           f"{s['hold']} held, {s['final']} final, {s['unresolved']} "
           f"unresolved left to curation.")
    if result['errors']:
        messages.warning(request, msg + f" {len(result['errors'])} error(s): "
                         + '; '.join(result['errors'][:3]))
    else:
        messages.success(request, msg)
    return redirect(back)


@_login_required_flash
def pcs_catalog_past_update(request):
    """POST handler for the 'Update from epic-prod' button on the Past tab.

    Runs the past-campaign output ingest (FULL + RECO 2026 versions from
    the cloned epic-prod docs tree) and redirects back to the catalog
    Past view with a flash summary. POST-only.
    """
    if request.method != 'POST':
        return _post_only_redirect(
            request,
            reverse('pcs:pcs_catalog') + '?lifecycle=past',
            action_label='Update from epic-prod')
    from .services import import_epic_prod_past_campaigns, ServiceError
    try:
        summary = import_epic_prod_past_campaigns(
            created_by=getattr(request.user, 'username', '') or 'past_import',
        )
    except (ServiceError, FileNotFoundError, OSError) as e:
        messages.error(request, f'Past-campaign import failed: {e}')
        return redirect(reverse('pcs:pcs_catalog') + '?lifecycle=past')
    msg = (f'epic-prod past import: {summary["created"]} new, '
           f'{summary["updated"]} updated, '
           f'across {summary["campaigns"]} campaigns, '
           f'{len(summary["errors"])} errors '
           f'(of {summary["rows"]} rows)')
    if summary['errors']:
        messages.warning(request, msg)
    else:
        messages.success(request, msg)
    return redirect(reverse('pcs:pcs_catalog') + '?lifecycle=past')


def assessment_register_rows(campaign_name, kinds):
    """Registered assessments for a campaign family from the local
    assessment_register action series (the same production-owned
    registration record _verdict_standing and the freshness check use)
    — no remote call in the render path. Pre-family registrations
    (subject_key 26.07.0) match through the family prefix."""
    from monitor_app.models import AppLog
    from .name_tokens import campaign_family
    family = campaign_family(campaign_name)
    names = list(dict.fromkeys([campaign_name, family]))
    name_q = Q(extra_data__subject_key__in=names)
    if family:
        name_q |= Q(extra_data__subject_key__startswith=family + '.')
    return (AppLog.objects.filter(
        name_q,
        app_name='epicprod',
        extra_data__action='assessment_register',
        extra_data__outcome='ok',
        extra_data__assessment_kind__in=kinds)
        .exclude(extra_data__contains={'quarantined': True})
        .order_by('-timestamp')
        .values('timestamp', 'extra_data'))


def assessment_human_url(campaign_name, kind, date):
    """Human-addressed assessment URL (campaign + kind + ET date or
    'latest') — the house URL form; the UUID route remains for stored
    links."""
    import logging
    try:
        return reverse('monitor_app:ai_content_by_name',
                       args=[campaign_name, kind, date])
    except Exception as e:
        logging.getLogger(__name__).warning(
            'assessment URL reverse failed for %s/%s/%s: %s',
            campaign_name, kind, date, e)
        return ''


def _latest_daily_assessment(campaign_name):
    """Latest registered daily AI assessment for a campaign, plus a link
    to the most recent weekly. Returns None when the campaign has no
    registered daily."""
    if not campaign_name:
        return None
    row = assessment_register_rows(
        campaign_name, ['daily', 'nightly']).first()
    if not row:
        return None
    extra = row['extra_data'] or {}
    report_date = timezone.localtime(row['timestamp']).date().isoformat()
    weekly = assessment_register_rows(campaign_name, ['weekly']).first()
    return {
        'campaign': campaign_name,
        'verdict': str(extra.get('verdict') or ''),
        'narration': str(extra.get('narration') or ''),
        'title': str(extra.get('report_title') or ''),
        'url': assessment_human_url(campaign_name, 'daily', report_date),
        'weekly_url': (assessment_human_url(campaign_name, 'weekly', 'latest')
                       if weekly else ''),
        'timestamp': row['timestamp'],
    }


def pcs_catalog(request):
    """Production Task Catalog — lifecycle-grouped task listing.

    Authenticated-only: the page hosts action buttons (CSV refresh,
    bulk actions, future per-task actions) whose POST handlers require
    sign-in. Catching auth at the GET prevents the silent-fail trap
    where an anonymous user sees buttons that quietly do nothing.
    """
    build_start = time.perf_counter() if CATALOG_BUILD_TIMING_ENABLED else None
    timings = [] if CATALOG_BUILD_TIMING_ENABLED else None
    filters = _timed(timings, 'parse filters', lambda: _parse_catalog_filters(request))
    if filters['queue'] or filters['site']:
        # What has been sent to an allocation is the page of production
        # tasks in flight; links made for the catalog land there.
        target = reverse('pcs:prod_tasks_in_flight')
        return redirect(target + ('?' + urlencode({'site': filters['site']}) if filters['site'] else ''))
    inflow = _campaigns_with_inflow()
    active_lifecycle = (request.GET.get('lifecycle') or '').strip()
    producing_campaign_name = ''
    if not active_lifecycle:
        # Lifecycle-independent campaign link (?campaign=NAME): resolve
        # the tab at request time, so stored links (assessment subjects,
        # bookmarks) never go stale when a campaign's lifecycle moves.
        # A patch-level name falls back to its family, so pre-family
        # links (?campaign=26.07.0) keep resolving.
        from .name_tokens import campaign_family
        requested = (request.GET.get('campaign') or '').strip()
        for candidate in dict.fromkeys(
                [requested, campaign_family(requested)] if requested else []):
            if any(camp.name == candidate for camp, _ in inflow):
                active_lifecycle = 'producing'
                producing_campaign_name = candidate
                break
            requested_campaign = (Campaign.objects
                                  .filter(name=candidate)
                                  .only('lifecycle').first())
            if requested_campaign:
                active_lifecycle = requested_campaign.lifecycle
                break
    if active_lifecycle == 'producing':
        if not producing_campaign_name:
            producing_campaign_name = (request.GET.get('campaign') or '').strip()
        if not any(camp.name == producing_campaign_name
                   for camp, _ in inflow):
            # Not actually producing (no fresh inflow): fall back to the
            # campaign's stored lifecycle tab instead of rendering a
            # producing page with nothing behind it.
            stored = (Campaign.objects.filter(name=producing_campaign_name)
                      .only('lifecycle').first())
            active_lifecycle = (stored.lifecycle
                                if stored and stored.lifecycle in LIFECYCLE_KEYS
                                else 'current')
            producing_campaign_name = ''
    elif active_lifecycle not in LIFECYCLE_KEYS:
        active_lifecycle = 'current'
    catalog_view = (request.GET.get('view') or 'catalog').strip()
    if active_lifecycle != 'current' or catalog_view not in ('catalog', 'progress'):
        catalog_view = 'catalog'

    campaigns_by_lifecycle = _timed(
        timings,
        'campaign lifecycle query',
        lambda: {
            k: list(
                Campaign.objects
                .filter(lifecycle=k)
                .only('id', 'name', 'lifecycle', 'start_date', 'created_at')
                .order_by('name')
            )
            for k in LIFECYCLE_KEYS
        },
        detail_fn=lambda value: f'{sum(len(v) for v in value.values())} campaigns',
    )
    def _tab_detail(key, camps):
        if key == 'past':
            return ''
        return ', '.join(c.name for c in camps)
    def _tab(key, label, color):
        return {'key': key, 'label': label, 'color': color,
                'campaigns': campaigns_by_lifecycle[key],
                'detail': _tab_detail(key, campaigns_by_lifecycle[key]),
                'url': f'?lifecycle={key}',
                'active': active_lifecycle == key}
    lifecycle_tabs = [
        _tab('past', 'Past', 'secondary'),
        _tab('last', 'Last', 'last-green'),
    ]
    # Derived producing tabs: campaigns with fresh Rucio inflow, whatever
    # their stored lifecycle — current by the data's definition, so they
    # dress like Current. Placed left of Current: producing campaigns are
    # the current campaign's predecessors on the timeline.
    for camp, arrivals in inflow:
        lifecycle_tabs.append({
            'key': 'producing',
            'label': 'Producing',
            'color': 'success',
            'campaigns': [camp],
            'detail': camp.name,
            'url': f'?lifecycle=producing&campaign={camp.name}',
            'active': (active_lifecycle == 'producing'
                       and producing_campaign_name == camp.name),
        })
    lifecycle_tabs.append(_tab('current', 'Current', 'success'))
    next_hint = _next_campaign_hint()
    future_tab = _tab('future', 'Future', 'primary')
    if next_hint and not future_tab['detail']:
        future_tab['detail'] = next_hint['name']
    lifecycle_tabs.append(future_tab)

    # Past lifecycle: per-release view of output datasets. Each release
    # is one SW version (e.g. 26.04.1) covering up to two stages
    # (FULL=Simu, RECO=Reco). ?release=<v> picks one release; default is
    # the most recent. ?release=all spans every past release; release=
    # all_2025 / all_2026 spans that year. ?stage=FULL|RECO filters
    # within the chosen release set.
    #
    # Last lifecycle reuses the same path with release pinned to the
    # Last campaign's name (e.g. 26.04.1) and adds the Rucio timeline
    # plot above the table — a hybrid of Past's row model and Current's
    # snapshot view.
    if active_lifecycle in ('past', 'last', 'future', 'producing'):
        # Campaigns are bare-named (one row per version). Releases in this
        # view = versions that actually carry past-output rows, independent
        # of the lifecycle slot the campaign occupies — the current campaign
        # legitimately holds the ingested record of its pre-PanDA production.
        # The Future tab lists only future-slot campaigns' produced rows.
        rows_by_campaign = dict(
            ProdTask.objects
            .filter(status='past_output')
            .values_list('campaign__name')
            .annotate(Count('id'))
        )
        if active_lifecycle == 'future':
            future_names = {c.name for c in campaigns_by_lifecycle['future']}
            producing_names = {n for n in rows_by_campaign if n in future_names}
        else:
            producing_names = set(rows_by_campaign)
        # Time flows left to right; releases ordered ASC.
        release_versions = sorted(producing_names)
        def _version_year(v):
            head = v.split('.', 1)[0]
            return ('20' + head) if head.isdigit() and len(head) == 2 else ''
        # {'2025': [versions...], '2026': [...]} in ASC release order.
        releases_by_year = {}
        for v in release_versions:
            yr = _version_year(v)
            if yr:
                releases_by_year.setdefault(yr, []).append(v)
        # Year groups listed newest-first (2026 then 2025) per Torre's
        # preference; releases within each year stay ASC.
        years_sorted = sorted(releases_by_year.keys(), reverse=True)

        if active_lifecycle == 'last':
            # Pin release to the Last campaign's version; no nav. The
            # campaign name is the bare version ('26.04.1') and carries
            # both stages' rows.
            last_camps = campaigns_by_lifecycle['last']
            active_release = last_camps[0].name if last_camps else ''
        elif active_lifecycle == 'producing':
            # Pin release to the producing campaign the tab names.
            active_release = producing_campaign_name
        else:
            requested_release = (request.GET.get('release') or '').strip()
            if requested_release == 'all':
                active_release = 'all'
            elif (requested_release.startswith('all_')
                  and requested_release[4:] in years_sorted):
                active_release = requested_release
            elif requested_release in release_versions:
                active_release = requested_release
            else:
                # Default landing = most recent release (last in ASC).
                active_release = release_versions[-1] if release_versions else ''

        requested_stage = (request.GET.get('stage') or '').strip().upper()
        active_stage = requested_stage if requested_stage in ('FULL', 'RECO') else ''

        if active_release == 'all':
            wanted_versions = set(release_versions)
        elif active_release.startswith('all_'):
            wanted_versions = set(releases_by_year.get(active_release[4:], []))
        else:
            wanted_versions = {active_release}
        selected_names = {n for n in producing_names if n in wanted_versions}
        selected_campaigns = list(Campaign.objects.filter(name__in=selected_names))

        # Stage-facet counts from each row's produced-output stage
        # (outputs[0].stage — one entry per past-output row).
        stage_rows = (
            ProdTask.objects
            .filter(campaign__name__in=selected_names, status='past_output')
            .values_list('overrides__outputs__0__stage')
            .annotate(Count('id'))
        )
        stage_counts = {'all': 0, 'FULL': 0, 'RECO': 0}
        for stage_value, n in stage_rows:
            stage_counts['all'] += n
            if stage_value in ('FULL', 'RECO'):
                stage_counts[stage_value] += n

        past_tasks_qs = (
            ProdTask.objects
            .select_related(
                'campaign', 'dataset', 'dataset__physics_tag',
                'dataset__evgen_tag', 'dataset__simu_tag',
                'dataset__reco_tag', 'dataset__background_tag',
            )
            .filter(campaign__name__in=selected_names, status='past_output')
            .order_by('campaign__name', 'dataset__dataset_name')
        )
        if active_stage:
            past_tasks_qs = past_tasks_qs.filter(
                overrides__outputs__0__stage=active_stage)
        past_tasks = _annotate_task_questionnaire_matches(list(past_tasks_qs))

        # Aggregates from the stage-keyed past_summary, respecting the
        # stage filter.
        def _summary_total(campaign, key):
            past_summary = (campaign.data or {}).get('past_summary') or {}
            if not isinstance(past_summary, dict):
                return 0
            stages = [active_stage] if active_stage else list(past_summary)
            return sum((past_summary.get(s) or {}).get(key, 0)
                       for s in stages if isinstance(past_summary.get(s), dict))
        agg_files = sum(_summary_total(c, 'file_count') for c in selected_campaigns)
        agg_size = sum(_summary_total(c, 'data_size_bytes') for c in selected_campaigns)

        # Year groups for the template's per-year nav blocks.
        release_year_groups = [
            {'year': yr, 'versions': releases_by_year[yr],
             'all_key': f'all_{yr}'}
            for yr in years_sorted
        ]

        # Last lifecycle add-on: Rucio snapshot/timeline + Make-last
        # selector + unmatched details, layered on top of the
        # past-style table.
        rucio_timeline = None
        rucio_unmatched = []
        rucio_unmatched_campaign = ''
        rucio_detected = []
        rucio_current_name = ''
        if active_lifecycle == 'producing':
            # The producing tab gets the same arrivals timeline plot;
            # its snapshot rides the same refresh as current/last.
            from .services import load_rucio_timeline
            rucio_timeline = load_rucio_timeline(producing_campaign_name)
        if active_lifecycle == 'last':
            last_camps = campaigns_by_lifecycle['last']
            target = last_camps[0] if last_camps else None
            if target is not None:
                from .services import load_rucio_timeline
                rucio_timeline = load_rucio_timeline(target.name)
                target_data = _campaign_data(target)
                rucio_unmatched = target_data.get('rucio_unmatched', []) or []
                rucio_unmatched_campaign = target.name
                rucio_detected = target_data.get('detected_releases', []) or []
                rucio_current_name = target.name
            else:
                # No Last set yet — borrow detected releases from
                # current so the operator has options to pick from.
                cur = campaigns_by_lifecycle['current'][0] if campaigns_by_lifecycle['current'] else None
                rucio_detected = _campaign_data(cur).get('detected_releases', []) if cur else []
                rucio_current_name = cur.name if cur else ''

        producing_arrivals = None
        promote_cascade_note = ''
        promote_eligible = False
        last_is_producing = False
        producing_banner_name = producing_campaign_name
        producing_task_mix = None
        producing_table_html = None
        instancing = None
        # Unified-view convergence: last and single-release past render
        # the same curated table as Current; multi-campaign aggregates
        # ('all', year spans) keep the outputs table, their genuine role.
        tab_last_activity = ''
        if active_lifecycle == 'last' and campaigns_by_lifecycle['last']:
            tab_last_activity = _campaign_last_activity(
                campaigns_by_lifecycle['last'][0])
            producing_table_html, _, _ = _cached_current_task_list_html(
                campaigns_by_lifecycle['last'][0], 'catalog', {}, None,
                timings=timings, rebuild_on_miss=True)
        elif (active_lifecycle == 'past' and active_release
              and active_release != 'all'
              and not active_release.startswith('all_')):
            release_camp = Campaign.objects.filter(
                name=active_release).first()
            if release_camp is not None:
                producing_table_html, _, _ = _cached_current_task_list_html(
                    release_camp, 'catalog', {}, None,
                    timings=timings, rebuild_on_miss=True)
        elif active_lifecycle == 'future':
            # The next campaign gets the producing tab's instancing
            # treatment the moment it is detected: an existing
            # future-lifecycle row, or the version pending disposition
            # batches name (next_campaign_hint) before any row exists.
            candidates = [c.name for c in campaigns_by_lifecycle['future']]
            if next_hint:
                candidates.append(next_hint['name'])
            candidates = [n for n in candidates if _version_tuple(n)]
            current_names = [c.name for c in campaigns_by_lifecycle['current']]
            target_name = max(candidates, key=_version_tuple) if candidates else ''
            # Source: a producing campaign ahead of current seeds the next
            # campaign — it will be current by population time, its
            # promotion merely pending a human click; else current itself.
            source_name = current_names[0] if current_names else ''
            for camp, _arr in inflow:
                if (camp.name != target_name and _version_tuple(camp.name)
                        and (not source_name or _version_tuple(camp.name)
                             > _version_tuple(source_name))):
                    source_name = camp.name
            if target_name and source_name and target_name != source_name:
                instancing = _instancing_context(source_name, target_name)
                future_camp = Campaign.objects.filter(name=target_name).first()
                if future_camp is not None:
                    producing_table_html, _, _ = _cached_current_task_list_html(
                        future_camp, 'catalog', {}, None,
                        timings=timings, rebuild_on_miss=True)
        if active_lifecycle == 'producing':
            producing_arrivals = dict(next(
                (arr for camp, arr in inflow
                 if camp.name == producing_campaign_name), {}))
            promote_cascade_note = _promote_cascade_note(
                campaigns_by_lifecycle, producing_campaign_name)
            producing_camp = Campaign.objects.filter(
                name=producing_campaign_name).first()
            if producing_camp is not None:
                tab_last_activity = _campaign_last_activity(producing_camp)
            producing_task_mix = dict(
                ProdTask.objects.filter(campaign__name=producing_campaign_name)
                .values_list('status').annotate(Count('id')))
            # The unified curated view (CAMPAIGN_CONTINUUM.md): the
            # producing campaign renders the same task table as Current.
            if producing_camp is not None:
                producing_table_html, _, _ = _cached_current_task_list_html(
                    producing_camp, 'catalog', {}, None, timings=timings,
                    rebuild_on_miss=True)
            # Populate and promote exist for the pre-promotion state only:
            # a NEWER campaign producing ahead of its promotion click
            # (_promotion_forward).
            current_names = [c.name for c in campaigns_by_lifecycle['current']]
            promote_eligible = _promotion_forward(
                producing_campaign_name,
                current_names[0] if current_names else '')
            if (current_names and producing_campaign_name not in current_names
                    and promote_eligible):
                instancing = _instancing_context(current_names[0],
                                                 producing_campaign_name)
        if active_lifecycle == 'last' and campaigns_by_lifecycle['last']:
            last_name = campaigns_by_lifecycle['last'][0].name
            last_arr = next((arr for camp, arr in inflow
                             if camp.name == last_name), None)
            if last_arr is not None:
                # The Last campaign is still producing (fresh inflow):
                # same active treatment as the Producing tab — arrivals
                # banner, task mix, and the assessment strip.
                last_is_producing = True
                producing_banner_name = last_name
                producing_arrivals = dict(last_arr)
                producing_task_mix = dict(
                    ProdTask.objects.filter(campaign__name=last_name)
                    .values_list('status').annotate(Count('id')))

        return render(request, 'pcs/pcs_catalog_past.html', {
            'show_tabs': True,
            'campaign_assessment': (
                _latest_daily_assessment(producing_banner_name)
                if (active_lifecycle == 'producing' or last_is_producing)
                else None),
            'last_is_producing': last_is_producing,
            'producing_banner_name': producing_banner_name,
            'next_campaign_hint': (next_hint
                                   if active_lifecycle == 'future' else None),
            'producing_campaign': producing_campaign_name,
            'producing_arrivals': producing_arrivals,
            'promote_eligible': promote_eligible,
            'tab_last_activity': tab_last_activity,
            'producing_task_mix': producing_task_mix,
            'task_list_html': producing_table_html,
            'promote_cascade_note': promote_cascade_note,
            'instancing': instancing,
            'active_lifecycle': active_lifecycle,
            'lifecycle_tabs': lifecycle_tabs,
            'release_versions': release_versions,
            'release_year_groups': release_year_groups,
            'active_release': active_release,
            'active_stage': active_stage,
            'stage_counts': stage_counts,
            'selected_campaign_count': len(selected_campaigns),
            'aggregate_file_count': agg_files,
            'aggregate_data_size': agg_size,
            'tasks': past_tasks,
            'rucio_timeline_json': json.dumps(rucio_timeline) if rucio_timeline else 'null',
            'rucio_unmatched': rucio_unmatched,
            'rucio_unmatched_campaign': rucio_unmatched_campaign,
            'rucio_detected': rucio_detected,
            'rucio_current_name': rucio_current_name,
        })

    # Rucio arrivals timeline for the current campaign (when a snapshot
    # exists). Surfaced at the top of the page as a Plotly chart.
    rucio_timeline = None
    rucio_unmatched = []
    rucio_unmatched_campaign = ''
    rucio_detected = []
    rucio_current_name = ''
    evgen_rucio_unmatched = []
    evgen_rucio_checked_at = ''
    if active_lifecycle == 'current':
        camp_list = campaigns_by_lifecycle['current']
        target = camp_list[0] if camp_list else None
        if target is not None:
            from .services import load_rucio_timeline
            rucio_timeline = _timed(
                timings,
                'Rucio timeline cached read',
                lambda: load_rucio_timeline(target.name),
                detail_fn=lambda value: (
                    f'{len(value.get("dates") or [])} bins'
                    if value else 'missing'
                ),
            )
            data_start = time.perf_counter()
            target_data = _campaign_data(target)
            rucio_unmatched = target_data.get('rucio_unmatched', []) or []
            rucio_unmatched_campaign = target.name
            # The current tab offers only genuinely NEW detected releases
            # (a one-click switch forward): newer than current AND not
            # already occupying a catalog lifecycle slot — a retired
            # interim (26.06.0, past) is never re-promoted, and older
            # releases' content lives under Past.
            current_version = _version_tuple(target.name)
            known_names = set(Campaign.objects.exclude(lifecycle='future')
                              .values_list('name', flat=True))
            rucio_detected = [
                r for r in (target_data.get('detected_releases', []) or [])
                if current_version and _version_tuple(r.get('version'))
                and _version_tuple(r.get('version')) > current_version
                and r.get('version') not in known_names
            ]
            rucio_current_name = target.name
            evgen_rucio_unmatched = target_data.get('evgen_rucio_unmatched', []) or []
            evgen_rucio_checked_at = target_data.get('evgen_rucio_checked_at', '')
            _timing_record(
                timings,
                'Rucio cached metadata read',
                data_start,
                detail=f'{len(rucio_unmatched)} unmatched, {len(evgen_rucio_unmatched)} EVGEN unmatched',
            )

    progress_snapshot = None
    progress_refresh_requested = request.GET.get('refresh') == '1'
    progress_refreshed_for_request = False
    progress_refresh_error = ''
    progress_campaign = campaigns_by_lifecycle['current'][0] if campaigns_by_lifecycle['current'] else None
    if progress_campaign is not None:
        from .services import load_campaign_progress_snapshot
        progress_snapshot = _timed(
            timings,
            'progress snapshot cached read',
            lambda: load_campaign_progress_snapshot(progress_campaign),
            detail_fn=lambda value: (
                'generated_at=' + str((value or {}).get('generated_at') or '')
                if value else 'missing'
            ),
        )
    rucio_json = _timed(
        timings,
        'Rucio chart JSON encode',
        lambda: json.dumps(rucio_timeline) if rucio_timeline else 'null',
        detail_fn=lambda value: f'{len(value)} bytes',
    )
    requestor_options = _timed(
        timings,
        'requestor filter options',
        _requestor_options,
        detail_fn=lambda value: f'{len(value)} options',
    )
    propagation_last_comment = ''
    if request.user.is_authenticated:
        from monitor_app.models import UserPreference
        propagation_last_comment = UserPreference.get_prefs(
            request.user.username).get('propagation_last_comment', '')
    current_camp = (campaigns_by_lifecycle['current'][0]
                    if campaigns_by_lifecycle['current'] else None)
    context = {
        'propagation_last_comment': propagation_last_comment,
        'tasks': [],
        'ai_executed_names': _executed_proposal_names(),
        'current_last_activity': (_campaign_last_activity(current_camp)
                                  if current_camp else ''),
        'campaign_assessment': (_latest_daily_assessment(current_camp.name)
                                if current_camp else None),
        'promote_offers': [
            {'name': camp.name,
             'note': _promote_cascade_note(campaigns_by_lifecycle, camp.name)}
            for camp, _ in inflow
            if _promotion_forward(
                camp.name, current_camp.name if current_camp else '')
        ],
        'show_tabs': True,
        'columns_mode': 'full',
        'catalog_view': catalog_view,
        'catalog_view_urls': {
            'catalog': _catalog_view_url(request, active_lifecycle, 'catalog'),
            'progress': _catalog_view_url(request, active_lifecycle, 'progress'),
        },
        'active_lifecycle': active_lifecycle,
        'lifecycle_tabs': lifecycle_tabs,
        'active_campaigns': campaigns_by_lifecycle[active_lifecycle],
        'progress_campaign_name': progress_campaign.name if progress_campaign else '',
        'focused_campaign': None,
        'focused_task_id': None,
        'filters': filters,
        'requestor_options': requestor_options,
        'status_choices': PRODTASK_STATUS_CHOICES,
        'form_action': reverse('pcs:pcs_catalog'),
        'rucio_timeline_json': rucio_json,
        'rucio_unmatched': rucio_unmatched,
        'rucio_unmatched_campaign': rucio_unmatched_campaign,
        'rucio_detected': rucio_detected,
        'rucio_current_name': rucio_current_name,
        'evgen_rucio_unmatched': evgen_rucio_unmatched,
        'evgen_rucio_checked_at': evgen_rucio_checked_at,
        'progress_snapshot': progress_snapshot,
        'progress_errors': (progress_snapshot or {}).get('errors') or [],
        'progress_generated_at': (progress_snapshot or {}).get('generated_at') or '',
        'progress_generated_by': (progress_snapshot or {}).get('generated_by') or '',
        'progress_refresh_requested': progress_refresh_requested,
        'progress_refreshed_for_request': progress_refreshed_for_request,
        'progress_refresh_error': progress_refresh_error,
    }
    task_list_html, task_list_cache_hit, task_list_cache_meta = _cached_current_task_list_html(
        progress_campaign, catalog_view, context, progress_snapshot, timings=timings)
    context['task_list_html'] = task_list_html
    context['task_list_cache_hit'] = task_list_cache_hit
    context['task_list_cache_rendered_at'] = task_list_cache_meta.get('rendered_at') or ''
    context['task_list_cache_stale'] = bool(task_list_cache_meta.get('stale'))
    context['task_list_cache_miss_suppressed'] = bool(
        task_list_cache_meta.get('cache_miss_suppressed'))
    if CATALOG_BUILD_TIMING_ENABLED:
        context['catalog_timing_rows'] = timings
        context['catalog_timing_total_ms'] = _timing_ms(time.perf_counter() - build_start)
    return render(request, 'pcs/pcs_catalog.html', context)


def prod_tasks_list(request):
    """Send the task list to the compose view's Tasks tab, which replaced it.

    Nothing in the interface linked here; the tasks a person browses are the
    compose view's left pane.
    """
    return redirect(f"{reverse('pcs:prod_task_compose')}?tab=tasks")


def prod_tasks_datatable_ajax(request):
    col_names = ['name', 'status', 'dataset__dataset_name', 'prod_config__name',
                 'created_by', 'updated_at']
    dt = DataTablesProcessor(request, col_names, default_order_column=5, default_order_direction='desc')

    qs = ProdTask.objects.select_related('dataset', 'prod_config')
    records_total = qs.count()
    search_fields = ['name', 'description', 'dataset__composed_name', 'dataset__dataset_name', 'prod_config__name', 'created_by']
    qs = dt.apply_search(qs, search_fields)
    records_filtered = qs.count()
    qs = qs.order_by(dt.get_order_by())
    page = dt.apply_pagination(qs)

    status_colors = {'draft': 'secondary', 'ready': 'primary', 'submitted': 'info',
                     'completed': 'success', 'failed': 'danger'}
    data = []
    for t in page:
        detail_url = reverse('pcs:prod_task_detail', args=[t.composed_name])
        color = status_colors.get(t.status, 'secondary')
        data.append([
            f'<a href="{detail_url}">{t.composed_name}</a>',
            f'<span class="badge bg-{color}">{t.status}</span>',
            t.dataset.dataset_name,
            t.prod_config.name,
            t.created_by,
            format_datetime(t.updated_at),
        ])

    return dt.create_response(data, records_total, records_filtered)


def prod_task_detail(request, name):
    """Send a task URL to the compose view, which is where a task is worked.

    The compose view is the canonical surface for reaching a task from
    anywhere else (PCS.md, "Linking to datasets"). This route survives only
    to carry the links that already exist — the campaign-delivery task_url,
    stale bookmarks, and search — onto that surface. It resolves the name so
    a legacy or raw name still lands on the right task.
    """
    from .services import resolve_prodtask
    try:
        task = resolve_prodtask(
            name, ProdTask.objects.select_related('dataset'))
    except ProdTask.DoesNotExist:
        raise Http404(f"No task {name!r}")
    return redirect(
        f"{reverse('pcs:prod_task_compose')}"
        f"?tab=tasks&selected={urlquote(task.composed_name)}")


def _retired_prod_task_detail(request, name):
    from .commands import build_evgen_task_params
    from .services import resolve_prodtask
    try:
        task = resolve_prodtask(name, ProdTask.objects.select_related(
            'dataset', 'dataset__physics_tag', 'dataset__evgen_tag',
            'dataset__simu_tag', 'dataset__reco_tag', 'prod_config',
        ).prefetch_related('panda_tasks'))
    except ProdTask.DoesNotExist:
        raise Http404(f"No task {name!r}")
    # Canonical task URL is the composed name; 301 a legacy/raw-name or stale
    # /tasks/<pk>/ inbound to it so a pk is never a resting URL.
    if name != task.composed_name:
        return redirect('pcs:prod_task_detail', name=task.composed_name, permanent=True)
    try:
        task_params = build_evgen_task_params(task)
        task_params_json = json.dumps(task_params, indent=2, sort_keys=False, default=str)
        task_params_error = None
    except Exception as e:
        task_params_json = None
        task_params_error = str(e)
    can_operate = request.user.is_authenticated
    return render(request, 'pcs/prod_task_detail.html', {
        'task': task,
        'task_params_json': task_params_json,
        'task_params_error': task_params_error,
        'can_operate': can_operate,
        'panda_tasks': services.panda_tasks_summary(task, include_live=True),
        'can_submit': can_operate and task.panda_task_id is None and task.status in ('draft', 'ready'),
        'can_reset_submission': False,
    })


def prod_task_compose(request):
    """Two-pane compose UI for building production tasks.

    The page is scoped to ONE campaign — the current campaign by default, or the
    campaign of the ?selected=<name> task. Only that campaign's tasks, and the
    datasets they use, are shipped inline; cross-campaign and historical browsing
    is the full catalog's job (linked from the page caption). Per-item heavy
    detail (tag parameters, EVGEN submission spec, cached commands) is still omitted and
    hydrated on open (prod_task_compose_dataset_detail / _task_detail).
    """
    # Resolve the campaign first — it scopes the whole page. Default = the
    # current campaign; a ?selected=<name> task in another campaign follows that
    # task's campaign.
    selected_name = request.GET.get('selected') or None
    focused_task = None
    ambiguous_matches = None
    if selected_name:
        from .services import AmbiguousIdentity, resolve_prodtask
        try:
            focused_task = resolve_prodtask(
                selected_name, ProdTask.objects.select_related('campaign', 'dataset'))
        except AmbiguousIdentity as exc:
            ambiguous_matches = [
                {
                    'composed_name': t.composed_name,
                    'name': t.name,
                    'status': t.status,
                    'jedi_task_id': t.panda_task_id,
                }
                for t in exc.matches
            ]
        except ProdTask.DoesNotExist:
            focused_task = None
    # Hand the JS the canonical composed name as the selection key (it resolves
    # composed-name-or-legacy), so a legacy-name or pk ?selected still focuses.
    if focused_task is not None:
        selected_name = focused_task.composed_name
    campaign = focused_task.campaign if (focused_task and focused_task.campaign) else None
    if campaign is None:
        campaign = Campaign.objects.filter(lifecycle='current').order_by('name').first()

    # Campaign-scoped task set — the single inline JSON source. Shipping every
    # campaign's tasks (and the ~4900 past_output archive rows) was what made
    # this page multi-MB and prone to proxy read timeouts.
    tasks_list = []
    if campaign is not None:
        tasks_list = list(
            ProdTask.objects.select_related(
                'dataset', 'dataset__physics_tag', 'dataset__evgen_tag',
                'dataset__simu_tag', 'dataset__reco_tag',
                'dataset__background_tag', 'dataset__physics_config',
                'prod_config', 'campaign', 'request',
            ).filter(campaign=campaign).order_by('-updated_at')
        )
    # Light task entries: EVGEN submission spec, cached commands, the
    # overrides and the PanDA association rows omitted, hydrated on open
    # (prod_task_compose_task_detail); the focused task carries its own
    # so the auto-selected detail renders from the page. Readiness is
    # included so the detail panel can show submit-readiness without a
    # round trip, computed with the campaign plan read once: read per
    # task, with the plan and the related rows fetched per task, this
    # loop took 20 s and 3,000 queries for 1,100 tasks (2026-09-16).
    from .services import prodtask_readiness_problems, campaign_plan_get, standard_prodconfig_name
    plan = campaign_plan_get(campaign.name) if campaign is not None else {}
    # The standard configuration of each edition, read once per edition
    # rather than once per task (the effective configuration fills from it).
    editions = {str(t.dataset.detector_version or '').strip() for t in tasks_list if t.dataset_id}
    standard_by_name = {c.name: c for c in ProdConfig.objects.filter(
        name__in=[standard_prodconfig_name(e) for e in editions if e])}
    for t in tasks_list:
        edition = str(t.dataset.detector_version or '').strip() if t.dataset_id else ''
        t._campaign_standard_config = standard_by_name.get(standard_prodconfig_name(edition), False) if edition else False
    tasks_list = _annotate_task_questionnaire_matches(tasks_list)
    tasks_list = _annotate_task_pc_requests(tasks_list)
    tasks_list = annotate_pwg_priority(tasks_list)
    tasks_list = annotate_task_queue(tasks_list)
    pwg_marks = {m.path: int(m.priority)
                 for m in EvgenMark.objects.filter(priority__gt=0)}
    focused_id = focused_task.pk if focused_task is not None else None
    tasks_data = []
    for t in tasks_list:
        heavy = (t.pk == focused_id)
        tasks_data.append({
            'id': t.id,
            'name': t.name,
            # Canonical identity (stored dataset.composed_name); the JS keys and
            # links tasks on this, never on the pk or the legacy slash name.
            'composed_name': t.composed_name,
            'status': t.status,
            # PWG priority of the EVGEN input (1 = highest, 0 = unset), and
            # the per-path levels the detail's button row sets.
            'pwg_priority': t.pwg_priority,
            'evgen_priority': [
                {'path': p, 'priority': pwg_marks.get(p, 0)}
                for p in t.evgen_paths],
            # The recorded submission — the JS reads `submitted = !!t.panda_task_id`
            # to show the PanDA-task link + the operator Reset control. Omitting it
            # left every submitted task with only the Copy button on page load.
            'panda_task_id': t.panda_task_id,
            'panda_tasks': services.panda_tasks_summary(t) if heavy else None,
            'dataset_id': t.dataset_id,
            'dataset_name': t.dataset.dataset_name,
            'prod_config_id': t.prod_config_id,
            'prod_config_name': t.prod_config.name,
            'csv_file': t.csv_file,
            'overrides': (t.overrides or {}) if heavy else None,
            # A person's submission waiting in the ready buffer for the front.
            'queued': (t.overrides or {}).get('queued'),
            'ai_content': ai_content_summary(t.overrides or {}),
            'propagation': t.dataset.propagation if t.dataset_id else '',
            'proposal': ((t.dataset.metadata or {}).get('proposal')
                         if t.dataset_id else None),
            'description': t.description,
            'created_by': t.created_by,
            'readiness': prodtask_readiness_problems(t, plan=plan),
            'updated_at': format_datetime(t.updated_at),
            'questionnaire_matches': [
                {
                    'id': item['questionnaire'].pk,
                    'confidence': item.get('confidence') or '',
                    'reason': item.get('reason') or '',
                }
                for item in getattr(t, 'questionnaire_matches', [])
            ],
            # PC-projected production requests (CAMPAIGN_CONTINUUM.md):
            # the task reaches them through its physics configuration.
            'pc_requests': [
                {
                    'id': req.pk,
                    'requestor': req.requestor,
                    'nevents': req.nevents,
                    'description': req.description,
                    'issue_url': req.source_url,
                    # the request's priority, which the PWG priority row
                    # shows when the EVGEN input carries no mark
                    'priority': req.priority or 0,
                }
                for req in getattr(t, 'pc_requests', [])
            ],
        })

    # Datasets: those used by the in-scope tasks — campaign-coherent, and
    # keeps the past_output archive datasets off the page — plus the
    # campaign family's editions that no task uses yet. An edition composed
    # on the datasets page has no task by construction, and this page is
    # where its task is made; without it here, nothing could be.
    dataset_ids = {t.dataset_id for t in tasks_list}
    if campaign is not None:
        from .name_tokens import campaign_family
        family = campaign_family(campaign.name)
        dataset_ids.update(
            Dataset.objects.filter(
                Q(campaign=campaign) | Q(detector_version__startswith=family + '.'),
                prod_tasks__isnull=True,
            ).values_list('id', flat=True))
    datasets_qs = Dataset.objects.filter(id__in=dataset_ids).select_related(
        'physics_tag', 'evgen_tag', 'simu_tag', 'reco_tag', 'background_tag',
    ).order_by('-created_at')
    datasets_data = []
    for ds in datasets_qs:
        datasets_data.append({
            'id': ds.id,
            'dataset_name': ds.dataset_name,
            'did': ds.did,
            'scope': ds.scope,
            'detector_version': ds.detector_version,
            'detector_config': ds.detector_config,
            'stage': ds.stage,
            'external': ds.is_external,
            'source_kind': ds.source_kind,
            'source_location': ds.source_location,
            'validation_status': ds.validation_status,
            # tag .parameters and .metadata omitted from the light payload;
            # hydrated on open (prod_task_compose_dataset_detail). Labels +
            # descriptions stay for the list, search, and the diff.
            'physics_tag': {'label': ds.physics_tag.tag_label, 'description': ds.physics_tag.description},
            'evgen_tag': {'label': ds.evgen_tag.tag_label, 'description': ds.evgen_tag.description},
            'simu_tag': {'label': ds.simu_tag.tag_label, 'description': ds.simu_tag.description},
            'reco_tag': {'label': ds.reco_tag.tag_label, 'description': ds.reco_tag.description},
            # Background (k) is optional; null when the dataset carries no
            # standalone-background tag.
            'background_tag': ({'label': ds.background_tag.tag_label,
                                'description': ds.background_tag.description}
                               if ds.background_tag_id else None),
            # The dataset's name in the tag-based system. The human-facing
            # identity on the page — the internal csv_import.<hash> dataset_name
            # and its synthetic DID are plumbing and are not shown.
            'composed_name': ds.build_dataset_name(),
            'created_by': ds.created_by,
            'created_at': ds.created_at.strftime('%Y-%m-%d %H:%M'),
        })

    configs_qs = ProdConfig.objects.order_by('-updated_at')
    configs_data = []
    for pc in configs_qs:
        configs_data.append({
            'id': pc.id,
            'name': pc.name,
            'description': pc.description,
            'jug_xl_tag': pc.jug_xl_tag,
            'container_image': pc.container_image,
            'bg_mixing': pc.bg_mixing,
            'bg_cross_section': pc.bg_cross_section,
            'bg_evtgen_file': pc.bg_evtgen_file,
            'copy_reco': pc.copy_reco,
            'copy_full': pc.copy_full,
            'copy_log': pc.copy_log,
            'use_rucio': pc.use_rucio,
            'target_hours_per_job': str(pc.target_hours_per_job) if pc.target_hours_per_job else '',
            'events_per_task': pc.events_per_task,
            'panda_site': pc.panda_site,
            'panda_queue': pc.panda_queue,
            'panda_working_group': pc.panda_working_group,
            'panda_resource_type': pc.panda_resource_type,
            'rucio_rse': pc.rucio_rse,
            'data': pc.data or {},
            'created_by': pc.created_by,
            'updated_at': pc.updated_at.strftime('%Y-%m-%d %H:%M'),
        })

    # Left-panel task list: the same task objects, in dataset-name order
    # (a second query of the campaign loaded every row twice).
    campaign_tasks = sorted(tasks_list, key=lambda t: (t.dataset.dataset_name if t.dataset_id else '', t.pk))

    context = {
        'datasets_json': json.dumps(datasets_data),
        'configs_json': json.dumps(configs_data),
        'tasks_json': json.dumps(tasks_data),
        'selected_item_json': json.dumps(selected_name),
        'username': request.user.username if request.user.is_authenticated else '',
        # Left-panel task-list context (consumed by the list partial): the
        # rows as facts, built into their markup by the partial's script;
        # 1,113 server-rendered rows were 3.4 MB and half the render time
        # (2026-09-16), the same facts are a few hundred KB.
        'task_rows_json': json.dumps([_compose_task_row(t) for t in campaign_tasks]),
        'task_count': len(campaign_tasks),
        'ai_executed_names': _executed_proposal_names(),
        'focused_task_id': focused_task.id if focused_task else None,
        'focused_campaign': campaign,
        'ambiguous_selected': request.GET.get('selected') if ambiguous_matches else '',
        'ambiguous_matches': ambiguous_matches or [],
        'filters': {},
    }
    return render(request, 'pcs/prod_task_compose.html', context)


def _compose_task_row(t):
    """One row of the compose view's task list as facts, for
    pcs/_task_compose_list.html to build into its markup: the facet
    values its filter reads and the three lines it shows. The formatted
    strings are the template filters' (state class, label, title; millions;
    file sizes), so the row reads as it did when the template rendered it."""
    from django.template.defaultfilters import filesizeformat
    from monitor_app.templatetags.swf_fmt import millions, state_class, state_label, state_title
    ov = t.overrides or {}
    csv = ov.get('csv_import') or {}
    path_filters = csv.get('filters') or {}
    bg = str(csv.get('background') or '').lower() == 'yes'
    ds = t.dataset if t.dataset_id else None
    proposal = ((ds.metadata or {}).get('proposal') if ds is not None else None) or None
    cfg_data = (t.prod_config.data or {}) if t.prod_config_id else {}
    return {
        'id': t.pk,
        'name': t.composed_name,
        'status': t.status or '',
        'status_class': state_class(t.status), 'status_label': state_label(t.status),
        'status_title': state_title(t.status),
        'requestor': t.requestor or '',
        'submission_path': 'panda' if cfg_data.get('submission_path') == 'panda' else 'condor',
        'pre_tdr': bool(t.pre_tdr_use), 'early_science': bool(t.early_science_use),
        'other': bool(t.other_use), 'new_request': bool(t.new_request), 'background': bg,
        'priority': t.priority or '',
        'nevents': millions(csv.get('nevents')),
        'gen_version': csv.get('gen_version') or '',
        'evgen': csv.get('evgen') or '',
        'detector': path_filters.get('detector') or '', 'beam': path_filters.get('beam') or '',
        'physics': path_filters.get('physics') or '', 'q2': path_filters.get('q2') or '',
        'species': path_filters.get('species') or '', 'energy': path_filters.get('energy') or '',
        'has_output': bool(t.has_output), 'incomplete_output': bool(t.output_incomplete),
        'has_simu': 'FULL' in t.output_stages, 'has_reco': 'RECO' in t.output_stages,
        'search': f"{t.composed_name} {(ds.source_location if ds is not None else '') or ''} "
                  f"{t.description or ''}".lower(),
        'modified': t.updated_at.isoformat() if t.updated_at else '',
        'propagation': (ds.propagation if ds is not None else '') or '',
        'proposal': ({'prev_state': proposal.get('prev_state'),
                      'state': (proposal.get('payload') or {}).get('state')}
                     if isinstance(proposal, dict) else None),
        'outputs': [{'stage': o.get('stage'), 'files': o.get('file_count'),
                     'size': filesizeformat(o.get('bytes') or 0), 'complete': o.get('complete', True)}
                    for o in t.outputs],
        'output_refs': [{'stage': r.get('stage'), 'owner': r.get('owner')} for r in t.output_refs],
        'campaign': t.campaign.name if t.campaign_id else '',
        'queue': getattr(t, 'queue_cell', None) or {'kind': 'none', 'label': '', 'title': ''},
    }


def annotate_task_queue(tasks):
    """Each task's queue as the task lists show it, ``t.queue_cell``
    (``kind``, ``label``, ``site``, ``title``): in the ready buffer when a
    person's submission waits for the pressure front, with the queue it
    is placed on if any; else the queue of its latest PanDA attempt; else
    the queue a person placed it on; else none
    (CONTINUOUS_PRODUCTION.md, Placement). One query over the attempts
    of all the tasks. Returns the tasks."""
    from .models import PandaTasks
    last_site = {}
    for task_id, site in (PandaTasks.objects
                          .filter(prod_task_id__in=[t.pk for t in tasks])
                          .order_by('prod_task_id', 'id')
                          .values_list('prod_task_id', 'site')):
        last_site[task_id] = site or ''
    for t in tasks:
        ov = t.overrides or {}
        queued = ov.get('queued') if isinstance(ov.get('queued'), dict) else None
        if queued:
            site = str(queued.get('site') or '')
            t.queue_cell = {
                'kind': 'buffer', 'label': 'ready buffer', 'site': site,
                'title': ('In the ready buffer' + (f' for {site}' if site else ', no queue yet')
                          + ': the pressure front submits it when '
                          + (site or 'a production queue') + ' is healthy and has room.')}
        elif t.pk in last_site:
            site = last_site[t.pk]
            t.queue_cell = {'kind': 'panda', 'label': site or 'unknown', 'site': site,
                            'title': 'The queue of its latest PanDA submission.'}
        elif ov.get('panda_site'):
            site = str(ov['panda_site'])
            t.queue_cell = {'kind': 'placed', 'label': site, 'site': site,
                            'title': 'Placed here; not submitted.'}
        else:
            t.queue_cell = {'kind': 'none', 'label': '', 'site': '', 'title': ''}
    return tasks


@_login_required_flash
def prod_task_delete(request, name):
    from .services import resolve_prodtask
    try:
        task = resolve_prodtask(name, ProdTask.objects.select_related('dataset'))
    except ProdTask.DoesNotExist:
        raise Http404(f"No task {name!r}")
    if request.method != 'POST':
        return _post_only_redirect(
            request, reverse('pcs:prod_task_detail', kwargs={'name': task.composed_name}),
            action_label='Task delete')
    if task.status != 'draft':
        messages.error(request, "Only draft tasks can be deleted.")
        return redirect('pcs:prod_task_detail', name=task.composed_name)
    deleted_name = task.composed_name
    # A trial mints its own dataset and is the only thing that will ever use
    # it, so deleting the trial and leaving the dataset behind puts an
    # unreachable row in the catalog. Ordinary tasks share their dataset with
    # the catalog and never take it with them.
    dataset = task.dataset
    trial_dataset = (dataset is not None
                     and 'trial' in (dataset.metadata or {})
                     and dataset.prod_tasks.exclude(pk=task.pk).count() == 0)
    task.delete()
    if trial_dataset:
        dataset.delete()
    messages.success(request, f"Task '{deleted_name}' deleted.")
    log_epicprod_action(
        'web', 'task_delete', subject_type='campaign_task',
        subject_key=deleted_name,
        username=getattr(request.user, 'username', ''),
        sublevel='normal', live_default=True,
        trial_dataset_removed=bool(trial_dataset))
    return redirect('pcs:prod_tasks_list')


def prod_task_generate_commands(request, name):
    """JSON endpoint: regenerate and return commands for a ProdTask."""
    from .services import resolve_prodtask
    try:
        task = resolve_prodtask(name, ProdTask.objects.select_related(
            'dataset', 'dataset__physics_tag', 'dataset__evgen_tag',
            'dataset__simu_tag', 'dataset__reco_tag', 'prod_config',
        ))
    except ProdTask.DoesNotExist:
        raise Http404(f"No task {name!r}")
    task.generate_commands()
    task.save(update_fields=['condor_command', 'panda_command', 'updated_at'])
    return JsonResponse({
        'condor_command': task.condor_command,
        'panda_command': task.panda_command,
    })


def prod_task_compose_dataset_detail(request, pk):
    """On-demand hydration for the compose view: a dataset's tag parameters and
    metadata, which the light initial payload omits. The compose JS merges this
    into the dataset entry the first time it is opened (never clobbering). GET
    JSON; read-only."""
    ds = get_object_or_404(Dataset.objects.select_related(
        'physics_tag', 'evgen_tag', 'simu_tag', 'reco_tag', 'background_tag'), pk=pk)
    payload = {
        'physics_tag': {'parameters': ds.physics_tag.parameters},
        'evgen_tag': {'parameters': ds.evgen_tag.parameters},
        'simu_tag': {'parameters': ds.simu_tag.parameters},
        'reco_tag': {'parameters': ds.reco_tag.parameters},
        'metadata': ds.metadata or {},
    }
    if ds.background_tag_id:
        payload['background_tag'] = {'parameters': ds.background_tag.parameters}
    return JsonResponse(payload)


def _jsonable(value):
    """JSON-safe rendering of a config field value; Decimals and dates become
    their string form rather than breaking the whole hydration payload."""
    if value is None or isinstance(value, (str, bool, int, float, dict, list)):
        return value
    return str(value)


SPEC_PREVIEW_ROWS = 5


def prod_task_compose_task_detail(request, name):
    """On-demand hydration for the compose view: a task's live EVGEN submission
    spec and cached condor/panda commands, which the light initial payload omits.
    The compose JS merges this into the task entry the first time it is opened
    (never clobbering). GET JSON; read-only — does not regenerate/save commands."""
    from .commands import build_evgen_task_params
    from .services import resolve_prodtask
    try:
        task = resolve_prodtask(name, ProdTask.objects.select_related(
            'dataset', 'dataset__physics_tag', 'dataset__evgen_tag',
            'dataset__simu_tag', 'dataset__reco_tag', 'prod_config',
        ).prefetch_related('panda_tasks'))
    except ProdTask.DoesNotExist:
        raise Http404(f"No task {name!r}")
    try:
        spec = build_evgen_task_params(task)
        if request.GET.get('full'):
            # The whole spec, for download.
            return JsonResponse(spec, json_dumps_params={'indent': 2, 'default': str})
        # The job manifest carries one row per job (50,000 for a large
        # task, 8.5 MB), which buried the page; the panel shows the first
        # rows and the count, and links the full spec.
        rows = spec.get('csvRows')
        if isinstance(rows, list) and len(rows) > SPEC_PREVIEW_ROWS:
            spec = dict(spec, csvRows=rows[:SPEC_PREVIEW_ROWS] + [
                f'... {len(rows) - SPEC_PREVIEW_ROWS} more of {len(rows)} rows '
                '(Full spec link above)'])
        task_params_json = json.dumps(spec, indent=2, default=str)
        task_params_error = ''
    except Exception as e:                                       # noqa: BLE001
        task_params_json = ''
        task_params_error = str(e)
    # What a trial of this task would run under, or why one cannot be minted.
    # The panel disables the Trial action and carries this as its reason, so
    # the button states the blocker instead of failing on click.
    trial_config, trial_blocked = services.prodtask_runnable_config(task)
    from . import content_validation, trials
    return JsonResponse({
        'task_params_json': task_params_json,
        'task_params_error': task_params_error,
        'condor_command': task.condor_command,
        'panda_command': task.panda_command,
        'panda_tasks': services.panda_tasks_summary(task, include_live=True),
        # The task's overrides ride here, not in the page's task list.
        'overrides': task.overrides or {},
        'ai_content': ai_content_summary(task.overrides or {}),
        'trial_blocked': trial_blocked,
        'trial_config': trial_config.name if trial_config else '',
        # The per-job count a trial of this task would run at and its basis,
        # offered in the Trial dialog; none when no timing is measured, and
        # a larger trial then runs its default count first to measure it.
        'trial_estimate': dict(zip(('events_per_job', 'basis'),
                                   trials.estimate_events_per_job(task))),
        'trial_default_events': trials.DEFAULT_TRIAL_EVENTS,
        # A trial waiting for the timing its measuring trial takes.
        'trial_awaits': ((task.dataset.metadata or {}) if task.dataset_id
                         else {}).get('trial_awaits') or '',
        # The site a trial would run at, filled like any other unset value.
        # It is shown at the moment of firing and editable there, because the
        # site is part of what a trial establishes: one run at OSG says
        # nothing about whether another destination accepts the writes.
        'trial_site': task.get_effective_config().get('panda_site') or '',
        # What this task runs on that nobody set for it, and where it came
        # from, so a filled value is visible and can be changed rather than
        # quietly standing in for a decision.
        'config_fills': task.config_fills(),
        # The values this task actually runs on, campaign fill included. The
        # panel renders these rather than the bound configuration's own, which
        # for a Placeholder-bound task are empty and would misreport the run.
        'effective_config': {k: _jsonable(v)
                             for k, v in task.get_effective_config().items()},
        # The dataset against the production record, as last reconciled, with
        # what acceptance would do and the acceptance on record; a read of
        # the store (EPICPROD_VALIDATION.md, Content validation).
        'content': content_validation.content_state(task),
    })


PROCESS_WORDS = {
    'DIS_NC': 'DIS neutral current', 'DIS_CC': 'DIS charged current', 'DIS': 'DIS',
    'UPSILON': 'Upsilon', 'MESON_SF': 'meson structure function',
    'DVCS': 'DVCS', 'DVMP': 'DVMP', 'SIDIS': 'SIDIS', 'DEMP': 'DEMP',
    'DIFFRACTIVE_JPSI': 'diffractive J/psi', 'SINGLE': 'single particle',
}
MECHANISM_WORDS = {'photo': 'photoproduction', 'threshold': 'threshold production'}
CHANNEL_WORDS = {'k_lambda': 'kaon with Lambda', 'k_sigma': 'kaon with Sigma',
                 'pi_n': 'pion with neutron', 'pi_p': 'pion with proton',
                 'etau': 'electron to tau', 'emu': 'electron to muon'}
BEAM_CONFIG_WORDS = {'hiacc': 'high acceptance', 'hidiv': 'high divergence'}


def _range_words(value, symbol):
    """'Q2 10 to 100' from 'q2_10to100', 'Q2 > 1' from 'minQ2=1', 'x 0.001
    to 1' from 'x_0.001to1', 'x 1e-4 to 1e-3' from 'x_1e-4to1e-3'; the raw
    value when it is neither."""
    text = str(value or '')
    m = re.fullmatch(rf'(?:q2|x)_({NUM})to({NUM}|INF)', text, re.IGNORECASE)
    if m:
        return (f'{symbol} > {m.group(1)}' if m.group(2).upper() == 'INF'
                else f'{symbol} {m.group(1)} to {m.group(2)}')
    m = re.fullmatch(r'minQ2=([\d.]+)', text)
    if m:
        return f'{symbol} > {m.group(1)}'
    return f'{symbol} {text}' if text else ''


def physics_description(dataset, concise=False):
    """One line a physicist reads for a composed configuration: the
    process, its state, mechanism or channel, a standalone background's
    coating or beam-gas settings, the beams, the kinematic window, the
    beam configuration, and the generator with its version, all from the
    physics and EvGen tags' parameters. ``concise`` gives the
    short form for a board line: beams without the unit, no beam
    configuration, the generator without its version."""
    p = dataset.physics_tag.parameters or {}
    e = (dataset.evgen_tag.parameters or {}) if dataset.evgen_tag_id else {}
    process = str(p.get('process') or '')
    words = [PROCESS_WORDS.get(process.upper(),
                               process.replace('_', ' ').lower())]
    if p.get('state'):
        words[0] += f" ({str(p['state']).upper()})"
    if p.get('mechanism'):
        words.append(MECHANISM_WORDS.get(str(p['mechanism']).lower(), str(p['mechanism'])))
    if p.get('channel'):
        words.append(CHANNEL_WORDS.get(str(p['channel']).lower(), str(p['channel'])))
    if p.get('particle'):
        words.append(str(p['particle']))
    words.append(background_setting_words(p))
    # A single-beam sample records 'N/A' for the beam it has none of, and
    # a particle gun for both: the line names the beams there are.
    energies = [str(p.get(key) or '') for key in ('beam_energy_electron',
                                                  'beam_energy_hadron')]
    energies = [x for x in energies if x and x.upper() != 'N/A']
    beams = ''
    if energies:
        beams = 'x'.join(energies) + ('' if concise else ' GeV')
    words.append(' '.join(x for x in (str(p.get('beam_species') or ''), beams) if x))
    if p.get('x_range'):
        words.append(_range_words(p['x_range'], 'x'))
    if p.get('q2_range'):
        words.append(_range_words(p['q2_range'], 'Q2'))
    if p.get('beam_config') and not concise:
        words.append(BEAM_CONFIG_WORDS.get(str(p['beam_config']).lower(), str(p['beam_config'])))
    if e.get('generator'):
        if concise:
            gen = str(e['generator'])
        else:
            gen = f"{e['generator']} {e.get('generator_version') or ''}".strip()
            if str(e.get('radiative') or '').lower() == 'on':
                gen += ', radiative corrections on'
        words.append(gen)
    return ', '.join(w for w in words if w)


def trials_list(request):
    """Every trial, grouped by the configuration it qualifies — the index
    behind a trial's own page. A configuration's trials sit together,
    latest at the top; the configurations are ordered by their most
    recent trial, newest first.

    Read-open like the rest of the catalog: a trial is offered to the
    physics group whose configuration it is, so its pages are somewhere
    a link can be sent (docs/PCS.md, Trials).
    """
    from .name_tokens import trial_number_from_name, trial_subject_name
    trials = list(ProdTask.objects
                  .filter(dataset__metadata__has_key='trial')
                  .select_related('dataset', 'dataset__physics_tag',
                                  'dataset__evgen_tag', 'prod_config')
                  .prefetch_related('panda_tasks')
                  .order_by('-id')[:200])
    live = _live_task_state(
        [a.jedi_task_id for t in trials for a in t.panda_tasks.all()
         if a.jedi_task_id])
    groups = {}
    for t in trials:
        md = t.dataset.metadata or {}
        attempts = list(t.panda_tasks.all())
        last = attempts[-1] if attempts else None
        trial_state, state = _trial_state(t, live)
        subject = trial_subject_name(t.composed_name)
        group = groups.setdefault(subject, {
            'subject': subject,
            'physics': physics_description(t.dataset),
            'latest_id': t.id,
            'trials': [],
        })
        group['trials'].append({
            'task': t,
            'number': trial_number_from_name(t.composed_name),
            'suffix': t.composed_name[len(subject):].lstrip('.') or 'trial',
            'created': t.created_at,
            # When it ran: the latest submission, or the minting when it
            # never ran. The sets are ordered by this.
            'ran': last.created_at if last and last.created_at else t.created_at,
            'events': md.get('trial_events'),
            'jedi_task_id': last.jedi_task_id if last else None,
            # Live PanDA state, never the stored snapshot: a snapshot is
            # empty on a fresh association and stale after, which hid a
            # job-generation failure on the first trial ever run.
            'panda_status': (state or {}).get('status') or '',
            'panda_error': (state or {}).get('error') or '',
            'state': trial_state,
            **_trial_site(t, md, state),
        })
    # Newest first at both levels: the configurations by their most recent
    # trial, and within a configuration the latest trial at the top.
    for group in groups.values():
        group['trials'].sort(key=lambda r: (r['ran'], r['number'] or 0),
                             reverse=True)
        group['latest'] = group['trials'][0]['ran']
        group['span'] = len(group['trials'])
    ordered = sorted(groups.values(), key=lambda g: g['latest'], reverse=True)
    return render(request, 'pcs/trials_list.html', {'groups': ordered})


def _trial_state(task, live):
    """A trial's state, the same on every page that shows one: PanDA's
    live state once it has a task, since the PCS record stays 'submitted'
    (the terminal transition PCS_DATASET_REQUEST_WORKFLOW.md assigns to
    PanDA is not built); the PCS status before that. ``live`` is
    ``_live_task_state`` over the trial's attempts. Returns the state and
    the last attempt's live record (None before submission)."""
    attempts = list(task.panda_tasks.all())
    last = attempts[-1] if attempts else None
    state = live.get(last.jedi_task_id) if last else None
    return (state or {}).get('status') or task.status, state


def _request_trials(pc_ids, request_ids):
    """The trials each request has, for the request list: the trials of a
    configuration, by physics configuration id, and the trials composed
    from a request's own tasks, by request id. Each trial is a dict with
    its composed name, number, events and state (``_trial_state``), newest
    first. One query and one PanDA read for the whole list."""
    from django.db.models import Q
    from .name_tokens import trial_number_from_name
    tasks = list(ProdTask.objects
                 .filter(dataset__metadata__has_key='trial')
                 .filter(Q(dataset__physics_config_id__in=list(pc_ids))
                         | Q(request_id__in=list(request_ids)))
                 .select_related('dataset')
                 .prefetch_related('panda_tasks')
                 .order_by('-id'))
    live = _live_task_state(
        [a.jedi_task_id for t in tasks for a in t.panda_tasks.all()
         if a.jedi_task_id])
    by_pc, by_request = {}, {}
    for t in tasks:
        state, _last = _trial_state(t, live)
        row = {'name': t.composed_name,
               'number': trial_number_from_name(t.composed_name),
               'events': (t.dataset.metadata or {}).get('trial_events'),
               'state': state}
        if t.dataset.physics_config_id:
            by_pc.setdefault(t.dataset.physics_config_id, []).append(row)
        if t.request_id:
            by_request.setdefault(t.request_id, []).append(row)
    return by_pc, by_request


def _live_task_state(jedi_task_ids):
    """Live status, error dialog and site for PanDA tasks, by id.

    The page reads PanDA rather than the association snapshot: the
    snapshot is written once and does not follow the task, so a trial
    that died at job generation showed as merely submitted.
    """
    ids = [int(i) for i in jedi_task_ids if i]
    if not ids:
        return {}
    from django.db import connections
    from monitor_app.panda.constants import PANDA_SCHEMA
    sql = (f'SELECT jeditaskid, status, errordialog, site '
           f'FROM "{PANDA_SCHEMA}".jedi_tasks WHERE jeditaskid = ANY(%s)')
    # The task's site is what was asked for and can name a group of queues;
    # the queue a job actually ran on is computingsite on the job. A trial
    # qualifies the path it really took, so the page states both.
    queue_sql = (
        f'SELECT jeditaskid, computingsite FROM "{PANDA_SCHEMA}"."jobsactive4" '
        f'WHERE jeditaskid = ANY(%s) AND computingsite IS NOT NULL '
        f'UNION '
        f'SELECT jeditaskid, computingsite FROM "{PANDA_SCHEMA}"."jobsarchived4" '
        f'WHERE jeditaskid = ANY(%s) AND computingsite IS NOT NULL')
    try:
        with connections['panda'].cursor() as cursor:
            cursor.execute(sql, [ids])
            state = {r[0]: {'status': r[1], 'error': r[2] or '', 'site': r[3],
                            'queues': []}
                     for r in cursor.fetchall()}
            cursor.execute(queue_sql, [ids, ids])
            for task_id, queue in cursor.fetchall():
                row = state.get(task_id)
                if row is not None and queue not in row['queues']:
                    row['queues'].append(queue)
            return state
    except Exception as e:                                    # noqa: BLE001
        logger.error(f'trial page: live PanDA state unavailable: {e}')
        return {}


def _trial_site(task, md, state=None):
    """The site a trial ran at or would run at, and whether anyone chose it.

    A trial qualifies a path, and the site is part of that path, so a
    blank is the one thing the page must not show: an unsited trial
    still goes somewhere — its config's site — and that is a choice
    nobody made (docs/PCS.md, Trials).
    """
    chosen = (md or {}).get('trial_site') or ''
    if state and state.get('site'):
        return {'site': state['site'], 'site_chosen': bool(chosen)}
    if chosen:
        return {'site': chosen, 'site_chosen': True}
    cfg = getattr(task, 'prod_config', None)
    default = ((cfg.data or {}).get('panda_site') if cfg else '') or ''
    # Nobody placed it: submission places it on the recommended
    # production queue (CONTINUOUS_PRODUCTION.md, Placement).
    return {'site': default or 'unplaced (the recommended queue at submission)',
            'site_chosen': False}


def trial_detail(request, name):
    """One trial: what it proves, what it ran, and what it produced.

    The page a physics group is sent. It states plainly that this is a
    trial and not production data, what differs from the production run
    of the same configuration, and when the outputs expire.
    """
    from .name_tokens import trial_number_from_name, trial_subject_name
    from .services import resolve_prodtask
    try:
        task = resolve_prodtask(name, ProdTask.objects.select_related(
            'dataset', 'dataset__physics_tag', 'dataset__evgen_tag',
            'dataset__simu_tag', 'dataset__reco_tag', 'prod_config',
        ).prefetch_related('panda_tasks'))
    except ProdTask.DoesNotExist:
        raise Http404(f"No trial {name!r}")
    md = (task.dataset.metadata or {}) if task.dataset_id else {}
    if not md.get('trial'):
        raise Http404(f"{name!r} is not a trial")
    subject_name = trial_subject_name(task.composed_name)
    subject = (ProdTask.objects
               .filter(dataset__composed_name=subject_name)
               .select_related('dataset').first())
    attempts = list(task.panda_tasks.all())
    live = _live_task_state([a.jedi_task_id for a in attempts])
    trial_state, last_state = _trial_state(task, live)
    for a in attempts:
        state = live.get(a.jedi_task_id) or {}
        a.live_status = state.get('status') or ''
        a.live_error = state.get('error') or ''
        a.live_site = state.get('site') or ''
        a.live_queues = ', '.join(state.get('queues') or [])
    return render(request, 'pcs/trial_detail.html', {
        'task': task,
        'dataset': task.dataset,
        'number': trial_number_from_name(task.composed_name),
        'events': md.get('trial_events'),
        'state': trial_state,
        **_trial_site(task, md, last_state),
        'queues': ', '.join((last_state or {}).get('queues') or []),
        'output_root': md.get('trial_output_root') or '',
        'lifetime_days': md.get('trial_lifetime_days'),
        'inputs': task.inputs,
        'subject_name': subject_name,
        'subject': subject,
        'attempts': attempts,
        'outputs': list(task.delivered_outputs.all()) if task.pk else [],
    })


def stash_page(request):
    """The failover stash: what is waiting at BNL, and what it owes JLab.

    An output the catalog of record would not take is written to a BNL
    dCache space and reported; the drain catalogues it and, when JLab
    answers, brings it home (docs/RUCIO_FAILOVER_STASH.md). This page is
    the record of what is waiting. It reads the drain's own account and
    never the catalog: a page that reaches Rucio to render is a page that
    hangs when Rucio does.
    """
    # Read the stored row, never get_product: that builds on a miss, and a
    # page must not build — the drain is the only builder of this record.
    from monitor_app.models import CachedProduct
    row = CachedProduct.objects.filter(key='stash_state').first()
    state = (row.value if row else None) or {}
    entries = state.get('entries') or []
    # An entry brought home on the last pass is listed once as such and
    # is not waiting; the headline counts what still is.
    waiting = [e for e in entries if e.get('outcome') != 'home']
    return render(request, 'pcs/stash.html', {
        'state': state,
        'entries': entries,
        'waiting': waiting,
        'built_at': state.get('built_at'),
        'never_run': not state,
    })


def front_page(request):
    """The pressure front (docs/CONTINUOUS_PRODUCTION.md, The dispatcher):
    per regulated queue the cycle's latest decision (state, reason,
    depth, set points, gates), the switches, and the ready backlog in
    priority order with each task's eligibility. The page reads the
    state the cycle stored (the cached product ``front_state``) and the
    switches; it computes nothing and reaches neither PanDA nor Rucio.
    """
    from monitor_app.models import CachedProduct, SysConfig
    from swf_epicprod.front import QUEUE_DEFAULTS, STATE_KEY, closed_queues, regulated_queues
    from swf_epicprod.nersc_allocation import PRODUCT_KEY as NERSC_KEY
    from swf_epicprod.nersc_allocation import line as nersc_line

    config = SysConfig.get_config()
    row = CachedProduct.objects.filter(key=STATE_KEY).first()
    state = (row.value if row else None) or {}
    nersc_row = CachedProduct.objects.filter(key=NERSC_KEY).first()
    nersc = (nersc_row.value if nersc_row else None) or {}
    queues = regulated_queues()
    labels = {'supplied': 'supplied', 'fed': 'fed', 'would_feed': 'would feed',
              'awaiting_observation': 'awaiting observation',
              'degraded': 'degraded',
              'oversize': 'oversize', 'held': 'held', 'no_work': 'no work',
              'error': 'error'}
    latest = state.get('queues') or {}
    rows = []
    for queue in queues:
        d = latest.get(queue) or {}
        settings = {k: config.get(f'front.queue.{queue}.{k}', v)
                    for k, v in QUEUE_DEFAULTS.items()}
        st = str(d.get('state') or '')
        rows.append({
            'queue': queue,
            'state': st or 'undecided',
            'state_label': labels.get(st, st or 'not yet decided'),
            'reason': d.get('reason', ''),
            'log_id': d.get('log_id'),
            'gate_reason': d.get('gate_reason') or d.get('error') or '',
            'committed_h': d.get('committed_h'),
            'runnable_h': d.get('runnable_h'),
            'not_started': d.get('not_started', ''),
            'running': d.get('running', ''),
            'ungenerated': d.get('ungenerated', ''),
            'ungenerated_h': d.get('ungenerated_h'),
            'ceiling': d.get('ceiling', ''),
            'tasks_active': d.get('tasks_active', ''),
            'h_low': settings['h_low'], 'h_high': settings['h_high'],
            't_max': settings['t_max'], 'j_max': settings['j_max'],
            'ready_eligible': d.get('ready_eligible', 0),
            'ready_total': d.get('ready_total', 0),
            'candidate': d.get('candidate', ''),
            'candidate_rows': d.get('candidate_rows'),
            'candidate_level': d.get('candidate_level'),
            'candidate_h': d.get('candidate_h'),
            'canary': d.get('canary', ''), 'canary_age_h': d.get('canary_age_h'),
            'credential': d.get('credential', ''),
            'credential_age_h': d.get('credential_age_h'),
            'declared': d.get('declared', ''),
            'gate_finished': d.get('gate_finished', ''),
            'gate_failed': d.get('gate_failed', ''),
            'gate_fast_failed': d.get('gate_fast_failed', ''),
            'breaker': settings['breaker'], 'feed_switch': bool(settings['feed']),
        })
    # The two bars: the ready work in job-hours by priority on the supply
    # side, the capacity in job-hours per hour by queue on the resource
    # side, each bar on its own scale.
    hours = state.get('hours') or {}
    ready = hours.get('ready') or {}
    capacity = hours.get('capacity') or {}
    ready_total = float(ready.get('total') or 0)
    capacity_total = float(capacity.get('total') or 0)
    priority_colors = {'1': '#1f4e79', '2': '#2e75b6', '3': '#9dc3e6', 'unset': '#bfbfbf'}
    priority_labels = {'1': 'priority 1', '2': 'priority 2', '3': 'priority 3', 'unset': 'no priority'}
    ready_segments = [
        {'label': priority_labels[k], 'value': v, 'pct': round(100.0 * v / ready_total, 2),
         'color': priority_colors[k]}
        for k, v in (ready.get('by_priority') or {}).items() if v and ready_total > 0]
    queue_palette = ['#375623', '#548235', '#a9d18e', '#c5e0b4', '#7f7f7f', '#595959']
    capacity_segments = [
        {'label': q, 'value': v, 'pct': round(100.0 * v / capacity_total, 2),
         'color': queue_palette[i % len(queue_palette)]}
        for i, (q, v) in enumerate((capacity.get('by_queue') or {}).items()) if v and capacity_total > 0]
    return render(request, 'pcs/front.html', {
        'enabled': bool(config.get('front.enabled', False)),
        'mode': str(config.get('front.mode', 'shadow')),
        'jedi_throttled': bool(config.get('front.jedi_throttled', False)),
        'state': state,
        'never_run': not state,
        'cycle_at': state.get('cycle_at'),
        'errors': state.get('errors') or [],
        'rows': rows,
        'backlog': state.get('backlog') or {},
        'ready_total': ready_total, 'capacity_total': int(capacity_total),
        'drain_h': hours.get('drain_h'),
        'ready_segments': ready_segments, 'capacity_segments': capacity_segments,
        'unsized_tasks': ready.get('unsized_tasks') or 0,
        'pilot_mode': str(config.get('pilot.mode', 'shadow')),
        'pilot_rows': _pilot_rows(state.get('pilots') or {}),
        'nersc_lines': nersc_line(nersc),
        'nersc_read_at': nersc.get('read_at'),
        'closed_queues': closed_queues(),
    })


def _pilot_rows(pilots):
    """The pilot decisions as the front page's rows: each harvester limit
    in force beside the value the regulator would set."""
    rows = []
    for queue, p in sorted(pilots.items()):
        in_force = p.get('in_force') or {}
        would = p.get('would_set') or {}
        limits = [{'in_force': in_force.get(k), 'would': would.get(k)}
                  for k in ('maxWorkers', 'nQueueLimitWorker', 'nQueueLimitWorkerMax',
                            'nQueueLimitWorkerMin', 'nQueueLimitWorkerRatio')]
        limits.append({'in_force': None, 'would': would.get('maxNewWorkersPerCycle')})
        rows.append(dict(p, queue=queue, limits=limits))
    return rows


STATUS_GRID_SHOW = {
    'all': 'all families',
    'incomplete': 'families not complete',
    'missing': 'families with missing samples',
}


def status_grids(request):
    """Production status grids (docs/CAMPAIGN_DELIVERY.md, Surfaces): a
    campaign's EVGEN samples by generator family, each sample's delivery
    and registration. Three levels in the URL: the summary (the default),
    an area's families (``area=``) and a family's grid (``family=``);
    ``pc=`` opens the family grid holding that configuration's cell and
    marks the cell.
    Serves the stored product (swf_epicprod.analytics.status_grids), which
    rebuilds behind the page; it builds in the request only on its first
    fill or the Update link. Read-open."""
    from monitor_app.models import CachedProduct
    from swf_epicprod.analytics.status_grids import events_label, status_grids_product

    # The campaigns the completion record covers: current or producing.
    completion = CachedProduct.objects.filter(key='prod_hub_campaign_completion').first()
    campaigns = sorted({e.get('campaign') for e in ((completion.value if completion else None) or [])
                        if e.get('campaign')}, reverse=True)
    current = Campaign.objects.filter(lifecycle='current').values_list('name', flat=True).first()
    name = (request.GET.get('campaign') or '').strip()
    if name not in campaigns:
        name = current if current in campaigns else (campaigns[0] if campaigns else '')
    show = request.GET.get('show') if request.GET.get('show') in STATUS_GRID_SHOW else 'all'

    value, built_at, error = {}, None, ''
    if name:
        try:
            product = status_grids_product(name, refresh=request.GET.get('refresh') == '1')
            value = product.get('value') or {}
            built_at = product.get('built_at')
        except Exception as exc:  # the inputs it reads are not recorded
            logging.getLogger(__name__).exception('status grids for %s', name)
            error = f'The grids could not be built: {exc}'
    grids = value.get('grids') or []

    def labelled(counts):
        counts = dict(counts or {})
        counts['delivered_label'] = events_label(counts.get('delivered') or 0)
        counts['target_label'] = events_label(counts.get('target')) if counts.get('target') else ''
        return counts

    def attention_first(grid):
        c = grid.get('counts') or {}
        return (-(c.get('missing') or 0), -(c.get('registered') or 0),
                -(c.get('partial') or 0), grid['family'])

    # The physics areas, each with its families' counts summed.
    areas = {}
    for grid in grids:
        total = areas.setdefault(grid['area'], {'area': grid['area'], 'families': 0})
        total['families'] += 1
        for key, n in (grid.get('counts') or {}).items():
            total[key] = total.get(key, 0) + (n or 0)
    areas = [labelled(a) for a in sorted(areas.values(), key=lambda a: a['area'])]

    family = (request.GET.get('family') or '').strip()
    focus_pc = (request.GET.get('pc') or '').strip()
    # A configuration is outlined only on the campaign the link named: a
    # campaign the page does not serve is shown as the current one, whose
    # cell would be another campaign's delivery.
    asked = (request.GET.get('campaign') or '').strip()
    if asked and asked != name:
        focus_pc = ''
    if focus_pc:
        from swf_epicprod.analytics.status_grids import cells_by_configuration
        cell = cells_by_configuration(value).get(focus_pc)
        family, focus_pc = (cell['family'], focus_pc) if cell else (family, '')
    grid = next((g for g in grids if g['family'] == family), None)
    area = grid['area'] if grid else (request.GET.get('area') or '').strip()
    if area not in {a['area'] for a in areas}:
        area = ''

    families, attention = [], []
    if grid:
        level = 'family'
        grid = dict(grid, counts=labelled(grid.get('counts')))
    elif area:
        level = 'area'
        for g in sorted((g for g in grids if g['area'] == area), key=attention_first):
            counts = g.get('counts') or {}
            if show == 'missing' and not counts.get('missing'):
                continue
            if show == 'incomplete' and counts.get('complete') == counts.get('samples'):
                continue
            families.append(dict(g, counts=labelled(counts),
                                 shape=f"{len(g['rows'])} × {len(g['columns'])}"))
    else:
        level = 'summary'
        # The families with samples to register or to produce, each as
        # its grid, by physics area.
        for g in sorted(grids, key=attention_first):
            counts = g.get('counts') or {}
            if not (counts.get('missing') or counts.get('registered')):
                continue
            attention.append(dict(g, counts=labelled(counts)))
        attention.sort(key=lambda g: g['area'])
    return render(request, 'pcs/status_grids.html', {
        'campaigns': campaigns,
        'campaign': name,
        'level': level,
        'area': area,
        'areas': areas,
        'grid': grid,
        'focus_pc': focus_pc,
        'families': families,
        'attention': attention,
        'show': show,
        'show_choices': STATUS_GRID_SHOW,
        'value': value,
        'counts': labelled(value.get('counts')),
        'built_at': built_at.isoformat() if built_at else '',
        'error': error,
    })


STATUS_GRID_BASIS_PAGE = 1000
STATUS_GRID_BASIS_MAX_PAGE = 10 ** 6


def status_grid_basis(request):
    """The Rucio datasets and files a status-grid cell's delivered event
    count was summed from (docs/CAMPAIGN_DELIVERY.md, The delivery
    basis): one configuration on one edition of a campaign, as the
    nightly delivery rebuild recorded it. ``dataset=`` narrows the file
    list to one dataset; ``format=csv`` returns every file. It shows only what
    the count used; the configuration's data page (``pcs_edition_data``),
    with every dataset of every edition and stage, is linked from it.
    It names the EVGEN input of the tasks behind the count, as PCS
    resolves it now (``delivery_basis.evgen_sources``).
    Reads the stored basis and never builds. Read-open.

    ``format=root`` returns the counted files as root:// addresses, one
    a line, for an analysis to read: each file's replica on the
    production disk (``services.ROOT_URL_RSES``), looked up in JLab Rucio
    at the request, so it is for a signed-in reader as the live file
    list is. A counted file with no available replica there has no
    address and is left out; ``format=csv&urls=1`` lists every file with
    its address and storage, empty where it has none."""
    import csv

    from swf_epicprod.analytics import delivery_basis
    from swf_epicprod.analytics.status_grids import events_label

    campaign = (request.GET.get('campaign') or '').strip()
    pc = (request.GET.get('pc') or '').strip()
    edition = (request.GET.get('edition') or '').strip()
    if not (campaign and pc and edition):
        raise Http404('campaign, pc and edition name a delivered count')
    location = (request.GET.get('dataset') or '').strip()
    basis = delivery_basis.read_basis(campaign, pc, edition)

    fmt = request.GET.get('format')
    # The download's name is built from the query: only name characters.
    stem = re.sub(r'[^A-Za-z0-9._-]+', '_', f'delivered-{campaign}-{pc}-{edition}')
    with_urls = fmt == 'root' or (fmt == 'csv' and request.GET.get('urls') == '1')
    urls = {}
    if with_urls:
        # A live JLab Rucio lookup, for a signed-in reader as the live
        # file list is (rucio_did_files).
        if not request.user.is_authenticated:
            return HttpResponse('Login required', status=403, content_type='text/plain')
        listed = delivery_basis.read_files(campaign, pc, edition, location or None)
        counted = [f['name'] for f in listed if f['standing'] == delivery_basis.COUNTED]
        try:
            urls = services.fetch_jlab_rucio_root_urls('epic', counted)
        except services.ServiceError as e:
            return HttpResponse(e.detail, status=e.status, content_type='text/plain')
    if fmt == 'root':
        response = HttpResponse(
            ''.join(urls[name][1] + '\n' for name in counted if name in urls),
            content_type='text/plain')
        response['Content-Disposition'] = f'attachment; filename="{stem}.txt"'
        response['X-Counted-Files'] = str(len(counted))
        response['X-Files-Without-Address'] = str(sum(1 for n in counted if n not in urls))
        return response
    if fmt == 'csv':
        response = HttpResponse(content_type='text/csv')
        response['Content-Disposition'] = f'attachment; filename="{stem}.csv"'
        out = csv.writer(response)
        out.writerow(['file_did', 'dataset_did', 'registered', 'bytes', 'events',
                      'standing'] + (['rse', 'root_url'] if with_urls else []))
        for f in delivery_basis.read_files(campaign, pc, edition, location or None):
            out.writerow([f'epic:{f["name"]}', f'epic:{f["location"]}', f['registered'],
                          f['bytes'], '' if f['events'] is None else f['events'],
                          f['standing']]
                         + (list(urls.get(f['name'], ('', ''))) if with_urls else []))
        return response

    try:
        # Capped so the offset stays an integer SQLite takes.
        page = min(max(1, int(request.GET.get('page') or 1)), STATUS_GRID_BASIS_MAX_PAGE)
    except ValueError:
        page = 1
    files = delivery_basis.read_files(
        campaign, pc, edition, location or None,
        limit=STATUS_GRID_BASIS_PAGE + 1, offset=(page - 1) * STATUS_GRID_BASIS_PAGE)
    more = len(files) > STATUS_GRID_BASIS_PAGE
    files = files[:STATUS_GRID_BASIS_PAGE]
    for f in files:
        f['standing_text'] = delivery_basis.STANDING_TEXT.get(f['standing'], f['standing'])
        f['file'] = f['name'].rsplit('/', 1)[-1]
    datasets = basis['datasets']
    for d in datasets:
        d['superseded'] = d[delivery_basis.SUPERSEDED]
        d['after_record'] = d[delivery_basis.AFTER_RECORD]
        d['did_name'] = d['location'].lstrip('/')
    totals = dict(basis.get('totals') or {})
    totals['superseded'] = totals.get(delivery_basis.SUPERSEDED, 0)
    totals['after_record'] = totals.get(delivery_basis.AFTER_RECORD, 0)
    # The configuration's data page, which a cell opened before this page
    # and which lists every dataset of the configuration: the edition the
    # grid names (``name=``) when it exists, else this edition's, else any
    # edition of the configuration in the campaign.
    named = (request.GET.get('name') or '').strip()
    of_pc = Dataset.objects.filter(physics_config__label=pc)
    edition_name = (
        (named if named and of_pc.filter(composed_name=named).exists() else None)
        or of_pc.filter(campaign__name=campaign, detector_version=edition)
        .order_by('block_num', 'pk').values_list('composed_name', flat=True).first()
        or of_pc.filter(campaign__name=campaign)
        .order_by('-pk').values_list('composed_name', flat=True).first())
    query = {'campaign': campaign, 'pc': pc, 'edition': edition}
    if edition_name:
        query['name'] = edition_name
    return render(request, 'pcs/status_grid_basis.html', {
        'campaign': campaign, 'pc': pc, 'edition': edition,
        'location': location,
        'available': basis['available'],
        'through_day': basis.get('through_day', ''),
        'built_at': basis.get('built_at', ''),
        'datasets': datasets,
        'totals': totals,
        'events_label': events_label(totals.get('events') or 0),
        'files': files,
        'page': page, 'more': more,
        'page_size': STATUS_GRID_BASIS_PAGE,
        'root_rses': ' or '.join(services.ROOT_URL_RSES),
        'edition_name': edition_name,
        'evgen_sources': delivery_basis.evgen_sources(
            campaign, pc, edition, [d['location'] for d in datasets]),
        'query': urlencode(query),
        'query_dataset': urlencode(dict(query, dataset=location)) if location else urlencode(query),
    })


def request_size_plot(request):
    """How large the production requests are: the distribution of the
    event counts they state, and what those counts cost
    (docs/REQUEST_SIZES.md).

    Reads the stored record and never builds: the nightly
    ``request-sizes-build.py`` is the builder, so a page render costs a
    row read whatever the request record holds.
    """
    from monitor_app.models import CachedProduct

    from .request_plot import distribution_svg
    row = CachedProduct.objects.filter(key='request_sizes:v1').first()
    state = (row.value if row else None) or {}
    summary = state.get('summary') or {}
    rows = state.get('rows') or []
    # Counts read as a person writes them (1M, 12M), the same words the
    # plot's axis uses.
    from swf_epicprod.request_events import human
    thresholds = [{**t, 'threshold_label': human(t['threshold']),
                   'events_label': human(t['events'])}
                  for t in (summary.get('thresholds') or [])]
    # The percentiles in the order a reader wants them, not dict order.
    marks = [{'percentile': p,
              'value': (summary.get('percentiles') or {}).get(str(p)),
              'label': human((summary.get('percentiles') or {}).get(str(p)))}
             for p in (50, 75, 90, 95)]
    from swf_epicprod.request_events import SIZE_BANDS, band_of
    rows = [{**r, 'events_label': human(r.get('events')), 'band': band_of(r.get('events'))}
            for r in rows]
    # The size filter: one band at a time, in the URL, so a filtered list
    # is a link a person can send. A bar of the plot links to its own band.
    chosen = (request.GET.get('size') or '').strip()
    known = {key for key, _lo, _hi, _label in SIZE_BANDS}
    if chosen not in known:
        chosen = ''
    bands = [{'key': key, 'label': label,
              'count': sum(1 for r in rows if r['band'] == key),
              'selected': chosen == key}
             for key, _lo, _hi, label in SIZE_BANDS]
    listed = [r for r in rows if not chosen or r['band'] == chosen]
    apart = [{**a, 'events_label': human(a.get('events'))}
             for a in (summary.get('apart') or [])]
    # The largest requests by name, right under the plot: the question a
    # reader asks of the tail is "what is that one", and scrolling a
    # hundred rows is not an answer.
    largest = sorted((r for r in rows if r.get('events')),
                     key=lambda r: r['events'], reverse=True)[:8]
    return render(request, 'pcs/request_size_plot.html', {
        'built_at': state.get('built_at'),
        'never_built': not state,
        'largest': largest,
        'summary': summary,
        'marks': marks,
        'thresholds': thresholds,
        'apart': apart,
        'median_label': human((summary.get('percentiles') or {}).get('50')),
        'cost': summary.get('cost') or {},
        'rows': listed,
        'bands': bands,
        'chosen_band': chosen,
        'listed_count': len(listed),
        'all_count': len(rows),
        'stated_rows': [r for r in rows if r.get('events')],
        'svg': distribution_svg(summary),
    })
