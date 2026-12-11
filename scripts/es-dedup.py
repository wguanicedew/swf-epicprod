#!/usr/bin/env python3
"""Find and remove duplicate Event Service events in a registered output dataset.

A unit whose ranges PanDA did not credit goes back to the task, and a later job
simulates its events again, so the dataset holds two files with the same event
IDs (EPICPROD_PAYLOAD.md, Resident Event Service units; GKE_PILOT_FLOW.md, the
ES batch channel). PanDA's credit decides which copy stands: an event ID
credited (JEDI_Events finished or done, 3 or 6) to the job that wrote a file stays in that file, and
the same ID in any other job's file is the duplicate. An ID that no job holds
credit for keeps its first copy, by file name.

  es-dedup.py plan   --dataset DID --task N --output PLAN.json      deployed venv (catalog, PanDA)
  es-dedup.py plan-task --dataset DID --task N --output DECISION.json   deployed venv: a task over
                     several input files, decided from the harness records (no scan, no decide)
  es-dedup.py detach --decision DECISION.json [--execute]         deployed venv: detach the whole
                     duplicates with the production account's PanDA-issued token
  es-dedup.py fetch  --decision DECISION.json --workdir DIR          deployed venv: the rewritten files'
                     sources from their disk replica by token, and DIR/decision-local.json for skim
  es-dedup.py home   --decision DIR/decision-local.json --workdir DIR [--execute]   deployed venv:
                     clean copies to the original's RSE by token, registered, then originals detached
  es-dedup.py scan   --plan PLAN.json --output SCAN.json            campaign image (event IDs per file)
  es-dedup.py decide --plan PLAN.json --scan SCAN.json --output DECISION.json
  es-dedup.py skim   --decision DECISION.json --workdir DIR         campaign image (clean copies)
  es-dedup.py apply  --decision DECISION.json --workdir DIR --proxy FILE [--execute]   campaign image
                     with the host's /etc/grid-security/certificates and the proxy's directory bound

A file with nothing to drop is left as it is. A file whose every event is
another copy's duplicate is detached from the dataset. A file holding both is
rewritten without the duplicates: its events tree copied through an entry list
and its other trees whole, the copy read back with the normal PODIO reader
(event count, the exact kept IDs, every collection), registered into the same
dataset at the same RSE through the payload's registrar with its event count,
and only then is the original detached. A detached file leaves the dataset's
rule, so the RSE's reaper removes its replica. The clean copy's name carries a
"d" after the close index (<stem>.<pandaid>.<close>d.eicrecon.edm4eic.root).
apply without --execute prints what it would do.

EventHeader IDs are zero-based; a range covers the one-based events
def_min_eventid..def_max_eventid (its startEvent..lastEvent), so its IDs are
def_min_eventid - 1 .. def_max_eventid - 1 (es-readback.py, the payload's
startEvent - 1 offset). A range holds one event or, with
nEventsPerFineGrainedRange, several.
"""
import argparse
import json
import os
from pathlib import Path
import sys


def django_setup():
    sys.path.insert(0, '/opt/swf-monitor/current/src')
    for raw in open('/opt/swf-monitor/config/env/production.env'):
        raw = raw.strip().removeprefix('export ')
        if raw and not raw.startswith('#') and '=' in raw:
            key, value = raw.split('=', 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'swf_monitor_project.settings')
    import django
    django.setup()


def job_of(name):
    """The PanDA job id in a close's file name, <stem>.<pandaid>.<close>.eicrecon.edm4eic.root."""
    return int(name.rsplit('/', 1)[-1].split('.')[-5])


