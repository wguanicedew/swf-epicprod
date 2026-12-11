"""Build the campaign delivered-data daily record from JLab Rucio
(CAMPAIGN_DELIVERY.md, Ongoing production).

The Snapper campaign view's curves draw from one daily registered-basis
record: per ET calendar day and physics configuration, the day's
arrived files/bytes/events and the running cumulative, keyed to PCs
through the PCS task output records, events joined from the measurement
store (analytics/file_events.py). Each build is a full idempotent
reconstruction from the complete Rucio file inventory: prior daily
snaps are removed and every complete ET day through yesterday is
rewritten, so newly measured events and newly mapped locations refine
the whole history on every run. One snap per day, stamped at ET day
end, capture policy ``delivery-daily-v1``.

Runs nightly as a ``catalog_sync`` chain step (the prod-ops agent's
``delivery-daily-rebuild.py`` doer); runnable by hand through
``scripts/backfill_delivery_history.py``.
"""

import datetime as dt
import json
import sqlite3
import ssl
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from zoneinfo import ZoneInfo

ROOTS = ('/RECO', '/SIMU')
SEARCH_EPOCH = '2026-01-01T00:00:00'
BULK_CHUNK = 500
# Bulk metadata requests in flight at once against JLab Rucio.
BULK_CONNECTIONS = 4
CAPTURE_POLICY = 'delivery-daily-v1'
# Prior generations removed on every rebuild: the original hand-run
# backfill label and the current one.
REPLACED_POLICIES = ('backfill-v1', CAPTURE_POLICY)
ET = ZoneInfo('America/New_York')


def _bulkmeta(token, names, scope='epic'):
    from pcs.services import JLAB_RUCIO_URL

    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    body = json.dumps({'dids': [{'scope': scope, 'name': n}
                                for n in names]}).encode()
    req = urllib.request.Request(JLAB_RUCIO_URL + '/dids/bulkmeta',
                                 data=body, method='POST')
    req.add_header('X-Rucio-Auth-Token', token)
    req.add_header('Content-Type', 'application/json')
    text = urllib.request.urlopen(req, context=ctx, timeout=120).read()
    return [json.loads(line) for line in text.decode().splitlines()
            if line.strip()]


def target_campaigns():
    """Campaigns the daily record covers: every campaign already in
    the record (recorded history is never dropped), the current and
    last lifecycle slots, and any campaign currently producing (fresh
    Rucio arrivals). Bounded by construction: the metadata pass scales
    with active campaigns, not the full catalog."""
    from pcs.models import Campaign
    from snapper_ai.models import SystemSnap

    from .rollup import producing_campaigns

    names = set(Campaign.objects
                .filter(lifecycle__in=('current', 'last'))
                .values_list('name', flat=True))
    names.update(camp.name for camp, _ in producing_campaigns())
    newest = (SystemSnap.objects
              .filter(scope='epicprod',
                      capture_policy__in=REPLACED_POLICIES)
              .order_by('-snap_time').first())
    if newest:
        data = (((newest.state or {}).get('components') or {})
                .get('delivery') or {}).get('data') or {}
        names.update((data.get('campaigns') or {}).keys())
    return tuple(sorted(names))


def load_file_events():
    """{file DID name: events} from the measurement store written by
    analytics/file_events.py; empty (with a warning) when absent — the
    record then reports every file as unmeasured."""
    import os
    import sqlite3

    from .file_events import DEFAULT_DB

    if not os.path.exists(DEFAULT_DB):
        print(f'WARNING: no events store at {DEFAULT_DB}; '
              f'events will read as unmeasured')
        return {}
    db = sqlite3.connect(DEFAULT_DB)
    out = dict(db.execute('SELECT name, events FROM file_events'
                          ' WHERE events IS NOT NULL'))
    db.close()
    print(f'events store: {len(out)} files carry measured events')
    return out


