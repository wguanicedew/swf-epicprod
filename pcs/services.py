"""
PCS business logic — single source of truth for intake, linkage,
lifecycle, and submission state changes.

Both REST viewset actions and MCP tools call these functions. Functions
take plain Python types (no HTTP request, no MCP context) and return
model instances or raise ServiceError. The caller translates errors
to its native shape (DRF Response, MCP error dict).
"""
import csv as _csv
import hashlib as _hashlib
import io as _io
import json as _json
import logging as _logging
import os as _os
import re as _re
import uuid as _uuid
from datetime import datetime as _datetime

from django.conf import settings as _settings
from django.core.cache import cache as _cache
from django.db import connections, transaction
from django.db.models import Q
from django.utils import timezone as _timezone
from django.utils.dateparse import parse_datetime as _parse_datetime

from monitor_app.utils import format_datetime
from swf_epicprod.door_paths import (
    DOOR_PREFIXES, OSDF_BASE, OSDF_DOOR, OSDF_PATH, OSDF_PATHS,
    door_forms, evgen_tail, split_door_prefix, strip_door_prefix,
)

_log = _logging.getLogger(__name__)

from .models import (
    Dataset, ProdConfig, ProdTask, PandaTasks,
    Campaign, Questionnaire, ProdRequest, EvgenMark,
    PhysicsCategory, PhysicsTag, EvgenTag, SimuTag, RecoTag, BackgroundTag,
    ValidationResult,
)
from .name_tokens import (
    campaign_family,
    logical_name_from_physical_name,
    panda_attempt_name,
    panda_name_from_physical_name,
    sample_name_reserved_collision,
    try_number_from_physical_name,
)
from .physics_match import (
    K_TAG_PROCESSES, _RELEASE_REPOSITORY,
    derive_physics, derive_background, derive_evgen, single_particle_angle,
    taskname_remainder_path,
)


# The one ProdConfig row that marks "no configuration bound yet" — CSV
# imports and direct PanDA intake anchor here until the prod team binds a
# real configuration.
PLACEHOLDER_PRODCONFIG_NAME = 'Placeholder — no bound configuration'


class ServiceError(Exception):
    """Domain error with an HTTP-shaped status hint and detail message."""
    def __init__(self, detail, status=400):
        self.detail = detail
        self.status = status
        super().__init__(detail)


PROGRESS_SNAPSHOT_KEY = 'progress_snapshot'


def campaign_progress_snapshot_cache_key(campaign):
    if campaign is None:
        return ''
    return f'pcs:campaign-progress-snapshot:{campaign.pk}:{campaign.name}'


def load_campaign_progress_snapshot(campaign):
    key = campaign_progress_snapshot_cache_key(campaign)
    return _cache.get(key) if key else None


# Allowed ProdTask lifecycle transitions. Submission and post-submission
# state changes are recorded via prodtask_record_submission and
# automation, not direct human transitions.
#
# Imported catalog rows enter as ``draft`` and follow the normal flow. The one
# import status that is NOT a key here is ``past_output``: a frozen historical
# archive (terminal — clone it, via Copy, to base new production on it), so the
# generic set-status path can never move it. See
# PCS_DATASET_REQUEST_WORKFLOW.md §Lifecycle and EPICPROD_TASK_CATALOG.md §6.
PRODTASK_TRANSITIONS = {
    'draft':     {'ready'},
    'ready':     {'draft', 'submitted'},
    'submitted': {'completed', 'failed'},
    'completed': set(),
    'failed':    set(),
}

PUBLIC_CATALOG_KEYS = (
    'public_catalog_repo', 'public_catalog_issue', 'public_catalog_pr',
    'public_catalog_row_index', 'public_catalog_csv_path',
    'public_catalog_row_key', 'public_catalog_page_url',
    'public_catalog_commit_sha',
)

# Fields copied from ProdRequest → ProdTask at task creation. Both rows
# are independently mutable thereafter. Per
# memory:feedback-denormalization-ok — the duplication is intentional so
# catalog filter/display reads direct ProdTask columns without joining.
REQUEST_TO_TASK_COPY_FIELDS = (
    'requestor', 'priority',
    'pre_tdr_use', 'early_science_use', 'other_use', 'new_request',
)


def _to_int(value, default=0):
    try:
        if value in (None, ''):
            return default
        return int(value)
    except (TypeError, ValueError):
        return default


def _progress_output_file_count(output):
    """Best available dataset-level file count from a recorded output entry."""
    if not isinstance(output, dict):
        return 0
    count = _to_int(output.get('file_count'), 0)
    for rse in output.get('rses') or []:
        count = max(count, _to_int(rse.get('files'), 0))
    return count


def _progress_candidate_tasknames(task, output):
    names = []
    for value in (task.composed_name, task.name):
        if value:
            names.append(value)
    did = (output or {}).get('did') if isinstance(output, dict) else ''
    if did and ':' in did:
        did_name = did.split(':', 1)[1]
        names.extend([did_name, did_name.lstrip('/')])
        parts = [p for p in did_name.strip('/').split('/') if p]
        if len(parts) >= 3 and parts[0] in ('FULL', 'RECO', 'SIMU'):
            # Current legacy production names JLab Rucio outputs as
            # epic:/RECO/<campaign>/<detector>/<path...>, while PanDA task
            # names use group.EIC.<campaign>.<detector>.<path...>.
            names.append('group.EIC.' + '.'.join(parts[1:]))
        if did_name.endswith('.b1'):
            names.extend([did_name[:-3], did_name.lstrip('/')[:-3]])
    elif did:
        names.append(did)
    more = []
    replacements = (
        ('.e+.', '.e_plus.'),
        ('.e-.', '.e_minus.'),
        ('.pi+.', '.pi_plus.'),
        ('.pi-.', '.pi_minus.'),
    )
    for name in names:
        variants = {name}
        for a, b in replacements:
            new_variants = set()
            for v in variants:
                new_variants.add(v.replace(a, b))
                new_variants.add(v.replace(b, a))
            variants |= new_variants
        more.extend(variants)
    names.extend(more)
    return [n for i, n in enumerate(names) if n and n not in names[:i]]


def panda_tasks_physical_name(task, try_number):
    """Physical PanDA task/output name for one submission attempt."""
    return panda_attempt_name(task.composed_name, try_number)


def _log_dataset_name(task_name):
    return f'{task_name}_log/'


def panda_tasks_summary(task, *, include_live=False):
    """Compact association history for API/UI payloads.

    The compose page ships many task summaries, so live PanDA enrichment is
    opt-in. Use include_live=True only for focused task hydration or small
    detail payloads.
    """
    rows = getattr(task, '_prefetched_objects_cache', {}).get('panda_tasks')
    if rows is None:
        rows = task.panda_tasks.all()
    rows = list(rows)
    live_by_id = {}
    live_by_name = {}
    if include_live:
        ids = [row.jedi_task_id for row in rows if row.jedi_task_id]
        names = [row.task_name for row in rows if row.task_name]
        live_by_id, live_by_name, _ = _panda_progress_summaries(ids, names)

    summaries = []
    for row in sorted(rows, key=lambda item: item.try_number):
        live = (
            live_by_id.get(_to_int(row.jedi_task_id))
            or live_by_name.get(row.task_name)
            or {}
        )
        metadata = row.metadata or {}
        maxattempt = live.get('maxattempt')
        if maxattempt is None:
            maxattempt = metadata.get('maxattempt') or metadata.get('panda_maxattempt')
        if include_live and live:
            updates = {
                key: live.get(key)
                for key in ('status', 'maxattempt', 'nactive', 'nfinished',
                            'nfailed', 'nfinalfailed', 'nfilesfinished',
                            'nrunning', 'total_jobs',
                            'terminal_jobs', 'processing_percent',
                            'final_failure_rate')
                if live.get(key) is not None
            }
            if updates:
                metadata = {**metadata, **updates}
        summaries.append({
            'id': row.pk,
            'try_number': row.try_number,
            'jedi_task_id': row.jedi_task_id,
            'task_name': row.task_name,
            'out_ds': row.out_ds,
            'log_ds': row.log_ds,
            'site': live.get('site') or row.site,
            'status_snapshot': live.get('status') or row.status_snapshot,
            'association_source': row.association_source,
            'match_reason': row.match_reason,
            'maxattempt': maxattempt,
            'metadata': metadata,
            'current': bool(task.panda_task_id and row.jedi_task_id == task.panda_task_id),
            'created_at': row.created_at.isoformat() if row.created_at else '',
            'created_at_display': format_datetime(row.created_at) if row.created_at else '',
            'updated_at': row.updated_at.isoformat() if row.updated_at else '',
            'updated_at_display': format_datetime(row.updated_at) if row.updated_at else '',
        })
    return summaries


def _panda_task_name_exists(task_name):
    """Consult PanDA before reserving a name; an unavailable lookup blocks it."""
    from monitor_app.panda.constants import PANDA_SCHEMA

    try:
        with connections['panda'].cursor() as cursor:
            cursor.execute(
                f'SELECT 1 FROM "{PANDA_SCHEMA}"."jedi_tasks" '
                'WHERE "taskname" = %s LIMIT 1', [task_name])
            return cursor.fetchone() is not None
    except Exception as exc:
        raise ServiceError(
            'Cannot allocate a PanDA attempt name: PanDA name lookup failed.') from exc


def prodtask_allocate_panda_tasks(*, task, source='pcs_submit_request'):
    """Create the next PandaTasks association row before submission."""
    with transaction.atomic():
        locked = ProdTask.objects.select_for_update().get(pk=task.pk)
        # Different PCS records can share a composed identity. Serialize their
        # reservations as well as repeat submissions of this one task.
        if connections['default'].vendor == 'postgresql':
            name_lock = int.from_bytes(
                _hashlib.sha256(locked.composed_name.encode()).digest()[:8],
                'big', signed=True)
            with connections['default'].cursor() as cursor:
                cursor.execute('SELECT pg_advisory_xact_lock(%s)', [name_lock])
        last_try = (
            PandaTasks.objects
            .filter(prod_task=locked)
            .order_by('-try_number')
            .values_list('try_number', flat=True)
            .first()
        )
        try_number = (last_try or 0) + 1
        task_name = panda_tasks_physical_name(locked, try_number)
        # Rehoming an old attempt must not free its physical output namespace.
        # Also cover tasks submitted outside PCS and not yet associated here.
        while (PandaTasks.objects.filter(task_name=task_name).exists()
               or _panda_task_name_exists(task_name)):
            try_number += 1
            task_name = panda_tasks_physical_name(locked, try_number)
        row = PandaTasks.objects.create(
            prod_task=locked,
            try_number=try_number,
            task_name=task_name,
            out_ds=task_name,
            log_ds=_log_dataset_name(task_name),
            association_source=source,
            match_reason='allocated before PCS submission',
        )
    return row


def _try_number_from_physical_name(logical_name, physical_name):
    return try_number_from_physical_name(logical_name, physical_name)


def _next_try_number(task):
    last_try = (
        PandaTasks.objects
        .filter(prod_task=task)
        .order_by('-try_number')
        .values_list('try_number', flat=True)
        .first()
    )
    return (last_try or 0) + 1


def _match_prod_tasks_for_panda_name(panda_task_name):
    """Return exact PCS task matches for a PanDA taskName.

    No fuzzy matching: the physical name must reduce via registered suffix
    parsing to the PCS composed identity, the legacy stored task name, or one
    of the exact candidate names already used by campaign progress.
    """
    name = (panda_task_name or '').strip()
    if not name:
        return []
    base = logical_name_from_physical_name(name)
    direct = list(
        ProdTask.objects
        .select_related('dataset', 'prod_config')
        .filter(Q(dataset__composed_name=base) | Q(name=base))
    )
    if direct:
        return direct

    matches = []
    for task in (
        ProdTask.objects
        .select_related('dataset', 'prod_config')
        .exclude(overrides__isnull=True)
        .iterator()
    ):
        candidates = set()
        for output in task.outputs or [{}]:
            candidates.update(_progress_candidate_tasknames(task, output))
        if name in candidates or base in candidates:
            matches.append(task)
    return matches


_INTAKE_STRUCTURE_TOKENS = frozenset((
    'DIS', 'DDIS', 'SIDIS', 'EXCLUSIVE', 'EW_BSM', 'SINGLE', 'BACKGROUNDS',
    'NC', 'CC', 'ep', 'en',
))


def _intake_sample_candidate(remainder, derived):
    """Discriminating sample for a direct-intake dataset whose composed
    identity would otherwise collide: the remainder tokens the physics
    derivation did not consume, joined verbatim
    (docs/PCS_COMPOSED_NAME_FAMILIES.md step-2 policy)."""
    derived_values = {str(v) for v in (derived or {}).values()}
    kept = []
    for seg in taskname_remainder_path(remainder).split('/'):
        if not seg or seg in _INTAKE_STRUCTURE_TOKENS:
            continue
        norm = seg.replace('minQ2-', 'minQ2=')
        if _re.fullmatch(r'\d+x\d+', seg) or norm in derived_values:
            continue
        kept.append(seg)
    return '.'.join(kept)


def intake_direct_panda_task(panda_task, *, created_by='association_sweep'):
    """Auto-intake a directly submitted group.EIC production task.

    Commissioning/migration policy: everything lands in the catalog, whatever
    the submission path. For a PanDA task whose name has no PCS match, this
    creates the catalog structure the same way past-campaign assimilation
    does — Campaign from the version segment (lifecycle classified against
    the current campaign), Dataset from the name with the physics tag derived
    from the descriptive remainder (anchor tags elsewhere), anchor ProdConfig,
    and a ProdTask in status 'submitted' — then the normal association
    reconciler links the PanDA task to it.

    Returns ``(ProdTask|None, reason)``.
    """
    task_name = panda_name_from_physical_name(panda_task.get('taskname') or '')
    if not task_name.startswith('group.EIC.'):
        return None, 'not a group.EIC production taskname'
    parts = task_name.split('.')
    # group . EIC . <det_version: N.N.N> . <det_config> . <remainder...>
    if len(parts) < 8:
        return None, f'taskname too short to parse: {task_name!r}'
    det_version = '.'.join(parts[2:5])
    det_config = parts[5]
    remainder = '.'.join(parts[6:])
    if not _re.fullmatch(r'\d+\.\d+\.\d+', det_version) or not remainder:
        return None, f'unparseable taskname: {task_name!r}'

    # Idempotency precedes identity construction. A repeated JEDI submission
    # may reuse an already-intaken taskName/DID; that is another physical
    # attempt of the same sample, not a new dataset requiring a discriminator.
    did = f'group.EIC:{task_name}'
    existing_task = (ProdTask.objects.select_related('dataset')
                     .filter(name=task_name).first())
    if existing_task is not None:
        if existing_task.dataset.did != did:
            return None, (f'existing task {task_name!r} points at DID '
                          f'{existing_task.dataset.did!r}, expected {did!r}')
        return existing_task, 'existing direct intake'
    existing_dataset = Dataset.objects.filter(did=did).first()

    physics, evgen, simu, reco, cfg, _ = _ensure_csvimport_anchors()
    # The campaign is the family; the patch edition stays on the dataset
    # (detector_version, names) — docs/CAMPAIGN_FAMILY.md.
    family = campaign_family(det_version)
    current_camp = Campaign.objects.filter(lifecycle='current').first()
    current_v = _version_tuple(current_camp.name) if current_camp else None
    lc = 'future' if (current_v is not None
                      and _version_tuple(family) > current_v) else 'past'

    with transaction.atomic():
        campaign, _created = Campaign.objects.get_or_create(
            name=family,
            defaults={'lifecycle': lc,
                      'description': f'Auto-created on intake of direct PanDA '
                                     f'submissions for {det_version}',
                      'created_by': created_by},
        )

        beam = ''
        beam_match = _re.search(r'\.(\d+x\d+)(\.|$)', remainder)
        if beam_match:
            beam = beam_match.group(1)
        derived = derive_physics(taskname_remainder_path(remainder), beam=beam)
        row_physics_tag = physics
        if derived is None:
            pass  # unresolved physics stays on the placeholder anchor
        elif derived.get('process') in K_TAG_PROCESSES:
            row_physics_tag = _no_signal_physics_tag()
        else:
            row_physics_tag, _ = find_or_create_physics_tag(
                derived, created_by=created_by)
        # The software tags are never placeholders: the release pair from
        # the version in the name, and the evgen tag the task name supports
        # or the sentinel that says nothing recorded it.
        row_simu, row_reco = campaign_stage_tags(det_version, created_by=created_by)
        row_evgen_tag = evgen_tag_for_source(
            taskname_remainder_path(remainder), created_by=created_by)

        # Composed-identity guard (docs/PCS_COMPOSED_NAME_INTEGRITY.md
        # step 2): a new dataset whose composed name already exists gets
        # a discriminating sample from the underived remainder tokens.
        # When no discriminator exists, the arriving task derives the
        # same classification as the holder — the same identity by the
        # tags-classify rule — so it attaches to the existing dataset
        # rather than erroring: this task is another physical attempt of
        # that identity, not a new dataset.
        from monitor_app.epicprod_logging import log_epicprod_action
        sample_name = ''
        dataset = existing_dataset
        if dataset is None:
            probe = Dataset(
                scope='group.EIC', detector_version=det_version,
                detector_config=det_config, physics_tag=row_physics_tag,
                evgen_tag=row_evgen_tag, simu_tag=row_simu, reco_tag=row_reco)
            probe_name = probe.build_dataset_name()
            if Dataset.objects.filter(composed_name=probe_name).exists():
                candidate = _intake_sample_candidate(remainder, derived)
                if candidate and not sample_name_reserved_collision(candidate):
                    sample_name = candidate
                    log_epicprod_action(
                        'pcs', 'direct_intake_sample', outcome='ok',
                        subject_type='dataset', subject_key=task_name,
                        reason=f'composed-name collision; sample {candidate!r}')
                else:
                    holder = (Dataset.objects
                              .filter(composed_name=probe_name)
                              .order_by('id').first())
                    if holder is not None:
                        dataset = holder
                        log_epicprod_action(
                            'pcs', 'direct_intake_sample', outcome='ok',
                            subject_type='dataset', subject_key=task_name,
                            reason='composed-name collision resolved to '
                                   f'existing identity {probe_name!r}')
                    else:
                        log_epicprod_action(
                            'pcs', 'direct_intake_sample', outcome='error',
                            sublevel='high', live_default=True,
                            subject_type='dataset', subject_key=task_name,
                            reason='composed-name collision with no usable '
                                   f'discriminator (candidate {candidate!r})')

        if dataset is None:
            dataset, _ds_created = Dataset.objects.get_or_create(
                did=did,
                defaults={
                    'dataset_name': task_name,
                    'scope': 'group.EIC',
                    'detector_version': det_version,
                    'detector_config': det_config,
                    'campaign': campaign,
                    'physics_tag': row_physics_tag,
                    'evgen_tag': row_evgen_tag,
                    'simu_tag': row_simu,
                    'reco_tag': row_reco,
                    'sample_name': sample_name,
                    'description': 'Auto-intake of direct PanDA submission',
                    'metadata': {
                        'source': {'kind': 'panda_taskname',
                                   'location': task_name},
                        'direct_intake': {
                            'jeditaskid': panda_task.get('jeditaskid'),
                            'username': panda_task.get('username') or '',
                        },
                    },
                    'created_by': created_by,
                },
            )

        task, _t_created = ProdTask.objects.get_or_create(
            name=task_name,
            defaults={
                'status': 'submitted',
                'dataset': dataset,
                'prod_config': cfg,
                'campaign': campaign,
                'description': (f'Auto-intake of direct PanDA submission '
                                f'jediTaskID={panda_task.get("jeditaskid")}'),
                'created_by': created_by,
            },
        )
    return task, 'intaken'


def panda_attempt_walltime_hours(jedi_task_id, margin=1.5, floor_hours=2.0,
                                 cap_hours=48.0):
    """The walltime a rerun of an attempt's own chunks needs, from the
    attempt's finished jobs in the PanDA record: the longest finished job
    times ``margin``, at least ``floor_hours``, at most ``cap_hours``.
    Returns (hours, evidence, longest_hours) or (None, reason, None)
    without a finished job.

    A residual rerun reruns the attempt's chunks as they were, so the
    original jobs' durations are the measure, not the configuration's
    target; a legacy attempt ran under a 96-hour limit with chunks that
    take three to four hours (task 38952, 2026-09-10), and a rerun under
    the two-hour default died at the wall on every job."""
    from monitor_app.panda.constants import PANDA_SCHEMA
    sql = f'''
        SELECT COUNT(*),
               MAX(EXTRACT(EPOCH FROM ("endtime" - "starttime"))),
               AVG(EXTRACT(EPOCH FROM ("endtime" - "starttime")))
        FROM "{PANDA_SCHEMA}"."jobsarchived4"
        WHERE "jeditaskid" = %s AND "jobstatus" = 'finished'
          AND "starttime" IS NOT NULL AND "endtime" IS NOT NULL
    '''
    try:
        with connections['panda'].cursor() as cursor:
            cursor.execute(sql, [int(jedi_task_id)])
            n, longest, mean = cursor.fetchone()
    except Exception as e:                                    # noqa: BLE001
        _log.warning('attempt walltime fetch failed for task %s: %s',
                     jedi_task_id, e)
        return None, f'PanDA record unavailable: {e}', None
    if not n or not longest:
        return None, f'no finished job of PanDA task {jedi_task_id}', None
    hours = min(max(float(longest) * margin / 3600.0, floor_hours), cap_hours)
    return hours, (f'{n} finished jobs of PanDA task {jedi_task_id}: '
                   f'longest {float(longest) / 3600:.1f} h, mean '
                   f'{float(mean) / 3600:.1f} h; walltime {hours:.1f} h '
                   f'(x{margin}, floor {floor_hours:g} h, cap {cap_hours:g} h)'), \
        float(longest) / 3600.0


def panda_attempt_bad_input_seqs(jedi_task_id):
    """Candidate simulation exit-1 sequences from each row's latest job.

    This query does not establish a per-row DDSim FATAL diagnosis.
    """
    from monitor_app.panda.constants import PANDA_SCHEMA
    sql = f'''
        SELECT DISTINCT ON (c."lfn") c."lfn", j."jobstatus",
               j."transexitcode", j."jobmetrics"
        FROM "{PANDA_SCHEMA}"."jedi_dataset_contents" c
        JOIN "{PANDA_SCHEMA}"."jedi_datasets" d
          ON d."datasetid" = c."datasetid" AND d."jeditaskid" = c."jeditaskid"
        LEFT JOIN "{PANDA_SCHEMA}"."jobsarchived4" j ON j."pandaid" = c."pandaid"
        WHERE c."jeditaskid" = %s AND d."type" = 'pseudo_input'
          AND d."datasetname" = 'seq_number' AND c."pandaid" IS NOT NULL
        ORDER BY c."lfn", c."pandaid" DESC
    '''
    try:
        with connections['panda'].cursor() as cursor:
            cursor.execute(sql, [int(jedi_task_id)])
            records = cursor.fetchall()
    except Exception as e:                                    # noqa: BLE001
        _log.warning('bad-input fetch failed for task %s: %s', jedi_task_id, e)
        return None, f'PanDA record unavailable: {e}'
    if not records:
        return None, f'no job record for the rows of PanDA task {jedi_task_id}'
    seqs = set()
    for lfn, jobstatus, exit_code, metrics in records:
        from swf_epicprod.payload.metric_keys import parse
        metrics = parse(metrics or '')
        if (str(lfn).isdigit() and jobstatus == 'failed'
                and str(exit_code).strip() == '1'
                and metrics.get('stage') == 'simulation'
                and metrics.get('stage_status') == 'fail'):
            seqs.add(int(lfn))
    return seqs, (f'{len(seqs)} of the {len(records)} rows of PanDA task '
                  f'{jedi_task_id} last stopped in simulation with payload '
                  f'exit 1')


QUEUE_WALLTIME_MARGIN_HOURS = 0.1


def panda_queue_walltime_cap(queue, walltime_hours, observed_longest_hours=None):
    """The declared walltime of a task pointed at ``queue``, held just under
    the queue's ``maxtime`` (schedconfig, a PanDA table read) so brokerage
    accepts it: JEDI finds no candidate when the declaration exceeds the
    queue's limit (task 39721, 2026-09-11: 5.8 h declared against a 3 h
    queue). Returns (hours, cap) where cap is None when the queue names
    no limit, else {queue, maxtime_hours, declared_hours, capped, hours,
    observed_longest_hours, mismatch}; ``mismatch`` is true when the
    attempt's own jobs ran longer than the queue declares, which says the
    queue's declaration is wrong, not the estimate."""
    if not queue:
        return walltime_hours, None
    from monitor_app.panda.queries import get_queue
    cfg = (get_queue(queue) or {}).get('queue') or {}
    try:
        maxtime = int(cfg.get('maxtime') or 0)
    except (TypeError, ValueError):
        maxtime = 0
    if maxtime <= 0:
        return walltime_hours, None
    maxtime_hours = maxtime / 3600.0
    cap = {'queue': queue, 'maxtime_hours': round(maxtime_hours, 2),
           'declared_hours': round(float(walltime_hours), 2), 'capped': False,
           'hours': round(float(walltime_hours), 2),
           'observed_longest_hours': (round(float(observed_longest_hours), 2)
                                      if observed_longest_hours else None),
           'mismatch': bool(observed_longest_hours
                            and float(observed_longest_hours) > maxtime_hours)}
    hours = float(walltime_hours)
    if hours > maxtime_hours - QUEUE_WALLTIME_MARGIN_HOURS:
        hours = max(maxtime_hours - QUEUE_WALLTIME_MARGIN_HOURS, QUEUE_WALLTIME_MARGIN_HOURS)
        cap['capped'] = True
        cap['hours'] = round(hours, 2)
    return hours, cap


def _panda_executed_identity(jedi_task_id):
    """The executed software identity of a PanDA task: the container(s)
    recorded on its jobs — immutable execution evidence from the PanDA
    DB, independent of whatever ProdConfig the catalog row carries.
    Returns {} when no job records a container."""
    from monitor_app.panda.constants import PANDA_SCHEMA
    sql = f'''
        SELECT "container_name", COUNT(*) AS cnt
        FROM (
            SELECT "container_name" FROM "{PANDA_SCHEMA}"."jobsactive4"
             WHERE "jeditaskid" = %s AND "container_name" IS NOT NULL
            UNION ALL
            SELECT "container_name" FROM "{PANDA_SCHEMA}"."jobsarchived4"
             WHERE "jeditaskid" = %s AND "container_name" IS NOT NULL
        ) c
        GROUP BY "container_name"
        ORDER BY cnt DESC
        LIMIT 3
    '''
    try:
        with connections['panda'].cursor() as cursor:
            cursor.execute(sql, [jedi_task_id, jedi_task_id])
            rows = cursor.fetchall()
    except Exception as e:                                    # noqa: BLE001
        _log.warning('executed-identity fetch failed for task %s: %s',
                     jedi_task_id, e)
        return {}
    if not rows:
        return {}
    return {
        'container_image': rows[0][0],
        'containers': [{'container': r[0], 'jobs': r[1]} for r in rows],
        'source': 'PanDA job container_name',
        'checked_at': _timezone.now().isoformat(),
    }


def reconcile_panda_task_association(panda_task):
    """Create a PandaTasks row for an externally discovered PanDA task.

    Returns ``(ProdTask|None, PandaTasks|None, reason)``. Association is created
    only on a single exact match; ambiguous or unmatched names are reported and
    left untouched.
    """
    try:
        jedi_task_id = int(panda_task.get('jeditaskid'))
    except (TypeError, ValueError):
        return None, None, 'missing jeditaskid'
    task_name = panda_name_from_physical_name(panda_task.get('taskname') or '')
    if not task_name:
        return None, None, 'missing PanDA taskname'

    row = (
        PandaTasks.objects
        .select_related('prod_task', 'prod_task__dataset', 'prod_task__prod_config')
        .filter(jedi_task_id=jedi_task_id)
        .first()
    )
    if row:
        # The stored status follows PanDA on every visit, so the nightly
        # sweep keeps the record in step with the live task: the pages
        # read PanDA live, but the campaign analytics and assessments read
        # the store, which otherwise held the status at association time.
        status = str(panda_task.get('status') or '')
        if status and status != row.status_snapshot:
            row.status_snapshot = status
            row.save(update_fields=['status_snapshot', 'updated_at'])
        return row.prod_task, row, 'existing jediTaskID association'

    matches = _match_prod_tasks_for_panda_name(task_name)
    if not matches:
        return None, None, f'no exact PCS match for PanDA taskname {task_name!r}'
    if len(matches) > 1:
        return None, None, f'ambiguous PCS match for PanDA taskname {task_name!r}'

    task = matches[0]
    try_number = _try_number_from_physical_name(task.composed_name, task_name)
    if try_number is None:
        try_number = _try_number_from_physical_name(task.name, task_name)
    if try_number is None:
        try_number = _next_try_number(task)

    metadata = {
        'panda_status': panda_task.get('status') or '',
        'username': panda_task.get('username') or '',
        'workinggroup': panda_task.get('workinggroup') or '',
        'processingtype': panda_task.get('processingtype') or '',
    }
    executed = _panda_executed_identity(jedi_task_id)
    if executed:
        metadata['executed'] = executed
    with transaction.atomic():
        # Serialize attempt allocation on the logical PCS task. PanDA may
        # submit a new jediTaskID under an unchanged taskName; taskName is a
        # lookup value, not the physical-attempt identity.
        locked_task = ProdTask.objects.select_for_update().get(pk=task.pk)
        existing_jedi = (PandaTasks.objects.select_for_update()
                         .filter(jedi_task_id=jedi_task_id).first())
        if existing_jedi is not None:
            if existing_jedi.prod_task_id != locked_task.pk:
                return None, None, (
                    f'jediTaskID {jedi_task_id} is already associated '
                    'with another PCS task')
            return (locked_task, existing_jedi,
                    'existing jediTaskID association')

        same_name = list(
            PandaTasks.objects.select_for_update()
            .filter(task_name=task_name).order_by('try_number'))
        if any(row.prod_task_id != locked_task.pk for row in same_name):
            return None, None, (
                f'PanDA taskname {task_name!r} already associated elsewhere')

        # Preserve the preallocated-submission path: an unassigned row with
        # this physical name is waiting for its JEDI id. Otherwise this is a
        # repeated-name physical attempt and receives the next PCS try number.
        row = next((entry for entry in same_name
                    if entry.jedi_task_id is None), None)
        if row is None:
            occupied = set(
                PandaTasks.objects.filter(prod_task=locked_task)
                .values_list('try_number', flat=True))
            while try_number in occupied:
                try_number += 1
            row = PandaTasks.objects.create(
                prod_task=locked_task,
                try_number=try_number,
                task_name=task_name,
                out_ds=task_name,
                log_ds=_log_dataset_name(task_name),
                jedi_task_id=jedi_task_id,
                site=panda_task.get('site') or '',
                status_snapshot=panda_task.get('status') or '',
                association_source='dynamic_taskname_match',
                match_reason=f'exact PanDA taskname match: {task_name}',
                metadata=metadata,
            )
        else:
            row.jedi_task_id = jedi_task_id
            row.status_snapshot = panda_task.get('status') or row.status_snapshot
            row.metadata = {**(row.metadata or {}), **metadata}
            row.save(update_fields=['jedi_task_id', 'status_snapshot',
                                    'metadata', 'updated_at'])
    return locked_task, row, 'created dynamic exact taskname association'


def _panda_progress_summaries(task_ids, tasknames):
    """Return read-only PanDA task summaries keyed by JEDI id and task name."""
    ids = sorted({_to_int(tid) for tid in task_ids if _to_int(tid)})
    names = sorted({str(n) for n in tasknames if n})
    if not ids and not names:
        return {}, {}, []

    from monitor_app.panda.constants import PANDA_SCHEMA
    from monitor_app.panda.queries import _get_task_job_counts
    from monitor_app.panda.sql import row_to_dict

    fields = [
        'jeditaskid', 'taskname', 'status', 'username',
        'creationdate', 'modificationtime', 'processingtype',
        'site', 'workinggroup', 'errordialog',
    ]
    clauses = []
    params = []
    if ids:
        clauses.append('"jeditaskid" IN (' + ','.join(['%s'] * len(ids)) + ')')
        params.extend(ids)
    if names:
        clauses.append('"taskname" IN (' + ','.join(['%s'] * len(names)) + ')')
        params.extend(names)
    sql = f"""
        SELECT {', '.join(f'"{field}"' for field in fields)}
        FROM "{PANDA_SCHEMA}"."jedi_tasks"
        WHERE {' OR '.join(clauses)}
        ORDER BY "jeditaskid" DESC
    """

    try:
        with connections['panda'].cursor() as cursor:
            cursor.execute(sql, params)
            rows = [row_to_dict(row, fields) for row in cursor.fetchall()]
    except Exception as e:
        return {}, {}, [f'PanDA task lookup failed: {e}']

    counts = _get_task_job_counts([row['jeditaskid'] for row in rows])
    by_id = {}
    by_name = {}
    for row in rows:
        tid = _to_int(row.get('jeditaskid'))
        c = counts.get(tid, {})
        nactive = _to_int(c.get('nactive'))
        nfinished = _to_int(c.get('nfinished'))
        nfailed = _to_int(c.get('nfailed'))
        nfinalfailed = _to_int(c.get('nfinalfailed'))
        nfilesfinished = _to_int(c.get('nfilesfinished'))
        nrunning = _to_int(c.get('nrunning'))
        total_jobs = nactive + nfinished + nfailed
        terminal_jobs = nfinished + nfailed
        row.update({
            'nactive': nactive,
            'nfinished': nfinished,
            'nfailed': nfailed,
            'nfinalfailed': nfinalfailed,
            'nfilesfinished': nfilesfinished,
            'nrunning': nrunning,
            'maxattempt': c.get('maxattempt'),
            'total_jobs': total_jobs,
            'terminal_jobs': terminal_jobs,
            'processing_percent': (
                round(100 * terminal_jobs / total_jobs, 1) if total_jobs else None
            ),
            # Final failures are retry-exhausted input files (JEDI file-level
            # accounting), so the rate denominator is terminal input files.
            'final_failure_rate': (
                round(100 * nfinalfailed / (nfinalfailed + nfilesfinished), 1)
                if (nfinalfailed + nfilesfinished) else None
            ),
        })
        by_id[tid] = row
        by_name.setdefault(row.get('taskname') or '', row)
    return by_id, by_name, []


def refresh_campaign_progress_snapshot(campaign, *, generated_by='operator'):
    """Build and store the cached campaign progress view.

    Reads existing PCS output records and bounded PanDA summaries. It never
    queries Rucio; Rucio output facts come from ``ProdTask.overrides['outputs']``.
    """
    if campaign is None:
        raise ServiceError('No campaign selected for progress refresh.', status=400)

    tasks = list(
        ProdTask.objects
        .select_related('campaign', 'dataset', 'prod_config')
        .prefetch_related('panda_tasks')
        .filter(campaign=campaign)
        .order_by('-updated_at')
    )
    panda_ids = []
    panda_ids_by_task = {}
    for task in tasks:
        ids = [row.jedi_task_id for row in task.panda_tasks.all() if row.jedi_task_id]
        if task.panda_task_id and task.panda_task_id not in ids:
            ids.insert(0, task.panda_task_id)
        panda_ids_by_task[task.pk] = ids
        panda_ids.extend(ids)
    taskname_candidates = []
    candidate_names_by_task_output = {}
    for task in tasks:
        for index, output in enumerate(task.outputs or [{}]):
            candidates = _progress_candidate_tasknames(task, output)
            candidate_names_by_task_output[(task.pk, index)] = candidates
            taskname_candidates.extend(candidates)

    panda_by_id, panda_by_name, errors = _panda_progress_summaries(
        panda_ids, taskname_candidates)

    rows = {}
    for task in tasks:
        cfg = task.get_effective_config()
        data = cfg.get('data') or {}
        configured_jobs = _to_int(data.get('n_jobs'), 0) or None
        direct_panda = None
        for panda_id in panda_ids_by_task.get(task.pk, []):
            direct_panda = panda_by_id.get(_to_int(panda_id))
            if direct_panda:
                break
        outputs = []

        for index, output in enumerate(task.outputs):
            matched = direct_panda
            link = 'recorded PanDA task' if matched else ''
            if not matched:
                for candidate in candidate_names_by_task_output.get((task.pk, index), []):
                    matched = panda_by_name.get(candidate)
                    if matched:
                        link = 'task-name match'
                        break

            file_count = _progress_output_file_count(output)
            expected_jobs = None
            expected_source = ''
            if matched and matched.get('total_jobs'):
                expected_jobs = matched['total_jobs']
                expected_source = 'observed PanDA jobs'
            elif configured_jobs:
                expected_jobs = configured_jobs
                expected_source = 'configured jobs'

            pct = round(100 * file_count / expected_jobs, 1) if expected_jobs else None
            outputs.append({
                'did': output.get('did') or '',
                'stage': output.get('stage') or '',
                'file_count': file_count,
                'bytes': _to_int(output.get('bytes'), 0),
                # Absent completion evidence reads as incomplete — a
                # missing key must never present as placed output.
                'complete': bool(output.get('complete', False)),
                'checked_at': output.get('checked_at') or '',
                'expected_jobs': expected_jobs,
                'expected_source': expected_source,
                'completion_percent': pct,
                'completion_label': f'{pct:.1f}%' if pct is not None else '',
                'completion_width': min(100, pct) if pct is not None else 0,
                'processing': matched or {},
                'processing_backend': 'PanDA' if matched else '',
                'link': link,
            })

        rows[str(task.pk)] = {
            'task_id': task.pk,
            'task_name': task.composed_name,
            'configured_jobs': configured_jobs,
            'outputs': outputs,
            'has_processing': bool(direct_panda or any(o.get('processing') for o in outputs)),
        }

    snapshot = {
        'version': 1,
        'campaign': campaign.name,
        'generated_at': _timezone.now().isoformat(),
        'generated_by': generated_by,
        'task_count': len(tasks),
        'rows': rows,
        'errors': errors,
    }
    _cache.set(campaign_progress_snapshot_cache_key(campaign), snapshot, None)
    return {
        'campaign': campaign.name,
        'tasks': len(tasks),
        'errors': errors,
        'generated_at': snapshot['generated_at'],
    }


# ---------------------------------------------------------------------------
# Questionnaire
# ---------------------------------------------------------------------------

QUESTIONNAIRE_FIELD_MAP = {
    'submitted_at': (
        'Timestamp',
        'submitted_at',
    ),
    'description': (
        'Name the dataset, generator, and purpose',
        'description',
    ),
    'repository': (
        'Location of the repository with version control enforced per the input-processing guidelines (e.g. a tagged generator or steering-file repository)',
        'Provide the location of the repository with proper version control enforced according to the input processing guidelines. See https://github.com/eic/LambdaGen/tags (only steering files+metadata) or https://github.com/eic/DEMPgen/tags (generator+steering files+metadata) for example.',
        'repository',
    ),
    'contact': (
        'Who is the contact person for the dataset generation',
        'Who is the contact person for the dataset generation?',
        'contact',
    ),
    'nevents': (
        'How many events are requested',
        'How many events are you requesting?',
        'nevents',
    ),
    'benchmark': (
        'Time to simulate the first 100 events and disk space the output file occupies',
        'How much time does it take to simulate the first 100 events of the dataset and how much diskspace does the output file occupy?',
        'benchmark',
    ),
    'estimate': (
        'Total compute or storage required for the dataset, with justification for requests above 1% of the campaign budget (~120 core-years and ~35 TB per month)',
        'Use the answers to the last two questions to estimate how much total compute or storage will be required for the entire dataset. Overall campaign compute budget per month is ~120 Core Years and ~35 TB. For requests that are bigger than 1% of these values, provide justification.',
        'estimate',
    ),
}


def _row_value(row, aliases):
    lower = {str(k).strip().lower(): v for k, v in row.items()}
    for alias in aliases:
        key = alias.strip().lower()
        if key in lower:
            return '' if lower[key] is None else str(lower[key]).strip()
    return ''


def _parse_questionnaire_timestamp(value):
    if not value:
        raise ServiceError('Questionnaire row is missing Timestamp/submitted_at.')
    parsed = _parse_datetime(value)
    if parsed is None:
        for fmt in (
            '%m/%d/%Y %H:%M:%S',
            '%m/%d/%Y %H:%M',
            '%Y-%m-%d %H:%M:%S',
            '%Y-%m-%d %H:%M',
        ):
            try:
                parsed = _datetime.strptime(value, fmt)
                break
            except ValueError:
                continue
    if parsed is None:
        raise ServiceError(f'Could not parse questionnaire timestamp {value!r}.')
    if _timezone.is_naive(parsed):
        parsed = _timezone.make_aware(parsed, _timezone.get_current_timezone())
    return parsed


def _questionnaire_payload_from_row(row):
    payload = {
        field: _row_value(row, aliases)
        for field, aliases in QUESTIONNAIRE_FIELD_MAP.items()
    }
    payload['submitted_at'] = _parse_questionnaire_timestamp(payload['submitted_at'])
    return payload


def _questionnaire_content_hash(payload):
    content = {
        k: (payload[k].isoformat() if k == 'submitted_at' else payload[k])
        for k in (
            'submitted_at', 'description', 'repository', 'contact',
            'nevents', 'benchmark', 'estimate',
        )
    }
    raw = _json.dumps(content, sort_keys=True, separators=(',', ':'))
    return _hashlib.sha256(raw.encode('utf-8')).hexdigest()


@transaction.atomic
def questionnaire_intake(rows, *, source_url='', created_by='questionnaire_import'):
    """Idempotently mirror Google Form response rows into Questionnaire.

    The Google Form remains the user-facing authority. PCS keys on the form
    timestamp and updates the mirror only when the mirrored response content
    hash changes.
    """
    summary = {'created': 0, 'updated': 0, 'unchanged': 0, 'items': []}
    for idx, row in enumerate(rows, start=1):
        if not isinstance(row, dict):
            raise ServiceError(f'Questionnaire row {idx} is not an object.')
        payload = _questionnaire_payload_from_row(row)
        content_hash = _questionnaire_content_hash(payload)
        source_row = str(idx)
        defaults = {
            **payload,
            'source_url': source_url or '',
            'source_row': source_row,
            'content_hash': content_hash,
            'created_by': created_by,
        }
        questionnaire, created = Questionnaire.objects.get_or_create(
            submitted_at=payload['submitted_at'],
            defaults=defaults,
        )
        if created:
            action = 'created'
            summary['created'] += 1
        elif questionnaire.content_hash != content_hash:
            for field in (
                'description', 'repository', 'contact', 'nevents',
                'benchmark', 'estimate',
            ):
                setattr(questionnaire, field, payload[field])
            questionnaire.source_url = source_url or questionnaire.source_url
            questionnaire.source_row = source_row
            questionnaire.content_hash = content_hash
            questionnaire.save(update_fields=[
                'description', 'repository', 'contact', 'nevents',
                'benchmark', 'estimate', 'source_url', 'source_row',
                'content_hash', 'updated_at',
            ])
            action = 'updated'
            summary['updated'] += 1
        else:
            action = 'unchanged'
            summary['unchanged'] += 1
        summary['items'].append({'id': questionnaire.pk, 'action': action})
    return summary


def questionnaire_intake_csv(csv_text, *, source_url='', created_by='questionnaire_import'):
    if not csv_text:
        raise ServiceError('csv_text is required.')
    rows = _csv.DictReader(_io.StringIO(csv_text))
    return questionnaire_intake(
        list(rows), source_url=source_url, created_by=created_by)


def rebuild_questionnaire_match_cache(*, updated_by='questionnaire_match'):
    """Rebuild task-local questionnaire-match caches.

    ``Questionnaire.data['prod_matches']`` is the editable source of truth.
    Catalog and compose views read the inverse cache from
    ``ProdTask.overrides['questionnaire_matches']`` so page rendering never
    scans every questionnaire.

    Matches bind to physics configurations (CAMPAIGN_CONTINUUM.md —
    requests over physics configurations): each accepted match carries
    ``pc_anchor``, the composed name of the matched task's dataset,
    self-healed here on every rebuild; the cache attaches the match to
    every task whose dataset resolves to the same configuration, so a
    match recorded against one campaign's edition is inherited by every
    other edition of the same physics without re-matching. Unresolved
    configurations key uniquely and never fan out.
    """
    from .physics_config import physics_config_key
    tasks = list(ProdTask.objects.select_related(
        'dataset', 'dataset__physics_tag', 'dataset__evgen_tag',
        'dataset__background_tag').all())
    by_id = {task.pk: task for task in tasks}
    by_name = {}
    for task in tasks:
        if task.name:
            by_name[task.name] = task
        if task.composed_name:
            by_name[task.composed_name] = task

    # Configuration resolution: one key per composed identity, and the
    # task pks realizing each configuration across campaigns.
    key_by_name = {}
    task_pks_by_key = {}
    for task in tasks:
        if not task.dataset_id:
            continue
        name = task.composed_name
        if name not in key_by_name:
            key_by_name[name] = physics_config_key(task.dataset)['key']
        task_pks_by_key.setdefault(key_by_name[name], set()).add(task.pk)

    matches_by_task = {}
    questionnaire_count = 0
    accepted_count = 0
    unresolved_count = 0
    changed_questionnaires = []
    for questionnaire in Questionnaire.objects.all().only('id', 'data'):
        questionnaire_count += 1
        anchors_healed = False
        for match in (questionnaire.data or {}).get('prod_matches') or []:
            if not isinstance(match, dict):
                continue
            if (match.get('status') or 'accepted') != 'accepted':
                continue
            accepted_count += 1
            task = None
            task_id = match.get('task_id')
            if isinstance(task_id, int):
                task = by_id.get(task_id)
            elif str(task_id).isdigit():
                task = by_id.get(int(task_id))
            if task is None:
                task = by_name.get(match.get('task_name') or '')
            if task is None:
                task = by_name.get(match.get('legacy_name') or '')
            if task is None:
                unresolved_count += 1
                continue
            anchor = task.composed_name if task.dataset_id else ''
            if anchor and match.get('pc_anchor') != anchor:
                match['pc_anchor'] = anchor
                anchors_healed = True
            entry = {
                'questionnaire_id': questionnaire.pk,
                'confidence': match.get('confidence') or '',
                'reason': match.get('reason') or '',
                'matched_at': match.get('matched_at') or '',
            }
            target_pks = {task.pk}
            key = key_by_name.get(anchor)
            if key is not None:
                target_pks.update(task_pks_by_key.get(key, ()))
            for target_pk in target_pks:
                bucket = matches_by_task.setdefault(target_pk, [])
                if not any(e['questionnaire_id'] == questionnaire.pk
                           for e in bucket):
                    bucket.append(entry)
        if anchors_healed:
            changed_questionnaires.append(questionnaire)
    if changed_questionnaires:
        Questionnaire.objects.bulk_update(
            changed_questionnaires, ['data'], batch_size=200)

    now = _timezone.now()
    changed = []
    for task in tasks:
        overrides = dict(task.overrides or {})
        existing = overrides.get('questionnaire_matches') or []
        rebuilt = matches_by_task.get(task.pk, [])
        if existing == rebuilt:
            continue
        if rebuilt:
            overrides['questionnaire_matches'] = rebuilt
            overrides['questionnaire_matches_updated_at'] = now.isoformat()
            overrides['questionnaire_matches_updated_by'] = updated_by
        else:
            overrides.pop('questionnaire_matches', None)
            overrides.pop('questionnaire_matches_updated_at', None)
            overrides.pop('questionnaire_matches_updated_by', None)
        task.overrides = overrides
        task.updated_at = now
        changed.append(task)
    if changed:
        ProdTask.objects.bulk_update(changed, ['overrides', 'updated_at'], batch_size=200)
    return {
        'questionnaires': questionnaire_count,
        'accepted_matches': accepted_count,
        'resolved_matches': sum(len(v) for v in matches_by_task.values()),
        'unresolved_matches': unresolved_count,
        'tasks_updated': len(changed),
        'anchors_healed': len(changed_questionnaires),
    }


# ---------------------------------------------------------------------------
# Dataset
# ---------------------------------------------------------------------------

def dataset_intake(*, source_location, source_kind='csv_manifest',
                   scope='group.EIC.evgen', stage='evgen',
                   detector_version=None, detector_config=None,
                   physics_tag_label=None, evgen_tag_label=None,
                   simu_tag_label=None, reco_tag_label=None,
                   background_tag_label=None, sample_name='',
                   description='', created_by):
    """
    Idempotent intake of an external (e.g. EVGEN CSV manifest) Dataset.

    Idempotency key: ``(source.kind, source.location)``, a door path
    matching under either door prefix.

    Returns ``(dataset, was_created)``.
    """
    if not source_location:
        raise ServiceError('source_location is required')

    existing = Dataset.objects.filter(
        metadata__source__location__in=door_forms(source_location),
        metadata__source__kind=source_kind,
    ).first()
    if existing:
        return existing, False

    required = {
        'detector_version': detector_version,
        'detector_config':  detector_config,
        'physics_tag':      physics_tag_label,
        'evgen_tag':        evgen_tag_label,
        'simu_tag':         simu_tag_label,
        'reco_tag':         reco_tag_label,
    }
    missing = [k for k, v in required.items() if not v]
    if missing:
        raise ServiceError(
            f'No existing Dataset for {source_kind}:{source_location}; '
            f'creation requires: {", ".join(missing)}'
        )

    tag_specs = {
        'physics_tag': (PhysicsTag, physics_tag_label),
        'evgen_tag':   (EvgenTag,   evgen_tag_label),
        'simu_tag':    (SimuTag,    simu_tag_label),
        'reco_tag':    (RecoTag,    reco_tag_label),
    }
    tags = {}
    for field, (model, label) in tag_specs.items():
        tag = model.objects.filter(tag_label=label).first()
        if not tag:
            raise ServiceError(f'{field} not found: {label}')
        tags[field] = tag

    if background_tag_label:
        bg = BackgroundTag.objects.filter(tag_label=background_tag_label).first()
        if not bg:
            raise ServiceError(f'background_tag not found: {background_tag_label}')
        tags['background_tag'] = bg

    campaign = Campaign.objects.filter(name=detector_version).first()
    ds = Dataset(
        scope=scope,
        detector_version=detector_version,
        detector_config=detector_config,
        campaign=campaign,
        sample_name=sample_name,
        description=description,
        metadata={
            'stage': stage,
            'source': {'kind': source_kind, 'location': source_location},
        },
        created_by=created_by,
        **tags,
    )
    try:
        ds.save()
    except Exception as e:
        raise ServiceError(str(e))
    return ds, True


# ---------------------------------------------------------------------------
# ProdTask
# ---------------------------------------------------------------------------

def prodtask_intake(*, payload, created_by):
    """
    Idempotent intake of a draft ProdTask.

    Idempotency key (one of, in payload):
        public_catalog_issue (preferred), or
        (public_catalog_csv_path, public_catalog_row_key)

    On match the existing task is updated (catalogue mapping merged
    into overrides; description optionally refreshed; input_dataset_did
    optionally set/updated). On no match, a draft task is created and
    requires ``name``, ``dataset`` (DID or name), and ``prod_config``
    (name) in the payload.

    Returns ``(task, was_created)``.
    """
    key_issue = payload.get('public_catalog_issue')
    key_csv_path = payload.get('public_catalog_csv_path')
    key_row = payload.get('public_catalog_row_key')
    if not key_issue and not (key_csv_path and key_row):
        raise ServiceError(
            'Idempotency key required: public_catalog_issue or '
            '(public_catalog_csv_path, public_catalog_row_key)'
        )

    if key_issue:
        existing = ProdTask.objects.filter(
            overrides__public_catalog_issue=key_issue
        ).first()
    else:
        existing = ProdTask.objects.filter(
            overrides__public_catalog_csv_path=key_csv_path,
            overrides__public_catalog_row_key=key_row,
        ).first()

    new_catalog = {k: payload[k] for k in PUBLIC_CATALOG_KEYS if k in payload}
    new_input_did = payload.get('input_dataset_did')

    if existing:
        ov = dict(existing.overrides or {})
        ov.update(new_catalog)
        if new_input_did:
            ov['input_dataset_did'] = new_input_did
        existing.overrides = ov
        update_fields = ['overrides', 'updated_at']
        if payload.get('description') is not None:
            existing.description = payload['description']
            update_fields.append('description')
        existing.save(update_fields=update_fields)
        return existing, False

    name = payload.get('name')
    dataset_handle = payload.get('dataset')
    config_handle = payload.get('prod_config')
    missing = [k for k, v in [('name', name),
                              ('dataset', dataset_handle),
                              ('prod_config', config_handle)]
               if not v]
    if missing:
        raise ServiceError(
            f'Creating a new task requires: {", ".join(missing)}'
        )
    try:
        output_ds = resolve_dataset(
            dataset_handle,
            queryset=Dataset.objects.order_by('block_num', 'id'),
        )
    except Dataset.DoesNotExist:
        raise ServiceError(f'Output dataset not found: {dataset_handle}')
    config = ProdConfig.objects.filter(name=config_handle).first()
    if not config:
        raise ServiceError(f'ProdConfig not found: {config_handle}')

    ov = dict(new_catalog)
    if new_input_did:
        ov['input_dataset_did'] = new_input_did
    task = ProdTask.objects.create(
        name=name,
        description=payload.get('description', ''),
        status='draft',
        dataset=output_ds,
        prod_config=config,
        overrides=ov or None,
        created_by=created_by,
    )
    return task, True


def prodtask_link_input(*, task, did=None, dids=None):
    """
    Link input Dataset(s) to a ProdTask via overrides JSON. Provide
    one of ``did`` (single) or ``dids`` (list), not both. Linked
    Datasets must already exist; this never creates Datasets.
    """
    if did and dids:
        raise ServiceError('Provide one of did or dids, not both')
    if not did and not dids:
        raise ServiceError('did or dids is required')
    targets = [did] if did else list(dids)
    found = set(Dataset.objects.filter(did__in=targets)
                .values_list('did', flat=True))
    missing = [d for d in targets if d not in found]
    if missing:
        raise ServiceError(f'Dataset(s) not found: {missing}')
    ov = dict(task.overrides or {})
    if did:
        ov['input_dataset_did'] = did
        ov.pop('input_dataset_dids', None)
    else:
        ov['input_dataset_dids'] = list(dids)
        ov.pop('input_dataset_did', None)
    task.overrides = ov
    task.save(update_fields=['overrides', 'updated_at'])
    return task


def _known_prodtask_statuses():
    """Universe of legal ProdTask status values, derived from the
    transition map rather than a CharField choices enum."""
    known = set(PRODTASK_TRANSITIONS.keys())
    for trans in PRODTASK_TRANSITIONS.values():
        known.update(trans)
    return known


class AmbiguousIdentity(ProdTask.DoesNotExist):
    """A composed name that matches more than one task.

    Subclasses ``ProdTask.DoesNotExist`` so an unupgraded caller treats
    ambiguity as not-found (no focus, HTTP 404) rather than acting on an
    arbitrary sibling; surfaces that can present a choice catch this
    first and offer ``matches`` (docs/PCS_COMPOSED_NAME_INTEGRITY.md).
    """

    def __init__(self, name, matches):
        super().__init__(f"{len(matches)} tasks match {name!r}")
        self.name = name
        self.matches = matches


def resolve_prodtask(name, queryset=None):
    """Resolve a ProdTask by its identity, the way every task URL and the
    ``?name=`` API endpoints key on it. First match wins:

      1. the composed tag name (``dataset.composed_name``) — the canonical
         identity, an indexed lookup on the stored column;
      2. the stored ``name`` — a legacy csv_import slash path or a native name
         (also indexed; ``name`` is unique);
      3. the composed base — a name valid before sample-name backfill
         resolves to its sample-suffixed descendants, so pre-repair URLs
         and stored keys keep working;
      4. a bare integer pk — tolerated for a stale ``/tasks/<pk>/`` link inbound
         only. It is never emitted; a detail view 301s it to the composed name.

    Raises ``AmbiguousIdentity`` (a ``ProdTask.DoesNotExist``) when a
    composed name or base matches several tasks, carrying the match list;
    plain ``ProdTask.DoesNotExist`` when nothing matches. Drop-in for
    ``queryset.get(name=...)``.
    """
    qs = ProdTask.objects.all() if queryset is None else queryset
    key = str(name)
    matches = list(qs.filter(dataset__composed_name=key)[:20])
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise AmbiguousIdentity(key, matches)
    t = qs.filter(name=key).first()
    if t is not None:
        return t
    matches = list(qs.filter(dataset__composed_name__startswith=key + '.')[:20])
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise AmbiguousIdentity(key, matches)
    # A name an edition wore before a tag rebind (its metadata['rebind']
    # history records every former name), so a link or key issued before
    # the rebind still lands.
    matches = list(qs.filter(
        dataset__metadata__rebind__contains=[{'name_before': key}])[:20])
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise AmbiguousIdentity(key, matches)
    if key.isdigit():
        t = qs.filter(pk=int(key)).first()
        if t is not None:
            return t
    raise ProdTask.DoesNotExist(f"No ProdTask matches {name!r}")


def resolve_dataset(name, queryset=None):
    """Resolve a Dataset by its identity, the peer of ``resolve_prodtask``.
    First match wins:

      1. the composed tag name (``composed_name``) — the canonical identity,
         an indexed lookup on the stored column;
      2. the Rucio ``did`` (``scope:name.bN``);
      3. the stored ``dataset_name`` — a legacy csv_import hash or native name.

    Raises ``Dataset.DoesNotExist`` if nothing matches, so it is a drop-in for
    ``queryset.get(...)``.
    """
    qs = Dataset.objects.all() if queryset is None else queryset
    key = str(name)
    for lookup in ('composed_name', 'did', 'dataset_name'):
        d = qs.filter(**{lookup: key}).first()
        if d is not None:
            return d
    # A former name from a tag rebind, as resolve_prodtask honours it.
    d = qs.filter(metadata__rebind__contains=[{'name_before': key}]).first()
    if d is not None:
        return d
    raise Dataset.DoesNotExist(f"No Dataset matches {name!r}")


def prodtask_readiness_problems(task, plan=None, trial=False):
    """Reasons a task is NOT ready to lock/submit; empty list = ready.
    ``plan`` is the campaign plan document when the caller holds it
    (the compose page reads it once for its thousand tasks).
    ``trial`` (and any trial task itself) leaves out what only a production
    run needs from the campaign plan — the per-job event count, the event
    target and the priority: a trial runs its own event count, counts toward
    no target, and is how the per-job count is found (PCS.md § Trials).

    Checks what a valid PanDA submission needs, independent of how the task was
    built (composed tags or imported catalog metadata):

    - **Output.** The task must produce a physics output — at least one of
      ``copy_reco`` / ``copy_full``. A task that copies neither (logs only)
      produces nothing worth submitting.
    - **EVGEN input.** The client-API EVGEN submit path needs at least one
      matched JLab Rucio EVGEN input. Without it the submission spec builder
      refuses to emit a manifest.
    - **Physics is really bound.** An imported catalog row carries its real beam
      in its metadata (``overrides['csv_import']['filters']['beam']``, e.g.
      ``18x275``). The import pins every such row to one placeholder anchor
      physics tag, so if the bound tag's beam disagrees with the catalog beam,
      the physics is a placeholder and the submission artifact would carry the
      wrong beam. The physics automatch (``find_or_create_physics_tag`` wired
      into the importer) binds the right tag, so this clears on reload. Background
      rows are exempt: they stay parked on the anchor pending the ``k`` background
      tag type, so their beam mismatch is expected, not an error.
    """
    problems = []
    cfg = task.get_effective_config()
    if not (cfg.get('copy_reco') or cfg.get('copy_full')):
        problems.append('No physics output configured (enable copy of reco or full).')
    # An internal-EVGEN task generates its own input in the job
    # (docs/EPICPROD_INTERNAL_EVGEN.md); it has no input to match.
    internal = str((cfg.get('data') or {}).get('workflow_mode') or '') == 'internal_evgen'
    if not internal and not task.has_input:
        problems.append('No matched Rucio EVGEN input (run the EVGEN matcher first).')

    ds = task.dataset
    if cfg.get('bg_mixing') and ds:
        bg_params = {}
        if ds.background_tag_id:
            bg_params = ds.background_tag.parameters or {}
        evgen_params = ds.evgen_tag.parameters or {}
        bg_tag_prefix = bg_params.get('bg_tag_prefix') or evgen_params.get('bg_tag_prefix')
        bg_files = bg_params.get('bg_files') or evgen_params.get('bg_files')
        if not ds.background_tag_id and not (bg_tag_prefix or bg_files):
            problems.append(
                'Background mixing is enabled but no background tag or legacy '
                'EvGen background parameters are attached.')
        if ds.background_tag_id:
            # The files say what to mix, the prefix keeps the mixed output
            # out of the signal-only sample's paths: a k tag needs both.
            missing = [key for key, value in (('bg_files', bg_files),
                                              ('bg_tag_prefix', bg_tag_prefix))
                       if not value]
            if missing:
                problems.append(
                    f'This dataset mixes background {ds.background_tag.tag_label}, '
                    f'whose tag has no {" or ".join(missing)}: set '
                    f'{"them" if len(missing) > 1 else "it"} on the tag.')
        if bg_files:
            from .commands import bg_files_sources
            if bg_files_sources(task) is None:
                problems.append(
                    f'The background sources JSON {bg_files} is not stored in PCS: '
                    'production ops loads it onto the tag '
                    '(python -m pcs.background_files --apply).')

    csv_filters = (((task.overrides or {}).get('csv_import') or {})
                   .get('filters') or {})
    catalog_beam = csv_filters.get('beam') or ''
    is_background = csv_filters.get('physics') == 'BACKGROUNDS'
    if catalog_beam and not is_background and task.dataset_id and task.dataset.physics_tag_id:
        pt = task.dataset.physics_tag
        p = pt.parameters or {}
        e = str(p.get('beam_energy_electron', '')).strip()
        h = str(p.get('beam_energy_hadron', '')).strip()
        tag_beam = f'{e}x{h}' if e and h else ''
        if tag_beam and tag_beam != catalog_beam:
            problems.append(
                f'Wrong physics tag: this sample is {catalog_beam} but it is '
                f'tagged {pt.tag_label} ({tag_beam}). Assign the matching '
                f'physics tag.')
    # An ion beam's geometry is named with its isotope; a job whose PBEAM
    # cannot carry it would simulate against the wrong geometry.
    if task.dataset_id and task.dataset.physics_tag_id:
        from .commands import payload_beams
        _e, _p, beam_problem = payload_beams(task)
        if beam_problem:
            problems.append(beam_problem)

    # What the production dispatcher needs to place the task
    # (CONTINUOUS_PRODUCTION.md, The intake). Local reads only: readiness
    # renders on the compose page for every listed task.
    from .commands import (pinned_site, prodtask_events_per_job,
                           prodtask_priority_level, prodtask_task_priority)
    data = cfg.get('data') or {}
    trial = trial or bool(task.dataset_id and (task.dataset.metadata or {}).get('trial'))
    if not trial:
        if not internal and task.dataset_id:
            if prodtask_events_per_job(task, cfg=cfg) <= 0:
                problems.append(
                    'No per-job event count: set events_per_job on the config, '
                    'max_events_per_job on the task, or run a trial so the cost '
                    'gives it.')
        if task.dataset_id and task.dataset.expected_events is None and not (
                task.request_id and task.request.nevents):
            # A configuration continued on a new edition keeps the target
            # recorded on an earlier one (CAMPAIGN_DELIVERY.md, Surfaces).
            from swf_epicprod.analytics.completion import dataset_pc_target
            if dataset_pc_target(task.dataset) is None:
                problems.append(
                    "No event target: set the edition's target (the campaign "
                    'plan) or a request with an event count.')
        level, _source = prodtask_priority_level(task, plan=plan)
        if level is None:
            problems.append(
                'No priority: set it on the task, the campaign plan entry, or '
                'the request.')
        try:
            prodtask_task_priority(task, cfg=cfg, plan=plan)
        except ValueError as exc:
            problems.append(str(exc))
    site = pinned_site(task, cfg=cfg, ds=ds)
    # An unplaced task is fitted to a queue when it is placed (the
    # recommendation excludes queues whose limits it exceeds).
    maxtime, maxrss = _queue_limits(site) if site else (0, 0)
    hours = cfg.get('target_hours_per_job')
    walltime_hours = (float(hours) if hours is not None
                      else float(data.get('walltime_hours', 2.0)))
    if maxtime > 0 and walltime_hours * 3600 > maxtime:
        problems.append(
            f'Declared walltime {walltime_hours:g} h exceeds the maxtime of '
            f'{site} ({maxtime / 3600:.1f} h).')
    memory_mb = int(data.get('ram_count', 4096))
    if maxrss > 0 and memory_mb > maxrss:
        problems.append(
            f'Declared memory {memory_mb} MB exceeds the maxrss of {site} '
            f'({maxrss} MB).')
    return problems


_QUEUE_LIMITS_CACHE = {}
_QUEUE_LIMITS_TTL_S = 300


def _queue_limits(site):
    """A queue's declared ``maxtime`` (seconds) and ``maxrss`` (MB) from
    schedconfig, 0 where unset or the queue is unknown; memoized for five
    minutes so readiness over a page of tasks reads each queue once."""
    import time as _time
    now = _time.monotonic()
    hit = _QUEUE_LIMITS_CACHE.get(site)
    if hit and now - hit[0] < _QUEUE_LIMITS_TTL_S:
        return hit[1]
    from monitor_app.panda.queries import get_queue
    qcfg = (get_queue(site) or {}).get('queue') or {}
    limits = []
    for key in ('maxtime', 'maxrss'):
        try:
            limits.append(int(qcfg.get(key) or 0))
        except (TypeError, ValueError):
            limits.append(0)
    _QUEUE_LIMITS_CACHE[site] = (now, tuple(limits))
    return tuple(limits)


def prodtask_set_status(*, task, new_status):
    """Lifecycle transition with rule enforcement."""
    valid = _known_prodtask_statuses()
    if new_status not in valid:
        raise ServiceError(
            f'Invalid status. Choose from: {", ".join(sorted(valid))}'
        )
    allowed = PRODTASK_TRANSITIONS.get(task.status, set())
    if new_status != task.status and new_status not in allowed:
        raise ServiceError(
            f'Cannot transition from {task.status!r} to {new_status!r}. '
            f'Allowed from {task.status!r}: '
            f'{sorted(allowed) or "(terminal)"}'
        )
    # Readiness gate: locking (→ ready) requires a submittable task. One
    # chokepoint for the lock action, the detail-page lock, and REST/MCP
    # set-status. See prodtask_readiness_problems.
    if new_status == 'ready' and task.status != 'ready':
        problems = prodtask_readiness_problems(task)
        if problems:
            raise ServiceError('Cannot lock — task is not ready: ' + ' '.join(problems))

    task.status = new_status
    task.save(update_fields=['status', 'updated_at'])
    return task


def prodtask_apply_request(task, request, *, save=True):
    """Copy seed fields from ``request`` onto ``task`` (request → task).

    Mutates ``task.request`` and the fields listed in
    ``REQUEST_TO_TASK_COPY_FIELDS``. Saves by default. After this call
    both rows are independently mutable; a later request edit does
    *not* automatically resync to the task. Call this again explicitly
    if a resync is desired.
    """
    if request is None:
        raise ServiceError('request is required')
    task.request = request
    for field in REQUEST_TO_TASK_COPY_FIELDS:
        setattr(task, field, getattr(request, field))
    if save:
        task.save(update_fields=['request'] + list(REQUEST_TO_TASK_COPY_FIELDS)
                                + ['updated_at'])
    return task


# ---------------------------------------------------------------------------
# Campaign
# ---------------------------------------------------------------------------

def campaign_set_current(campaign):
    """Atomically promote ``campaign`` to lifecycle='current'.

    Any other Campaign currently at 'current' is demoted to 'past'.
    No-op if ``campaign`` is already current. Service-layer enforcement
    (no DB constraint) — direct admin saves can violate the invariant.
    """
    with transaction.atomic():
        if campaign.lifecycle == 'current':
            return campaign
        Campaign.objects.filter(lifecycle='current').exclude(pk=campaign.pk) \
                        .update(lifecycle='past')
        campaign.lifecycle = 'current'
        campaign.save(update_fields=['lifecycle', 'updated_at'])
    return campaign


def campaign_clone_to_new(source, *, name, created_by,
                          description='', lifecycle='future'):
    """Create a new Campaign whose ``clone_of`` points to ``source``.

    The new campaign is blank — tasks are not cloned by this helper.
    Task cloning is a separate operation (potentially per-task, as
    dataset rebinding for the new campaign's detector_version is
    non-trivial). Use ``campaign_set_current`` separately to promote.
    """
    if Campaign.objects.filter(name=name).exists():
        raise ServiceError(f'Campaign name already in use: {name}')
    if lifecycle not in {'past', 'current', 'future'}:
        raise ServiceError(f'Invalid lifecycle: {lifecycle!r}')
    new_c = Campaign.objects.create(
        name=name,
        lifecycle=lifecycle,
        description=description,
        clone_of=source,
        created_by=created_by,
    )
    return new_c


# ---------------------------------------------------------------------------
# Submission state changes
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Default-datasets CSV import (Sakib's epic-prod docs/_data/datasets.csv)
# ---------------------------------------------------------------------------

# Local path to the cloned epic-prod CSV on swf-testbed.
DEFAULT_DATASETS_CSV_PATH = (
    '/data/wenauseic/github/epic-prod/docs/_data/datasets.csv'
)


_YESNO_RECOGNISED = {'', 'yes', 'y', 'no', 'n', 'true', 'false', '0', '1'}


def _yesno(value):
    """Parse Sakib's Yes/No into a boolean; everything else -> False.

    Logs a WARN when a non-empty value is unrecognised (e.g. 'Maybe'),
    so silent drops surface in the log. NO-SILENT-FAILURES rule.
    """
    s = str(value or '').strip().lower()
    if s and s not in _YESNO_RECOGNISED:
        _log.warning('_yesno: unrecognised value %r treated as False', value)
    return s in ('yes', 'y', 'true', '1')


_GH_EIC_RELEASE_RE = _re.compile(r'https?://github\.com/eic/([^/]+)/releases\b', _re.I)
_GH_OTHER_RELEASE_RE = _re.compile(r'https?://github\.com/([^/]+)/([^/]+)/releases\b', _re.I)
_GL_EIC_RE   = _re.compile(r'https?://gitlab\.com/eic/([^?#]+?)/-/', _re.I)
_GL_OTHER_RE = _re.compile(r'https?://gitlab\.com/([^?#]+?)/-/', _re.I)

# Owner / group prefixes to strip from the extracted evgen identifier.
# They're consistent organisational namespaces, not generator names, so
# leaving them in just makes the filter values noisy and prevents merging
# of variants. Add new prefixes here as new sources appear.
_EVGEN_STRIP_PREFIXES = ('JeffersonLab/', 'mceg/')


def _extract_evgen(value):
    """Derive a short evgen identifier from a Generator/Dataset Version cell.

    - github.com/eic/<repo>/releases/...            -> '<repo>'
    - github.com/<owner>/<repo>/releases/... (non-eic) -> '<owner>/<repo>'
    - gitlab.com/eic/<path>/-/...                   -> '<path>'  (collapses
                                                       tag variants of the
                                                       same project under
                                                       one filter value)
    - gitlab.com/<path>/-/... (non-eic)             -> '<path>'
    - plain strings ('starlight', 'Pythia 8', ...)  -> unchanged

    Stored at ingest in overrides.csv_import.evgen so the catalog can
    filter and group by generator without re-parsing per render. The
    catalog will eventually bind these to canonical EvgenTag entries.
    """
    s = str(value or '').strip()
    if not s:
        return ''
    out = s
    m = _GH_EIC_RELEASE_RE.match(s)
    if m:
        out = m.group(1)
    elif (m := _GH_OTHER_RELEASE_RE.match(s)):
        out = f'{m.group(1)}/{m.group(2)}'
    elif (m := _GL_EIC_RE.match(s)):
        out = m.group(1)
    elif (m := _GL_OTHER_RE.match(s)):
        out = m.group(1)
    for prefix in _EVGEN_STRIP_PREFIXES:
        if out.startswith(prefix):
            return out[len(prefix):]
    return out


def _parse_event_count(value):
    """Parse Sakib's event-count strings ('400k', '1M', '2.75M', plain
    integers) into an absolute event count.

    Returns None for empty input (legitimate); WARN-logs and returns
    None for non-empty unparseable input. NO-SILENT-FAILURES rule —
    the previous strict int() parse dropped every populated row in
    the CSV without surfacing it anywhere.
    """
    raw = value
    s = str(value or '').strip().replace(',', '').replace(' ', '')
    if not s:
        return None
    mult = 1
    if s[-1] in ('k', 'K'):
        mult, s = 1_000, s[:-1]
    elif s[-1] in ('m', 'M'):
        mult, s = 1_000_000, s[:-1]
    elif s[-1] in ('b', 'B', 'g', 'G'):
        mult, s = 1_000_000_000, s[:-1]
    try:
        return int(round(float(s) * mult))
    except (TypeError, ValueError):
        _log.warning('_parse_event_count: unparseable value %r', raw)
        return None


def _possible(value):
    """Truthy unless explicitly negative — 'Maybe' counts as yes.
    Used for pTDR ('possible pre-TDR use') and Other Use, where any
    non-empty, non-No marker indicates the use applies."""
    s = str(value or '').strip().lower()
    return bool(s) and s not in ('no', 'n', 'false', '0')


def _csvimport_slug(dataset_path, gen_version):
    """Short stable slug derived from the (path, generator) idempotency key.
    The slugs on record were made from ``/volatile/eic/EPIC`` paths, so a
    path under either door prefix keys as that form: a catalogue row
    respelled under ``/cache`` updates its record rather than adding one."""
    key = f'{door_forms(dataset_path)[-1]}|{gen_version}'.encode()
    return _hashlib.sha1(key).hexdigest()[:12]


# The collaboration xrootd door in front of the EIC-XRD area, and the door
# prefixes a catalog source path may carry (swf_epicprod.door_paths).
XROOTD_EPIC_DOOR, XROOTD_EPIC_PATH, XROOTD_EPIC_BASE = OSDF_DOOR, OSDF_PATH, OSDF_BASE


def evgen_door_directory_exists(path, timeout_s=15):
    """Whether ``/EVGEN/...`` is a directory on the collaboration door,
    asked anonymously (the door lists the cache area without a
    credential, as the payload streams from it). True or False from the
    door's answer; None when the door could not be asked (timeout, no
    client, another failure), which a caller must not read as absent.
    An operator action's check, bounded, never a page render's."""
    import subprocess
    target = XROOTD_EPIC_PATH + '/' + str(path).strip('/')
    try:
        p = subprocess.run(
            ['xrdfs', XROOTD_EPIC_DOOR, 'stat', target],
            capture_output=True, text=True, timeout=timeout_s,
            env={k: v for k, v in _os.environ.items()
                 if not k.startswith('X509_')})
    except (subprocess.TimeoutExpired, OSError):
        return None
    if p.returncode == 0:
        return 'IsDir' in (p.stdout or '')
    if 'no such file or directory' in (p.stderr or '').lower() or '[3011]' in (p.stderr or ''):
        return False
    return None


def _jlab_did_exists(scope, name):
    """True when the DID is registered in JLab Rucio (public eicread
    check); False on not-found; a Rucio outage raises ServiceError so an
    unreachable catalog never reads as 'unregistered'."""
    try:
        fetch_jlab_rucio_did(scope, name)
        return True
    except ServiceError as e:
        if getattr(e, 'status', None) == 404:
            return False
        raise


def _provenance_task_scan(path):
    """(producing, consuming) ProdTask lists for one normalized path:
    tasks recording it among their outputs entries/refs, and tasks whose
    matched EVGEN inputs name it. One bounded pass over the catalog."""
    producing, consuming = [], []
    for task in ProdTask.objects.select_related('dataset').all():
        overrides = task.overrides or {}
        out_paths = set()
        for entry in (overrides.get('outputs') or []):
            did = str(entry.get('did') or '')
            out_paths.add('/' + did.partition(':')[2].lstrip('/')
                          if ':' in did else '/' + did.lstrip('/'))
        for ref in (overrides.get('output_refs') or []):
            did = str(ref.get('did') or '')
            out_paths.add('/' + did.partition(':')[2].lstrip('/')
                          if ':' in did else '/' + did.lstrip('/'))
        if path in out_paths:
            producing.append(task)
        for inp in (task.inputs or []):
            did = str(inp.get('did') or '')
            in_path = '/' + did.partition(':')[2].lstrip('/') \
                if ':' in did else '/' + did.lstrip('/')
            if path == in_path:
                consuming.append(task)
                break
    return producing, consuming


def data_provenance(did_or_path):
    """Provenance for one Rucio DID or bare path, either side.

    For a produced dataset (``/RECO/...`` or ``/FULL/...``): the catalog
    tasks recording it as output, their matched EVGEN input DIDs where
    recorded, and the convention-derived EVGEN path (the payload writes
    outputs under the input's physics path), each checked live against
    JLab Rucio and carried with its direct xrootd path when unregistered.
    For an EVGEN dataset: the tasks consuming it and their recorded
    outputs. ``resolution`` states how each answer was reached
    ('recorded', 'convention', or both); ``refusal`` carries the reason
    when nothing resolves. Read-only; one JLab Rucio existence check per
    convention answer.
    """
    raw = (did_or_path or '').strip()
    scope, sep, path = raw.partition(':')
    if not sep or '/' in scope:
        scope, path = 'epic', raw
    path = '/' + path.lstrip('/')
    segs = [s for s in path.split('/') if s]
    result = {'did': f'{scope}:{path}', 'role': '',
              'resolution': [], 'producing_tasks': [],
              'consuming_tasks': [], 'evgen_inputs': [],
              'reco_outputs': [], 'refusal': ''}
    if not segs or segs[0] not in ('RECO', 'FULL', 'EVGEN'):
        result['refusal'] = (
            'path is not under /RECO/, /FULL/, or /EVGEN/ — provenance '
            'is defined for produced datasets and EVGEN inputs')
        return result

    def task_ref(task):
        return {'name': task.name,
                'composed_name': task.composed_name,
                'status': task.status}

    producing, consuming = _provenance_task_scan(path)
    if segs[0] in ('RECO', 'FULL'):
        result['role'] = segs[0].lower()
        result['producing_tasks'] = [task_ref(t) for t in producing]
        seen_paths = set()
        for task in producing:
            for inp in (task.inputs or []):
                did = str(inp.get('did') or '')
                if not did:
                    continue
                in_scope, _, in_path = did.partition(':')
                in_path = '/' + in_path.lstrip('/')
                if in_path in seen_paths:
                    continue
                seen_paths.add(in_path)
                result['evgen_inputs'].append({
                    'did': did, 'path': in_path, 'registered': True,
                    'xrootd_path': XROOTD_EPIC_BASE + in_path,
                    'source': 'recorded'})
        if result['evgen_inputs']:
            result['resolution'].append('recorded')
        # Convention: outputs live under the input's physics path
        # (payload run.sh TAG law) — /RECO/<ver>/<config>/<physics...>
        if len(segs) > 3:
            evgen_path = '/EVGEN/' + '/'.join(segs[3:])
            if evgen_path not in seen_paths:
                registered = _jlab_did_exists(scope, evgen_path)
                result['evgen_inputs'].append({
                    'did': f'{scope}:{evgen_path}',
                    'path': evgen_path,
                    'registered': registered,
                    'xrootd_path': XROOTD_EPIC_BASE + evgen_path,
                    'source': 'convention'})
                result['resolution'].append('convention')
    else:
        result['role'] = 'evgen'
        # The DID's own registration status — checked live, exactly as
        # the reco branch checks its convention-derived input. Without
        # this the answer is silent on registration and readers infer
        # "unregistered" from the silence.
        result['registered'] = _jlab_did_exists(scope, path)
        result['xrootd_path'] = XROOTD_EPIC_BASE + path
        result['consuming_tasks'] = [task_ref(t) for t in consuming]
        seen = set()
        for task in consuming:
            overrides = task.overrides or {}
            for entry in (overrides.get('outputs') or []):
                did = str(entry.get('did') or '')
                if did and did not in seen:
                    seen.add(did)
                    out_path = '/' + did.partition(':')[2].lstrip('/') \
                        if ':' in did else '/' + did.lstrip('/')
                    result['reco_outputs'].append(
                        {'did': did, 'path': out_path,
                         'source': 'recorded'})
        if result['reco_outputs']:
            result['resolution'].append('recorded')
        # Convention: any recorded produced dataset whose physics tail
        # equals this EVGEN path was reconstructed from it (the payload
        # writes outputs under the input's physics path), whether or not
        # the producing task recorded the input link.
        tail = '/'.join(segs[1:])
        convention_found = False
        for t in ProdTask.objects.only('overrides'):
            for entry in (t.overrides or {}).get('outputs') or []:
                did = str(entry.get('did') or '')
                if not did:
                    continue
                out_path = '/' + did.partition(':')[2].lstrip('/') \
                    if ':' in did else '/' + did.lstrip('/')
                osegs = [s for s in out_path.split('/') if s]
                if (len(osegs) > 3 and osegs[0] in ('RECO', 'FULL')
                        and '/'.join(osegs[3:]) == tail and did not in seen):
                    seen.add(did)
                    convention_found = True
                    result['reco_outputs'].append(
                        {'did': did, 'path': out_path,
                         'source': 'convention'})
        if convention_found:
            result['resolution'].append('convention')
        # The produced side mirrors the physics path under
        # /RECO/<ver>/<config>/ per campaign; state the pattern.
        result['reco_convention_pattern'] = (
            '/RECO/<detector_version>/<detector_config>/'
            + '/'.join(segs[1:]))
    if not (result['producing_tasks'] or result['consuming_tasks']
            or result['evgen_inputs'] or result['reco_outputs']):
        result['refusal'] = (
            'no catalog task records this path and no convention '
            'answer resolves — the dataset may predate the catalog or '
            'the path may be misspelled')
    return result


def _task_name_from_path(path):
    """Human-readable ProdTask.name from a catalog source path: the path with
    its door prefix (``/cache/eic/EPIC/`` or ``/volatile/eic/EPIC/``)
    stripped (matching the compose title). Paths are unique per catalog row.
    Returns '' for an empty path so the caller can fall back to the slug
    name."""
    p = (path or '').strip()
    if p.startswith('/'):
        p = strip_door_prefix(p)
    return p


def _ensure_csvimport_anchors():
    """Resolve the placeholder Dataset-FK targets used by CSV-imported rows.

    Returns ``(physics_tag, evgen_tag, simu_tag, reco_tag, prod_config,
    campaign)``. Tags and campaign must already exist — ``PROTECT`` FKs
    from Dataset to Tag mean we cannot synthesize those ad hoc; the
    prod_config anchor is the dedicated placeholder row (created on first
    use), never a real configuration. The prod team can replace these
    per-task when they bind a real Dataset/Config to a CSV-imported task.
    """
    def first_locked(model, label):
        # Anchors are the lowest REGULAR tag (number >= 1). Tag number 0 is
        # reserved for semantic sentinels (r0 = not reconstructed) and must
        # never become an implicit anchor.
        t = model.objects.filter(tag_number__gte=1).order_by('tag_number').first()
        if not t:
            raise ServiceError(f'No {label} tag available for CSV import')
        return t

    physics = first_locked(PhysicsTag, 'physics')
    evgen = first_locked(EvgenTag, 'evgen')
    simu = first_locked(SimuTag, 'simu')
    reco = first_locked(RecoTag, 'reco')

    # A dedicated placeholder row, never a real configuration: rendering a
    # genuine config name (e.g. '26.02.0 Standard Production') on rows that
    # merely lack a bound configuration misstates executed software.
    cfg, _ = ProdConfig.objects.get_or_create(
        name=PLACEHOLDER_PRODCONFIG_NAME,
        defaults={'description': (
            'Placeholder for tasks with no bound production configuration '
            '(CSV import, direct PanDA intake). The executed software '
            'identity lives in the PanDA task and Rucio records.')})

    campaign = Campaign.objects.filter(lifecycle='current').order_by('-updated_at').first()
    if not campaign:
        raise ServiceError('No current Campaign for CSV import')

    return physics, evgen, simu, reco, cfg, campaign


# Process -> physics category digit, for numbering NEWLY created tags
# (number = digit*1000 + global suffix). Existing tags are reused by their
# physics parameters and keep their historically-assigned numbers/categories;
# the seeded set predates this map and is internally inconsistent — renumbering
# it is a separate cleanup, deliberately out of scope here. EW_BSM (7) holds
# the electroweak and beyond-the-Standard-Model processes; the ALP tags issued
# before that category existed keep their p5xxx numbers.
_PROCESS_CATEGORY = {
    'SINGLE': 1,
    'DIS': 2, 'DIS_NC': 2, 'DIS_CC': 2, 'DDIS': 2,
    'DVCS': 3, 'DDVCS': 3, 'TCS': 3,
    'SIDIS': 4, 'SIDIS_D0': 4, 'SIDIS_DIJET': 4, 'SIDIS_Lc': 4,
    'DEMP': 5, 'DVMP': 5, 'MESON_SF': 5,
    'DIFFRACTIVE_JPSI': 5, 'DIFFRACTIVE_PHI': 5, 'DIFFRACTIVE_RHO': 5,
    'PHOTOPRODUCTION_JPSI': 5, 'UPSILON': 5,
    'UCHANNEL_PI0': 5, 'UCHANNEL_RHO': 5,
    'ALP': 7, 'LFV': 7,
    'BEAMGAS': 6, 'SYNRAD': 6,
}


#: Every physics axis that defines a tag's identity. Matching compares the full
#: set (a missing axis counts as ''), so a tag is reused only when every physics
#: axis agrees — the old coarse (process, beam) key is what collapsed Q2 range,
#: decay/charge, beam config, and the rest onto the first-created tag.
_PHYSICS_MATCH_FIELDS = (
    'process', 'beam_energy_electron', 'beam_energy_hadron',
    'beam_species', 'nucleon', 'q2_range', 'x_range', 'decay_mode', 'hadron_charge',
    'helicity', 'polarization', 'beam_polarization', 'coherence', 'model',
    'beam_config',
    'state', 'mechanism', 'final_state', 'channel', 'mass',
    'particle', 'gun_energy',
    'coating',
    'bg_source', 'bg_mechanism', 'vacuum', 'machine_runtime',
)


def _physics_key(params):
    """Identity tuple over the full physics axis set (a missing axis == '')."""
    return tuple((params or {}).get(f, '') for f in _PHYSICS_MATCH_FIELDS)


#: The identity axes the campaign plan gives a column of their own (Process,
#: Beam, Q2).
PLAN_COLUMN_AXES = ('process', 'beam_energy_electron', 'beam_energy_hadron',
                    'q2_range')


#: A value that says what an unset axis already means. Some ep tags record
#: the beam species and some leave it unset, so naming it would make two
#: spellings of one thing read apart.
PLAN_UNSTATED_VALUES = {'beam_species': 'ep'}


def physics_other_settings(params, shown=PLAN_COLUMN_AXES):
    """``[(axis, value), ...]`` for every identity axis a physics tag sets
    that is not among ``shown``, in ``_PHYSICS_MATCH_FIELDS`` order. What a
    table with columns for the ``shown`` axes still has to name for two tags
    to read apart; an axis added to the identity is listed without a change
    here. An empty value, 'N/A' and a value of ``PLAN_UNSTATED_VALUES`` are
    not listed."""
    params = params or {}
    return [(axis, str(params[axis])) for axis in _PHYSICS_MATCH_FIELDS
            if axis not in shown and params.get(axis)
            and str(params[axis]).upper() != 'N/A'
            and str(params[axis]) != PLAN_UNSTATED_VALUES.get(axis)]


def find_or_create_physics_tag(derived, *, created_by='csv_import', dry_run=False):
    """Resolve the physics tag whose full parameter set equals ``derived``.

    Matching keys on the complete physics axis set, not the ``(process, beam)``
    subset: two compositions differing in any axis (Q2 range, species, decay,
    beam config, ...) are different tags. A coarse DB filter on ``process``
    narrows candidates; the full set is compared in Python so a tag stored with
    only the axes it carries still matches (a missing axis counts as ''). Among
    matches a locked tag is preferred, then the lowest number. A miss creates a
    new *draft* tag, numbered via ``PhysicsTag.allocate_next`` and the category
    map; locking is a deliberate later step at submission prep, not here.

    Returns ``(tag, action)`` with action ``'reuse'`` | ``'create'``. In
    ``dry_run`` nothing is written and a ``'create'`` returns ``(None, 'create')``.
    """
    process = derived.get('process')
    want = _physics_key(derived)
    matches = sorted(
        (t for t in PhysicsTag.objects.active().filter(parameters__process=process)
         if _physics_key(t.parameters) == want),
        key=lambda t: (0 if t.status == 'locked' else 1, t.tag_number),
    )
    if matches:
        return matches[0], 'reuse'

    digit = _PROCESS_CATEGORY.get(process)
    if digit is None:
        raise ServiceError(f'No physics category mapping for process {process!r}')
    if dry_run:
        return None, 'create'
    category = PhysicsCategory.objects.filter(digit=digit).first()
    if category is None:
        raise ServiceError(f'Physics category {digit} (process {process!r}) is not defined')
    tag = PhysicsTag(
        tag_number=PhysicsTag.allocate_next(category),
        category=category,
        status='draft',
        parameters=derived,
        created_by=created_by,
    )
    tag.save()
    return tag, 'create'


def _no_signal_physics_tag():
    """The locked, signal-free physics tag (``p6001``) that standalone background
    datasets name in the physics slot. Seeded by migration 0010."""
    tag = PhysicsTag.objects.filter(tag_label='p6001').first()
    if not tag:
        raise ServiceError('No-signal physics tag p6001 is missing; run migrations.')
    return tag


#: Background-tag dedup key — the sample-defining params.
_BG_MATCH_FIELDS = ('background_type', 'bg_source', 'bg_mechanism', 'bg_generator',
                    'beam_energy_electron', 'beam_energy_hadron')


def _background_description(p):
    """Comma-joined description synthesised from background-tag parameters:
    generator, type, beam energy, source, mechanism — each included only when
    present. Single-beam samples show just the present energy."""
    e = p.get('beam_energy_electron', 'N/A')
    h = p.get('beam_energy_hadron', 'N/A')
    if e != 'N/A' and h != 'N/A':
        beam = f'{e}x{h} GeV'
    elif e != 'N/A':
        beam = f'{e} GeV'
    elif h != 'N/A':
        beam = f'{h} GeV'
    else:
        beam = ''
    parts = [
        p.get('bg_generator', ''),
        p.get('background_type', ''),
        beam,
        p.get('bg_source', ''),
        p.get('bg_mechanism', ''),
    ]
    return ', '.join(x for x in parts if x)


def find_or_create_background_tag(params, *, created_by='csv_import', dry_run=False):
    """Resolve the background (k) tag for derived background params.

    Mirrors ``find_or_create_physics_tag``: match by the sample-defining
    parameters, prefer a locked tag then the lowest number, or create a new
    *draft* tag. Returns ``(tag, action)`` with action ``'reuse'`` | ``'create'``.
    """
    match = {f'parameters__{k}': params.get(k, '') for k in _BG_MATCH_FIELDS}
    matches = sorted(
        BackgroundTag.objects.active().filter(**match),
        key=lambda t: (0 if t.status == 'locked' else 1, t.tag_number),
    )
    if matches:
        tag = matches[0]
        # Backfill a synthesised description if missing (annotation, not a
        # reproducibility field) — never overwrite an existing one.
        if not tag.description and not dry_run:
            tag.description = _background_description(params)
            tag.save(update_fields=['description', 'updated_at'])
        return tag, 'reuse'
    if dry_run:
        return None, 'create'
    tag = BackgroundTag(
        tag_number=BackgroundTag.allocate_next(),
        status='draft',
        description=_background_description(params),
        parameters=params,
        created_by=created_by,
    )
    tag.save()
    return tag, 'create'


def find_or_create_evgen_tag(params, *, created_by='csv_import', dry_run=False):
    """Resolve the evgen (e) tag for derived ``{generator, generator_version}``
    params. Mirrors ``find_or_create_physics_tag``: match by (generator,
    generator_version), prefer locked then lowest number, or create a new *draft*
    tag. Returns ``(tag, action)`` with action ``'reuse'`` | ``'create'``."""
    match = {
        'parameters__generator': params.get('generator', ''),
        'parameters__generator_version': params.get('generator_version', ''),
    }
    # Radiative corrections split an otherwise-identical generator into distinct
    # tags; match on it only when the derivation set it, so non-radiative
    # generators keep matching by (generator, generator_version) alone.
    if params.get('radiative'):
        match['parameters__radiative'] = params['radiative']
    if params.get('afterburner_preset'):
        match['parameters__afterburner_preset'] = params['afterburner_preset']
    matches = sorted(
        EvgenTag.objects.active().filter(**match),
        key=lambda t: (0 if t.status == 'locked' else 1, t.tag_number),
    )
    if matches:
        return matches[0], 'reuse'
    if dry_run:
        return None, 'create'
    tag = EvgenTag(
        tag_number=EvgenTag.allocate_next(),
        status='draft',
        description=f"{params.get('generator', '')} {params.get('generator_version', '')}".strip(),
        parameters=params,
        created_by=created_by,
    )
    tag.save()
    return tag, 'create'


def import_default_datasets_csv(csv_path=None, *, created_by='csv_import'):
    """Import Sakib's epic-prod datasets.csv into the catalog.

    Each CSV row becomes (idempotently):
      - one Dataset (placeholder tags + ``26.02.0`` campaign labels,
        full row preserved in ``metadata['csv_import']``),
      - one ProdTask (status='draft', linked to the Dataset, the
        anchor ProdConfig, and the current Campaign) — imported rows enter
        the editable production lifecycle directly.

    Idempotency key per row: ``(Dataset Path, Generator/Dataset Version)``.
    Re-running updates the existing rows in place.

    Returns dict::

        {'rows': int, 'created': int, 'updated': int, 'errors': [str, ...]}
    """
    path = csv_path or DEFAULT_DATASETS_CSV_PATH
    physics, evgen, simu, reco, cfg, campaign = _ensure_csvimport_anchors()
    s0 = _ensure_s0_stage_tag(created_by=created_by)
    r0 = _ensure_r0_stage_tag(created_by=created_by)

    with open(path, newline='') as f:
        rows = list(_csv.DictReader(f))

    summary = {'rows': len(rows), 'created': 0, 'updated': 0,
               'requests_created': 0, 'requests_updated': 0,
               'tag_actions': {}, 'errors': []}

    with transaction.atomic():
        for i, row in enumerate(rows, 1):
            ds_path = (row.get('Dataset Path') or '').strip()
            gen_ver = (row.get('Generator/Dataset Version') or '').strip()
            if not ds_path and not gen_ver:
                summary['errors'].append(f'row {i}: empty path and gen_version, skipped')
                continue

            slug = _csvimport_slug(ds_path, gen_ver)
            dataset_name = f'csv_import.{slug}'
            # Human-readable task name = the source path (the row's title), not
            # an opaque hash, so URLs read clearly and the name can't be mistaken
            # for the importer firing. Falls back to the slug name for a path-less
            # (gen_version-only) row. The Rucio DID stays slug-based on
            # dataset_name — its charset rules are a separate concern.
            task_name = _task_name_from_path(ds_path) or dataset_name

            # Derive the real physics from the path and resolve its locked tag,
            # replacing the placeholder anchor. Backgrounds resolve to the
            # signal-free p6001 physics tag plus a derived k background tag; an
            # unrecognizable path keeps the anchor and is surfaced in errors
            # rather than silently mis-tagged.
            filters = _extract_csv_filters(ds_path, 'epic_craterlake')
            derived = derive_physics(task_name, beam=filters.get('beam', ''))
            is_background = bool(derived) and derived.get('process') in K_TAG_PROCESSES
            angular_range = single_particle_angle(task_name)
            row_physics_tag = physics
            row_background_tag = None
            if derived is None:
                summary['errors'].append(
                    f'row {i}: path {task_name!r} is not a recognizable EVGEN '
                    f'entry; left on placeholder tag {physics.tag_label}')
            elif is_background:
                # Standalone background: physics slot is the signal-free p6001
                # sentinel; the background config itself becomes a k tag.
                row_physics_tag = _no_signal_physics_tag()
                bg_params = derive_background(task_name)
                if bg_params:
                    row_background_tag, bg_action = find_or_create_background_tag(
                        bg_params, created_by=created_by)
                    bg_key = f'bg-{bg_action}'
                    summary['tag_actions'][bg_key] = summary['tag_actions'].get(bg_key, 0) + 1
            else:
                row_physics_tag, action = find_or_create_physics_tag(
                    derived, created_by=created_by)
                summary['tag_actions'][action] = summary['tag_actions'].get(action, 0) + 1

            # Resolve the generator (evgen) from path/gen_version. An
            # unresolved (ambiguous/underspecified) row wears the unrecorded
            # sentinel, which says so, and is left for manual association —
            # never guessed, and never a real tag's version.
            ev_params = derive_evgen(task_name, gen_ver)
            if ev_params:
                row_evgen_tag, ev_action = find_or_create_evgen_tag(
                    ev_params, created_by=created_by)
                ev_key = f'evgen-{ev_action}'
                summary['tag_actions'][ev_key] = summary['tag_actions'].get(ev_key, 0) + 1
            else:
                row_evgen_tag = evgen_unrecorded_tag('', created_by=created_by)

            raw_priority = (row.get('Priority') or '').strip()
            try:
                priority = int(raw_priority) if raw_priority else None
            except (TypeError, ValueError):
                _log.warning('csv_import row %d: unparseable Priority %r', i, raw_priority)
                priority = None
            nevents = _parse_event_count(row.get('Number of Events'))

            metadata = {
                'stage': 'evgen',
                'source': {'kind': 'csv_manifest', 'location': ds_path},
                'csv_import': {k: (v or '').strip() for k, v in row.items()},
            }
            if gen_ver:
                metadata['source']['gen_version'] = gen_ver

            # Single-particle samples share a (particle, energy) tag and differ
            # only by polar-angle range — the sample-variant discriminator that
            # composes into the dataset name. Empty for everything else (the
            # tags are a unique identity there). Same value as the per-task
            # angular_range above.
            ds_sample_name = angular_range
            ds = Dataset.objects.filter(dataset_name=dataset_name, block_num=1).first()
            if ds:
                ds.description = (row.get('Description') or '').strip()
                ds.metadata = metadata
                ds.campaign = campaign
                ds.physics_tag = row_physics_tag
                ds.evgen_tag = row_evgen_tag
                ds.background_tag = row_background_tag
                ds.sample_name = ds_sample_name
                # Stage sentinels (operator ruling 2026-08-14): EVGEN-stage
                # rows carry s0.r0; fill only rows still on the anchors.
                if ds.simu_tag_id == simu.pk:
                    ds.simu_tag = s0
                if ds.reco_tag_id == reco.pk:
                    ds.reco_tag = r0
                ds.save()
                ds_created = False
            else:
                ds = Dataset(
                    dataset_name=dataset_name,
                    scope='group.EIC',
                    detector_version='26.02.0',
                    detector_config='epic_craterlake',
                    campaign=campaign,
                    physics_tag=row_physics_tag, evgen_tag=row_evgen_tag,
                    simu_tag=s0, reco_tag=r0,
                    background_tag=row_background_tag,
                    sample_name=ds_sample_name,
                    description=(row.get('Description') or '').strip(),
                    metadata=metadata,
                    created_by=created_by,
                )
                ds.save()
                ds_created = True

            task_defaults = dict(
                description=(row.get('Description') or '').strip(),
                # Imported catalog rows enter the editable production lifecycle
                # directly — turning Sakib's static default_datasets.csv list
                # into the living, actionable current-campaign catalog is the
                # whole point of the import. (The legacy 'csv_import' holding
                # status + per-row Adopt step were retired; see migration 0008.)
                status='draft',
                dataset=ds,
                prod_config=cfg,
                campaign=campaign,
                requestor=(row.get('DSC or PWG') or '').strip().upper(),
                priority=priority,
                pre_tdr_use=_possible(row.get('Pre-TDR Use')),
                early_science_use=_yesno(row.get('Early Science Use')),
                other_use=_possible(row.get('Other Use')),
                new_request=_yesno(row.get('New Request')),
                overrides={
                    'csv_import': {
                        'background': (row.get('Background') or '').strip(),
                        'nevents': nevents,
                        'issue_url': (row.get('Issue') or '').strip(),
                        'gen_version': gen_ver,
                        'evgen': _extract_evgen(gen_ver),
                        'other_use_text': (row.get('Other Use') or '').strip(),
                        'filters': filters,
                        'angular_range': angular_range,
                    },
                },
                created_by=created_by,
            )

            existing = ProdTask.objects.filter(name=task_name).first()
            if existing:
                # A re-import refreshes the catalog data but never moves the
                # task in its lifecycle — whatever state an operator has
                # reached (draft/ready/submitted/…) is left untouched.
                for k, v in task_defaults.items():
                    if k == 'status':
                        continue
                    if k in REQUEST_TO_TASK_COPY_FIELDS:
                        # Request context is owned by the ProdRequest row
                        # (below) and projected through the physics
                        # configuration; the task columns are creation-time
                        # seeds, independently mutable thereafter
                        # (CAMPAIGN_CONTINUUM.md — requests over physics
                        # configurations).
                        continue
                    if k == 'overrides':
                        # Merge so non-csv_import override keys (added by
                        # operators or other code paths) are preserved;
                        # the csv_import bucket itself is fully refreshed.
                        merged = dict(existing.overrides or {})
                        merged.update(v)
                        v = merged
                    setattr(existing, k, v)
                existing.save()
                summary['updated'] += 1
            else:
                ProdTask.objects.create(name=task_name, **task_defaults)
                summary['created'] += 1

            # The request record: one ProdRequest per CSV row, bound to the
            # physics configuration (never a campaign) through the composed
            # name of the edition it was recorded against — a name
            # reference, the same convention as ``replaced_by``. Editions
            # in any campaign reach it by resolving to the same
            # configuration (pc_request_projection). Triage fields and
            # status belong to the production team and are never touched
            # by re-import.
            request_fields = dict(
                requestor=(row.get('DSC or PWG') or '').strip().upper(),
                simu_path=ds_path,
                gen_config=gen_ver,
                nevents=nevents,
                background=(row.get('Background') or '').strip(),
                description=(row.get('Description') or '').strip(),
                priority=priority,
                pre_tdr_use=_possible(row.get('Pre-TDR Use')),
                early_science_use=_yesno(row.get('Early Science Use')),
                other_use=_possible(row.get('Other Use')),
                new_request=_yesno(row.get('New Request')),
                source_url=(row.get('Issue') or '').strip(),
            )
            req = ProdRequest.objects.filter(source_row=slug).first()
            if req is None:
                req = ProdRequest(source_row=slug, status='new',
                                  created_by=created_by)
                summary['requests_created'] += 1
            else:
                summary['requests_updated'] += 1
            for k, v in request_fields.items():
                setattr(req, k, v)
            req_data = dict(req.data or {})
            req_data.update({
                'filters': filters,
                'physics_config_anchor': ds.composed_name,
                'angular_range': angular_range,
                'other_use_text': (row.get('Other Use') or '').strip(),
            })
            req.data = req_data
            req.save()

    return summary


# ---------------------------------------------------------------------------
# Requests over physics configurations (CAMPAIGN_CONTINUUM.md)
# ---------------------------------------------------------------------------

def pc_anchored_requests():
    """{anchor_composed_name: [ProdRequest, ...]} for every request bound
    to a physics configuration. The anchor is the composed name of the
    edition the request was recorded against; any edition resolving to
    the same configuration carries the request."""
    by_anchor = {}
    for req in ProdRequest.objects.order_by('pk'):
        anchor = (req.data or {}).get('physics_config_anchor')
        if anchor:
            by_anchor.setdefault(anchor, []).append(req)
    return by_anchor


_ANCHORED_PRIORITIES = {'at': 0.0, 'value': {}}


def pc_anchored_request_priorities(max_age_s=60):
    """{physics configuration pk: best priority (1 highest) of the
    requests anchored to it}, the priority a plan row shows for a
    configuration through its requests. Built from one read of the
    requests and one of their anchor editions, and reused for
    ``max_age_s`` seconds, since a page reads it for every listed task."""
    import time
    now = time.monotonic()
    if now - _ANCHORED_PRIORITIES['at'] < max_age_s:
        return _ANCHORED_PRIORITIES['value']
    by_anchor = pc_anchored_requests()
    pc_by_anchor = dict(Dataset.objects.filter(composed_name__in=by_anchor,
                                               physics_config__isnull=False)
                        .values_list('composed_name', 'physics_config_id'))
    value = {}
    for anchor, reqs in by_anchor.items():
        pc_id = pc_by_anchor.get(anchor)
        if pc_id is None:
            continue
        for r in reqs:
            if r.priority in (1, 2, 3) and (value.get(pc_id) is None
                                             or r.priority < value[pc_id]):
                value[pc_id] = r.priority
    _ANCHORED_PRIORITIES.update(at=now, value=value)
    return value


def pc_request_projection(datasets):
    """Project PC-anchored requests onto dataset editions.

    Returns {composed_name: [ProdRequest, ...]} for every given edition
    that resolves to the same physics configuration as a request's
    anchor — the read path behind "tasks point to requests via their
    configuration". Anchor and edition are compared by
    ``physics_config_key``; an anchor naming no surviving dataset is
    reported, never silently dropped.
    """
    from .physics_config import physics_config_key
    by_anchor = pc_anchored_requests()
    if not by_anchor or not datasets:
        return {}
    select = ('physics_tag', 'evgen_tag', 'background_tag')
    heads = (Dataset.objects.filter(composed_name__in=by_anchor)
             .select_related(*select)
             .order_by('composed_name', 'block_num', 'pk')
             .distinct('composed_name'))
    requests_by_key = {}
    resolved = set()
    for head in heads:
        key = physics_config_key(head)['key']
        resolved.add(head.composed_name)
        requests_by_key.setdefault(key, []).extend(by_anchor[head.composed_name])
    orphaned = set(by_anchor) - resolved
    if orphaned:
        _log.warning(
            'pc_request_projection: %d request anchor(s) name no dataset: %s',
            len(orphaned), sorted(orphaned)[:5])
    projection = {}
    seen = set()
    for dataset in datasets:
        name = dataset.composed_name
        if name in seen:
            continue
        seen.add(name)
        matched = requests_by_key.get(physics_config_key(dataset)['key'])
        if matched:
            projection[name] = matched
    return projection


def request_pwgs(req):
    """The physics working groups a production request names: the
    composer's list (``data['pwgs']``), else its single ``data['pwg']``,
    else the working group the requestor names, a campaign-sheet code
    (``INCLUSIVE``) read as its group (``working_groups.requestor_pwg``)."""
    from .working_groups import requestor_pwg

    data = req.data or {}
    pwgs = data.get('pwgs')
    if isinstance(pwgs, list) and pwgs:
        return [g for g in pwgs if isinstance(g, str) and g]
    if data.get('pwg'):
        return [data['pwg']]
    pwg = requestor_pwg(req.requestor)
    return [pwg] if pwg else []


def request_review_warning(req):
    """The warning a production request carries for want of a convener's
    approval, or '' when it carries none: a working group's request made on
    the request form (``data['composer']``) whose latest convener review
    (``data['convener_reviews']``, newest last) is not an approval, so
    awaiting review or returned. The one check for every surface that shows
    the warning. It warns and prevents nothing: no submission, release or
    other action is gated on it (Torre Wenaus, 2026-12-01: "do not gate
    anything on it at thjis point. it is informational."; 2026-12-03: "do not
    use it to gate submit.")."""
    data = req.data or {}
    if not data.get('composer') or not request_pwgs(req):
        return ''
    reviews = [r for r in (data.get('convener_reviews') or []) if isinstance(r, dict)]
    if not reviews:
        return 'No convener approval: awaiting review'
    latest = reviews[-1]
    if latest.get('verdict') == 'approved':
        return ''
    return f"No convener approval: returned by {review_signer(latest) or 'a convener'}"


def request_requested_or_tested_warning(req):
    """The warning a working group's request made on the request form
    carries when its submitter did not confirm that the simulation was
    requested in the past or passed the test production, or ''. A request
    made before the form asked it carries no answer and no warning. The one
    check for every surface that shows it; it prevents nothing, submission
    included (the rule of request_review_warning)."""
    data = req.data or {}
    if not data.get('composer') or not request_pwgs(req):
        return ''
    if data.get('requested_or_tested') is False:
        return 'Not confirmed as requested in the past or passed the test production'
    return ''


def review_signer(review):
    """Who recorded a convener review, as every surface shows it: the
    reviewer's name with their login, ``Jane Doe (jdoe)``, or the login
    alone for a review recorded before names were kept."""
    login = review.get('by') or ''
    name = (review.get('name') or '').strip()
    return f'{name} ({login})' if name and login else (name or login)


def _beam_pair(text):
    """(electron, hadron) energies in GeV from '18x275', or None."""
    m = _re.match(r'^\s*([\d.]+)\s*[xX]\s*([\d.]+)\s*$', text or '')
    if not m:
        return None
    try:
        return float(m.group(1)), float(m.group(2))
    except ValueError:
        return None


def _background_beam_mismatch(tag, beam):
    """Why a background tag cannot overlay a signal at ``beam``, or ''.
    A background is made for its beam energies; a side it leaves blank or
    'N/A' (a single-beam sample, an overlay whose beams were not recorded)
    constrains nothing, nor does a request whose beams are not given."""
    pair = _beam_pair(beam)
    if pair is None:
        return ''
    params = tag.parameters or {}
    for side, value in (('electron', params.get('beam_energy_electron')),
                        ('hadron', params.get('beam_energy_hadron'))):
        text = str(value or '').strip()
        if not text or text.upper() == 'N/A':
            continue
        try:
            energy = float(text)
        except ValueError:
            continue
        wanted = pair[0] if side == 'electron' else pair[1]
        if abs(energy - wanted) > 1e-6:
            e = str(params.get('beam_energy_electron') or 'N/A')
            h = str(params.get('beam_energy_hadron') or 'N/A')
            return (f'Background {tag.tag_label} is made for {e}x{h} GeV beams; '
                    f'this request is for {beam}. Choose a background made for '
                    f'its beams, or describe the one needed as other.')
    return ''


#: What a request naming a physics working group must give, the physics
#: coordinators' requirement (2026-11-23): everything the simulation needs,
#: at submission. A DSC-only request may leave them out.
PWG_REQUIRED = (
    ('generator_version', 'the generator version'),
    ('simu_path', 'the input files'),
    ('repository', 'the configuration repository'),
    ('repository_ref', 'the tag or commit of the configuration repository'),
)


#: The request form's fields, as the submit and revise calls take them.
REQUEST_FORM_FIELDS = (
    'pwg', 'dsc', 'description', 'process', 'beam', 'species', 'q2',
    'generator', 'generator_version', 'sample', 'pc_anchor', 'simu_path',
    'contact_name', 'contact_email', 'repository', 'repository_ref',
    'intended_use', 'background_mode', 'background_tag', 'background_other',
    'requested_or_tested')

#: What the request form writes into a request's data. A revision
#: replaces these and keeps every other key (reviews, issue, histories).
REQUEST_FORM_DATA_KEYS = (
    'composer', 'filters', 'background_request', 'pwg', 'pwgs', 'dsc',
    'physics_config_anchor', 'contact_name', 'contact_email', 'repository',
    'repository_ref', 'generator_version', 'intended_use',
    'requested_or_tested')

#: The request's columns the request form writes.
REQUEST_FORM_COLUMNS = ('requestor', 'description', 'nevents', 'gen_config',
                        'simu_path', 'background')


def request_generator_version(req):
    """The generator version a request gives: its own field, or, on a
    request made before the form had that field, what its generator text
    carries after the generator's name ("MG5_aMC v3.7.0"), which the form
    has always written as generator and version together."""
    data = req.data or {}
    version = (data.get('generator_version') or '').strip()
    if version:
        return version
    text = (req.gen_config or '').strip()
    name = str((data.get('filters') or {}).get('generator') or '').strip()
    if name and text.startswith(name):
        return text[len(name):].strip()
    return ''


def may_revise_request(req, username, *, coordinator=None):
    """Whether ``username`` may revise ``req``: a request made on the
    request form, revised by its submitter, a physics analysis coordinator
    or operations, the people who set its priority and issue
    (PCS_DATASET_REQUEST_WORKFLOW.md, Revising a request). ``coordinator``
    is the caller's answer to ``may_set_priority`` when it already has it."""
    if not username or not (req.data or {}).get('composer'):
        return False
    if req.created_by == username:
        return True
    if coordinator is None:
        from monitor_app.authority import may_set_priority
        coordinator = may_set_priority(username)
    return bool(coordinator)


def prodrequest_compose(*, created_by, nevents=None, priority=None,
                        pwgs=None, **fields):
    """Create a production request from the request composer.

    The mapping is deterministic: the composer's physics axes land in
    ``data['filters']`` (the semantic identity block requests resolve
    by), and adopting an existing configuration sets
    ``data['physics_config_anchor']`` — the same binding the CSV import
    writes, so a composed request projects onto editions exactly like
    an imported one. Production-team triage fields are left for the
    production team.
    """
    form = _request_form(nevents=nevents, pwgs=pwgs, require_complete=True,
                         **fields)
    if priority in (None, 0, '0', ''):
        priority = None
    elif isinstance(priority, bool) or not isinstance(priority, int) \
            or priority not in REQUEST_PRIORITY_LEVELS:
        raise ServiceError(
            f'priority must be one of {REQUEST_PRIORITY_LEVELS} or null')
    request_row = ProdRequest.objects.create(
        **{column: form[column] for column in REQUEST_FORM_COLUMNS},
        priority=priority,
        new_request=True,
        status='new',
        source_row=f'composer:{_uuid.uuid4().hex[:12]}',
        data=form['data'],
        created_by=created_by or 'request_composer',
    )
    from monitor_app.epicprod_logging import log_epicprod_action
    log_epicprod_action(
        'web', 'prodrequest_compose',
        subject_type='prod_request', subject_key=str(request_row.pk),
        username=created_by, sublevel='normal', live_default=True,
        requestor=form['requestor'], pc_anchor=form['pc_anchor'],
        background_mode=form['background_mode'], background=form['background'])
    return _request_form_result(request_row, form)


def prodrequest_revise(pk, *, revised_by, nevents=None, pwgs=None, **fields):
    """Revise a request made on the request form: its form fields are
    replaced by the revision's, through the same checks as a new request
    except the working-group completeness, which the request list shows
    rather than refuses (Torre Wenaus, 2026-12-03: "obv when we are
    declaring request to hasve incomplete info they have to be
    reviosable"). Every other key of the request's data stays, its
    priority with it. Each revision is kept in ``data['revisions']``: when,
    by whom, and the earlier value of every field it changed. The caller
    checks ``may_revise_request``."""
    try:
        row = ProdRequest.objects.get(pk=pk)
    except ProdRequest.DoesNotExist:
        raise ServiceError(f'No request {pk}.', status=404)
    old_data = row.data or {}
    if not old_data.get('composer'):
        raise ServiceError(
            f'req#{pk} was not made on the request form; only form requests '
            'are revised here.')
    form = _request_form(nevents=nevents, pwgs=pwgs, require_complete=False,
                         **fields)
    before = {}
    for column in REQUEST_FORM_COLUMNS:
        if getattr(row, column) != form[column]:
            before[column] = getattr(row, column)
    for key in REQUEST_FORM_DATA_KEYS:
        if old_data.get(key) != form['data'].get(key):
            before[key] = old_data.get(key)
    if not before:
        return dict(_request_form_result(row, form), changed=[])
    data = {k: v for k, v in old_data.items() if k not in REQUEST_FORM_DATA_KEYS}
    data.update(form['data'])
    data['revisions'] = list(old_data.get('revisions') or []) + [{
        'at': _timezone.now().isoformat(),
        'by': revised_by,
        'before': before,
    }]
    for column in REQUEST_FORM_COLUMNS:
        setattr(row, column, form[column])
    row.data = data
    row.save(update_fields=list(REQUEST_FORM_COLUMNS) + ['data', 'updated_at'])
    from monitor_app.epicprod_logging import log_epicprod_action
    log_epicprod_action(
        'web', 'prodrequest_revise',
        subject_type='prod_request', subject_key=str(row.pk),
        username=revised_by, sublevel='normal', live_default=True,
        changed=sorted(before))
    return dict(_request_form_result(row, form), changed=sorted(before))


def prodrequest_delete(pk, *, deleted_by):
    """Delete a request made on the request form, confirmed on the form
    opened on it (Torre Wenaus, 2026-12-03: "add confirmed delete"). A
    request that production tasks name is not deleted: they would lose
    their originating request. The action-stream event carries the whole
    record, columns and data, so what was deleted stays on record. The
    caller checks ``may_revise_request``."""
    try:
        row = ProdRequest.objects.get(pk=pk)
    except ProdRequest.DoesNotExist:
        raise ServiceError(f'No request {pk}.', status=404)
    if not (row.data or {}).get('composer'):
        raise ServiceError(
            f'req#{pk} was not made on the request form; only form requests '
            'are deleted here.')
    tasks = list(row.prod_tasks.values_list('name', flat=True)[:5])
    if tasks:
        raise ServiceError(
            f'req#{pk} is the originating request of production tasks '
            f'({", ".join(tasks)}), so it is not deleted.', status=409)
    record = {column: getattr(row, column) for column in REQUEST_FORM_COLUMNS}
    record.update(priority=row.priority, status=row.status,
                  created_by=row.created_by,
                  created_at=row.created_at.isoformat(), data=row.data or {})
    row.delete()
    from monitor_app.epicprod_logging import log_epicprod_action
    log_epicprod_action(
        'web', 'prodrequest_delete',
        subject_type='prod_request', subject_key=str(pk),
        username=deleted_by, sublevel='normal', live_default=True,
        record=record)
    return {'id': pk, 'deleted': True}


def _request_form_result(row, form):
    return {
        'id': row.pk,
        'requestor': form['requestor'],
        'pwgs': form['pwgs'],
        'pc_anchor': form['pc_anchor'],
        'nevents': form['nevents'],
        'status': row.status,
        'background': form['background'],
        'background_request': form['background_request'],
        'background_display': form['background_display'],
    }


def _request_form(*, require_complete, pwg='', dsc='', description='',
                  nevents=None, process='', beam='', species='',
                  q2='', generator='', generator_version='',
                  sample='', pc_anchor='', simu_path='',
                  contact_name='', contact_email='',
                  repository='', repository_ref='', intended_use='',
                  requested_or_tested='',
                  background_mode='', background_tag='', background_other='',
                  pwgs=None):
    """The request form's fields checked and mapped to a request's columns
    and data, for a new request and a revision alike. A new request
    naming a working group must be complete (``require_complete``)."""
    pwg_list = []
    for g in list(pwgs or []) + [pwg or '']:
        g = (g or '').strip() if isinstance(g, str) else ''
        if g and g not in pwg_list:
            pwg_list.append(g)
    dsc = (dsc or '').strip()
    pwg_text = '; '.join(pwg_list)
    if len(pwg_text) > 100:
        pwg_text = f'{pwg_list[0]} and {len(pwg_list) - 1} more'
    requestor = pwg_text or dsc
    generator_version = (generator_version or '').strip()
    simu_path = (simu_path or '').strip()
    repository = (repository or '').strip()
    repository_ref = (repository_ref or '').strip()
    if pwg_list and require_complete:
        given = {'generator_version': generator_version, 'simu_path': simu_path,
                 'repository': repository, 'repository_ref': repository_ref}
        missing = [label for key, label in PWG_REQUIRED if not given[key]]
        if missing:
            raise ServiceError(
                'A request from a physics working group must give '
                + ', '.join(missing) + '.')
    contact_name = (contact_name or '').strip()
    contact_email = (contact_email or '').strip()
    if not contact_name or not contact_email:
        raise ServiceError('Contact name and email are required.')
    if '@' not in contact_email:
        raise ServiceError('Contact email does not look like an email address.')
    description = (description or '').strip()
    process = (process or '').strip()
    if not description and not process:
        raise ServiceError(
            'Describe the physics: pick a process or write a description.')
    if nevents not in (None, ''):
        try:
            nevents = int(nevents)
        except (TypeError, ValueError):
            raise ServiceError('Event count must be a number.')
        if nevents < 0:
            raise ServiceError('Event count must be positive.')
    else:
        nevents = None
    pc_anchor = (pc_anchor or '').strip()
    anchor_dataset = None
    if pc_anchor:
        anchor_dataset = (Dataset.objects.filter(composed_name=pc_anchor)
                          .select_related('background_tag')
                          .order_by('block_num', 'pk').first())
    if pc_anchor and anchor_dataset is None:
        raise ServiceError(
            f'Adopted configuration {pc_anchor!r} names no known dataset.')

    background_mode = (background_mode or '').strip().lower()
    if background_mode not in {'none', 'registered', 'other'}:
        raise ServiceError('Choose whether this request needs background.')
    background_request = {'mode': background_mode}
    background_value = ''
    background_display = 'No background'
    if background_mode == 'registered':
        background_tag = (background_tag or '').strip()
        try:
            registered_background = BackgroundTag.objects.get(
                tag_label=background_tag)
        except BackgroundTag.DoesNotExist:
            raise ServiceError(
                f'Registered background {background_tag!r} does not exist.')
        mismatch = _background_beam_mismatch(registered_background, beam)
        if mismatch:
            raise ServiceError(mismatch)
        background_value = registered_background.tag_label
        background_display = registered_background.tag_label
        background_request['tag'] = registered_background.tag_label
    elif background_mode == 'other':
        background_other = (background_other or '').strip()
        if not background_other:
            raise ServiceError('Describe the background that is not registered.')
        if len(background_other) > 200:
            raise ServiceError('Other background description must be 200 characters or fewer.')
        background_value = background_other
        background_display = background_other
        background_request['other'] = background_other
    if anchor_dataset is not None:
        anchor_background = (anchor_dataset.background_tag.tag_label
                             if anchor_dataset.background_tag_id else '')
        selected_background = (background_value
                               if background_mode == 'registered' else '')
        if background_mode == 'other' or selected_background != anchor_background:
            raise ServiceError(
                'The background choice differs from the adopted configuration. '
                'Clear the adopted configuration and submit this as a new request.')

    filters = {
        'process': process,
        'beam': (beam or '').strip(),
        'species': (species or '').strip(),
        'q2': (q2 or '').strip(),
        'generator': (generator or '').strip(),
        'sample': (sample or '').strip(),
    }
    data = {
        'composer': True,
        'filters': filters,
        'background_request': background_request,
    }
    if pwg_list:
        data['pwg'] = pwg_list[0]
        data['pwgs'] = pwg_list
    if dsc:
        data['dsc'] = dsc
    if pc_anchor:
        data['physics_config_anchor'] = pc_anchor
    data['contact_name'] = contact_name
    data['contact_email'] = contact_email
    if repository:
        data['repository'] = repository
    if repository_ref:
        data['repository_ref'] = repository_ref
    if generator_version:
        data['generator_version'] = generator_version
    if intended_use:
        data['intended_use'] = (intended_use or '').strip()
    if pwg_list:
        # The submitter's confirmation that the simulation was requested in
        # the past or passed the test production, asked of a working group's
        # request (Charlotte Van Hulse, 2026-12-07). Recorded either way;
        # request_requested_or_tested_warning reads it.
        data['requested_or_tested'] = (
            requested_or_tested is True
            or str(requested_or_tested or '').strip().lower()
            in ('1', 'true', 'on', 'yes'))
    gen_config = ' '.join(
        part for part in ((generator or '').strip(),
                          (generator_version or '').strip()) if part)
    return {
        'requestor': requestor,
        'description': description,
        'nevents': nevents,
        'gen_config': gen_config,
        'simu_path': simu_path,
        'background': background_value,
        'data': data,
        'pwgs': pwg_list,
        'pc_anchor': pc_anchor or '',
        'background_mode': background_mode,
        'background_request': background_request,
        'background_display': background_display,
    }


# ---------------------------------------------------------------------------
# Past-campaign output ingest (epic-prod FULL/RECO/<version>/index.md)
# ---------------------------------------------------------------------------

EPIC_PROD_PATH = '/data/wenauseic/github/epic-prod'
PAST_CAMPAIGN_STAGES = ('FULL', 'RECO')
PAST_CAMPAIGN_YEAR_PREFIXES = ('25.', '26.')   # 2025 + 2026 campaigns

_PAST_DID_RE   = _re.compile(r'^===\s*(epic:/\S+)\s*===\s*$')
_PAST_RSE_RE   = _re.compile(r'RSE:\s*(\S+)\s+Files:\s*(\d+)/(\d+)\s*\(([^)]+)\)')
_PAST_SIZE_RE  = _re.compile(r'Total Size:\s*([\d.]+)\s*([KMGTP]?B)\s*\((\d+)\s*files?\)', _re.I)
_PAST_SUMMARY_RE = _re.compile(r'^===\s*CAMPAIGN SUMMARY\s*===\s*$')

_SIZE_UNIT_BYTES = {'B': 1, 'KB': 1_000, 'MB': 1_000_000,
                    'GB': 1_000_000_000, 'TB': 1_000_000_000_000,
                    'PB': 1_000_000_000_000_000}


def _parse_size_to_bytes(value, unit):
    try:
        n = float(value)
    except (TypeError, ValueError):
        _log.warning('past_ingest: unparseable size value %r', value)
        return 0
    mult = _SIZE_UNIT_BYTES.get(unit.upper())
    if mult is None:
        _log.warning('past_ingest: unrecognised size unit %r', unit)
        return 0
    return int(round(n * mult))


def _parse_past_index(text):
    """Parse an epic-prod docs/<STAGE>/<version>/index.md file.

    Yields dicts: {did, rses: [{name, files, total, status}], file_count,
    data_size_bytes, complete}. The campaign summary block at the end is
    skipped.
    """
    block = None

    def _emit():
        nonlocal block
        if block:
            yield_block, block = block, None
            # A zero-file output is never complete: the True seed only
            # stands when replica rows exist and files were counted.
            if not yield_block['rses'] or not yield_block['file_count']:
                yield_block['complete'] = False
            return yield_block
        return None

    for raw in text.splitlines():
        line = raw.strip()
        if not line or line == '```':
            continue
        if _PAST_SUMMARY_RE.match(line):
            done = _emit()
            if done is not None:
                yield done
            break
        m = _PAST_DID_RE.match(line)
        if m:
            done = _emit()
            if done is not None:
                yield done
            block = {'did': m.group(1), 'rses': [], 'file_count': 0,
                     'data_size_bytes': 0, 'complete': True}
            continue
        if block is None:
            continue
        m = _PAST_RSE_RE.search(line)
        if m:
            files, total, status = int(m.group(2)), int(m.group(3)), m.group(4).strip()
            block['rses'].append({'name': m.group(1), 'files': files,
                                  'total': total, 'status': status})
            if status != 'complete':
                block['complete'] = False
            continue
        m = _PAST_SIZE_RE.search(line)
        if m:
            block['data_size_bytes'] = _parse_size_to_bytes(m.group(1), m.group(2))
            block['file_count'] = int(m.group(3))
            continue
    done = _emit()
    if done is not None:
        yield done


_PAST_BEAM_RE = _re.compile(r'(\d+x\d+)')
# A bound may carry an exponent (q2_5to1e8, the rapgap3.310-2.0 samples).
_PAST_Q2_RE   = _re.compile(r'(minQ2=\d+|q2_\d+(?:e\d+)?(?:(?:to|_)\d+(?:e\d+)?)?)')
_PAST_PHYS_TOP = ('DIS', 'SIDIS', 'DDIS', 'EXCLUSIVE', 'SINGLE', 'BACKGROUNDS')


_PAST_ENERGY_BARE_RE = _re.compile(
    r'\b(\d+(?:\.\d+)?(?:eV|keV|MeV|GeV|TeV))\b', _re.I)


def _extract_path_filters(segments):
    """Extract {beam, physics, q2, species, energy} from a list of path
    segments. Shared by the past-output DID and the current-tab CSV
    input-dataset path so both filter bars speak the same vocabulary.
    """
    seg_str = '/'.join(segments)
    beam_m = _PAST_BEAM_RE.search(seg_str)
    q2_m   = _PAST_Q2_RE.search(seg_str)
    physics = next((p for p in _PAST_PHYS_TOP if p in segments), '')
    species, energy = '', ''
    if physics == 'SINGLE':
        i = segments.index('SINGLE')
        if len(segments) > i + 1:
            species = segments[i + 1]
        if len(segments) > i + 2:
            energy = segments[i + 2]
    if not energy:
        em = _PAST_ENERGY_BARE_RE.search(seg_str)
        if em:
            energy = em.group(1)
    # Fold DIS subtype (NC / CC) directly into physics so the Physics
    # filter shows NC and CC as siblings of DIS, not a separate row.
    dis_type = next((t for t in ('NC', 'CC') if t in segments), '')
    if physics == 'DIS' and dis_type:
        physics = dis_type
    return {
        'beam':    beam_m.group(1) if beam_m else '',
        'physics': physics,
        'q2':      q2_m.group(1) if q2_m else '',
        'species': species,
        'energy':  energy,
    }


def _extract_past_filters(did):
    """Past-output filter fields: detector (from path segment 3) plus
    the shared {beam, physics, q2, species, energy}. Empty string for
    any dimension the path doesn't carry."""
    parts = did.split(':', 1)
    rest_str = (parts[1] if len(parts) == 2 else did).lstrip('/')
    segs = rest_str.split('/')
    detector = segs[2] if len(segs) > 2 else ''
    out = _extract_path_filters(segs[3:])
    out['detector'] = detector
    return out


def _extract_csv_filters(path, detector_config):
    """Current-tab filter fields from a CSV input dataset path.

    Path shape: /cache/eic/EPIC/EVGEN/<physics>/<gen>/.../<beam>/...
    (or the former /volatile/eic/EPIC/ form). Geometry comes from the
    dataset's detector_config field (not the path); everything else from
    the path tail after the EVGEN prefix.
    """
    # Drop the fixed prefix <door>/EVGEN when present, but be tolerant if
    # a different shape appears later.
    tail = evgen_tail(path)
    tail = (path or '').lstrip('/').split('/') if tail is None else tail.split('/')
    out = _extract_path_filters(tail)
    out['detector'] = detector_config or ''
    return out


def _decompose_past_did(did):
    """Break an epic-prod DID into the path-level fields we filter on.

    Expected form: epic:/STAGE/version/detector_config/<bg-chain>/<phys-chain>/beam/paramset
    Everything after detector_config is best-effort; what we don't recognise
    stays in metadata['past_output']['path_remainder'] for the row to render
    verbatim. NO-SILENT-FAILURES: a DID that doesn't even split into the
    leading STAGE/version/detector parts is logged.
    """
    parts = did.split(':', 1)
    rest = parts[1] if len(parts) == 2 else did
    rest = rest.lstrip('/')
    segs = rest.split('/')
    if len(segs) < 3:
        _log.warning('past_ingest: DID %r has too few segments', did)
        return {}
    out = {'stage': segs[0], 'version': segs[1], 'detector_config': segs[2]}
    if len(segs) > 3:
        out['path_remainder'] = '/'.join(segs[3:])
    return out


def _version_tuple(v):
    """'26.06.0' -> (26, 6, 0) for release comparison; non-numeric parts sort low."""
    return tuple(int(p) if p.isdigit() else -1 for p in str(v or '').split('.'))


def _ensure_r0_stage_tag(created_by='past_import'):
    """The r0 reconstruction tag: not reconstructed — FULL simulation output.

    Operator ruling 2026-08-14: archive stage enters the composed identity
    through the r axis. RECO rows carry the reconstruction anchor; FULL rows
    carry r0, separating a production's FULL and RECO datasets by name.
    """
    from .models import RecoTag
    tag, _ = RecoTag.objects.get_or_create(
        tag_number=0,
        defaults={'status': 'locked',
                  'description': 'Not reconstructed; FULL simulation output.',
                  'parameters': {'stage': 'FULL'},
                  'created_by': created_by})
    return tag


def _ensure_s0_stage_tag(created_by='csv_import'):
    """The s0 simulation tag: not simulated — generator-stage material.

    Operator ruling 2026-08-14 (extending the r0 ruling): EVGEN-stage
    catalog rows carry s0.r0, separating request material from produced
    data in the composed identity.
    """
    from .models import SimuTag
    tag, _ = SimuTag.objects.get_or_create(
        tag_number=0,
        defaults={'status': 'locked',
                  'description': 'Not simulated; generator-stage material.',
                  'parameters': {'stage': 'EVGEN'},
                  'created_by': created_by})
    return tag


UNRECORDED = 'unrecorded'


def campaign_stage_tags(detector_version, *, created_by='intake'):
    """The simulation and reconstruction tags of a release: the pair whose
    parameters name the npsim and eicrecon version the release carries,
    minted in the release ladder's form when absent.

    A production edition never wears a placeholder pair. The campaign is
    known at every intake, from the detector version in the name, and the
    pair follows from it; s0 and r0 keep their one meaning, EVGEN-stage
    request material.
    """
    version = str(detector_version or '').strip()
    if not version:
        raise ServiceError('campaign_stage_tags: no detector version')
    simu = (SimuTag.objects.active().filter(parameters__sim_version=version,
                                   parameters__detector_sim='npsim')
            .order_by('tag_number').first())
    if simu is None:
        simu = SimuTag(tag_number=SimuTag.allocate_next(), status='draft',
                       description=f'npsim {version}, standard filters',
                       parameters={'sim_version': version,
                                   'detector_sim': 'npsim'},
                       created_by=created_by)
        simu.save()
    reco = (RecoTag.objects.active().filter(parameters__reco_version=version,
                                   parameters__reco_config='standard')
            .order_by('tag_number').first())
    if reco is None:
        reco = RecoTag(tag_number=RecoTag.allocate_next(), status='draft',
                       description=f'eicrecon {version}, standard',
                       parameters={'reco_config': 'standard',
                                   'reco_version': version},
                       created_by=created_by)
        reco.save()
    return simu, reco


def evgen_unrecorded_tag(generator='', *, created_by='intake'):
    """The evgen tag of an edition whose generator version nothing
    recorded: it says so, in its parameters and on every page, rather than
    wearing a real tag's version. One per generator, and one more for a
    generator that was not recorded either.
    """
    generator = (generator or '').strip()
    params = {'generator': generator or UNRECORDED,
              'generator_version': UNRECORDED}
    tag = (EvgenTag.objects.active()
           .filter(parameters__generator=params['generator'],
                   parameters__generator_version=UNRECORDED)
           .order_by('tag_number').first())
    if tag is None:
        tag = EvgenTag(
            tag_number=EvgenTag.allocate_next(), status='draft',
            description=(f'{generator}, version not recorded at production'
                         if generator else
                         'generator not recorded at production'),
            parameters=params, created_by=created_by)
        tag.save()
    return tag


def evgen_tag_for_source(path, gen_version='', *, created_by='intake'):
    """The evgen tag a source path supports: the derived generator and
    version where the path or release names them, the unrecorded sentinel
    where it does not."""
    params = derive_evgen(path, gen_version)
    if params:
        tag, _ = find_or_create_evgen_tag(params, created_by=created_by)
        return tag
    return evgen_unrecorded_tag('', created_by=created_by)


def _source_path_for_evgen(ds):
    """The path an edition's evgen identity can be derived from, by the
    kind of source its record names."""
    source = (ds.metadata or {}).get('source') or {}
    kind = source.get('kind') or ''
    location = str(source.get('location') or '')
    if kind == 'csv_manifest':
        return location, str(source.get('gen_version') or '')
    if kind == 'panda_taskname':
        # The remainder past the scope, version and config prefix, less a
        # trailing attempt or block suffix — what the intake derived from.
        remainder = _re.sub(r'^group\.EIC\.\d+\.\d+\.\d+\.[^.]+\.', '', location)
        remainder = _re.sub(r'(\.try\d+|\.b\d+)+$', '', remainder)
        return taskname_remainder_path(remainder), ''
    if kind == 'rucio_did':
        # epic:/RECO/<version>/<config>/<path below the config>
        tail = location.split(':', 1)[-1].lstrip('/').split('/')
        return '/'.join(tail[3:]) if len(tail) > 3 else '', ''
    return location, ''


def rebind_anchor_editions(family, *, changed_by, dry_run=True, evgen_tag=None,
                           editions=None):
    """Repair: every edition of a campaign family still wearing the import
    and intake anchors — e1, s1, r1, placeholders that read as real
    software — takes the tags the binding rule gives an intake today: the
    release's simulation and reconstruction pair, and the evgen tag its
    source supports or the unrecorded sentinel. r0 keeps its meaning.

    ``evgen_tag`` (a label) scopes the repair to the family's editions
    carrying that tag and replaces it as it replaces e1: by the evgen tag
    each edition's source supports. It is for a tag the sources do not
    name (e55, ``pythia6 6-eic``, bound to two pythia6-eic releases).

    ``editions`` (primary keys) bounds the repair to those editions of the
    family, for a correction that concerns a few records and must not
    reach the rest of the family's anchors.

    Each rebound edition records the change in ``metadata['rebind']``;
    its composed name and physics configuration follow from the tags on
    save. Requests anchored on a renamed edition and campaign-plan entries
    keyed on a configuration the rebind emptied are carried to the new
    names. An edition whose new name another edition already holds is
    skipped and reported. One action-stream record per run.
    """
    from django.utils import timezone as _tz
    from monitor_app.epicprod_logging import log_epicprod_action

    retag = None
    if evgen_tag:
        number = str(evgen_tag).lower().removeprefix('e')
        retag = EvgenTag.objects.get(tag_number=int(number))
    reason = (f'evgen tag {retag.tag_label} replaced by the binding rule' if retag
              else 'import and intake anchors replaced by the binding rule')
    prefix = f'{family}.'
    scope = Dataset.objects.filter(detector_version__startswith=prefix)
    if retag is not None:
        scope = scope.filter(evgen_tag=retag)
    if editions is not None:
        scope = scope.filter(pk__in=list(editions))
    editions = list(
        scope.select_related('evgen_tag', 'simu_tag', 'reco_tag', 'physics_config')
        .order_by('composed_name', 'pk'))
    pairs = {}
    report = {'family': family, 'dry_run': dry_run, 'examined': len(editions),
              'evgen_tag': retag.tag_label if retag else '',
              'rebound': 0, 'unchanged': 0, 'skipped_collision': [],
              'simu': 0, 'reco': 0, 'evgen_derived': 0, 'evgen_unrecorded': 0,
              'renamed': [], 'pc_moved': [], 'requests_carried': 0,
              'plan_entries_carried': []}
    renames = {}
    pc_before = {}
    # Names taken in this run: a dry run saves nothing, so the catalogue
    # alone would not show two editions of the run taking one name.
    taken = {}
    now = _tz.now().isoformat(timespec='seconds')
    for ds in editions:
        change = {}
        version = ds.detector_version
        if version not in pairs:
            pairs[version] = campaign_stage_tags(version, created_by=changed_by)
        simu, reco = pairs[version]
        if ds.simu_tag.tag_number == 1 and ds.simu_tag_id != simu.pk:
            change['simu'] = (ds.simu_tag.tag_label, simu.tag_label)
        if ds.reco_tag.tag_number == 1 and ds.reco_tag_id != reco.pk:
            change['reco'] = (ds.reco_tag.tag_label, reco.tag_label)
        new_evgen = None
        source_kind = (((ds.metadata or {}).get('source') or {}).get('kind') or '')
        if source_kind == 'trial':
            # A trial carries its source edition's tags: it follows the
            # source, whatever the source resolved to.
            try:
                src = resolve_dataset(
                    ((ds.metadata or {}).get('source') or {}).get('location') or '')
            except Dataset.DoesNotExist:
                src = None
            if src is not None and src.evgen_tag_id != ds.evgen_tag_id:
                new_evgen = src.evgen_tag
                change['evgen'] = (ds.evgen_tag.tag_label, src.evgen_tag.tag_label)
        elif ds.evgen_tag.tag_number == 1 or (
                retag is not None and ds.evgen_tag_id == retag.pk):
            path, gen_version = _source_path_for_evgen(ds)
            params = derive_evgen(path, gen_version) if path else None
            if params:
                new_evgen, _ = find_or_create_evgen_tag(
                    params, created_by=changed_by, dry_run=dry_run)
                if new_evgen is None:
                    change['evgen'] = (ds.evgen_tag.tag_label, 'new tag')
                    report['evgen_derived'] += 1
                elif new_evgen.pk != ds.evgen_tag_id:
                    change['evgen'] = (ds.evgen_tag.tag_label, new_evgen.tag_label)
                    report['evgen_derived'] += 1
            else:
                new_evgen = (evgen_unrecorded_tag('', created_by=changed_by)
                             if not dry_run else None)
                change['evgen'] = (ds.evgen_tag.tag_label,
                                   new_evgen.tag_label if new_evgen else 'unrecorded')
                report['evgen_unrecorded'] += 1
        if not change:
            report['unchanged'] += 1
            continue
        old_name = ds.composed_name
        old_pc = ds.physics_config.label if ds.physics_config_id else ''
        if 'simu' in change:
            ds.simu_tag = simu
            report['simu'] += 1
        if 'reco' in change:
            ds.reco_tag = reco
            report['reco'] += 1
        if 'evgen' in change and new_evgen is not None:
            ds.evgen_tag = new_evgen
        new_name = ds.build_dataset_name()
        if new_name != old_name and (
                taken.get(new_name, ds.pk) != ds.pk
                or Dataset.objects.filter(composed_name=new_name)
                .exclude(pk=ds.pk).exists()):
            report['skipped_collision'].append(
                {'edition': old_name, 'would_be': new_name})
            continue
        taken[new_name] = ds.pk
        report['rebound'] += 1
        if new_name != old_name:
            renames[old_name] = new_name
            report['renamed'].append({'from': old_name, 'to': new_name})
        if dry_run:
            continue
        history = list((ds.metadata or {}).get('rebind') or [])
        history.append({'from': {k: v[0] for k, v in change.items()},
                        'to': {k: v[1] for k, v in change.items()},
                        'name_before': old_name, 'by': changed_by, 'at': now,
                        'reason': reason})
        ds.metadata = dict(ds.metadata or {}, rebind=history)
        ds.save()
        new_pc = ds.physics_config.label if ds.physics_config_id else ''
        if old_pc and new_pc and old_pc != new_pc:
            pc_before.setdefault(old_pc, set()).add(new_pc)
            report['pc_moved'].append({'edition': new_name, 'from': old_pc,
                                       'to': new_pc})
    if dry_run:
        return report

    # Requests anchored on a renamed edition follow it.
    if renames:
        for req in ProdRequest.objects.filter(
                data__physics_config_anchor__in=list(renames)):
            data = dict(req.data or {})
            data['physics_config_anchor'] = renames[data['physics_config_anchor']]
            req.data = data
            req.save(update_fields=['data'])
            report['requests_carried'] += 1

    # A plan entry keyed on a configuration the rebind emptied moves to
    # the configuration its edition went to; an entry the target already
    # has stands.
    campaign = Campaign.objects.filter(name=family).first()
    if campaign is not None and pc_before:
        plan = campaign_plan_get(campaign.name)
        moves = {}
        for old_pc, targets in pc_before.items():
            if old_pc not in plan or len(targets) != 1:
                continue
            still = Dataset.objects.filter(
                detector_version__startswith=prefix,
                physics_config__label=old_pc).exists()
            if still:
                continue
            new_pc = next(iter(targets))
            if new_pc in plan:
                continue
            moves[old_pc] = new_pc
        if moves:
            entries = {}
            for old_pc, new_pc in moves.items():
                entries[old_pc] = None
                entries[new_pc] = plan[old_pc]
            campaign_plan_entries_set(
                campaign.name, entries,
                f'plan entries carried with their editions: {reason}',
                changed_by=changed_by)
            report['plan_entries_carried'] = [
                {'from': a, 'to': b} for a, b in moves.items()]

    log_epicprod_action(
        'pcs', 'edition_rebind', outcome='ok', sublevel='low',
        live_default=False, subject_type='campaign', subject_key=family,
        username=changed_by,
        message=(f'edition_rebind {family}'
                 f'{" " + report["evgen_tag"] if report["evgen_tag"] else ""}: '
                 f'{report["rebound"]} of {report["examined"]} editions rebound'),
        evgen_tag=report['evgen_tag'],
        examined=report['examined'], rebound=report['rebound'],
        simu=report['simu'], reco=report['reco'],
        evgen_derived=report['evgen_derived'],
        evgen_unrecorded=report['evgen_unrecorded'],
        skipped_collision=len(report['skipped_collision']),
        requests_carried=report['requests_carried'],
        pc_moved=len(report['pc_moved']),
        plan_entries_carried=report['plan_entries_carried'],
        renamed=report['renamed'])
    return report


def prodtask_bind_release_tags(task, *, changed_by=''):
    """Bind the release's software tags to a task's edition before it runs.

    An ingested or imported request row carries s0.r0, request material
    not yet simulated or reconstructed. The moment it is submitted it is
    about to be, so the edition takes the pair whose parameters name the
    release in its version segment — s9.r9 for 26.07.1 — and its composed
    name, the PanDA task name and the produced dataset's name, says so.
    r0 stays where the task produces no reconstruction. The change is
    recorded in ``metadata['rebind']`` like every other tag change, and
    the former name still resolves. Refuses when the name the edition
    would take is already another edition's: that edition is the one to
    submit. Returns the change made, or None.
    """
    from monitor_app.epicprod_logging import log_epicprod_action

    ds = task.dataset
    if ds is None:
        return None
    cfg = task.get_effective_config()
    simu, reco = campaign_stage_tags(ds.detector_version,
                                     created_by=changed_by or 'submit')
    change = {}
    if ds.simu_tag.tag_number == 0 and ds.simu_tag_id != simu.pk:
        change['simu'] = (ds.simu_tag.tag_label, simu.tag_label)
    if (ds.reco_tag.tag_number == 0 and cfg.get('copy_reco')
            and ds.reco_tag_id != reco.pk):
        change['reco'] = (ds.reco_tag.tag_label, reco.tag_label)
    if not change:
        return None
    old_name = ds.composed_name
    if 'simu' in change:
        ds.simu_tag = simu
    if 'reco' in change:
        ds.reco_tag = reco
    new_name = ds.build_dataset_name()
    holder = (Dataset.objects.filter(composed_name=new_name)
              .exclude(pk=ds.pk).first())
    if holder is not None:
        raise ServiceError(
            f'{old_name} would become {new_name}, which edition '
            f'{holder.pk} already is; submit that edition', status=409)
    history = list((ds.metadata or {}).get('rebind') or [])
    history.append({'from': {k: v[0] for k, v in change.items()},
                    'to': {k: v[1] for k, v in change.items()},
                    'name_before': old_name, 'by': changed_by,
                    'at': _timezone.now().isoformat(timespec='seconds'),
                    'reason': 'release tags bound at submission'})
    ds.metadata = dict(ds.metadata or {}, rebind=history)
    ds.save()
    for req in ProdRequest.objects.filter(
            data__physics_config_anchor=old_name):
        data = dict(req.data or {})
        data['physics_config_anchor'] = ds.composed_name
        req.data = data
        req.save(update_fields=['data'])
    log_epicprod_action(
        'pcs', 'edition_bind', outcome='ok', sublevel='normal',
        live_default=False, subject_type='dataset', subject_key=ds.composed_name,
        username=changed_by,
        message=f'edition_bind: {old_name} -> {ds.composed_name} at submission',
        name_before=old_name, change={k: list(v) for k, v in change.items()})
    return {'name_before': old_name, 'composed_name': ds.composed_name,
            'change': change}


def cost_from_report(report):
    """The cost a payload report measures, in the production team's terms:
    the fixed seconds a job spends before simulation (input staging,
    landing, internal generation), the seconds per event across simulation
    and reconstruction, and the FULL and RECO kilobytes per event. None
    when the report carries no simulated events or no stage walls.
    """
    events = report.get('events') or {}
    stages = report.get('stages') or {}
    outputs = report.get('outputs') or {}

    def wall(name):
        try:
            return float((stages.get(name) or {}).get('wall_s') or 0)
        except (TypeError, ValueError):
            return 0.0

    simulated = int(events.get('simulated') or 0)
    reconstructed = int(events.get('reconstructed') or 0)
    processed = reconstructed or simulated
    per_event_wall = wall('simulation') + wall('reconstruction')
    if processed <= 0 or per_event_wall <= 0:
        return None
    init_s = sum(wall(name) for name in ('evgen', 'input', 'landing'))
    cost = {'init_s': round(init_s, 2),
            'per_event_s': round(per_event_wall / processed, 4),
            'events': processed}
    for stage, key in (('full', 'full_kb_per_event'),
                       ('reco', 'reco_kb_per_event')):
        out = outputs.get(stage) or {}
        try:
            n = int(out.get('events') or 0)
            b = int(out.get('bytes') or 0)
        except (TypeError, ValueError):
            n = b = 0
        if n > 0 and b > 0:
            cost[key] = round(b / 1024.0 / n, 2)
    return cost


def record_trial_cost(pandaid, report, jeditaskid=None):
    """Record a trial job's measured cost on the edition the trial proves.

    A trial is one job at a known event count through the production path,
    so its report is the measurement the production team's timing script
    takes by hand: the same numbers, from the run itself. The cost lands
    on the source edition's ``metadata['cost']``, naming the trial and the
    job it came from, and the manifest builder derives events per job
    from it when the config sets none. Nothing is written for a job that
    is not a trial's, or whose report measures nothing. Returns the cost
    recorded, or None.
    """
    from monitor_app.epicprod_logging import log_epicprod_action

    if not jeditaskid:
        return None
    attempt = (PandaTasks.objects.filter(jedi_task_id=jeditaskid)
               .select_related('prod_task', 'prod_task__dataset').first())
    if attempt is None or attempt.prod_task is None:
        return None
    trial = attempt.prod_task.dataset
    source = ((trial.metadata or {}).get('source') or {}) if trial else {}
    if source.get('kind') != 'trial' or not source.get('location'):
        return None
    cost = cost_from_report(report or {})
    if cost is None:
        return None
    try:
        edition = resolve_dataset(source['location'])
    except Dataset.DoesNotExist:
        return None
    cost.update({'measured_by': trial.composed_name, 'pandaid': int(pandaid),
                 'jeditaskid': int(jeditaskid),
                 'at': _timezone.now().isoformat(timespec='seconds')})
    edition.metadata = dict(edition.metadata or {}, cost=cost)
    edition.save()
    log_epicprod_action(
        'pcs', 'trial_cost', outcome='ok', sublevel='low', live_default=False,
        subject_type='dataset', subject_key=edition.composed_name,
        message=(f'trial_cost: {cost["per_event_s"]} s/event, {cost["init_s"]} s '
                 f'fixed, from {trial.composed_name}'),
        **{k: v for k, v in cost.items() if k != 'at'})
    release_trials_awaiting(trial, edition)
    return cost


def release_trials_awaiting(measured, edition):
    """Submit the trials that were waiting for ``measured``'s timing
    (PCS.md § Trials): each takes the per-job count the edition's measured
    cost gives over the configuration's target job length, two hours where
    it sets none, and is submitted as its submitter asked. Failures are
    recorded and never fatal to the cost record. Returns the trials
    submitted."""
    from monitor_app.epicprod_logging import log_epicprod_action
    from . import trials

    released = []
    for ds in Dataset.objects.filter(metadata__trial_awaits=measured.composed_name):
        task = ProdTask.objects.filter(dataset=ds).order_by('-pk').first()
        if task is None or task.panda_task_id is not None:
            continue
        per_job, basis = trials.estimate_events_per_job(task, edition=edition)
        md = dict(ds.metadata or {})
        by = md.get('trial_awaits_by') or ''
        site = md.get('trial_awaits_site') or ''
        if not per_job:
            log_epicprod_action(
                'pcs', 'prodtask_trial_release', outcome='error', sublevel='normal',
                live_default=True, subject_type='prod_task', subject_key=task.name,
                subject_label=task.name,
                message=(f'{task.name}: the timing from {measured.composed_name} '
                         f'gives no per-job count; it stays unsubmitted'))
            continue
        for key in ('trial_awaits', 'trial_awaits_by', 'trial_awaits_site'):
            md.pop(key, None)
        md.update(trial_events_per_job=per_job,
                  trial_events_per_job_basis=f'{basis}, measured by {measured.composed_name}')
        ds.metadata = md
        ds.save(update_fields=['metadata'])
        try:
            prodtask_submit_request(task=task, changed_by=by, site=site,
                                    source='pcs_trial_after_measure')
        except ServiceError as e:
            log_epicprod_action(
                'pcs', 'prodtask_trial_release', outcome='error', sublevel='normal',
                live_default=True, subject_type='prod_task', subject_key=task.name,
                subject_label=task.name,
                message=f'{task.name}: submission after its timing failed: {e.detail}')
            continue
        log_epicprod_action(
            'pcs', 'prodtask_trial_release', outcome='ok', sublevel='normal',
            live_default=True, subject_type='prod_task', subject_key=task.name,
            subject_label=task.name, username=by,
            message=(f'{task.name}: submitted at {per_job:,} events per job, '
                     f'timing from {measured.composed_name}'))
        released.append(task.name)
    return released


def record_trial_costs_pending(limit=50):
    """Record the cost of every finished trial whose edition does not carry
    it yet, from PanDA's own record of the finished job.

    PanDA keeps a finished job's metadata, the payload report among it, in
    the metatable; the report sweep files failed jobs' reports only, so a
    successful trial's measurement is read from here. One trial is one
    job, so the first finished job with a measurable report is the trial's
    measurement. Returns {'examined', 'recorded', 'unmeasured'}.
    """
    import json as _json
    from django.db import connections as _connections
    from monitor_app.panda.constants import PANDA_SCHEMA

    out = {'examined': 0, 'recorded': 0, 'unmeasured': []}
    attempts = (PandaTasks.objects
                .filter(jedi_task_id__isnull=False,
                        prod_task__dataset__metadata__source__kind='trial')
                .select_related('prod_task', 'prod_task__dataset')
                .order_by('-pk')[:limit])
    for attempt in attempts:
        trial = attempt.prod_task.dataset
        source = ((trial.metadata or {}).get('source') or {})
        try:
            edition = resolve_dataset(source.get('location') or '')
        except Dataset.DoesNotExist:
            continue
        have = ((edition.metadata or {}).get('cost') or {})
        if have.get('jeditaskid') == attempt.jedi_task_id:
            continue
        out['examined'] += 1
        rows = []
        try:
            with _connections['panda'].cursor() as cursor:
                cursor.execute(
                    f'SELECT m."pandaid", m."metadata" FROM "{PANDA_SCHEMA}"."metatable" m '
                    f'JOIN "{PANDA_SCHEMA}"."jobsarchived4" j ON j."pandaid" = m."pandaid" '
                    f'WHERE j."jeditaskid" = %s AND j."jobstatus" = %s LIMIT 5',
                    [attempt.jedi_task_id, 'finished'])
                rows = cursor.fetchall()
        except Exception as e:                                # noqa: BLE001
            _log.error('trial cost: PanDA metatable read failed for task %s: %s',
                       attempt.jedi_task_id, e)
            continue
        recorded = False
        for pandaid, metadata in rows:
            if isinstance(metadata, str):
                try:
                    metadata = _json.loads(metadata)
                except ValueError:
                    continue
            report = (metadata or {}).get('payload') if isinstance(metadata, dict) else None
            if not isinstance(report, dict):
                continue
            if record_trial_cost(pandaid, report, attempt.jedi_task_id):
                out['recorded'] += 1
                recorded = True
                break
        if not recorded:
            out['unmeasured'].append(
                {'trial': trial.composed_name, 'jeditaskid': attempt.jedi_task_id,
                 'finished_jobs_with_metadata': len(rows)})
    return out


def events_per_job_from_cost(edition, target_hours):
    """Events per job the production team's formula gives from a measured
    cost and a target job length: (3600 × hours − fixed seconds) / seconds
    per event, at least one. None without a cost or a target."""
    cost = ((edition.metadata or {}).get('cost') or {}) if edition else {}
    try:
        per_event = float(cost.get('per_event_s') or 0)
        init_s = float(cost.get('init_s') or 0)
        hours = float(target_hours or 0)
    except (TypeError, ValueError):
        return None
    if per_event <= 0 or hours <= 0:
        return None
    return max(1, int((3600.0 * hours - init_s) / per_event))


def merge_duplicate_edition(duplicate, survivor, *, changed_by, drop_tasks=()):
    """Fold a duplicate edition — a second record of an identity the
    catalog already holds — into the record that holds it. Its tasks move
    to the survivor; its own record rides in the survivor's
    ``metadata['merged_from']``; the duplicate row goes. A task named in
    ``drop_tasks`` (by pk) is deleted rather than moved: a draft with no
    attempt and nothing delivered is redundant beside the survivor's own
    task, and moving it would give one identity two drafts.

    Refuses a survivor and duplicate of different identity (physics,
    evgen and sample), and refuses to drop a task that is not a bare
    draft. One ``edition_merge`` action record.
    """
    from monitor_app.epicprod_logging import log_epicprod_action

    dup = resolve_dataset(duplicate)
    surv = resolve_dataset(survivor)
    if dup.pk == surv.pk:
        raise ServiceError('merge_duplicate_edition: the same edition twice')
    same = (dup.physics_tag_id == surv.physics_tag_id
            and dup.evgen_tag_id == surv.evgen_tag_id
            and dup.background_tag_id == surv.background_tag_id
            and dup.sample_name == surv.sample_name
            and dup.detector_version == surv.detector_version)
    if not same:
        raise ServiceError(
            f'merge_duplicate_edition: {dup.composed_name} and '
            f'{surv.composed_name} are not one identity')
    moved, dropped = [], []
    with transaction.atomic():
        for task in list(dup.prod_tasks.all()):
            if task.pk in set(drop_tasks):
                if task.status != 'draft' or task.panda_tasks.exists():
                    raise ServiceError(
                        f'merge_duplicate_edition: task {task.name} is not a '
                        f'bare draft and cannot be dropped')
                dropped.append(task.name)
                task.delete()
                continue
            task.dataset = surv
            task.save(update_fields=['dataset', 'updated_at'])
            moved.append(task.name)
        # A request anchored on the duplicate's name follows the identity.
        carried = 0
        for req in ProdRequest.objects.filter(
                data__physics_config_anchor=dup.composed_name):
            data = dict(req.data or {})
            data['physics_config_anchor'] = surv.composed_name
            req.data = data
            req.save(update_fields=['data'])
            carried += 1
        record = {
            'composed_name': dup.composed_name, 'id': dup.pk,
            'created_by': dup.created_by,
            'created_at': dup.created_at.isoformat(timespec='seconds'),
            'file_count': dup.file_count, 'data_size': dup.data_size,
            'metadata': dup.metadata or {},
            'tasks_moved': moved, 'tasks_dropped': dropped,
            'requests_carried': carried,
            'by': changed_by,
            'at': _timezone.now().isoformat(timespec='seconds'),
        }
        history = list((surv.metadata or {}).get('merged_from') or [])
        history.append(record)
        # The identity's provenance follows it: an evgen-stage duplicate
        # composed by the ingest carries the stage, the source location
        # and the ingest record that the input matcher and the submission
        # read. A survivor composed by hand has none of them, and would
        # lose its EVGEN input with the merge.
        merged = dict(surv.metadata or {}, merged_from=history)
        for key in ('stage', 'source', 'ingest'):
            if key not in merged and key in (dup.metadata or {}):
                merged[key] = dup.metadata[key]
        surv.metadata = merged
        surv.save()
        dup_name = dup.composed_name
        dup.delete()
    log_epicprod_action(
        'pcs', 'edition_merge', outcome='ok', sublevel='low',
        live_default=False, subject_type='dataset', subject_key=surv.composed_name,
        username=changed_by,
        message=f'edition_merge: {dup_name} folded into {surv.composed_name}',
        duplicate=dup_name, tasks_moved=moved, tasks_dropped=dropped)
    return {'survivor': surv.composed_name, 'duplicate': dup_name,
            'tasks_moved': moved, 'tasks_dropped': dropped}


_ARRIVAL_POL_RE = _re.compile(r'^e[mp]h[LT][mp]$')
_ARRIVAL_DVCS_VARIANTS = ('BH_ONLY', 'DVCS_BH', 'DVCS_ONLY')
_ARRIVAL_EPIC_VERSION_RE = _re.compile(r'^EpIC(?:_v)?([\d.\-]+)$')
_ARRIVAL_ANGLE_RE = _re.compile(r'^\d+to\d+deg$')


def _identified_background(tokens, derived):
    """``(evgen params, sample)`` of a standalone background path whose
    physics tag and generator identify it, or None for any other path.

    ``tokens`` are the path segments from ``BACKGROUNDS`` down. The sample
    is the tokens that neither the physics tag nor the generator reads,
    joined by dots: none for the paths produced so far except a copy of a
    sample kept under a further segment (``.../275GeV/combined``). The
    past-campaign import and the EVGEN input sweep both read it here, so a
    record and the datasets offered to it are told apart by one rule.
    """
    derived = derived or {}
    if not tokens or tokens[0] != 'BACKGROUNDS':
        return None
    remainder = '/'.join(tokens)
    release = (derive_evgen(remainder)
               if derived.get('process') in _RELEASE_REPOSITORY else None)
    if release:
        # A process whose own physics tag carries the beam and the
        # coating, and whose generator release the path reader names
        # (SYNRAD): the release is the evgen tag, and only a token none of
        # them reads is left for the sample.
        read = {release['generator_version'],
                *str(derived.get('coating') or '').split('/')}
        return release, '.'.join(
            t for t in tokens[2:]
            if t not in read and not _re.fullmatch(r'\d+x\d+', t))
    # Only a path under BACKGROUNDS/BEAMGAS: a MERGED path is read as the
    # same process, and a build it names is one of several.
    named = (derive_evgen(remainder)
             if derived.get('process') == 'BEAMGAS'
             and tokens[1:2] == ['BEAMGAS'] else None)
    if not named:
        return None
    # A beam-gas row whose path names its generator, as a build
    # (GETaLM1.0.0-1.0, pythia8.306-1.0) or as a repository and its
    # release (EIC_ESR_Xsuite/dataprod_rel_1.0.1): that is the evgen tag,
    # the physics tag carries the source, the mechanism, the machine
    # settings and the beam, and only a token none of them reads is left
    # for the sample. The beam token is dropped in the forms the path
    # reader reads (NxM, whole-number NGeV); any other spelling stays in
    # the sample.
    read = {str(derived.get(k) or '') for k in (
        'bg_source', 'bg_mechanism', 'vacuum', 'machine_runtime')}
    # The generator as one token (a build) or as two (the repository in
    # any case, then its release).
    spelled = {named['generator'].lower(), named['generator_version'].lower()}
    return named, '.'.join(
        t for t in tokens[2:]
        if t not in read and t.lower() not in spelled
        and derive_evgen(t) != named
        and not _re.fullmatch(r'\d+x\d+|\d+GeV', t))


def _past_arrival_discrimination(remainder, derived):
    """Discriminating identity for past-import arrivals, per the recorded
    family decisions (docs/PCS_COMPOSED_NAME_FAMILIES.md), executed at
    ingest rather than by later backfill:

    - group 2: a ``Bkg_``-prefixed remainder carries the background-mix
      axis and takes an OVERLAY background (k) tag;
    - group 3: DVCS process/polarization variant tokens become the sample;
    - group 4: single-particle angle ranges become the sample;
    - group 6: the EpIC generator version binds a distinct EVGEN tag;
    - group 7: a standalone BACKGROUNDS row takes the machine-setting
      token string as its sample, except a row whose physics tag and
      generator already identify it: SYNRAD, read as a release of its
      repository, and a row under BACKGROUNDS/BEAMGAS whose path names
      its generator: a build (GETaLM, pythia8) or a repository and its
      release (EIC_ESR_Xsuite). Such a row binds that EVGEN tag and takes
      as sample only the tokens that neither reads (none, for the paths
      produced so far).

    Physics-tag discrimination (groups 1 and 5) is carried by
    ``derive_physics`` itself. Returns a dict with any of
    ``background_params``, ``evgen_params``, ``sample``; empty when the
    row carries no recognized discriminating axis.
    """
    derived = derived or {}
    tokens = [t for t in (remainder or '').split('/') if t]
    plan = {}
    sample_parts = []
    if (remainder or '').startswith('Bkg_'):
        # The k tag classifies (the overlay frame class and beams); the
        # variant chain behind it discriminates, and discrimination is the
        # sample axis's job (tags classify, samples discriminate).
        cut = next((i for i, t in enumerate(tokens) if t in _PAST_PHYS_TOP),
                   len(tokens))
        bg_tokens = tokens[:cut]
        plan['background_params'] = {
            'background_type': 'OVERLAY',
            'bg_generator': bg_tokens[0] if bg_tokens else '',
            'bg_source': '', 'bg_mechanism': '',
            'beam_energy_electron': derived.get('beam_energy_electron', ''),
            'beam_energy_hadron': derived.get('beam_energy_hadron', ''),
        }
        if len(bg_tokens) > 1:
            sample_parts.append('.'.join(bg_tokens[1:]))
    if 'DVCS' in str(derived.get('process', '')):
        picked = [t for t in tokens
                  if t in _ARRIVAL_DVCS_VARIANTS or _ARRIVAL_POL_RE.match(t)]
        if picked:
            sample_parts.append('.'.join(picked))
    elif derived.get('process') == 'SINGLE':
        angles = [t for t in tokens if _ARRIVAL_ANGLE_RE.match(t)]
        if angles:
            sample_parts.append(angles[0])
    else:
        epic_versions = [m.group(1) for t in tokens
                         if (m := _ARRIVAL_EPIC_VERSION_RE.match(t))]
        if epic_versions and 'DVMP' in str(derived.get('process', '')):
            plan['evgen_params'] = {
                'generator': 'EpIC', 'generator_version': epic_versions[0]}
        elif not (remainder or '').startswith('Bkg_') and (
                derived.get('process') in K_TAG_PROCESSES or (
                    tokens and tokens[0] == 'BACKGROUNDS')):
            # The full machine-setting tail after the family root: species,
            # mechanism, release, beam, current, runtime all discriminate
            # standalone backgrounds (one signal-free physics tag serves
            # them all, so no other axis separates these rows).
            candidate = ''
            found = _identified_background(tokens, derived)
            if found:
                plan['evgen_params'], candidate = found
            elif tokens and tokens[0] == 'BACKGROUNDS' and len(tokens) > 2:
                candidate = '.'.join(tokens[2:])
            if not found and not candidate and derived:
                candidate = _intake_sample_candidate(remainder, derived)
            if candidate:
                sample_parts.append(candidate)
    if sample_parts:
        plan['sample'] = '.'.join(sample_parts)
    return plan


def import_epic_prod_past_campaigns(*, epic_prod_path=EPIC_PROD_PATH,
                                    created_by='past_import'):
    """Import 2026 past-campaign output datasets from a cloned epic-prod.

    Walks ``docs/FULL/<v>/index.md`` and ``docs/RECO/<v>/index.md`` for
    every 2026 version listed in ``docs/_data/{full,reco}_content.yml``.
    The 'main' alias is excluded (it's a moving target, not a frozen
    archive).

    For each parsed dataset we get-or-create:
      - Campaign(name='{version}') — one campaign row per version, bare-named;
        both stages fold onto it, with per-stage totals under
        ``data['past_summary'][stage]``. Lifecycle is classified only on
        create (newer than current -> 'future', else 'past'); an existing
        campaign's lifecycle is never changed by ingest — lifecycle
        transitions are operator actions.
      - Dataset(did=PCS internal DID, dataset_name='past.{STAGE}.{ver}.{slug}'),
        with the epic-prod Rucio DID stored in metadata['source']['location']
        and the per-RSE breakdown in metadata['past_output'].
      - ProdTask(name='past.{STAGE}.{ver}.{slug}', status='past_output',
        linked to the Dataset, anchor ProdConfig, and Campaign), carrying the
        produced dataset as a unified ``overrides['outputs']`` entry
        (EPICPROD_DATA_LINEAGE.md schema — never the legacy ``past_output``
        block).

    Idempotency key: (STAGE, version, epic_prod_did). Re-running refreshes
    file_count / data_size / rse breakdown but leaves any operator-touched
    status / overrides intact (same rule as csv_import).
    """
    import os as _os
    import yaml as _yaml
    physics, evgen, simu, reco, cfg, _ = _ensure_csvimport_anchors()
    r0 = _ensure_r0_stage_tag(created_by=created_by)
    current_camp = Campaign.objects.filter(lifecycle='current').first()
    current_v = _version_tuple(current_camp.name) if current_camp else None

    summary = {'campaigns': 0, 'rows': 0, 'created': 0, 'updated': 0, 'errors': []}
    touched_campaigns = set()
    owners_by_campaign = {}

    versions_by_stage = {}
    for stage in PAST_CAMPAIGN_STAGES:
        yml_name = f'{stage.lower()}_content.yml'
        yml_path = _os.path.join(epic_prod_path, 'docs', '_data', yml_name)
        try:
            with open(yml_path) as f:
                entries = _yaml.safe_load(f) or []
        except (OSError, _yaml.YAMLError) as e:
            summary['errors'].append(f'{stage}: cannot read {yml_name}: {e}')
            continue
        versions_by_stage[stage] = [
            e['text'] for e in entries
            if isinstance(e, dict)
            and any(e.get('text', '').startswith(p) for p in PAST_CAMPAIGN_YEAR_PREFIXES)
            and e['text'] != 'main'
        ]

    with transaction.atomic():
        for stage, versions in versions_by_stage.items():
            for version in versions:
                # The campaign row is the family; the patch edition stays
                # in task/dataset names, detector_version, and the
                # edition-keyed totals below (docs/CAMPAIGN_FAMILY.md).
                campaign_name = campaign_family(version)
                index_path = _os.path.join(epic_prod_path, 'docs', stage, version, 'index.md')
                try:
                    with open(index_path) as f:
                        text = f.read()
                except OSError as e:
                    summary['errors'].append(f'{stage}/{version}: {e}')
                    continue

                # Lifecycle is classified on create only: a produced release
                # newer than the current campaign starts as 'future', anything
                # else as 'past'. An existing campaign's lifecycle is operator
                # state and is never changed by ingest.
                lc = 'future' if (current_v is not None
                                  and _version_tuple(version) > current_v) else 'past'
                campaign, _ = Campaign.objects.get_or_create(
                    name=campaign_name,
                    defaults={'lifecycle': lc,
                              'description': f'Campaign {version} (epic-prod ingest)',
                              'created_by': created_by},
                )
                summary['campaigns'] += 1

                if campaign.pk not in owners_by_campaign:
                    owners_by_campaign[campaign.pk] = precreated_output_owners(campaign)
                owners = owners_by_campaign[campaign.pk]

                campaign_files = 0
                campaign_bytes = 0
                for block in _parse_past_index(text):
                    summary['rows'] += 1
                    epic_did = block['did']
                    if epic_did in owners:
                        # PCS created this dataset at submission and its
                        # task carries it: the index lists that output, not
                        # a past arrival, so nothing is created for it (the
                        # reconcile's rule; 34 duplicates to 2026-10-18).
                        summary.setdefault('owned', 0)
                        summary['owned'] += 1
                        continue
                    slug = _hashlib.sha1(epic_did.encode()).hexdigest()[:12]
                    pcs_name = f'past.{stage}.{version}.{slug}'
                    decomposed = _decompose_past_did(epic_did)

                    metadata = {
                        'stage': stage.lower(),
                        'source': {'kind': 'rucio_did', 'location': epic_did},
                        'past_output': {
                            'campaign_name': campaign_name,
                            'stage': stage,
                            'version': version,
                            'rses': block['rses'],
                            'complete': block['complete'],
                            'path': decomposed,
                            'filters': _extract_past_filters(epic_did),
                            'index_path': index_path,
                        },
                    }

                    # Derive the real physics from the DID path remainder and bind
                    # the matching tag, replacing the placeholder anchor (the p1006
                    # dump). Standalone backgrounds take the signal-free p6001 tag;
                    # an unparseable remainder keeps the anchor and is surfaced.
                    remainder = decomposed.get('path_remainder', '')
                    derived = derive_physics(
                        remainder, beam=metadata['past_output']['filters'].get('beam', ''))
                    row_physics_tag = physics
                    if derived is None:
                        summary['errors'].append(
                            f'{stage}/{version}: DID {epic_did!r} physics unresolved; '
                            f'left on placeholder {physics.tag_label}')
                    elif derived.get('process') in K_TAG_PROCESSES:
                        row_physics_tag = _no_signal_physics_tag()
                    else:
                        row_physics_tag, _ = find_or_create_physics_tag(
                            derived, created_by=created_by)

                    # Discriminating identity per the recorded family decisions
                    # (k tag, sample, or EVGEN version). Without this, archive
                    # variants of one physics collapse onto one composed name.
                    disc = _past_arrival_discrimination(remainder, derived)
                    row_background_tag = None
                    row_sample = disc.get('sample', '')
                    # Never a placeholder: the release pair for this version,
                    # and the unrecorded sentinel where the archive path names
                    # no generator.
                    row_simu, row_reco = campaign_stage_tags(
                        version, created_by=created_by)
                    row_evgen_tag = evgen_unrecorded_tag('', created_by=created_by)
                    if disc.get('background_params'):
                        row_background_tag, _ = find_or_create_background_tag(
                            disc['background_params'], created_by=created_by)
                    if disc.get('evgen_params'):
                        row_evgen_tag, _ = find_or_create_evgen_tag(
                            disc['evgen_params'], created_by=created_by)

                    pcs_did = f'group.EIC:{pcs_name}.b1'
                    ds = Dataset.objects.filter(
                        dataset_name=pcs_name, block_num=1).first()
                    ds_created = False
                    if ds is None:
                        # Identity guard: if another dataset already holds the
                        # composed name this row would take, the listing is a
                        # republication of that dataset at a reorganized
                        # archive path. Attach it to the holder — current
                        # location, refreshed counts, prior path retained —
                        # and create nothing.
                        row_reco_tag = r0 if stage == 'FULL' else row_reco
                        prospective = (
                            f"group.EIC.{version}."
                            f"{decomposed.get('detector_config', '')}."
                            f"{row_physics_tag.tag_label}.{row_evgen_tag.tag_label}."
                            f"{row_simu.tag_label}.{row_reco_tag.tag_label}")
                        if row_background_tag is not None:
                            prospective += f'.{row_background_tag.tag_label}'
                        if row_sample:
                            prospective += f'.{row_sample}'
                        holder = Dataset.objects.filter(
                            composed_name=prospective).exclude(
                            dataset_name=pcs_name).first()
                        if holder is not None:
                            h_meta = dict(holder.metadata or {})
                            h_past = dict(h_meta.get('past_output') or {})
                            alts = list(h_past.get('alternate_paths') or [])
                            old_loc = (h_meta.get('source') or {}).get('location', '')
                            if old_loc and old_loc != epic_did and old_loc not in alts:
                                alts.append(old_loc)
                            h_meta['source'] = metadata['source']
                            h_past.update(metadata['past_output'])
                            h_past['alternate_paths'] = alts
                            h_meta['past_output'] = h_past
                            holder.metadata = h_meta
                            holder.file_count = block['file_count']
                            holder.data_size = block['data_size_bytes']
                            holder.save()
                            summary.setdefault('republications', 0)
                            summary['republications'] += 1
                            continue
                        ds = Dataset(
                            dataset_name=pcs_name, block_num=1,
                            scope='group.EIC', did=pcs_did,
                            detector_version=version,
                            detector_config=decomposed.get('detector_config', ''),
                            campaign=campaign,
                            physics_tag=row_physics_tag, evgen_tag=row_evgen_tag,
                            simu_tag=row_simu,
                            reco_tag=(r0 if stage == 'FULL' else row_reco),
                            background_tag=row_background_tag,
                            sample_name=row_sample,
                            file_count=block['file_count'],
                            data_size=block['data_size_bytes'],
                            description='',
                            metadata=metadata,
                            created_by=created_by,
                        )
                        ds.save()
                        ds_created = True
                    if not ds_created:
                        ds.file_count = block['file_count']
                        ds.data_size = block['data_size_bytes']
                        # The listing's metadata replaces the edition's, as
                        # before, except the rebind history its former names
                        # resolve from, which a repair recorded and stays.
                        rebind = (ds.metadata or {}).get('rebind')
                        ds.metadata = dict(metadata, rebind=rebind) if rebind else metadata
                        ds.campaign = campaign
                        ds.detector_version = version
                        ds.detector_config = decomposed.get('detector_config', '')
                        ds.physics_tag = row_physics_tag
                        # Discrimination fills only an empty axis; an
                        # operator-set sample or bound k tag is never clobbered.
                        if row_background_tag is not None and ds.background_tag_id is None:
                            ds.background_tag = row_background_tag
                        if row_sample and not ds.sample_name:
                            ds.sample_name = row_sample
                        if stage == 'FULL' and ds.reco_tag_id in (reco.pk, row_reco.pk):
                            ds.reco_tag = r0
                        ds.save()

                    # Unified produced-output entry (ProdTask.outputs schema);
                    # the legacy past_output block stays in Dataset.metadata
                    # only, never in task overrides.
                    outputs_entry = {
                        'did': epic_did,
                        'stage': stage,
                        'version': version,
                        'filters': metadata['past_output']['filters'],
                        'rses': [{'rse': r.get('name'),
                                  'files': r.get('files'),
                                  'total': r.get('total'),
                                  'complete': r.get('status') == 'complete'}
                                 for r in (block['rses'] or [])],
                        'file_count': block['file_count'],
                        'bytes': block['data_size_bytes'],
                        'complete': block['complete'],
                        'checked_at': _timezone.now().isoformat(),
                    }
                    task_defaults = dict(
                        description='',
                        dataset=ds,
                        prod_config=cfg,
                        campaign=campaign,
                        overrides={'outputs': [outputs_entry]},
                        created_by=created_by,
                    )
                    existing = ProdTask.objects.filter(name=pcs_name).first()
                    if existing:
                        preserve_status = existing.status != 'past_output'
                        for k, v in task_defaults.items():
                            if k == 'overrides':
                                merged = dict(existing.overrides or {})
                                merged.update(v)
                                # Re-import heals any legacy-shaped row.
                                merged.pop('past_output', None)
                                v = merged
                            setattr(existing, k, v)
                        if not preserve_status:
                            existing.status = 'past_output'
                        existing.save()
                        summary['updated'] += 1
                    else:
                        ProdTask.objects.create(name=pcs_name,
                                                status='past_output',
                                                **task_defaults)
                        summary['created'] += 1
                    campaign_files += block['file_count']
                    campaign_bytes += block['data_size_bytes']

                # Edition-keyed totals under the family campaign row; the
                # stage-keyed past_summary the views read is rebuilt as
                # the sum over editions after each pass.
                data = dict(campaign.data or {})
                editions = data.get('past_summary_editions')
                if not isinstance(editions, dict):
                    editions = {}
                per_edition = dict(editions.get(version) or {})
                per_edition[stage] = {
                    'file_count': campaign_files,
                    'data_size_bytes': campaign_bytes,
                }
                editions[version] = per_edition
                data['past_summary_editions'] = editions
                stage_rollup = {}
                for edition_totals in editions.values():
                    for st, totals in (edition_totals or {}).items():
                        agg = stage_rollup.setdefault(
                            st, {'file_count': 0, 'data_size_bytes': 0})
                        agg['file_count'] += totals.get('file_count') or 0
                        agg['data_size_bytes'] += totals.get('data_size_bytes') or 0
                data['past_summary'] = stage_rollup
                campaign.data = data
                campaign.save(update_fields=['data', 'updated_at'])
                touched_campaigns.add(campaign.pk)

    # Both stage passes are in: enforce output ownership per campaign,
    # so a FULL row's RECO co-output settles as a ref on the FULL task
    # and a full record on its stage owner.
    for campaign in Campaign.objects.filter(pk__in=touched_campaigns):
        consolidate_output_ownership(campaign)

    return summary


# ---------------------------------------------------------------------------
# JLab Rucio current-campaign snapshot
#
# Output datasets land at JLab Rucio under scope `epic`. The nightly
# epic-prod GitHub Action that generates docs/{FULL,RECO}/<v>/index.md is
# exactly this same Rucio query, dumped to markdown. We pull it directly
# so the Current tab can show 'Output: <files / size / RSEs>' on each
# task row without waiting for the upstream nightly rebuild.
#
# Credentials are the public read-only eicread/eicread account
# (matches the DISpatcher jlab-rucio MCP config). Override via env.
# ---------------------------------------------------------------------------

JLAB_RUCIO_URL      = '/'.join(['https://rucio-server.jlab.org:443'])
JLAB_RUCIO_ACCOUNT  = 'eicread'
JLAB_RUCIO_USERNAME = 'eicread'
JLAB_RUCIO_PASSWORD = 'eicread'
RUCIO_SNAPSHOT_DIR  = _os.path.join(_settings.SWF_TMP_DIR, 'rucio-snapshots')


def _rucio_timeline_path(campaign_name, *, snapshot_dir=RUCIO_SNAPSHOT_DIR):
    return _os.path.join(snapshot_dir, f'timeline-{campaign_name}.json')


def _write_json_atomic(path, value):
    tmp = f'{path}.tmp'
    with open(tmp, 'w') as f:
        _json.dump(value, f, indent=2)
    _os.replace(tmp, path)


def _jlab_rucio_auth(timeout=30):
    """userpass-auth against JLab Rucio. Returns the X-Rucio-Auth-Token."""
    import urllib.request as _ur
    import ssl as _ssl
    import os as _os
    ctx = _ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = _ssl.CERT_NONE
    url = (_os.environ.get('JLAB_RUCIO_URL') or JLAB_RUCIO_URL) + '/auth/userpass'
    req = _ur.Request(url)
    req.add_header('X-Rucio-Account',  _os.environ.get('JLAB_RUCIO_ACCOUNT',  JLAB_RUCIO_ACCOUNT))
    req.add_header('X-Rucio-Username', _os.environ.get('JLAB_RUCIO_USERNAME', JLAB_RUCIO_USERNAME))
    req.add_header('X-Rucio-Password', _os.environ.get('JLAB_RUCIO_PASSWORD', JLAB_RUCIO_PASSWORD))
    try:
        resp = _ur.urlopen(req, context=ctx, timeout=timeout)
    except Exception as e:                                        # noqa: BLE001
        # Named at the source: every caller's error line then says which
        # call failed (a read timeout here took out five chain steps on
        # 2026-09-04 under the bare "The read operation timed out").
        raise ServiceError(f'JLab Rucio auth failed: {e}') from e
    token = resp.headers['X-Rucio-Auth-Token']
    if not token:
        raise ServiceError('JLab Rucio auth returned no token')
    return token


def _jlab_rucio_get(path, token, *, timeout=60, **q):
    """GET a JLab Rucio path with the auth token; returns response text."""
    import urllib.request as _ur
    import urllib.parse as _up
    import ssl as _ssl
    import os as _os
    ctx = _ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = _ssl.CERT_NONE
    url = (_os.environ.get('JLAB_RUCIO_URL') or JLAB_RUCIO_URL) + path
    if q:
        url += '?' + _up.urlencode(q)
    req = _ur.Request(url)
    req.add_header('X-Rucio-Auth-Token', token)
    return _ur.urlopen(req, context=ctx, timeout=timeout).read().decode()


def _ndjson(text):
    """Parse a newline-delimited-JSON Rucio response (strings or dicts)."""
    import json as _json
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(_json.loads(line))
        except _json.JSONDecodeError:
            out.append(line)
    return out


def fetch_jlab_rucio_campaign(campaign_path, *, scope='epic', token=None,
                              max_workers=16):
    """Fetch the full Rucio snapshot for one campaign path (e.g. '/RECO/26.02.0').

    Returns {count, datasets:[{did, length, bytes, rse_replicas:[{rse, ...}]}, ...]}.
    Each dataset's rse_replicas mirrors what /replicas/<scope>/<name>/datasets
    returns — per-RSE found/total/state/bytes, exactly the shape the
    epic-prod nightly workflow uses to produce its index.md replica lines.

    Per-dataset metadata + replica fetches run in a ThreadPoolExecutor so a
    365-dataset campaign completes in ~5-10s instead of ~80s, keeping the
    'Update from Rucio' button under Apache's request timeout.
    """
    import json as _json
    from concurrent.futures import ThreadPoolExecutor as _Pool
    if token is None:
        token = _jlab_rucio_auth()
    names = _ndjson(_jlab_rucio_get(
        f'/dids/{scope}/dids/search', token,
        type='dataset', name=campaign_path + '/*'))

    def _one(name):
        if not isinstance(name, str):
            return None
        # /meta carries every DID column — length and bytes as before, and
        # the events count the registration doer sets.
        try:
            meta = _json.loads(_jlab_rucio_get(f'/dids/{scope}/{name}/meta', token))
        except Exception as e:                                # noqa: BLE001
            _log.warning('rucio meta %s/%s: %s', scope, name, e)
            meta = {}
        try:
            rse_records = _ndjson(
                _jlab_rucio_get(f'/replicas/{scope}/{name}/datasets', token))
        except Exception as e:                                # noqa: BLE001
            _log.warning('rucio replicas %s/%s: %s', scope, name, e)
            rse_records = []
        return {
            'did':          f'{scope}:{name}',
            'length':       meta.get('length'),
            'bytes':        meta.get('bytes'),
            'events':       meta.get('events'),
            'rse_replicas': rse_records,
        }

    with _Pool(max_workers=max_workers) as pool:
        results = list(pool.map(_one, names))
    datasets = [r for r in results if r is not None]
    return {'count': len(datasets), 'datasets': datasets}


def fetch_jlab_rucio_did(scope, name):
    """Live read of a single JLab Rucio DID for the self-hosted detail page.

    Pure read over the public eicread userpass — no agent credential, no cache;
    what it returns is true *now*. Generic over DID type: an input EVGEN dataset
    and an output RECO dataset render through this same path. Returns Rucio's
    full ``/meta`` (system + user attributes), the per-RSE dataset replicas, and
    a derived summary (type, total bytes, file count). The file list is fetched
    separately (``fetch_jlab_rucio_did_files``) — a populated RECO dataset has
    thousands of files. Raises ServiceError(404) for an unknown DID, (502) if
    JLab Rucio is unreachable. See docs/EPICPROD_DATA_LINEAGE.md."""
    import json as _json
    import urllib.error as _ue
    name = '/' + name.lstrip('/')   # Rucio names are leading-slashed; a proxy may collapse '//'
    try:
        token = _jlab_rucio_auth()
        meta = _json.loads(_jlab_rucio_get(f'/dids/{scope}/{name}/meta', token))
        replicas = [r for r in _ndjson(
            _jlab_rucio_get(f'/replicas/{scope}/{name}/datasets', token))
            if isinstance(r, dict)]
    except _ue.HTTPError as e:
        if e.code == 404:
            raise ServiceError(
                f'DID not found in JLab Rucio: {scope}:{name}', status=404)
        raise ServiceError(
            f'JLab Rucio error {e.code} for {scope}:{name}', status=502)
    except (_ue.URLError, OSError) as e:
        raise ServiceError(f'Could not reach JLab Rucio: {e}', status=502)
    # The DID record's length/bytes are often null; the replica rows carry the
    # real totals. Take the max across RSEs as the dataset total.
    def _from_replicas(key):
        vals = [r.get(key) for r in replicas if isinstance(r.get(key), int)]
        return max(vals) if vals else meta.get(key)
    return {
        'scope': scope, 'name': name, 'did': f'{scope}:{name}',
        'type': meta.get('did_type') or meta.get('type'),
        'account': meta.get('account'),
        'is_open': meta.get('is_open'),
        'availability': meta.get('availability'),
        'bytes': _from_replicas('bytes'),
        'file_count': _from_replicas('length'),
        'created_at': meta.get('created_at'),
        'updated_at': meta.get('updated_at'),
        'meta': meta,
        'replicas': replicas,
    }


def fetch_jlab_rucio_did_files(scope, name):
    """Live file list for a JLab Rucio DID (on-demand; can be thousands).

    Pure read; returns ``[{name, bytes, adler32, guid, events}, ...]``. Per-file
    PFN resolution is intentionally omitted here — the bulk ``/replicas`` call is
    too slow for a large dataset (it times out); the RSE-level replicas from
    ``fetch_jlab_rucio_did`` already answer 'where does it live'."""
    import urllib.error as _ue
    name = '/' + name.lstrip('/')
    try:
        token = _jlab_rucio_auth()
        files = [f for f in _ndjson(
            _jlab_rucio_get(f'/dids/{scope}/{name}/files', token, timeout=120))
            if isinstance(f, dict)]
    except _ue.HTTPError as e:
        if e.code == 404:
            raise ServiceError(
                f'DID not found in JLab Rucio: {scope}:{name}', status=404)
        raise ServiceError(
            f'JLab Rucio error {e.code} for {scope}:{name}', status=502)
    except (_ue.URLError, OSError) as e:
        raise ServiceError(f'Could not reach JLab Rucio: {e}', status=502)
    return files


def _jlab_rucio_post(path, token, body, *, timeout=120):
    """POST a JSON body to a JLab Rucio path with the auth token; returns
    the response text (newline-delimited JSON for listing endpoints)."""
    import urllib.request as _ur
    import ssl as _ssl
    import os as _os
    import json as _json
    ctx = _ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = _ssl.CERT_NONE
    url = (_os.environ.get('JLAB_RUCIO_URL') or JLAB_RUCIO_URL) + path
    req = _ur.Request(url, data=_json.dumps(body).encode(), method='POST')
    req.add_header('X-Rucio-Auth-Token', token)
    req.add_header('Content-Type', 'application/json')
    req.add_header('Accept', 'application/x-json-stream')
    return _ur.urlopen(req, context=ctx, timeout=timeout).read().decode()


def fetch_jlab_rucio_dataset_arrival(scope, name):
    """Per-RSE arrival of a JLab Rucio dataset from its dataset-replica
    summary: ``[{rse, length, available_length, state}, ...]``. One fast
    call stating how many of the registered files have an available
    replica on each RSE, without resolving any file."""
    import urllib.error as _ue
    name = '/' + name.lstrip('/')
    try:
        token = _jlab_rucio_auth()
        rows = [r for r in _ndjson(
            _jlab_rucio_get(f'/replicas/{scope}/{name}/datasets', token))
            if isinstance(r, dict)]
    except _ue.HTTPError as e:
        if e.code == 404:
            raise ServiceError(
                f'DID not found in JLab Rucio: {scope}:{name}', status=404)
        raise ServiceError(
            f'JLab Rucio error {e.code} for {scope}:{name}', status=502)
    except (_ue.URLError, OSError) as e:
        raise ServiceError(f'Could not reach JLab Rucio: {e}', status=502)
    return [{'rse': r.get('rse'), 'length': r.get('length'),
             'available_length': r.get('available_length'),
             'state': r.get('state')} for r in rows]


# The production disk storages, in the order a reader is sent to them.
# Tape, log storage and non-production sites hold replicas an analysis
# should not be pointed at.
ROOT_URL_RSES = ('BNL-XRD', 'EIC-XRD')


def fetch_jlab_rucio_root_urls(scope, file_names, rses=ROOT_URL_RSES):
    """{file name: (rse, root:// address)} for the names among
    ``file_names`` (file DIDs of ``scope``) with an AVAILABLE replica on
    one of ``rses``, the first of ``rses`` that holds it. A file with no
    such replica is absent: it is registered and cannot be read from the
    production disk now. Resolved by explicit file DIDs in batches, as
    ``fetch_jlab_rucio_unarrived_files`` does and for its reason."""
    import urllib.error as _ue
    from concurrent.futures import ThreadPoolExecutor
    batch = 1000
    rank = {rse: i for i, rse in enumerate(rses)}

    def _one(token, names):
        return _ndjson(_jlab_rucio_post(
            '/replicas/list', token,
            {'dids': [{'scope': scope, 'name': n} for n in names],
             'schemes': ['root'], 'rse_expression': '|'.join(rses)}))

    found = {}
    try:
        token = _jlab_rucio_auth()
        batches = [file_names[start:start + batch]
                   for start in range(0, len(file_names), batch)]
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda b: _one(token, b), batches))
    except _ue.HTTPError as e:
        raise ServiceError(f'JLab Rucio error {e.code} resolving replicas',
                           status=502)
    except (_ue.URLError, OSError) as e:
        raise ServiceError(f'Could not reach JLab Rucio: {e}', status=502)
    for rows in results:
        for r in rows:
            if not isinstance(r, dict):
                continue
            states = r.get('states') or {}
            choices = [(rank[rse], rse, pfns[0])
                       for rse, pfns in (r.get('rses') or {}).items()
                       if rse in rank and pfns
                       and states.get(rse, 'AVAILABLE') == 'AVAILABLE']
            if choices:
                _, rse, url = min(choices)
                found[r.get('name')] = (rse, url)
    return found


def fetch_jlab_rucio_unarrived_files(scope, file_names):
    """The names among ``file_names`` (file DIDs of ``scope``) with no
    AVAILABLE replica on any RSE — registered, not arrived. Resolved by
    explicit file DIDs in batches: the dataset-form replica listing takes
    Rucio a minute for a few thousand files and trips the gateway's 60 s
    limit, while the same files by DID resolve in about a second per
    thousand. A file the listing does not return has no replica row at
    all and counts as unarrived."""
    import urllib.error as _ue
    from concurrent.futures import ThreadPoolExecutor
    batch = 1000
    unarrived = set()
    seen = set()

    def _one(token, names):
        return _ndjson(_jlab_rucio_post(
            '/replicas/list', token,
            {'dids': [{'scope': scope, 'name': n} for n in names],
             'all_states': True, 'ignore_availability': True}))

    try:
        token = _jlab_rucio_auth()
        batches = [file_names[start:start + batch]
                   for start in range(0, len(file_names), batch)]
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda b: _one(token, b), batches))
        for rows in results:
            for r in rows:
                if not isinstance(r, dict):
                    continue
                seen.add(r.get('name'))
                states = r.get('states') or {}
                if not any(v == 'AVAILABLE' for v in states.values()):
                    unarrived.add(r.get('name'))
    except _ue.HTTPError as e:
        raise ServiceError(
            f'JLab Rucio error {e.code} listing file replicas', status=502)
    except (_ue.URLError, OSError) as e:
        raise ServiceError(f'Could not reach JLab Rucio: {e}', status=502)
    unarrived.update(n for n in file_names if n not in seen)
    return unarrived


def _request_input_tail(ds_path):
    """Return the comparable tail of an EVGEN input location.

    /cache/eic/EPIC/EVGEN/<TAIL>     ->  '<TAIL>'  (lower-cased): the CSV
    /volatile/eic/EPIC/EVGEN/<TAIL>      import's form, the door path, under
                                         either door prefix.
    EVGEN/<TAIL> or /EVGEN/<TAIL>    ->  '<TAIL>': the ingest's form, the
    dataset definition's EVGEN path (PCS_INGEST.md).
    anything else                    ->  '' (no match)
    """
    tail = evgen_tail(ds_path)
    if tail is None:
        head, _, rest = str(ds_path or '').strip('/').partition('/')
        tail = rest if head == 'EVGEN' else ''
    return tail.lower()


def _did_path_tail(did):
    """Drop scope + /STAGE/<v>/<detector>/ and return the rest, lower-cased.

    epic:/RECO/26.02.0/epic_craterlake/DDIS/rapgap3.../noRad/ep/10x100/q2_1to10
        -> 'ddis/rapgap3.../norad/ep/10x100/q2_1to10'
    """
    name = did.split(':', 1)[-1].lstrip('/')
    parts = name.split('/')
    if len(parts) <= 3:
        return ''
    return '/'.join(parts[3:]).lower()


def _aggregate_rucio_match(matches):
    """Per-stage rollup over a list of matched dataset records.

    Rucio's /dids/<scope>/<name> endpoint returns length/bytes as null
    for these datasets; the canonical file count and byte size live on
    each RSE replica record (they all carry the same value since RSEs
    hold replicas of the same data). Take the max across RSEs.
    """
    by_stage = {}
    for m in matches:
        st = by_stage.setdefault(m['stage'], {
            'count': 0, 'files': 0, 'bytes': 0,
            'rses': {}, 'incomplete': 0,
        })
        st['count'] += 1
        ds_files = m.get('length') or 0
        ds_bytes = m.get('bytes')  or 0
        complete = True
        for r in m.get('rse_replicas', []):
            rse = r.get('rse')
            if not rse:
                continue
            ds_files = max(ds_files, r.get('length') or 0)
            ds_bytes = max(ds_bytes, r.get('bytes')  or 0)
            st['rses'].setdefault(rse, {'complete': 0, 'incomplete': 0})
            if r.get('available_length') == r.get('length') and r.get('length'):
                st['rses'][rse]['complete'] += 1
            else:
                st['rses'][rse]['incomplete'] += 1
                complete = False
        st['files'] += ds_files
        st['bytes'] += ds_bytes
        if not complete:
            st['incomplete'] += 1
    return by_stage


def _did_version(did):
    """Release version segment of a produced DID.

    ``epic:/RECO/26.04.1/epic_craterlake/...`` -> ``26.04.1`` (segment after
    the stage). Empty string if it can't be parsed.
    """
    name = (did or '').split(':', 1)[-1]
    parts = [p for p in name.split('/') if p]   # [stage, version, ...]
    return parts[1] if len(parts) > 1 else ''


def _rucio_match_to_output(m, checked_at=None):
    """Convert one produced Rucio dataset record into a unified ``outputs``
    entry (one per dataset, lifecycle-neutral) — see EPICPROD_DATA_LINEAGE.md.

    File count / byte size are taken as the max across RSE replicas (Rucio
    reports them per replica, identical across RSEs), matching
    ``_aggregate_rucio_match``.
    """
    did = m.get('did', '')
    files = m.get('length') or 0
    bytes_ = m.get('bytes') or 0
    rses = []
    complete = True
    for r in m.get('rse_replicas', []) or []:
        rse = r.get('rse')
        if not rse:
            continue
        total = r.get('length') or 0
        avail = r.get('available_length') or 0
        files = max(files, total)
        bytes_ = max(bytes_, r.get('bytes') or 0)
        rse_complete = bool(total) and avail == total
        complete = complete and rse_complete
        rses.append({'rse': rse, 'files': avail, 'total': total,
                     'complete': rse_complete})
    entry = {
        'did':        did,
        'stage':      m.get('stage', ''),
        'version':    _did_version(did),
        'filters':    _extract_past_filters(did),
        'rses':       rses,
        'file_count': files,
        'bytes':      bytes_,
        'complete':   complete if rses else False,
    }
    if checked_at:
        entry['checked_at'] = checked_at
    return entry


def _index_snapshot_by_tail(snapshot):
    """Pre-index a snapshot for fast tail-prefix lookup.

    Returns a list of (tail, dataset_record_with_stage) tuples sorted by
    tail length DESC, so the most-specific tails are tried first.
    """
    idx = []
    for cpath, info in snapshot.get('campaigns', {}).items():
        # cpath = '/RECO/26.02.0' or '/FULL/26.02.0'
        cp_parts = cpath.strip('/').split('/')
        stage = cp_parts[0] if cp_parts else ''
        for d in info.get('datasets', []):
            tail = _did_path_tail(d.get('did', ''))
            if not tail:
                continue
            idx.append((tail, {**d, 'stage': stage}))
    return idx


_Q2_MIN_RE   = _re.compile(r'^minQ2=([\d.]+)$', _re.I)
_Q2_RANGE_RE = _re.compile(r'^q2_([\d.]+(?:e\d+)?)(?:to|_)([\d.]+(?:e\d+)?)$', _re.I)
_Q2_POINT_RE = _re.compile(r'^q2_([\d.]+(?:e\d+)?)$', _re.I)


def _q2_range(s):
    """Convert a Q² label into a (lo, hi) numeric range.

    'minQ2=1'    -> (1, inf)
    'q2_1to10'   -> (1, 10)
    'q2_20_35'   -> (20, 35)   (the underscore spelling, as in DEMP paths)
    'q2_20'      -> (20, 20)
    anything else / empty -> None
    """
    if not s:
        return None
    m = _Q2_MIN_RE.match(s)
    if m:
        return (float(m.group(1)), float('inf'))
    m = _Q2_RANGE_RE.match(s)
    if m:
        return (float(m.group(1)), float(m.group(2)))
    m = _Q2_POINT_RE.match(s)
    if m:
        v = float(m.group(1))
        return (v, v)
    return None


def _q2_overlap(req_q2, did_q2):
    """True if request and DID Q² labels could plausibly intersect."""
    if not req_q2 or not did_q2:
        return True   # absent on either side: don't block the match
    a = _q2_range(req_q2)
    b = _q2_range(did_q2)
    if a is None or b is None:
        return req_q2 == did_q2  # exact string fallback
    return a[0] <= b[1] and b[0] <= a[1]


def _filter_match(req, did):
    """True if a request's filter fields match an output DID's.

    Matches on the semantic axes shared by both schemas (detector,
    beam, physics, Q²) rather than on path strings — the output DID
    carries extra segments (generator, radiation, charge) and a
    different Q² spelling that defeat string matching. See
    project-pcs-request-vs-output-paths.
    """
    for k in ('detector', 'beam', 'physics'):
        rv, dv = req.get(k), did.get(k)
        if rv and dv and rv != dv:
            return False
        if rv and not dv:
            return False
    if not _q2_overlap(req.get('q2'), did.get('q2')):
        return False
    # Species/energy only meaningful for SINGLE-physics paths; require
    # both sides to agree when both populated.
    for k in ('species', 'energy'):
        rv, dv = req.get(k), did.get(k)
        if rv and dv and rv != dv:
            return False
    return True


def _did_tail_segments(did_tail):
    return did_tail.split('/') if did_tail else []


def _path_aligned_match(did_segs, req_segs):
    """Is `req_segs` a contiguous subsequence of `did_segs`?

    Rucio output paths often carry a background-mixing chain prefix
    (e.g. Bkg_Exact1S_2us/GoldCt/5um/) AND a Q²-bin suffix that the
    CSV input tail doesn't carry. Subsequence matching handles both.
    """
    if not req_segs or len(req_segs) > len(did_segs):
        return False
    n = len(req_segs)
    for i in range(len(did_segs) - n + 1):
        if did_segs[i:i + n] == req_segs:
            return True
    return False


def precreated_output_owners(campaign):
    """did -> owning ProdTask name for the datasets PCS itself created at
    submission (the submit doer's record on the PanDA attempt,
    ``PandaTasks.metadata.output_datasets``). The record of creation is
    the authoritative attribution of a produced dataset, ahead of any
    physics derived from its path; the newest attempt wins."""
    owners = {}
    rows = (PandaTasks.objects
            .filter(prod_task__campaign=campaign,
                    metadata__has_key='output_datasets')
            .order_by('pk')
            .values_list('prod_task__name', 'metadata'))
    for name, meta in rows:
        for entry in (meta or {}).get('output_datasets') or []:
            did = (entry or {}).get('dataset') or ''
            if did:
                owners[did] = name
    return owners


def production_sample_output_key(did):
    """(version, detector config, leading segment) of a produced DID,
    ``epic:/<STAGE>/<version>/<config>/<segment>/...``, or None for a
    name too short to carry one. A production sample writes under its
    own discriminator, ``<STAGE>/<version>/<config>/<sample>/[tryN/]...``
    (``production_sample_prefix``), so the leading segment names it."""
    rest = str(did or '').split(':', 1)[-1]
    segs = [s for s in rest.split('/') if s]
    if len(segs) < 5:
        return None
    return (segs[1], segs[2], segs[3])


def production_sample_owners(campaign):
    """(version, detector config, sample) -> owning ProdTask name for the
    campaign's production samples (``pcs.production_samples.compose``),
    keyed as ``production_sample_output_key`` keys a DID. Their path
    carries the sample's own physics, so the filters would hand every
    try of a sample to every task of the same species and energy; the
    sample's prefix attributes them instead, whichever try has a
    submission record (``precreated_output_owners``).

    The sample is read from the task's ``production_sample_prefix``, the
    setting that puts its outputs under the prefix (``output_prefix``),
    not from the edition's ``production_sample`` record: a trial of a
    sample carries a copy of that record and writes under its own trial
    root (``pcs.trials``), so it owns nothing under the sample's prefix.

    A sample marked as a test (``scripts/mark-test-sample.py``) is out of
    the campaign, and its datasets are still in the campaign's Rucio
    listing: it stays their owner, by the campaign its test record
    names, so they go to no task of the plan."""
    owners = {}
    rows = (ProdTask.objects
            .filter(overrides__has_key='production_sample_prefix')
            .order_by('pk')
            .values_list('name', 'campaign_id', 'dataset__detector_version',
                         'dataset__detector_config', 'overrides',
                         'dataset__metadata'))
    for name, campaign_id, version, config, overrides, metadata in rows:
        if campaign_id != campaign.pk:
            test = ((metadata or {}).get('production_sample') or {}).get('test') or {}
            marked_out_of = [c.strip() for c in str(test.get('campaign') or '').split(',')]
            if campaign_id is not None or campaign.name not in marked_out_of:
                continue
        sample = str((overrides or {}).get('production_sample_prefix')
                     or '').strip('/')
        if sample and version and config:
            owners[(version, config, sample)] = name
    return owners


def production_sample_owner(did, owners):
    """The production-sample task that owns ``did`` under ``owners``
    (``production_sample_owners``), or ''."""
    key = production_sample_output_key(did)
    return owners.get(key, '') if key else ''


def _output_owner_names(campaign):
    """did -> owning ProdTask name for one campaign.

    The dataset row registered at a DID (``metadata.source.location``)
    is the catalog's record of that physical output; its identity task
    owns the full ``outputs`` entry, and every other task that matches
    the DID carries a light ``output_refs`` entry instead
    (EPICPROD_DATA_LINEAGE.md § Output ownership). When several rows
    register the same DID (the past ingest lists a RECO co-output under
    both stage sections), a working edition outranks a past row, and a
    stage-matching row outranks a cross-stage one. A dataset under a
    production sample's prefix is that sample's (``production_sample_owners``),
    after the submission record and ahead of any registered row.
    """
    candidates = {}
    for ds in Dataset.objects.filter(campaign=campaign).only(
            'metadata', 'composed_name', 'dataset_name'):
        meta = ds.metadata or {}
        loc = (meta.get('source') or {}).get('location', '')
        if not loc:
            continue
        stage = str(meta.get('stage')
                    or (meta.get('past_output') or {}).get('stage')
                    or '').upper()
        candidates.setdefault(loc, []).append(
            (ds.pk, ds.composed_name or ds.dataset_name, stage))
    # The task bound to the registered dataset row itself is the primary
    # resolution; the composed identity is only a fallback — FULL/RECO
    # sibling rows share one composed identity, so resolving through it
    # loses the stage distinction.
    task_by_dataset = {}
    task_by_composed = {}
    rows = (ProdTask.objects
            .filter(campaign=campaign)
            .order_by('pk')
            .values_list('dataset_id', 'dataset__composed_name',
                         'name', 'status'))
    for dataset_id, composed, name, status in rows:
        current = task_by_dataset.get(dataset_id)
        if current is None or (current[1] == 'past_output'
                               and status != 'past_output'):
            task_by_dataset[dataset_id] = (name, status)
        current = task_by_composed.get(composed)
        if current is None or (current[1] == 'past_output'
                               and status != 'past_output'):
            task_by_composed[composed] = (name, status)
    owners = precreated_output_owners(campaign)
    samples = production_sample_owners(campaign)
    for loc, lst in candidates.items():
        if loc in owners:
            continue
        # A production sample's prefix outranks a row registered at the
        # location: the past import registers a row at a sample's output
        # it could not attribute, and that row is not the sample's record.
        sample_owner = production_sample_owner(loc, samples)
        if sample_owner:
            owners[loc] = sample_owner
            continue
        match = _re.match(r'^[^:]*:/([A-Za-z]+)/', loc)
        did_stage = match.group(1).upper() if match else ''

        def resolve(item):
            ds_pk, composed, _stage = item
            return task_by_dataset.get(ds_pk) or task_by_composed.get(composed)

        def rank(item):
            _ds_pk, _composed, stage = item
            resolved = resolve(item)
            working = resolved is not None and resolved[1] != 'past_output'
            stage_ok = bool(did_stage) and stage == did_stage
            return (0 if working else 1, 0 if stage_ok else 1)

        for item in sorted(lst, key=rank):
            resolved = resolve(item)
            if resolved:
                owners[loc] = resolved[0]
                break
    return owners


def _output_ref_list(existing, entry, owner):
    refs = [r for r in (existing or []) if r.get('did') != entry.get('did')]
    refs.append(_output_ref(entry, owner))
    return refs


def consolidate_output_ownership(campaign):
    """Enforce "edition owns; others reference" across one campaign's
    recorded outputs (EPICPROD_DATA_LINEAGE.md § Output ownership).

    Idempotent. The owner keeps (or receives) the newest record per DID;
    every other holder's full copy becomes a light ref. Writers call
    this after bulk output writes; the one-off fan-out migration is the
    same call across all campaigns.
    """
    owner_names = _output_owner_names(campaign)
    samples = production_sample_owners(campaign)
    tasks = list(ProdTask.objects.filter(campaign=campaign))
    by_name = {t.name: t for t in tasks}
    newest = {}
    for task in tasks:
        for entry in (task.overrides or {}).get('outputs') or []:
            did = entry.get('did') or ''
            if not did:
                continue
            current = newest.get(did)
            if current is None or (str(entry.get('checked_at') or '')
                                   > str(current.get('checked_at') or '')):
                newest[did] = entry
    moved = 0
    dirty = set()
    for task in tasks:
        overrides = dict(task.overrides or {})
        outputs = overrides.get('outputs') or []
        refs = list(overrides.get('output_refs') or [])
        kept = []
        changed = False
        for entry in outputs:
            did = entry.get('did') or ''
            owner = (owner_names.get(did) or production_sample_owner(did, samples)
                     or task.name)
            if owner == task.name:
                kept.append(entry)
                continue
            refs = _output_ref_list(refs, entry, owner)
            changed = True
            moved += 1
            owner_task = by_name.get(owner)
            if owner_task is not None:
                owner_overrides = dict(owner_task.overrides or {})
                owner_outputs = [o for o in owner_overrides.get('outputs') or []
                                 if o.get('did') != did]
                owner_outputs.append(newest.get(did, entry))
                owner_overrides['outputs'] = owner_outputs
                owner_task.overrides = owner_overrides
                dirty.add(owner)
        if changed:
            overrides['outputs'] = kept
            overrides['output_refs'] = refs
            task.overrides = overrides
            dirty.add(task.name)
    for name in dirty:
        by_name[name].save(update_fields=['overrides', 'updated_at'])
    return {'campaign': campaign.name, 'moved_to_refs': moved,
            'tasks_touched': len(dirty)}


def _output_ref(entry, owner):
    return {'did': entry.get('did', ''), 'stage': entry.get('stage', ''),
            'owner': owner, 'checked_at': entry.get('checked_at', '')}


def match_requests_to_rucio_snapshot(snapshot, *, campaign):
    """For every ProdTask in `campaign` whose CSV input has a usable tail,
    stash an `overrides['csv_import']['output']` rollup of matching Rucio
    datasets. A Rucio dataset matches when its DID-name tail
    (after /STAGE/<v>/<detector>/) contains the request input tail as a
    contiguous, path-aligned segment sequence — so BG-mixing prefixes
    and Q²-bin suffixes in the output don't break the match.

    Also stashes the unmatched Rucio datasets on
    ``campaign.data['rucio_unmatched']`` so the catalog view can surface
    them as synthetic table rows (unmatched output popping up).
    """
    # Precompute (rec, did_filters) so the matcher loop is O(req * did).
    idx = _index_snapshot_by_tail(snapshot)
    checked_at = snapshot.get('fetched_at')
    idx_filtered = [(rec, _extract_past_filters(rec['did']))
                    for _tail, rec in idx]
    qs = ProdTask.objects.filter(campaign=campaign).select_related('dataset')
    summary = {'tasks_seen': 0, 'tasks_matched': 0, 'tasks_unmatched': 0}
    matched_dids = set()
    owner_names = _output_owner_names(campaign)
    # A dataset PCS created at submission is its task's output on the
    # strength of that record (precreated_output_owners), whatever the
    # task's filters say: a composer-made task carries no ingest filters.
    idx_by_did = {rec['did']: rec for _tail, rec in idx}
    precreated_recs = {}
    for did, name in precreated_output_owners(campaign).items():
        rec = idx_by_did.get(did)
        if rec is not None:
            precreated_recs.setdefault(name, []).append(rec)
    # A dataset under a production sample's prefix is that sample's
    # output, every try of it: it goes to the sample and is left out of
    # the filter match, which would hand it to every task of the same
    # species and energy whatever its angle.
    samples = production_sample_owners(campaign)
    sample_dids = set()
    for did, rec in idx_by_did.items():
        name = production_sample_owner(did, samples)
        if name:
            sample_dids.add(did)
            if all(m['did'] != did for m in precreated_recs.get(name, [])):
                precreated_recs.setdefault(name, []).append(rec)
    idx_filtered = [(rec, f) for rec, f in idx_filtered
                    if rec['did'] not in sample_dids]
    # A sample marked as a test is no task of the campaign, so the loop
    # below never reaches it: its datasets are owned all the same, and
    # are not listed as unmatched output.
    matched_dids.update(sample_dids)
    for t in qs:
        summary['tasks_seen'] += 1
        # Prefer the persisted csv_import.filters block (already extracted
        # at ingest time) and fall back to a fresh extract from the CSV
        # input path for ProdTasks that predate the filter ingest.
        req_filters = ((t.overrides or {}).get('csv_import') or {}).get('filters') or {}
        if not req_filters:
            ds_path = (t.dataset.metadata or {}).get('source', {}).get('location', '') \
                if (t.dataset.metadata or {}) else ''
            req_filters = _extract_csv_filters(ds_path, t.dataset.detector_config) \
                if ds_path else {}
        matches = list(precreated_recs.get(t.name, []))
        seen = {m['did'] for m in matches}
        if req_filters and any(req_filters.get(k) for k in ('beam', 'physics')):
            for rec, did_filters in idx_filtered:
                if rec['did'] not in seen and _filter_match(req_filters, did_filters):
                    matches.append(rec)
        for m in matches:
            matched_dids.add(m['did'])
        overrides = dict(t.overrides or {})
        # Edition owns; others reference: the full record goes only to
        # the DID's owning task, every other match keeps a light ref.
        own_entries, ref_entries = [], []
        for m in matches:
            entry = _rucio_match_to_output(m, checked_at)
            owner = owner_names.get(entry['did'], '')
            if owner and owner != t.name:
                ref_entries.append(_output_ref(entry, owner))
            else:
                own_entries.append(entry)
        overrides['outputs'] = own_entries
        overrides['output_refs'] = ref_entries
        # Drop the superseded aggregate if present — outputs is now the home.
        cv = overrides.get('csv_import')
        if isinstance(cv, dict) and 'output' in cv:
            cv = dict(cv)
            cv.pop('output', None)
            overrides['csv_import'] = cv
        t.overrides = overrides
        t.save(update_fields=['overrides', 'updated_at'])
        if matches:
            summary['tasks_matched'] += 1
        else:
            summary['tasks_unmatched'] += 1

    # Unmatched Rucio datasets: in the snapshot but no request matched.
    # Light-weight records — just the fields the catalog row needs.
    unmatched = []
    for cpath, info in (snapshot.get('campaigns') or {}).items():
        cp_parts = cpath.strip('/').split('/')
        stage = cp_parts[0] if cp_parts else ''
        for d in info.get('datasets') or []:
            did = d.get('did', '')
            if did and did not in matched_dids:
                # Aggregate to a single-stage rollup of the SAME shape used
                # for matched-request output so the template can reuse the
                # output-line rendering.
                rollup = _aggregate_rucio_match([{**d, 'stage': stage}])
                files = sum(s['files'] for s in rollup.values())
                bytes_ = sum(s['bytes'] for s in rollup.values())
                any_incomplete = any(s.get('incomplete', 0) for s in rollup.values())
                unmatched.append({
                    'did':        did,
                    'stage':      stage,
                    'files':      files,
                    'bytes':      bytes_,
                    'rse_names':  sorted({r.get('rse', '') for r in d.get('rse_replicas', []) if r.get('rse')}),
                    'by_stage':   rollup,
                    'incomplete': any_incomplete,
                    'filters':    _extract_past_filters(did),
                })
    campaign.data = {**(campaign.data or {}), 'rucio_unmatched': unmatched}
    summary['ownership'] = consolidate_output_ownership(campaign)
    campaign.save(update_fields=['data', 'updated_at'])
    summary['rucio_unmatched'] = len(unmatched)
    return summary


def migrate_outputs_schema(*, apply=False):
    """One-time migration onto the unified ``ProdTask.overrides['outputs']``
    schema — one entry per produced Rucio dataset, lifecycle-neutral
    (EPICPROD_DATA_LINEAGE.md).

    - ``past_output`` tasks: reshape ``overrides['past_output']`` + the
      Dataset's Rucio DID/counts into one ``outputs`` entry; drop the
      ``past_output`` key.
    - tasks carrying the old ``csv_import.output`` rollup: drop that aggregate
      (explicit DIDs are re-populated by the next Rucio match).

    ``apply=False`` (default) is a dry run — counts only, no writes. Per-task
    errors are collected, never swallowed.
    """
    summary = {'seen': 0, 'past_migrated': 0, 'aggregate_dropped': 0,
               'errors': []}
    for t in ProdTask.objects.select_related('dataset').iterator():
        try:
            ov = dict(t.overrides or {})
            changed = False
            po = ov.get('past_output')
            if po and not ov.get('outputs'):
                md = (t.dataset.metadata or {}) if t.dataset else {}
                did = (md.get('source') or {}).get('location', '') if md else ''
                rses = [{'rse': r.get('name'), 'files': r.get('files'),
                         'total': r.get('total'),
                         'complete': r.get('status') == 'complete'}
                        for r in (po.get('rses') or [])]
                ov['outputs'] = [{
                    'did':        did,
                    'stage':      po.get('stage', ''),
                    'version':    po.get('version', ''),
                    'filters':    po.get('filters', {}),
                    'rses':       rses,
                    'file_count': t.dataset.file_count if t.dataset else 0,
                    'bytes':      t.dataset.data_size if t.dataset else 0,
                    'complete':   po.get('complete', True),
                }]
                summary['past_migrated'] += 1
                changed = True
            if 'past_output' in ov:
                ov.pop('past_output', None)
                changed = True
            cv = ov.get('csv_import')
            if isinstance(cv, dict) and 'output' in cv:
                cv = dict(cv)
                cv.pop('output', None)
                ov['csv_import'] = cv
                summary['aggregate_dropped'] += 1
                changed = True
            summary['seen'] += 1
            if changed and apply:
                t.overrides = ov
                t.save(update_fields=['overrides', 'updated_at'])
        except Exception as e:                                # noqa: BLE001
            summary['errors'].append(f'{t.name}: {e}')
    return summary


PROPAGATION_STATES = ('continue', 'hold', 'final')


def dataset_propagation_set(composed_names, state, comment, *, replaced_by='',
                            clear_replaced_by=False, changed_by='',
                            filter_state='', origin=None):
    """Set the cross-campaign propagation disposition on dataset editions.

    One call = one operator action, single or bulk. Every named composed
    identity gets the state (and the optional ``replaced_by`` successor
    reference), with one append-only history entry recorded on the
    identity's head row — deterministically the first by (block, pk), since
    past-campaign identities carry several physical rows on one block —
    under ``metadata['propagation']['history']``;
    state, previous, comment (required: the why and its source travel
    together), changed_by, changed_at. The ``propagation`` column mirrors
    the newest entry on every block row.

    ``replaced_by`` semantics: an empty value leaves the successor
    reference untouched; ``clear_replaced_by=True`` blanks it explicitly
    (the two are mutually exclusive). Whenever the reference is touched,
    the history entry records ``replaced_by`` (the new value, '' on a
    clear) and — when it changed — ``previous_replaced_by``, so every flip
    is unwindable from its own history entry.

    Exactly one ``dataset_propagation_set`` action-stream event is logged
    per call, carrying the changed count, the comment, and the selecting
    filter — never one event per dataset. The comment is remembered as the
    caller's next default (UserPreference ``propagation_last_comment``).

    Unknown names and no-op flips are counted and returned, never silently
    dropped. Raises ServiceError on an invalid state or an empty comment.

    ``origin`` marks an AI-proposed change approved by a human
    (AI_PROPOSALS.md): a dict with ``proposer``, ``scan_version``,
    ``batch_id``, ``proposed_at``. It is stamped on both the history entry
    and the action-stream event (``origin: ai_proposal``), so AI-originated
    mutations stay distinguishable from purely human ones.
    """
    from monitor_app.epicprod_logging import log_epicprod_action
    from monitor_app.models import UserPreference

    state = (state or '').strip()
    comment = (comment or '').strip()
    replaced_by = (replaced_by or '').strip()
    names = [n.strip() for n in (composed_names or []) if n and n.strip()]
    if state not in PROPAGATION_STATES:
        raise ServiceError(
            f'propagation state must be one of '
            f'{", ".join(PROPAGATION_STATES)}; got {state!r}')
    if not comment:
        raise ServiceError('comment is required on every propagation change')
    if not names:
        raise ServiceError('no dataset names supplied')
    if replaced_by and clear_replaced_by:
        raise ServiceError(
            'replaced_by and clear_replaced_by are mutually exclusive')

    changed, unchanged, unknown = [], [], []
    now = _timezone.now().isoformat()
    with transaction.atomic():
        for name in names:
            rows = list(Dataset.objects
                        .filter(composed_name=name)
                        .order_by('block_num', 'pk'))
            if not rows:
                unknown.append(name)
                continue
            head = rows[0]
            if (head.propagation == state
                    and (not replaced_by or head.replaced_by == replaced_by)
                    and not (clear_replaced_by and head.replaced_by)):
                unchanged.append(name)
                continue
            entry = {
                'state': state,
                'previous': head.propagation,
                'comment': comment,
                'changed_by': changed_by or '',
                'changed_at': now,
            }
            if replaced_by or clear_replaced_by:
                entry['replaced_by'] = replaced_by
                if head.replaced_by != replaced_by:
                    entry['previous_replaced_by'] = head.replaced_by
            if origin:
                entry['origin'] = str(origin.get('kind') or 'ai_proposal')
                if origin.get('proposer'):
                    entry['proposer'] = str(origin.get('proposer'))
                if origin.get('undo_of'):
                    entry['undo_of'] = origin['undo_of']
            metadata = dict(head.metadata or {})
            propagation_block = dict(metadata.get('propagation') or {})
            history = list(propagation_block.get('history') or [])
            history.append(entry)
            propagation_block['history'] = history
            metadata['propagation'] = propagation_block
            head.metadata = metadata
            for row in rows:
                row.propagation = state
                if replaced_by:
                    row.replaced_by = replaced_by
                elif clear_replaced_by:
                    row.replaced_by = ''
            head.save(update_fields=['propagation', 'replaced_by', 'metadata'])
            for row in rows[1:]:
                row.save(update_fields=['propagation', 'replaced_by'])
            changed.append(name)

    if changed_by:
        UserPreference.set_pref(changed_by, 'propagation_last_comment', comment)

    extra = {'changed': len(changed), 'unchanged': len(unchanged),
             'unknown': len(unknown), 'state': state, 'comment': comment}
    if replaced_by:
        extra['replaced_by'] = replaced_by
    if clear_replaced_by:
        extra['replaced_by_cleared'] = True
    if filter_state:
        extra['filter'] = filter_state
    if origin:
        extra['origin'] = str(origin.get('kind') or 'ai_proposal')
        if origin.get('proposer'):
            extra['proposer'] = str(origin['proposer'])
        if origin.get('scan_version') is not None:
            extra['proposal_scan_version'] = origin.get('scan_version')
        if origin.get('batch_id'):
            extra['proposal_batch_id'] = str(origin['batch_id'])
        if origin.get('proposed_at'):
            extra['proposed_at'] = str(origin['proposed_at'])
        if origin.get('undo_of'):
            extra['undo_of'] = origin['undo_of']
    log_id = log_epicprod_action(
        'web', 'dataset_propagation_set',
        subject_type='dataset' if len(changed) == 1 else '',
        subject_key=changed[0] if len(changed) == 1 else '',
        username=changed_by,
        sublevel='normal', live_default=True,
        message=(f'propagation -> {state} on {len(changed)} dataset(s): '
                 f'{comment}'),
        **extra,
    )
    return {'changed': changed, 'unchanged': unchanged, 'unknown': unknown,
            'state': state, 'log_id': log_id}


EXPECTED_EVENTS_SOURCES = ('included', 'requested', 'derived')


def dataset_expected_events_set(entries, comment, *, changed_by='',
                                origin=None):
    """Set campaign-included expected events on dataset editions.

    One call = one operator action, single or bulk. Values differ per
    dataset (unlike propagation's one state), so the unit is an entry
    list: each entry is ``{'name': <composed identity>,
    'expected_events': <non-negative int> or None, 'source': 'included'
    | 'requested' | 'derived'}``. ``expected_events: None`` clears the
    target (source must then be empty). One append-only history entry
    lands on the identity's head row — first by (block, pk) — under
    ``metadata['expected_events']['history']``: value, previous, source,
    previous_source when it changed, comment (optional), changed_by,
    changed_at. The columns mirror the newest entry on every block row.

    Exactly one ``dataset_expected_events_set`` action-stream event is
    logged per call, carrying the changed count and the comment — never
    one event per dataset. Unknown names and no-op sets are counted and
    returned, never silently dropped. Raises ServiceError on an invalid
    source, a negative value, or malformed entries.

    ``origin`` marks an AI-proposed change approved by a human, as in
    ``dataset_propagation_set``.
    """
    from monitor_app.epicprod_logging import log_epicprod_action
    from monitor_app.models import UserPreference

    # The comment is optional (2026-09-10); an empty one is recorded empty.
    comment = (comment or '').strip()
    if not entries:
        raise ServiceError('no entries supplied')
    cleaned = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise ServiceError('each entry must be an object')
        name = str(entry.get('name') or '').strip()
        if not name:
            raise ServiceError('each entry needs a dataset name')
        value = entry.get('expected_events')
        source = str(entry.get('source') or '').strip()
        if value is None:
            if source:
                raise ServiceError(
                    f'{name}: a cleared target takes no source')
        else:
            try:
                value = int(value)
            except (TypeError, ValueError):
                raise ServiceError(
                    f'{name}: expected_events must be an integer')
            if value < 0:
                raise ServiceError(
                    f'{name}: expected_events must be non-negative')
            if source not in EXPECTED_EVENTS_SOURCES:
                raise ServiceError(
                    f'{name}: source must be one of '
                    f'{", ".join(EXPECTED_EVENTS_SOURCES)}; got {source!r}')
        cleaned.append((name, value, source))

    changed, unchanged, unknown = [], [], []
    now = _timezone.now().isoformat()
    with transaction.atomic():
        for name, value, source in cleaned:
            rows = list(Dataset.objects
                        .filter(composed_name=name)
                        .order_by('block_num', 'pk'))
            if not rows:
                unknown.append(name)
                continue
            head = rows[0]
            if (head.expected_events == value
                    and head.expected_events_source == source):
                unchanged.append(name)
                continue
            entry = {
                'expected_events': value,
                'previous': head.expected_events,
                'source': source,
                'comment': comment,
                'changed_by': changed_by or '',
                'changed_at': now,
            }
            if head.expected_events_source != source:
                entry['previous_source'] = head.expected_events_source
            if origin:
                entry['origin'] = str(origin.get('kind') or 'ai_proposal')
                if origin.get('proposer'):
                    entry['proposer'] = str(origin.get('proposer'))
            metadata = dict(head.metadata or {})
            block = dict(metadata.get('expected_events') or {})
            history = list(block.get('history') or [])
            history.append(entry)
            block['history'] = history
            metadata['expected_events'] = block
            head.metadata = metadata
            for row in rows:
                row.expected_events = value
                row.expected_events_source = source
            head.save(update_fields=['expected_events',
                                     'expected_events_source', 'metadata'])
            for row in rows[1:]:
                row.save(update_fields=['expected_events',
                                        'expected_events_source'])
            changed.append(name)

    if changed_by:
        UserPreference.set_pref(changed_by, 'expected_events_last_comment',
                                comment)

    extra = {'changed': len(changed), 'unchanged': len(unchanged),
             'unknown': len(unknown), 'comment': comment}
    if origin:
        extra['origin'] = str(origin.get('kind') or 'ai_proposal')
        if origin.get('proposer'):
            extra['proposer'] = str(origin['proposer'])
    log_id = log_epicprod_action(
        'web', 'dataset_expected_events_set',
        subject_type='dataset' if len(changed) == 1 else '',
        subject_key=changed[0] if len(changed) == 1 else '',
        username=changed_by,
        sublevel='normal', live_default=True,
        message=(f'expected events set on {len(changed)} dataset(s): '
                 f'{comment}'),
        **extra,
    )
    return {'changed': changed, 'unchanged': unchanged, 'unknown': unknown,
            'log_id': log_id}


REQUEST_PRIORITY_LEVELS = (1, 2, 3)


def prod_request_priority_set(pk, priority, comment='', *, changed_by=''):
    """Set one production request's priority (1 highest to 3; None or 0
    clears it), the value the campaign plan rolls up per configuration
    as the best among its anchored requests. One action-stream event per
    call, carrying the previous and new values and the comment when one
    is given. Raises ServiceError on an unknown request or a value
    outside the levels."""
    from monitor_app.epicprod_logging import log_epicprod_action

    if priority in (None, 0, '0', ''):
        value = None
    elif isinstance(priority, bool) or not isinstance(priority, int) \
            or priority not in REQUEST_PRIORITY_LEVELS:
        raise ServiceError(
            f'priority must be one of {REQUEST_PRIORITY_LEVELS} or null')
    else:
        value = priority
    try:
        req = ProdRequest.objects.get(pk=int(pk))
    except (ProdRequest.DoesNotExist, ValueError, TypeError):
        raise ServiceError(f'request {pk} not found', 404)
    previous = req.priority
    comment = (comment or '').strip()
    if previous != value:
        req.priority = value
        req.save(update_fields=['priority'])
    log_id = log_epicprod_action(
        'web', 'prod_request_priority_set',
        subject_type='prod_request', subject_key=str(req.pk),
        username=changed_by, sublevel='normal', live_default=True,
        message=(f'request {req.pk} priority {previous} -> {value}'
                 + (f': {comment}' if comment else '')),
        previous=previous, priority=value, comment=comment,
        changed=previous != value,
    )
    return {'request': req.pk, 'previous': previous, 'priority': value,
            'changed': previous != value, 'log_id': log_id}


#: A convener's review verdicts. The review is informational: nothing is
#: gated on it (Torre Wenaus, 2026-12-01).
CONVENER_VERDICTS = ('approved', 'returned')


def prod_request_convener_review(pk, verdict, comment='', *, reviewer):
    """Record a PWG convener's review of a production request: approved,
    or returned with a comment for the requester. Appended to
    ``data['convener_reviews']`` (newest last) with the reviewer's login
    and name and the time; the request's status, priority and everything
    downstream are untouched. One action-stream event. The caller has
    checked the reviewer is a convener and the request names a working
    group."""
    from django.utils import timezone
    from monitor_app.epicprod_logging import log_epicprod_action

    verdict = (verdict or '').strip().lower()
    if verdict not in CONVENER_VERDICTS:
        raise ServiceError(f'verdict must be one of {CONVENER_VERDICTS}')
    comment = (comment or '').strip()
    if verdict == 'returned' and not comment:
        raise ServiceError('Say what the requester should change.')
    if len(comment) > 2000:
        raise ServiceError('The comment must be 2000 characters or fewer.')
    try:
        req = ProdRequest.objects.get(pk=int(pk))
    except (ProdRequest.DoesNotExist, ValueError, TypeError):
        raise ServiceError(f'request {pk} not found', 404)
    from django.contrib.auth import get_user_model

    data = dict(req.data or {})
    reviews = list(data.get('convener_reviews') or [])
    # The reviewer's name as their account holds it now, kept with the
    # review (Charlotte Van Hulse, 2026-12-07: "store the name of the
    # person who approved the request").
    account = get_user_model().objects.filter(username=reviewer).first()
    name = account.get_full_name().strip() if account else ''
    entry = {'verdict': verdict, 'comment': comment, 'by': reviewer,
             'name': name, 'at': timezone.now().isoformat()}
    reviews.append(entry)
    data['convener_reviews'] = reviews
    req.data = data
    req.save(update_fields=['data'])
    log_epicprod_action(
        'web', 'prod_request_convener_review',
        subject_type='prod_request', subject_key=str(req.pk),
        username=reviewer, sublevel='normal', live_default=False,
        message=(f'request {req.pk} {verdict} by convener {review_signer(entry)}'
                 + (f': {comment}' if comment else '')),
        verdict=verdict, comment=comment)
    return {'request': req.pk, 'review': dict(entry, who=review_signer(entry)),
            'reviews': len(reviews), 'warning': request_review_warning(req)}


def prod_request_issue_set(pk, text, *, changed_by):
    """Set or clear one production request's issue: what the physics
    analysis coordinators or operations need settled before the request
    goes ahead, shown in red on the request list. A text sets or replaces
    the issue (``data['issue']``: text, by, at); an empty one clears it.
    Every change is appended to ``data['issue_history']``, a clear as an
    empty text. The issue gates nothing. One action-stream event per
    change. The caller has checked the person may set it (a coordinator
    or operations, as for priority)."""
    from django.utils import timezone
    from monitor_app.epicprod_logging import log_epicprod_action

    text = (text or '').strip()
    if len(text) > 2000:
        raise ServiceError('The issue must be 2000 characters or fewer.')
    try:
        req = ProdRequest.objects.get(pk=int(pk))
    except (ProdRequest.DoesNotExist, ValueError, TypeError):
        raise ServiceError(f'request {pk} not found', 404)
    data = dict(req.data or {})
    current = data.get('issue') if isinstance(data.get('issue'), dict) else None
    previous = (current or {}).get('text', '')
    if text == previous:
        return {'request': req.pk, 'issue': current, 'previous': previous,
                'changed': False}
    entry = {'text': text, 'by': changed_by, 'at': timezone.now().isoformat()}
    data['issue_history'] = list(data.get('issue_history') or []) + [entry]
    if text:
        data['issue'] = entry
    else:
        data.pop('issue', None)
    req.data = data
    req.save(update_fields=['data'])
    log_epicprod_action(
        'web', 'prod_request_issue_set',
        subject_type='prod_request', subject_key=str(req.pk),
        username=changed_by, sublevel='normal', live_default=False,
        message=(f'request {req.pk} issue: {text}' if text
                 else f'request {req.pk} issue cleared'),
        issue=text, previous=previous)
    return {'request': req.pk, 'issue': entry if text else None,
            'previous': previous, 'changed': True}


def prod_request_anchor_set(pk, pc_label, comment='', *, changed_by=''):
    """Bind a production request to a physics configuration after the
    fact: ``data['physics_config_anchor']`` set to the configuration's
    newest edition, the binding the composer writes when a request adopts
    an existing configuration and the CSV import writes for every row. The
    request then projects onto every edition of the configuration
    (``pc_request_projection``): the plan shows its requestor and
    priority, and the plan's priority control writes it. One
    action-stream event carrying the previous and new anchors."""
    from monitor_app.epicprod_logging import log_epicprod_action

    from .models import PhysicsConfig

    label = (pc_label or '').strip()
    if not label:
        raise ServiceError('a physics configuration label is required')
    pc = PhysicsConfig.objects.filter(label=label).first()
    if pc is None:
        raise ServiceError(f'physics configuration {label} not found', 404)
    edition = (Dataset.objects.filter(physics_config=pc)
               .order_by('-created_at', '-pk').first())
    if edition is None:
        raise ServiceError(f'{label} has no dataset edition to anchor to')
    try:
        req = ProdRequest.objects.get(pk=int(pk))
    except (ProdRequest.DoesNotExist, ValueError, TypeError):
        raise ServiceError(f'request {pk} not found', 404)
    data = dict(req.data or {})
    previous = data.get('physics_config_anchor') or ''
    anchor = edition.composed_name
    comment = (comment or '').strip()
    if previous != anchor:
        data['physics_config_anchor'] = anchor
        req.data = data
        req.save(update_fields=['data'])
    log_id = log_epicprod_action(
        'web', 'prod_request_anchor_set',
        subject_type='prod_request', subject_key=str(req.pk),
        username=changed_by, sublevel='normal', live_default=True,
        message=(f'request {req.pk} anchored to {label} ({anchor})'
                 + (f', was {previous}' if previous else '')
                 + (f': {comment}' if comment else '')),
        pc=label, anchor=anchor, previous=previous, comment=comment,
        changed=previous != anchor,
    )
    return {'request': req.pk, 'pc': label, 'anchor': anchor,
            'previous': previous, 'changed': previous != anchor, 'log_id': log_id}


def prodtask_priority_set(pk, priority, comment='', *, changed_by=''):
    """Set one production task's own priority (1 highest to 3; None or 0
    clears it). A task's own value is the first its submission reads
    (``commands.prodtask_priority_level``: task, then plan, then
    request), so it sets the priority of a configuration no request is
    anchored to: the campaign plan's priority control writes it for such
    a row. The same levels and event shape as
    ``prod_request_priority_set``."""
    from monitor_app.epicprod_logging import log_epicprod_action

    if priority in (None, 0, '0', ''):
        value = None
    elif isinstance(priority, bool) or not isinstance(priority, int) \
            or priority not in REQUEST_PRIORITY_LEVELS:
        raise ServiceError(
            f'priority must be one of {REQUEST_PRIORITY_LEVELS} or null')
    else:
        value = priority
    try:
        task = ProdTask.objects.get(pk=int(pk))
    except (ProdTask.DoesNotExist, ValueError, TypeError):
        raise ServiceError(f'task {pk} not found', 404)
    previous = task.priority
    comment = (comment or '').strip()
    if previous != value:
        task.priority = value
        task.save(update_fields=['priority'])
    log_id = log_epicprod_action(
        'web', 'prodtask_priority_set',
        subject_type='prod_task', subject_key=task.name,
        username=changed_by, sublevel='normal', live_default=True,
        message=(f'task {task.name} priority {previous} -> {value}'
                 + (f': {comment}' if comment else '')),
        previous=previous, priority=value, comment=comment,
        changed=previous != value,
    )
    return {'task': task.pk, 'name': task.name, 'previous': previous,
            'priority': value, 'changed': previous != value, 'log_id': log_id}


def questionnaire_priority_set(pk, priority, comment='', *, changed_by=''):
    """Set one questionnaire response's priority (1 highest to 3; None or
    0 clears it), kept in the response's ``data`` JSON as ``priority``
    with who set it and when. The same levels and event shape as
    ``prod_request_priority_set``. Raises ServiceError on an unknown
    response or a value outside the levels."""
    from monitor_app.epicprod_logging import log_epicprod_action

    if priority in (None, 0, '0', ''):
        value = None
    elif isinstance(priority, bool) or not isinstance(priority, int) \
            or priority not in REQUEST_PRIORITY_LEVELS:
        raise ServiceError(
            f'priority must be one of {REQUEST_PRIORITY_LEVELS} or null')
    else:
        value = priority
    try:
        row = Questionnaire.objects.get(pk=int(pk))
    except (Questionnaire.DoesNotExist, ValueError, TypeError):
        raise ServiceError(f'questionnaire {pk} not found', 404)
    data = dict(row.data or {})
    previous = data.get('priority')
    comment = (comment or '').strip()
    if previous != value:
        data['priority'] = value
        data['priority_set_by'] = changed_by or ''
        data['priority_set_at'] = _timezone.now().isoformat()
        row.data = data
        row.save(update_fields=['data', 'updated_at'])
    log_id = log_epicprod_action(
        'web', 'questionnaire_priority_set',
        subject_type='questionnaire', subject_key=str(row.pk),
        username=changed_by, sublevel='normal', live_default=True,
        message=(f'questionnaire {row.pk} priority {previous} -> {value}'
                 + (f': {comment}' if comment else '')),
        previous=previous, priority=value, comment=comment,
        changed=previous != value,
    )
    return {'questionnaire': row.pk, 'previous': previous,
            'priority': value, 'changed': previous != value,
            'log_id': log_id}


def physics_config_requestors_set(entries, comment, *, changed_by='',
                                  origin=None):
    """Set the requesting groups (PWG/DSC labels) on physics
    configurations. One call = one operator action, single or bulk;
    each entry is ``{'config': <pc label, e.g. 'pc147'>, 'requestors': [labels]}``
    (an empty list clears to Unassigned). One append-only history entry
    lands under ``metadata['requestors']['history']`` per changed
    configuration; exactly one ``physics_config_requestors_set``
    action-stream event is logged per call. Unknown keys and no-op sets
    are counted and returned. ``origin`` marks an AI-derived change as
    in ``dataset_propagation_set``."""
    from monitor_app.epicprod_logging import log_epicprod_action

    from .models import PhysicsConfig

    comment = (comment or '').strip()
    if not comment:
        raise ServiceError('comment is required on every requestors change')
    if not entries:
        raise ServiceError('no entries supplied')
    cleaned = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise ServiceError('each entry must be an object')
        key = str(entry.get('config') or '').strip()
        if not key:
            raise ServiceError('each entry needs a config key')
        raw = entry.get('requestors')
        if not isinstance(raw, list):
            raise ServiceError(f'{key}: requestors must be a list')
        labels = []
        for label in raw:
            label = str(label or '').strip()
            if not label:
                raise ServiceError(f'{key}: empty requestor label')
            if label not in labels:
                labels.append(label)
        cleaned.append((key, labels))

    changed, unchanged, unknown = [], [], []
    now = _timezone.now().isoformat()
    with transaction.atomic():
        for key, labels in cleaned:
            row = PhysicsConfig.objects.filter(label=key).first()
            if row is None:
                unknown.append(key)
                continue
            if list(row.requestors or []) == labels:
                unchanged.append(key)
                continue
            entry = {
                'requestors': labels,
                'previous': list(row.requestors or []),
                'comment': comment,
                'changed_by': changed_by or '',
                'changed_at': now,
            }
            if origin:
                entry['origin'] = str(origin.get('kind') or 'ai_proposal')
                if origin.get('proposer'):
                    entry['proposer'] = str(origin.get('proposer'))
            metadata = dict(row.metadata or {})
            block = dict(metadata.get('requestors') or {})
            history = list(block.get('history') or [])
            history.append(entry)
            block['history'] = history
            metadata['requestors'] = block
            row.requestors = labels
            row.metadata = metadata
            row.save(update_fields=['requestors', 'metadata', 'updated_at'])
            changed.append(key)

    extra = {'changed': len(changed), 'unchanged': len(unchanged),
             'unknown': len(unknown), 'comment': comment}
    if origin:
        extra['origin'] = str(origin.get('kind') or 'ai_proposal')
        if origin.get('proposer'):
            extra['proposer'] = str(origin['proposer'])
    log_id = log_epicprod_action(
        'web', 'physics_config_requestors_set',
        subject_type='physics_config' if len(changed) == 1 else '',
        subject_key=changed[0] if len(changed) == 1 else '',
        username=changed_by,
        sublevel='normal', live_default=True,
        message=(f'requestors set on {len(changed)} physics '
                 f'configuration(s): {comment}'),
        **extra,
    )
    return {'changed': changed, 'unchanged': unchanged, 'unknown': unknown,
            'log_id': log_id}


def summarize_rucio_timeline(snapshot, *, bin_hours=12):
    """Build a per-bin cumulative arrival timeline from a Rucio snapshot.

    'Arrival' = the earliest created_at across all RSE replicas of a
    dataset. Datasets without any usable timestamp are dropped. Each
    arrival lands in the nearest `bin_hours`-wide bin (default 12h,
    aligned to UTC midnight). Returns a dict suitable for Plotly:

        {'dates': ['YYYY-MM-DDTHH:00:00', ...],
         'bin_hours': 12,
         'simu': {'cum_datasets':[...], 'cum_files':[...], 'cum_bytes':[...]},
         'reco': {'cum_datasets':[...], 'cum_files':[...], 'cum_bytes':[...]}}
    """
    from email.utils import parsedate_to_datetime as _pd
    import datetime as _dt
    bin_size = _dt.timedelta(hours=bin_hours)

    def _bucket(dt):
        """Floor `dt` to the nearest `bin_hours`-bin aligned to UTC midnight."""
        midnight = dt.replace(hour=0, minute=0, second=0, microsecond=0)
        offset = (dt - midnight).total_seconds()
        return midnight + _dt.timedelta(
            seconds=(int(offset) // int(bin_size.total_seconds()))
                    * int(bin_size.total_seconds()))

    arrivals = []  # (bucket_iso, stage, files, bytes)
    for cpath, info in (snapshot.get('campaigns') or {}).items():
        cp_parts = cpath.strip('/').split('/')
        stage = cp_parts[0] if cp_parts else ''
        for d in info.get('datasets') or []:
            rses = d.get('rse_replicas') or []
            tsps = []
            files = bytes_ = 0
            for r in rses:
                ts_str = r.get('created_at')
                if ts_str:
                    try:
                        tsps.append(_pd(ts_str))
                    except Exception:                         # noqa: BLE001
                        pass
                files = max(files, r.get('length') or 0)
                bytes_ = max(bytes_, r.get('bytes')  or 0)
            if not tsps:
                continue
            arrivals.append((_bucket(min(tsps)).strftime('%Y-%m-%dT%H:%M:%S'),
                             stage, files, bytes_))
    arrivals.sort()
    if not arrivals:
        return {'dates': [], 'bin_hours': bin_hours, 'simu': {}, 'reco': {}}

    first = _dt.datetime.fromisoformat(arrivals[0][0])
    last_arr = _dt.datetime.fromisoformat(arrivals[-1][0])
    # Extend the axis to the current bin (UTC) so a quiet stretch
    # between the last arrival and now shows as a flat segment.
    # Don't go past 'now' — no empty future bins on the axis.
    last = max(last_arr, _bucket(_dt.datetime.utcnow()))
    span = last - first
    n_bins = int(span.total_seconds() // bin_size.total_seconds()) + 1
    dates = [(first + i * bin_size).strftime('%Y-%m-%dT%H:%M:%S')
             for i in range(n_bins)]
    idx = {d: i for i, d in enumerate(dates)}

    def _empty():
        return {'cum_datasets': [0]*n_bins, 'cum_files': [0]*n_bins, 'cum_bytes': [0]*n_bins}
    out = {'dates': dates, 'bin_hours': bin_hours, 'simu': _empty(), 'reco': _empty()}
    per_bin = {'FULL': _empty(), 'RECO': _empty()}
    for d, stage, files, bytes_ in arrivals:
        if stage not in per_bin or d not in idx:
            continue
        i = idx[d]
        per_bin[stage]['cum_datasets'][i] += 1
        per_bin[stage]['cum_files'][i]    += files
        per_bin[stage]['cum_bytes'][i]    += bytes_
    for stage, key in (('FULL', 'simu'), ('RECO', 'reco')):
        cd = cf = cb = 0
        for i in range(n_bins):
            cd += per_bin[stage]['cum_datasets'][i]
            cf += per_bin[stage]['cum_files'][i]
            cb += per_bin[stage]['cum_bytes'][i]
            out[key]['cum_datasets'][i] = cd
            out[key]['cum_files'][i]    = cf
            out[key]['cum_bytes'][i]    = cb
    return out


def _detect_active_releases(token=None, *, year_prefix='26.'):
    """Per-release dataset counts under epic:/RECO/<v>/ in JLab Rucio.

    Returns list of {version, count} for every <year_prefix>x.y release
    that has at least one dataset, sorted newest-first by component
    version. 'main' excluded. Trial runs that land a handful of
    datasets before real production starts are deliberately NOT
    filtered out here — the operator judges from the counts, and
    nothing is auto-promoted. Humans switch (see
    feedback-humans-switch-lifecycle).
    """
    if token is None:
        token = _jlab_rucio_auth()
    names = _ndjson(_jlab_rucio_get(
        '/dids/epic/dids/search', token, type='dataset', name='/RECO/*'))
    from collections import Counter as _Counter
    counts = _Counter()
    edition_counts = {}
    for n in names:
        if not isinstance(n, str):
            continue
        parts = n.lstrip('/').split('/')
        if len(parts) < 2:
            continue
        v = parts[1]
        if v == 'main' or not v.startswith(year_prefix):
            continue
        # Releases aggregate by campaign family; the patch editions ride
        # as detail (docs/CAMPAIGN_FAMILY.md).
        family = campaign_family(v)
        counts[family] += 1
        edition_counts.setdefault(family, _Counter())[v] += 1
    def _key(v):
        out = []
        for part in v.split('.'):
            try:
                out.append((0, int(part)))
            except ValueError:
                out.append((1, part))
        return tuple(out)
    return [{'version': v, 'count': counts[v],
             'editions': dict(edition_counts[v])}
            for v in sorted(counts, key=_key, reverse=True)]


def load_rucio_snapshot(campaign_name, *, snapshot_dir=RUCIO_SNAPSHOT_DIR):
    """Read a saved JLab Rucio snapshot. Returns None if absent."""
    import json as _json
    import os as _os
    path = _os.path.join(snapshot_dir, f'current-{campaign_name}.json')
    if not _os.path.exists(path):
        return None
    try:
        with open(path) as f:
            return _json.load(f)
    except (OSError, _json.JSONDecodeError) as e:
        _log.warning('load_rucio_snapshot %s: %s', path, e)
        return None


def load_rucio_timeline(campaign_name, *, snapshot_dir=RUCIO_SNAPSHOT_DIR):
    """Read the precomputed Rucio arrivals timeline. Returns None if absent."""
    path = _rucio_timeline_path(campaign_name, snapshot_dir=snapshot_dir)
    if not _os.path.exists(path):
        return None
    try:
        with open(path) as f:
            return _json.load(f)
    except (OSError, _json.JSONDecodeError) as e:
        _log.warning('load_rucio_timeline %s: %s', path, e)
        return None


def import_jlab_rucio_current_snapshot(*, campaign_name=None,
                                      snapshot_dir=RUCIO_SNAPSHOT_DIR,
                                      created_by='rucio_snapshot'):
    """Pull the JLab Rucio snapshot for the PCS current campaign and save
    it under the snapshot directory.

    campaign_name: '26.02.0' (or override). If None, uses the
        lifecycle='current' Campaign. Both /RECO/<v> and /FULL/<v> are
        fetched.
    snapshot_dir: writable directory. One JSON file per current campaign:
        '<snapshot_dir>/current-<campaign>.json'.
    NO-SILENT-FAILURES: every network / parse error is collected into
    summary['errors'] and surfaced to the operator.
    """
    import json as _json
    import os as _os
    import time as _time

    summary = {'campaign': '', 'paths': {}, 'errors': [], 'snapshot_path': ''}

    # If no name given, default to lifecycle='current'. Callers may pass
    # a 'last' campaign name explicitly.
    if campaign_name is None:
        current = (Campaign.objects.filter(lifecycle='current')
                   .order_by('-updated_at').first())
        if not current:
            raise ServiceError('No current Campaign defined in PCS')
        campaign_name = current.name
    summary['campaign'] = campaign_name

    _os.makedirs(snapshot_dir, exist_ok=True)
    out_path = _os.path.join(snapshot_dir, f'current-{campaign_name}.json')
    summary['snapshot_path'] = out_path

    try:
        token = _jlab_rucio_auth()
    except ServiceError:
        raise
    except Exception as e:                                    # noqa: BLE001
        raise ServiceError(f'JLab Rucio auth failed: {e}')

    snapshot = {
        'fetched_at':    _time.strftime('%Y-%m-%dT%H:%M:%S%z'),
        'scope':         'epic',
        'campaign_name': campaign_name,
        'campaigns':     {},
    }
    # A family campaign spans patch editions, each with its own Rucio
    # path (/RECO/26.07.0, /RECO/26.07.1). Enumerate the editions from
    # the catalog's recorded detector versions; a patch-level name (or a
    # family with no recorded editions) fetches its own path directly.
    editions = sorted({
        v for v in (Dataset.objects
                    .filter(campaign__name=campaign_name)
                    .values_list('detector_version', flat=True)
                    .distinct())
        if v and campaign_family(v) == campaign_name and v != campaign_name
    })
    if not editions:
        editions = [campaign_name]
    for stage in ('RECO', 'FULL'):
        for edition in editions:
            cpath = f'/{stage}/{edition}'
            try:
                snapshot['campaigns'][cpath] = fetch_jlab_rucio_campaign(
                    cpath, token=token)
                summary['paths'][cpath] = snapshot['campaigns'][cpath]['count']
            except Exception as e:                            # noqa: BLE001
                summary['errors'].append(f'{cpath}: {e}')
                snapshot['campaigns'][cpath] = {'count': 0, 'datasets': [],
                                                'error': str(e)}
                summary['paths'][cpath] = 0

    _write_json_atomic(out_path, snapshot)
    summary['file_bytes'] = _os.path.getsize(out_path)
    try:
        timeline = summarize_rucio_timeline(snapshot)
        timeline['campaign_name'] = campaign_name
        timeline['snapshot_fetched_at'] = snapshot['fetched_at']
        timeline_path = _rucio_timeline_path(campaign_name, snapshot_dir=snapshot_dir)
        _write_json_atomic(timeline_path, timeline)
        summary['timeline_path'] = timeline_path
        summary['timeline_bytes'] = _os.path.getsize(timeline_path)
    except Exception as e:                                    # noqa: BLE001
        summary['errors'].append(f'timeline summary failed: {e}')

    # Detect active 26.x releases in JLab Rucio + stash on the PCS
    # current Campaign so the catalog can surface a 'Switch current'
    # banner. AI proposes; human switches (feedback-humans-switch-
    # lifecycle).
    try:
        token = _jlab_rucio_auth()
        detected = _detect_active_releases(token=token)
    except Exception as e:                                    # noqa: BLE001
        summary['errors'].append(f'detect_active_releases: {e}')
        detected = []
    summary['detected_releases'] = detected

    # Cache the per-request Output rollup on each ProdTask in this
    # campaign so the Current tab can render it without re-reading
    # the snapshot file on every page load.
    try:
        camp = Campaign.objects.get(name=campaign_name)
        # Stash the detected-releases list on the Campaign for the
        # banner; rename / promotion is a separate operator action.
        camp.data = {**(camp.data or {}), 'detected_releases': detected}
        camp.save(update_fields=['data', 'updated_at'])
        # Match the request set to the Rucio snapshot only for the
        # 'current' campaign — the 'last' campaign has no linked
        # request rows (CSV requests are bound to current), so there's
        # nothing to roll up.
        if camp.lifecycle == 'current':
            match_summary = match_requests_to_rucio_snapshot(snapshot, campaign=camp)
            summary['match'] = match_summary
    except Campaign.DoesNotExist:
        summary['errors'].append(
            f"campaign '{campaign_name}' not in PCS - skipping match step")
    except Exception as e:                                    # noqa: BLE001
        summary['errors'].append(f'request match step failed: {e}')

    return summary


def refresh_rucio_snapshots(*, created_by='rucio_snapshot'):
    """Pull the JLab Rucio snapshot for the current (+last) PCS campaign(s) and
    rematch produced datasets onto each task's ``overrides['outputs']``.

    The work behind the catalog's "Update from Rucio" button. Slow and
    network-bound (a live JLab Rucio fetch of /RECO + /FULL plus the match over
    every task), so it runs off the web request — in the prod-ops agent's
    ``rucio_snapshot_update`` doer. Producing campaigns (fresh arrivals,
    whatever their lifecycle slot) are targeted alongside current and
    last — the producing tab's Rucio timeline comes from here. Returns
    ``{'summaries': [...], 'errors': [...]}``; errors are collected per
    campaign, never swallowed.
    """
    from pcs.views import _campaigns_with_inflow

    targets = list(Campaign.objects.filter(lifecycle__in=['current', 'last'])
                   .order_by('lifecycle'))
    seen = {camp.pk for camp in targets}
    targets += [camp for camp, _ in _campaigns_with_inflow()
                if camp.pk not in seen]
    out = {'summaries': [], 'errors': []}
    if not targets:
        out['errors'].append('No current Campaign defined in PCS')
        return out
    for camp in targets:
        try:
            out['summaries'].append(import_jlab_rucio_current_snapshot(
                campaign_name=camp.name, created_by=created_by))
        except Exception as e:                                # noqa: BLE001
            out['errors'].append(f'{camp.lifecycle} {camp.name}: {e}')
            continue
        if camp.lifecycle not in ('current', 'last'):
            # Producing campaigns reconcile firsthand from the snapshot
            # just fetched (CAMPAIGN_CONTINUUM.md; pcs/reconcile.py) —
            # current attaches outputs through the request match, last
            # keeps its CSV heritage, so neither is reconciled here.
            try:
                from .reconcile import reconcile_campaign_from_rucio
                out['summaries'].append(
                    reconcile_campaign_from_rucio(
                        camp.name, created_by=created_by))
            except Exception as e:                            # noqa: BLE001
                out['errors'].append(f'reconcile {camp.name}: {e}')
    return out


def sweep_rucio_arrivals(*, roots=('/RECO', '/SIMU'), scope='epic',
                         window_hours=None, created_by='', instance='web'):
    """Clockwork detection of new files landing in JLab Rucio — the
    arrivals sweep (EPICPROD_DATA_LINEAGE.md).

    One ``created_after`` DID query per root (the server-side filter the
    eic/firehose action uses) across ALL campaign versions, so arrivals
    into any campaign surface whatever its lifecycle slot — the mechanism
    behind the derived 'producing' status. New files are grouped by
    campaign (the path segment under the root) and by location (the
    file's parent directory); each arriving campaign's row records the
    block ``campaign.data['arrivals']`` — last_arrival_at, window, file
    counts by root, full location breakdown. Campaign names with no
    catalog row are returned and logged, never dropped: an unknown
    arrival is the first signal of a new campaign appearing.

    The window starts at the previous sweep's timestamp (PersistentState
    ``rucio_arrivals_last_swept``), so a missed run is covered by the
    next one; ``window_hours`` overrides for hand runs. One live
    ``rucio_arrivals`` action-stream event when anything arrived; a
    quiet sweep records its bookkeeping and emits nothing.
    """
    import datetime as _dt

    from monitor_app.epicprod_logging import log_epicprod_action
    from monitor_app.models import PersistentState

    now = _timezone.now()
    if window_hours:
        start_dt = now - _dt.timedelta(hours=float(window_hours))
    else:
        last = PersistentState.get_state().get('rucio_arrivals_last_swept')
        try:
            start_dt = _dt.datetime.fromisoformat(last) if last else None
        except (TypeError, ValueError):
            start_dt = None
        if start_dt is None:
            start_dt = now - _dt.timedelta(hours=24)
    # created_after is the Rucio filter (UTC, naive by API convention);
    # window_start is the stored/displayed form — zone-aware, so every
    # surface renders it Eastern like the rest of the system.
    created_after = (start_dt.astimezone(_dt.timezone.utc)
                     .strftime('%Y-%m-%dT%H:%M:%S'))
    window_start = start_dt.isoformat()

    token = _jlab_rucio_auth()
    per_campaign = {}
    total = 0
    for root in roots:
        names = _ndjson(_jlab_rucio_get(
            f'/dids/{scope}/dids/search', token,
            type='file', created_after=created_after, name=root + '/*'))
        root_key = root.strip('/')
        for name in names:
            if not isinstance(name, str):
                continue
            segs = name.split('/')
            if len(segs) < 4 or not segs[2]:
                continue
            # Group by campaign family; the location paths keep the full
            # patch-level segment, so per-edition detail is preserved.
            campaign_name, location = campaign_family(segs[2]), '/'.join(segs[2:-1])
            camp = per_campaign.setdefault(
                campaign_name, {'files': 0, 'by_root': {}, 'locations': {}})
            camp['files'] += 1
            camp['by_root'][root_key] = camp['by_root'].get(root_key, 0) + 1
            camp['locations'][location] = camp['locations'].get(location, 0) + 1
            total += 1

    known, unknown = [], []
    with transaction.atomic():
        for campaign_name, info in sorted(per_campaign.items()):
            camp = Campaign.objects.filter(name=campaign_name).first()
            if camp is None:
                unknown.append(campaign_name)
                continue
            camp.data = {**(camp.data or {}), 'arrivals': {
                'last_arrival_at': now.isoformat(),
                'window_start': window_start,
                'files': info['files'],
                'by_root': info['by_root'],
                'locations': info['locations'],
            }}
            camp.save(update_fields=['data', 'updated_at'])
            known.append(campaign_name)
    PersistentState.update_state({'rucio_arrivals_last_swept': now.isoformat()})

    # Every sweep records its interval, arrivals or none: the assessment's
    # arrival coverage is read from these records (analytics/members.py,
    # rucio_arrivals), and a sweep that found nothing is a measured zero,
    # not an unmeasured hour. A zero sweep is logged low and off the live
    # view; arrivals are normal and live.
    since = _timezone.localtime(start_dt).strftime("%Y-%m-%d %H:%M %Z")
    extra = {
        'total_files': total,
        'campaigns': {c: i['files'] for c, i in per_campaign.items()},
        'campaign_details': {
            campaign_name: {
                'files': info['files'],
                'by_root': dict(info['by_root']),
                'locations': dict(info['locations']),
            }
            for campaign_name, info in per_campaign.items()
        },
        'window_start': window_start,
        'roots': list(roots),
    }
    if unknown:
        extra['unknown_campaigns'] = unknown
    if total:
        lines = []
        for campaign_name, info in sorted(per_campaign.items()):
            for location, count in sorted(info['locations'].items()):
                lines.append(f'{count:>7} {location}')
        message = (
            f'{total} new file(s) in JLab Rucio since {since} '
            f'[{", ".join(sorted(per_campaign))}]:\n' + '\n'.join(lines))
        log_id = log_epicprod_action(
            instance, 'rucio_arrivals',
            username=created_by,
            sublevel='normal', live_default=True,
            summary=(f'{total} files arrived: '
                     + ', '.join(f'{c} +{i["files"]}'
                                 for c, i in sorted(per_campaign.items()))),
            message=message, **extra)
    else:
        log_id = log_epicprod_action(
            instance, 'rucio_arrivals',
            username=created_by,
            sublevel='low', live_default=False,
            summary=f'no new files since {since}',
            message=f'No new file in JLab Rucio since {since} under {", ".join(roots)}.',
            **extra)
    return {'total_files': total,
            'campaigns': {c: i['files'] for c, i in per_campaign.items()},
            'known': known, 'unknown': unknown,
            'window_start': window_start, 'log_id': log_id}


# ---------------------------------------------------------------------------
# EVGEN input assimilation (JLab Rucio epic:/EVGEN/* -> PCS evgen Datasets)
# ---------------------------------------------------------------------------

EVGEN_RUCIO_SNAPSHOT_NAME = 'evgen-rucio.json'


def _extract_evgen_did_filters(did):
    """Filter axes of a JLab Rucio EVGEN DID.

    EVGEN DIDs are detector-independent and shaped
    ``epic:/EVGEN/<physics>/<generator>/<current>/<radiation>/<charge>/<beam>/<q2>``
    — no version or detector segment (unlike RECO/FULL). Strip the leading
    EVGEN and read the shared {beam, physics, q2, species, energy} from the
    rest; detector is left empty (the same EVGEN feeds any detector config).
    """
    parts = did.split(':', 1)
    rest = (parts[1] if len(parts) == 2 else did).lstrip('/')
    segs = [s for s in rest.split('/') if s]
    if segs and segs[0] == 'EVGEN':
        segs = segs[1:]
    out = _extract_path_filters(segs)
    out['detector'] = ''
    return out


def _evgen_did_tail(did):
    """Lower-cased path tail of an EVGEN DID, after scope and leading EVGEN.

    ``epic:/EVGEN/DIS/pythia8.316-1.0/NC/noRad/ep/10x100/q2_1to10``
    -> ``dis/pythia8.316-1.0/nc/norad/ep/10x100/q2_1to10``
    """
    name = did.split(':', 1)[-1].lstrip('/')
    segs = [s for s in name.split('/') if s]
    if segs and segs[0].upper() == 'EVGEN':
        segs = segs[1:]
    return '/'.join(segs).lower()


_EVGEN_Q2_MIN_RE   = _re.compile(r'^minq2=([\d.]+)$')
_EVGEN_Q2_RANGE_RE = _re.compile(r'^q2_([\d.]+(?:e\d+)?)(?:to|_)([\d.]+(?:e\d+)?)$')
_EVGEN_Q2_POINT_RE = _re.compile(r'^q2_([\d.]+(?:e\d+)?)$')


def _looks_evgen_q2(tok):
    return tok.startswith('q2_') or tok.startswith('minq2=')


def _evgen_q2_bounds(tok):
    """Parse a lower-cased Q² token into (lo, hi, kind).

    'minq2=1'  -> (1, inf, 'min'); 'q2_1to10' -> (1, 10, 'range')  (Rucio/SIDIS);
    'q2_10_20' -> (10, 20, 'range') (EXCLUSIVE); 'q2_20' -> (20, 20, 'range').
    """
    m = _EVGEN_Q2_MIN_RE.match(tok)
    if m:
        return (float(m.group(1)), float('inf'), 'min')
    m = _EVGEN_Q2_RANGE_RE.match(tok)
    if m:
        return (float(m.group(1)), float(m.group(2)), 'range')
    m = _EVGEN_Q2_POINT_RE.match(tok)
    if m:
        v = float(m.group(1))
        return (v, v, 'range')
    return None


def _evgen_q2_match(req_tok, did_tok):
    """Q² compatibility for input resolution — distinct from the output
    sweep's ``_q2_overlap``: an explicit request range must equal the Rucio
    range exactly; a ``minQ2=N`` request matches any Rucio range lying entirely
    at or above the floor (lo >= N). No boundary-touching overlap. A floor
    DID (the unversioned legacy samples, ``minQ2=10``) is a sample of its
    own, not a slice of a higher floor's: it matches only the same floor.
    """
    rb = _evgen_q2_bounds(req_tok)
    db = _evgen_q2_bounds(did_tok)
    if rb is None or db is None:
        return req_tok == did_tok
    if db[2] == 'min':
        return rb[2] == 'min' and rb[0] == db[0]
    if rb[2] == 'min':
        return db[0] >= rb[0]
    return rb[0] == db[0] and rb[1] == db[1]


def _evgen_input_match(req_tail, did_tail):
    """True if a request EVGEN path tail resolves to a Rucio EVGEN DID tail.

    Input-side matcher — deliberately separate from the output sweep's
    ``_filter_match`` so input and output match policies evolve independently
    (a change here cannot affect the produced-output match). Both tails live in
    the same EVGEN namespace, so the request tokens must appear, in order, as a
    subsequence of the DID tokens, compared exactly EXCEPT the Q² token (range
    semantics via ``_evgen_q2_match``). Exact comparison makes the match safe by
    construction: a request that carries charge / generator / version (e.g.
    ``ep_noradcor``, ``pythia6-eic``, ``1.2.0``) only matches a DID carrying the
    same — never ep->en or a different version. A request that omits an axis
    (abstract DIS: no generator/charge) fans out to the specific Rucio datasets
    that carry it.
    """
    req = [t for t in req_tail.split('/') if t]
    did = [t for t in did_tail.split('/') if t]
    if not req:
        return False
    di = 0
    for rt in req:
        matched = False
        while di < len(did):
            dt = did[di]
            di += 1
            if _looks_evgen_q2(rt) and _looks_evgen_q2(dt):
                if _evgen_q2_match(rt, dt):
                    matched = True
                    break
            elif rt == dt:
                matched = True
                break
        if not matched:
            return False
    return True


def _evgen_tag_admits(ds, did_tail):
    """Whether a Rucio EVGEN DID can realize the record's evgen tag. The path
    fan-out (``_evgen_input_match``) lets a request that names no generator
    match every dataset agreeing on the axes it does name; the record's evgen
    tag is a further axis the path alone does not state. A DID whose path
    names a generator or version is admitted only when they are the tag's,
    so an ``unrecorded`` tag (the unversioned legacy samples, e.g.
    ``DIS/NC/18x275/minQ2=10``) never resolves to a versioned sample (tasks
    40440 and 40443 ran pythia8.316 ranged files for minQ2 requests,
    2026-10-01). A DID naming no generator, or a record with no evgen tag,
    is admitted as before."""
    from .physics_match import derive_evgen
    tag = getattr(ds, 'evgen_tag', None)
    if tag is None:
        return True
    derived = derive_evgen(did_tail) or {}
    gen = str(derived.get('generator') or '').lower()
    ver = str(derived.get('generator_version') or '').lower()
    if not gen and not ver:
        return True
    params = tag.parameters or {}
    return (gen, ver) == (str(params.get('generator') or '').lower(),
                          str(params.get('generator_version') or '').lower())


def _sample_admits(ds, did):
    """Whether a Rucio EVGEN DID is the record's sample. A standalone
    background sample can be registered more than once under one path
    (``.../proton/pythia8.306-1.0/275GeV`` as 100 files and
    ``.../275GeV/combined`` as one file of the same events), and the path
    fan-out (``_evgen_input_match``) offers a record every dataset below
    its path. The segment that tells the copies apart is read by nothing
    but the sample (``_identified_background``), so a record takes only
    the dataset whose sample is its own: one with no sample the plain
    dataset, one with sample ``combined`` the combined file. A DID that is
    not such a path is admitted as before."""
    name = did.split(':', 1)[-1].lstrip('/')
    tokens = [t for t in name.split('/') if t]
    if tokens and tokens[0].upper() == 'EVGEN':
        tokens = tokens[1:]
    found = _identified_background(
        tokens, derive_physics('/'.join(tokens), beam=''))
    if found is None:
        return True
    return found[1].lower() == str(getattr(ds, 'sample_name', '') or '').lower()


def _coating_admits(ds, did_tail):
    """Whether a Rucio EVGEN DID has the beam-pipe coating of the record's
    physics tag. The path fan-out (``_evgen_input_match``) matches a record
    at ``…/SYNRAD/<release>/10x275`` to the coated dataset below it,
    ``…/10x275/GoldCoating/10um``, as well as to the uncoated one at the
    same path; the coating is part of the physics identity, so each record
    takes only the dataset whose coating its tag names. A DID that names
    no coating is admitted to a record whose tag names none. The tail is
    the lower-cased one of ``_evgen_did_tail``, so the two coatings are
    compared without regard to case."""
    from .physics_match import _coating
    tag = getattr(ds, 'physics_tag', None)
    want = str(((tag.parameters or {}) if tag is not None else {}).get('coating') or '')
    have = _coating([t for t in did_tail.split('/') if t], any_case=True)
    return have.lower() == want.lower()


def _rucio_evgen_entry(m, checked_at=None):
    """One resolved Rucio EVGEN dataset -> a metadata['rucio'] match entry.

    Input-side analog of ``_rucio_match_to_output``: same shape (did, rses,
    file_count, bytes, complete), but the filter axes come from the EVGEN DID
    extractor (detector-independent, no version segment). File count / byte
    size are the max across RSE replicas (Rucio reports them per replica).
    """
    did = m.get('did', '')
    files = m.get('length') or 0
    bytes_ = m.get('bytes') or 0
    rses = []
    complete = True
    for r in m.get('rse_replicas', []) or []:
        rse = r.get('rse')
        if not rse:
            continue
        total = r.get('length') or 0
        avail = r.get('available_length') or 0
        files = max(files, total)
        bytes_ = max(bytes_, r.get('bytes') or 0)
        rse_complete = bool(total) and avail == total
        complete = complete and rse_complete
        rses.append({'rse': rse, 'files': avail, 'total': total,
                     'complete': rse_complete})
    entry = {
        'did':        did,
        'stage':      'EVGEN',
        'filters':    _extract_evgen_did_filters(did),
        'rses':       rses,
        'file_count': files,
        'bytes':      bytes_,
        'events':     m.get('events'),
        'complete':   complete if rses else False,
    }
    if checked_at:
        entry['checked_at'] = checked_at
    return entry


def fetch_jlab_rucio_evgen(*, scope='epic', token=None):
    """JLab Rucio EVGEN dataset inventory (``epic:/EVGEN/*``).

    Generator-level inputs are detector-independent and not campaign-
    versioned, so the whole /EVGEN tree is one inventory. Same record shape
    as ``fetch_jlab_rucio_campaign``.
    """
    return fetch_jlab_rucio_campaign('/EVGEN', scope=scope, token=token)


def refresh_evgen_rucio(*, apply=False, snapshot_dir=RUCIO_SNAPSHOT_DIR,
                        created_by='evgen_rucio'):
    """Assimilate the JLab Rucio EVGEN inventory and resolve PCS evgen
    Datasets to it. Re-sweepable: re-running picks up a grown listing.

    Fetches ``epic:/EVGEN/*`` once, saves the snapshot, and for each PCS
    Dataset with stage=evgen resolves the Rucio EVGEN dataset(s) that realize
    it — matching on the shared filter axes (beam, physics, Q² overlap), never
    on path strings: request paths carry ``minQ2=N`` and no
    generator/radiation/charge, Rucio DIDs carry the full form and a
    ``q2_<lo>to<hi>`` range, so one abstract request can resolve to several
    Q²-range datasets. The resolved refs are written to each Dataset's
    ``metadata['rucio']``; re-running overwrites them.

    ``apply=False`` (default) is a dry run — fetch + match + summary, no DB
    writes. NO-SILENT-FAILURES: network / parse / per-dataset errors are
    collected into ``summary['errors']``.
    """
    import json as _json
    import os as _os
    import time as _time

    summary = {'rucio_evgen': 0, 'datasets_seen': 0, 'datasets_matched': 0,
               'datasets_unmatched': 0, 'rucio_unmatched': 0,
               'applied': apply, 'snapshot_path': '', 'errors': [],
               'samples': []}
    try:
        token = _jlab_rucio_auth()
    except ServiceError:
        raise
    except Exception as e:                                     # noqa: BLE001
        raise ServiceError(f'JLab Rucio auth failed: {e}')
    try:
        inv = fetch_jlab_rucio_evgen(token=token)
    except Exception as e:                                     # noqa: BLE001
        raise ServiceError(f'JLab Rucio EVGEN fetch failed: {e}')

    checked_at = _time.strftime('%Y-%m-%dT%H:%M:%S%z')
    # Drop obvious throwaway DIDs (a stray '.../q2_1to10/test', any case).
    records = [d for d in inv.get('datasets', [])
               if d.get('did') and not d['did'].rstrip('/').lower().endswith('/test')]
    summary['rucio_evgen'] = len(records)
    indexed = [(d, _evgen_did_tail(d['did'])) for d in records]

    snapshot = {'fetched_at': checked_at, 'scope': 'epic',
                'count': len(records), 'datasets': records}
    _os.makedirs(snapshot_dir, exist_ok=True)
    out_path = _os.path.join(snapshot_dir, EVGEN_RUCIO_SNAPSHOT_NAME)
    summary['snapshot_path'] = out_path
    try:
        with open(out_path, 'w') as f:
            _json.dump(snapshot, f, indent=2)
    except OSError as e:
        summary['errors'].append(f'snapshot write {out_path}: {e}')

    matched_dids = set()
    qs = Dataset.objects.filter(metadata__stage='evgen')
    for ds in qs.iterator():
        summary['datasets_seen'] += 1
        req_tail = _request_input_tail(ds.source_location)
        if not req_tail:
            summary['datasets_unmatched'] += 1
            continue
        matches = [d for d, dtail in indexed if _evgen_input_match(req_tail, dtail)
                   and _evgen_tag_admits(ds, dtail) and _coating_admits(ds, dtail)
                   and _sample_admits(ds, d['did'])]
        if not matches:
            summary['datasets_unmatched'] += 1
            continue
        summary['datasets_matched'] += 1
        for d in matches:
            matched_dids.add(d['did'])
        entries = [_rucio_evgen_entry(d, checked_at) for d in matches]
        if len(summary['samples']) < 12:
            summary['samples'].append({
                'dataset': ds.did,
                'request': ds.source_location,
                'matched': [e['did'] for e in entries],
            })
        if apply:
            md = dict(ds.metadata or {})
            md['rucio'] = {'matched': entries, 'checked_at': checked_at}
            ds.metadata = md
            try:
                ds.save(update_fields=['metadata'])
            except Exception as e:                            # noqa: BLE001
                summary['errors'].append(f'{ds.did}: save: {e}')

    unmatched_records = [d for d in records if d['did'] not in matched_dids]
    summary['rucio_unmatched'] = len(unmatched_records)
    if apply:
        # Persist the unmatched-Rucio list (EVGEN registered but claimed by no
        # request) onto the current Campaign, the same home the produced-output
        # sweep uses for its rucio_unmatched, so the catalog can surface it.
        unmatched_list = []
        for d in unmatched_records:
            reps = d.get('rse_replicas') or []
            files = max([r.get('length') or 0 for r in reps] or [d.get('length') or 0])
            bytes_ = max([r.get('bytes') or 0 for r in reps] or [d.get('bytes') or 0])
            unmatched_list.append({
                'did': d['did'], 'files': files, 'bytes': bytes_,
                'rses': sorted({r.get('rse', '') for r in reps if r.get('rse')}),
            })
        camp = Campaign.objects.filter(lifecycle='current').first()
        if camp is not None:
            camp.data = {**(camp.data or {}),
                         'evgen_rucio_unmatched': unmatched_list,
                         'evgen_rucio_checked_at': checked_at}
            camp.save(update_fields=['data', 'updated_at'])
            summary['unmatched_persisted'] = len(unmatched_list)
        # Last step of the sweep: the registration worklist and the
        # convention map it reads are cached products; rebuild them now
        # so the page serves a fresh worklist instantly, never a stale
        # one and never an empty one (docs/CACHED_PRODUCTS.md).
        try:
            summary['coverage'] = refresh_evgen_coverage_products()
        except Exception as e:                                # noqa: BLE001
            summary['errors'].append(f'coverage worklist refresh: {e}')
        # Then the samples nobody asked for: proposed for intake, the
        # pending proposals of samples since taken in withdrawn
        # (EPICPROD_EVGEN_INPUTS.md § From a registered sample to a task).
        try:
            from swf_epicprod.registered_sample_proposer import propose_registered_samples
            summary['registered_sample_proposals'] = propose_registered_samples(
                created_by='evgen_sweep')
        except Exception as e:                                # noqa: BLE001
            summary['errors'].append(f'registered-sample proposals: {e}')
    return summary


def set_pcs_campaign_lifecycle(new_name, target_lifecycle, *, created_by='operator'):
    """Set the PCS Campaign with lifecycle=`target_lifecycle` to `new_name`.

    target_lifecycle is 'current' or 'last' (singular slots — at most one
    Campaign at a time). If the slot is occupied, the existing occupant
    is renamed in place; ProdTask FKs are preserved (same row mutated).
    If empty, a new Campaign(lifecycle=target_lifecycle) is created.
    Operator-initiated only — never call from a sync / refresh handler
    (see feedback-humans-switch-lifecycle).
    """
    if not new_name:
        raise ServiceError('set_pcs_campaign_lifecycle: empty target name')
    if target_lifecycle not in ('current', 'last'):
        raise ServiceError(f'unsupported lifecycle {target_lifecycle!r}')
    existing = (Campaign.objects.filter(lifecycle=target_lifecycle)
                .order_by('-updated_at').first())
    if existing is not None:
        if existing.name == new_name:
            return {'changed': False, 'name': new_name, 'lifecycle': target_lifecycle}
        if Campaign.objects.filter(name=new_name).exclude(pk=existing.pk).exists():
            raise ServiceError(
                f'Campaign named {new_name!r} already exists; '
                f'cannot rename {existing.name!r} into it')
        old_name = existing.name
        existing.name = new_name
        existing.save(update_fields=['name', 'updated_at'])
        _log.info('PCS %s campaign renamed: %s -> %s (by %s)',
                  target_lifecycle, old_name, new_name, created_by)
        return {'changed': True, 'old_name': old_name, 'name': new_name,
                'lifecycle': target_lifecycle, 'created': False}
    # No existing slot — create one. Refuse if any Campaign already uses
    # this name (avoid hijacking past 'FULL/26.04.1' / 'RECO/26.04.1').
    if Campaign.objects.filter(name=new_name).exists():
        raise ServiceError(
            f'Campaign named {new_name!r} already exists; '
            f'cannot create a new {target_lifecycle} with that name')
    Campaign.objects.create(name=new_name, lifecycle=target_lifecycle,
                            created_by=created_by)
    _log.info('PCS %s campaign created: %s (by %s)',
              target_lifecycle, new_name, created_by)
    return {'changed': True, 'old_name': None, 'name': new_name,
            'lifecycle': target_lifecycle, 'created': True}


# Backwards-compat wrapper.
def rename_pcs_current_campaign(new_name, *, created_by='operator'):
    return set_pcs_campaign_lifecycle(new_name, 'current', created_by=created_by)


def _holler_walltime_cap(task, jedi_task_id, residual):
    """The walltime cap of a residual submission as an action: a warning
    naming the queue when the attempt's own jobs ran longer than the queue
    declares (the declaration is wrong; the queue owner corrects it), info
    when the estimate alone ran past the limit and was capped."""
    cap = ((residual or {}).get('walltime') or {}).get('queue_limit') or {}
    if not cap or not (cap.get('capped') or cap.get('mismatch')):
        return
    from monitor_app.epicprod_logging import log_epicprod_action
    if cap.get('mismatch'):
        message = (f"queue {cap['queue']} declares maxtime {cap['maxtime_hours']} h, "
                   f"but the attempt's own jobs ran up to {cap['observed_longest_hours']} h "
                   f"on it; residual task {jedi_task_id} declared {cap['hours']} h "
                   f"(estimate {cap['declared_hours']} h). The queue declaration is wrong.")
    else:
        message = (f"residual task {jedi_task_id}: walltime estimate {cap['declared_hours']} h "
                   f"capped to {cap['hours']} h under queue {cap['queue']}'s maxtime "
                   f"{cap['maxtime_hours']} h.")
    log_epicprod_action(
        'pcs', 'walltime_queue_cap', outcome='ok', sublevel='normal', live_default=True,
        subject_type='panda_queue', subject_key=cap['queue'],
        severity='warning' if cap.get('mismatch') else 'info',
        message=message, prod_task=task.name, jedi_task_id=int(jedi_task_id),
        maxtime_hours=cap['maxtime_hours'], declared_hours=cap['declared_hours'],
        hours=cap['hours'], observed_longest_hours=cap.get('observed_longest_hours') or 0)


def prodtask_record_submission(*, task, jedi_task_id, new_status='submitted',
                               panda_tasks_id=None, task_name=None,
                               residual=None, payload_version=None,
                               manifest_rows=None, output_datasets=None):
    """
    Record outcome of a JEDI submission.

    ``ProdTask.panda_task_id`` is the current/preferred pointer. Full PanDA/JEDI
    history lives in PandaTasks, so recording a different id is a new association,
    not an overwrite error. ``payload_version`` is the epicprod payload the
    submission shipped (EPICPROD_PAYLOAD.md), kept on the PandaTasks row.
    ``manifest_rows`` are the rows the attempt runs, kept on the row in the
    compact form of ``pcs.manifests`` as the basis of a later residual.
    ``output_datasets`` are the datasets the submission doer created for
    this attempt's outputs before submitting, with their rule and
    metadata outcome (RUCIO_REGISTRATION_CONTRACT.md § 2): the explicit
    Rucio reference of the attempt's outputs, kept on the row.
    """
    try:
        incoming = int(jedi_task_id)
    except (TypeError, ValueError):
        raise ServiceError('jedi_task_id must be an integer')

    # Commissioning relaxation: recording a submission from a draft task is
    # allowed — the 'ready' freeze is not required. See
    # docs/COMMISSIONING_RELAXATIONS.md.

    valid = _known_prodtask_statuses()
    if new_status not in valid:
        raise ServiceError(
            f'Invalid status. Choose from: {", ".join(sorted(valid))}'
        )
    with transaction.atomic():
        locked = ProdTask.objects.select_for_update().get(pk=task.pk)
        row = None
        if panda_tasks_id:
            row = PandaTasks.objects.select_for_update().filter(
                pk=panda_tasks_id, prod_task=locked).first()
            if row is None:
                raise ServiceError(
                    f'No PandaTasks association {panda_tasks_id} for this task.',
                    status=404,
                )
        if row is None:
            row = PandaTasks.objects.select_for_update().filter(
                jedi_task_id=incoming).first()
            if row and row.prod_task_id != locked.pk:
                raise ServiceError(
                    f'jediTaskID {incoming} is already associated with another task.',
                    status=409,
                )
        if row is None and task_name:
            # Reuse only an unassigned preallocation (or the row already
            # carrying this JEDI id). A previous same-name submission is a
            # different physical attempt and must remain in history.
            row = (PandaTasks.objects.select_for_update()
                   .filter(prod_task=locked, task_name=task_name)
                   .filter(Q(jedi_task_id__isnull=True)
                           | Q(jedi_task_id=incoming))
                   .order_by('-try_number').first())
        if row is None:
            last_try = (
                PandaTasks.objects
                .filter(prod_task=locked)
                .order_by('-try_number')
                .values_list('try_number', flat=True)
                .first()
            )
            try_number = (last_try or 0) + 1
            physical = task_name or panda_tasks_physical_name(locked, try_number)
            row = PandaTasks.objects.create(
                prod_task=locked,
                try_number=try_number,
                task_name=physical,
                out_ds=physical,
                log_ds=_log_dataset_name(physical),
                association_source='record_submission',
                match_reason='created while recording JEDI submission',
            )
        if row.jedi_task_id and row.jedi_task_id != incoming:
            raise ServiceError(
                f'PandaTasks row already records jediTaskID {row.jedi_task_id}; '
                f'cannot overwrite with {incoming}.',
                status=409,
            )
        row.jedi_task_id = incoming
        meta = dict(row.metadata or {})
        if residual:
            # Residual .tryN coverage (JEDI_INTEGRATION.md § Residual
            # rerun): what fraction of the manifest this attempt covers.
            meta['residual'] = residual
            _holler_walltime_cap(task, incoming, residual)
        if payload_version:
            meta['payload_version'] = str(payload_version)
        if output_datasets:
            meta['output_datasets'] = [dict(d) for d in output_datasets
                                       if isinstance(d, dict) and d.get('dataset')]
        if manifest_rows:
            from . import manifests
            parsed, rejected = manifests.parse_manifest(
                '\n'.join(str(r) for r in manifest_rows))
            if rejected:
                # A short manifest is never recorded as the attempt's:
                # the association stands, the shortfall is kept as a
                # fact, and a residual goes to the sandbox instead.
                meta.pop('manifest', None)
                meta['manifest_rejected'] = manifests.rejection(
                    rejected, len(parsed) + len(rejected))
            elif parsed:
                meta.pop('manifest_rejected', None)
                meta['manifest'] = manifests.make_record(parsed, 'submission')
        row.metadata = meta
        if not row.out_ds:
            row.out_ds = row.task_name
        if not row.log_ds:
            row.log_ds = _log_dataset_name(row.task_name)
        if not row.association_source:
            row.association_source = 'record_submission'
        row.save(update_fields=[
            'jedi_task_id', 'out_ds', 'log_ds', 'association_source',
            'metadata', 'updated_at',
        ])
        locked.panda_task_id = incoming
        locked.status = new_status
        fields = ['panda_task_id', 'status', 'updated_at']
        # A task submitted on the Placeholder ran on the campaign's
        # Standard Production configuration (the fill, ProdTask
        # _effective_config_and_fills), and the fill stops once the task
        # has run. What ran is recorded at the moment it runs: the
        # configuration that filled the submission becomes the task's own,
        # so a rerun of any kind can always be built from it (2026-09-18:
        # three finished 50,000-job tasks could not be rerun, their
        # Placeholder carrying no container, RSE or events per job).
        if (locked.prod_config_id is None
                or getattr(locked.prod_config, 'name', '') == PLACEHOLDER_PRODCONFIG_NAME):
            standard = locked.campaign_standard_config()
            if standard is not None:
                from monitor_app.epicprod_logging import log_epicprod_action
                locked.prod_config = standard
                fields.append('prod_config')
                log_epicprod_action(
                    'pcs', 'config_bound_at_submission', outcome='ok',
                    subject_type='prod_task',
                    subject_key=locked.composed_name or locked.name,
                    reason=f'ran on the campaign fill; bound {standard.name!r} '
                           f'at submission of JEDI task {incoming}')
        locked.save(update_fields=fields)
        task.panda_task_id = locked.panda_task_id
        task.status = locked.status
        task.prod_config = locked.prod_config
    return task


def prodtask_submit_request(*, task, residual=False, residual_of=None,
                            changed_by='', source=None, site='', placement=None,
                            residual_exclusion=None):
    """Publish a submit_task request for a locked (ready) task to the prod-ops
    agent. The web tier holds no PanDA credential — it only asks the agent to
    run the submission, which records the jediTaskID back. Gates mirror
    prodtask_record_submission so we never fire a submission whose outcome
    would then be refused. Raises ServiceError on a bad state or an
    unreachable queue. This is the single submit trigger, behind the REST
    `submit` action (compose view + the task detail page's "Submit in Compose"
    link) and the pressure front's feed (swf_epicprod.front, which passes
    ``source='pcs_front_feed'`` so the attempt records its origin); the
    legacy page-view submit was retired.

    ``site`` places the task on that production queue first
    (``prodtask_place``); ``placement`` is what the Site control showed
    (the recommended queue and its reason), recorded on the attempt."""
    import json as _json
    if task.panda_task_id is not None:
        raise ServiceError(
            f'Already submitted as jediTaskID {task.panda_task_id}.', status=409)
    if _trial_submits_after_measure(task, changed_by=changed_by, site=site,
                                    placement=placement):
        return task
    from .commands import pinned_site
    if not site and not pinned_site(task):
        # Nobody placed it: it goes to the recommended production queue.
        site, placement = prodtask_recommended_placement(task)
    # A whole-node queue takes Event Service work only, refused before any
    # placement so a refused task is never left placed there.
    from swf_epicprod.queues import whole_node
    target = site or pinned_site(task)
    if whole_node(target) and not (task.overrides or {}).get('event_service'):
        raise ServiceError(
            f'{target} runs one job per whole node: it takes Event Service work only, '
            f'never ordinary single-core jobs (docs/NERSC_PERLMUTTER.md, The queues).',
            status=409)
    from swf_epicprod.front import event_service_misplaced
    misplaced = event_service_misplaced(target, task)
    if misplaced:
        raise ServiceError(f'{misplaced} (docs/CONTINUOUS_PRODUCTION.md, Placement).', status=409)
    if site:
        prodtask_place(task, site, changed_by=changed_by, placement=placement)
        task.refresh_from_db()
    refuse_closed_queue(pinned_site(task), task=task)
    # Commissioning relaxation: a draft task may be submitted directly — the
    # 'ready' freeze is not required. Readiness is surfaced as a non-blocking
    # warning by the caller, not gated here. See docs/COMMISSIONING_RELAXATIONS.md.
    # The Submit button drives the client-API EVGEN doer (submit_evgen_task):
    # noInput+noOutput, payload-staged EVGEN, self-registered RECO. The prun
    # doer ('submit_task', build_panda_command, submit-prod-task.py) is kept but
    # sidelined — not wired to the button. See docs/JEDI_INTEGRATION.md.
    # The edition takes the release's software tags now, before the attempt
    # is named from its composed name: nothing submits as s0.r0.
    if not residual:
        prodtask_bind_release_tags(task, changed_by=changed_by or task.created_by)
        task.refresh_from_db()
    panda_tasks = prodtask_allocate_panda_tasks(
        task=task,
        source=source or ('pcs_rerun_residual' if residual else 'pcs_submit_request'))
    # The attempt records the queue it was sent to and, when a person or
    # the front chose it, what the recommendation was.
    meta = dict(panda_tasks.metadata or {})
    if changed_by:
        meta['submitted_by'] = changed_by
    if residual:
        meta['residual_of'] = residual_of
        if residual_exclusion:
            from copy import deepcopy
            meta['residual_exclusion'] = deepcopy(residual_exclusion)
    if placement:
        meta['placement'] = _placement_record(site or pinned_site(task), placement,
                                              changed_by)
    panda_tasks.metadata = meta
    panda_tasks.site = pinned_site(task)
    panda_tasks.save(update_fields=['metadata', 'site', 'updated_at'])
    msg = {
        'msg_type': 'submit_evgen_task',
        'namespace': 'prodops',
        'task_name': task.name,
        'panda_tasks_id': panda_tasks.pk,
        'panda_task_name': panda_tasks.task_name,
        'owner': task.created_by,
        'residual': bool(residual),
    }
    from monitor_app.activemq_connection import ActiveMQConnectionManager
    try:
        triggered = ActiveMQConnectionManager().send_message(
            '/queue/epicprod.ops', _json.dumps(msg))
    except Exception as e:
        panda_tasks.delete()
        raise ServiceError(f'Could not reach the prod-ops agent queue: {e}', status=503)
    if not triggered:
        panda_tasks.delete()
        raise ServiceError(
            'Submission could not be queued (ops-agent queue unreachable).', status=503)
    # A real submission, sent, takes the task out of the front's line.
    _clear_queued(task)
    return task


def _trial_submits_after_measure(task, *, changed_by='', site='', placement=None):
    """A trial larger than one job whose configuration has no timing runs
    DEFAULT_TRIAL_EVENTS first to measure it (PCS.md § Trials): its
    submission composes and submits that measuring trial, and the trial
    waits, to be submitted by ``release_trials_awaiting`` when the timing is
    recorded. True when the submission was handled so; False when the trial
    submits now. A trial already waiting is refused."""
    from monitor_app.epicprod_logging import log_epicprod_action
    from . import trials

    ds = task.dataset if task.dataset_id else None
    md = (ds.metadata or {}) if ds is not None else {}
    if not md.get('trial_measure_first') or md.get('trial_events_per_job'):
        return False
    if md.get('trial_awaits'):
        raise ServiceError(
            f"Waiting for the timing from {md['trial_awaits']}; this trial is "
            f'submitted when it is recorded.', status=409)
    location = (md.get('source') or {}).get('location') or ''
    try:
        edition = resolve_dataset(location)
    except Dataset.DoesNotExist:
        raise ServiceError(f'The configuration this trial proves, {location}, '
                           f'is not in PCS.', status=409)
    per_job, basis = trials.estimate_events_per_job(task, edition=edition)
    if per_job:
        # Timing measured since composition: the trial submits now at it.
        ds.metadata = dict(md, trial_events_per_job=per_job,
                           trial_events_per_job_basis=basis)
        ds.save(update_fields=['metadata'])
        return False
    source_task = (ProdTask.objects.filter(dataset=edition).order_by('-pk').first())
    if source_task is None:
        raise ServiceError(f'No task of {location} to measure the timing with.',
                           status=409)
    matched = ((md.get('rucio') or {}).get('matched') or [])
    with transaction.atomic():
        measuring = trials.compose_trial(
            source_task, events=trials.DEFAULT_TRIAL_EVENTS,
            site=md.get('trial_site') or '', created_by=changed_by or 'operator',
            prod_config=task.prod_config,
            input_did=(matched[0].get('did') or '') if matched else '')
        mds = measuring.dataset
        mds.metadata = dict(mds.metadata or {}, trial_measures_for=task.name)
        mds.save(update_fields=['metadata'])
        ds.metadata = dict(md, trial_awaits=measuring.name,
                           trial_awaits_by=changed_by or '',
                           trial_awaits_site=site or '')
        ds.save(update_fields=['metadata'])
    prodtask_submit_request(task=measuring, changed_by=changed_by, site=site,
                            placement=placement, source='pcs_trial_measure')
    log_epicprod_action(
        'web', 'prodtask_trial_measure', subject_type='prod_task',
        subject_key=task.name, subject_label=task.name,
        username=changed_by or '', sublevel='normal', live_default=True,
        message=(f'{task.name}: no timing yet, so {measuring.name} runs '
                 f'{trials.DEFAULT_TRIAL_EVENTS} events first; {task.name} is '
                 f'submitted when its timing is recorded'),
        measuring=measuring.name)
    return True


def prodtask_submit_tail(*, task, event_service, changed_by='', source='evgen_es_tail'):
    """Queue one tail of an EVGEN Event Service task: an attempt of its own
    (``.tryN``) over a file JEDI leaves out of the task, carrying the setup
    the spec is built from (``metadata['event_service']``; swf_epicprod/
    evgen_es.py, tails), on the queue the task is placed on. The task's
    other attempts are untouched. Returns the attempt."""
    from swf_epicprod.production_es import definition
    from .commands import pinned_site
    definition(event_service)
    site = pinned_site(task)
    if not site:
        raise ServiceError(f'{task.name} is placed on no queue; a tail runs where the task runs.', status=409)
    refuse_closed_queue(site, task=task)
    panda_tasks = prodtask_allocate_panda_tasks(task=task, source=source)
    meta = dict(panda_tasks.metadata or {}, event_service=dict(event_service),
                tail_files=list(event_service['input_files']))
    if changed_by:
        meta['submitted_by'] = changed_by
    panda_tasks.metadata = meta
    panda_tasks.site = site
    panda_tasks.save(update_fields=['metadata', 'site', 'updated_at'])
    try:
        _queue_tail_submission(task, panda_tasks)
    except ServiceError:
        panda_tasks.delete()
        raise
    return panda_tasks


def prodtask_resend_tail(*, task, panda_tasks):
    """Queue again a tail attempt whose submission never reached PanDA (no
    JEDI task), with the setup it was allocated with. Returns the attempt."""
    if panda_tasks.prod_task_id != task.pk or not (panda_tasks.metadata or {}).get('tail_files'):
        raise ServiceError(f'{panda_tasks.task_name} is not a tail of {task.name}.', status=409)
    if panda_tasks.jedi_task_id:
        raise ServiceError(f'{panda_tasks.task_name} is in PanDA as task {panda_tasks.jedi_task_id}.',
                           status=409)
    refuse_closed_queue(panda_tasks.site, task=task)
    _queue_tail_submission(task, panda_tasks)
    return panda_tasks


def _queue_tail_submission(task, panda_tasks):
    """Put one tail attempt's submission on the prod-ops agent's queue."""
    import json as _json
    # ``tail`` keys the agent's in-flight check on the attempt: a tail queued
    # with its task is not a repeat of the task's own submission (p4499's
    # tail, 2026-10-28, was skipped as one and never reached PanDA).
    msg = {'msg_type': 'submit_evgen_task', 'namespace': 'prodops', 'task_name': task.name,
           'panda_tasks_id': panda_tasks.pk, 'panda_task_name': panda_tasks.task_name,
           'owner': task.created_by, 'residual': False, 'tail': True}
    from monitor_app.activemq_connection import ActiveMQConnectionManager
    try:
        triggered = ActiveMQConnectionManager().send_message('/queue/epicprod.ops', _json.dumps(msg))
    except Exception as e:
        raise ServiceError(f'Could not reach the prod-ops agent queue: {e}', status=503)
    if not triggered:
        raise ServiceError('Tail submission could not be queued (ops-agent queue unreachable).', status=503)


def _prodtask_associated_jedi_ids(task):
    ids = []
    if task.panda_task_id:
        ids.append(int(task.panda_task_id))
    try:
        for jedi_task_id in task.panda_tasks.filter(jedi_task_id__isnull=False).values_list('jedi_task_id', flat=True):
            if jedi_task_id and int(jedi_task_id) not in ids:
                ids.append(int(jedi_task_id))
    except Exception:
        # Backward compatibility while old production rows only have
        # ProdTask.panda_task_id.
        pass
    return ids


def prodtask_panda_operation_request(*, task, operation, jedi_task_id=None,
                                     increase=1, new_parameters=None,
                                     created_by='operator'):
    """Queue a PanDA-native operation for an associated existing JEDI task."""
    if operation not in ('increase_attempts', 'retry_failures'):
        raise ServiceError('operation must be increase_attempts or retry_failures')
    ids = _prodtask_associated_jedi_ids(task)
    if not ids:
        raise ServiceError('Task has no associated PanDA/JEDI task.', status=409)
    if jedi_task_id is None:
        jedi_task_id = task.panda_task_id or ids[-1]
    try:
        jedi_task_id = int(jedi_task_id)
    except (TypeError, ValueError):
        raise ServiceError('jedi_task_id must be an integer')
    if jedi_task_id not in ids:
        raise ServiceError(
            f'jediTaskID {jedi_task_id} is not associated with this campaign task.',
            status=409,
        )
    try:
        increase = int(increase or 1)
    except (TypeError, ValueError):
        raise ServiceError('increase must be an integer')
    if increase < 1:
        raise ServiceError('increase must be >= 1')
    if new_parameters is not None and not isinstance(new_parameters, dict):
        raise ServiceError('new_parameters must be a JSON object')

    msg = {
        'msg_type': 'panda_task_operation',
        'namespace': 'prodops',
        'task_name': task.name,
        'composed_name': task.composed_name,
        'jedi_task_id': jedi_task_id,
        'operation': operation,
        'increase': increase,
        'new_parameters': new_parameters or {},
        'created_by': created_by,
    }
    from monitor_app.activemq_connection import ActiveMQConnectionManager
    try:
        triggered = ActiveMQConnectionManager().send_message(
            '/queue/epicprod.ops', _json.dumps(msg))
    except Exception as e:
        raise ServiceError(f'Could not reach the prod-ops agent queue: {e}', status=503)
    if not triggered:
        raise ServiceError(
            'PanDA operation could not be queued (ops-agent queue unreachable).',
            status=503,
        )
    return {'queued': True, 'operation': operation, 'jedi_task_id': jedi_task_id}


QUEUE_KINDS = ('submit', 'rerun_residual', 'rerun_entire')


def prodtask_queue_submission(*, task, kind, site='', placement=None, changed_by='',
                              confirm_produced=False, residual_exclusion=None):
    """Queue a person's submission for the pressure front instead of
    sending it to PanDA (CONTINUOUS_PRODUCTION.md, Placement: a person's
    submission waits in line). ``kind`` is ``submit``, ``rerun_residual``
    or ``rerun_entire``; ``site`` places the task first (``prodtask_place``).
    A residual is sized now, from the same listing the preview reads, and
    refused when there is nothing to rerun. The mark is
    ``task.overrides['queued']``; the front feeds it with the kind's own
    submission, and any real submission clears it. One ``prodtask_queued``
    event. Returns the mark."""
    from monitor_app.epicprod_logging import log_epicprod_action
    from .commands import build_evgen_task_params, pinned_site
    if kind not in QUEUE_KINDS:
        raise ServiceError(f'kind must be one of {", ".join(QUEUE_KINDS)}', status=400)
    if kind == 'submit' and task.panda_task_id is not None:
        raise ServiceError(
            f'Already submitted as jediTaskID {task.panda_task_id}; use a rerun.', status=409)
    if kind != 'submit' and task.panda_task_id is None:
        raise ServiceError(
            'Task has no recorded PanDA submission; use Submit.', status=409)
    if kind == 'rerun_entire' and not confirm_produced:
        refuse_produced_rerun(task)
    rows = None
    if kind == 'rerun_residual':
        try:
            spec = build_evgen_task_params(task, residual=True,
                                            residual_exclusion=residual_exclusion)
        except ValueError as e:
            raise ServiceError(f'Residual rerun refused: {e}', status=409)
        rows = int(((spec.get('residual') or {}).get('rows_residual')) or 0)
        if rows <= 0:
            raise ServiceError('Residual rerun refused: every job has its output.', status=409)
    dropped = ''
    if site:
        prodtask_place(task, site, changed_by=changed_by, placement=placement)
        task.refresh_from_db()
    elif machine_placed(task):
        # Back in the ready buffer: the front's earlier assignment is not a
        # queue for the new submission (machine_placed).
        overrides = dict(task.overrides or {})
        dropped = str(overrides.pop('panda_site', '') or '')
        overrides.pop('placed_by', None)
        task.overrides = overrides
        task.save(update_fields=['overrides', 'updated_at'])
    refuse_closed_queue(pinned_site(task), task=task)
    # The queue mark and its exclusion snapshot are one atomic write. Read
    # fresh overrides while locked so an unrelated concurrent edit survives.
    with transaction.atomic():
        locked = ProdTask.objects.select_for_update().get(pk=task.pk)
        mark = {'kind': kind, 'by': changed_by or '', 'at': _timezone.now().isoformat(),
                'site': pinned_site(locked) or '', 'rows': rows,
                'placement': placement or None}
        if residual_exclusion:
            from copy import deepcopy
            from .residual_exclusions import validate_snapshot
            validate_snapshot(locked, residual_exclusion)
            mark['residual_exclusion'] = deepcopy(residual_exclusion)
        locked.overrides = dict(locked.overrides or {}, queued=mark)
        locked.save(update_fields=['overrides', 'updated_at'])
        task.overrides = locked.overrides
    log_epicprod_action(
        'pcs', 'prodtask_queued', outcome='ok', username=changed_by or '',
        subject_type='campaign_task', subject_key=task.name,
        message=(f'{task.name}: {kind} in the ready buffer'
                 + (f' for {mark["site"]}' if mark['site'] else ', no queue yet')
                 + (f', {rows} jobs' if rows is not None else '')
                 + (f"; the front's earlier assignment to {dropped} is not kept" if dropped else '')),
        kind=kind, site=mark['site'], rows=rows, dropped_site=dropped)
    return mark


def prodtask_unqueue(*, task, changed_by=''):
    """Cancel a queued submission. One ``prodtask_unqueued`` event."""
    from monitor_app.epicprod_logging import log_epicprod_action
    overrides = dict(task.overrides or {})
    mark = overrides.pop('queued', None)
    if mark is None:
        raise ServiceError('Nothing is queued for this task.', status=409)
    task.overrides = overrides
    task.save(update_fields=['overrides', 'updated_at'])
    log_epicprod_action(
        'pcs', 'prodtask_unqueued', outcome='ok', username=changed_by or '',
        subject_type='campaign_task', subject_key=task.name,
        message=f'{task.name}: queued {mark.get("kind")} cancelled', kind=mark.get('kind'))
    return mark


def _clear_queued(task):
    """A real submission takes the task out of the front's line."""
    overrides = dict(task.overrides or {})
    if overrides.pop('queued', None) is not None:
        task.overrides = overrides
        task.save(update_fields=['overrides', 'updated_at'])


# An attempt that finished this share of its input rows produced the dataset.
PRODUCED_SHARE = 0.99


class AlreadyProduced(ServiceError):
    """A full rerun of a dataset PanDA already shows produced. The person
    confirms it, having seen the attempts that produced it."""
    def __init__(self, detail, produced):
        super().__init__(detail, status=409)
        self.produced = produced


def produced_attempts(task):
    """The finished PanDA attempts of ``task``'s dataset: tasks PCS links to
    it, or named by its composed or stored name or either with ``.tryN``,
    that ended done or finished with at least ``PRODUCED_SHARE`` of their
    input rows finished. Read from PanDA itself, so attempts submitted outside
    PCS count; an attempt PCS links to another task does not, since it
    produced that task's sample. An unavailable lookup raises."""
    from monitor_app.panda.constants import PANDA_SCHEMA
    names = sorted({n for n in (task.composed_name, task.name) if n})
    if not names:
        return []
    pattern = '^(' + '|'.join(_re.escape(n) for n in names) + r')(\.try[0-9]+)?$'
    # Attempts PCS links to this task count whatever their name.
    linked = _linked_here(task) or [-1]
    try:
        with connections['panda'].cursor() as cursor:
            cursor.execute(
                'SELECT t."jeditaskid", t."taskname", t."status", t."endtime", '
                'SUM(d."nfiles"), SUM(d."nfilesfinished") '
                f'FROM "{PANDA_SCHEMA}"."jedi_tasks" t '
                f'JOIN "{PANDA_SCHEMA}"."jedi_datasets" d ON d."jeditaskid" = t."jeditaskid" '
                'AND d."masterid" IS NULL AND d."type" IN (%s, %s) '
                'WHERE (t."taskname" ~ %s OR t."jeditaskid" = ANY(%s)) '
                'AND t."status" IN (%s, %s) '
                'GROUP BY 1, 2, 3, 4 ORDER BY 1',
                ['input', 'pseudo_input', pattern, linked, 'done', 'finished'])
            rows = cursor.fetchall()
    except Exception as exc:
        raise ServiceError(
            'Cannot check whether the dataset is already produced: PanDA lookup failed.',
            status=503) from exc
    # An attempt PCS links to another task produced that task's sample under
    # this task's name (40440 is p2223's pythia8 production named p2234.try2).
    elsewhere = _linked_elsewhere(task, [r[0] for r in rows])
    return [{'jedi_task_id': jedi_task_id, 'task_name': name, 'status': status,
             'ended': format_datetime(ended) if ended else '',
             'rows': int(total or 0), 'finished': int(finished or 0)}
            for jedi_task_id, name, status, ended, total, finished in rows
            if jedi_task_id not in elsewhere
            and total and int(finished or 0) >= PRODUCED_SHARE * int(total)]


def _linked_here(task):
    """The PanDA tasks PCS links to ``task``."""
    return [j for j in PandaTasks.objects.filter(prod_task_id=getattr(task, 'pk', None))
            .values_list('jedi_task_id', flat=True) if j]


def _linked_elsewhere(task, jedi_task_ids):
    """The PanDA tasks among ``jedi_task_ids`` that PCS links to a task other
    than ``task``."""
    if not jedi_task_ids:
        return set()
    return set(PandaTasks.objects.filter(jedi_task_id__in=jedi_task_ids)
               .exclude(prod_task_id=getattr(task, 'pk', None))
               .values_list('jedi_task_id', flat=True))


def refuse_produced_rerun(task):
    """Raise ``AlreadyProduced`` when PanDA shows ``task``'s dataset produced."""
    produced = produced_attempts(task)
    if produced:
        listed = '; '.join(
            f"PanDA task {p['jedi_task_id']} ({p['task_name']}), {p['status']} {p['ended']}, "
            f"{p['finished']:,} of {p['rows']:,} input files finished" for p in produced)
        raise AlreadyProduced(
            f'This dataset is already produced: {listed}. A full rerun repeats all of it.',
            produced)


def prodtask_rerun_entire_task_request(*, task, site='', placement=None,
                                       changed_by=''):
    """Queue a new full PanDA submission attempt for a previously submitted
    task, on ``site`` when one is chosen (``prodtask_submit_request``)."""
    if task.panda_task_id is None:
        raise ServiceError(
            'Task has no recorded PanDA submission; use Submit to PanDA.', status=409)
    old_panda_task_id = task.panda_task_id
    old_status = task.status
    task.panda_task_id = None
    task.status = 'draft'
    task.save(update_fields=['panda_task_id', 'status', 'updated_at'])
    try:
        prodtask_submit_request(task=task, site=site, placement=placement,
                                changed_by=changed_by)
    except Exception:
        task.panda_task_id = old_panda_task_id
        task.status = old_status
        task.save(update_fields=['panda_task_id', 'status', 'updated_at'])
        raise
    return task


_QUEUED_RESIDUAL_SELECTION = object()


def prodtask_rerun_residual_request(*, task, site='', placement=None,
                                    changed_by='', residual_exclusion=_QUEUED_RESIDUAL_SELECTION):
    """Queue a residual .tryN submission covering the undelivered
    remainder (docs/JEDI_INTEGRATION.md § Residual rerun), on ``site``
    when one is chosen. The spec builder computes the residual and
    refuses when it cannot be established; a refusal surfaces through
    the submission-failure path with its reason."""
    if task.panda_task_id is None:
        raise ServiceError(
            'Task has no recorded PanDA submission; use Submit to PanDA.', status=409)
    # The front consumes its queued operation. A fresh API request passes
    # an explicit snapshot or None, never reusing a previous choice.
    if residual_exclusion is _QUEUED_RESIDUAL_SELECTION:
        residual_exclusion = ((task.overrides or {}).get('queued') or {}).get('residual_exclusion')
    if residual_exclusion:
        from .residual_exclusions import validate_snapshot
        validate_snapshot(task, residual_exclusion)
    old_panda_task_id = task.panda_task_id
    old_status = task.status
    task.panda_task_id = None
    task.status = 'draft'
    task.save(update_fields=['panda_task_id', 'status', 'updated_at'])
    try:
        prodtask_submit_request(task=task, residual=True,
                                residual_of=(residual_exclusion['of'] if residual_exclusion else old_panda_task_id),
                                residual_exclusion=residual_exclusion,
                                site=site, placement=placement,
                                changed_by=changed_by)
    except Exception:
        task.panda_task_id = old_panda_task_id
        task.status = old_status
        task.save(update_fields=['panda_task_id', 'status', 'updated_at'])
        raise
    return task


def prodtask_runnable_config(task, require_input=True):
    """The real production configuration ``task`` would run under, and what
    stops it running as composed. Returns ``(config, blocked)``.

    ``require_input=False`` drops the matched-input clause, for a caller that
    supplies the input DID itself — trial composition of an adopted row, whose
    dataset carries no matched entry of its own (``trials.compose_trial``).

    A task's own bound configuration counts only when it is a real one: the
    Placeholder anchors rows PCS adopted rather than composed
    (EPICPROD_TASK_CATALOG.md) and carries nothing to run with, so the
    edition's Standard Production stands in for it. Beyond a configuration,
    running needs a matched EVGEN input to resolve the manifest from; the
    per-job event count is not required here, since a trial and a residual
    each carry their own.

    Database reads only, safe in a page. Shared by the adopt control and by
    trial composition so the two cannot drift on what "runnable" means.
    """
    edition = ''
    if task.dataset_id:
        edition = str(task.dataset.detector_version or '').strip()
    config = None
    if task.prod_config_id and task.prod_config.name != PLACEHOLDER_PRODCONFIG_NAME:
        config = task.prod_config
    elif edition:
        config = ProdConfig.objects.filter(
            name=standard_prodconfig_name(edition)).first()
    if config is None:
        wanted = (standard_prodconfig_name(edition) if edition
                  else 'a Standard Production configuration')
        return None, (f'no production configuration for this task: {wanted} '
                      f'does not exist. The campaign configuration ping on the '
                      f'alarm dashboard creates it.')
    # A configuration without a per-job event count is runnable: a trial
    # takes its own count, a residual takes each row's own, and a full
    # submission states the requirement at build time. It is not a gate.
    # An internal-EVGEN configuration generates the input in the job
    # (docs/EPICPROD_INTERNAL_EVGEN.md), so no matched input is needed.
    internal = str((config.data or {}).get('workflow_mode') or '') == 'internal_evgen'
    if require_input and not internal and not task.inputs:
        paths = ', '.join(task.evgen_paths or []) or 'the EVGEN input'
        return config, (f'{paths} is not matched in JLab Rucio, so no manifest '
                        f'can be resolved. Register it on the EVGEN inputs '
                        f'Registration view, then Update from Rucio; this '
                        f'control unblocks.')
    return config, ''


# ── moving a name-matched legacy task into PCS ──────────────────────────
# EPICPROD_RETRIES.md § Recovery levels: a task associated by name match
# alone is not a PCS submission until it carries a recorded PanDA id and
# a bound production configuration. The compose page's "Move this task
# to PCS" control does both and submits nothing. A matched EVGEN input is
# not a condition of adoption: the residual rerun runs the attempt's own
# rows, which the payload reads from the JLab door by path, and the
# operations that build new work from the input (Rerun Entire Task, a
# trial) state that requirement themselves. Gating adoption on the match
# blocked 136 of the 177 July legacy tasks whose inputs were never
# registered in Rucio (2026-09-09).

def prodtask_adopt_readiness(task):
    """What "Move this task to PCS" would do for ``task``, or why it cannot.
    Returns {applicable, eligible, blocked, jedi_task_id, config}:
    ``applicable`` is False for a task that is already a PCS submission or
    has no PanDA task to adopt. Database reads only, safe in a page."""
    out = {'applicable': False, 'eligible': False, 'blocked': '',
           'jedi_task_id': None, 'config': None}
    if task.panda_task_id is not None:
        return out
    latest = (PandaTasks.objects.filter(prod_task=task, jedi_task_id__isnull=False)
              .order_by('-try_number', '-created_at').first())
    if latest is None:
        return out
    out['applicable'] = True
    out['jedi_task_id'] = latest.jedi_task_id
    config, blocked = prodtask_runnable_config(task, require_input=False)
    if config is not None:
        out['config'] = config.name
    if blocked:
        out['blocked'] = blocked
        return out
    out['eligible'] = True
    return out


def prodtask_adopt_legacy(*, task, changed_by):
    """Move a name-matched legacy task into PCS: record its latest PanDA try
    as the task's submission and bind the edition's Standard Production
    configuration, so the PanDA operations, Rerun Residual included, apply.
    Refuses with the readiness reason. Nothing is submitted. One
    origin-stamped ``prodtask_adopt`` event; returns {task, log_id,
    jedi_task_id, config}."""
    from monitor_app.epicprod_logging import log_epicprod_action

    ready = prodtask_adopt_readiness(task)
    if not ready['applicable']:
        raise ServiceError('This task is already a PCS submission, or has no '
                           'PanDA task to adopt.', status=409)
    if not ready['eligible']:
        raise ServiceError(ready['blocked'], status=409)
    config = ProdConfig.objects.get(name=ready['config'])
    with transaction.atomic():
        if task.prod_config_id != config.pk:
            task.prod_config = config
            task.save(update_fields=['prod_config', 'updated_at'])
        row = PandaTasks.objects.filter(
            prod_task=task, jedi_task_id=ready['jedi_task_id']).first()
        prodtask_record_submission(
            task=task, jedi_task_id=ready['jedi_task_id'],
            new_status='submitted', panda_tasks_id=row.pk if row else None)
    log_id = log_epicprod_action(
        'web', 'prodtask_adopt', subject_type='prod_task',
        subject_key=task.name, subject_label=task.name,
        username=changed_by or '', sublevel='normal', live_default=True,
        jedi_task_id=ready['jedi_task_id'], prod_config=config.name,
        url=f'/pcs/tasks/compose/?selected={task.name}')
    return {'task': task, 'log_id': log_id,
            'jedi_task_id': ready['jedi_task_id'], 'config': config.name}


# Placement (docs/CONTINUOUS_PRODUCTION.md, Placement): production work
# goes where we send it, never where PanDA's brokerage would. Every
# submission names a production queue; the Site control recommends one
# from the pressure front's stored state and a person (or the front)
# chooses.

def _front_state():
    """The front's stored state and when it was stored; ({}, None) when
    the front has not yet stored one. A read, never a build."""
    from monitor_app.models import CachedProduct
    from swf_epicprod.front import STATE_KEY
    row = CachedProduct.objects.filter(key=STATE_KEY).first()
    if row is None or row.built_at is None:
        return {}, None
    return (row.value or {}), row.built_at


def prodtask_site_source(task, cfg=None):
    """Where the task's queue comes from, in the order ``pinned_site``
    reads them: ``trial`` (the site a trial was fired at), ``task`` (a
    placement on the task), ``configuration`` (its configuration's
    queue) or ``unplaced`` (submission places it on the recommended
    queue)."""
    ds = task.dataset
    if ((ds.metadata if ds is not None else None) or {}).get('trial_site'):
        return 'trial'
    overrides = task.overrides or {}
    if 'panda_site' in overrides:
        # An empty override is an Unplace of the configuration's queue.
        return 'task' if overrides['panda_site'] else 'unplaced'
    if (cfg or task.get_effective_config()).get('panda_site'):
        return 'configuration'
    return 'unplaced'


# Jobs that have a pilot or are past one: work has started.
STARTED_JOB_STATUSES = ('sent', 'starting', 'running', 'holding', 'transferring', 'merging')


def _started_jobs(jedi_task_id):
    """The PanDA task's jobs that have started or ended (finished or
    failed), active and archived. None when unreadable."""
    from monitor_app.panda.constants import PANDA_SCHEMA
    sql = (f'SELECT COUNT(*) FROM "{PANDA_SCHEMA}"."jobsactive4" '
           'WHERE "jeditaskid" = %s AND "jobstatus" = ANY(%s) UNION ALL '
           f'SELECT COUNT(*) FROM "{PANDA_SCHEMA}"."jobsarchived4" '
           "WHERE \"jeditaskid\" = %s AND \"jobstatus\" IN ('finished', 'failed')")
    try:
        with connections['panda'].cursor() as cur:
            cur.execute(sql, [jedi_task_id, list(STARTED_JOB_STATUSES), jedi_task_id])
            return sum(int(n or 0) for (n,) in cur.fetchall())
    except Exception:  # noqa: BLE001
        _log.exception('started jobs of PanDA task %s unreadable', jedi_task_id)
        return None


def unplace_blocker(task, cfg=None, *, in_pool=False):
    """Why the task cannot be unplaced now, as ``(code, text)``, or
    ``('', '')`` (CONTINUOUS_PRODUCTION.md, Unplace). A task is unplaced
    when it is placed and no work of it has started: not yet in PanDA, or
    in PanDA with no job started or ended. A trial runs where it was
    fired, to qualify that path. ``in_pool`` asks whether an unplaced task
    in PanDA may still be placed again. Codes: trial, already, not_placed,
    status, unread, started; LAPSING_BLOCKERS end an unplace."""
    from monitor_app.panda.queries import _get_task_record
    cfg = cfg or task.get_effective_config()
    if prodtask_site_source(task, cfg) == 'trial':
        return 'trial', 'a trial runs at the queue it was fired at, to qualify that path'
    if not in_pool and (task.overrides or {}).get('unplaced'):
        return 'already', ('already unplaced: the pressure front places it on the next '
                           'queue below its low mark')
    if not task.panda_task_id:
        if prodtask_site_source(task, cfg) == 'unplaced':
            return 'not_placed', ('not placed: the pressure front places it when a queue '
                                  'below its low mark takes it')
        return '', ''
    live = _get_task_record(int(task.panda_task_id)) or {}
    status = str(live.get('status') or '')
    if not status:
        return 'unread', f'PanDA task {task.panda_task_id} could not be read'
    if _awaits_submission(task, status):
        if prodtask_site_source(task, cfg) == 'unplaced':
            return 'not_placed', ('not placed: the pressure front places it when a queue '
                                  'below its low mark takes it')
        return '', ''
    if status not in _movable_statuses():
        return 'status', (f'PanDA task {task.panda_task_id} is {status}; only a task '
                          'whose work a move can take is unplaced')
    started = _started_jobs(int(task.panda_task_id))
    if started is None:
        return 'unread', f'the jobs of PanDA task {task.panda_task_id} could not be read'
    if started:
        return 'started', (f'{started} of its jobs have started or ended; '
                           'started work stays where it is')
    return '', ''


# A PanDA task in one of these has ended: a queued submission of the task is
# a new attempt waiting in the ready buffer, which holds no queue.
ENDED_TASK_STATUSES = ('done', 'finished', 'failed', 'broken', 'aborted')


def _awaits_submission(task, status):
    """True when the task's queued submission is a new attempt waiting in
    the ready buffer: its last PanDA attempt has ended (p4495 and p4497 on
    2026-10-29, queued again after 41479 and 41480 were killed)."""
    return bool((task.overrides or {}).get('queued')) and status in ENDED_TASK_STATUSES


# The blockers after which an unplace no longer applies (the mark clears).
LAPSING_BLOCKERS = ('trial', 'status', 'started')


def prodtask_unplace_problem(task, cfg=None, *, in_pool=False):
    """``unplace_blocker``'s text: '' when the task can be unplaced."""
    return unplace_blocker(task, cfg, in_pool=in_pool)[1]


def prodtask_unplace(*, task, changed_by='', reason=''):
    """Return a placed task whose work has not started to the pressure
    front, which places it again by present conditions (Torre Wenaus,
    2026-10-28): a person's decision, with a reason. A task not yet in
    PanDA loses its placement and waits in the ready pool. A task in PanDA
    is marked ``overrides['unplaced']`` and joins the pool; the queue that
    takes it gets its unstarted work by PanDA's soft reassign, or keeps it
    where it is (``prodtask_place_unplaced``). One ``prodtask_unplace``
    event, posted live."""
    from monitor_app.epicprod_logging import log_epicprod_action
    from monitor_app.panda.queries import _get_task_record
    from .commands import pinned_site
    reason = str(reason or '').strip()
    if not reason:
        raise ServiceError('Unplace needs a reason; it is recorded with the task.', status=400)
    cfg = task.get_effective_config()
    problem = prodtask_unplace_problem(task, cfg)
    if problem:
        raise ServiceError(f'Cannot unplace {task.name}: {problem}.', status=409)
    before = pinned_site(task, cfg=cfg)
    by = changed_by or 'operator'
    overrides = dict(task.overrides or {})
    live = (_get_task_record(int(task.panda_task_id)) or {}) if task.panda_task_id else {}
    in_panda = bool(task.panda_task_id) and not _awaits_submission(task, str(live.get('status') or ''))
    if in_panda:
        before = str(live.get('site') or before)
        overrides['unplaced'] = {'by': by, 'at': _timezone.now().isoformat(),
                                 'reason': reason, 'from': before,
                                 'jedi_task_id': int(task.panda_task_id)}
        what = (f'PanDA task {task.panda_task_id} stays at {before} until a queue below its '
                'low mark takes it; its unstarted work then moves there')
    else:
        overrides.pop('panda_site', None)
        overrides.pop('placed_by', None)
        # The Event Service shape belongs to the queue it was made for: a
        # whole-node queue that takes the task sets it afresh at its feed
        # (front._prepare_whole_node), and any other queue submits ordinary
        # jobs (Torre Wenaus, 2026-10-29, after p4495 and p4497, unplaced
        # from Perlmutter, went to OSG as Event Service tasks and every job
        # failed in the pilot).
        overrides.pop('event_service', None)
        if isinstance(overrides.get('queued'), dict):
            overrides['queued'] = dict(overrides['queued'], site='')
        task.overrides = overrides
        if task.get_effective_config().get('panda_site'):
            overrides['panda_site'] = ''      # the configuration's queue, set aside
        what = 'it waits in the ready pool for the next queue below its low mark'
    task.overrides = overrides
    task.save(update_fields=['overrides', 'updated_at'])
    log_epicprod_action(
        'pcs', 'prodtask_unplace', outcome='ok', username=by,
        subject_type='campaign_task', subject_key=task.name,
        sublevel='high', live_default=True,
        message=f'{task.name} unplaced from {before or "no queue"} by {by}: {reason}; {what}',
        previous_site=before, reason=reason, in_panda=in_panda)
    return {'task': task.name, 'previous_site': before, 'by': by, 'reason': reason,
            'in_panda': in_panda, 'what': what}


def prodtask_place_unplaced(*, task, site, changed_by='front', placement=None):
    """The pressure front's placement of an unplaced task already in
    PanDA on the queue that took it: its unstarted work moves there by
    PanDA's soft reassign (``prodtask_move_request``), or stays where it is
    when that is the queue; the mark clears either way. Refuses when its
    work has started meanwhile (the mark then clears: started work stays)."""
    from monitor_app.epicprod_logging import log_epicprod_action
    from monitor_app.panda.queries import _get_task_record
    mark = (task.overrides or {}).get('unplaced')
    if not mark:
        raise ServiceError(f'{task.name} is not unplaced.', status=409)
    code, problem = unplace_blocker(task, in_pool=True)
    if code and code not in LAPSING_BLOCKERS:
        raise ServiceError(f'{task.name} was not placed again this cycle: {problem}.', status=503)
    live = _get_task_record(int(task.panda_task_id)) or {}
    at = str(live.get('site') or '')
    moved = False
    if not problem and at != site:
        prodtask_move_request(task=task, site=site, changed_by=changed_by,
                              placement=placement, source='front_unplace')
        moved = True
    task.refresh_from_db()
    overrides = dict(task.overrides or {})
    overrides.pop('unplaced', None)
    task.overrides = overrides
    task.save(update_fields=['overrides', 'updated_at'])
    message = (f'{task.name}: unplaced {mark.get("at", "")[:16]} by {mark.get("by")}; '
               + (f'not placed again: {problem}' if problem else
                  f'its unstarted work moves from {at} to {site}' if moved else
                  f'{site} took it and it stays there'))
    log_epicprod_action(
        'pcs', 'prodtask_unplace_placed', outcome='refused' if problem else 'ok',
        username=changed_by, subject_type='campaign_task', subject_key=task.name,
        sublevel='high', live_default=True, message=message,
        site=site, previous_site=at, moved=moved, problem=problem, unplace=mark)
    if problem:
        raise ServiceError(f'{task.name} was not placed again: {problem}.', status=409)
    return {'task': task.name, 'site': site, 'moved': moved}


def _declared_rows(task, cfg):
    """The task's job count: the front's cached count, else the manifest
    its latest attempt recorded. None when neither is known."""
    from swf_epicprod.front import task_rows_cached
    rows = task_rows_cached(task, cfg)
    if rows:
        return rows
    for pt in task.panda_tasks.order_by('-try_number')[:1]:
        manifest = (pt.metadata or {}).get('manifest') or {}
        if manifest.get('rows'):
            return int(manifest['rows'])
    return None


def prodtask_site_options(task):
    """The Site control's data: the queue the task goes to and where that
    comes from, and the production queues ranked by the pressure front's
    recommender with the census, fit and gates each was judged on
    (swf_epicprod.front.recommend). Reads the front's stored state and
    the database; nothing live."""
    from swf_epicprod.front import (event_service_bound, event_service_site, recommend,
                                    regulated_queues, task_need, whole_node_ready)
    from .commands import pinned_site
    state, built_at = _front_state()
    cfg = task.get_effective_config()
    need = task_need(cfg, rows=_declared_rows(task, cfg), event_service=whole_node_ready(task, cfg),
                     es_bound=event_service_bound(task), es_site=event_service_site(task))
    queues = regulated_queues()
    result = recommend(state, need, queues)
    site = pinned_site(task, cfg=cfg)
    attempt = None
    if task.panda_task_id:
        from monitor_app.panda.queries import _get_task_record
        live = _get_task_record(int(task.panda_task_id)) or {}
        row = task.panda_tasks.filter(jedi_task_id=task.panda_task_id).first()
        attempt = {'jedi_task_id': task.panda_task_id,
                   'site': str(live.get('site') or (row.site if row else '') or ''),
                   'status': str(live.get('status') or (row.status_snapshot if row else '') or ''),
                   'movable': str(live.get('status') or '') in _movable_statuses(),
                   'jobs': _active_job_counts(int(task.panda_task_id))}
        # Whether its waiting work is stuck where it is, against the start
        # latency of the queue it waits at (swf_epicprod.front.stall_signal).
        from swf_epicprod.front import stall_signal
        activity = _task_activity(int(task.panda_task_id), attempt['jobs'])
        queue_state = (state.get('queues') or {}).get(attempt['site']) or {}
        attempt['activity'] = activity
        attempt['stall'] = (stall_signal(activity, queue_state.get('p90_start_latency_h'))
                            if activity else None)
    # A queued submission and the front's latest decision for its queue:
    # when it will go, or why it is held.
    queued = (task.overrides or {}).get('queued')
    if queued:
        queued = dict(queued)
        decision = (state.get('queues') or {}).get(site or '') or {}
        queued['front'] = {k: decision.get(k) for k in (
            'state', 'reason', 'committed_h', 'h_low', 'h_high', 'candidate',
            'candidate_h', 'feed_switch', 'gate_reason')} if decision else None
        queued['front_is_this_task'] = bool(decision) and decision.get('candidate') == task.composed_name
        # What keeps the task itself from being fed, from its entry in the
        # front's stored ready buffer (the readiness checks), whatever the
        # queue's state.
        from swf_epicprod.front import UNPLACED
        entries = (state.get('backlog') or {}).get(site or UNPLACED) or []
        entry = next((e for e in entries if e.get('task') == task.composed_name), None)
        queued['problems'] = list((entry or {}).get('problems') or [])
    return {
        'queued': queued or None,
        'site': site, 'site_source': prodtask_site_source(task, cfg),
        'site_in_production_set': site in queues,
        'queues': queues, 'need': need,
        'recommended': result['recommended'], 'reason': result['reason'],
        'rows': result['rows'],
        'state_stored_at': built_at.isoformat() if built_at else None,
        'attempt': attempt,
        # Unplace (CONTINUOUS_PRODUCTION.md): why it cannot be done now, or
        # '' when the button shows; the standing mark of a task in PanDA.
        'unplace': {'problem': prodtask_unplace_problem(task, cfg),
                    'mark': (task.overrides or {}).get('unplaced')},
    }


def _active_job_counts(jedi_task_id):
    """The PanDA task's unfinished jobs by status (jobsdefined4 and
    jobsactive4): what a Move would stop (every status but running,
    holding, transferring) and what it leaves to finish."""
    from monitor_app.panda.constants import PANDA_SCHEMA
    sql = (f'SELECT "jobstatus", COUNT(*) FROM "{PANDA_SCHEMA}"."jobsactive4" '
           'WHERE "jeditaskid" = %s GROUP BY 1 UNION ALL '
           f'SELECT "jobstatus", COUNT(*) FROM "{PANDA_SCHEMA}"."jobsdefined4" '
           'WHERE "jeditaskid" = %s GROUP BY 1')
    counts = {}
    try:
        with connections['panda'].cursor() as cur:
            cur.execute(sql, [jedi_task_id, jedi_task_id])
            for status, n in cur.fetchall():
                counts[status] = counts.get(status, 0) + int(n)
    except Exception:  # noqa: BLE001
        _log.exception('job counts for PanDA task %s failed', jedi_task_id)
        return None
    return counts


RUNNING_JOB_STATUSES = ('running', 'holding', 'transferring')


def _task_activity(jedi_task_id, counts):
    """What the stall signal reads of a PanDA task: jobs waiting (every
    unfinished status a soft reassign stops) and running, the hours the
    longest-waiting one has waited since it was created, and the hours
    since any of its jobs started (unfinished or archived). PanDA stores
    UTC. None when unreadable."""
    from monitor_app.panda.constants import PANDA_SCHEMA
    if counts is None:
        return None
    running = sum(counts.get(s, 0) for s in RUNNING_JOB_STATUSES)
    queued = sum(n for s, n in counts.items() if s not in RUNNING_JOB_STATUSES)
    hours = "EXTRACT(EPOCH FROM ((now() AT TIME ZONE 'UTC') - {})) / 3600.0"
    wait_sql = ('SELECT ' + hours.format('MIN("creationtime")') + ' FROM ('
                f'SELECT "creationtime" FROM "{PANDA_SCHEMA}"."jobsactive4" '
                'WHERE "jeditaskid" = %s AND "jobstatus" <> ALL(%s) UNION ALL '
                f'SELECT "creationtime" FROM "{PANDA_SCHEMA}"."jobsdefined4" '
                'WHERE "jeditaskid" = %s AND "jobstatus" <> ALL(%s)) w')
    start_sql = ('SELECT ' + hours.format('MAX("starttime")') + ' FROM ('
                 f'SELECT "starttime" FROM "{PANDA_SCHEMA}"."jobsactive4" '
                 'WHERE "jeditaskid" = %s UNION ALL '
                 f'SELECT "starttime" FROM "{PANDA_SCHEMA}"."jobsarchived4" '
                 'WHERE "jeditaskid" = %s) s')
    try:
        with connections['panda'].cursor() as cur:
            running_list = list(RUNNING_JOB_STATUSES)
            cur.execute(wait_sql, [jedi_task_id, running_list,
                                   jedi_task_id, running_list])
            wait = cur.fetchone()[0]
            cur.execute(start_sql, [jedi_task_id, jedi_task_id])
            last = cur.fetchone()[0]
    except Exception:  # noqa: BLE001
        _log.exception('activity of PanDA task %s failed', jedi_task_id)
        return None
    return {'queued': queued, 'running': running,
            'oldest_wait_h': round(float(wait), 1) if wait is not None else None,
            'last_start_h': round(float(last), 1) if last is not None else None}


def _movable_statuses():
    from monitor_app.panda.operations import MOVABLE_TASK_STATUSES
    return MOVABLE_TASK_STATUSES


def prodtask_recommended_placement(task, queues=None):
    """The recommended production queue for the task and the placement
    record of the recommendation, ``(site, {recommended, reason})``;
    refuses with the reason when no queue is open to it."""
    from swf_epicprod.front import (event_service_bound, event_service_site, recommend,
                                    regulated_queues, task_need, whole_node_ready)
    state, _built_at = _front_state()
    cfg = task.get_effective_config()
    result = recommend(state, task_need(cfg, rows=_declared_rows(task, cfg),
                                        event_service=whole_node_ready(task, cfg),
                                        es_bound=event_service_bound(task),
                                        es_site=event_service_site(task)),
                       queues or regulated_queues())
    if not result['recommended']:
        raise ServiceError(f'Not placed: {result["reason"]}.', status=409)
    return result['recommended'], {'recommended': result['recommended'],
                                   'reason': result['reason']}


def _placement_record(site, placement, changed_by):
    placement = placement if isinstance(placement, dict) else {}
    return {'site': site,
            'recommended': str(placement.get('recommended') or ''),
            'reason': str(placement.get('reason') or '')[:500],
            'followed': bool(placement.get('recommended')) and placement.get('recommended') == site,
            'by': changed_by or '', 'at': _timezone.now().isoformat()}


def refuse_closed_queue(site, *, task=None):
    """Raise when ``site`` is a production queue the operator has closed
    to production submission (``swf_epicprod.front.closed_queues``). The
    one check behind place, submit, the reruns, the queued submission,
    trial and move; canary probes do not pass through PCS submission."""
    from swf_epicprod.front import closed_queues
    reason = closed_queues().get(str(site or '').strip())
    if reason:
        raise ServiceError(
            f'{site} is closed to production submission: {reason}. '
            'Choose another queue.', status=409)
    if task is not None and site:
        from .commands import task_container_image
        from swf_epicprod.queues import require_image
        try:
            require_image(site, task_container_image(task.get_effective_config()))
        except ValueError as exc:
            raise ServiceError(f'Not placed: {exc}.', status=409) from exc


def machine_placed(task):
    """True when the task's queue was the front's (or another automated
    feeder's) assignment rather than a person's direction. A ready task holds
    no queue: the front labels one only as it assigns it (Torre Wenaus,
    2026-10-29: "THE FRONT HAS NO BUSINESS PLACING A QUEUE LABEL ON A READY
    TASK UNLESS IT IS ASSIGNING THAT TASK TO THAT QUEUE AT THAT VERY MOMENT"),
    so the label ends with the assignment. Read from ``placed_by``; a
    placement older than that field is read from its ``prodtask_place``
    record."""
    overrides = task.overrides or {}
    if not overrides.get('panda_site'):
        return False
    by = overrides.get('placed_by')
    if by is None and getattr(task, 'name', ''):
        from monitor_app.epicprod_logging import EPICPROD_APP_NAME
        from monitor_app.models import AppLog
        by = (AppLog.objects.filter(app_name=EPICPROD_APP_NAME,
                                    extra_data__action='prodtask_place',
                                    extra_data__subject_key=task.name)
              .order_by('-timestamp').values_list('extra_data__username', flat=True).first())
    by = str(by or '')
    return by in ('front', 'front_cron') or by.endswith('_cron')


def prodtask_place(task, site, *, changed_by='', placement=None):
    """Place the task on a production queue: every later submission of it
    (Submit, the reruns) goes there. A trial's site is its dataset's
    ``trial_site`` (``pinned_site`` reads it first); any other task
    carries the queue as its ``panda_site`` override. Refuses a queue
    outside the production set. One ``prodtask_place`` event."""
    from monitor_app.epicprod_logging import log_epicprod_action
    from swf_epicprod.front import regulated_queues
    from .commands import pinned_site
    site = str(site or '').strip()
    queues = regulated_queues()
    if site not in queues:
        # A manually placed, bounded ES production sample may commission an
        # ES queue without adding it to the pressure front or promoting it.
        from swf_epicprod import queues as registry
        es = (task.overrides or {}).get('event_service')
        if es and registry.status(site) == 'commissioning':
            from swf_epicprod.production_es import definition
            definition(es)
        else:
            raise ServiceError(
                f'{site or "(none)"} is not a production queue; the production '
                'queues are ' + ', '.join(queues) + '.', status=400)
    refuse_closed_queue(site, task=task)
    before = pinned_site(task)
    ds = task.dataset
    if ds is not None and (ds.metadata or {}).get('trial') and (ds.metadata or {}).get('trial_site'):
        ds.metadata = dict(ds.metadata, trial_site=site)
        ds.save(update_fields=['metadata'])
    else:
        task.overrides = dict(task.overrides or {}, panda_site=site,
                              placed_by=str(changed_by or ''))
        task.save(update_fields=['overrides', 'updated_at'])
    record = _placement_record(site, placement, changed_by)
    log_epicprod_action(
        'pcs', 'prodtask_place', outcome='ok', username=changed_by or '',
        subject_type='campaign_task', subject_key=task.name,
        message=(f'{task.name} placed on {site} (was {before})'
                 + (f'; recommended {record["recommended"]}' if record['recommended'] else '')),
        previous_site=before, **record)
    return record


def prodtask_move_request(*, task, site, changed_by='', placement=None, source='pcs-move'):
    """Move the remaining work of the task's current PanDA task to a
    production queue: PanDA's task reassign, mode soft (jobs not yet
    running regenerate there, running jobs finish in place, the attempt
    each killed job cost is repaid), queued as a durable operation for
    the prod-ops agent (swf-monitor monitor_app/panda/operations.py,
    scripts/panda-task-operation.py). The task is placed there too, so
    its later submissions follow. ``source`` names the requester on the
    operation record (the front's idle-queue move passes its own).
    Returns the operation record."""
    from monitor_app.panda import operations
    from monitor_app.panda.queries import _get_task_record
    if not task.panda_task_id:
        raise ServiceError('Task has no PanDA task to move; place it and submit.',
                           status=409)
    refuse_closed_queue(site, task=task)
    from swf_epicprod.front import event_service_misplaced
    misplaced = event_service_misplaced(site, task)
    if misplaced:
        raise ServiceError(f'{misplaced}: its Event Service jobs cannot run there '
                           f'(docs/CONTINUOUS_PRODUCTION.md, Placement).', status=409)
    live = _get_task_record(int(task.panda_task_id))
    if not live:
        raise ServiceError(f'PanDA task {task.panda_task_id} not found.', status=404)
    if str(live.get('site') or '') == str(site or '').strip():
        raise ServiceError(f'PanDA task {task.panda_task_id} is already at {site}.',
                           status=409)
    try:
        record, created = operations.queue_task_operation(
            task=live, operation='reassign', site=site,
            requested_by=changed_by or 'operator', source=source,
            evidence={'task_status': str(live.get('status') or '').lower(),
                      'previous_site': str(live.get('site') or ''),
                      'prod_task': task.name})
    except operations.PandaTaskOperationError as e:
        raise ServiceError(e.detail, status=e.status)
    if created:
        prodtask_place(task, site, changed_by=changed_by, placement=placement)
    return operations.serialize_operation(record)


def prodtask_compose_trial(*, task, events=None, site='', created_by='',
                           input_did='', events_per_job=None):
    """Mint a trial of ``task``'s configuration and return the new task.

    A trial is a small, real run of a composed configuration through the path
    production uses, differing from the production run in its scale, where its
    outputs land, and that it counts toward no physics (PCS.md § Trials). It
    takes its own composed identity, so it completes and accounts on its own
    and touches nothing belonging to the configuration it proves.

    Binds a real production configuration and carries the source's matched
    input, or ``input_did`` where the source has none — the case for a row
    PCS adopted from PanDA rather than composed. Refuses rather than minting
    a trial anchored to the Placeholder or without an input, because such a
    trial could never submit, and a trial exists in order to run. One
    origin-stamped ``prodtask_trial`` event; returns {task, log_id, config,
    composed_name}.
    """
    from monitor_app.epicprod_logging import log_epicprod_action
    from . import trials

    if events not in (None, ''):
        if isinstance(events, bool):
            raise ServiceError(f'events must be a whole number, not {events!r}.')
        try:
            events = int(events)
        except (TypeError, ValueError):
            raise ServiceError(f'events must be a whole number, not {events!r}.')
        if events < 1:
            raise ServiceError('events must be a whole number above zero.')
    if events_per_job not in (None, ''):
        if isinstance(events_per_job, bool):
            raise ServiceError(
                f'events per job must be a whole number, not {events_per_job!r}.')
        try:
            events_per_job = int(events_per_job)
        except (TypeError, ValueError):
            raise ServiceError(
                f'events per job must be a whole number, not {events_per_job!r}.')
        if events_per_job < 1:
            raise ServiceError('events per job must be a whole number above zero.')
    else:
        events_per_job = None
    config, blocked = prodtask_runnable_config(
        task, require_input=not input_did)
    if blocked:
        raise ServiceError(blocked, status=409)
    # We trial a ready task. A trial proves the run you are about to make, so
    # the source has to be able to make it; trialling a task that could not
    # run proves a configuration the task does not have. What only the
    # campaign plan supplies (target, priority, the per-job count a trial
    # measures) is not asked of it. Where the caller supplies the input the
    # source lacks, that is the readiness gap being closed at composition,
    # and the source's own readiness is not the test.
    if not input_did:
        problems = prodtask_readiness_problems(task, trial=True)
        if problems:
            raise ServiceError(
                'not ready to run, so there is nothing to trial yet: '
                + ' '.join(problems), status=409)
    with transaction.atomic():
        # A trial proves the run about to be made, under the tags that run
        # will carry: the source edition takes the release's pair first.
        if prodtask_bind_release_tags(task, changed_by=created_by or 'operator'):
            task.refresh_from_db()
        trial = trials.compose_trial(
            task, events=events or trials.DEFAULT_TRIAL_EVENTS,
            site=site or '', created_by=created_by or 'operator',
            prod_config=config, input_did=input_did or '',
            events_per_job=events_per_job)
        from .commands import pinned_site
        refuse_closed_queue(pinned_site(trial), task=trial)
    log_id = log_epicprod_action(
        'web', 'prodtask_trial', subject_type='prod_task',
        subject_key=trial.name, subject_label=trial.name,
        username=created_by or '', sublevel='normal', live_default=True,
        source_task=task.name, prod_config=config.name,
        url=f'/pcs/tasks/compose/?selected={trial.name}')
    return {'task': trial, 'log_id': log_id, 'config': config.name,
            'composed_name': trial.composed_name}


def prodtask_record_submission_failure(*, task, panda_tasks_id, reason):
    """Mark a preallocated PandaTasks attempt that failed before JEDI id return."""
    if not panda_tasks_id:
        raise ServiceError('panda_tasks_id is required')
    row = PandaTasks.objects.filter(pk=panda_tasks_id, prod_task=task).first()
    if row is None:
        raise ServiceError(
            f'No PandaTasks association {panda_tasks_id} for this task.',
            status=404,
        )
    meta = dict(row.metadata or {})
    meta['submit_failure'] = reason or ''
    row.status_snapshot = 'submit_failed'
    row.metadata = meta
    row.save(update_fields=['status_snapshot', 'metadata', 'updated_at'])
    return row


def rucio_snapshot_update_request(*, created_by='rucio_snapshot'):
    """Publish a rucio_snapshot_update request to the prod-ops agent, which
    refreshes the JLab Rucio snapshot for the current (+last) campaign and
    rematches produced datasets onto each task's overrides['outputs'] in the
    background, then pushes rucio_snapshot_ready over the SSE relay. The live
    JLab fetch + per-task match is far too slow to run inline in a web request,
    so the web tier only drops the message. Requires a current or last Campaign.
    Raises ServiceError on a bad state or an unreachable queue. See
    docs/EPICPROD_DATA_LINEAGE.md, docs/EPICPROD_OPS_AGENT.md."""
    import json as _json
    from .models import Campaign
    if not Campaign.objects.filter(lifecycle__in=['current', 'last']).exists():
        raise ServiceError('No current Campaign defined in PCS.', status=400)
    msg = {'msg_type': 'rucio_snapshot_update', 'namespace': 'prodops',
           'created_by': created_by}
    from monitor_app.activemq_connection import ActiveMQConnectionManager
    try:
        triggered = ActiveMQConnectionManager().send_message(
            '/queue/epicprod.ops', _json.dumps(msg))
    except Exception as e:
        raise ServiceError(
            f'Could not reach the prod-ops agent queue: {e}', status=503)
    if not triggered:
        raise ServiceError(
            'Rucio update could not be queued (ops-agent queue unreachable).',
            status=503)


def brains_query_request(*, conversation_id, username, message,
                         page_state=''):
    """Publish one turn of a Find Data Brains dialog to the DISpatcher
    bot's web inlet queue. The bot runs its engine on the turn, writes the
    conversation file under SWF_TMP_DIR/brains/, and announces completion
    with a brains_answer event on the relay topic. The web tier only drops
    the message. Raises ServiceError if the queue is unreachable. See
    docs/PANDA_BOT.md (swf-monitor) and EPICPROD_LLM_OPERATIONS.md."""
    import json as _json
    msg = {'msg_type': 'brains_query', 'conversation_id': conversation_id,
           'username': username, 'message': message,
           'page_state': page_state or ''}
    from monitor_app.activemq_connection import ActiveMQConnectionManager
    try:
        triggered = ActiveMQConnectionManager().send_message(
            '/queue/dispatcher.brains', _json.dumps(msg))
    except Exception as e:
        raise ServiceError(
            f'Could not reach the Brains queue: {e}', status=503)
    if not triggered:
        raise ServiceError(
            'Brains is unreachable (queue send failed).', status=503)


def jev_like_request(*, text, created_by='web user', response_url=''):
    """Ask for the configurations matching a request in plain words
    (docs/JEV.md, Plain-language search). Served from the stored answer
    when the same words were ranked within the week; otherwise publishes
    jev_like to the prod-ops agent, which ranks them with Jev, stores the
    answer and announces jev_like_ready on the relay topic. Returns
    {'key', 'answer' or None}. Raises ServiceError on an empty query or an
    unreachable queue."""
    import json as _json
    from swf_epicprod import jev_like
    words = jev_like.normalized(text)
    if not words:
        raise ServiceError('empty query', status=400)
    key = jev_like.key_for(words)
    answer = jev_like.stored(key)
    if answer and not answer.get('error'):
        return {'key': key, 'answer': answer}
    msg = {'msg_type': 'jev_like', 'namespace': 'prodops', 'text': words,
           'key': key, 'created_by': created_by,
           # A Mattermost /jev answer is posted there when it is ready.
           'response_url': response_url or ''}
    from monitor_app.activemq_connection import ActiveMQConnectionManager
    try:
        triggered = ActiveMQConnectionManager().send_message(
            '/queue/epicprod.ops', _json.dumps(msg))
    except Exception as e:
        raise ServiceError(f'Could not reach the prod-ops agent queue: {e}', status=503)
    if not triggered:
        raise ServiceError('Jev search could not be queued (ops-agent queue unreachable).',
                           status=503)
    return {'key': key, 'answer': None}


def brains_event_request(*, conversation_id, username, query):
    """Publish an applied-search event into a Brains dialog's durable
    narrative. Record-only on the bot side — no LLM run. Raises
    ServiceError if the queue is unreachable."""
    import json as _json
    msg = {'msg_type': 'brains_event', 'conversation_id': conversation_id,
           'username': username, 'message': query}
    from monitor_app.activemq_connection import ActiveMQConnectionManager
    try:
        triggered = ActiveMQConnectionManager().send_message(
            '/queue/dispatcher.brains', _json.dumps(msg))
    except Exception as e:
        raise ServiceError(
            f'Could not reach the Brains queue: {e}', status=503)
    if not triggered:
        raise ServiceError(
            'Search event could not be recorded (queue send failed).',
            status=503)


def definitions_sweep_request(*, created_by='definitions_sweep'):
    """Publish a dataset_definitions_sweep request to the prod-ops agent: it
    pulls the simulation_campaign_datasets clone and runs the same sweep the
    nightly chain runs, then pushes definitions_sweep_ready over the SSE
    relay (the PC ingest page's Update definitions button; docs/PCS_INGEST.md).
    Raises ServiceError if the queue is unreachable."""
    from monitor_app.epicprod_logging import log_epicprod_action
    _publish_prodops({'msg_type': 'dataset_definitions_sweep',
                      'namespace': 'prodops', 'created_by': created_by})
    log_epicprod_action('web', 'definitions_sweep_request',
                        username=created_by, sublevel='low', live_default=False)
    return {'status': 'queued'}


def evgen_rucio_update_request(*, created_by='evgen_rucio'):
    """Publish an evgen_rucio_update request to the prod-ops agent, which
    assimilates the JLab Rucio EVGEN inventory (epic:/EVGEN/*) and resolves each
    PCS evgen Dataset onto metadata['rucio'] in the background, then pushes
    evgen_rucio_ready over the SSE relay. The live JLab fetch + per-dataset match
    is too slow to run inline in a web request, so the web tier only drops the
    message. EVGEN is not campaign-bound, so there is no Campaign precondition.
    Raises ServiceError if the queue is unreachable. See
    docs/EPICPROD_EVGEN_INPUTS.md, docs/EPICPROD_OPS_AGENT.md."""
    import json as _json
    msg = {'msg_type': 'evgen_rucio_update', 'namespace': 'prodops',
           'created_by': created_by}
    from monitor_app.activemq_connection import ActiveMQConnectionManager
    try:
        triggered = ActiveMQConnectionManager().send_message(
            '/queue/epicprod.ops', _json.dumps(msg))
    except Exception as e:
        raise ServiceError(
            f'Could not reach the prod-ops agent queue: {e}', status=503)
    if not triggered:
        raise ServiceError(
            'EVGEN update could not be queued (ops-agent queue unreachable).',
            status=503)


def evgen_convention_paths():
    """The convention-side EVGEN path of every recorded RECO/FULL output
    (the payload's physics-path law: ``/RECO/<campaign>/<config>/<tail>``
    was produced from ``/EVGEN/<tail>``), keyed by path with the produced
    DIDs and tasks that imply it. The EVGEN inputs page's registration
    coverage worklist is this set minus the recorded Rucio inventory; the
    registration action accepts a path from this set."""
    convention = {}
    for t in ProdTask.objects.all():
        for entry in (t.overrides or {}).get('outputs') or []:
            did = str(entry.get('did') or '')
            path = '/' + did.partition(':')[2].lstrip('/') \
                if ':' in did else '/' + did.lstrip('/')
            segs = [s for s in path.split('/') if s]
            if len(segs) > 3 and segs[0] in ('RECO', 'FULL'):
                epath = '/EVGEN/' + '/'.join(segs[3:])
                info = convention.setdefault(
                    epath, {'evgen_path': epath,
                            'xrootd_path': XROOTD_EPIC_BASE + epath,
                            'reco_examples': set(), 'tasks': set()})
                info['reco_examples'].add(path)
                info['tasks'].add(t.composed_name)
    return convention


EVGEN_CONVENTION_PRODUCT_KEY = 'evgen_convention:v2'
EVGEN_COVERAGE_PRODUCT_KEY = 'evgen_coverage:v2'
# The EVGEN sweep refreshes both products as its last step (nightly and
# the Update button), so the TTL is only the safety net for a missed
# sweep: a day plus margin, after which a page load rebuilds behind the
# response per the cached-product contract.
EVGEN_PRODUCT_TTL_SECONDS = 26 * 3600


def evgen_inventory_stamp():
    """``fetched_at`` of the recorded EVGEN Rucio inventory, or None
    when no snapshot is recorded."""
    try:
        with open(_os.path.join(RUCIO_SNAPSHOT_DIR, EVGEN_RUCIO_SNAPSHOT_NAME)) as f:
            return _json.load(f).get('fetched_at')
    except (OSError, ValueError):
        return None


def evgen_convention_paths_cached(*, refresh=False):
    """``evgen_convention_paths`` as a cached product under one fixed key
    (docs/CACHED_PRODUCTS.md): the task-overrides scan is a long build,
    so the coverage worklist and the registration request share the
    stored map, refreshed by the EVGEN sweep as its last step. Same
    shape as the scan, with the example and task sets as sorted lists,
    plus ``_inventory_stamp`` recording the inventory it was built
    against. Returns None only when the first-ever fill is in flight on
    another worker: callers treat None as not ready, never as empty."""
    from monitor_app.cached_product import get_product

    def _build():
        value = {path: {'evgen_path': info['evgen_path'],
                        'xrootd_path': info['xrootd_path'],
                        'reco_examples': sorted(info['reco_examples']),
                        'tasks': sorted(info['tasks'])}
                 for path, info in evgen_convention_paths().items()}
        value['_inventory_stamp'] = evgen_inventory_stamp()
        return value

    product = get_product(EVGEN_CONVENTION_PRODUCT_KEY, _build,
                          ttl_seconds=EVGEN_PRODUCT_TTL_SECONDS,
                          refresh=refresh)
    value = product.get('value')
    if value is None:
        return None
    return {k: v for k, v in value.items() if not k.startswith('_')}


def build_evgen_coverage():
    """The registration worklist: every convention-implied EVGEN path
    the recorded Rucio inventory lacks, with its direct path, one
    produced dataset that implies it, and up to three tasks. A build
    that cannot see the convention map raises, so the product layer
    stores nothing and the last good worklist keeps serving: an empty
    worklist is never stored for want of its input."""
    convention = evgen_convention_paths_cached()
    if convention is None:
        raise ServiceError('EVGEN convention map is not built yet; '
                           'the coverage worklist waits for it')
    registered_paths = evgen_registered_paths()
    missing = []
    for epath in sorted(convention):
        if epath in registered_paths:
            continue
        info = convention[epath]
        missing.append({
            'evgen_path': epath,
            'xrootd_path': info['xrootd_path'],
            'reco_example': sorted(info['reco_examples'])[0],
            'tasks': sorted(info['tasks'])[:3],
        })
    return {'missing': missing, 'total': len(convention),
            'inventory_stamp': evgen_inventory_stamp()}


def evgen_coverage_cached(*, refresh=False):
    """The registration worklist as a cached product under one fixed
    key; the page serves it as stored and never builds in the request
    path. Returns the ``get_product`` result: ``value`` is None only
    while the first-ever fill is in flight on another worker."""
    from monitor_app.cached_product import get_product
    return get_product(EVGEN_COVERAGE_PRODUCT_KEY, build_evgen_coverage,
                       ttl_seconds=EVGEN_PRODUCT_TTL_SECONDS,
                       refresh=refresh)


def refresh_evgen_coverage_products():
    """Rebuild the convention map and then the coverage worklist,
    synchronously and in that order: the EVGEN sweep's last step, so a
    fresh worklist exists before anyone loads the page. Returns a
    summary; raises ServiceError when either build fails."""
    convention = evgen_convention_paths_cached(refresh=True)
    if convention is None:
        raise ServiceError('EVGEN convention map refresh did not land')
    product = evgen_coverage_cached(refresh=True)
    value = product.get('value')
    if value is None or product.get('refreshing'):
        raise ServiceError('EVGEN coverage worklist refresh did not land '
                           '(another build held the lock)')
    return {'convention_paths': len(convention),
            'coverage_total': value.get('total', 0),
            'coverage_missing': len(value.get('missing') or []),
            'built_at': (product['built_at'].isoformat()
                         if product.get('built_at') else None)}


def evgen_registered_paths():
    """EVGEN paths in the recorded JLab Rucio inventory (the evgen-rucio
    snapshot the EVGEN update writes); empty when none is recorded."""
    snap_path = _os.path.join(RUCIO_SNAPSHOT_DIR, EVGEN_RUCIO_SNAPSHOT_NAME)
    try:
        with open(snap_path) as f:
            records = _json.load(f).get('datasets') or []
    except FileNotFoundError:
        return set()
    paths = set()
    for record in records:
        did = str(_rucio_evgen_entry(record)['did'] or '')
        paths.add('/' + did.partition(':')[2].lstrip('/')
                  if ':' in did else '/' + did.lstrip('/'))
    return paths


def _definition_tails():
    """Lower-cased EVGEN tails named by the dataset definitions snapshot
    (definitions_sweep.py); empty when no sweep has run."""
    from .definitions_sweep import SNAPSHOT_NAME
    try:
        with open(_os.path.join(RUCIO_SNAPSHOT_DIR, SNAPSHOT_NAME)) as f:
            defs = _json.load(f).get('definitions') or []
    except FileNotFoundError:
        return set()
    return {str(d.get('tail') or '') for d in defs}


_EVGEN_PATH_OK = _re.compile(r'^/EVGEN/[A-Za-z0-9._=+\-/]+$')


def normalize_evgen_path(raw):
    """``/EVGEN/...`` from any form the page accepts: the DID tail, the
    ``epic:`` DID, a door path (``/cache/eic/EPIC``, the legacy
    ``/volatile/eic/EPIC``, or the OSDF ``/jlab-osdf-ro/eic/EPIC/cache``
    or ``.../volatile``), or the full ``root://`` URL of any of them.
    Raises ServiceError(400) for anything else."""
    p = str(raw or '').strip()
    if '://' in p:
        rest = p.split('://', 1)[1]            # host[:port]/path
        p = '/' + rest.partition('/')[2].lstrip('/')
    if p.startswith('epic:'):
        p = p[len('epic:'):]
    p = split_door_prefix(p, OSDF_PATHS + DOOR_PREFIXES)[1]
    p = '/' + p.strip('/')
    if (not _EVGEN_PATH_OK.match(p) or '..' in p or '//' in p
            or len(p.split('/')) < 4):
        raise ServiceError(f'not an EVGEN path: {str(raw or "").strip()!r}',
                           status=400)
    return p


def evgen_register_request(*, path, created_by, convention=None):
    """Queue the registration of one EVGEN input directory in JLab Rucio
    (the EVGEN inputs page's "Register in Rucio" action). The web tier
    holds no credential; this validates, then publishes an
    ``evgen_register`` message to the prod-ops agent, whose doer lists the
    directory on the JLab door, takes sizes and checksums from the door,
    registers ``epic:/EVGEN/...`` datasets at EIC-XRD as ``eicprod``, and
    re-assimilates the inventory; the agent pushes ``evgen_register_ready``
    and then ``evgen_rucio_ready`` over the SSE relay.

    Validation before a DID is minted: the normalized path must not be in
    the recorded inventory (409), must not be marked obsolete (400), and
    must be a known EVGEN path or a directory above known paths: known is
    one produced data implies (the coverage worklist,
    ``evgen_convention_paths``, passed in as ``convention`` when the caller
    has it) or one the dataset definitions name (400 otherwise).
    Returns the normalized path. See docs/EPICPROD_EVGEN_INPUTS.md
    § Registration."""
    p = normalize_evgen_path(path)
    if p in evgen_registered_paths():
        raise ServiceError(f'{p} is already registered (epic:{p})', status=409)
    mark = EvgenMark.objects.filter(path=p, obsolete=True).first()
    if mark:
        raise ServiceError(
            f'{p} is marked obsolete by {mark.set_by}: {mark.comment}',
            status=400)
    # Known: the path itself, or a directory above known paths (one
    # registration of a family, e.g. a generator-version directory, yields
    # one dataset per subdirectory holding files, as the reference scripts
    # do). Compared as directories, so /EVGEN/DIS/NC/10x1 never claims
    # /EVGEN/DIS/NC/10x100.
    known_paths = set(convention if convention is not None
                      else evgen_convention_paths())
    prefix = p + '/'
    known = p in known_paths or any(k.startswith(prefix) for k in known_paths)
    if not known:
        tail = p[len('/EVGEN/'):].lower()
        tails = _definition_tails()
        known = tail in tails or any(t.startswith(tail + '/') for t in tails)
    if not known:
        # A sample new to the record: its files are on the door before any
        # definition or produced data names it, so the door is asked.
        on_door = evgen_door_directory_exists(p)
        if on_door is None:
            raise ServiceError(
                f'{p} is neither implied by produced data nor named by a '
                f'dataset definition, and the input door could not be asked '
                f'whether it exists; try again, or define the dataset first',
                status=503)
        if not on_door:
            raise ServiceError(
                f'{p} is neither implied by produced data nor named by a '
                f'dataset definition, and is not a directory on the input '
                f'door ({XROOTD_EPIC_BASE}{p}); registration is limited to '
                f'EVGEN directories that exist',
                status=400)
    msg = {'msg_type': 'evgen_register', 'namespace': 'prodops',
           'path': p, 'created_by': created_by}
    from monitor_app.activemq_connection import ActiveMQConnectionManager
    try:
        triggered = ActiveMQConnectionManager().send_message(
            '/queue/epicprod.ops', _json.dumps(msg))
    except Exception as e:
        raise ServiceError(
            f'Could not reach the prod-ops agent queue: {e}', status=503)
    if not triggered:
        raise ServiceError(
            'Registration could not be queued (ops-agent queue unreachable).',
            status=503)
    return p


def questionnaire_match_update_request(*, created_by='questionnaire_match'):
    """Publish a questionnaire_match_update request to the prod-ops agent.

    The agent rebuilds the task-local inverse cache from
    Questionnaire.data['prod_matches'] and then pushes
    questionnaire_match_ready over the SSE relay. Catalog rendering reads the
    cache from task overrides and does not scan questionnaires inline.
    """
    import json as _json
    msg = {'msg_type': 'questionnaire_match_update', 'namespace': 'prodops',
           'created_by': created_by}
    from monitor_app.activemq_connection import ActiveMQConnectionManager
    try:
        triggered = ActiveMQConnectionManager().send_message(
            '/queue/epicprod.ops', _json.dumps(msg))
    except Exception as e:
        raise ServiceError(
            f'Could not reach the prod-ops agent queue: {e}', status=503)
    if not triggered:
        raise ServiceError(
            'Questionnaire match update could not be queued '
            '(ops-agent queue unreachable).',
            status=503)


def campaign_progress_refresh_request(*, created_by='progress_refresh'):
    """Publish a campaign_progress_refresh request to the prod-ops agent.

    The agent rebuilds the current campaign's PanDA progress snapshot and the
    rendered progress table cache, then pushes campaign_progress_ready over SSE.
    Page GETs only read cache.
    """
    import json as _json
    if not Campaign.objects.filter(lifecycle='current').exists():
        raise ServiceError('No current Campaign defined in PCS.', status=400)
    msg = {'msg_type': 'campaign_progress_refresh', 'namespace': 'prodops',
           'created_by': created_by}
    from monitor_app.activemq_connection import ActiveMQConnectionManager
    try:
        triggered = ActiveMQConnectionManager().send_message(
            '/queue/epicprod.ops', _json.dumps(msg))
    except Exception as e:
        raise ServiceError(
            f'Could not reach the prod-ops agent queue: {e}', status=503)
    if not triggered:
        raise ServiceError(
            'Progress refresh could not be queued (ops-agent queue unreachable).',
            status=503)


def catalog_import_request(source, *, created_by='catalog_import'):
    """Publish a catalog import request to the prod-ops agent, which runs the
    import in the background and pushes catalog_import_ready over the SSE relay.
    The epic-prod past import walks ~4900 datasets — too slow to run inline in a
    web request (it times the gateway out), so the web tier only drops the
    message. ``source`` is 'csv' (the current default_datasets.csv) or
    'epic-prod' (the past/future FULL+RECO output). Raises ServiceError on a bad
    source or an unreachable queue. See docs/EPICPROD_OPS_AGENT.md, SSE_PUSH.md."""
    import json as _json
    if source not in ('csv', 'epic-prod'):
        raise ServiceError(f'Unknown catalog import source {source!r}.', status=400)
    msg = {'msg_type': 'catalog_import', 'source': source,
           'namespace': 'prodops', 'created_by': created_by}
    from monitor_app.activemq_connection import ActiveMQConnectionManager
    try:
        triggered = ActiveMQConnectionManager().send_message(
            '/queue/epicprod.ops', _json.dumps(msg))
    except Exception as e:
        raise ServiceError(
            f'Could not reach the prod-ops agent queue: {e}', status=503)
    if not triggered:
        raise ServiceError(
            'Catalog import could not be queued (ops-agent queue unreachable).',
            status=503)


# ---------------------------------------------------------------------------
# Validation interface (EPICPROD_VALIDATION.md § REST interface)
# ---------------------------------------------------------------------------

VALIDATION_STATUSES = ('pending', 'running', 'validated', 'failed')


def resolve_campaign(value):
    """Resolve a campaign argument to its Campaign row. A three-part
    detector version is accepted and truncated to its campaign family."""
    family = campaign_family(str(value or '').strip())
    campaign = Campaign.objects.filter(name=family).first()
    if campaign is None:
        raise ServiceError(f'No campaign {family!r}.', status=404)
    return campaign


def _publish_prodops(msg):
    """One message on the ops agent's queue; the web tier holds no
    credential and does the work through no path of its own."""
    from monitor_app.activemq_connection import ActiveMQConnectionManager
    try:
        ActiveMQConnectionManager().send_message('/queue/epicprod.ops', _json.dumps(msg))
    except Exception as e:
        raise ServiceError(f'Could not reach the prod-ops agent queue: {e}', status=503)


def prodtask_check_content_request(*, task, changed_by=''):
    """Ask the ops agent to reconcile this task's datasets against the
    production record now (EPICPROD_VALIDATION.md, Content validation).
    The finding lands in the store the compose page reads, and
    content_validated is pushed when it does."""
    from monitor_app.epicprod_logging import log_epicprod_action
    name = task.composed_name or task.name
    _publish_prodops({'msg_type': 'content_validate', 'namespace': 'prodops',
                      'task': name, 'created_by': changed_by})
    log_epicprod_action(
        'web', 'content_check_requested',
        subject_type='campaign_task', subject_key=name,
        username=changed_by, sublevel='low', live_default=False)
    return {'task': name, 'queued': True}


def prodtask_accept_content_request(*, task, dataset, changed_by):
    """Queue the operator's acceptance of one dataset's content: detach
    what does not belong, affirm the record, count the recorded events.
    Refused from the stored finding when acceptance would be refused, so a
    click whose outcome is known is never fired; the doer reconciles live
    before it acts in any case."""
    from monitor_app.epicprod_logging import log_epicprod_action
    from . import content_validation
    name = task.composed_name or task.name
    dataset = str(dataset or '').split(':', 1)[-1]
    if not dataset:
        raise ServiceError('dataset is required')
    state = content_validation.stored_findings(task)
    finding = next((f for f in state['findings']
                    if f.get('dataset') == dataset), None)
    if finding is None:
        raise ServiceError(
            f'no stored finding for {dataset}; check the content first', status=409)
    plan = finding['plan']
    if not plan['acceptable']:
        raise ServiceError('acceptance refused: ' + '; '.join(plan['refusals']),
                           status=409)
    _publish_prodops({'msg_type': 'content_accept', 'namespace': 'prodops',
                      'task_name': name, 'dataset': dataset,
                      'owner': task.created_by, 'requested_by': changed_by})
    log_epicprod_action(
        'web', 'content_accept_requested',
        subject_type='campaign_task', subject_key=name,
        username=changed_by, sublevel='normal', live_default=True,
        dataset=dataset, detach=len(plan['detach']),
        delivered_events=plan['delivered_events'])
    return {'task': name, 'dataset': dataset, 'queued': True, 'plan': plan}


def prodtask_record_content_acceptance(*, task, dataset, delivered_events,
                                       units=0, affirmed=0, detached=None,
                                       checked_at='', accepted_by='',
                                       changed_by=''):
    """Record an acceptance on the sample's dataset rows, beside the
    validation stamp, keyed by dataset because a task's outputs span try
    namespaces. This endpoint is the single writer of the acceptance; the
    doer posts here after the detach is verified in the catalog."""
    from monitor_app.epicprod_logging import log_epicprod_action
    name = task.composed_name or task.name
    dataset = str(dataset or '').split(':', 1)[-1]
    if not dataset:
        raise ServiceError('dataset is required')
    try:
        events = int(delivered_events)
    except (TypeError, ValueError):
        raise ServiceError('delivered_events must be an integer')
    stamp = {
        'accepted_at': _timezone.now().isoformat(),
        'accepted_by': str(accepted_by or changed_by),
        'delivered_events': events,
        'units': int(units or 0),
        'affirmed': int(affirmed or 0),
        'detached': [str(d) for d in (detached or [])],
        'checked_at': str(checked_at or ''),
    }
    rows = (Dataset.objects.filter(composed_name=name) if task.composed_name
            else Dataset.objects.filter(pk=task.dataset_id))
    with transaction.atomic():
        for ds in rows:
            md = ds.get_metadata()
            content = dict(md.get('content') or {})
            content[dataset] = stamp
            md['content'] = content
            Dataset.objects.filter(pk=ds.pk).update(metadata=md)
    log_epicprod_action(
        'web', 'content_accepted',
        subject_type='campaign_task', subject_key=name,
        username=stamp['accepted_by'], sublevel='normal', live_default=True,
        dataset=dataset, delivered_events=events,
        detached=len(stamp['detached']), affirmed=stamp['affirmed'])
    return {'task': name, 'dataset': dataset, 'acceptance': stamp}


def _sample_accepted_events(task):
    """The sum of recorded per-file counts over the sample's accepted
    datasets, or None when no dataset of the sample has been accepted
    (EPICPROD_VALIDATION.md, Content validation)."""
    from . import content_validation
    acceptances = content_validation.acceptances_of(task)
    if not acceptances:
        return None
    return sum(int(a.get('delivered_events') or 0) for a in acceptances.values())


def _sample_unique_outputs(task):
    """Unique produced outputs by DID, most recently checked record wins —
    the delivery accounting rule (snapper_delivery)."""
    unique = {}
    for output in task.outputs:
        did = str(output.get('did') or '').strip()
        if not did:
            continue
        checked = str(output.get('checked_at') or '')
        prior = unique.get(did)
        if prior is None or checked >= prior[0]:
            unique[did] = (checked, output)
    return [entry for _checked, entry in unique.values()]


def _sample_events_per_file(task):
    """The configured events/job is the events per output file
    (CAMPAIGN_DELIVERY.md § The events source)."""
    config = task.get_effective_config()
    try:
        return int((config.get('data') or {}).get('events_per_job'))
    except (TypeError, ValueError):
        return None


def _sample_event_target(head, projection=None):
    """Expected events for a sample: the edition's curated target, else the
    largest PC-anchored request, else None — the recorded precedence chain
    (CAMPAIGN_DELIVERY.md)."""
    if head.expected_events is not None:
        return head.expected_events, head.expected_events_source or 'included'
    if projection is None:
        projection = pc_request_projection([head])
    anchored = [r.nevents for r in projection.get(head.composed_name, ())
                if r.nevents]
    if anchored:
        return max(anchored), 'requested'
    return None, ''


def sample_completion_payload(task, *, projection=None, latest_result=...):
    """The availability-signal body for one sample, served by the completion
    endpoints (EPICPROD_VALIDATION.md § Completion pull). ``complete`` is
    tri-state: yes/no on the event basis when both delivered events and a
    target are known, unknown otherwise."""
    head = task.dataset
    composed = task.composed_name
    family = (head.campaign.name if head.campaign_id
              else campaign_family(head.detector_version))
    outputs = _sample_unique_outputs(task)
    files = sum(_to_int(o.get('file_count'), 0) for o in outputs)
    events_per_file = _sample_events_per_file(task)
    events = files * events_per_file if events_per_file else None
    events_source = 'configured' if events is not None else ''
    # An accepted sample's count is the sum of recorded per-file counts;
    # files times the configured events per job stands only until then.
    accepted = _sample_accepted_events(task)
    if accepted is not None:
        events, events_source = accepted, 'accepted'
    target, target_source = _sample_event_target(head, projection)
    if latest_result is ...:
        latest_result = (ValidationResult.objects.filter(sample=composed)
                         .order_by('-revision', '-received_at').first())
    if events is not None and target:
        complete = 'yes' if events >= target else 'no'
        basis = 'events'
    else:
        complete = 'unknown'
        basis = ''
    from django.urls import reverse
    return {
        'sample': composed,
        'campaign': family,
        'revision': latest_result.revision if latest_result else 1,
        'events_delivered': events,
        'events_delivered_source': events_source,
        'event_target': target,
        'event_target_source': target_source,
        'complete': complete,
        'completion_basis': basis,
        'rucio': sorted(str(o.get('did')) for o in outputs),
        'catalog_url': reverse('pcs:validation_campaign_catalog',
                               args=[family]),
    }


def _campaign_sample_tasks(campaign):
    """Head Dataset rows and their tasks for a campaign, keyed the way the
    delivery projection keys them (one entry per composed name, head row
    first)."""
    heads = list(
        Dataset.objects.filter(campaign=campaign)
        .select_related('physics_tag', 'evgen_tag', 'simu_tag', 'reco_tag',
                        'background_tag', 'physics_config')
        .order_by('composed_name', 'block_num', 'pk')
        .distinct('composed_name'))
    tasks = {t.dataset.composed_name: t for t in
             ProdTask.objects.filter(dataset__campaign=campaign)
             .select_related('dataset', 'prod_config', 'request')}
    return heads, tasks


def campaign_completion_payload(campaign_value):
    """Per-sample completion for a campaign (EPICPROD_VALIDATION.md)."""
    campaign = resolve_campaign(campaign_value)
    heads, tasks = _campaign_sample_tasks(campaign)
    heads = [h for h in heads if h.composed_name in tasks]
    projection = pc_request_projection(heads)
    latest = {}
    names = [h.composed_name for h in heads]
    for row in (ValidationResult.objects.filter(sample__in=names)
                .order_by('sample', '-revision', '-received_at')):
        latest.setdefault(row.sample, row)
    samples = [
        sample_completion_payload(
            tasks[h.composed_name], projection=projection,
            latest_result=latest.get(h.composed_name))
        for h in heads
    ]
    return {'campaign': campaign.name, 'sample_count': len(samples),
            'samples': samples}


def campaign_catalog_payload(campaign_value):
    """The campaign catalog document: the complete machine-readable
    description of a campaign and its samples served at
    /api/v1/campaigns/{campaign}/catalog/ (EPICPROD_VALIDATION.md)."""
    from django.urls import reverse

    campaign = resolve_campaign(campaign_value)
    heads, tasks = _campaign_sample_tasks(campaign)

    def tag_entry(tag):
        if tag is None:
            return None
        return {'label': tag.tag_label, 'description': tag.description,
                'parameters': tag.parameters or {}}

    samples = []
    for head in heads:
        task = tasks.get(head.composed_name)
        request_row = task.request if task is not None and task.request_id else None
        outputs = _sample_unique_outputs(task) if task is not None else []
        samples.append({
            'sample': head.composed_name,
            'campaign': campaign.name,
            'detector_version': head.detector_version,
            'detector_config': head.detector_config,
            'physics_config': (head.physics_config.label
                               if head.physics_config_id else ''),
            'sample_name': head.sample_name,
            'tags': {
                'physics': tag_entry(head.physics_tag),
                'evgen': tag_entry(head.evgen_tag),
                'simu': tag_entry(head.simu_tag),
                'reco': tag_entry(head.reco_tag),
                'background': tag_entry(head.background_tag
                                        if head.background_tag_id else None),
            },
            'requestors': (head.physics_config.requestors or []
                           if head.physics_config_id else []),
            'request': ({'requestor': request_row.requestor,
                         'nevents': request_row.nevents,
                         'description': request_row.description}
                        if request_row else None),
            'status': task.status if task is not None else '',
            'propagation': head.propagation,
            'expected_events': {'value': head.expected_events,
                                'source': head.expected_events_source},
            'outputs': [{'did': o.get('did'), 'stage': o.get('stage'),
                         'file_count': o.get('file_count'),
                         'bytes': o.get('bytes'),
                         'complete': o.get('complete', True)}
                        for o in outputs],
            'inputs': [i.get('did') for i in
                       (task.inputs if task is not None else [])
                       if i.get('did')],
            'task_url': (reverse('pcs:prod_task_detail',
                                 args=[head.composed_name])
                         if task is not None else ''),
        })
    return {'campaign': campaign.name,
            'generated_at': _timezone.now().isoformat(),
            'sample_count': len(samples),
            'samples': samples}


def validation_result_receive(payload, *, received_from=''):
    """Store one validation result POSTed by the validation system and
    mirror the newest status onto the sample's Dataset rows
    (EPICPROD_VALIDATION.md § Result notification). Raises ServiceError on
    any malformed field; nothing is dropped silently."""
    from monitor_app.epicprod_logging import log_epicprod_action

    if not isinstance(payload, dict):
        raise ServiceError('body must be a JSON object')
    sample = str(payload.get('sample') or '').strip()
    if not sample:
        raise ServiceError('sample is required')
    try:
        task = resolve_prodtask(sample)
    except ProdTask.DoesNotExist:
        raise ServiceError(f'Unknown sample {sample!r}.', status=404)
    composed = task.composed_name
    status_value = str(payload.get('status') or '').strip()
    if status_value not in VALIDATION_STATUSES:
        raise ServiceError(
            f'status must be one of {", ".join(VALIDATION_STATUSES)}; '
            f'got {status_value!r}')
    try:
        revision = int(payload.get('revision', 1))
    except (TypeError, ValueError):
        raise ServiceError('revision must be a positive integer')
    if revision < 1:
        raise ServiceError('revision must be a positive integer')
    benchmarks = payload.get('benchmarks') or []
    if not isinstance(benchmarks, list):
        raise ServiceError('benchmarks must be a list')
    invalidated = payload.get('invalidated') or []
    if not isinstance(invalidated, list):
        raise ServiceError('invalidated must be a list')
    completed_at = None
    if payload.get('completed_at'):
        completed_at = _parse_datetime(str(payload['completed_at']))
        if completed_at is None:
            raise ServiceError('completed_at must be an ISO-8601 timestamp')
    details_url = str(payload.get('details_url') or '')

    row = ValidationResult.objects.create(
        sample=composed, revision=revision, status=status_value,
        benchmarks=benchmarks, invalidated=invalidated,
        completed_at=completed_at, details_url=details_url,
        raw=payload, received_from=received_from,
    )
    stamp = {'status': status_value, 'revision': revision,
             'received_at': row.received_at.isoformat(),
             'details_url': details_url}
    # Per-row metadata merge: block rows carry row-specific metadata, so
    # the mirror updates each row's dict, pk-scoped to skip Dataset.save()
    # recomputation side effects.
    with transaction.atomic():
        for ds in Dataset.objects.filter(composed_name=composed):
            md = ds.get_metadata()
            md['validation'] = stamp
            Dataset.objects.filter(pk=ds.pk).update(metadata=md)
    log_epicprod_action(
        'web', 'validation_result_received',
        subject_type='campaign_task', subject_key=composed,
        username=received_from, sublevel='normal', live_default=True,
        status=status_value, revision=revision)
    return {'sample': composed, 'revision': revision, 'status': status_value,
            'received_at': row.received_at.isoformat()}


# ── Campaign plan (CONTINUOUS_PRODUCTION.md, Campaign assembly) ─────────

# Plan-level dispositions: what a future campaign does with one physics
# configuration. Distinct from the edition-level propagation states —
# the plan exists before any edition does.
CAMPAIGN_PLAN_DISPOSITIONS = ('include', 'defer', 'retire')


def campaign_plan_get(campaign_name):
    """The campaign's plan document: {pc label: entry}, from
    ``Campaign.data['plan']``. Empty when the campaign or plan is
    absent."""
    campaign = Campaign.objects.filter(name=campaign_name).first()
    if campaign is None:
        return {}
    return dict((campaign.data or {}).get('plan') or {})


def campaign_withdrawn_editions(campaign_name):
    """{edition: mark} from ``Campaign.data['withdrawn_editions']``.
    A withdrawn edition's outputs are test-only: its rows carry the
    withdrawn label and its tasks leave the completion aggregates.
    Each mark records note, by, and at."""
    campaign = Campaign.objects.filter(name=campaign_name).first()
    if campaign is None:
        return {}
    return dict((campaign.data or {}).get('withdrawn_editions') or {})


def campaign_edition_set_withdrawn(campaign_name, edition, withdrawn, *,
                                   note='', changed_by=''):
    """Mark one edition of the campaign withdrawn (test-only), or clear
    the mark. The edition must belong to the campaign family and name
    at least one dataset. One origin-stamped action-stream event.
    Returns the campaign's withdrawn-editions map."""
    from monitor_app.epicprod_logging import log_epicprod_action

    edition = (edition or '').strip()
    if not edition or campaign_family(edition) != campaign_name:
        raise ServiceError(
            f'{edition!r} is not an edition of campaign {campaign_name}')
    with transaction.atomic():
        campaign = (Campaign.objects.select_for_update()
                    .filter(name=campaign_name).first())
        if campaign is None:
            raise ServiceError(f'no campaign named {campaign_name}')
        if not Dataset.objects.filter(detector_version=edition).exists():
            raise ServiceError(f'no datasets carry edition {edition}')
        data = dict(campaign.data or {})
        marks = dict(data.get('withdrawn_editions') or {})
        if withdrawn:
            marks[edition] = {'note': str(note or ''),
                              'by': changed_by or '',
                              'at': _timezone.now().isoformat()}
        else:
            if edition not in marks:
                raise ServiceError(f'{edition} is not withdrawn')
            marks.pop(edition)
        data['withdrawn_editions'] = marks
        campaign.data = data
        campaign.save(update_fields=['data'])
    log_epicprod_action(
        'web', 'campaign_edition_withdrawn',
        username=changed_by,
        sublevel='normal', live_default=True,
        message=(f'edition {edition} '
                 + ('withdrawn (test-only)' if withdrawn else 'restored')
                 + f' in campaign {campaign_name}'
                 + (f': {note}' if note else '')),
        campaign=campaign_name, edition=edition,
        withdrawn=bool(withdrawn))
    return marks


def plan_entry_anchor(entry):
    """The deterministic staleness projection of a plan entry: the
    decision-bearing fields, ignoring bookkeeping."""
    if not entry:
        return None
    return {'disposition': entry.get('disposition'),
            'target_events': entry.get('target_events'),
            'priority': entry.get('priority')}


def validate_plan_entry(pc_label, entry, require_complete=True):
    """Validate one plan entry. ``require_complete`` enforces the
    approval rule — an include recommendation needs both target_events
    and priority; proposals are validated without it, since filling
    those fields is exactly the reviewer's job."""
    if entry is None:
        return None
    disposition = (entry.get('disposition') or '').strip()
    if disposition not in CAMPAIGN_PLAN_DISPOSITIONS:
        raise ServiceError(
            f'{pc_label}: disposition must be one of '
            f'{", ".join(CAMPAIGN_PLAN_DISPOSITIONS)}; got {disposition!r}')
    out = {'disposition': disposition}
    for field in ('target_events', 'priority'):
        value = entry.get(field)
        if value in (None, ''):
            out[field] = None
            continue
        try:
            out[field] = int(value)
        except (TypeError, ValueError):
            raise ServiceError(f'{pc_label}: {field} must be an integer; '
                               f'got {value!r}')
        if out[field] < 0 and field == 'target_events':
            raise ServiceError(f'{pc_label}: target_events must be >= 0')
    if require_complete and disposition == 'include' and (
            out['target_events'] is None or out['priority'] is None):
        raise ServiceError(
            f'{pc_label}: an include disposition requires both '
            f'target_events and priority')
    out['evidence'] = str(entry.get('evidence') or '')
    return out


def campaign_plan_entries_set(campaign_name, entries, comment, *,
                              changed_by='', origin=None):
    """Set campaign-plan entries — the executor behind plan-proposal
    approvals and hand edits alike (CONTINUOUS_PRODUCTION.md, Campaign
    assembly).

    ``entries`` maps pc label -> entry dict (disposition, target_events,
    priority, evidence) or None to remove the entry (the undo path of a
    creation). Every pc label must name an existing PhysicsConfig.
    The campaign row is created if absent (lifecycle ``future``, the
    model default — the instancing precedent). One transaction under a
    row lock, one origin-stamped ``campaign_plan_set`` action-stream
    event. Returns {'set', 'removed', 'prev', 'log_id'}.
    """
    from monitor_app.epicprod_logging import log_epicprod_action

    from .models import PhysicsConfig

    comment = (comment or '').strip()
    if not comment:
        raise ServiceError('comment is required on every plan change')
    if not entries:
        raise ServiceError('no plan entries supplied')
    if not changed_by:
        raise ServiceError('an authenticated changer is required')
    validated = {}
    for pc_label, entry in entries.items():
        label = (pc_label or '').strip()
        if not label:
            raise ServiceError('empty pc label in plan entries')
        validated[label] = validate_plan_entry(label, entry)
    known = set(PhysicsConfig.objects
                .filter(label__in=validated)
                .values_list('label', flat=True))
    unknown = sorted(set(validated) - known)
    if unknown:
        raise ServiceError(
            f'unknown physics configuration(s): {", ".join(unknown[:5])}'
            + (f' and {len(unknown) - 5} more' if len(unknown) > 5 else ''))

    now = _timezone.now().isoformat()
    set_labels, removed_labels, prev = [], [], {}
    with transaction.atomic():
        campaign = (Campaign.objects.select_for_update()
                    .filter(name=campaign_name).first())
        if campaign is None:
            campaign = Campaign.objects.create(
                name=campaign_name, created_by=changed_by)
        data = dict(campaign.data or {})
        plan = dict(data.get('plan') or {})
        for label, entry in validated.items():
            prev[label] = plan_entry_anchor(plan.get(label))
            if entry is None:
                if label in plan:
                    plan.pop(label)
                    removed_labels.append(label)
                continue
            plan[label] = {**entry, 'comment': comment,
                           'updated_by': changed_by, 'updated_at': now}
            set_labels.append(label)
        data['plan'] = plan
        campaign.data = data
        campaign.save(update_fields=['data', 'updated_at'])

    origin = origin or {}
    log_id = log_epicprod_action(
        'web', 'campaign_plan_set',
        subject_type='campaign', subject_key=campaign_name,
        username=changed_by, sublevel='normal', live_default=True,
        message=(f'campaign plan {campaign_name}: {len(set_labels)} '
                 f'entr(ies) set, {len(removed_labels)} removed: {comment}'),
        entries_set=len(set_labels), entries_removed=len(removed_labels),
        **{f'origin_{k}': v for k, v in origin.items()},
    )
    return {'set': set_labels, 'removed': removed_labels, 'prev': prev,
            'log_id': log_id}


# ── standard production configuration per campaign edition ──────────────
# The executor behind scripts/create_standard_prodconfig.py and the
# standard_config proposal, the remedy of a campaign-configuration ping
# (swf-monitor docs/AI_PROPOSALS.md, docs/PINGS.md § Pings with a remedy).

STANDARD_CONFIG_TEMPLATE = '26.03.0 Standard Production'
# New production output goes to JLab's store (Torre Wenaus, 2026-10-28: BNL-XRD
# at the edge of its useful space); BNL-XRD stays the payload's stash for a
# catalog outage.
STANDARD_CONFIG_RSE = 'EIC-XRD'
# The log store production writes to, paired with the output RSE in the
# production line PCS ingested (OUT_RSE=BNL-XRD LOG_RSE=EIC-XRD-LOG). Named
# here rather than left to the template row: unset, it reached the payload
# empty, which spent every job's first log upload on a placeholder that is not
# a storage element. Verified writable 2026-09-07 from the production
# container with the job's own eicprod proxy.
STANDARD_CONFIG_LOG_RSE = 'EIC-XRD-LOG'
STANDARD_CONFIG_CLONE_FIELDS = (
    'bg_mixing', 'bg_cross_section', 'bg_evtgen_file',
    'copy_reco', 'copy_full', 'copy_log', 'use_rucio',
    'condor_template', 'events_per_task', 'target_hours_per_job',
    'panda_queue', 'panda_resource_type', 'panda_site',
    'panda_working_group', 'rucio_replication_rules', 'data',
)
EDITION_RE = _re.compile(r'^\d\d\.\d\d\.\d+$')


def standard_prodconfig_name(edition):
    return f'{edition} Standard Production'


def standard_prodconfig_values(edition):
    """The values ``<edition> Standard Production`` takes: the template's
    production fields with the edition's identity, image and tag.
    Raises ServiceError when the edition is malformed or the template is
    missing."""
    edition = str(edition or '').strip()
    if not EDITION_RE.match(edition):
        raise ServiceError(f'not a campaign edition: {edition!r}')
    template = ProdConfig.objects.filter(name=STANDARD_CONFIG_TEMPLATE).first()
    if template is None:
        raise ServiceError(
            f'template configuration {STANDARD_CONFIG_TEMPLATE!r} not found')
    values = {field: getattr(template, field)
              for field in STANDARD_CONFIG_CLONE_FIELDS}
    values.update(
        description=(f'Standard {edition} campaign production config. '
                     f'Signal-only, Rucio output.'),
        jug_xl_tag=f'{edition}-stable',
        container_image=('/cvmfs/singularity.opensciencegrid.org/eicweb/'
                         f'eic_xl:{edition}-stable'),
        rucio_rse=STANDARD_CONFIG_RSE,
    )
    # The cloned data block carries the template's keys; the log store is
    # named here so a new campaign's configuration cannot inherit an unset
    # one from whatever row happens to be the template.
    values['data'] = {**(values.get('data') or {}),
                      'vo': 'epic',
                      'log_rse': STANDARD_CONFIG_LOG_RSE}
    return values


def standard_prodconfig_image_present(edition):
    """Whether the edition's campaign image is published on CVMFS, as
    seen from this host."""
    return _os.path.isdir(
        f'/cvmfs/singularity.opensciencegrid.org/eicweb/eic_xl:{edition}-stable')


def standard_prodconfig_create(edition, *, changed_by, origin=None,
                               ping_title='', dry_run=False):
    """Create ``<edition> Standard Production`` from the template.

    One operator action, the identical call the script and an approved
    proposal make: refuses when the configuration exists, writes it, logs
    one origin-stamped ``standard_prodconfig_create`` event, and, when
    ``ping_title`` names an open ping, marks that ping fulfilled with the
    same origin, so the remedy closes the obligation in one act. With
    ``dry_run`` nothing is written and the values are the preview.
    Returns {name, config_id, log_id, ping_fulfilled, values}."""
    from monitor_app.epicprod_logging import log_epicprod_action

    edition = str(edition or '').strip()
    name = standard_prodconfig_name(edition)
    if ProdConfig.objects.filter(name=name).exists():
        raise ServiceError(f'configuration {name!r} already exists', status=409)
    values = standard_prodconfig_values(edition)
    preview = {k: values[k] for k in
               ('description', 'jug_xl_tag', 'container_image', 'rucio_rse')}
    preview['template'] = STANDARD_CONFIG_TEMPLATE
    preview['image_present'] = standard_prodconfig_image_present(edition)
    if not preview['image_present']:
        # A configuration naming an absent image would fail every job at
        # container start; the edition's image is published before its
        # configuration exists.
        raise ServiceError(
            f'container image {values["container_image"]} is not on CVMFS')
    if dry_run:
        return {'name': name, 'config_id': None, 'log_id': None,
                'ping_fulfilled': None, 'values': preview, 'dry_run': True}
    origin = origin or {}
    if origin.get('kind') == 'ai_proposal':
        origin_attrs = {k: v for k, v in {
            'origin': 'ai_proposal', 'proposer': origin.get('proposer', ''),
            'proposal_ref': origin.get('ref', ''),
            'batch_id': origin.get('batch_id', ''),
            'proposed_at': origin.get('proposed_at', ''),
        }.items() if v}
    else:
        origin_attrs = {'origin': 'manual'}
    config = ProdConfig.objects.create(name=name, created_by=changed_by or 'pcs',
                                       **values)
    # The linked ping is fulfilled before the event is written, so the
    # event carries what this act fulfilled.
    ping_fulfilled = None
    if ping_title:
        from monitor_app import alarms_data
        ping = alarms_data.open_ping_with_title(ping_title)
        if ping is not None:
            try:
                alarms_data.ping_fulfil_execute(
                    ping.id, changed_by=changed_by or 'pcs', origin=origin)
                ping_fulfilled = ping.id
            except alarms_data.PingError as exc:
                _log.error('standard_prodconfig_create %s: ping %r not '
                           'fulfilled: %s', name, ping_title, exc)
    log_id = log_epicprod_action(
        'web', 'standard_prodconfig_create', subject_type='prod_config',
        subject_key=name, subject_label=name, username=changed_by or '',
        sublevel='normal', live_default=True, config_id=config.pk,
        edition=edition, template=STANDARD_CONFIG_TEMPLATE,
        container_image=values['container_image'], url='/pcs/',
        ping_title=ping_title, ping_fulfilled=str(ping_fulfilled or ''),
        **origin_attrs)
    return {'name': name, 'config_id': config.pk, 'log_id': log_id,
            'ping_fulfilled': ping_fulfilled, 'values': preview}


# ── Log upload grants ────────────────────────────────────────────────────────
# A pilot whose log transfer failed holds the log in the stage-out bucket
# (docs/LOG_STAGEOUT_FALLBACK.md). It carries no credential: it asks here, the
# job is checked against the PanDA record, and the production operations agent
# signs a POST for exactly that log's object. The grant is served from the
# shared cache the agent writes; the web tier holds no credential.

LOG_GRANT_LIVE_STATES = ('starting', 'running', 'transferring', 'holding')
LOG_GRANT_MIN_REMAINING_S = 3600
LOG_GRANT_RETRY_AFTER_S = 10
_LOG_GRANT_NAME = _re.compile(r'^[A-Za-z0-9_.\-]{1,250}$')


def _log_grant_path(pandaid):
    root = getattr(_settings, 'SWF_TMP_DIR', '/data/swf-tmp')
    return _os.path.join(root, 'log-grants', f'{int(pandaid)}.json')


def log_grant_request(pandaid, lfn):
    """The upload grant for a live job's log, or a request for one.

    Returns (http_status, body): 200 with the grant (url, fields, key,
    expires_at), 202 while the agent signs it, 404 when the job is not live
    or the file is not its log, 400 for a malformed request, 503 when the
    agent cannot be reached.
    """
    import time as _time
    try:
        pandaid = int(pandaid)
    except (TypeError, ValueError):
        return 400, {'detail': 'pandaid must be an integer'}
    if not isinstance(lfn, str) or not _LOG_GRANT_NAME.match(lfn):
        return 400, {'detail': 'lfn must be a plain file name'}

    from monitor_app.panda.constants import PANDA_SCHEMA
    sql = f'''
        SELECT j."jobstatus", j."computingsite", f."dataset"
        FROM "{PANDA_SCHEMA}"."jobsactive4" j
        JOIN "{PANDA_SCHEMA}"."filestable4" f ON f."pandaid" = j."pandaid"
        WHERE j."pandaid" = %s AND f."lfn" = %s AND f."type" = 'log'
    '''
    with connections['panda'].cursor() as cursor:
        cursor.execute(sql, [pandaid, lfn])
        row = cursor.fetchone()
    if not row:
        return 404, {'detail': f'no live job {pandaid} with log {lfn}'}
    jobstatus, site, dataset = row
    if jobstatus not in LOG_GRANT_LIVE_STATES:
        return 404, {'detail': f'job {pandaid} is {jobstatus}, not live'}
    if not (site and dataset and _LOG_GRANT_NAME.match(site) and _LOG_GRANT_NAME.match(dataset)):
        return 404, {'detail': f'job {pandaid} has no usable site or log dataset'}

    try:
        with open(_log_grant_path(pandaid)) as fp:
            grant = _json.load(fp)
    except (OSError, ValueError):
        grant = None
    if (grant and grant.get('lfn') == lfn
            and grant.get('expires_at', 0) > _time.time() + LOG_GRANT_MIN_REMAINING_S):
        return 200, {k: grant[k] for k in ('url', 'fields', 'key', 'expires_at')}

    msg = {'msg_type': 'log_grant', 'namespace': 'prodops', 'pandaid': str(pandaid),
           'lfn': lfn, 'site': site, 'dataset': dataset}
    from monitor_app.activemq_connection import ActiveMQConnectionManager
    try:
        triggered = ActiveMQConnectionManager().send_message('/queue/epicprod.ops', _json.dumps(msg))
    except Exception as e:
        _logging.getLogger(__name__).error(f'log grant trigger failed for job {pandaid}: {e}')
        triggered = False
    if not triggered:
        return 503, {'detail': 'the production operations agent cannot be reached'}
    return 202, {'status': 'pending', 'retry_after': LOG_GRANT_RETRY_AFTER_S}
