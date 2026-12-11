#!/usr/bin/env python3
"""Build an ePIC native pilot from a verified deployed archive. Publishes nothing.

Without --production the archive is the isolated canary: it acquires one explicit
test task only. With --production that guard is left out and the archive serves
a queue's ordinary jobs; everything else is the same as the tested canary.
"""
import argparse
import ast
import gzip
import hashlib
import json
from pathlib import Path
import re
import tarfile


def build(baseline, expected_sha256, output, production=False, heartbeat_seconds=None):
    digest = hashlib.sha256(baseline.read_bytes()).hexdigest()
    if digest != expected_sha256:
        raise ValueError('Baseline hash mismatch; refusing to patch a different pilot')
    output.mkdir(parents=True, exist_ok=False)
    with tarfile.open(baseline) as archive:
        for member in archive:
            path = Path(member.name)
            if path.is_absolute() or '..' in path.parts or path.parts[0] != 'pilot3':
                raise ValueError('Unsafe archive path: ' + member.name)
            if not (member.isfile() or member.isdir()):
                raise ValueError('Unexpected archive member type: ' + member.name)
        archive.extractall(output)
    tree = output / 'pilot3'
    changes = []

    if heartbeat_seconds is not None:
        if not 60 <= heartbeat_seconds <= 900:
            raise ValueError('Headroom heartbeat must be between 60 and 900 seconds')
        path = tree / 'pilot/util/default.cfg'
        before = path.read_bytes()
        content, count = re.subn(r'^heartbeat: 1800$',
                                 'heartbeat: ' + str(heartbeat_seconds),
                                 before.decode(), flags=re.MULTILINE)
        if count != 1:
            raise ValueError('Unexpected pilot heartbeat baseline')
        path.write_text(content)
        changes.append({'path': 'pilot/util/default.cfg',
                        'before': hashlib.sha256(before).hexdigest(),
                        'after': hashlib.sha256(path.read_bytes()).hexdigest()})

    def write(relative, text):
        path = tree / relative
        before = path.read_bytes() if path.exists() else b''
        ast.parse(text)
        path.write_text(text)
        changes.append({'path': relative, 'before': hashlib.sha256(before).hexdigest(),
                        'after': hashlib.sha256(path.read_bytes()).hexdigest()})

    write('pilot/user/epic/native_container.py',
          Path(__file__).with_name('native_container.py').read_text())
    # The job metric names, one table for every writer and reader.
    write('pilot/user/epic/metric_keys.py',
          (Path(__file__).resolve().parents[2] / 'swf_epicprod' / 'payload'
           / 'metric_keys.py').read_text())
    relative = 'pilot/user/epic/container.py'
    content = (tree / relative).read_text()
    start = content.index('def wrapper(')
    end = content.index('\ndef fix_asetup(', start)
    write(relative, content[:start] + '''def wrapper(executable: str, **kwargs: Any) -> str:
    from pilot.user.epic.native_container import wrapper as native_wrapper
    return native_wrapper(executable, **kwargs)

''' + content[end:])

    # The node guard reaches a running pilot: before each further job the
    # pilot reads the guard's document the way the payload's landing check
    # does (one source, shipped as is) and takes no further job on an
    # excluded node. The first job is the launcher's pre-check.
    here = Path(__file__).resolve()
    landing = here.with_name('landing_check.py')  # beside the builder on a host
    if not landing.exists():
        landing = here.parents[2] / 'swf_epicprod/payload/landing_check.py'  # in the repository
    write('pilot/user/epic/landing_check.py', landing.read_text())
    relative = 'pilot/user/epic/common.py'
    content = (tree / relative).read_text()
    start = content.index('def allow_timefloor(')
    end = content.index('\n\n\ndef ', start)
    write(relative, content[:start] + '''def allow_timefloor(submitmode: str) -> bool:
    """ePIC: no further job on a node the node guard excludes.

    Read before each further job; the pilot then finishes the one it runs and
    exits ("timefloor is set to 0"). The document is the one the payload's
    landing check reads; a document that cannot be read allows the job, as
    the landing check then decides.
    """
    import json as _json
    import urllib.request as _request
    from datetime import datetime as _datetime, timezone as _timezone
    from pilot.user.epic import landing_check as guard
    try:
        with _request.urlopen(guard.EXCLUSION_URL, timeout=guard.EXCLUSION_TIMEOUT_S) as response:
            document = _json.loads(response.read().decode())
    except Exception as exc:  # noqa: BLE001
        logger.warning('node guard document not read (%s): the next job is allowed', exc)
        return True
    entry = guard.excluded_here(document, guard._host_names(),
                                os.environ.get('PILOT_SITENAME', '').strip(),
                                _datetime.now(_timezone.utc))
    if entry is not None:
        logger.warning('ePIC node guard: this node %s on %s is excluded since %s (%s); '
                       'no further job after the current one',
                       entry.get('host'), entry.get('queue'), entry.get('since'), entry.get('reason'))
        return False
    logger.info('ePIC node guard: this node is not excluded; next job allowed')
    return True''' + content[end:])

    relative = 'pilot/user/epic/utilities.py'
    content = (tree / relative).read_text()
    original = "        setup = get_asetup(asetup=False)\n        setup += 'lsetup prmon;'"
    if content.count(original) != 1:
        raise ValueError('Unexpected memory-monitor baseline')
    content = content.replace(original, "        setup = 'command -v prmon >/dev/null || exit 69;'")

    # The memory monitor's payload search ends when the payload has ended
    # (NATIVE_PILOT_CANARY.md, The memory monitor's payload search). The
    # pilot reaps the payload only after the search returns, so an exited
    # payload is a zombie meanwhile, which os.kill(pid, 0) reports as
    # running: a payload that ended before the first try held the pilot for
    # the search's whole ten minutes on GREX and JLab.
    original = 'if not is_process_running(pid):'
    if content.count(original) != 2 or content.count('\ndef get_proper_pid(') != 1:
        raise ValueError('Unexpected payload-search baseline in utilities.py')
    content = content.replace(original, 'if not _payload_running(pid):')
    content = content.replace('\ndef get_proper_pid(', '''
def _payload_running(pid: int) -> bool:
    """ePIC: an exited payload is finished, reaped or not."""
    try:
        with open(f'/proc/{pid}/stat', encoding='utf-8') as stat:
            state = stat.read().rsplit(')', 1)[1].split()[0]
    except (OSError, IndexError):
        return is_process_running(pid)
    return state not in ('Z', 'X')


def get_proper_pid(''')
    write(relative, content)

    # A payload run in place is the process the pilot started: the memory
    # monitor takes it without a search (same section).
    relative = 'pilot/user/epic/common.py'
    content = (tree / relative).read_text()
    original = "        use_container = job.usecontainer or 'runcontainer' in job.transformation\n"
    if content.count(original) != 1:
        raise ValueError('Unexpected memory-monitor container baseline in common.py')
    write(relative, content.replace(original, original + '''        from pilot.user.epic.native_container import ran_in_place
        if ran_in_place(job):
            use_container = False
'''))

    # The bound task from the PanDA_TaskID environment reaches the server as
    # an int: the baseline sends the string and the server's typed API
    # refuses it ("'task_id' must be of type int | None, got str", 23 October
    # 2026, every acquisition of the first two trial pilots).
    relative = 'pilot/control/job.py'
    content = (tree / relative).read_text()
    original = """        if taskid != "" and args.allow_same_user:
            data['task_id'] = taskid
"""
    if content.count(original) != 1:
        raise ValueError('Unexpected task-id baseline in job.py')
    write(relative, content.replace(original, """        if taskid != "" and args.allow_same_user:
            data['task_id'] = int(taskid)
"""))

    # The pilot takes a new job only when at least MIN_TIME_FOR_NEW_JOB remains
    # by every clock it knows (proxy, PQ.maxtime, MachineFeatures shutdowntime).
    # The baseline's 1800 s is far short of an ePIC job (median 82 min, p99 120
    # min on 23 October 2026): a job started with 35 minutes of glidein life
    # dies with it. The launcher supplies the glidein's death time as
    # shutdowntime; the minimum becomes 9000 s (p99 job 7200 + 600 monitor grace
    # + 900 delivery + 300 setup) unless the submission sets a positive
    # EPICPROD_MIN_TIME_FOR_NEW_JOB.
    relative = 'pilot/control/job.py'
    content = (tree / relative).read_text()
    original = 'MIN_TIME_FOR_NEW_JOB = 1800\n'
    if content.count(original) != 1:
        raise ValueError('Unexpected MIN_TIME_FOR_NEW_JOB baseline in job.py')
    content = content.replace(original, """try:
    MIN_TIME_FOR_NEW_JOB = int(os.environ.get('EPICPROD_MIN_TIME_FOR_NEW_JOB', '9000'))
    if MIN_TIME_FOR_NEW_JOB <= 0:
        raise ValueError(MIN_TIME_FOR_NEW_JOB)
except ValueError:
    MIN_TIME_FOR_NEW_JOB = 9000
""")
    write(relative, content)

    # Opt-in exact image dispatch. Unset preserves the upstream request;
    # there is deliberately no fallback to an unbound acquisition.
    relative = 'pilot/control/job.py'
    content = (tree / relative).read_text()
    write(relative, add_image_dispatch(content))

    if not production:
        guard_test_task(tree, write)

    relative = 'pilot/copytool/rucio.py'
    content = (tree / relative).read_text()
    original = "    _file['no_register'] = True\n"
    if content.count(original) != 1:
        raise ValueError('Unexpected Rucio upload baseline')
    write(relative, content.replace(original, original + '''    # Upload only by a protocol the catalog registers (NATIVE_PILOT_CANARY.md,
    # Uploads by a protocol the catalog refuses). The queue's pilot-log
    # protocol, when set, is used for logs; every other file goes by the
    # RSE's best protocol whose write priority is above 0. Rucio's server
    # reads a priority of 0 as disabled, while the image's client (40.x)
    # sorts it first and uploaded outputs to BNL_PROD_DISK_1 over davs,
    # which the server then refused to register (job 6712275).
    log_scheme = os.environ.get('EPICPROD_CANARY_LOG_SCHEME')
    if fspec.filetype == 'log' and log_scheme:
        _file['force_scheme'] = log_scheme
    else:
        try:
            from rucio.rse import rsemanager as _rsemgr
            _settings = _rsemgr.get_rse_info(rse=fspec.ddmendpoint, vo=upload_client.client.vo)
            for _domain in ('wan', 'lan'):
                _writable = [p for p in _settings.get('protocols', [])
                             if (p.get('domains', {}).get(_domain, {}).get('write') or 0) > 0]
                if _writable:
                    _file['force_scheme'] = min(
                        _writable, key=lambda p: p['domains'][_domain]['write'])['scheme']
                    break
        except Exception as error:  # the upload proceeds as the client chooses
            logger.warning(f'write protocol of {fspec.ddmendpoint} not read: {error}')
'''))

    # The job metrics (EPICPROD_PAYLOAD.md, Scratch disk): the scratch peaks of
    # the payload's own stage readings, and the payload's declared
    # metrics without the count and length limits the epic5 plugin set itself
    # (Torre Wenaus, 2026-10-24: "i do not like arbitrary limits"). PanDA's own
    # bound, the 500-character jobmetrics column, is the pilot's whole-string
    # cut, kept as it is.
    relative = 'pilot/user/epic/jobmetrics.py'
    path = tree / relative
    if path.exists() and 'def get_payload_metrics(' in path.read_text():
        write(relative, patch_job_metrics(path.read_text()))

    # Authentication and refresh are deliberately carried from the baseline.
    with tarfile.open(baseline) as archive:
        assert archive.extractfile('pilot3/pilot/util/https.py').read() == (tree / 'pilot/util/https.py').read_bytes()
    packed = output / ('pilot3-native.tar.gz' if production else 'pilot3-native-canary.tar.gz')
    def metadata(member):
        if '__pycache__' in member.name or member.name.endswith('.pyc'):
            return None
        member.uid = member.gid = member.mtime = 0
        member.uname = member.gname = ''
        return member
    with packed.open('wb') as raw:
        with gzip.GzipFile(fileobj=raw, mode='wb', filename='', mtime=0) as compressed:
            with tarfile.open(fileobj=compressed, mode='w') as archive:
                archive.add(tree, arcname='pilot3', filter=metadata)
    manifest = {'baseline': str(baseline.resolve()), 'baseline_sha256': digest,
                'candidate': packed.name, 'sha256': hashlib.sha256(packed.read_bytes()).hexdigest(),
                'changes': changes,
                'scope': ('production native pilot: the tested canary without its test guard'
                          if production else 'isolated canary; not a production release')}
    (output / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
    return manifest


def patch_job_metrics(content):
    """Scratch peaks in, the payload metrics' own limits out."""
    replacements = (
        ("""        if reported >= MAX_PAYLOAD_METRICS:
            logger.warning(f"payload declared more than {MAX_PAYLOAD_METRICS} job metrics - ignoring the rest")
            break
""", ""),
        ("""        if not text or len(text) > MAX_PAYLOAD_METRIC_VALUE or any(c.isspace() for c in text):""",
         """        if not text or any(c.isspace() for c in text):"""),
        ("""        if len(job_metrics) + len(entry) > MAX_PAYLOAD_METRICS_LENGTH:
            logger.warning("payload job metrics exceed the space allowed for them - ignoring the rest")
            break
""", ""),
        ("""    # is there a detected rucio trace service error?
""", """    # ePIC: the job's scratch peaks, from the payload's own stage readings
    from pilot.user.epic.native_container import scratch_peak, disk_headroom
    from pilot.user.epic import metric_keys
    for name, value in disk_headroom(job.workdir).items():
        job_metrics += get_job_metrics_entry(name, value)
    peak = scratch_peak(job.workdir)
    if peak:
        job_metrics += get_job_metrics_entry(metric_keys.name("scratch_peak_mb"), (peak[0] + 1023) // 1024)
        job_metrics += get_job_metrics_entry(metric_keys.name("scratch_peak_files"), peak[1])

    # is there a detected rucio trace service error?
"""),
    )
    for old, new in replacements:
        if content.count(old) != 1:
            raise ValueError('Unexpected job-metrics baseline: ' + old.strip()[:60])
        content = content.replace(old, new)
    return content


def add_image_dispatch(content):
    """Keep the dispatcher request unchanged unless the launcher opts in."""
    fn = next(n for n in ast.parse(content).body if isinstance(n, ast.FunctionDef)
              and n.name == 'get_dispatcher_dictionary')
    returns = [n for n in ast.walk(fn) if isinstance(n, ast.Return)]
    if len(returns) != 1:
        raise ValueError('Unexpected dispatcher baseline')
    lines = content.splitlines(keepends=True)
    lines.insert(returns[0].lineno - 1, "    container_name = os.environ.get('PILOT_CONTAINER_NAME', '').strip()\n"
                 "    if container_name:\n"
                 "        data['container_name'] = container_name\n")
    return ''.join(lines)


def guard_test_task(tree, write):
    """The isolated canary acquires one explicit test task and nothing else."""
    relative = 'pilot/control/job.py'
    content = (tree / relative).read_text()
    fn = next(n for n in ast.parse(content).body if isinstance(n, ast.FunctionDef)
              and n.name == 'get_dispatcher_dictionary')
    returns = [n for n in ast.walk(fn) if isinstance(n, ast.Return)]
    if len(returns) != 1:
        raise ValueError('Unexpected dispatcher baseline')
    lines = content.splitlines(keepends=True)
    lines.insert(returns[0].lineno - 1, '''    canary_task = int(os.environ['EPICPROD_CANARY_TASK_ID'])
    if canary_task <= 0 or args.job_label != 'test':
        raise RuntimeError('This isolated canary accepts only one explicit test task')
    data['task_id'] = canary_task
    data['prod_source_label'] = 'test'
''')
    write(relative, ''.join(lines))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--baseline', required=True, type=Path)
    parser.add_argument('--sha256', required=True)
    parser.add_argument('--output', required=True, type=Path, help='new directory; never overwritten')
    parser.add_argument('--production', action='store_true',
                        help='no test-task guard: the archive serves ordinary jobs')
    parser.add_argument('--heartbeat-seconds', type=int,
                        help='explicit runtime heartbeat cadence for headroom monitoring')
    args = parser.parse_args()
    print(json.dumps(build(args.baseline, args.sha256, args.output, args.production,
                           args.heartbeat_seconds), indent=2))
