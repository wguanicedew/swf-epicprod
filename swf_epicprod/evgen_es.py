"""EVGEN input for Event Service production on Perlmutter
(docs/NERSC_PERLMUTTER.md, EVGEN input in production).

A PCS task over a registered EVGEN sample runs on a Perlmutter node through
the Event Service, its EVGEN files the job's input, in the shape validated on
the 5x130 DIS sample (tasks 41241, 41262): JEDI makes ranges over each file's
own events (``useRealNumEvents``), the payload simulates from the job's
staged copy (run.sh, EPICPROD_INPUT_LOCAL) and every unit records its source
file. Perlmutter takes no single-core work (Torre Wenaus, 2026-10-28: "NO
MORE SINGLE CORE 1/128 EFF WORK IN PERL EVER").

This module reads the task's input where its catalog holds it, the files of
the sample the task's manifest covers, and sets the task's setup: every one
of those files streamed to its own end, the last included, at its catalog
event count (Torre Wenaus, 2026-11-18: "THEY ALL NEED TO BE PROCESSED. THIS
IS A STREAMING WORKFLOW").
"""
import os
import subprocess
import tempfile
import uuid
from collections import OrderedDict
from pathlib import Path

# The payload's EVGEN read path (payload/run.sh, XRDRURL and XRDRBASE).
JLAB_READ = 'root://dtn2304.jlab.org:8443//jlab-osdf-ro/eic/EPIC/cache'
JLAB_SCOPE = 'epic'
BNL_RSE = 'BNL_PROD_DISK_1'
BNL_SCOPE = 'group.EIC'
LFN_PREFIX = 'group.EIC.esinput.'
STAGE_DIR = '/data/swf-tmp'
COPY_TIMEOUT_S = 3600


# The four-hour shape of the validated DIS run (task 41262: 5x130 DIS EVGEN,
# 128 slots, 100-event units, closes every 300 s, 32 shared reconstruction
# members, 1,500 MB a core; docs/NERSC_PERLMUTTER.md, Event Service jobs on
# Perlmutter) with the production settings the gun runs carry: ten-event
# ranges on the batch channel, concurrent closes, the job's log, the notice.
SHAPE = dict(unit_events=100, range_events=10, close_s=300, close_concurrency=4,
             deadline_s=14100, margin_s=600, memory_mb_per_core=1500, slots='128',
             pilot_cores=256, resident_sim=True, resident_unit=True, fast_merge=True,
             batch_channel=True, parallel_start=True, reco_pool=32, reco_async=True,
             report_barrier=True, notice=True, job_log=True,
             handoff_in_place=True, unit_local=True, input_names=True, local_scratch=True,
             nersc_input=True, local_work=True, record_per_close=True, fatal_ranges=True)

# Google's shape (BNL_ePIC_GOOGLE_es, docs/GKE_PILOT_FLOW.md): the gun
# feeder's proven pod shape (14 slots, three shared reconstruction members,
# 6 GB a core) with the EVGEN pieces Perlmutter proved: units and closes named
# from the job's own file, no per-unit token or catalog call, the RECO written
# in its handoff, per-close records, 100-event units on spot nodes; the input
# staged in the cluster's bucket and fetched by the pilot (site_input).
GOOGLE_SHAPE = dict(unit_events=100, range_events=10, close_s=300, deadline_s=14100,
                    margin_s=600, memory_mb_per_core=6000, slots='auto', pilot_cores=14,
                    resident_sim=True, resident_unit=True, fast_merge=True, batch_channel=True,
                    report_barrier=True, reco_pool=3, reco_async=True, job_log=True,
                    handoff_in_place=True, unit_local=True, input_names=True, site_input=True,
                    record_per_close=True, fatal_ranges=True)

# The queues an EVGEN task's input is staged at before it starts, with the
# shape their jobs run and the stager that makes the site's copy.
SITES = {'NERSC_Perlmutter_epic_es': (SHAPE, 'nersc'),
         'BNL_ePIC_GOOGLE_es': (GOOGLE_SHAPE, 'gcs')}


