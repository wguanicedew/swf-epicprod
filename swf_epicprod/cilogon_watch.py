"""The CILogon watch: whether the token issuer issues storage tokens, and the
release of the tasks the task failure guard paused for its refusals.

Each front cycle it asks the PanDA server, with the robot proxy, for a
storage token at every door that takes them (jlab_auth.TOKEN_DOORS: BNL's
stash, JLab, Lancaster), each at a path of its own, so neither the robot's
cache nor the server's answers it, and counts the production jobs that
ended since its last check refused a storage token (``token_refused``) and
the hosts they ran on. CILogon is judged broken on what a cycle sees across
production, never on one refusal: at least ``BROKEN_JOBS`` refused jobs on at
least ``BROKEN_HOSTS`` hosts, or one door refusing the watch's token
``DOOR_REFUSED_CYCLES`` cycles running. A cycle is clean when every door's
token is issued and fewer than ``CLEAN_JOBS_BELOW`` jobs were refused. After
``CLEAN_TO_RELEASE`` clean cycles in a row it resumes each task held for
CILogon (a verified guard pause with ``hold: cilogon``, task_failure_guard)
that is still paused with no other operation on it since the pause. A task
paused for any other reason is never touched.

Torre Wenaus, 2026-12-04: "job kills register properly that cilogon killed
thjem. tasks register that they are pausing because cilogon killed their
jobs. Brain registers that CIlogon has jhust started working agaiun so all
these cilogon holds can continue." docs/CONTINUOUS_PRODUCTION.md, CILogon
holds.
"""

import time
from datetime import datetime, timezone

STATE_KEY = 'cilogon_state'
STATE_TTL_S = 24 * 3600
SOURCE = 'front_cilogon_release'
# The tokens the watch asks for: one at each door that takes the PanDA
# server's storage tokens, under a path of its own for each check. CILogon
# can issue one door's token and refuse another's: on 2026-12-05 from 07:05
# ET the stash's was issued at every check while jobs were refused
# Lancaster's and JLab's. The path is the scope path, the door's
# oidc_base_path removed (jlab_auth.scope_path); a door not named here
# takes the EPIC tree's.
WATCH_ROOTS = {'xgate.hec.lancs.ac.uk': '/epic'}
WATCH_ROOT = '/eic/EPIC'
WATCH_DIR = '.cilogon-watch'
TIMEOUT_S = 30
# Clean cycles in a row before the holds are released (Torre's "yes" to two,
# 2026-12-04).
CLEAN_TO_RELEASE = 2
# When CILogon is judged broken, and when a cycle is clean (Torre's approval
# on Poke, 2026-12-06). From 2026-11-29 to 2026-12-06 every cycle of the five
# outages but their brief lulls saw 62 to 1,189 refused jobs on hundreds of
# hosts; outside them a cycle saw at most one.
BROKEN_JOBS = 50
BROKEN_HOSTS = 10
DOOR_REFUSED_CYCLES = 2
CLEAN_JOBS_BELOW = 5
# The payload's exits for a storage token the PanDA server refused: 90 at
# the landing, 91 at upload (EPICPROD_PAYLOAD.md, item 30).
TOKEN_REFUSED_EXITS = (90, 91)
# Before payload 0.25.47 the same refusal ended the job as exit 78
# (registration failed), the pilot's diagnostic naming the token: CILogon's
# refusal ("Failed to obtain token: received None for audience=...") or the
# PanDA server's token service unavailable (503 on /creds/get_access_token).
# They were 1,296 of the 1,299 exit-78 failures of 2026-12-05 07:05 to 08:35
# ET, on tasks 42334 and 42321, which the guard paused as ordinary failures.
TOKEN_DIAG_EXIT = 78
TOKEN_DIAG = 'Failed to obtain token'
TOKEN_SERVICE_DIAG = ('Service Unavailable', 'get_access_token')