def plan(args):
    django_setup()
    from django.db import connections
    from monitor_app.mcp.rucio import _load_catalog, _CATALOGS
    catalog = _load_catalog('es_output_dedup', _CATALOGS['jlab_rucio']['env'])
    scope, name = args.dataset.split(':', 1)
    listing = catalog.list_files(name=name, scope=scope, page=1, limit=1000)
    if listing.get('error'):
        raise RuntimeError(listing['error'])
    if (listing.get('pagination') or {}).get('has_more'):
        raise RuntimeError('The dataset listing is incomplete')
    files = listing.get('data', [])
    replicas = catalog.list_file_replicas(
        dids=[{'scope': f['scope'], 'name': f['name']} for f in files], page=1, limit=1000)
    if replicas.get('error'):
        raise RuntimeError(replicas['error'])
    by_did = {f"{r['scope']}:{r['name']}": r for r in replicas.get('data', [])}
    out = []
    for f in sorted(files, key=lambda f: f['name']):
        r = by_did.get(f"{f['scope']}:{f['name']}") or {}
        urls = [u for rse, paths in (r.get('rses') or {}).items()
                if (r.get('states') or {}).get(rse) in ('AVAILABLE', 'A') for u in paths if u.startswith('root://')]
        if not urls:
            raise RuntimeError('No available ROOT replica for ' + f['name'])
        out.append({'scope': f['scope'], 'name': f['name'], 'events': int(f.get('events') or 0),
                    'bytes': f.get('bytes'), 'pandaid': job_of(f['name']), 'url': urls[0],
                    'rses': sorted((r.get('rses') or {}).keys())})
    with connections['panda'].cursor() as cursor:
        cursor.execute('SELECT pandaid, def_min_eventid, def_max_eventid FROM doma_panda.jedi_events '
                       'WHERE jeditaskid = %s AND status IN (3, 6)', [args.task])
        credit = {}
        for pandaid, first, last in cursor.fetchall():
            credit.setdefault(int(pandaid), []).extend(range(int(first) - 1, int(last)))
    result = {'dataset': args.dataset, 'task': args.task, 'files': out,
              'credited': {str(k): sorted(v) for k, v in credit.items()},
              'registered_events': sum(f['events'] for f in out),
              'credited_events': sum(len(v) for v in credit.values())}
    args.output.write_text(json.dumps(result) + '\n')
    print(json.dumps({k: v for k, v in result.items() if k not in ('files', 'credited')} | {'files': len(out)}))


def scan(args):
    import ROOT
    manifest = json.loads(args.plan.read_text())
    out = {}
    for f in manifest['files']:
        handle = ROOT.TFile.Open(f['url'])
        if not handle or handle.IsZombie():
            raise RuntimeError('Cannot open ' + f['url'])
        tree = handle.Get('events')
        entries = int(tree.GetEntries())
        tree.SetEstimate(entries + 1)
        if tree.Draw('EventHeader.eventNumber', '', 'goff') != entries:
            raise RuntimeError(f"{f['name']}: one EventHeader per event expected")
        values = tree.GetV1()
        ids = [int(values[i]) for i in range(entries)]
        if entries != f['events']:
            raise RuntimeError(f"{f['name']}: {entries} events in the file, {f['events']} registered")
        out[f['name']] = ids
        handle.Close()
        print(f"{f['name'].rsplit('/', 1)[-1]}: {entries}", flush=True)
    args.output.write_text(json.dumps(out) + '\n')


def decide(args):
    manifest = json.loads(args.plan.read_text())
    ids_by_file = json.loads(args.scan.read_text())
    credited = {int(k): set(v) for k, v in manifest['credited'].items()}
    owner = {}
    for pandaid, ids in credited.items():
        for event in ids:
            if event in owner:
                raise RuntimeError(f'Event {event} credited to {owner[event]} and {pandaid}')
            owner[event] = pandaid
    seen, files = set(), []
    for f in manifest['files']:
        ids = ids_by_file[f['name']]
        keep, drop = [], []
        for entry, event in enumerate(ids):
            holder = owner.get(event)
            if holder is not None and holder != f['pandaid']:
                drop.append(entry)                      # another job's credited copy stands
            elif holder is None and event in seen:
                drop.append(entry)                      # no credit anywhere: the first copy stands
            elif event in seen and holder == f['pandaid']:
                drop.append(entry)                      # a repeat inside the owning job's files
            else:
                keep.append(entry)
                seen.add(event)
        action = 'keep' if not drop else 'remove' if not keep else 'rewrite'
        files.append(dict(f, action=action, keep_entries=keep, drop=len(drop), kept=len(keep)))
    kept = sum(f['kept'] for f in files)
    uncredited = sorted(set(e for ids in ids_by_file.values() for e in ids) - set(owner))
    summary = {'dataset': manifest['dataset'], 'files': len(files),
               'keep': sum(f['action'] == 'keep' for f in files),
               'rewrite': sum(f['action'] == 'rewrite' for f in files),
               'remove': sum(f['action'] == 'remove' for f in files),
               'registered_events': sum(len(v) for v in ids_by_file.values()),
               'events_after': kept, 'events_dropped': sum(f['drop'] for f in files),
               'credited_events': len(owner), 'present_without_credit': len(uncredited),
               'credited_but_absent': len(set(owner) - set(e for ids in ids_by_file.values() for e in ids))}
    args.output.write_text(json.dumps({'summary': summary, 'files': files}) + '\n')
    print(json.dumps(summary))


