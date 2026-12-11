#!/usr/bin/env python3
"""The node harness's front end (docs/NODE_EVENT_DISPATCHER.md): takes
event ranges from the pilot's channel, keeps N slots fed through their
inboxes, reports each range's outcome to the pilot, and owns the
deadline. It runs where the pilot runs an Event Service payload, outside
the task's image; each slot is one long-lived container running
es_slot.py, with its own resident EICrecon.

    es_harness.py --slots N --work <dir> --sandbox <dir> --image <image>
                  --csv-base <manifest base> --stamp <stamp>
                  [--channel <yampl name>] [--ranges-file <json>]
                  [--input <staged file>] [--deadline-s S --margin-s M]
                  [--env KEY=VALUE ...] [--summary <json>]

The channel is the pilot's yampl socket (PILOT_EVENTRANGECHANNEL when not
given); --ranges-file feeds a list of range dicts instead, the loopback
without a pilot. A unit is one range, or with --events-per-unit K (a
fine-grained task, one event per range) up to K consecutive ranges of
one block of K events, run as one chunk of the row and reported range by
range after; K is the loss quantum, the block's index names the chunk.
With --close-s S (ES_CLOSE_S) the units hand their validated RECO to the
harness instead of registering it, and every S seconds, and at the end,
the harness merges the units since the last close into one podio file
and registers it (es_close.sh in the image: the Package of the design);
a unit's ranges are reported to the pilot only once its close stands,
so a close that fails sends its events back to the server. The
deadline's margin must cover the last close. The input file is the pilot's staged copy of the range's
LFN in the job directory (the parent of the working directory), or
--input. The deadline is seconds of wall since start; at deadline minus
margin no further range is taken, the ranges in flight finish and are
reported, and the harness exits: the ranges it never took go back to the
server untouched.

Reports to the pilot are its own forms: "<receipt>,ID:<range>,CPU:<s>,WALL:<s>"
for a finished range (the receipt is the unit record; the science
outputs went to the catalog from the payload), "ERR_ATHENAMP_PROCESS
<range>: <why>" for a failed one.
"""
import argparse
import bisect
from collections import deque
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from call_home import CallHome, default_flag, load_job_env, status_key  # noqa: E402
from es_record import RecordOut, per_close, ship_close, trim_unit, unshipped  # noqa: E402
from es_slot import unit_timing  # noqa: E402
import reco_pool  # noqa: E402


PILOT_REPORTS_PER_S = 100.0    # the pilot takes one channel message per 10 ms pass (esmessage.py)
IDLE_TAKE_ANY_S = 2.0          # resident units: an idle slot's wait before it takes any pooled run
PILOT_SHUTDOWN_GRACE_S = 660   # the pilot's shutdown grace (600 s) and its once-a-minute check
FINAL_REPORT_S = 120           # the last reports and the pilot's receipt, before that grace
# Ranges per request on the batch channel: the most the batch pilot hands in
# one answer (es_batch.MAX_MESSAGE_RANGES). The pilot answers about once a
# second, so 256 a request held Perlmutter job 6074509 to about 250 ranges a
# second against the 440 its 128 slots simulate: 104 slots idle, units of 9
# events.
REQUEST_RANGES = 512
WORKDIR_HOLD = 0.7             # of the pilot's work-directory limit: no new unit; the closes go at once
NOTICE_CLOSE_S = 30            # a preemption's notice: how long a running close has to stand
# EPICPROD_SWITCH_ES_CLOSE_BUDGET (on unless set to 0): a close is given the
# slowest close of the job that stood, a quarter more and a minute, to stand
# before the deadline.
CLOSE_BUDGET_FACTOR = 1.25
CLOSE_BUDGET_PAD_S = 60.0


def close_budget_on():
    """No close starts that cannot stand before the deadline, and the drain's
    margin is at least that long; EPICPROD_SWITCH_ES_CLOSE_BUDGET=0 turns it
    off. Read when used: the sandbox's switches are loaded after import."""
    return os.environ.get('EPICPROD_SWITCH_ES_CLOSE_BUDGET') != '0'


# EPICPROD_SWITCH_ES_FATAL_RANGES (off unless set to 1): the ranges of a unit
# that fails run once more, each alone and in fresh processes (es_slot.run_unit,
# a spec's ``fresh``); a range that fails again in the same stage while the
# job's other units succeed is reported fatal, which the server does not
# dispatch again (distcomp-services panda-server patch
# fine-grained-fatal-ranges). Each range alone, so that one bad range costs
# only its own events, not its unit's. A second run has the time the
# resident path gives one unit: a simulation's start and request (600 s, 1800 s)
# and a reconstruction's (600 s, 600 s; resident_unit.simulate, reco_pool.request).
FRESH_UNIT_S = 600 + 1800 + 600 + 600
# The stages whose repeated failure is the events' own: a stage before them
# (the input, the geometry) failing twice is the node's or the site's.
FATAL_STAGES = ('simulation', 'reconstruction')


def fatal_ranges_on():
    """A failed unit's ranges run once more, each alone in fresh processes,
    and a range that fails the same way again is reported fatal. Read when
    used."""
    return os.environ.get('EPICPROD_SWITCH_ES_FATAL_RANGES') == '1'


def close_budget(closes_done, default):
    """Seconds a close needs to stand: the slowest close of this job that
    stood, a quarter more and a minute; ``default`` before any has stood.
    Closes near a job's end run at the cadence's concurrency and slow each
    other: Perlmutter job 6869758's last two started 502 s and 290 s before
    its deadline and took 851 s and 631 s against a 600 s margin, so the
    pilot stopped the job while they registered, and their events were
    simulated again by later jobs and registered twice (task 42271)."""
    walls = [float(c['wall_s']) for c in closes_done if c.get('ok') and c.get('wall_s')]
    return CLOSE_BUDGET_FACTOR * max(walls) + CLOSE_BUDGET_PAD_S if walls else float(default)
WORKDIR_RESUME = 0.5           # units start again once the closes bring it under this
WORKDIR_CHECK_S = 60           # the guard's measuring interval
# EPICPROD_SWITCH_ES_NERSC_INPUT: a job's EVGEN file as staged ahead at NERSC
# on the community file system (swf_epicprod/nersc_stage.py CFS_DIR).
NERSC_INPUT_DIR = '/global/cfs/cdirs/m3763/epicprod/esinput'
# EPICPROD_SWITCH_ES_LOCAL_WORK: the work tree in node memory, so the guard
# also holds new units while the node has less than this available.
MEMORY_HOLD_GB = 40
MEMORY_RESUME_GB = 60


def meminfo_kb(field):
    """One field of /proc/meminfo in kB, or None."""
    try:
        with open('/proc/meminfo') as f:
            for line in f:
                if line.startswith(field + ':'):
                    return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return None


def log(msg):
    print(f"[es_harness {time.strftime('%H:%M:%S')}] {msg}", flush=True)


def pilot_workdir_limit(pilot_home):
    """The pilot's work-directory limit in bytes (pilot/util/monitoring.py,
    get_max_allowed_work_dir_size): the queue's maxwdir in MB with its
    pilot_maxwdir_grace percent added (20 unless the queue sets it), from
    the queuedata the pilot keeps in its home; None when there is none."""
    try:
        with open(os.path.join(pilot_home, 'queuedata.json')) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if isinstance(data, dict) and 'maxwdir' not in data:
        data = next((v for v in data.values() if isinstance(v, dict) and 'maxwdir' in v), {})
    try:
        maxwdir = int(data.get('maxwdir'))
        grace = float((data.get('params') or {}).get('pilot_maxwdir_grace', 20))
    except (AttributeError, TypeError, ValueError):
        return None
    return int(maxwdir * 1024 * 1024 * (1 + grace / 100)) if maxwdir > 0 else None


def tree_bytes(path):
    """A directory as the pilot measures it (filehandling.get_disk_usage):
    the sizes of its files, symbolic links left out."""
    total = 0
    for root, _, names in os.walk(path):
        for name in names:
            p = os.path.join(root, name)
            try:
                if not os.path.islink(p):
                    total += os.path.getsize(p)
            except OSError:
                continue
    return total


class WorkdirGuard:
    """The job directory measured as the pilot measures it, once a minute in
    its own thread. Past its limit the pilot kills the whole job (job
    6071469: closes fell behind the units, 40 GB, killed 20 minutes in);
    from WORKDIR_HOLD of the limit the harness starts no unit and closes
    what it holds at once, and starts units again under WORKDIR_RESUME."""

    def __init__(self, job_dir, limit, interval=WORKDIR_CHECK_S):
        self.job_dir, self.limit, self.interval = job_dir, limit, interval
        self.size, self.peak, self.held, self.holds = None, 0, False, 0
        # A work tree in node memory (EPICPROD_SWITCH_ES_LOCAL_WORK) counts
        # with the job directory, and the node's available memory holds too.
        self.extra, self.memory_floor, self.mem_available = [], False, None
        self._lock = threading.Lock()
        self._stop = threading.Event()

    @classmethod
    def from_env(cls):
        """The guard on the pilot's job directory, PILOT_HOME/PanDA_Pilot-<PANDAID>
        (pilot/control/job.py); None without a pilot or a limit to read."""
        home, pandaid = os.environ.get('PILOT_HOME', ''), os.environ.get('PANDAID', '')
        job_dir = os.path.join(home, f'PanDA_Pilot-{pandaid}') if home and pandaid else ''
        limit = pilot_workdir_limit(home) if home else None
        if not (job_dir and os.path.isdir(job_dir) and limit):
            return None
        return cls(job_dir, limit)

    def measure(self):
        with self._lock:
            self.size = tree_bytes(self.job_dir) + sum(tree_bytes(d) for d in self.extra)
            self.peak = max(self.peak, self.size)
            kb = meminfo_kb('MemAvailable') if self.memory_floor else None
            self.mem_available = kb
            low = kb is not None and kb < MEMORY_HOLD_GB * 1e6
            if not self.held and (self.size >= WORKDIR_HOLD * self.limit or low):
                self.held, self.holds = True, self.holds + 1
                log(f"work directory {self.size / 1e9:.1f} GB of the pilot's {self.limit / 1e9:.1f} GB "
                    f"limit" + (f", {kb / 1e6:.0f} GB of memory available" if kb is not None else '')
                    + ": no new unit; closing what is held")
            elif (self.held and self.size < WORKDIR_RESUME * self.limit
                    and (kb is None or kb > MEMORY_RESUME_GB * 1e6)):
                self.held = False
                log(f"work directory {self.size / 1e9:.1f} GB: units start again")
            return self.size

    def release(self):
        """Nothing left to close and under the hold: units start again."""
        with self._lock:
            self.held = False
        log(f"work directory {self.size / 1e9:.1f} GB with nothing left to close: units start again")

    def _run(self):
        while not self._stop.is_set():
            try:
                self.measure()
            except Exception as error:      # a measuring fault never ends the job
                log(f"work-directory guard: {error}")
            self._stop.wait(self.interval)

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()
        return self

    def stop(self):
        self._stop.set()

    def snapshot(self):
        return {'bytes': self.size, 'peak_bytes': self.peak, 'limit_bytes': self.limit,
                'held': self.held, 'holds': self.holds, 'mem_available_kb': self.mem_available}


