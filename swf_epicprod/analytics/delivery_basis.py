"""The files behind a delivered event count (CAMPAIGN_DELIVERY.md, The
delivery basis).

The daily delivery record (analytics/delivery_daily.py) keeps counts: per
physics configuration and edition, the files and events delivered. This
store keeps the files those counts were summed from, written by the same
build from the same inventory, so a count can be opened into its Rucio
datasets and its file list. One row per delivered file of a mapped
location, with its standing in the count:

- ``counted``: in the count.
- ``superseded``: a copy of a manifest row that another copy stands
  for (``delivery_daily.count_each_row_once``): a later try's, within
  one try the one registered later, or a measured copy where this one
  has no measured events; left out.
- ``after_record``: registered after the last complete day the record
  covers; it joins the count at the next build.

A counted file with no measured events (``events`` NULL) is in the file
count and adds no events. Files of a location no task output maps are in
no configuration's count and are not stored.

The store is rewritten whole by each applied rebuild and swapped in with
one rename, so a reader sees one build or the next, never a mixture.
"""
import os
import sqlite3

DEFAULT_DB = '/data/wenauseic/swf-delivery/delivery_basis.sqlite'
COUNTED, SUPERSEDED, AFTER_RECORD = 'counted', 'superseded', 'after_record'
STANDING_TEXT = {COUNTED: 'counted',
                 SUPERSEDED: 'superseded by a later copy of its row',
                 AFTER_RECORD: 'registered after the record'}

SCHEMA = (
    'CREATE TABLE files ('
    ' name TEXT PRIMARY KEY, location TEXT, campaign TEXT, pc TEXT,'
    ' edition TEXT, day TEXT, registered TEXT, bytes INTEGER,'
    ' events INTEGER, standing TEXT)',
    'CREATE INDEX files_pc ON files(campaign, pc, edition, location)',
    'CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)',
)


def file_row(name, registered, day, nbytes, events, kept, mapped):
    """One inventory file as the builder hands it over: ``kept`` is
    whether it stands for its manifest row (False for a copy
    another copy of its row superseded), ``mapped``
    its location's (campaign, pc label, edition)."""
    campaign, pc, edition = mapped
    return {'name': name, 'location': '/'.join(name.split('/')[:-1]),
            'campaign': campaign, 'pc': pc, 'edition': edition, 'day': day,
            'registered': registered, 'bytes': int(nbytes or 0),
            'events': events, 'kept': bool(kept)}


def standing(row, through_day):
    """A file's standing in the count of a record complete through
    ``through_day`` (an ISO day; None when the record has no day yet)."""
    if not row['kept']:
        return SUPERSEDED
    if through_day is None or row['day'] > through_day:
        return AFTER_RECORD
    return COUNTED