def collect_files(campaigns, limit_files=0, *, mapped=None, today=None,
                  files=None):
    """{(location, ET day): {'files','bytes','events','unmeasured'}}
    per campaign from the Rucio inventory, plus {unknown family: file
    count} for files whose campaign has no catalog row — reported,
    never dropped silently. ``limit_files`` caps the metadata pass for
    fast validation runs; a capped build is partial by construction.
    ``mapped`` (the dataset paths a task output maps, ``location_map``)
    and ``today`` (the ET day the build runs on, not yet complete) bound
    which copy of a row may stand for it (``count_each_row_once``).
    ``files``, a list, receives every delivered file the counts were
    made from or left out of as superseded by another copy of their
    row: (name,
    registered, ET day, bytes, events or None, whether it stands for
    its row)."""
    from pcs.services import (_jlab_rucio_auth, _jlab_rucio_get, _ndjson,
                              campaign_family)

    token = _jlab_rucio_auth()
    # One search per root and target campaign family: the pattern
    # covers the family's patch-level versions, and the stream carries
    # only the target campaigns' files instead of the full roots.
    names = []
    for root in ROOTS:
        for family in campaigns:
            found = _ndjson(_jlab_rucio_get(
                '/dids/epic/dids/search', token,
                type='file', created_after=SEARCH_EPOCH,
                name=f'{root}/{family}*'))
            names.extend(n for n in found if isinstance(n, str))
    wanted, unknown = {}, {}
    for name in names:
        segs = name.split('/')
        if len(segs) < 4 or not segs[2]:
            continue
        family = campaign_family(segs[2])
        if family in campaigns:
            wanted[name] = family
        else:
            unknown[family] = unknown.get(family, 0) + 1
    # Delivered means attached to its dataset (file_events.attached_names):
    # the name search also returns the DIDs failed uploads leave behind.
    from .file_events import delivered_names

    wanted, unattached = delivered_names(
        lambda path, **q: _jlab_rucio_get(path, token, **q), wanted)
    print(f'inventory: {len(names)} files under roots, '
          f'{len(wanted)} delivered in catalog campaigns, '
          f'{sum(unattached.values())} named but attached to no dataset '
          f'(failed uploads) left out')

    file_events = load_file_events()
    ordered = sorted(wanted)
    if limit_files:
        ordered = ordered[:int(limit_files)]
        print(f'capped at {len(ordered)} of {len(wanted)} files '
              f'(validation run)')
    # A file DID's registration time and size do not change, so a file the
    # previous build's basis holds takes them from there; Rucio is read
    # only for the rest, BULK_CONNECTIONS requests at a time. Reading all
    # three million files one request at a time took 45 minutes.
    from .delivery_basis import registrations

    try:
        known = registrations()
    except sqlite3.Error as exc:
        print(f'WARNING: delivery basis unreadable ({exc}); '
              f'reading every file\'s metadata from Rucio')
        known = {}
    records, unread = [], []
    for name in ordered:
        if name in known:
            registered, nbytes = known[name]
            records.append((name, wanted[name], registered, nbytes))
        else:
            unread.append(name)
    print(f'metadata: {len(records)} files from the delivery basis, '
          f'{len(unread)} read from Rucio')
    chunks = [unread[i:i + BULK_CHUNK] for i in range(0, len(unread), BULK_CHUNK)]
    with ThreadPoolExecutor(max_workers=BULK_CONNECTIONS) as pool:
        for done, rows in enumerate(pool.map(lambda c: _bulkmeta(token, c), chunks), 1):
            for row in rows:
                name = row.get('name')
                family = wanted.get(name)
                created = row.get('created_at')
                if not (family and created):
                    continue
                # Rucio created_at is UTC; the production day is the ET
                # calendar day (the system's ET time contract).
                registered = dt.datetime.strptime(
                    created, '%a, %d %b %Y %H:%M:%S %Z').replace(
                        tzinfo=dt.timezone.utc)
                records.append((name, family, registered,
                                int(row.get('bytes') or 0)))
            if done % 20 == 0:
                print(f'  bulkmeta {done * BULK_CHUNK}/{len(unread)}')

    if today is None:
        from django.utils import timezone
        today = timezone.now().astimezone(ET).date()
    inventory = records
    records, duplicates = count_each_row_once(
        records, output_prefixes(campaigns), mapped=mapped,
        before=dt.datetime(today.year, today.month, today.day, tzinfo=ET),
        measured={name for name, events in file_events.items()
                  if events is not None})
    if files is not None:
        standing_rows = {id(record) for record in records}
        files.extend(
            (name, registered.isoformat(),
             registered.astimezone(ET).date().isoformat(), nbytes,
             file_events.get(name), id(record) in standing_rows)
            for record in inventory
            for name, _family, registered, nbytes in (record,))
    if duplicates:
        print(f'rows delivered more than once, the other copies left out: '
              f'{sum(duplicates.values())} in {len(duplicates)} locations')
    daily = {name: {} for name in campaigns}
    for name, family, registered, nbytes in records:
        day = registered.astimezone(ET).date().isoformat()
        location = '/'.join(name.split('/')[:-1])
        slot = daily[family].setdefault(
            (location, day), {'files': 0, 'bytes': 0, 'events': 0,
                              'unmeasured': 0})
        slot['files'] += 1
        slot['bytes'] += nbytes
        events = file_events.get(name)
        if events is None:
            slot['unmeasured'] += 1
        else:
            slot['events'] += events
    return daily, unknown, unattached, duplicates