def _code(value):
    try:
        return int(str(value or 0).strip() or 0)
    except ValueError:
        return 0


def token_refused(exe, trans, pilot_diag=''):
    """Whether a failed job was refused a storage token: payload exit 90 or
    91 (as executor or transformation code), or exit 78 with the pilot's
    diagnostic naming the token. The one rule for the watch's job count and
    the task failure guard's CILogon hold."""
    codes = {_code(exe), _code(trans)}
    if codes & set(TOKEN_REFUSED_EXITS):
        return True
    diag = str(pilot_diag or '')
    return TOKEN_DIAG_EXIT in codes and (
        TOKEN_DIAG in diag or all(part in diag for part in TOKEN_SERVICE_DIAG))


def token_refused_sql():
    """``token_refused`` as an SQL predicate over a PanDA job row: (text,
    params). transexitcode is text in the job tables, exeerrorcode a
    number."""
    exits = list(TOKEN_REFUSED_EXITS)
    text = ('(exeerrorcode = ANY(%s) OR transexitcode = ANY(%s) OR '
            '((exeerrorcode = %s OR transexitcode = %s) AND '
            '(piloterrordiag LIKE %s OR (piloterrordiag LIKE %s AND piloterrordiag LIKE %s))))')
    params = [exits, [str(c) for c in exits], TOKEN_DIAG_EXIT, str(TOKEN_DIAG_EXIT),
              f'%{TOKEN_DIAG}%'] + [f'%{part}%' for part in TOKEN_SERVICE_DIAG]
    return text, params


def doors():
    """[(host, scope path root)] for each door that takes storage tokens."""
    from swf_epicprod import jlab_auth
    hosts = sorted({door.rsplit(':', 1)[0] for door in jlab_auth.TOKEN_DOORS})
    return [(host, WATCH_ROOTS.get(host, WATCH_ROOT)) for host in hosts]


def _ask_door(host, path):
    """One token request at one door: (outcome, detail), the outcome
    'issued', 'refused' (the server answered and gave none, or its token
    service answered 503, as it did for jobs on 2026-12-05), or
    'no_answer'."""
    from swf_epicprod import jlab_auth
    try:
        jlab_auth.panda_token('storage', audience=host,
                              scope=f'storage.create:{path}', timeout=TIMEOUT_S)
    except jlab_auth.TokenRefused as exc:
        return 'refused', str(exc)
    except jlab_auth.NoToken as exc:
        response = getattr(exc.__context__, 'response', None)
        if getattr(response, 'status_code', None) == 503:
            return 'refused', str(exc)
        return 'no_answer', str(exc)
    return 'issued', ''


def ask_token(now=None, ask_door=_ask_door):
    """One token request at each door: (outcome, detail, {host: outcome}).
    The outcome is 'refused' when any door refused, else 'no_answer' when
    any gave no answer, else 'issued'; the detail names the doors that were
    not issued a token."""
    stamp = int(now if now is not None else time.time())
    by_door, details = {}, []
    for host, root in doors():
        outcome, detail = ask_door(host, f'{root}/{WATCH_DIR}/{stamp}')
        by_door[host] = outcome
        if outcome != 'issued':
            details.append(f'{host}: {detail}')
    outcomes = set(by_door.values())
    overall = ('refused' if 'refused' in outcomes else
               'no_answer' if 'no_answer' in outcomes or not by_door else 'issued')
    return overall, '; '.join(details), by_door