def task_closes(task, pandaids):
    """Each close a job of the task registered, or left registering when the
    job ended, with its units in merge order: {file name: (pandaid, [(fileid,
    startEvent, lastEvent)])}, from the filed harness records. A close the
    job's last record shows registering is read from that record's closing
    and awaiting_close (task 42271: the pilot stopped jobs 6869761 and 6869763
    while their close 44 registered)."""
    from monitor_app.models import EpicProdJob
    out = {}
    for job in EpicProdJob.objects.filter(pandaid__in=pandaids).only('pandaid', 'data'):
        er = (job.data or {}).get('es_record')
        if not er:
            continue
        rec = er['record']
        rec = json.loads(rec) if isinstance(rec, str) else rec
        units = {}
        for u in list(rec.get('done') or []) + list(rec.get('awaiting_close') or []):
            units.setdefault(u['unit_id'], u)
        members = {}
        for u in rec.get('done') or []:
            members.setdefault(u.get('close'), []).append(u['unit_id'])
        named = {}
        for c in rec.get('closes') or []:
            if c.get('outcome') == 'registered' and c.get('did'):
                named[c['index']] = c['did']
        for c in rec.get('closing') or []:
            members[c['index']] = list(c.get('units') or [])
        for index, uids in members.items():
            if index is None:
                continue
            spans = []
            for uid in uids:
                u = units.get(uid)
                if u is None:
                    raise RuntimeError(f'job {job.pandaid} close {index}: unit {uid} not in the record')
                r = u['range']
                first, last = int(r['startEvent']), int(r['lastEvent'])
                if int(u.get('events') or 0) != last - first + 1:
                    raise RuntimeError(f'{uid}: {u.get("events")} events for range {first}-{last}')
                spans.append((int(uid.split('-')[2]), first, last))
            out[(job.pandaid, index)] = (named.get(index), spans)
    return out


def plan_task(args):
    """The decision for a task over several input files, from the harness
    records rather than a scan: the event numbers of different input files
    coincide, so an event is (input file, event), and a close's merged file
    holds its units' events in merge order. PanDA's credit decides as in
    decide(): a copy whose events another job holds credit for goes; with no
    credit anywhere the first copy by file name stays."""
    django_setup()
    from django.db import connections
    from monitor_app.mcp.rucio import _load_catalog, _CATALOGS
    catalog = _load_catalog('es_output_dedup', _CATALOGS['jlab_rucio']['env'])
    scope, dname = args.dataset.split(':', 1)
    listed, page = {}, 1
    while True:
        listing = catalog.list_files(name=dname, scope=scope, page=page, limit=1000)
        if listing.get('error'):
            raise RuntimeError(listing['error'])
        for f in listing.get('data', []):
            listed['/' + f['name'].lstrip('/')] = f
        if not (listing.get('pagination') or {}).get('has_more'):
            break
        page += 1
    with connections['panda'].cursor() as cursor:
        cursor.execute('SELECT pandaid FROM doma_panda.jobsarchived4 WHERE jeditaskid = %s UNION '
                       'SELECT pandaid FROM doma_panda.jobsactive4 WHERE jeditaskid = %s', [args.task, args.task])
        pandaids = [int(p) for (p,) in cursor.fetchall()]
        cursor.execute('SELECT pandaid, fileid, def_min_eventid, def_max_eventid FROM doma_panda.jedi_events '
                       'WHERE jeditaskid = %s AND status IN (3, 6)', [args.task])
        owner = {}
        for pandaid, fileid, first, last in cursor.fetchall():
            for event in range(int(first), int(last) + 1):
                key = (int(fileid), event)
                if key in owner:
                    raise RuntimeError(f'Event {key} credited to {owner[key]} and {pandaid}')
                owner[key] = int(pandaid)
    closes = task_closes(args.task, pandaids)
    # A registering close the record does not name is found in the catalog by
    # its job and index (<stem>.<pandaid>.<close>.eicrecon.edm4eic.root).
    by_job_close = {}
    for n in listed:
        parts = n.rsplit('/', 1)[-1].split('.')
        if len(parts) > 5 and parts[-5].isdigit() and parts[-4].isdigit():
            by_job_close[(int(parts[-5]), int(parts[-4]))] = n
    files, seen, missing = [], set(), []
    for (pandaid, index), (did, spans) in sorted(closes.items(), key=lambda kv: by_job_close.get(kv[0]) or ''):
        name = '/' + did.lstrip('/') if did else by_job_close.get((pandaid, index))
        if name not in listed:
            missing.append({'pandaid': pandaid, 'close': index, 'did': did})
            continue
        keep, drop, entry = [], 0, 0
        for fileid, first, last in spans:
            for event in range(first, last + 1):
                key, holder = (fileid, event), owner.get((fileid, event))
                if (holder is not None and holder != pandaid) or (holder is None and key in seen) \
                        or (holder == pandaid and key in seen):
                    drop += 1
                else:
                    keep.append(entry)
                    seen.add(key)
                entry += 1
        f = listed[name]
        if entry != int(f.get('events') or 0):
            raise RuntimeError(f'{name}: {entry} events in the record, {f.get("events")} registered')
        action = 'keep' if not drop else 'remove' if not keep else 'rewrite'
        files.append({'scope': f['scope'], 'name': name, 'events': entry, 'bytes': f.get('bytes'),
                      'pandaid': pandaid, 'close': index, 'action': action, 'drop': drop, 'kept': len(keep),
                      'keep_entries': keep if action == 'rewrite' else [],
                      'spans': spans if action == 'rewrite' else []})
    unknown = sorted(set(listed) - {f['name'] for f in files})
    changing = [f for f in files if f['action'] != 'keep']
    for first in range(0, len(changing), 1000):
        batch = changing[first:first + 1000]
        replicas = catalog.list_file_replicas(
            dids=[{'scope': f['scope'], 'name': f['name']} for f in batch], page=1, limit=1000)
        if replicas.get('error'):
            raise RuntimeError(replicas['error'])
        by_did = {'/' + r['name'].lstrip('/'): r for r in replicas.get('data', [])}
        for f in batch:
            r = by_did.get(f['name']) or {}
            f['rses'] = sorted((r.get('rses') or {}).keys())
            f['url'] = next((u for rse, paths in (r.get('rses') or {}).items()
                             if (r.get('states') or {}).get(rse) in ('AVAILABLE', 'A')
                             for u in paths if u.startswith('root://')), None)
    summary = {'dataset': args.dataset, 'task': args.task, 'files': len(files),
               'keep': sum(f['action'] == 'keep' for f in files),
               'rewrite': sum(f['action'] == 'rewrite' for f in files),
               'remove': sum(f['action'] == 'remove' for f in files),
               'registered_events': sum(f['events'] for f in files),
               'events_after': sum(f['kept'] for f in files),
               'events_dropped': sum(f['drop'] for f in files),
               'credited_events': len(owner),
               'credited_but_absent': len(set(owner) - seen),
               'present_without_credit': len(seen - set(owner)),
               'records_not_in_catalog': missing, 'catalog_not_in_records': unknown}
    args.output.write_text(json.dumps({'summary': summary, 'files': files}) + '\n')
    print(json.dumps({k: v for k, v in summary.items()}, default=str))