def count_each_row_once(records, prefixes=None, *, mapped=None, before=None,
                        measured=None):
    """Each manifest row counted once, by its latest try. A RECO file's
    row and try are ``pcs.commands.reco_row_try``: the row is (version,
    config, input dir, stem, chunk), the same for every attempt of a
    version, and the try is its path's ``tryN`` segment, 1 without one.
    A try is a collection of files, and a file may be run again in a
    later try: where a row was delivered by more than one try, the copy
    of the highest try stands and the copies of earlier tries are left
    out. Two copies of a row in one try (a diverted registration beside
    the plain one) are settled by registration, the later one standing.
    A row delivered by one try only stands as it is, whatever the tries
    of its neighbours. Files that are not RECO outputs pass unchanged.

    Three bounds keep a later copy from taking a row, or its events,
    out of the record:

    - ``before``, the start of the day the build runs on: a copy
      registered from then on is of a day the record does not write
      yet, so it passes as it is and supersedes nothing; it takes its
      place at the next build. Without the bound the row would leave
      its earlier day and be in no written day, and the counts would
      fall until then.
    - ``mapped``, the dataset paths a task output maps
      (``location_map``, slashes stripped): a copy at a path none maps
      is in no configuration's count, so it never stands over a copy
      at a mapped path, whatever its try.
    - ``measured``, the names of the files the measurement store has
      events for: a copy with no measured events never stands over a
      measured copy of its row, whatever its try, so the row keeps the
      events it was counted with. The latest try's copy takes its place
      at the first build after it is measured, and the row moves to
      that copy's day then. Among copies all measured, or none, the
      try decides.

    ``records`` are (name, family, registered, bytes); ``prefixes`` is
    {dataset path: output prefix} (``output_prefixes``), so a prefixed
    task's files are keyed with its prefix as the residual rerun keys
    them; returns the kept records and {location: copies left out}.

    ``scripts/check_try_duplicates.py`` follows this rule's try order,
    through ``pcs.commands.latest_try_first``, and not the three bounds:
    a change to which try stands here is a change to make there too."""
    from pcs.commands import reco_row_try

    prefixes = prefixes or {}

    def row_try(record):
        if before is not None and record[2] >= before:
            return None, None
        location = '/'.join(record[0].split('/')[:-1]).strip('/')
        return reco_row_try(record[0], prefixes.get(location, ''))

    def is_mapped(record):
        return (mapped is None
                or '/'.join(record[0].split('/')[:-1]).strip('/') in mapped)

    def is_measured(record):
        return measured is None or record[0] in measured

    keyed = [row_try(record) for record in records]
    latest = {}
    for record, (key, try_number) in zip(records, keyed):
        if key is None:
            continue
        rank = (is_mapped(record), is_measured(record), try_number,
                record[2], record[0])
        held = latest.get(key)
        if held is None or rank > held[0]:
            latest[key] = (rank, record)
    kept, duplicates = [], {}
    for record, (key, _try_number) in zip(records, keyed):
        if key is None or latest[key][1] is record:
            kept.append(record)
            continue
        location = '/'.join(record[0].split('/')[:-1])
        duplicates[location] = duplicates.get(location, 0) + 1
    return kept, duplicates


def output_prefixes(campaigns):
    """JLab dataset path -> output prefix (``pcs.commands.output_prefix``)
    for every task output whose task writes under one, from the PCS
    task output records, as ``location_map`` maps the same paths to
    their tasks. A path with no prefixed task is absent."""
    from pcs.commands import output_prefix
    from pcs.models import ProdTask

    mapping = {}
    for task in (ProdTask.objects
                 .filter(campaign__name__in=campaigns)
                 .select_related('prod_config', 'dataset__physics_tag',
                                 'dataset__evgen_tag',
                                 'dataset__background_tag')):
        if not (task.dataset_id and task.outputs):
            continue
        prefix = output_prefix(task)
        if not prefix:
            continue
        for output in task.outputs:
            did = str(output.get('did') or '')
            path = did.split(':', 1)[-1].strip('/')
            if path:
                mapping[path] = prefix
    return mapping