def jobs_refused(queues, since):
    """Production jobs on ``queues`` that ended at or after ``since`` (an
    aware datetime) refused a storage token (``token_refused``):
    ({jeditaskid: count}, number of hosts they ran on). A host is the
    node of the job's modificationhost, its batch slot removed."""
    from django.db import connections
    from monitor_app.panda.constants import PANDA_SCHEMA
    if not queues or since is None:
        return {}, 0
    cutoff = since.astimezone(timezone.utc).replace(tzinfo=None)
    refused, refused_params = token_refused_sql()
    predicate = ("jobstatus = 'failed' AND computingsite = ANY(%s) AND endtime >= %s "
                 f"AND {refused}")
    params = [list(queues), cutoff] + refused_params
    with connections['panda'].cursor() as cursor:
        cursor.execute(
            'SELECT jeditaskid, modificationhost, count(*) FROM ('
            f'SELECT pandaid, jeditaskid, modificationhost FROM "{PANDA_SCHEMA}".jobsactive4 WHERE {predicate} '
            'UNION '
            f'SELECT pandaid, jeditaskid, modificationhost FROM "{PANDA_SCHEMA}".jobsarchived4 WHERE {predicate}'
            ') jobs GROUP BY jeditaskid, modificationhost', params + params)
        by_task, hosts = {}, set()
        for task, host, n in cursor.fetchall():
            by_task[int(task)] = by_task.get(int(task), 0) + int(n)
            if host:
                hosts.add(str(host).rsplit('@', 1)[-1])
        return by_task, len(hosts)


def advance(previous, outcome, refused_jobs, now, door_outcomes=None, refused_hosts=0):
    """The next state from the previous one, this check's outcome, each
    door's, and the jobs refused since the last check with the number of
    hosts they ran on. ``state`` goes 'down' on a broken cycle (at least
    ``BROKEN_JOBS`` refused jobs on at least ``BROKEN_HOSTS`` hosts, or a
    door refusing ``DOOR_REFUSED_CYCLES`` cycles running) and back 'up'
    after ``CLEAN_TO_RELEASE`` clean cycles in a row (every door issued,
    fewer than ``CLEAN_JOBS_BELOW`` jobs refused); a check with no answer
    breaks the run of clean cycles."""
    previous = previous or {}
    state = previous.get('state') or 'up'
    since = previous.get('since')
    doors_now = dict(door_outcomes or {})
    jobs = sum(refused_jobs.values())
    prior = previous.get('door_refused_run') or {}
    door_run = {host: (int(prior.get(host) or 0) + 1) if result == 'refused' else 0
                for host, result in doors_now.items()}
    by_jobs = jobs >= BROKEN_JOBS and refused_hosts >= BROKEN_HOSTS
    by_doors = sorted(host for host, n in door_run.items() if n >= DOOR_REFUSED_CYCLES)
    clean = outcome == 'issued' and jobs < CLEAN_JOBS_BELOW
    run = (int(previous.get('clean_run') or 0) + 1) if clean else 0
    if (by_jobs or by_doors) and state != 'down':
        state, since = 'down', now.isoformat()
    elif state == 'down' and run >= CLEAN_TO_RELEASE:
        state, since = 'up', now.isoformat()
    return {'state': state, 'since': since or now.isoformat(), 'checked_at': now.isoformat(),
            'outcome': outcome, 'doors': doors_now, 'door_refused_run': door_run,
            'broken_by_jobs': by_jobs, 'broken_by_doors': by_doors,
            'clean_run': run, 'jobs_refused': jobs, 'refused_hosts': refused_hosts,
            'jobs_refused_by_task': {str(k): v for k, v in sorted(refused_jobs.items())},
            'last_refused_at': (now.isoformat() if outcome == 'refused' or refused_jobs
                                else previous.get('last_refused_at'))}


def held_tasks():
    """The tasks held for CILogon: each task's latest verified guard pause
    with ``hold: cilogon`` and no operation on the task requested after it,
    the task still paused in PanDA. [(task, pause record)]."""
    from monitor_app.models import PandaTaskOperation
    from monitor_app.panda.queries import get_task_operation_targets
    holds = {}
    for op in (PandaTaskOperation.objects
               .filter(operation='pause', status='verified', evidence__hold='cilogon')
               .order_by('jedi_task_id', '-requested_at')):
        holds.setdefault(op.jedi_task_id, op)
    out = []
    for task_id, op in holds.items():
        if (PandaTaskOperation.objects.filter(jedi_task_id=task_id,
                                              requested_at__gt=op.requested_at).exists()):
            continue
        current = get_task_operation_targets([task_id])
        if current and current[0]['status'] == 'paused':
            out.append((current[0], op))
    return out