def detach(args):
    """Detach a decision's whole duplicates (action remove) from their dataset,
    as the production account with the PanDA-issued token (swf_epicprod
    jlab_auth.rucio_client): the eicprod X.509 proxy that apply uses could not
    be renewed past 2026-10-28. Runs in the deployed venv; without --execute it
    prints what it would detach. A file already detached is passed over."""
    django_setup()
    from swf_epicprod.jlab_auth import rucio_client
    decision = json.loads(args.decision.read_text())
    scope, dataset = decision['summary']['dataset'].split(':', 1)
    client = rucio_client()
    print(f'catalog client: {getattr(client, "jlab_auth", "token")}, account {client.whoami().get("account")}',
          flush=True)

    def attached():
        return {x['name'].lstrip('/') for x in client.list_files(scope, dataset)}

    present = attached()
    removes = [f for f in decision['files'] if f['action'] == 'remove']
    done = 0
    for f in removes:
        if f['name'].lstrip('/') not in present:
            print(f"detached already: {f['name']}", flush=True)
            continue
        print(('detach ' if args.execute else 'would detach ') + f"{f['name']} ({f['drop']} duplicates of {f['events']})",
              flush=True)
        if args.execute:
            client.detach_dids(scope, dataset, [{'scope': f['scope'], 'name': f['name']}])
            done += 1
    if args.execute:
        left = attached() & {f['name'].lstrip('/') for f in removes}
        if left:
            raise RuntimeError(f'{len(left)} files still attached after detaching: {sorted(left)[:3]}')
    print(json.dumps({'removes': len(removes), 'detached_now': done,
                      'events_detached': sum(f['events'] for f in removes)}))


