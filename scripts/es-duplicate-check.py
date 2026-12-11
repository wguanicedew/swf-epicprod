#!/usr/bin/env python3
"""Find the events an Event Service task registered more than once, and why.

Read-only. Runs in the deployed monitor's environment:

    /opt/swf-monitor/current/.venv/bin/python scripts/es-duplicate-check.py --task 42271 \\
        --dataset epic:/RECO/... [--output REPORT.json]

Three records are compared, per input file (a task over several input files
numbers its events within each file, so an event is (file, event number)):

- what each job's harness record says it registered: every done unit of a
  registered close, with its input file (the unit id's file id) and its
  one-based startEvent..lastEvent (``EpicProdJob.data['es_record']``);
- what PanDA credited: JEDI_Events rows finished or done (3, 6) per job;
- what the catalog holds: the output dataset's files at JLab Rucio, each named
  <stem>.<pandaid>.<close>.eicrecon.edm4eic.root, against the records' closes.

An event registered by two jobs is a duplicate. For each pair of jobs it
reports the events they share and the JEDI status of each copy's ranges, which
says which copy PanDA credited and which job's ranges went back to the task.
es-dedup.py removes duplicates from a single-input dataset; this check is the
reading that comes first.
"""
import argparse
import collections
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


def catalog_files(dataset):
    """The dataset's files at JLab Rucio, every page: {name: events}."""
    from monitor_app.mcp.rucio import _load_catalog, _CATALOGS
    catalog = _load_catalog('es_duplicate_check', _CATALOGS['jlab_rucio']['env'])
    scope, name = dataset.split(':', 1)
    out, page = {}, 1
    while True:
        listing = catalog.list_files(name=name, scope=scope, page=page, limit=1000)
        if listing.get('error'):
            raise RuntimeError(listing['error'])
        for f in listing.get('data', []):
            out[f['name']] = int(f.get('events') or 0)
        if not (listing.get('pagination') or {}).get('has_more'):
            return out
        page += 1