def site_shape(site):
    return (SITES.get(site) or (SHAPE, 'nersc'))[0]


def registered_input(task):
    """The registered EVGEN dataset the task reads, or '': the dataset its
    EVGEN-stage record (the evgen-stage dataset of its physics, evgen and
    sample tags) is bound to in the catalog and matched. Registered-sample
    intake and setting a task's EVGEN input write that record alike
    (pcs/registered_samples.py), so a task qualifies whichever way it was
    made; the intake's own mark on the task stands first."""
    did = ((task.overrides or {}).get('registered_sample') or {}).get('did')
    if did:
        return did
    edition = task.dataset
    if edition is None or not edition.physics_tag_id or not edition.evgen_tag_id:
        return ''
    from pcs.models import Dataset
    records = list(Dataset.objects.filter(metadata__stage='evgen',
                                          physics_tag_id=edition.physics_tag_id,
                                          evgen_tag_id=edition.evgen_tag_id).only('sample_name', 'metadata'))
    # The sample name decides where one distinguishes the record, as the
    # task's EVGEN paths are resolved (pcs.models.evgen_paths_for_tags).
    exact = [r for r in records if (r.sample_name or '') == (edition.sample_name or '')]
    dids = set()
    for record in exact or records:
        md = record.metadata or {}
        source = md.get('source') or {}
        if source.get('kind') == 'rucio' and source.get('did') and (md.get('rucio') or {}).get('matched'):
            dids.add(source['did'])
    # Two records the tags cannot tell apart name no one input.
    return dids.pop() if len(dids) == 1 else ''


def capable(task, cfg=None):
    """True for a task this path can run: a registered EVGEN sample read as
    external EVGEN (not an internal generator), not yet submitted."""
    if task.panda_task_id is not None:
        return False
    if not registered_input(task):
        return False
    cfg = cfg if cfg is not None else task.get_effective_config()
    return str((cfg.get('data') or {}).get('workflow_mode') or 'external_evgen') != 'internal_evgen'


class InputStaging(RuntimeError):
    """The task's input is being copied to its site; it starts when there."""


def prepare(task, proxy, site=''):
    """The task's input as its catalog holds it, staged at the site it is
    brokered to before it starts, and its ``event_service`` override set,
    saved: what a feed to a whole-node queue does before the submission
    request. Raises ``InputStaging`` while the site's copy is being made
    (the copy job is started, once, here); the front then holds the task,
    placed on the queue, and submits it at a later cycle."""
    staged = catalog_input(task)
    shape, stager = SITES.get(site) or (SHAPE, 'nersc')
    if stager == 'gcs':
        from .gcs_stage import ensure_staged
    else:
        from .nersc_stage import ensure_staged
    done, detail = ensure_staged(task, staged, proxy)
    if not done:
        raise InputStaging(detail)
    task.overrides = dict(task.overrides or {}, event_service=event_service(task, staged, shape))
    task.save(update_fields=['overrides'])
    return staged


def catalog_input(task):
    """The task's input where it resides, read from its catalog: the
    registered sample's dataset (the task's input dataset) and the files its
    manifest covers, each with its catalog name, size, adler32 and full
    event count, and the manifest's total. Nothing is copied or registered
    anywhere: ``{dataset, files: [{name, lfn, scope, bytes, adler32,
    events, used_events}], events}``, ``lfn`` the name's last component."""
    did = registered_input(task)
    if not did:
        raise ValueError(f'{task.composed_name}: no registered EVGEN input to read')
    files, events = coverage(task)
    jlab = _jlab()
    out = []
    for path, entry in files.items():
        name = f'/EVGEN/{path}.{entry["ext"]}'
        meta = jlab.get_metadata(JLAB_SCOPE, name)
        if meta.get('events') in (None, ''):
            raise ValueError(f'{JLAB_SCOPE}:{name} carries no event count in its catalog')
        out.append({'name': name, 'lfn': os.path.basename(name), 'scope': JLAB_SCOPE,
                    'bytes': int(meta['bytes']), 'adler32': meta['adler32'],
                    'events': int(meta['events']), 'used_events': entry['events']})
    return {'dataset': did, 'files': out, 'events': events}