class ChannelFeed:
    """Ranges from the pilot over yampl, one per ask."""

    def __init__(self, name):
        import yampl
        self.sock = yampl.ClientSocket(name, 'local')
        self.exhausted = False
        self.pending = deque()
        self.batch = os.environ.get('EPICPROD_SWITCH_ES_BATCH_CHANNEL') == '1'
        # One request and its reply at a time: the pool's thread asks, and a
        # barrier must read its own reply. Reports need no reply and stay
        # unlocked, so a request waiting on the server never holds them up.
        self.lock = threading.Lock()
        # How long the pilot takes to answer, and how many ranges it hands:
        # whether the feed is held by the pilot's answers or by the harness's
        # own asking (job 6074509: about 250 ranges a second for 440 wanted).
        self.requests, self.ranges, self.wait_s = 0, 0, 0.0
        self.answers = deque(maxlen=500)    # (seconds to answer, ranges) of the latest requests
        self.asked_at = None                # the unanswered request's start: a starved feed (es_closeout)

    def exchange(self, request):
        with self.lock:
            asked = self.asked_at = time.monotonic()
            self.sock.send_raw(request)
            while True:
                size, buf = self.sock.try_recv_raw()
                if size != -1:
                    break
                time.sleep(0.01)            # the pilot's own message cadence (esmessage.py)
            self.asked_at = None
            self.wait_s += time.monotonic() - asked
            self.answers.append(time.monotonic() - asked)
        return buf.decode('utf8') if isinstance(buf, bytes) else str(buf)

    def stats(self):
        """The feed's account for the record: requests, ranges and the
        pilot's answer times over the latest 500 requests."""
        recent = sorted(self.answers)
        pick = (lambda q: round(recent[min(len(recent) - 1, int(q * len(recent)))], 3)) if recent else (lambda q: None)
        asked = self.asked_at
        return {'requests': self.requests, 'ranges': self.ranges, 'wait_s': round(self.wait_s, 1),
                'waiting_s': round(time.monotonic() - asked, 1) if asked is not None else 0.0,
                'answer_s_median': pick(0.5), 'answer_s_p90': pick(0.9),
                'answer_s_max': round(recent[-1], 3) if recent else None}

    def barrier(self):
        """Returns once the pilot has handled every report sent before it.
        The pilot takes the payload's messages one at a time and in order,
        and drops those still queued when the payload exits (pilot3
        esprocess.py, run and handle_messages), so its answer to one more
        request follows every earlier report (EPICPROD_SWITCH_ES_REPORT_BARRIER).
        A range it hands out here is left untaken; the server releases it
        with the job's other unprocessed ranges. Returns the ranges handed."""
        message = self.exchange(b'Ready for events: 1' if self.batch else b'Ready for events')
        if "No more events" in message:
            self.exhausted = True
            return []
        ranges = json.loads(message)
        return ranges if isinstance(ranges, list) else [ranges]

    def ask(self):
        if self.pending:
            return self.pending.popleft()
        if self.exhausted:
            return None
        message = self.exchange(f'Ready for events: {REQUEST_RANGES}'.encode() if self.batch else b'Ready for events')
        if "No more events" in message:
            self.exhausted = True
            return None
        ranges = json.loads(message)
        if isinstance(ranges, dict):
            ranges = [ranges]
        self.requests += 1
        self.ranges += len(ranges)
        self.pending.extend(ranges)
        return self.pending.popleft() if self.pending else None

    def report(self, text):
        self.sock.send_raw(text.encode('utf8'))


class FileFeed:
    """Ranges from a JSON list, for the loopback; reports are logged."""

    def __init__(self, path):
        with open(path) as f:
            self.ranges = list(json.load(f))
        self.exhausted = False
        self.reports = []

    def ask(self):
        if not self.ranges:
            self.exhausted = True
            return None
        return self.ranges.pop(0)

    def report(self, text):
        self.reports.append(text)
        log(f"report: {text[:160]}")


def container_command(args, inner, extra_binds=()):
    """The task's image run over the sandbox and the work tree, as the
    slots and the close run it."""
    runtime = shutil.which('apptainer') or shutil.which('singularity') or \
        '/cvmfs/atlas.cern.ch/repo/containers/sw/apptainer/x86_64-el8/current/bin/apptainer'
    cmd = [runtime, 'exec', '--cleanenv', '-B', args.sandbox, '-B', args.work]
    if getattr(args, 'shared_work', args.work) != args.work:
        cmd += ['-B', args.shared_work]
    for b in extra_binds:
        cmd += ['-B', b]
    if os.path.isdir('/cvmfs'):
        cmd += ['-B', '/cvmfs']
    cmd += ['--pwd', args.sandbox, args.image, '/bin/bash', '-c', inner]
    return cmd


def slot_log_tail(slot, lines=5):
    """The last lines of a slot's log, on one line, for the harness log."""
    try:
        with open(slot.log_path, errors='replace') as f:
            tail = f.read().splitlines()[-lines:]
    except OSError as e:
        return f"(slot.log unreadable: {e})"
    return ' | '.join(t.strip() for t in tail if t.strip()) or '(slot.log empty)'