def _release(task, pause, created_by, state):
    from monitor_app.epicprod_logging import log_epicprod_action
    from monitor_app.panda.operations import queue_task_operation
    record, created = queue_task_operation(
        task=task, operation='resume', requested_by=created_by, source=SOURCE,
        evidence={'hold': 'cilogon', 'pause_operation_id': str(pause.id),
                  'clean_run': state['clean_run'], 'checked_at': state['checked_at']},
        reason='CILogon issues tokens again')
    if created:
        log_epicprod_action(
            'front', 'cilogon_release', subject_type='panda_task',
            subject_key=str(task['jeditaskid']), subject_label=task['taskname'],
            username=created_by, outcome='resume_requested', sublevel='normal',
            live_default=False, message=f"Resuming {task['taskname']}: CILogon issues tokens again",
            operation_id=str(record.id), pause_operation_id=str(pause.id))
    return {'jeditaskid': task['jeditaskid'], 'taskname': task['taskname'],
            'outcome': 'resume_requested' if created else 'resume_pending',
            'operation_id': str(record.id)}


def read_state():
    from monitor_app.models import CachedProduct
    row = CachedProduct.objects.filter(key=STATE_KEY).first()
    return (row.value if row is not None else None) or {}


def run(queues, *, enabled, mode, dry_run, created_by, now=None, ask=ask_token):
    """One front cycle of the watch: the check, the state, and in the
    front's active mode the release of the CILogon holds. Returns the
    cycle's record."""
    from monitor_app.cached_product import get_product
    from monitor_app.epicprod_logging import log_epicprod_action

    if not enabled:
        return {}
    now = now or datetime.now(timezone.utc)
    previous = read_state()
    last = previous.get('checked_at')
    since = datetime.fromisoformat(last) if last else now
    outcome, detail, by_door = ask()
    refused, hosts = jobs_refused(queues, since)
    state = advance(previous, outcome, refused, now, by_door, hosts)
    state['detail'] = ' '.join((detail or '').split())[:600]
    record = dict(state, releases=[])
    if not dry_run:
        get_product(STATE_KEY, lambda: state, ttl_seconds=STATE_TTL_S, refresh=True)
        went = previous.get('state') or 'up'
        if state['state'] != went:
            down = state['state'] == 'down'
            seen = []
            if state['broken_by_jobs']:
                seen.append(f"{state['jobs_refused']} jobs on {state['refused_hosts']} nodes")
            if state['broken_by_doors']:
                seen.append('at ' + ', '.join(state['broken_by_doors']))
            log_epicprod_action(
                'front', 'cilogon_state', subject_type='service', subject_key='cilogon',
                subject_label='CILogon', username=created_by,
                outcome=state['state'], sublevel='high' if down else 'normal', live_default=True,
                message=('CILogon refusing storage tokens: ' + '; '.join(seen)
                         if down else 'CILogon issuing storage tokens again'),
                check=state['outcome'], clean_run=state['clean_run'],
                jobs_refused=state['jobs_refused'], refused_hosts=state['refused_hosts'],
                detail=state['detail'])
    if state['clean_run'] >= CLEAN_TO_RELEASE:
        held = held_tasks()
        acting = mode == 'active' and not dry_run
        for task, pause in held:
            if acting:
                record['releases'].append(_release(task, pause, created_by, state))
            else:
                record['releases'].append({'jeditaskid': task['jeditaskid'],
                                           'taskname': task['taskname'],
                                           'outcome': 'would_resume'})
    return record