# The catalog names BNL-XRD's read door (1095: no TLS, no credential); the same
# path is behind its write door (1094), a token door (jlab_auth.TOKEN_DOORS),
# through which the clean copy is also written.
WRITE_DOOR_OF = {'epicxrd1.sdcc.bnl.gov:1095': 'epicxrd1.sdcc.bnl.gov:1094'}


def _disk_replica(client, scope, name):
    """(RSE, door root, door path, adler32) of the file's replica on a disk
    RSE behind a storage-token door (jlab_auth.TOKEN_DOORS)."""
    from urllib.parse import urlparse
    from swf_epicprod.jlab_auth import TOKEN_DOORS
    [replica] = list(client.list_replicas([{'scope': scope, 'name': name}], schemes=['root']))
    for rse, pfns in sorted((replica.get('rses') or {}).items()):
        if 'TAPE' in rse:
            continue
        for pfn in pfns:
            parsed = urlparse(pfn)
            door = f'{parsed.hostname}:{parsed.port}'
            door = WRITE_DOOR_OF.get(door, door)
            if door in TOKEN_DOORS:
                return rse, f'root://{door}', parsed.path, replica.get('adler32')
    raise RuntimeError(f'{name}: no disk replica behind a token door ({sorted(replica.get("rses") or {})})')


def fetch(args):
    """Copy each file a decision rewrites from its disk replica behind a
    token door to WORKDIR/source/, verified by Adler-32 against the catalog,
    and write WORKDIR/decision-local.json, whose rewrite entries read those
    local copies, so skim (campaign image) needs no credential. Deployed
    venv; the read uses a path-scoped PanDA storage token (jlab_auth)."""
    import subprocess
    django_setup()
    from swf_epicprod.jlab_auth import door_access, rucio_client
    decision = json.loads(args.decision.read_text())
    scope = decision['summary']['dataset'].split(':', 1)[0]
    client = rucio_client()
    source = args.workdir / 'source'
    source.mkdir(parents=True, exist_ok=True)
    for f in decision['files']:
        if f['action'] != 'rewrite':
            continue
        rse, door, path, adler = _disk_replica(client, scope, f['name'])
        local = source / f['name'].rsplit('/', 1)[-1]
        if not (local.exists() and adler32_of(local) == adler):
            url, env, how = door_access(door, path, ('storage.read',))
            copy = subprocess.run(['xrdcp', '--nopbar', '--force', f'{url}/{path}', str(local)],
                                  capture_output=True, text=True, timeout=3600, env=env)
            if copy.returncode != 0:
                raise RuntimeError(f'xrdcp from {door} ({how}) exited {copy.returncode}: {copy.stderr.strip()[-300:]}')
            if adler32_of(local) != adler:
                raise RuntimeError(f'{local.name}: adler32 {adler32_of(local)}, the catalog {adler}')
        f.update(url=str(local), rse=rse, door=door, door_path=path)
        print(f'{local.name}: from {rse}, adler32 {adler} verified', flush=True)
    (args.workdir / 'decision-local.json').write_text(json.dumps(decision) + '\n')