def kill_group(proc):
    """SIGKILL a process started in its own session, with everything under it."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def _parent(pid):
    try:
        with open(f'/proc/{pid}/stat') as f:
            return int(f.read().rsplit(')', 1)[1].split()[1])
    except (OSError, ValueError, IndexError):
        return 0


def _cmdline(pid):
    try:
        with open(f'/proc/{pid}/cmdline', 'rb') as f:
            return f.read().replace(b'\0', b' ').decode(errors='replace')
    except OSError:
        return ''


def pilot_tree():
    """(the pilot above this harness or None, every process under it)."""
    pid, pilot = os.getpid(), None
    while pid > 1 and pilot is None:
        pid = _parent(pid)
        if 'pilot.py' in _cmdline(pid):
            pilot = pid
    if pilot is None:
        return None, []
    children = {}
    for name in os.listdir('/proc'):
        if name.isdigit():
            children.setdefault(_parent(int(name)), []).append(int(name))
    tree, stack = [], [pilot]
    while stack:
        for child in children.get(stack.pop(), ()):
            tree.append(child)
            stack.append(child)
    return pilot, tree


def notify_node(notice_s):
    """TEST AND DEMO ONLY (preemption with notice): SIGTERM to the pilot above
    this harness and every process under it, this one included, as NERSC's
    preempt QOS sends it to a job's processes, and SIGKILL to them all
    ``notice_s`` later from a process of its own, as when the node is then
    taken. Without a pilot above, the harness's own tree."""
    pilot, tree = pilot_tree()
    victims = [pilot] + tree if pilot else [os.getpid()]
    killer = (f'import os, signal, time\ntime.sleep({float(notice_s)})\n'
              f'for p in {victims!r}:\n    try:\n        os.kill(p, signal.SIGKILL)\n'
              f'    except OSError:\n        pass\n')
    subprocess.Popen([sys.executable, '-c', killer], start_new_session=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    log(f'node notice: SIGTERM to {len(victims)} processes, SIGKILL in {notice_s:.0f} s')
    for victim in victims:
        try:
            os.kill(victim, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass


def lose_node():
    """TEST AND DEMO ONLY (preemption with the pilot): the pilot above this
    harness, then every process under it, this one last, SIGKILLed, as when a
    preempted node is taken away: nothing more is reported and the pilot's
    final update never goes. On Perlmutter no one outside the job can take
    its node, so a job takes its own (es_closeout.py closes it out)."""
    pilot, tree = pilot_tree()
    if pilot is None:
        log('node loss: no pilot among the harness ancestors; the harness alone ends')
    else:
        log(f'node loss: SIGKILL to pilot {pilot} and {len(tree)} processes under it')
        for victim in [pilot] + [p for p in tree if p != os.getpid()]:
            try:
                os.kill(victim, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
    os.kill(os.getpid(), signal.SIGKILL)


class Close:
    """One close: the pending units' RECO merged and registered by
    es_close.sh in the image, in the background; the units' ranges are
    reported when it ends."""

    def __init__(self, index, args, units):
        self.index = index
        self.units = units                      # [(slot, uid, record, range_ids)]
        self.dir = os.path.join(args.work, 'closes', f'{index:04d}')
        os.makedirs(self.dir, exist_ok=True)
        self.log_path = os.path.join(args.shared_work, 'closes', f'{index:04d}', 'container.log')
        os.makedirs(os.path.dirname(self.log_path), exist_ok=True)
        first = units[0][2]['handoff']
        self.name = f"{first['name']}.{os.environ.get('PANDAID') or 'loopback'}.{index:04d}.eicrecon.edm4eic.root"
        handoffs = [u[2]['handoff']['handoff_file'] for u in units]
        manifest = os.path.join(self.dir, 'handoffs.txt')
        with open(manifest, 'w') as f:
            f.write(''.join(path + '\n' for path in handoffs))
        merge_env = ('EPICPROD_SWITCH_ES_FAST_MERGE=1 '
                     if os.environ.get('EPICPROD_SWITCH_ES_FAST_MERGE') == '1' else '')
        inner = (f"cd {shlex.quote(args.sandbox)} && {merge_env}bash {shlex.quote(args.payload)}/es/es_close.sh "
                 f"{shlex.quote(self.dir)} {shlex.quote(self.name)} --handoffs {shlex.quote(manifest)}")
        self.started = time.time()
        self.proc = subprocess.Popen(container_command(args, inner),
                                     stdout=open(self.log_path, 'w'),
                                     stderr=subprocess.STDOUT, start_new_session=args.own_sessions)
        log(f"close {index}: {len(units)} unit(s), {sum(int(u[2]['handoff'].get('events') or 0) for u in units)} events -> {self.name} (pid {self.proc.pid})")

    def snapshot(self):
        rec = {'index': self.index, 'started_at': self.started,
               'units': [u[1] for u in self.units]}
        try:
            with open(os.path.join(self.dir, 'progress.json')) as f:
                rec['progress'] = json.load(f)
        except FileNotFoundError:
            rec['progress'] = {'stage': 'container_start'}
        try:
            rec['merged_bytes'] = os.path.getsize(os.path.join(self.dir, self.name))
        except FileNotFoundError:
            rec['merged_bytes'] = 0
        return rec

    def result(self):
        """The close's record when it has ended, else None."""
        if self.proc.poll() is None:
            return None
        rec = {'index': self.index, 'name': self.name, 'units': [u[1] for u in self.units],
               'rc': self.proc.returncode, 'wall_s': round(time.time() - self.started, 1),
               'started_at': self.started, 'ended_at': time.time()}
        try:
            with open(os.path.join(self.dir, 'close.json')) as f:
                rec.update(json.load(f))
        except (OSError, ValueError):
            rec.setdefault('outcome', 'failed')
            rec.setdefault('message', f'close exited {self.proc.returncode} without a record')
        rec['ok'] = self.proc.returncode == 0 and rec.get('outcome') in ('registered', 'pending')
        return rec


class Slot:
    def __init__(self, index, args, input_path):
        self.index = index
        self.work = os.path.join(args.work, f'slot{index:03d}')
        self.inbox = os.path.join(self.work, 'inbox')
        self.outbox = os.path.join(self.work, 'outbox')
        os.makedirs(self.inbox, exist_ok=True)
        os.makedirs(self.outbox, exist_ok=True)
        self.unit = None            # the unit id in flight
        self.range_ids = []
        self.taken_at = None
        self.idle_since = time.time()
        # Resident units: the slot's next unit waits in its inbox while the
        # current one runs, so the slot starts it at once on finishing, with
        # no harness pass or range fetch between the two.
        self.prestage = getattr(args, 'prestage', False)
        # Asynchronous reconstruction: a unit's slot is free once the unit has
        # simulated (its outbox's ``simulated`` marker), before its handoff.
        self.asynchronous = getattr(args, 'reco_async', False)
        self.queued = None          # (unit id, range ids, events, range) of the next unit
        self.given = 0
        self.specs = {}             # unit id: the spec given, until its result is read
        runtime = shutil.which('apptainer') or shutil.which('singularity') or \
            '/cvmfs/atlas.cern.ch/repo/containers/sw/apptainer/x86_64-el8/current/bin/apptainer'
        inner = (f"cd {args.sandbox} && python3 {args.payload}/es/es_slot.py "
                 f"--work {self.work} --payload {args.payload} --sandbox {args.sandbox} "
                 + (f" --input {input_path}" if input_path else "")
                 + (" --handoff" if args.close_s > 0 else "")
                 + "".join(f" --env {kv}" for kv in (args.env or [])))
        binds = [os.path.dirname(input_path)] if input_path else []
        if getattr(args, 'local_scratch', None):
            binds.append(args.local_scratch)
        cmd = container_command(args, inner, extra_binds=binds)
        # The slot's log stays on the shared tree, where it is read while the
        # job runs, whatever the work tree (EPICPROD_SWITCH_ES_LOCAL_WORK).
        self.log_path = os.path.join(args.shared_work, f'slot{index:03d}', 'slot.log')
        os.makedirs(os.path.dirname(self.log_path), exist_ok=True)
        self.log = open(self.log_path, 'w')
        self.proc = subprocess.Popen(cmd, stdout=self.log, stderr=subprocess.STDOUT,
                                     start_new_session=args.own_sessions)
        log(f"slot {index} started (pid {self.proc.pid})")

    def free(self):
        if self.proc.poll() is not None:
            return False
        return self.unit is None or (self.prestage and self.queued is None)

    def give(self, spec):
        uid = spec['unit_id']
        self.specs[uid] = spec
        if spec.get('fresh'):
            # A second run's outbox starts empty: its id is its range's id
            # (es_closeout.closed_range_ids reads it so), which its unit's
            # first run, failed in this slot, may have left its markers under.
            shutil.rmtree(os.path.join(self.outbox, uid), ignore_errors=True)
        tmp = os.path.join(self.inbox, f'.{uid}.tmp')
        with open(tmp, 'w') as f:
            json.dump(spec, f)
        # The slot takes its inbox in name order: the order given.
        self.given += 1
        os.rename(tmp, os.path.join(self.inbox, f'{self.given:06d}.{uid}.unit.json'))
        entry = (uid, [r['eventRangeID'] for r in spec['ranges']], sum(span(r) for r in spec['ranges']),
                 spec['range'])
        if self.unit is None:
            self.start(entry, time.time())
        else:
            self.queued = entry

    def simulated_at(self):
        """When the unit in flight finished simulating, its reconstruction
        going on in the background (es_slot.run_resident_unit), or None."""
        if self.unit is None or not self.asynchronous:
            return None
        try:
            with open(os.path.join(self.outbox, self.unit, 'simulated')) as f:
                return float(f.read())
        except (OSError, ValueError):
            return None

    def start(self, entry, at):
        self.unit, self.range_ids, self.unit_events, self.unit_range = entry
        self.taken_at = at

    def result(self):
        """(unit id, record, ok, range ids, taken at) when the unit in flight
        has finished. The range ids and start are the finished unit's own:
        a prestaged unit takes the slot's place as this one ends, so the
        slot's attributes already name the next unit when this returns."""
        if self.unit is None:
            return None
        out = os.path.join(self.outbox, self.unit)
        done, err = os.path.join(out, 'done'), os.path.join(out, 'error.json')
        ids, taken = list(self.range_ids), self.taken_at
        if not (os.path.exists(done) or os.path.exists(err)):
            if self.proc.poll() is not None:
                # Once only: the unit is cleared so it is not reported again
                # on every pass, and the slot then reads as exited. A unit
                # waiting behind it is reported on the next pass the same way.
                uid, self.unit = self.unit, None
                if self.queued:
                    self.start(self.queued, time.time())
                    self.queued = None
                return uid, {'message': f'slot exited {self.proc.returncode} with the unit in flight'}, False, ids, taken
            return None
        record = {}
        try:
            with open(os.path.join(out, 'unit.json')) as f:
                record = json.load(f)
        except (OSError, ValueError):
            pass
        uid = self.unit
        self.unit = None
        self.idle_since = float(record.get('ended_at') or time.time())
        if self.queued:
            # The slot went on to it as this one ended.
            self.start(self.queued, self.idle_since)
            self.queued = None
        return uid, record, os.path.exists(done), ids, taken

    def stop(self):
        with open(os.path.join(self.inbox, 'STOP'), 'w'):
            pass

    def kill(self):
        """TEST AND DEMO ONLY (preemption): the slot's container and all it
        runs, gone at once, as on a node that is taken away."""
        kill_group(self.proc)

    def wait(self, timeout):
        try:
            self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.proc.terminate()
        self.log.close()


def span(rng):
    """The events of one range: one in a fine-grained task with JEDI's
    single-event ranges, the task's range size when a range carries several.
    Units, caps, look-ahead and record counts are in events, never in ranges."""
    return int(rng['lastEvent']) - int(rng['startEvent']) + 1


def within(members, max_events):
    """The leading members of a run within max_events (0: no cap), at least
    one: a range is never split."""
    if max_events <= 0:
        return members
    out, n = [], 0
    for rng in members:
        if out and n + span(rng) > max_events:
            break
        out.append(rng)
        n += span(rng)
    return out


class Pool:
    """The job's ranges as the pilot hands them, gathered in the
    background and kept in event order: the server hands them in no
    particular order within a fetch (job 3556341 got 6 8 10 3 15 4 ...),
    and the pilot fetches a few at a time on its own cadence (two a
    fetch every half minute for a one-core job, job 3556537), so a unit
    is cut as soon as its block is whole rather than after every range
    has arrived."""

    def __init__(self, feed, lookahead=0, demand_batch=1):
        """lookahead: the most events held before the harness asks for them
        (0 = no limit). The pilot kills the payload 30 minutes after it
        answers "No more events" (pilot esprocess.py waiting_time), so a pool
        that drains the pilot at the start is killed before its last close
        reports (job 3618786: 6,000 ranges pooled, SIGTERM 30 min later,
        nothing credited). With a lookahead the last ranges are asked for
        only as slots free up, and "No more events" comes near the end.
        demand_batch: the ranges one request asks for."""
        self.feed = feed
        self.lookahead = lookahead
        self.demand_batch = demand_batch
        self.demand_to = 0
        self.ranges = []
        self.events = 0                     # events of the pooled ranges
        self.range_events = 1               # the task's range size, as the ranges show it
        self.holds_first = False            # a range of the task's first event came to this job
        self.cut_count = {}                 # (LFN, block) -> events of that block already cut
        self.lock = threading.Lock()
        self.wanted = threading.Event()     # a free slot found no whole block
        self.thread = threading.Thread(target=self._gather, name='pool', daemon=True)
        self.thread.start()

    def want(self):
        """Ask past the lookahead: a slot is free and no block is whole."""
        with self.lock:
            target = self.events + self.demand_batch * self.range_events
            self.demand_to = max(self.demand_to, min(target, 2 * self.lookahead) if self.lookahead else target)
        self.wanted.set()

    def _gather(self):
        while not self.feed.exhausted:
            if self.lookahead and self.events >= max(self.lookahead, self.demand_to):
                self.wanted.clear()
                self.wanted.wait(0.5)
                continue
            rng = self.feed.ask()
            if rng is None:
                break
            with self.lock:
                self.holds_first = self.holds_first or int(rng['startEvent']) == 1
                bisect.insort(self.ranges, rng,
                              key=lambda r: (r.get('LFN', ''), int(r['startEvent'])))
                self.events += span(rng)
                self.range_events = max(self.range_events, span(rng))
                if self.demand_to and self.events >= self.demand_to:
                    self.demand_to = 0
                    self.wanted.clear()

    @property
    def exhausted(self):
        return self.feed.exhausted and not self.thread.is_alive()

    def __len__(self):
        with self.lock:
            return len(self.ranges)

    def first(self):
        """The first pooled range, or None; the pool is left as it is."""
        with self.lock:
            return dict(self.ranges[0]) if self.ranges else None

    def clear(self):
        with self.lock:
            self.ranges = []
            self.events = 0

    def _cut(self, i, members, key):
        """Take members, starting at pool index i, as one unit."""
        n = sum(span(r) for r in members)
        del self.ranges[i:i + len(members)]
        self.events -= n
        self.cut_count[key] = self.cut_count.get(key, 0) + n
        return members

    def take_unit(self, per_unit, min_events=0, max_events=0, longest=False):
        """The ranges of the next unit: one range, or consecutive ranges of
        up to per_unit events within one block of per_unit events (block b
        is events b*K+1 to (b+1)*K), so that a unit is a chunk of the row
        and its block index names its outputs. A block is cut when it is
        whole, or when no more ranges are coming; empty otherwise.
        max_events caps the unit (what fits before the deadline), and a
        run that reaches the cap is cut at once. longest: of the runs that
        can be cut, the longest rather than the first. Every count is in
        events: a range may carry several."""
        if longest:
            with self.lock:
                best, i = None, 0
                while i < len(self.ranges):
                    first = self.ranges[i]
                    block = (int(first['startEvent']) - 1) // per_unit if per_unit > 0 else i
                    run, events = 1, span(first)
                    for rng in self.ranges[i + 1:]:
                        if (per_unit < 1 or rng.get('LFN') != first.get('LFN')
                                or int(rng['startEvent']) != int(self.ranges[i + run - 1]['lastEvent']) + 1
                                or (int(rng['startEvent']) - 1) // per_unit != block or events >= per_unit):
                            break
                        run += 1
                        events += span(rng)
                    if best is None or events > best[2]:
                        best = (i, run, events, (first.get('LFN'), block))
                    i += run
                if best is None:
                    return []
                i, run, _, key = best
                return self._cut(i, within(self.ranges[i:i + run], max_events), key)
        with self.lock:
            if not self.ranges:
                return []
            if per_unit < 1:
                rng = self.ranges.pop(0)
                self.events -= span(rng)
                return [rng]
            if self.lookahead and self.events >= 2 * self.lookahead:
                min_events = 1  # Drain already-owned sparse residuals at the hard buffer bound.
            # The pool is read as runs: consecutive ranges of one block, in
            # event order. The first run that can be cut is cut; a run that
            # cannot yet is passed over, never left to hold up the runs behind
            # it (jobs 3618888 and 3618931: one short run at the head, its
            # block's other events already taken, idled every slot for the
            # rest of the job or until the file ran out).
            i = 0
            while i < len(self.ranges):
                first = self.ranges[i]
                block = (int(first['startEvent']) - 1) // per_unit
                members, run = [first], span(first)
                for rng in self.ranges[i + 1:]:
                    start = int(rng['startEvent'])
                    if (rng.get('LFN') != first.get('LFN') or start != int(members[-1]['lastEvent']) + 1
                            or (start - 1) // per_unit != block or run >= per_unit):
                        break
                    members.append(rng)
                    run += span(rng)
                pooled = len(members)
                key = (first.get('LFN'), block)
                # A run is cut when its block is whole; when it is all that is
                # left of its block (every other event of it already cut, so
                # nothing more of it can come, however short or late it is:
                # job 3618931's event 5984 arrived after 5751-5983 and
                # 5985-6000 were cut); when no more ranges are coming; when it
                # reaches the cap (what fits before the deadline); or, streaming,
                # when a free slot can start on at least min_events of it. A
                # block whose first events are still coming is not whole for
                # reaching its last (job 3556539 cut events 2-5 and then 1 alone).
                rest = run + self.cut_count.get(key, 0) >= per_unit
                capped = 0 < max_events <= run
                if capped:
                    members = within(members, max_events)
                if (run >= per_unit or rest or capped or self.exhausted
                        or (min_events > 0 and run >= min_events)):
                    return self._cut(i, members, key)
                i += pooled
            return []


def dispatch_initial(slots, pool, buffered, per_unit, min_events, file_path, ext, stamp):
    """Release the first cohort together after its ranges have arrived.

    Containers can initialize while ranges arrive. Feeding a core at each
    small arrival serializes the start across a large node.
    """
    available = [s for s in slots if s.free()]
    while len(buffered) < len(available):
        members = pool.take_unit(per_unit, min_events=min_events, max_events=min_events)
        if not members:
            pool.want()
            if not pool.exhausted:
                return False
            break
        buffered.append(members)
    for slot, members in zip(available, buffered):
        slot.give(unit_spec(members, per_unit, file_path, ext, stamp))
    buffered.clear()
    return True



def dispatch_available(slots, pool, per_unit, min_events, input_path, file_path, ext,
                       stamp, max_events=0, fair=False):
    """Feed the longest-idle free slots first when the batch channel is enabled."""
    available = [s for s in slots if s.free()] if max_events >= 0 else []
    # A slot is idle with no unit, or, under asynchronous reconstruction, when
    # its unit has simulated and it holds no next one: its core is free from
    # that moment, while the unit reconstructs.
    since = {id(s): idle_since(s) for s in available}
    if max_events:
        # A unit cut to what fits before the margin starts now, not behind
        # another, so near the deadline only idle slots are fed.
        available = [s for s in available if since[id(s)] is not None]
    if fair:
        available.sort(key=lambda s: since[id(s)] or s.idle_since)
    # Idle slots first; a slot's next unit is given after every idle slot has one.
    available.sort(key=lambda s: since[id(s)] is None)
    fed = False
    now = time.time()
    for slot in available:
        # An idle slot starts on what it can have now; a slot's next unit has
        # the current unit's run to wait for its whole block. The server hands
        # a file's ranges in no event order (task_event_module.py orders by
        # task, job and file only), so with prestaging an idle slot that has
        # waited IDLE_TAKE_ANY_S takes the longest run pooled, however short:
        # a short unit costs its turnaround, an idle core everything. A task
        # whose ES_MIN_UNIT_EVENTS is its whole unit asks for whole units
        # only: the default close merge costs seconds per file, so small
        # units would let the closes fall behind.
        least = min_events
        if since[id(slot)] is None:
            least = 0
        elif (getattr(slot, 'prestage', False) and 0 < min_events < per_unit
              and now - since[id(slot)] > IDLE_TAKE_ANY_S):
            least = 1
        members = pool.take_unit(per_unit, min_events=least, max_events=max_events,
                                 longest=least == 1 and min_events > 1)
        if not members:
            pool.want()
            break
        slot.give(unit_spec(members, per_unit, file_path, ext, stamp))
        fed = True
    return fed


def idle_since(slot):
    """When the slot's core became free, or None while it simulates."""
    if slot.unit is None:
        return slot.idle_since
    if getattr(slot, 'queued', None) is None and hasattr(slot, 'simulated_at'):
        return slot.simulated_at()
    return None


def take_unit(pool, per_unit):
    """The next unit off a plain list (the tests' form of the pool)."""
    if not pool:
        return []
    members = [pool.pop(0)]
    if per_unit < 1:
        return members
    first = members[0]
    block = (int(first['startEvent']) - 1) // per_unit
    while pool and sum(span(r) for r in members) < per_unit:
        rng, prev = pool[0], members[-1]
        start = int(rng['startEvent'])
        if (rng.get('LFN') != first.get('LFN') or start != int(prev['lastEvent']) + 1
                or (start - 1) // per_unit != block):
            break
        members.append(pool.pop(0))
    return members


def seconds_per_event(samples):
    """A unit's seconds per event on this node over the finished units'
    (events, wall s), or None before any has finished. Rough on purpose:
    the drain it sizes needs minutes, not seconds."""
    events = sum(n for n, w in samples if n > 0 and w > 0)
    return sum(w for n, w in samples if n > 0 and w > 0) / events if events else None


def unit_spec(members, per_unit, file_path, ext, stamp):
    """The unit the slot runs: its span as 'range' (the first range's id
    as the unit id), its member ranges, and the block that names it."""
    first, last = members[0], members[-1]
    start, end = int(first['startEvent']), int(last['lastEvent'])
    span = dict(first, startEvent=start, lastEvent=end)
    spec = {'contract_version': 1, 'unit_id': first['eventRangeID'], 'range': span,
            'ranges': members, 'file_path': file_path, 'ext': ext, 'stamp': stamp}
    if per_unit > 0:
        spec['block'], spec['unit_events'] = (start - 1) // per_unit, per_unit
    return spec


ESINPUT_PREFIX = 'group.EIC.esinput.'
EVGEN_PREFIX = '/EVGEN/'


def job_file_path(file_path, ext, lfn):
    """The EVGEN-relative path of the job's own input file: the manifest
    row's directory with the source name of the staged copy
    (``group.EIC.esinput.<source name>.<ext>``, swf_epicprod/evgen_es.py);
    the row's own path for any other input (a gun plan, a canary's file)."""
    name = os.path.basename(lfn or '')
    suffix = '.' + ext
    # The catalog's own name of the file (epic:/EVGEN/<path>.<ext>): the path
    # is the file's EVGEN-relative path, whatever row the manifest begins with.
    if (lfn or '').startswith(EVGEN_PREFIX) and lfn.endswith(suffix):
        return lfn[len(EVGEN_PREFIX):-len(suffix)]
    if not name.endswith(suffix):
        return file_path
    # The staged BNL copy's name, or the catalog name's last component (the
    # form JEDI knows a path-named catalog's files by): the source file's
    # name, in the manifest row's sample directory.
    source = name[len(ESINPUT_PREFIX):-len(suffix)] if name.startswith(ESINPUT_PREFIX) else name[:-len(suffix)]
    if not source or '/' in source:
        return file_path
    return os.path.join(os.path.dirname(file_path), source)


def find_input(job_dir, lfn):
    """The job's input file: the pilot's staged copy, else a copy staged ahead
    at the site, in one of ES_INPUT_DIRS (colon-separated; on Perlmutter the
    community file system, NERSC_PERLMUTTER.md, EVGEN input in production)."""
    dirs = [d for d in os.environ.get('ES_INPUT_DIRS', '').split(':') if d]
    if os.environ.get('EPICPROD_SWITCH_ES_NERSC_INPUT') == '1':
        # Staged ahead at NERSC (swf_epicprod/nersc_stage.py CFS_DIR).
        dirs.append(NERSC_INPUT_DIR)
    # A catalog name may be a path (/EVGEN/...): the copy is named by its
    # last component, in the job's directory and in a site's staging alike.
    for base in (job_dir, os.getcwd(), *dirs):
        for name in dict.fromkeys((lfn, os.path.basename(lfn or ''))):
            p = os.path.join(base, name.lstrip('/'))
            if name and os.path.isfile(p):
                return p
    return None


def main():
    ap = argparse.ArgumentParser()
    # ES_SLOTS may be 'auto' (the dispatcher resolves it and passes --slots),
    # so only a number in it serves as the default.
    env_slots = os.environ.get('ES_SLOTS', '').strip()
    ap.add_argument('--slots', type=int, default=int(env_slots) if env_slots.isdigit() else 1)
    ap.add_argument('--work', required=True)
    ap.add_argument('--sandbox', default=os.getcwd())
    ap.add_argument('--payload', default=None)
    ap.add_argument('--image', default=os.environ.get('ES_PAYLOAD_IMAGE', ''))
    ap.add_argument('--csv-base', required=True)
    ap.add_argument('--stamp', required=True)
    ap.add_argument('--channel', default=os.environ.get('PILOT_EVENTRANGECHANNEL', ''))
    ap.add_argument('--ranges-file')
    ap.add_argument('--input')
    ap.add_argument('--deadline-s', type=float, default=float(os.environ.get('ES_DEADLINE_S', '0')))
    ap.add_argument('--margin-s', type=float, default=float(os.environ.get('ES_MARGIN_S', '1800')))
    ap.add_argument('--env', action='append')
    ap.add_argument('--summary', default='es_summary.json')
    ap.add_argument('--events-per-unit', type=int, default=int(os.environ.get('ES_EVENTS_PER_UNIT', '0')),
                    help='consecutive events per unit for a fine-grained task, whole ranges of one or more events; 0 = one range per unit')
    ap.add_argument('--close-s', type=float, default=float(os.environ.get('ES_CLOSE_S', '0')),
                    help='seconds between closes: the units since the last close merged into one file and registered; 0 = each unit registers its own')
    ap.add_argument('--close-max-files', type=int, default=int(os.environ.get('ES_CLOSE_MAX_FILES', '0')),
                    help='maximum unit files per close; 0 retains an unbounded batch')
    ap.add_argument('--close-concurrency', type=int, default=int(os.environ.get('ES_CLOSE_CONCURRENCY', '1')),
                    help='closes running at once; a close on the cadence starts while earlier ones register')
    ap.add_argument('--min-unit-events', type=int, default=int(os.environ.get('ES_MIN_UNIT_EVENTS', '16')),
                    help='a free slot starts on this many contiguous events rather than wait for its whole block')
    ap.add_argument('--preempt-at-s', type=float, default=float(os.environ.get('ES_PREEMPT_AT_S', '0')),
                    help='TEST AND DEMO ONLY: a sudden end at this many seconds, as on a preempted '
                         'node: every slot and a running close killed at once, nothing more closed '
                         'or reported; the units cut off and the units whose output never left the '
                         'node are recorded as what was lost')
    ap.add_argument('--preempt-pilot', action='store_true',
                    default=os.environ.get('ES_PREEMPT_PILOT') == '1',
                    help='TEST AND DEMO ONLY: the pilot and all under it go with the node at the cut')
    ap.add_argument('--preempt-first-job', action='store_true',
                    default=os.environ.get('ES_PREEMPT_FIRST_JOB') == '1',
                    help="TEST AND DEMO ONLY: only the job given the task's first event is cut, "
                         'so the jobs after it run whole')
    ap.add_argument('--preempt-notice-s', type=float, default=float(os.environ.get('ES_PREEMPT_NOTICE_S', '0')),
                    help='TEST AND DEMO ONLY: the cut is a preemption with this much notice: SIGTERM '
                         'to the pilot and every process under it, SIGKILL this many seconds later')
    args = ap.parse_args()
    # The report key and a canary's switches ride in the sandbox's
    # environment file, which run.sh sources and this process does not.
    load_job_env(args.sandbox)
    # A preemption's notice (EPICPROD_SWITCH_ES_NOTICE=1): NERSC's preempt QOS
    # sends SIGTERM to the job's processes 60 to 120 s before SIGKILL. The
    # handler only marks it; the loop below acts on it. Slots and closes run in
    # sessions of their own, so the harness can end them whole.
    notice = {}
    args.own_sessions = args.preempt_at_s > 0
    if os.environ.get('EPICPROD_SWITCH_ES_NOTICE') == '1':
        signal.signal(signal.SIGTERM, lambda signum, frame: notice.setdefault('at', time.time()))
        args.own_sessions = True
    if args.close_max_files < 0:
        ap.error('--close-max-files must be nonnegative')
    if args.close_concurrency < 1:
        ap.error('--close-concurrency must be positive')
    args.sandbox = os.path.abspath(args.sandbox)
    args.work = os.path.abspath(args.work)
    # EPICPROD_SWITCH_ES_LOCAL_WORK=1: everything the job makes and discards
    # itself (the slots' inboxes, unit records and markers, the units'
    # scratch and handed-off RECO, the closes' merges, the reconstruction
    # pool's locks and state) in the node's memory, off the shared file
    # system; only the logs stay there, at their usual paths. On Perlmutter's
    # /pscratch such per-unit file operations were served one unit at a time
    # across the node (canaries 41481, 2026-10-28).
    args.shared_work = args.work
    if os.environ.get('EPICPROD_SWITCH_ES_LOCAL_WORK') == '1':
        args.work = os.path.join('/tmp', f'epicprod-es-{os.getpid()}', 'es_work')
    args.payload = os.path.abspath(args.payload or os.path.join(args.sandbox, 'payload'))
    if not args.image:
        log("ERROR: no image (--image or ES_PAYLOAD_IMAGE)")
        return 2
    import csv
    with open(os.path.join(args.sandbox, f'{args.csv_base}.csv')) as f:
        row = next(csv.reader(f))
    file_path, ext = row[0], row[1]
    feed = FileFeed(args.ranges_file) if args.ranges_file else ChannelFeed(args.channel)
    started = time.time()
    # HEPiX carries the allocation's actual end through the native pilot.
    # The pilot stops the job once less than its shutdown grace remains
    # (pilot/control/monitor.py: ten minutes, checked once a minute), so a
    # task-relative limit ends, with its last close and reports, before that:
    # Perlmutter task 41262 planned to 4 minutes before the shutdown and was
    # stopped 6 minutes into its drain.
    features = os.environ.get('MACHINEFEATURES', '')
    if features and '://' not in features:
        try:
            with open(os.path.join(features, 'shutdowntime')) as stream:
                remaining = (float(stream.read()) - PILOT_SHUTDOWN_GRACE_S
                             - FINAL_REPORT_S - started)
            if remaining <= 0:
                log('ERROR: the allocation deadline has already passed')
                return 2
            args.deadline_s = min(args.deadline_s, remaining) if args.deadline_s else remaining
            log(f'allocation deadline: {remaining:.0f}s remaining before the pilot\'s shutdown '
                f'grace; harness limit {args.deadline_s:.0f}s')
        except (OSError, ValueError) as error:
            log(f'allocation deadline unavailable: {error}')
    os.makedirs(args.work, exist_ok=True)
    os.makedirs(args.shared_work, exist_ok=True)
    if args.work != args.shared_work:
        st = os.statvfs(args.work)
        log(f"work tree in node memory: {args.work}, {st.f_bavail * st.f_frsize / 1e9:.1f} GB free; "
            f"logs in {args.shared_work}")
        # The reconstruction pool's members log beside the slots' logs.
        args.env = (args.env or []) + [f'EPICPROD_ES_POOL_LOG_DIR={reco_pool.job_pool(args.shared_work)}']
    slots, summary = [], {'stamp': args.stamp, 'slots': args.slots, 'image': args.image,
                          'done': [], 'failed': [], 'closes': [], 'untaken_at_deadline': False,
                          'second_runs': {'given': 0, 'passed': 0, 'failed_again': 0,
                                          'fatal': 0, 'not_run': 0},
                          'interrupted': [], 'unshipped': [],
                          'started_at': started}
    guard = WorkdirGuard.from_env()
    if guard and args.work != args.shared_work:
        guard.extra, guard.memory_floor = [args.work], True
    if guard:
        log(f"work-directory guard: {guard.job_dir}, units held from "
            f"{WORKDIR_HOLD * guard.limit / 1e9:.1f} GB of the pilot's {guard.limit / 1e9:.1f} GB limit")
        guard.start()
    else:
        log("work-directory guard: no pilot job directory or limit to read; off")
    input_path = args.input
    # Just in time: a unit ready for a quarter of the slots, the rest pulled
    # as slots free (a pilot fetch is 2 x cores ranges, one round trip). The
    # job streams: ranges pulled, processed and reported continuously, so
    # when the server runs dry only the units in flight and the last close
    # remain, well inside the pilot's 30 minutes after "No more events".
    batch_channel = os.environ.get('EPICPROD_SWITCH_ES_BATCH_CHANNEL') == '1'
    failed_unit = batch_channel and os.environ.get('EPICPROD_SWITCH_ES_FAILED_UNIT') == '1'
    log(f"failed units: {'one message a unit' if failed_unit else 'one message a range'}")
    resident_units = os.environ.get('EPICPROD_SWITCH_ES_RESIDENT_UNIT') == '1'
    if resident_units:
        # The slots' containers start clean: the switch goes as a setting.
        args.env = (args.env or []) + ['EPICPROD_SWITCH_ES_RESIDENT_UNIT=1']
        args.prestage = True
        if os.environ.get('EPICPROD_SWITCH_ES_RESIDENT_RESTART') == '1':
            # A slot's dead resident simulation is restarted, a few times at
            # most, and then the slot takes no more units (resident_sim.py).
            args.env.append('EPICPROD_SWITCH_ES_RESIDENT_RESTART=1')
        if os.environ.get('EPICPROD_SWITCH_ES_RECO_ASYNC') == '1':
            # A unit's reconstruction finishes in the background while its
            # slot simulates the next (resident_unit.asynchronous).
            args.env.append('EPICPROD_SWITCH_ES_RECO_ASYNC=1')
            args.reco_async = True
            log('asynchronous reconstruction: slots simulate while their units reconstruct')
    input_offset = os.environ.get('EPICPROD_SWITCH_ES_INPUT_OFFSET', '')
    if input_offset:
        # A recovery task's place in its input file (resident_unit.input_skip,
        # which checks the value): the slots' containers start clean, and
        # without the setting a unit would read the file's first events.
        args.env = (args.env or []) + [f'EPICPROD_SWITCH_ES_INPUT_OFFSET={input_offset}']
        log(f'input offset: each unit starts {input_offset} events further into its file')
    args.local_scratch = None
    if os.environ.get('EPICPROD_SWITCH_ES_LOCAL_SCRATCH') == '1':
        # The units' scratch (a resident unit's simulation output, read once
        # by its reconstruction and then removed) in the node's own /tmp, not
        # on the shared file system: on Perlmutter the step after a resident
        # unit's reconstruction, whose one heavy operation is that removal on
        # /pscratch, was served one unit at a time across the node, about a
        # minute each (canary 41481, 2026-10-28).
        args.local_scratch = os.path.join('/tmp', f'epicprod-es-{os.getpid()}')
        os.makedirs(args.local_scratch, exist_ok=True)
        args.env = (args.env or []) + [f'EPICPROD_TMPDIR={args.local_scratch}']
        st = os.statvfs(args.local_scratch)
        fs = '?'
        try:
            with open('/proc/mounts') as stream:
                mounts = [line.split() for line in stream]
            best = max((m for m in mounts if args.local_scratch.startswith(m[1].rstrip('/') + '/')),
                       key=lambda m: len(m[1]), default=None)
            fs = f'{best[2]} at {best[1]}' if best else '?'
        except OSError:
            pass
        log(f'unit scratch on the node: {args.local_scratch} ({fs}), '
            f'{st.f_bavail * st.f_frsize / 1e9:.1f} GB free')
    if reco_pool.enabled():
        # The job's shared resident EICrecon (reco_pool.py) in place of one
        # per slot; the members start with the units that first need them.
        args.env = (args.env or []) + [f'EPICPROD_SWITCH_ES_RECO_POOL={reco_pool.size()}']
        log(f'reco pool: {reco_pool.size()} shared EICrecon members for {args.slots} slots')
    lookahead_slots = args.slots if batch_channel else max(1, args.slots // 4)
    lookahead = int(os.environ.get('ES_POOL_LOOKAHEAD')
                    or lookahead_slots * max(1, args.events_per_unit))
    pool = Pool(feed, lookahead=lookahead, demand_batch=REQUEST_RANGES if batch_channel else 1)
    pending, closes, last_close = [], [], time.time()     # units handed over, awaiting a close
    taking = True                                          # False past the deadline's margin
    initial_units = []
    initial_released = os.environ.get('EPICPROD_SWITCH_ES_COHORT_START') != '1'
    log(f"harness up: {args.slots} slots, image {args.image}, row {row[:2]}, "
        f"unit {args.events_per_unit or 'one range'} events, "
        f"close every {args.close_s or 'unit'} s, "
        f"deadline {args.deadline_s or 'none'} s, margin {args.margin_s} s"
        + (', close budget on' if close_budget_on() else '')
        + (', fatal ranges on' if fatal_ranges_on() else ''))

    reported = [0]                                          # reports sent since the harness last waited on the pilot
    exited = {}                                             # slot index: exit code, for slots whose container ended
    backlog = [0.0, time.time()]                            # reports the pilot has not taken yet (estimate), as of when
    unit_walls = []                                         # (events, wall s) of the finished units
    units_ok = [0]                                          # units finished ok, for the fatal verdict
    retries = []                                            # (spec, slot, record, range ids): second runs to give

    def margin():
        # The drain's margin: the configured one, and under the close budget
        # at least what the slowest close of the job would need, so the
        # units cut to end at the margin can still be closed.
        if close_budget_on() and args.deadline_s:
            return max(args.margin_s, close_budget(summary['closes'], args.margin_s))
        return args.margin_s

    def status():
        # The job's state for call home: read from this loop's variables,
        # which a closure sees as they stand when it is called.
        in_flight_now = [s for s in list(slots) if s.unit is not None]
        closed = list(summary['closes'])
        return {
            'kind': 'es_harness', 'host': os.uname().nodename, 'stamp': args.stamp,
            'cores': len(os.sched_getaffinity(0)), 'loadavg': os.getloadavg(),
            'mem_available_kb': meminfo_kb('MemAvailable'),
            'elapsed_s': round(time.time() - started), 'deadline_s': args.deadline_s,
            'margin_s': margin(), 'taking': taking, 'close_budget': summary.get('close_budget'),
            'slots_requested': args.slots, 'slots_started': len(slots),
            'units_in_flight': len(in_flight_now),
            'unit_oldest_s': round(max((time.time() - (s.taken_at or time.time()) for s in in_flight_now), default=0)),
            'units_done': len(summary['done']), 'units_failed': len(summary['failed']),
            'units_awaiting_close': len(pending), 'closes': len(closed),
            'events_closed': sum(c.get('events') or 0 for c in closed if c.get('ok')),
            'ranges_pooled': len(pool), 'reports_to_pilot': reported[0],
            'workdir': guard.snapshot() if guard else None,
        }

    CallHome(default_flag(args.sandbox), status_key(), status).start()

    # Set at the harness's own end, before its last write: a record that
    # carries it has ended normally, and its silence while the pilot stages
    # out and reports is no node loss (swf_epicprod/es_closeout.py).
    ended = {}

    def record():
        # The record shipped off the node as it is made (es_record.py): what
        # a preempted job leaves behind is the last of these.
        running = [c for c in list(closes)]
        return {
            'kind': 'es_record', 'version': 2, 'stamp': args.stamp, 'ended_at': ended.get('at'),
            'payload_version': payload_version,
            'pandaid': os.environ.get('PANDAID', ''), 'slots': args.slots,
            'mem_available_kb': meminfo_kb('MemAvailable'),
            'loadavg': os.getloadavg(),
            'cpu_affinity': sorted(os.sched_getaffinity(0)),
            'initial_cohort_released': initial_released,
            'initial_units_buffered': len(initial_units),
            'channel_mode': 'batch' if batch_channel else 'legacy',
            'channel': feed.stats() if hasattr(feed, 'stats') else None,
            'ranges_pooled': len(pool),
            # The range size the job's ranges showed: the close-out derives
            # the range ids of a unit's span from it (es_closeout.py).
            'range_events': pool.range_events,
            'input_pending': len(getattr(feed, 'pending', ())),
            'report_messages': reported[0],
            'idle_slots': sum(s.unit is None and s.proc.poll() is None for s in slots),
            'queued_units': sum(s.queued is not None for s in slots),
            'started_at': started, 'deadline_s': args.deadline_s, 'margin_s': margin(),
            'taking': taking, 'close_budget': summary.get('close_budget'),
            'second_runs': dict(summary['second_runs'], waiting=len(retries)),
            'notice': summary.get('notice'),
            'workdir': guard.snapshot() if guard else None,
            # With EPICPROD_SWITCH_ES_RECORD_PER_CLOSE a unit leaves this record
            # once its close's object is in the store (es_record.ship_close);
            # the counts stand for every unit (es_records.load joins them).
            'done': [trim_unit(r) for r in unshipped(list(summary['done']))],
            'failed': [trim_unit(r) for r in unshipped(list(summary['failed']))],
            'done_count': len(summary['done']), 'failed_count': len(summary['failed']),
            'shipped_closes': sorted(ship_close.shipped),
            'closes': [{k: c.get(k) for k in ('index', 'ok', 'outcome', 'events', 'started_at',
                                               'ended_at', 'wall_s', 'did')}
                       for c in list(summary['closes'])],
            'closing': [c.snapshot() for c in running],
            'awaiting_close': [trim_unit(dict(u[2], slot=u[0].index))
                               for u in list(pending) + [u for c in running for u in c.units]],
            'in_flight': [{'unit_id': s.unit, 'slot': s.index, 'started_at': s.taken_at,
                           'events': s.unit_events,
                           **unit_timing(os.path.join(s.outbox, s.unit), s.work, s.taken_at),
                           'range': {'startEvent': s.unit_range.get('startEvent'),
                                     'lastEvent': s.unit_range.get('lastEvent')}}
                          for s in list(slots) if s.unit is not None],
        }

    try:
        with open(os.path.join(args.payload, 'VERSION')) as f:
            payload_version = f.readline().strip()
    except OSError:
        payload_version = ''
    shipped = RecordOut(record).start()

    def report(slot, uid, record, ok, range_ids, extra=''):
        wall = record.get('wall_s') or 0
        # The pilot takes one report per 10 ms pass; what it has not taken
        # yet is the backlog the final grace must cover.
        now = time.time()
        messages = 1 if (ok and batch_channel) or (not ok and failed_unit) else len(range_ids)
        backlog[0] = max(0.0, backlog[0] - (now - backlog[1]) * PILOT_REPORTS_PER_S) + messages
        backlog[1] = now
        if ok and batch_channel:
            # events: the batch pilot counts the job's events from it, not
            # one a range (ten-event ranges, task 41431).
            feed.report('EPICPROD_ES_RESULT_V1 ' + json.dumps({
                'output': os.path.join(slot.outbox, uid, 'unit.json'),
                'ids': range_ids, 'wall': wall, 'events': int(record.get('events') or 0) or len(range_ids)},
                separators=(',', ':')))
            reported[0] += 1
            return
        if not ok and failed_unit:
            # One message for the unit, which the batch pilot reports from its
            # own pass (EPICPROD_SWITCH_ES_FAILED_UNIT, set by that pilot): a
            # message a range held the pilot's range answers behind a server
            # call each (job 6254767: 480,000 for one slot's 961 failed units).
            # A fatal unit's ranges are reported fatal (failed_again).
            body = {'ids': range_ids, 'message': str(extra or record.get('message', 'failed'))[:300]}
            if record.get('fatal'):
                body['fatal'] = True
            feed.report('EPICPROD_ES_FAILED_V1 ' + json.dumps(body, separators=(',', ':')))
            reported[0] += 1
            return
        for rid in range_ids:
            if ok:
                feed.report(f"{os.path.join(slot.outbox, uid, 'unit.json')},ID:{rid},CPU:{wall},WALL:{wall}")
            else:
                feed.report(f"ERR_ATHENAMP_PROCESS {rid}: {extra or record.get('message', 'failed')}")
            reported[0] += 1

    def failed_again(slot, uid, record, ok, range_ids, spec):
        """EPICPROD_SWITCH_ES_FATAL_RANGES. A unit's first failure sends each of
        its ranges to run once more, alone and in fresh processes: True, held
        and not reported. A second run's outcome is judged: failing again in
        the same stage as its unit first did, while other units of the job
        have finished since, its range is fatal (reported so by the batch
        pilot); otherwise it is reported as it is."""
        first = spec.get('first_failure')
        if first is not None:
            record['first_failure'] = first
            runs = summary['second_runs']
            if ok:
                runs['passed'] += 1
                return False
            runs['failed_again'] += 1
            stage = record.get('failed_stage') or ''
            if stage in FATAL_STAGES and stage == first.get('stage') and units_ok[0] > first.get('units_ok', 0):
                record['repeated_failure'] = stage
                if failed_unit:
                    record['fatal'] = True
                    runs['fatal'] += 1
                log(f"unit {uid}: failed again in {stage}, in fresh processes"
                    + ('; its ranges reported fatal' if failed_unit else ''))
            return False
        if ok:
            return False
        record['input_lfn'] = (spec.get('range') or {}).get('LFN')
        if not taking:
            return False
        first = {'unit_id': uid, 'stage': record.get('failed_stage') or '', 'slot': slot.index,
                 'at': time.time(), 'message': str(record.get('message') or '')[:300],
                 'units_ok': units_ok[0]}
        members = spec.get('ranges') or [spec['range']]
        for rng in members:
            child = unit_spec([rng], int(spec.get('unit_events') or 0), spec['file_path'],
                              spec['ext'], spec['stamp'])
            child.update(fresh=True, timeout_s=FRESH_UNIT_S, first_failure=first)
            retries.append((child, slot, dict(record, unit_id=child['unit_id'], range=child['range'],
                                              input_lfn=rng.get('LFN')), [rng['eventRangeID']]))
        log(f"unit {uid}: failed in {first['stage'] or 'an unknown stage'}; its {len(members)} "
            f"range(s) to run once more, each alone in fresh processes")
        return True

    def give_retries():
        """The second runs, ahead of any new unit, each to a free slot other
        than the one its unit failed in where there is one."""
        while retries:
            free = [x for x in slots if x.free()]
            if not free:
                return
            spec, failed_in = retries[0][0], retries[0][1]
            free.sort(key=lambda x: (x is failed_in, x.unit is not None))
            retries.pop(0)
            free[0].give(spec)
            summary['second_runs']['given'] += 1
            log(f"unit {spec['unit_id']}: second run given to slot {free[0].index}")

    def give_up_retries(reason):
        """Second runs that cannot be given: each unit reported on its first
        failure, as without the switch."""
        while retries:
            spec, slot, record, range_ids = retries.pop(0)
            record['second_run'] = f'not run: {reason}'
            summary['second_runs']['not_run'] += 1
            report(slot, spec['unit_id'], record, False, range_ids)
            summary['failed'].append(record)
            log(f"unit {spec['unit_id']}: no second run ({reason}); reported failed")

    while True:
        # Results first: a finished unit frees its slot; it is reported now,
        # or held for its close when it handed its RECO over.
        for s in slots:
            r = s.result()
            if r is None:
                continue
            uid, record, ok, range_ids, taken_at = r
            record.setdefault('wall_s', round(time.time() - (taken_at or time.time()), 1))
            record['slot'] = s.index                    # which slot ran it: the slot occupancy plot
            record.setdefault('started_at', taken_at)
            spec = s.specs.pop(uid, None)
            if ok:
                units_ok[0] += 1
                if not (spec or {}).get('fresh'):
                    # A second run's start of its own processes is no measure
                    # of the node's pace.
                    unit_walls.append((int(record.get('events') or 0), float(record['wall_s'])))
                shipped.nudge()
            if fatal_ranges_on() and spec is not None and failed_again(s, uid, record, ok, range_ids, spec):
                continue
            if ok and record.get('handoff'):
                pending.append((s, uid, record, range_ids))
                log(f"unit {uid} ({len(range_ids)} ranges): done in {record['wall_s']} s, "
                    f"{record['handoff'].get('events')} events handed over; {len(pending)} awaiting a close")
                continue
            report(s, uid, record, ok, range_ids)
            (summary['done'] if ok else summary['failed']).append(record)
            log(f"unit {uid} ({len(range_ids)} ranges): {'done' if ok else 'failed'} in {record['wall_s']} s, dids {record.get('dids')}")
        if retries and (not taking or (slots and all(x.proc.poll() is not None for x in slots))):
            give_up_retries('past the deadline margin' if not taking else 'no slot left')
        # Closes that ended: their units' ranges are reported by the outcome.
        for c in list(closes):
            rec = c.result()
            if rec is None:
                continue
            closes.remove(c)
            summary['closes'].append(rec)
            for slot, uid, record, range_ids in c.units:
                record['close'] = rec['index']
                if rec['ok']:
                    record['dids'] = [rec.get('did')]
                    report(slot, uid, record, True, range_ids)
                    summary['done'].append(record)
                else:
                    report(slot, uid, record, False, range_ids, extra=f"close {rec['index']} failed: {rec.get('message')}")
                    summary['failed'].append(record)
            # The close and its units' records leave the node with it
            # (es_record.ship_close); with the work tree in node memory their
            # files there are then removed, so nothing a close finished stays.
            ship_close({k: rec.get(k) for k in ('index', 'ok', 'outcome', 'events', 'started_at',
                                                'ended_at', 'wall_s', 'did')},
                       [dict(u[2], slot=u[0].index) for u in c.units])
            if args.work != args.shared_work:
                for slot, uid, record, range_ids in c.units:
                    shutil.rmtree(os.path.join(slot.outbox, uid), ignore_errors=True)
                    handoff_file = (record.get('handoff') or {}).get('handoff_file')
                    if handoff_file:
                        shutil.rmtree(os.path.dirname(handoff_file), ignore_errors=True)
            shipped.flush()
            log(f"close {rec['index']}: {rec.get('outcome')} {rec.get('did')} "
                f"({rec.get('events')} events, {len(c.units)} units) in {rec['wall_s']} s"
                + ('' if rec['ok'] else f"; {rec.get('message')}"))
        if notice.get('at'):
            # The node is about to go (a preemption's notice): nothing more
            # starts. The units on the slots and those awaiting a close are
            # given up, their ranges back to the server unreported, since
            # none could merge and register within the notice. A close already
            # running reports its units if it stands within NOTICE_CLOSE_S and
            # is killed after, so nothing registers once its ranges are given up.
            if taking:
                taking = False
                feed.exhausted = True
                pool.clear()
                for s in slots:
                    if s.unit is not None:
                        summary['interrupted'].append({
                            'unit_id': s.unit, 'slot': s.index, 'status': 'interrupted',
                            'started_at': s.taken_at, 'ended_at': notice['at'],
                            'wall_s': round(notice['at'] - s.taken_at, 1), 'events': s.unit_events,
                            'range': s.unit_range})
                    s.kill()
                    s.unit = s.queued = None
                log(f"NOTICE at {notice['at'] - started:.0f} s: taking no further range; "
                    f"{len(summary['interrupted'])} unit(s) given up, {len(closes)} close(s) running")
            for _, _, record, _ in pending:
                record['status'] = 'unshipped'
                summary['unshipped'].append(record)
            pending = []
            if closes and time.time() - notice['at'] > NOTICE_CLOSE_S:
                for c in closes:
                    kill_group(c.proc)
                    for _, _, record, _ in c.units:
                        record['status'] = 'unshipped'
                        summary['unshipped'].append(record)
                log(f"notice: {len(closes)} close(s) not standing {NOTICE_CLOSE_S} s after it, killed")
                closes = []
            summary['notice'] = {'at': notice['at'], 'after_s': round(notice['at'] - started, 1),
                                 'interrupted_units': len(summary['interrupted']),
                                 'unshipped_units': len(summary['unshipped'])}
        # A slot whose container has exited takes no more units; each is
        # logged once with its log's tail. With none left nothing can run
        # here, so the harness stops taking ranges, lets a pending close
        # finish and ends nonzero, rather than holding its ranges idle to the
        # deadline (job 3809911: every slot refused by apptainer, 56 ranges
        # held for 15 minutes). Unreported ranges go back to the server.
        for s in slots if not notice.get('at') else ():
            if s.index not in exited and s.unit is None and s.proc.poll() is not None:
                exited[s.index] = s.proc.returncode
                log(f"slot {s.index} exited {s.proc.returncode}: {slot_log_tail(s)}")
        if slots and taking and len(exited) == len(slots):
            log(f"ERROR: every slot has exited ({len(slots)}); taking no further range")
            taking = False
            feed.exhausted = True
            pool.clear()
            summary['slots_exited'] = dict(exited)
        if (args.preempt_at_s and time.time() - started >= args.preempt_at_s
                and (pool.holds_first or not args.preempt_first_job)):
            if args.preempt_notice_s:
                # TEST AND DEMO ONLY: a preemption with notice, as NERSC's
                # preempt QOS gives it; this harness hears it like any other
                # process of the job (EPICPROD_SWITCH_ES_NOTICE).
                args.preempt_at_s = 0
                notify_node(args.preempt_notice_s)
                continue
            # TEST AND DEMO ONLY: the node is taken away. What is lost is the
            # processing cut off in the slots, and the units finished since
            # the last close that stood, whose output never left the node
            # (with a running close's, which dies with it).
            cut = time.time()
            feed.exhausted = True                       # nothing more is asked of the pilot
            shipped.halt()                              # the node is gone: nothing more leaves it
            for s in slots:
                if s.unit is not None:
                    summary['interrupted'].append({
                        'unit_id': s.unit, 'slot': s.index, 'status': 'interrupted',
                        'started_at': s.taken_at, 'ended_at': cut,
                        'wall_s': round(cut - s.taken_at, 1), 'events': s.unit_events,
                        'range': s.unit_range})
                s.kill()
            for c in closes:
                kill_group(c.proc)
                pending = c.units + pending
            for _, _, record, _ in pending:
                record['status'] = 'unshipped'
                summary['unshipped'].append(record)
            summary['preempted'] = {
                'at': cut, 'after_s': round(cut - started, 1),
                'interrupted_units': len(summary['interrupted']),
                'interrupted_events': sum(u['events'] for u in summary['interrupted']),
                'unshipped_units': len(summary['unshipped']),
                'unshipped_events': sum(int(r.get('events') or 0) for r in summary['unshipped'])}
            log(f"PREEMPTED at {cut - started:.0f} s: {summary['preempted']}")
            if args.preempt_pilot:
                lose_node()
            break
        past_deadline = args.deadline_s and time.time() - started > args.deadline_s - margin()
        if past_deadline and taking:
            # The ranges never taken, on the pilot's side or pooled here,
            # go back to the server unreported when the job ends.
            log(f"deadline margin reached: taking no further range ({len(pool)} pooled)")
            taking = False
            feed.exhausted = True
            pool.clear()
            summary['untaken_at_deadline'] = True
        held = bool(guard and guard.held)
        if (held and taking and slots and not pending and not closes
                and not any(s.unit is not None for s in slots)):
            # Held with every unit closed: measured again now, what is
            # still there no close frees (a failed close's files, the
            # slots' own), so the job ends cleanly rather than idle to its
            # deadline; its untaken ranges go back to the server.
            if guard.measure() >= WORKDIR_HOLD * guard.limit:
                log(f"ERROR: work directory {guard.size / 1e9:.1f} GB with nothing left to close; "
                    f"taking no further range ({len(pool)} pooled)")
                taking = False
                feed.exhausted = True
                pool.clear()
                summary['workdir_full'] = guard.snapshot()
            elif guard.held:
                guard.release()
            held = guard.held
        if taking and not slots and pool.first():
            # Every slot starts at once, as soon as the first range names the
            # input file: their start (container, geometry, resident
            # EICrecon) overlaps the gathering of their first units, which
            # wait in their inboxes. Started one by one as each unit became
            # ready, the starts ran in series behind the ranges (Perlmutter
            # job 3618884: slot 63 began 9 minutes after slot 0).
            # The pilot's staged copy of the range's LFN; without one
            # (direct-access queues, npps0 outside the SCDF perimeter) the
            # payload streams from the door per range, as production does.
            if input_path is None:
                input_path = find_input(os.path.dirname(args.sandbox), pool.first().get('LFN', '')) or ''
            log(f"input: {input_path or 'not staged; the payload reads the door per range'}")
            # The job's own EVGEN file names its units and closes, never the
            # manifest's first row: task 41479's job on run002 closed its
            # events as run001 (2026-10-28).
            job_path = (job_file_path(file_path, ext, pool.first().get('LFN', ''))
                        if os.environ.get('EPICPROD_SWITCH_ES_INPUT_NAMES') == '1' else file_path)
            if job_path != file_path:
                log(f"EVGEN file: {job_path} (the manifest's first row names {file_path})")
                file_path = job_path
            slots = [Slot(i, args, input_path) for i in range(args.slots)]
            log(f"{len(slots)} slots started")
        if taking and slots and not held:
            if not initial_released:
                initial_released = dispatch_initial(
                    slots, pool, initial_units, args.events_per_unit,
                    args.min_unit_events, file_path, ext, args.stamp)
                if not initial_released:
                    time.sleep(0.05)
                    continue
                log(f"initial cohort released to {sum(s.unit is not None for s in slots)} slots")
            # Feed every free slot what the pool has now.
            # Near the deadline a slot's last unit is cut to what fits before
            # the margin, so every slot ends together there rather than
            # running a whole unit into it (job 3618896: slots ended over ten
            # minutes of the margin); a slot with too little time left for a
            # unit takes none.
            cap = 0
            rate = seconds_per_event(unit_walls) if args.deadline_s else None
            if rate:
                fit = int((started + args.deadline_s - margin() - time.time()) / rate)
                if fit < max(1, args.min_unit_events):
                    cap = -1
                elif args.events_per_unit and fit < args.events_per_unit:
                    cap = fit
            if retries:
                if cap < 0:
                    give_up_retries('too little time left before the deadline margin')
                else:
                    give_retries()
            fed = False
            fed = dispatch_available(slots, pool, args.events_per_unit,
                                     args.min_unit_events, input_path, file_path, ext,
                                     args.stamp, max_events=cap, fair=batch_channel)
            # A bounded close must be considered even while the slots keep
            # accepting units, otherwise a busy node can starve stage-out.
            if fed and not args.close_max_files:
                continue
        elif taking and not held:
            pool.want()                         # nothing pooled yet
        in_flight = [s for s in slots if s.unit is not None]
        # A close: on the cadence, or the last one when nothing else is
        # coming; up to --close-concurrency at once, so a node whose output
        # outruns one close's merge and registration (Perlmutter gun RECO,
        # 78 MB/s against about 35 MB/s a close) does not pile it up in the
        # work directory until the pilot kills the job (job 6071469).
        drained = not taking or (pool.exhausted and not len(pool))
        # The first close goes as soon as a unit has handed over, not a
        # cadence after the start: until a close stands, a lost node costs
        # the whole pass (job 3809939, node lost 9 minutes in, nothing
        # credited, with the first units done at about 6 minutes).
        started_closes = len(summary['closes']) + len(closes)
        # Under the close budget no close starts that cannot stand before the
        # deadline: the pilot stops the job there, and a close stopped while it
        # registers leaves its file in the catalog with its units unreported,
        # whose ranges a later job simulates and registers again. The units
        # awaiting a close past that point are given up, their ranges back to
        # the server unreported, as under a notice.
        if pending and close_budget_on() and args.deadline_s:
            need = close_budget(summary['closes'], args.margin_s)
            if time.time() - started + need > args.deadline_s:
                given = summary.setdefault('close_budget', {
                    'at': time.time(), 'after_s': round(time.time() - started, 1),
                    'budget_s': round(need, 1), 'unshipped_units': 0, 'unshipped_events': 0})
                events = sum(int(u[2]['handoff'].get('events') or 0) for u in pending)
                for _, _, record, _ in pending:
                    record['status'] = 'unshipped'
                    summary['unshipped'].append(record)
                given['unshipped_units'] += len(pending)
                given['unshipped_events'] += events
                log(f"close budget: {len(pending)} unit(s), {events} events given up; a close needs "
                    f"{need:.0f} s and {args.deadline_s - (time.time() - started):.0f} s remain to the deadline")
                pending = []
        if pending and len(closes) < args.close_concurrency and (not started_closes or held
                                       or time.time() - last_close >= args.close_s
                                       or (args.close_max_files and len(pending) >= args.close_max_files)
                                       or (drained and not in_flight)):
            count = args.close_max_files or len(pending)
            closes.append(Close(len(summary['closes']) + len(closes) + 1, args, pending[:count]))
            pending, last_close = pending[count:], time.time()
        if drained and not in_flight and not pending and not closes and not retries:
            break
        # Resident units take a second or two of their own between requests,
        # so a two-second pass would be the larger part of a slot's wait.
        time.sleep(0.25 if resident_units else 2)
    # The pilot takes one report per pass of its loop, ten milliseconds
    # each, and drops what it has not taken when the payload exits (job
    # 3556537: 116 of a close's 326 reports landed); a burst of reports
    # is given its time before the harness ends: the backlog still untaken,
    # at five times the pilot's pace. Sized from every report of the job, the
    # grace hit its 300 s cap on any long job (3809919: 7,682 reports, five
    # idle minutes at the end, for a last burst of 411).
    untaken = max(0.0, backlog[0] - (time.time() - backlog[1]) * PILOT_REPORTS_PER_S)
    grace = min(300.0, 5.0 + 5 * untaken / PILOT_REPORTS_PER_S)
    log(f"no more ranges: {len(summary['done'])} done, {len(summary['failed'])} failed; "
        f"{grace:.0f} s for the pilot to take the last ~{untaken:.0f} of {reported[0]} reports, then stopping slots")
    if os.environ.get('EPICPROD_SWITCH_ES_REPORT_BARRIER') == '1' and hasattr(feed, 'barrier'):
        # The estimate above is a pace, not a receipt: task 41256's last two
        # closes (4,600 events, reported in the job's last 30 s) were never
        # credited. The pilot's answer to one more request is the receipt.
        waited = time.time()
        result = {}
        waiter = threading.Thread(target=lambda: result.update(handed=feed.barrier()), daemon=True)
        waiter.start()
        # Under a notice the pilot, stopping too, has already sent "No more
        # events", which can answer the barrier before it has taken the
        # reports queued ahead of it: a short wait covers those few.
        waiter.join(10.0 if notice.get('at') else 300.0)
        if notice.get('at'):
            time.sleep(2.0)
        if waiter.is_alive():
            log(f"report barrier: no answer from the pilot in 300 s; {reported[0]} reports sent")
        else:
            log(f"report barrier: the pilot holds all {reported[0]} reports after {time.time() - waited:.1f} s; "
                f"{len(result.get('handed') or [])} range(s) handed at the barrier left untaken")
        summary['report_barrier_s'] = round(time.time() - waited, 1)
    else:
        time.sleep(2.0 if notice.get('at') else grace)
    if guard:
        guard.stop()
        summary['workdir'] = guard.snapshot()
    for s in slots:
        s.stop()
    for s in slots:
        s.wait(5 if notice.get('at') else 120)
    if reco_pool.enabled():
        ended_members = reco_pool.stop_all(reco_pool.job_pool(args.work))
        log(f'reco pool: {ended_members} members ended')
    if getattr(args, 'local_scratch', None):
        shutil.rmtree(args.local_scratch, ignore_errors=True)
    if args.work != args.shared_work:
        shutil.rmtree(os.path.dirname(args.work), ignore_errors=True)
    summary['wall_s'] = round(time.time() - started, 1)
    ended['at'] = time.time()
    shipped.stop()
    summary['ended_at'] = time.time()
    with open(args.summary, 'w') as f:
        # The job report the pilot ships as metadata carries the units no
        # close shipped, and the counts: the rest are in the store already,
        # never exported whole at the job's end.
        json.dump(dict(summary, done=unshipped(summary['done']), failed=unshipped(summary['failed']),
                       done_count=len(summary['done']), failed_count=len(summary['failed']),
                       shipped_closes=sorted(ship_close.shipped)) if per_close() else summary, f)
    return 3 if summary.get('slots_exited') else 0


if __name__ == '__main__':
    sys.exit(main())
