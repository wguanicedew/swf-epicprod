#!/usr/bin/env python3
"""Have Harvester kill a queue's live workers submitted before a time.

Runs on a Harvester host as root, with Harvester's Python, read from stdin:

    ssh ... "sudo PANDA_HOME=/opt/harvester /opt/harvester/bin/python - \\
        --site JLAB_PanDA_1 --before 2026-12-03T16:29:10Z [--apply]" \\
        < scripts/harvester-kill-workers-before.py

Harvester's own kill (``harvester-admin kill workers``, the PanDA sweep
command) selects by status, computing element or submission host. This
selects by submission time as well, so the workers of a superseded
template are removed and those of the live one kept: it sets their
``killTime`` through Harvester's ``mark_workers_to_kill_by_workerids``
and Harvester's sweeper kills them and records their end, as for any
kill it orders. Never condor_rm. Without --apply it prints what it would
mark. Statuses: submitted, idle, running.
"""
import argparse
import datetime
import sys

from pandaharvester.harvestercore.db_proxy import DBProxy

LIVE = ('submitted', 'idle', 'running')


def main(argv):
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('--site', required=True)
    ap.add_argument('--before', required=True, help='UTC, e.g. 2026-12-03T16:29:10Z')
    ap.add_argument('--apply', action='store_true')
    a = ap.parse_args(argv)
    before = datetime.datetime.strptime(a.before, '%Y-%m-%dT%H:%M:%SZ')
    db = DBProxy()
    db.execute('SELECT workerID, status, submitTime FROM work_table '
               'WHERE computingSite=:site AND killTime IS NULL AND submitTime<:before '
               'AND status IN (:s1,:s2,:s3)',
               {':site': a.site, ':before': before,
                ':s1': LIVE[0], ':s2': LIVE[1], ':s3': LIVE[2]})
    rows = db.cur.fetchall()
    db.commit()
    by_status = {}
    for _, status, _ in rows:
        by_status[status] = by_status.get(status, 0) + 1
    print(f'{a.site}: {len(rows)} live workers submitted before {a.before} {by_status}')
    if rows:
        print('earliest', min(r[2] for r in rows), 'latest', max(r[2] for r in rows))
    if not a.apply or not rows:
        return 0
    n = db.mark_workers_to_kill_by_workerids([r[0] for r in rows])
    if n is None:
        print('Harvester refused the kill; see panda-db_proxy.log', file=sys.stderr)
        return 1
    print(f'marked {n} for the sweeper')
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