def home_token(args):
    """For each file a decision rewrites (after fetch and skim): the clean
    copy put at its deterministic path behind the original's door with a
    PanDA storage token, verified there by size and Adler-32, registered in
    place at the original's RSE into the same dataset through the payload
    registrar's register_in_place as the production account (token), and
    only then the original detached. Deployed venv; without --execute it
    prints what it would do. A step an earlier run did is passed over."""
    import logging
    import subprocess
    django_setup()
    from swf_epicprod.jlab_auth import door_access, rucio_client
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'swf_epicprod' / 'payload'))
    import register_to_rucio as registrar
    logging.basicConfig(level=logging.INFO)
    logger = logging.getLogger('es-dedup')
    decision = json.loads(args.decision.read_text())
    scope, dataset = decision['summary']['dataset'].split(':', 1)
    client = rucio_client()

    def attached():
        return {x['name'].lstrip('/') for x in client.list_files(scope, dataset)}

    for f in decision['files']:
        if f['action'] != 'rewrite':
            continue
        local = args.workdir / clean_name(f['name']).rsplit('/', 1)[-1]
        ok = json.loads((args.workdir / (local.name + '.ok.json')).read_text())
        if ok['events'] != f['kept']:
            raise RuntimeError(f"{local.name}: the clean copy holds {ok['events']} events, the decision {f['kept']}")
        size, adler = local.stat().st_size, adler32_of(local)
        did = clean_name(f['name'])
        prefix = f['door_path'][:f['door_path'].index(f['name'])].rstrip('/')
        path = prefix + did
        present = attached()
        if did.lstrip('/') in present:
            print(f'registered already: {did}', flush=True)
        else:
            read_url, read_env, _ = door_access(f['door'], path, ('storage.read',))
            there = registrar.stored_at(read_url, path, env=read_env)
            if there is None:
                print(('copy ' if args.execute else 'would copy ') + f'{local.name} to {f["door"]}/{path}', flush=True)
                if args.execute:
                    url, env, how = door_access(f['door'], path, ('storage.create',))
                    copy = subprocess.run(['xrdcp', '--nopbar', str(local), f'{url}/{path}'],
                                          capture_output=True, text=True, timeout=3600, env=env)
                    if copy.returncode != 0:
                        raise RuntimeError(f'xrdcp to {f["door"]} ({how}) exited {copy.returncode}: '
                                           f'{copy.stderr.strip()[-300:]}')
                    read_url, read_env, _ = door_access(f['door'], path, ('storage.read',))
                    there = registrar.stored_at(read_url, path, env=read_env)
            if there is not None and tuple(there) != (size, adler):
                raise RuntimeError(f'{f["door"]}/{path} holds {there}, the clean copy {(size, adler)}')
            print(('register ' if args.execute else 'would register ') +
                  f"{did} at {f['rse']} ({ok['events']} events, {size} bytes, adler32 {adler})", flush=True)
            if args.execute:
                registrar.register_in_place(client, scope, did, f['rse'], size, adler, ok['events'], logger)
                if did.lstrip('/') not in attached():
                    raise RuntimeError(did + ' is not attached to the dataset after registration')
        if f['name'].lstrip('/') not in attached():
            print(f"detached already: {f['name']}", flush=True)
            continue
        print(('detach ' if args.execute else 'would detach ') + f"{f['name']} ({f['drop']} duplicates of {f['events']})",
              flush=True)
        if args.execute:
            client.detach_dids(scope, dataset, [{'scope': f['scope'], 'name': f['name']}])


def clean_name(name):
    parts = name.split('.')
    parts[-4] += 'd'
    return '.'.join(parts)


def structure_ok(ROOT, target, url, kept):
    """The copy holds each of the source's objects once, every tree but
    events at the source's newest entry count, and events at the kept count."""
    source, copy = ROOT.TFile.Open(url), ROOT.TFile.Open(str(target))
    try:
        names = list(dict.fromkeys(key.GetName() for key in source.GetListOfKeys()))
        copied = [key.GetName() for key in copy.GetListOfKeys()]
        if sorted(copied) != sorted(names):
            return f'objects {sorted(copied)} against the source {sorted(names)}'
        for name in names:
            original = source.Get(name)
            if not original.InheritsFrom('TTree'):
                continue
            want = kept if name == 'events' else original.GetEntries()
            if copy.Get(name).GetEntries() != want:
                return f'{name}: {copy.Get(name).GetEntries()} entries, expected {want}'
        return None
    finally:
        source.Close()
        copy.Close()