def location_map(campaigns):
    """JLab dataset path -> (campaign, pc label, edition), from task
    outputs; the edition is the task's dataset edition (its detector
    version), so the record can state a configuration's delivery per
    edition where it is spread across several."""
    from pcs.models import ProdTask

    mapping = {}
    for task in (ProdTask.objects
                 .filter(campaign__name__in=campaigns)
                 .select_related('dataset__physics_config', 'campaign')):
        if not (task.dataset_id and task.dataset.physics_config_id):
            continue
        pc = task.dataset.physics_config.label
        edition = task.dataset.detector_version or ''
        for output in task.outputs:
            did = str(output.get('did') or '')
            path = did.split(':', 1)[-1].strip('/')
            if path:
                mapping[path] = (task.campaign.name, pc, edition)
    return mapping


def _add_counts(slot, counts):
    slot['files'] += counts['files']
    slot['bytes'] += counts['bytes']
    slot['events'] += counts.get('events', 0)
    slot['unmeasured'] += counts.get('unmeasured', 0)


def _new_slot():
    return {'files': 0, 'bytes': 0, 'events': 0, 'unmeasured': 0,
            'editions': {}}


def _add_slot(slot, counts, edition=None):
    """Add ``counts`` to ``slot`` and, under ``edition`` (or each of the
    counts' own editions), to the per-edition split."""
    _add_counts(slot, counts)
    if edition is not None:
        sub = slot['editions'].setdefault(
            edition, {'files': 0, 'bytes': 0, 'events': 0, 'unmeasured': 0})
        _add_counts(sub, counts)
        return
    for ed, sub_counts in (counts.get('editions') or {}).items():
        sub = slot['editions'].setdefault(
            ed, {'files': 0, 'bytes': 0, 'events': 0, 'unmeasured': 0})
        _add_counts(sub, sub_counts)


def expected_map(campaigns):
    """pc label -> (expected, tier) per campaign, the current recorded
    denominator chain."""
    from pcs.services import pc_request_projection

    from .completion import campaign_heads, pc_targets

    out = {}
    for name in campaigns:
        heads = campaign_heads(name)
        projection = pc_request_projection(heads)
        # The recorded target on any edition head of the PC wins
        # (pc_targets, the rule every denominator reader shares); the
        # request fallback fills only PCs with no recorded target.
        per = dict(pc_targets(heads))
        for head in heads:
            if not head.physics_config_id:
                continue
            label = head.physics_config.label
            if label in per:
                continue
            anchored = [r.nevents for r in
                        projection.get(head.composed_name, ())
                        if r.nevents]
            if anchored:
                per[label] = (max(anchored), 'requested')
        for head in heads:
            if head.physics_config_id:
                per.setdefault(head.physics_config.label, (None, ''))
        out[name] = per
    return out