def main(argv):
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('--task', type=int, required=True)
    ap.add_argument('--dataset', required=True, help='scope:name of the output dataset')
    ap.add_argument('--output', type=Path)
    a = ap.parse_args(argv)
    django_setup()
    from django.db import connections
    from monitor_app.models import EpicProdJob

    pc = connections['panda'].cursor()
    pc.execute('SELECT pandaid, jobstatus, jobsubstatus, starttime, endtime FROM doma_panda.jobsarchived4 '
               'WHERE jeditaskid = %s UNION ALL SELECT pandaid, jobstatus, jobsubstatus, starttime, endtime '
               'FROM doma_panda.jobsactive4 WHERE jeditaskid = %s', [a.task, a.task])
    jobs = {int(p): {'status': s, 'substatus': ss, 'start': str(st), 'end': str(en)}
            for p, s, ss, st, en in pc.fetchall()}
    pc.execute("SELECT c.fileid, c.lfn, c.nevents FROM doma_panda.jedi_dataset_contents c "
               "JOIN doma_panda.jedi_datasets d ON d.jeditaskid = c.jeditaskid AND d.datasetid = c.datasetid "
               "WHERE c.jeditaskid = %s AND d.type = 'input'", [a.task])
    inputs = {int(f): (lfn, int(n or 0)) for f, lfn, n in pc.fetchall()}

    # What each job's record says it registered.
    units, closes, no_record = [], {}, []
    for j in EpicProdJob.objects.filter(pandaid__in=list(jobs)).only('pandaid', 'data'):
        er = (j.data or {}).get('es_record')
        if not er:
            no_record.append(j.pandaid)
            continue
        rec = er['record']
        rec = json.loads(rec) if isinstance(rec, str) else rec
        registered = {c['index']: c for c in rec.get('closes') or [] if c.get('outcome') == 'registered'}
        for idx, c in registered.items():
            closes[c.get('did')] = (j.pandaid, idx, int(c.get('events') or 0))
        for u in rec.get('done') or []:
            if u.get('close') not in registered:
                continue
            fileid = int(u['unit_id'].split('-')[2])
            r = u['range']
            units.append((fileid, int(r['startEvent']), int(r['lastEvent']), j.pandaid, u['close']))
    missing_records = sorted(set(jobs) - {u[3] for u in units} - set(no_record))

    # Coverage per input file.
    cover = {f: bytearray(n + 2) for f, (_, n) in inputs.items()}
    for f, s, e, _, _ in units:
        c = cover[f]
        for ev in range(s, e + 1):
            if c[ev] < 255:
                c[ev] += 1
    dup_events, extra_copies, uncovered = 0, 0, 0
    per_file = {}
    for f, c in cover.items():
        n = inputs[f][1]
        d = sum(1 for ev in range(1, n + 1) if c[ev] > 1)
        x = sum(c[ev] - 1 for ev in range(1, n + 1) if c[ev] > 1)
        u = sum(1 for ev in range(1, n + 1) if c[ev] == 0)
        dup_events, extra_copies, uncovered = dup_events + d, extra_copies + x, uncovered + u
        per_file[inputs[f][0]] = {'duplicated_events': d, 'extra_copies': x, 'not_registered': u}

    # Which jobs share the duplicated events.
    holders = collections.defaultdict(list)
    for f, s, e, p, idx in units:
        c = cover[f]
        for ev in range(s, e + 1):
            if c[ev] > 1:
                holders[(f, ev)].append(p)
    pairs = collections.Counter()
    for hs in holders.values():
        hs = sorted(set(hs))
        for i in range(len(hs)):
            for k in range(i + 1, len(hs)):
                pairs[(hs[i], hs[k])] += 1

    # PanDA's view of each duplicated job's ranges.
    dup_jobs = sorted({p for pr in pairs for p in pr})
    jedi = collections.defaultdict(dict)
    if dup_jobs:
        pc.execute('SELECT pandaid, status, SUM(def_max_eventid - def_min_eventid + 1) FROM doma_panda.jedi_events '
                   'WHERE jeditaskid = %s AND pandaid = ANY(%s) GROUP BY 1, 2', [a.task, dup_jobs])
        for p, s, n in pc.fetchall():
            jedi[int(p)][int(s)] = int(n)
    pc.execute('SELECT SUM(def_max_eventid - def_min_eventid + 1) FROM doma_panda.jedi_events '
               'WHERE jeditaskid = %s AND status IN (3, 6)', [a.task])
    credited = int(pc.fetchone()[0] or 0)

    # The catalog against the records.
    cat = catalog_files(a.dataset)
    not_in_records = {n: ev for n, ev in cat.items() if n not in closes}
    not_in_catalog = {n: v for n, v in closes.items() if n not in cat}

    report = {
        'task': a.task, 'dataset': a.dataset, 'jobs': len(jobs), 'jobs_without_record': no_record,
        'jobs_registering_nothing': missing_records,
        'input_events': sum(n for _, n in inputs.values()), 'credited_events': credited,
        'record_closes': len(closes), 'record_events': sum(v[2] for v in closes.values()),
        'catalog_files': len(cat), 'catalog_events': sum(cat.values()),
        'duplicated_events': dup_events, 'extra_copies': extra_copies, 'not_registered': uncovered,
        'per_file': per_file,
        'pairs': [{'jobs': list(pr), 'shared_events': n,
                   'jedi_events_by_status': {str(p): jedi.get(p, {}) for p in pr},
                   'job_state': {str(p): jobs.get(p) for p in pr}}
                  for pr, n in pairs.most_common()],
        'catalog_not_in_records': not_in_records,
        'records_not_in_catalog': {n: list(v) for n, v in not_in_catalog.items()},
    }
    if a.output:
        a.output.write_text(json.dumps(report, indent=1, default=str) + '\n')
    brief = {k: v for k, v in report.items() if k not in ('per_file', 'pairs')}
    brief['pairs'] = report['pairs'][:25]
    print(json.dumps(brief, indent=1, default=str))
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