def skim(args):
    import ROOT
    from podio import root_io
    decision = json.loads(args.decision.read_text())
    args.workdir.mkdir(parents=True, exist_ok=True)
    for f in decision['files']:
        if f['action'] != 'rewrite':
            continue
        target = args.workdir / clean_name(f['name']).rsplit('/', 1)[-1]
        done = args.workdir / (target.name + '.ok.json')
        if target.exists() and done.exists() and json.loads(done.read_text())['events'] == f['kept']:
            problem = structure_ok(ROOT, target, f['url'], f['kept'])
            if problem is None:
                continue
            print(f'{target.name}: rewriting, {problem}', flush=True)
            done.unlink()
        source = ROOT.TFile.Open(f['url'])
        if not source or source.IsZombie():
            raise RuntimeError('Cannot open ' + f['url'])
        if f.get('spans'):
            # A plan-task decision chose its entries from the records' merge
            # order; the file's own event numbers (zero-based, startEvent - 1)
            # must be exactly that order, or nothing is written.
            tree = source.Get('events')
            tree.SetEstimate(tree.GetEntries() + 1)
            n = tree.Draw('EventHeader.eventNumber', '', 'goff')
            numbers = [int(tree.GetV1()[i]) for i in range(n)]
            expected = [e - 1 for _, first, last in f['spans'] for e in range(first, last + 1)]
            if numbers != expected:
                first_bad = next((i for i, (a, b) in enumerate(zip(numbers, expected)) if a != b), None)
                raise RuntimeError(f"{f['name']}: {len(numbers)} events in the file, {len(expected)} in the "
                                   f"records' order; first difference at entry {first_bad}")
            print(f"{target.name}: the file's {len(numbers)} event numbers match the records' order", flush=True)
        out = ROOT.TFile(str(target) + '.tmp', 'RECREATE', '', source.GetCompressionSettings())
        # A file may keep older cycles of a tree beside the newest (ROOT's
        # backup of a tree written in steps); each object is copied once,
        # from its newest cycle, as a reader sees it.
        names = list(dict.fromkeys(key.GetName() for key in source.GetListOfKeys()))
        for name in names:
            obj = source.Get(name)
            if not obj.InheritsFrom('TTree'):
                out.cd()
                obj.Write(name)
                continue
            if name == 'events':
                entries = ROOT.TEntryList('keep', 'kept entries', obj)
                for entry in f['keep_entries']:
                    entries.Enter(entry)
                obj.SetEntryList(entries)
                out.cd()
                copy = obj.CopyTree('')
            else:
                out.cd()
                copy = obj.CloneTree(-1, 'fast')
            copy.Write(name, ROOT.TObject.kOverwrite)
        out.Close()
        source.Close()
        os.replace(str(target) + '.tmp', target)
        # The copy as a consumer reads it: the normal PODIO reader, every event,
        # every collection of the first, and exactly the kept identities.
        reader = root_io.Reader(str(target))
        ids, collections = [], None
        for frame in reader.get('events'):
            if collections is None:
                collections = sorted(frame.getAvailableCollections())
                for name in collections:
                    len(frame.get(name))
            ids.append(int(frame.get('EventHeader')[0].getEventNumber()))
        source = ROOT.TFile.Open(f['url'])
        tree = source.Get('events')
        tree.SetEstimate(tree.GetEntries() + 1)
        tree.Draw('EventHeader.eventNumber', '', 'goff')
        expected = [int(tree.GetV1()[i]) for i in f['keep_entries']]
        source.Close()
        if ids != expected or len(ids) != f['kept']:
            raise RuntimeError(f'{target.name}: read back {len(ids)} events, expected {f["kept"]}')
        problem = structure_ok(ROOT, target, f['url'], f['kept'])
        if problem is not None:
            raise RuntimeError(f'{target.name}: {problem}')
        (args.workdir / (target.name + '.ok.json')).write_text(json.dumps(
            {'events': len(ids), 'collections': len(collections or []), 'bytes': target.stat().st_size}) + '\n')
        print(f'{target.name}: {len(ids)} events, {len(collections or [])} collections', flush=True)


def adler32_of(path):
    import zlib
    value = 1
    with open(path, 'rb') as handle:
        for block in iter(lambda: handle.read(1 << 24), b''):
            value = zlib.adler32(block, value)
    return f'{value:08x}'


DOOR, PREFIX, RSE = 'root://epicxrd1.sdcc.bnl.gov:1094', '/eic/EPIC', 'BNL-XRD'


def home(registrar, local, did, logger, execute):
    """The clean copy at its deterministic path behind the door, verified
    there by size and Adler-32 against the local file: (size, adler32).
    The copy is made with the X.509 proxy; an existing file of other
    content is never overwritten."""
    import subprocess
    size, adler = local.stat().st_size, adler32_of(local)
    path = f"{PREFIX}/{did.lstrip('/')}"
    there = registrar.stored_at(DOOR, path)
    if there is None:
        check = registrar._xrd([DOOR, 'stat', path], 120)
        print(f"door stat {path}: rc {check.returncode} {(check.stderr or '').strip()[-300:]}; "
              f"auth {({k: v for k, v in os.environ.items() if 'X509' in k or k.startswith(('XRD', 'Xrd', 'BEARER'))})}",
              flush=True)
    if there is None and execute:
        copy = subprocess.run(['xrdcp', '--nopbar', str(local), f'{DOOR}/{path}'],
                              capture_output=True, text=True, timeout=1800)
        if copy.returncode != 0:
            raise RuntimeError(f'xrdcp to {DOOR}/{path} exited {copy.returncode}: {copy.stderr.strip()[-300:]}')
        there = registrar.stored_at(DOOR, path)
    if there is None:
        return None
    if there != (size, adler):
        raise RuntimeError(f'{DOOR}/{path} holds {there}, the clean copy {(size, adler)}')
    return size, adler