def event_service(task, staged, shape=None):
    """The task's ``event_service`` override for its input: one job per file,
    each file streamed to its own end at its catalog event count
    (``file_events``, which JEDI takes from the catalog: useRealNumEvents) and
    the task at their sum, so JEDI takes every file whole. Ranges are uniform
    up to a file's end and its last range is short of the range size where
    the file's count is not a multiple of it. The task names its files
    (``input_files``), which JEDI takes from the dataset and no others.

    One count for every file, the smallest file's, left each larger file's
    last events unread, and a task total at the manifest's left out the file
    it would pass (p4495, p4497, p4498 and p4499, 28 October to 2 November)."""
    shape = shape or SHAPE
    # JEDI knows a path-named catalog's files by their last component
    # (swf_epicprod/jedi/EpicDDMClient.py, lfn_basename).
    file_events = OrderedDict((f['lfn'], int(f['events'])) for f in staged['files'])
    return dict(shape, input='evgen', input_dataset=staged['dataset'], files=len(file_events),
                events_per_file=max(file_events.values()), events=sum(file_events.values()),
                input_files=list(file_events), file_events=dict(file_events))


def tails(task, shape=None, staged=None):
    """The setups of the files JEDI leaves out of the task, one task each.
    JEDI takes the task's files in order at one count each
    (``events_per_file``) and stops at the first whose count would pass the
    task's total (``events``), leaving it and those after it out entirely, so
    a manifest that covers its last file only part way loses that file
    (p4498, task 41494: run003's 996,791 covered events). Each file left out
    runs as its own task of the same PCS task, over the events the manifest
    takes from it, in whole ranges: one file at one count, which JEDI takes
    whole. ``[]`` when JEDI takes every file, as it does for a setup that
    takes each file at its own count (``file_events``, event_service)."""
    shape = shape or (task.overrides or {}).get('event_service') or {}
    if shape.get('input') != 'evgen' or not shape.get('input_files') or shape.get('file_events'):
        return []
    staged = staged or catalog_input(task)
    covered = {f['lfn']: f['used_events'] for f in staged['files']}
    k = shape.get('range_events') or SHAPE['range_events']
    taken, out = 0, []
    for name in shape['input_files']:
        if not out and taken + shape['events_per_file'] <= shape['events']:
            taken += shape['events_per_file']
            continue
        events = covered.get(name, 0) // k * k
        if events > 0:
            out.append(dict(shape, input_files=[name], files=1, events_per_file=events, events=events))
    return out


def unread_segments(file_events, credited):
    """The events of one file that no attempt read: ``[(offset, length)]``,
    each offset the zero-based position of the segment's first event, from
    the file's catalog count and the one-based inclusive spans its attempts
    were credited, in any order and overlapping or not."""
    out, upto = [], 0
    for first, last in sorted(credited):
        if first > upto + 1:
            out.append((upto, first - upto - 1))
        upto = max(upto, last)
    if upto < file_events:
        out.append((upto, file_events - upto))
    return out


def recovery(task, credited, shape=None, staged=None):
    """The setups of the tasks that read the events every earlier attempt of
    an EVGEN Event Service task left unread, one task over each unread
    segment of each file (``credited``: {file's last name component: [(first,
    last)]}, PanDA's credited spans over every attempt). A segment runs as
    PanDA ranges 1..length placed ``input_offset`` events into its file
    (production_es.apply, EPICPROD_SWITCH_ES_INPUT_OFFSET). The setups made
    before 18 November read each file to the smallest file's count, so each
    larger file's last events and a few ranges no job saved were never read
    (p4495, p4497, p4498, p4499)."""
    from pcs.commands import pinned_site
    staged = staged or catalog_input(task)
    base = event_service(task, staged, shape or site_shape(pinned_site(task)))
    out = []
    for f in staged['files']:
        for offset, length in unread_segments(int(f['events']), credited.get(f['lfn'], [])):
            out.append(dict(base, input_files=[f['lfn']], files=1, events=length, events_per_file=length,
                            file_events={f['lfn']: length}, input_offset=offset))
    return out