def build_snaps(campaigns, limit_files=0, today=None, basis=None):
    """The daily snaps and the build's anomalies. ``today`` is the ET
    day the build runs on, the same one the caller cuts the written days
    at; now when not given. ``basis``, a list, receives the file rows
    the counts were summed from (``delivery_basis.file_row``), for the
    files of mapped locations."""
    from django.utils import timezone

    from .delivery_basis import file_row

    mapping = location_map(campaigns)
    files = [] if basis is not None else None
    daily, unknown, unattached, duplicates = collect_files(
        campaigns, limit_files, mapped=set(mapping), today=today, files=files)
    for name, registered, day, nbytes, events, kept in files or ():
        mapped = mapping.get('/'.join(name.split('/')[:-1]).strip('/'))
        if mapped is not None:
            basis.append(file_row(name, registered, day, nbytes, events,
                                  kept, mapped))
    files = None    # the rows are made; the inventory copy is not held on
    expected = expected_map(campaigns)

    unmapped = {}
    per_day_pc = {}
    for family, slots in daily.items():
        for (location, day), counts in slots.items():
            mapped = mapping.get(location.strip('/'))
            if mapped is None:
                key = (family, location)
                unmapped[key] = unmapped.get(key, 0) + counts['files']
                continue
            campaign, pc, edition = mapped
            slot = per_day_pc.setdefault(day, {}).setdefault(
                campaign, {}).setdefault(pc, _new_slot())
            _add_slot(slot, counts, edition)

    denominators_as_of = timezone.now().isoformat()
    snaps = []
    cumulative = {}
    # Every ET day from first arrival through today, quiet days
    # included: a zero-arrival day writes its snap (arrivals zero,
    # cumulative carried forward) so the record honors its
    # every-complete-day contract and the campaign view's daily columns
    # never widen over a gap. The caller's writable filter trims today.
    all_days = []
    if per_day_pc:
        day_cursor = dt.date.fromisoformat(min(per_day_pc))
        last_day = max(dt.date.fromisoformat(max(per_day_pc)),
                       timezone.now().astimezone(ET).date())
        while day_cursor <= last_day:
            all_days.append(day_cursor.isoformat())
            day_cursor += dt.timedelta(days=1)
    for day in all_days:
        day_leaves = per_day_pc.get(day, {})
        for campaign, leaves in day_leaves.items():
            camp_state = cumulative.setdefault(campaign, {})
            for pc, counts in leaves.items():
                slot = camp_state.setdefault(pc, _new_slot())
                _add_slot(slot, counts)
        # The daily arrivals record: per PC, the day's registered
        # arrivals (the bumps) and the running cumulative — both on the
        # registered basis throughout, so the series never mixes bases
        # with the live placed-basis component (which feeds cards, not
        # curves).
        projection = {'campaigns': {}, 'backfill': {
            'denominators_as_of': denominators_as_of}}
        for campaign, camp_state in cumulative.items():
            leaves = {}
            totals = {'configs': 0, 'with_target': 0, 'events': 0,
                      'expected': 0, 'arrived_files': 0,
                      'arrived_events': 0, 'cum_files': 0,
                      'cum_bytes': 0, 'unmeasured_files': 0}
            day_counts = day_leaves.get(campaign, {})
            for pc, counts in camp_state.items():
                exp, tier = expected.get(campaign, {}).get(pc, (None, ''))
                day_slot = day_counts.get(pc, {})
                arrived = day_slot.get('files', 0)
                arrived_events = day_slot.get('events', 0)
                leaves[pc] = {'arrived_files': arrived,
                              'arrived_events': arrived_events,
                              'events': counts['events'],
                              'cum_files': counts['files'],
                              'cum_bytes': counts['bytes'],
                              'unmeasured_files': counts['unmeasured'],
                              # The cumulative split by edition, for a
                              # configuration delivered across several
                              # (and for a withdrawn edition's share,
                              # which the completion readers leave out).
                              'editions': {
                                  ed: {'events': sub['events'],
                                       'files': sub['files'],
                                       'bytes': sub['bytes']}
                                  for ed, sub in sorted(
                                      counts['editions'].items())},
                              'expected': exp, 'tier': tier}
                totals['configs'] += 1
                totals['arrived_files'] += arrived
                totals['arrived_events'] += arrived_events
                totals['events'] += counts['events']
                totals['cum_files'] += counts['files']
                totals['cum_bytes'] += counts['bytes']
                totals['unmeasured_files'] += counts['unmeasured']
                if exp is not None:
                    totals['with_target'] += 1
                    totals['expected'] += exp
            projection['campaigns'][campaign] = {
                'totals': totals, 'leaves': leaves}
        snaps.append((day, projection))
    return snaps, unmapped, unknown, unattached, duplicates