def write_store(rows, *, through_day, built_at, path=DEFAULT_DB):
    """Write the basis of one build and swap it in. ``rows`` are
    ``file_row`` dicts; returns the rows written."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    scratch = f'{path}.building'
    if os.path.exists(scratch):
        os.remove(scratch)
    db = sqlite3.connect(scratch)
    try:
        for statement in SCHEMA:
            db.execute(statement)
        db.executemany(
            'INSERT OR REPLACE INTO files VALUES (?,?,?,?,?,?,?,?,?,?)',
            ((r['name'], r['location'], r['campaign'], r['pc'], r['edition'],
              r['day'], r['registered'], r['bytes'], r['events'],
              standing(r, through_day)) for r in rows))
        db.executemany('INSERT INTO meta VALUES (?,?)',
                       (('through_day', through_day or ''),
                        ('built_at', built_at or '')))
        db.commit()
        written = db.execute('SELECT COUNT(*) FROM files').fetchone()[0]
    finally:
        db.close()
    os.replace(scratch, path)
    return written


def _open(path):
    if not os.path.exists(path):
        return None
    return sqlite3.connect(f'file:{path}?mode=ro', uri=True)


def registrations(path=DEFAULT_DB):
    """{name: (registered, bytes)} of every file in the store: the
    registration time (UTC) and size a file DID keeps for life, which the
    next build takes from here instead of reading them from Rucio again
    (``delivery_daily.collect_files``). {} when no store has been
    written."""
    import datetime as dt

    db = _open(path)
    if db is None:
        return {}
    try:
        return {name: (dt.datetime.fromisoformat(registered), int(nbytes or 0))
                for name, registered, nbytes in db.execute(
                    'SELECT name, registered, bytes FROM files')
                if registered}
    finally:
        db.close()


def read_basis(campaign, pc, edition, path=DEFAULT_DB):
    """The datasets behind one configuration's count on one edition:
    ``{'available', 'through_day', 'built_at', 'datasets': [...],
    'totals': {...}}``. Each dataset carries its counted files, events
    and bytes, its counted files with no measured events, and the files
    left out by standing. ``available`` is False when no store has been
    written yet."""
    db = _open(path)
    if db is None:
        return {'available': False, 'datasets': [], 'totals': {}}
    try:
        meta = dict(db.execute('SELECT key, value FROM meta'))
        found = {}
        for location, state, files, events, nbytes, unmeasured, first, last in db.execute(
                'SELECT location, standing, COUNT(*), COALESCE(SUM(events), 0),'
                ' COALESCE(SUM(bytes), 0), SUM(events IS NULL), MIN(day), MAX(day)'
                ' FROM files WHERE campaign=? AND pc=? AND edition=?'
                ' GROUP BY location, standing', (campaign, pc, edition)):
            entry = found.setdefault(location, {
                'location': location, 'files': 0, 'events': 0, 'bytes': 0,
                'unmeasured': 0, SUPERSEDED: 0, AFTER_RECORD: 0,
                'first_day': '', 'last_day': ''})
            if state == COUNTED:
                entry.update(files=files, events=events, bytes=nbytes,
                             unmeasured=unmeasured or 0,
                             first_day=first, last_day=last)
            else:
                entry[state] = files
    finally:
        db.close()
    datasets = sorted(found.values(), key=lambda d: d['location'])
    totals = {key: sum(d[key] for d in datasets)
              for key in ('files', 'events', 'bytes', 'unmeasured',
                          SUPERSEDED, AFTER_RECORD)}
    return {'available': True, 'through_day': meta.get('through_day', ''),
            'built_at': meta.get('built_at', ''), 'datasets': datasets,
            'totals': totals}


def read_files(campaign, pc, edition, location=None, path=DEFAULT_DB,
               limit=None, offset=0):
    """The files of one configuration and edition, counted first, each
    ``{'name', 'location', 'registered', 'bytes', 'events', 'standing'}``;
    ``location`` narrows to one dataset."""
    db = _open(path)
    if db is None:
        return []
    query = ('SELECT name, location, registered, bytes, events, standing'
             ' FROM files WHERE campaign=? AND pc=? AND edition=?')
    args = [campaign, pc, edition]
    if location:
        query += ' AND location=?'
        args.append(location)
    query += ' ORDER BY (standing != ?), location, name'
    args.append(COUNTED)
    if limit is not None:
        query += ' LIMIT ? OFFSET ?'
        args += [int(limit), int(offset)]
    try:
        return [dict(zip(('name', 'location', 'registered', 'bytes',
                          'events', 'standing'), row))
                for row in db.execute(query, args)]
    finally:
        db.close()



def tasks_behind(tasks, locations=None, is_gun=lambda task: False):
    """The tasks among ``tasks`` whose EVGEN input a delivered count rests
    on. With ``locations``, the count's dataset paths, they are the tasks
    with an output at one of them, which is how the record gives a
    location to a configuration (``delivery_daily.location_map``).
    Without, they are the tasks with any output that are not trials. A
    particle-gun task (``is_gun``) reads no EVGEN file and is left out."""
    wanted = {str(location).strip('/') for location in locations or ()}
    kept = []
    for task in tasks:
        paths = {str(output.get('did') or '').split(':', 1)[-1].strip('/')
                 for output in task.outputs or [] if isinstance(output, dict)}
        paths.discard('')
        if wanted:
            if not paths & wanted:
                continue
        elif not paths or ((task.dataset.metadata or {}).get('trial')
                           if task.dataset is not None else False):
            continue
        if not is_gun(task):
            kept.append(task)
    return kept


def task_evgen_input(task, matched_by_tags, paths_by_tags):
    """(matched DIDs, named paths) of one task's EVGEN input as PCS
    resolves it now. The matched DIDs are those on the task's own dataset
    or, for a RECO or FULL edition, on the EVGEN record with the same
    physics tag, EVGEN tag and sample name. Where there are none, the
    paths are the /EVGEN tail of the task's request or of that EVGEN
    record. The looser fallback of ``ProdTask.inputs``, any EVGEN record
    with the same two tags whatever its sample, is not taken: it can
    name another sample's dataset. ``matched_by_tags`` and
    ``paths_by_tags`` are called at most once each, for their tables
    (``pcs.models.evgen_matched_by_tags``, ``evgen_paths_by_tags``)."""
    from pcs.models import evgen_paths_for

    dataset = task.dataset
    metadata = (dataset.metadata or {}) if dataset is not None else {}
    matched = (metadata.get('rucio') or {}).get('matched')
    tagged = dataset is not None and dataset.physics_tag_id and dataset.evgen_tag_id
    key = ((dataset.physics_tag_id, dataset.evgen_tag_id, dataset.sample_name or '')
           if tagged else None)
    if not (isinstance(matched, list) and matched) and key:
        matched = matched_by_tags()['exact'].get(key)
    dids = [str(entry.get('did') or '') for entry in matched or []
            if isinstance(entry, dict)]
    dids = [did for did in dids if did]
    if dids:
        return dids, []
    paths = evgen_paths_for([], task.input_source_location)
    if not paths and key:
        paths = list(paths_by_tags()['exact'].get(key) or [])
    return [], paths


def evgen_sources_of(inputs):
    """EVGEN datasets from the resolved inputs of a set of tasks
    (``task_evgen_input`` pairs), each dataset once and in order of name:
    ``{'did', 'scope', 'name', 'path', 'in_rucio'}``, ``name`` without
    its leading slash for a link. A matched DID is a dataset Rucio
    holds; a named path is not matched in Rucio, and a match stands over
    the same path only named. A DID without a scope or a name is left
    out. Only /EVGEN datasets are given."""
    found = {}
    for dids, paths in inputs:
        for did in dids:
            scope, _, name = did.partition(':') if ':' in did else ('epic', '', did)
            scope, name = scope.strip(), '/' + name.strip().strip('/')
            if not scope or not name.startswith('/EVGEN/') or any(c.isspace() for c in name):
                continue
            found[name] = {'did': f'{scope}:{name}', 'scope': scope,
                           'name': name.lstrip('/'), 'path': name, 'in_rucio': True}
        for path in paths:
            name = '/' + str(path).strip().strip('/')
            if not name.startswith('/EVGEN/'):
                continue
            found.setdefault(name, {'did': f'epic:{name}', 'scope': 'epic',
                                    'name': name.lstrip('/'), 'path': name,
                                    'in_rucio': False})
    return [found[name] for name in sorted(found)]


def evgen_sources(campaign, pc, edition, locations=None):
    """The EVGEN input of the tasks behind one configuration and
    edition's delivered count, as PCS resolves it now
    (``tasks_behind``, ``task_evgen_input``, ``evgen_sources_of``);
    None when the configuration and edition have no task behind the
    count. ``locations`` are the count's dataset paths.

    It is the tasks' input, not a record of what each file was made
    from: a task with an event target reads its datasets in name order
    and stops at the target, and the match is the current one, which a
    later EVGEN registration can extend. Reads the database only, with
    one read of the EVGEN records at most per table."""
    from pcs.commands import is_particle_gun
    from pcs.models import ProdTask, evgen_matched_by_tags, evgen_paths_by_tags

    tasks = tasks_behind(
        ProdTask.objects
        .filter(campaign__name=campaign, dataset__physics_config__label=pc,
                dataset__detector_version=edition)
        .select_related('dataset__evgen_tag'),
        locations, is_particle_gun)
    if not tasks:
        return None
    tables = {}

    def once(name, build):
        return lambda: tables.setdefault(name, build())
    return evgen_sources_of(
        task_evgen_input(task, once('matched', evgen_matched_by_tags),
                         once('paths', evgen_paths_by_tags))
        for task in tasks)