def coverage(task):
    """The files the task's manifest covers, in manifest order:
    ``(OrderedDict {EVGEN-relative path: {ext, events}}, total events)``,
    the events being those the manifest's rows take from each file."""
    from copy import copy
    from pcs.commands import _evgen_manifest_from_inputs, prodtask_events_per_job
    # The manifest at the task's ordinary job size, never at an Event Service
    # setup's per-file count: a task carrying a setup (an earlier attempt's,
    # or the one set when it was fed) would otherwise read a different
    # manifest (p4498: 5,883,137 events in place of 5,680,057).
    plain = copy(task)
    plain.overrides = {k: v for k, v in (task.overrides or {}).items() if k != 'event_service'}
    per_job = prodtask_events_per_job(plain)
    if per_job <= 0:
        raise ValueError(f'{task.composed_name}: no events per job to read its manifest')
    out = _evgen_manifest_from_inputs(plain, per_job)
    rows = out[0] if isinstance(out, tuple) else out
    files = OrderedDict()
    for row in rows:
        path, ext, events = row.split(',')[:3]
        entry = files.setdefault(path, {'ext': ext, 'events': 0})
        if entry['ext'] != ext:
            raise ValueError(f'{path}: rows disagree on the extension')
        entry['events'] += int(events)
    if not files:
        raise ValueError(f'{task.composed_name}: the manifest covers no EVGEN file')
    return files, sum(f['events'] for f in files.values())


def input_dataset(task):
    """``group.EIC:group.EIC.esinput.<composed name past group.EIC.>``, the
    form of the validated canaries' input (group.EIC.esinput.26.07.3...)."""
    name = task.composed_name
    name = name[len(f'{BNL_SCOPE}.'):] if name.startswith(f'{BNL_SCOPE}.') else name
    return f'{BNL_SCOPE}:{LFN_PREFIX}{name}'


def lfn(path, ext):
    """The staged copy's name: the source file's own name, so a job's
    outputs are named from its input (payload/es/es_slot.py)."""
    return f'{LFN_PREFIX}{os.path.basename(path)}.{ext}'


def stage(task, proxy):
    """Copy and register the task's input; idempotent. Returns
    ``{dataset, files: [{lfn, events, bytes}], events}``."""
    keys = ('X509_USER_PROXY', 'X509_CERT_DIR')
    previous = {key: os.environ.get(key) for key in keys}
    try:
        # GSI refuses the group-readable service proxy: a private copy for
        # this staging only, as the gun feeder's plan registration does.
        with tempfile.TemporaryDirectory(prefix='evgen-es-proxy-', dir=STAGE_DIR) as temp:
            private = Path(temp) / 'proxy'
            private.write_bytes(Path(proxy).read_bytes())
            private.chmod(0o600)
            os.environ.update(X509_USER_PROXY=str(private),
                              X509_CERT_DIR='/etc/grid-security/certificates')
            return _stage(task, str(private))
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _jlab():
    """JLab's catalog, read-only, as the JLab Rucio MCP tools read it."""
    from django.conf import settings
    from rucio.client import Client
    return Client(rucio_host=settings.RUCIO_JLAB_URL, auth_host=settings.RUCIO_JLAB_URL,
                  account=settings.RUCIO_JLAB_ACCOUNT, auth_type='userpass',
                  creds={'username': settings.RUCIO_JLAB_USERNAME,
                         'password': settings.RUCIO_JLAB_PASSWORD},
                  ca_cert=False, timeout=40)