def rebuild_delivery_daily(campaigns=None, *, apply=False, created_by='',
                           limit_files=0):
    """Reconstruct the daily delivery record; complete ET days through
    yesterday. Dry run unless ``apply``. Returns a summary dict; every
    anomaly (unmapped locations, unknown campaign families) is in it,
    counted, never silently dropped. ``limit_files`` caps the metadata
    pass for fast validation and is dry-run only: a capped build is
    partial and must never replace the record."""
    from django.utils import timezone

    from monitor_app.snapper_delivery import (ASSESSMENT_POLICY_VERSION,
                                              DELIVERY_REGISTRATION,
                                              PUBLISHER_IDENTITY)
    from snapper_ai.models import SystemSnap

    if limit_files and apply:
        raise ValueError('limit_files is validation-only: refusing to '
                         'apply a partial rebuild')
    campaigns = tuple(campaigns) if campaigns else target_campaigns()
    # One day for the whole build: the rows a copy may stand for and the
    # days written are cut at the same midnight.
    today_et = timezone.now().astimezone(ET).date()
    # The basis rows are gathered only by a build that writes them.
    basis = [] if apply else None
    snaps, unmapped, unknown, unattached, duplicates = build_snaps(
        campaigns, limit_files, today_et, basis)

    writable = [(day, projection) for day, projection in snaps
                if dt.date.fromisoformat(day) < today_et]

    print(f'days reconstructed: {len(snaps)}, complete ET days through '
          f'yesterday: {len(writable)}')
    for day, projection in writable[-5:]:
        totals = {name: (block['totals']['cum_files'],
                         block['totals']['arrived_files'])
                  for name, block in projection['campaigns'].items()}
        print(f'  {day}: (cumulative, arrived) files {totals}')
    print(f'unmapped locations: {len(unmapped)} '
          f'({sum(unmapped.values())} files)')
    for (family, location), count in sorted(unmapped.items())[:10]:
        print(f'  {family} {location}: {count}')
    if unknown:
        print(f'files in campaigns with no catalog row: {unknown}')
    if unattached:
        print(f'DIDs attached to no dataset (failed uploads), left out: '
              f'{sum(unattached.values())} in {len(unattached)} locations')

    summary = {
        'campaigns': sorted(campaigns),
        'days': len(snaps), 'writable_days': len(writable),
        'unmapped_locations': len(unmapped),
        'unmapped_files': sum(unmapped.values()),
        'unknown_families': unknown, 'applied': bool(apply),
        'unattached_files': sum(unattached.values()),
        'unattached_locations': len(unattached),
        'duplicate_row_copies': sum(duplicates.values()),
        'duplicate_row_locations': dict(sorted(duplicates.items())),
        'removed': 0, 'written': 0,
    }
    if writable:
        # The newest recorded day's arrivals, so the caller (the ops
        # agent's Capcom notice) can state the event without a DB read.
        day, projection = writable[-1]
        summary['newest_day'] = day
        summary['newest_arrivals'] = {
            name: {'files': (block['totals'] or {}).get('arrived_files', 0),
                   'events': (block['totals'] or {}).get('arrived_events', 0)}
            for name, block in projection['campaigns'].items()}
    if not apply:
        print('dry run — nothing written')
        return summary

    now = timezone.now()
    removed = SystemSnap.objects.filter(
        scope='epicprod', capture_policy__in=REPLACED_POLICIES).delete()
    for day, projection in writable:
        date = dt.date.fromisoformat(day)
        snap_time = dt.datetime(date.year, date.month, date.day,
                                23, 59, 59, tzinfo=ET)
        SystemSnap.objects.create(
            scope='epicprod',
            snap_time=snap_time,
            observed_at=now,
            completed_at=now,
            snap_schema_version=1,
            capture_policy=CAPTURE_POLICY,
            encoding='full',
            reasons=['daily-rebuild'],
            changed_components=['delivery'],
            component_revisions={'delivery': 0},
            registration_versions={'delivery': 1},
            component_hashes={},
            state_hash='',
            state={'components': {'delivery': {
                'v': 1,
                'data': projection,
                'registration': DELIVERY_REGISTRATION,
                'revision': 0,
                'registration_version': 1,
                'assessed_at': snap_time.isoformat(),
                'source_as_of': snap_time.isoformat(),
                'accepted_at': now.isoformat(),
                'assessment_policy': ASSESSMENT_POLICY_VERSION,
                'publisher_identity': PUBLISHER_IDENTITY,
            }}},
        )
    summary['removed'] = removed[0]
    summary['written'] = len(writable)
    # The files the record's counts were summed from, for the page a
    # count opens into (analytics/delivery_basis.py). The record is
    # written by now; a failure here is reported and does not undo it.
    try:
        from .delivery_basis import write_store
        summary['basis_files'] = write_store(
            basis, through_day=writable[-1][0] if writable else None,
            built_at=now.isoformat())
        print(f'delivery basis: {summary["basis_files"]} files stored')
    except Exception as exc:                                  # noqa: BLE001
        summary['basis_error'] = f'{type(exc).__name__}: {exc}'
        print(f'WARNING: delivery basis not written: {summary["basis_error"]}')
    print(f'applied: removed {removed[0]} prior daily snaps, '
          f'wrote {len(writable)}')
    return summary