def apply(args):
    import logging
    import shutil
    import tempfile
    decision = json.loads(args.decision.read_text())
    scope, dataset = decision['summary']['dataset'].split(':', 1)
    payload = Path(__file__).resolve().parents[1] / 'swf_epicprod' / 'payload'
    proxy = Path(tempfile.mkdtemp()) / 'x509up'
    shutil.copy(args.proxy, proxy)
    proxy.chmod(0o600)
    env = dict(os.environ, X509_USER_PROXY=str(proxy), RUCIO_CONFIG=str(payload / 'rucio.cfg'),
               RUCIO_ACCOUNT='eicprod', REGISTRATION_STAGGER_MAX_S='0',
               X509_CERT_DIR=str(args.ca_dir))
    if not os.path.isdir(env['X509_CERT_DIR']):
        raise RuntimeError(f"No CA directory at {env['X509_CERT_DIR']}: bind the host's into the image")
    os.environ.update(env)
    from rucio.client import Client
    client = Client()
    # The payload's registrar, in this process: its door check and its
    # in-place registration (one call for the replica and the attachment,
    # then the event count).
    sys.path.insert(0, str(payload))
    import register_to_rucio as registrar
    logger = logging.getLogger('es-dedup')
    logging.basicConfig(level=logging.INFO)

    def attached():
        return {x['name'].lstrip('/') for x in client.list_files(scope, dataset)}

    present = attached()
    for f in decision['files']:
        if f['action'] == 'keep':
            continue
        if f['name'].lstrip('/') not in present:
            print(f"detached already: {f['name']}", flush=True)
            continue
        if f['action'] == 'rewrite':
            local = args.workdir / clean_name(f['name']).rsplit('/', 1)[-1]
            ok = json.loads((args.workdir / (local.name + '.ok.json')).read_text())
            if ok['events'] != f['kept']:
                raise RuntimeError(f"{local.name}: the clean copy holds {ok['events']} events, the decision {f['kept']}")
            did = clean_name(f['name'])
            if did.lstrip('/') in present:
                print(f'registered already: {did}', flush=True)
            else:
                print(('register ' if args.execute else 'would register ') + f"{did} ({ok['events']} events)", flush=True)
                stored = home(registrar, local, did, logger, args.execute)
                if args.execute:
                    registrar.register_in_place(client, scope, did, RSE, stored[0], stored[1], ok['events'], logger)
                    if did.lstrip('/') not in attached():
                        raise RuntimeError(did + ' is not attached to the dataset after registration')
        print(('detach ' if args.execute else 'would detach ') + f"{f['name']} ({f['drop']} duplicates of {f['events']})", flush=True)
        if args.execute:
            client.detach_dids(scope, dataset, [{'scope': f['scope'], 'name': f['name']}])


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='command', required=True)
    p = sub.add_parser('plan'); p.add_argument('--dataset', required=True); p.add_argument('--task', type=int, required=True)
    p.add_argument('--output', type=Path, required=True)
    p = sub.add_parser('plan-task'); p.add_argument('--dataset', required=True); p.add_argument('--task', type=int, required=True)
    p.add_argument('--output', type=Path, required=True)
    p = sub.add_parser('detach'); p.add_argument('--decision', type=Path, required=True)
    p.add_argument('--execute', action='store_true')
    p = sub.add_parser('fetch'); p.add_argument('--decision', type=Path, required=True)
    p.add_argument('--workdir', type=Path, required=True)
    p = sub.add_parser('home'); p.add_argument('--decision', type=Path, required=True)
    p.add_argument('--workdir', type=Path, required=True); p.add_argument('--execute', action='store_true')
    p = sub.add_parser('scan'); p.add_argument('--plan', type=Path, required=True); p.add_argument('--output', type=Path, required=True)
    p = sub.add_parser('decide'); p.add_argument('--plan', type=Path, required=True); p.add_argument('--scan', type=Path, required=True)
    p.add_argument('--output', type=Path, required=True)
    p = sub.add_parser('skim'); p.add_argument('--decision', type=Path, required=True); p.add_argument('--workdir', type=Path, required=True)
    p = sub.add_parser('apply'); p.add_argument('--decision', type=Path, required=True); p.add_argument('--workdir', type=Path, required=True)
    p.add_argument('--proxy', type=Path, required=True); p.add_argument('--execute', action='store_true')
    # The campaign image sets X509_CERT_DIR to its own /opt/local/certificates,
    # against which the BNL door's TLS handshake fails; the host's, bound in, works.
    p.add_argument('--ca-dir', type=Path, default=Path('/etc/grid-security/certificates'))
    args = parser.parse_args()
    {'plan': plan, 'plan-task': plan_task, 'detach': detach, 'fetch': fetch, 'home': home_token, 'scan': scan, 'decide': decide, 'skim': skim,
     'apply': apply}[args.command](args)


if __name__ == '__main__':
    main()