def _catalogs(proxy):
    from django.conf import settings
    from rucio.client import Client
    bnl = Client(rucio_host=settings.RUCIO_BNL_URL, auth_host=settings.RUCIO_BNL_URL,
                 account=settings.RUCIO_BNL_ACCOUNT, vo=settings.RUCIO_BNL_VO,
                 auth_type='x509_proxy', creds={'client_proxy': proxy}, ca_cert=None, timeout=40)
    # JLab's catalog, read-only, as the JLab Rucio MCP tools read it.
    jlab = Client(rucio_host=settings.RUCIO_JLAB_URL, auth_host=settings.RUCIO_JLAB_URL,
                  account=settings.RUCIO_JLAB_ACCOUNT, auth_type='userpass',
                  creds={'username': settings.RUCIO_JLAB_USERNAME,
                         'password': settings.RUCIO_JLAB_PASSWORD},
                  ca_cert=False, timeout=40)
    return bnl, jlab


def _stage(task, proxy):
    from rucio.common.exception import DataIdentifierAlreadyExists, DataIdentifierNotFound
    files, events = coverage(task)
    bnl, jlab = _catalogs(proxy)
    env = dict(os.environ, X509_USER_PROXY=proxy, X509_CERT_DIR='/etc/grid-security/certificates')
    staged = []
    for path, entry in files.items():
        source = jlab.get_metadata(JLAB_SCOPE, f'/EVGEN/{path}.{entry["ext"]}')
        name = lfn(path, entry['ext'])
        meta = {'bytes': int(source['bytes']), 'adler32': source['adler32'],
                'events': int(source['events'])}
        try:
            have = bnl.get_metadata(BNL_SCOPE, name)
            if int(have['bytes']) != meta['bytes'] or have['adler32'] != meta['adler32']:
                raise RuntimeError(f'{name} differs in the BNL catalog from its JLab source')
        except DataIdentifierNotFound:
            pfn = bnl.lfns2pfns(BNL_RSE, [f'{BNL_SCOPE}:{name}'], operation='write',
                                scheme='root')[f'{BNL_SCOPE}:{name}']
            with tempfile.TemporaryDirectory(prefix='evgen-es-', dir=STAGE_DIR) as temp:
                local = os.path.join(temp, name)
                check = f'adler32:{meta["adler32"]}'
                subprocess.run(['xrdcp', '--cksum', check, f'{JLAB_READ}/EVGEN/{path}.{entry["ext"]}',
                                local], check=True, timeout=COPY_TIMEOUT_S, env=env)
                subprocess.run(['xrdcp', '--cksum', check, local, pfn], check=True,
                               timeout=COPY_TIMEOUT_S, env=env)
            bnl.add_replicas(BNL_RSE, [{'scope': BNL_SCOPE, 'name': name, 'bytes': meta['bytes'],
                                        'adler32': meta['adler32'],
                                        'meta': {'guid': uuid.uuid4().hex, 'events': meta['events']}}])
        staged.append({'lfn': name, 'events': meta['events'], 'bytes': meta['bytes'],
                       'adler32': meta['adler32'], 'used_events': entry['events']})
    scope, dataset = input_dataset(task).split(':', 1)
    try:
        bnl.add_dataset(scope, dataset)
    except DataIdentifierAlreadyExists:
        pass
    attached = {f['name'] for f in bnl.list_files(scope, dataset)}
    missing = [f['lfn'] for f in staged if f['lfn'] not in attached]
    extra = attached - {f['lfn'] for f in staged}
    if extra:
        raise RuntimeError(f'{dataset} holds files the manifest does not cover: {sorted(extra)}')
    if missing:
        bnl.attach_dids(scope, dataset, [{'scope': BNL_SCOPE, 'name': n} for n in missing])
    if not list(bnl.list_did_rules(scope, dataset)):
        bnl.add_replication_rule([{'scope': scope, 'name': dataset}], 1, BNL_RSE)
    if bnl.get_metadata(scope, dataset).get('open'):
        bnl.close(scope, dataset)
    return {'dataset': input_dataset(task), 'files': staged, 'events': events}
