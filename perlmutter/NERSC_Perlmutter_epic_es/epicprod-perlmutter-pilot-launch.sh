#!/bin/bash
# Perlmutter's site adapter to the common ePIC native pilot. The site's Slurm
# job fetches this file from main and may still srun 80 copies; only rank zero
# starts a pilot, which carries the node's ES payload. No separate ES pilot.
# docs/NERSC_PERLMUTTER.md
set -u

[[ ${SLURM_PROCID:-0} == 0 ]] || exit 0
PQ=${1:?panda queue}
ACCESS_POINT=${2:?harvester access point}
HARVESTER_DIR=/global/common/software/m3763/panda-harvester
QUEUE_URL=https://raw.githubusercontent.com/BNLNPPS/swf-epicprod/main/perlmutter/$PQ
RUNTIME_URL=https://epic-devcloud-stageout.s3.us-east-1.amazonaws.com/pilot/native-runtime-perlmutter-es-batch-dcefc42.tar.gz
RUNTIME_SHA256=62efdbe73f7f22314a2a8b36213d8be69c2b883182c46edd499a5dfa2103f317
PILOT_SHA256=7a0785c0afe4a894498fba77bdd529f549af6fc02d4850a0ad9edc87f93eb9e5
ES_CHANNEL_URL=https://epic-devcloud-stageout.s3.us-east-1.amazonaws.com/pilot/es-channel-py313-debian13.tar.gz
ES_CHANNEL_SHA256=0993145fb66b52fc759fafe01bd5cef80ead0f3fb47d721feae6aa2a61a0d0ae
IMAGE=/cvmfs/singularity.opensciencegrid.org/eicweb/eic_xl:26.07.3-stable
# One four-hour allocation, including staging and final pilot handling.
# Always respect an earlier Slurm end time.
DEADLINE_AT=$(( $(date +%s) + 14400 ))
if [[ ${SLURM_JOB_END_TIME:-} =~ ^[0-9]+$ ]] && (( SLURM_JOB_END_TIME < DEADLINE_AT )); then
    DEADLINE_AT=$SLURM_JOB_END_TIME
fi

log() { echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] $*"; }

SELF=$(readlink -f "$0" 2>/dev/null || echo "$0")
WORKDIR=$ACCESS_POINT/${SLURM_JOBID:-nojob}/${SLURM_PROCID:-0}
mkdir -p "$WORKDIR" && cd "$WORKDIR" || { log "cannot enter $WORKDIR"; exit 1; }

# OURS: the job's work tree readable to production operations' IRI account,
# so its logs are read while it runs (Torre Wenaus, 2026-10-28: "we NEED to
# be able to see the logs"). Read below it, with a default ACL so what the job
# writes later is readable too; read on the directories from it up to the
# queue's work directory (the batch job's, the worker's, the queue's), so the
# queue's workers and their jobs can be listed; traverse only on this
# account's directories above that. A file made private (the proxy copy,
# mode 600) stays private: its ACL mask follows its mode. A failure is said
# and never stops a launch.
READER=wguan
share_workdir() {
    local d queue_dir
    command -v setfacl >/dev/null || { echo "no setfacl"; return 1; }
    setfacl -m "u:$READER:rX" "$WORKDIR" && setfacl -d -m "u:$READER:rX" "$WORKDIR" || return 1
    queue_dir=$(dirname "$ACCESS_POINT")
    d=$(dirname "$WORKDIR")
    while [ -O "$d" ]; do
        case $d/ in
            "$queue_dir"/*) setfacl -m "u:$READER:rx" "$d" || return 1 ;;
            *) setfacl -m "u:$READER:x" "$d" || return 1 ;;
        esac
        d=$(dirname "$d")
    done
}

# OURS: the launch's own account of itself, published. The site copies a
# task's output to the public worker record only when a job ran, so a
# launch that dies before its pilot takes a job leaves nothing readable
# from outside. The first four tasks of each worker therefore write
# their output to a file as well and, at exit, copy it into the
# project's web directory, which portal.nersc.gov serves:
#   https://portal.nersc.gov/cfs/m3763/panda/jobs/<queue>/launch/<worker>/task<n>.out
# A copy that cannot be made is said in the task's own output and
# changes nothing else.
LAUNCH_LOG=$WORKDIR/launch.out
LAUNCH_PUBLISH_DIR=/global/cfs/cdirs/m3763/www/panda/jobs/$PQ/launch/${HARVESTER_WORKER_ID:-noworker}
# OURS: what this launch made on the node goes when it ends, however it ends:
# the log copy's last pass first (start_log_mirror), then the files, then the
# emptied directories, inside the directories this launcher made and nowhere
# else. A symbolic link is removed as a link; what it names stays.
RUN_DIR= UNPACK_DIR= MIRROR_PID=
finish_node() {
    local d
    if [[ -n $MIRROR_PID ]]; then
        kill -TERM "$MIRROR_PID" 2>/dev/null
        wait "$MIRROR_PID" 2>/dev/null
        MIRROR_PID=
    fi
    cd "$WORKDIR" 2>/dev/null
    for d in "$UNPACK_DIR" "$RUN_DIR"; do
        [[ $d == /tmp/epicprod-native.* || $d == /tmp/epicprod-pilot.* ]] && [[ -d $d ]] || continue
        find "$d" ! -type d -exec rm -- {} + 2>/dev/null
        find "$d" -depth -type d -exec rmdir -- {} + 2>/dev/null
        [[ -e $d ]] && log "node-local files not all removed from $d"
    done
    UNPACK_DIR= RUN_DIR=
}
publish_launch_log() {
    local rc=$?
    finish_node
    log "launch exiting with code $rc"
    if [[ ${SLURM_PROCID:-0} -lt 4 ]]; then
        sleep 1   # let tee write the last lines before the copy
        if mkdir -p "$LAUNCH_PUBLISH_DIR" 2>/dev/null \
            && cp "$LAUNCH_LOG" "$LAUNCH_PUBLISH_DIR/task${SLURM_PROCID:-0}.out" 2>/dev/null; then
            chmod -R a+rX "$LAUNCH_PUBLISH_DIR" 2>/dev/null
        else
            log "launch log not published to $LAUNCH_PUBLISH_DIR"
        fi
    fi
}
exec > >(tee -a "$LAUNCH_LOG") 2>&1
trap publish_launch_log EXIT

log "queue $PQ worker ${HARVESTER_WORKER_ID:-?} harvester ${HARVESTER_ID:-?} task ${SLURM_PROCID:-0} host $(hostname -s) workdir $PWD"
log "launcher $(sha256sum "$SELF" 2>/dev/null | cut -c1-12) from $SELF"
if share_out=$(share_workdir 2>&1); then
    log "work tree readable to $READER (ACL)"
else
    log "work tree not shared with $READER: ${share_out:-setfacl failed}"
fi
unset TMPDIR
command -v python3 >/dev/null || log "no python3 on the host: the pool sample and the node guard read are skipped"

# OURS: the pool as this worker finds it (swf-monitor docs/POOL_REPORTER.md,
# Pools we cannot read). squeue and sinfo answer on the compute node
# outside the container and nowhere inside it, so the sample is taken
# here, once per worker, by the first task only, and written above the
# tasks' working directories as pool-sample.json. /pscratch is mounted
# at its own path in both containers, so the payload reads the file at
# the path the environment file names (EPICPROD_POOL_SAMPLE, carried
# into the payload's container by its APPTAINERENV_ copy below) and
# carries it in its report. A sample that cannot be taken is recorded
# as such, never a failure.
POOL_SAMPLE=$ACCESS_POINT/${SLURM_JOBID:-nojob}/pool-sample.json
if [[ ${SLURM_PROCID:-0} == 0 ]]; then
    PART=${SLURM_JOB_PARTITION:-}
    ACCT=${SLURM_JOB_ACCOUNT:-}
    squeue -h -o '%T %D %a %V' > squeue.txt 2> squeue.err; SQ_RC=$?
    sinfo -h ${PART:+-p "$PART"} -o '%T %D' > sinfo.txt 2> sinfo.err; SI_RC=$?
    python3 - "$SQ_RC" "$SI_RC" "$ACCT" "$PART" > "$POOL_SAMPLE" <<'PY'
import json, socket, sys
from datetime import datetime, timezone
sq_rc, si_rc, acct, part = int(sys.argv[1]), int(sys.argv[2]), sys.argv[3], sys.argv[4]
now = datetime.now(timezone.utc)
out = {"schema": "pool-sample/1", "taken_at": now.isoformat(timespec="seconds"),
       "host": socket.gethostname(), "cluster": "perlmutter", "partition": part,
       "account": acct, "source": "squeue and sinfo on the worker node", "errors": []}
def bucket(state):
    return {"RUNNING": "running", "PENDING": "pending"}.get(state, "other")
machine = {"running_jobs": 0, "running_nodes": 0, "pending_jobs": 0, "pending_nodes": 0, "other_jobs": 0}
ours = dict(machine, oldest_pending_s=None)
oldest = None
if sq_rc == 0:
    for line in open("squeue.txt"):
        f = line.split()
        if len(f) < 3:
            continue
        b = bucket(f[0])
        try:
            nodes = int(f[1])
        except ValueError:
            nodes = 0
        for d in ((machine, True), (ours, f[2] == acct)):
            if not d[1]:
                continue
            d[0][b + "_jobs"] += 1
            if b != "other":
                d[0][b + "_nodes"] += nodes
        if b == "pending" and f[2] == acct and len(f) > 3:
            try:
                t = datetime.strptime(f[3], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
                oldest = t if oldest is None or t < oldest else oldest
            except ValueError:
                pass
    if oldest is not None:
        ours["oldest_pending_s"] = int((now - oldest).total_seconds())
else:
    out["errors"].append("squeue exited %d: %s" % (sq_rc, open("squeue.err").read().strip()[:200]))
nodes = {}
if si_rc == 0:
    for line in open("sinfo.txt"):
        f = line.split()
        if len(f) == 2:
            try:
                nodes[f[0].rstrip("*~#!%$@^-").lower()] = nodes.get(f[0].rstrip("*~#!%$@^-").lower(), 0) + int(f[1])
            except ValueError:
                pass
else:
    out["errors"].append("sinfo exited %d: %s" % (si_rc, open("sinfo.err").read().strip()[:200]))
out["machine"] = machine
out["ours"] = ours
out["partition_nodes"] = dict(nodes, total=sum(nodes.values()))
print(json.dumps(out))
PY
    log "pool sample: $(cat "$POOL_SAMPLE" 2>/dev/null || echo none)"
    rm -f squeue.txt squeue.err sinfo.txt sinfo.err
fi

# OURS: the node guard's exclusion (site-canary docs/NODE_GUARD.md,
# Actuation): the document the guard publishes beside the pilot, fetched
# once. A live document in force that lists this host on this queue ends
# the launch here, before a pilot fetches a job; anything else, a shadow
# document, a fetch that fails, a document that does not parse, proceeds.
NODE_EXCLUSION_URL=${NODE_EXCLUSION_URL:-https://epic-devcloud-stageout.s3.us-east-1.amazonaws.com/pilot/node-exclusion.json}
EXCLUSION_DOC=$(curl -sfL -m 10 "$NODE_EXCLUSION_URL" 2>/dev/null)
EXCLUDED=$(python3 - "$PQ" "$EXCLUSION_DOC" <<'PY' 2>/dev/null
import json, socket, sys
from datetime import datetime, timezone
queue = sys.argv[1]
try:
    d = json.loads(sys.argv[2])
    until = datetime.fromisoformat(str(d.get("valid_until", "")).replace("Z", "+00:00"))
    if until.tzinfo is None:
        until = until.replace(tzinfo=timezone.utc)
    if d.get("mode") == "live" and datetime.now(timezone.utc) <= until:
        names = set()
        for n in (socket.gethostname(), socket.getfqdn()):
            n = (n or "").strip().lower()
            names.update({n, n.split(".", 1)[0]})
        bare = {x.split(".", 1)[0] for x in names}
        for e in d.get("nodes") or []:
            h = str(e.get("host") or "").strip().lower()
            if h and (not e.get("queue") or e["queue"] == queue) and (h in names or ("." not in h and h in bare)):
                print(f'{h} on {e.get("queue")} since {e.get("since")} ({e.get("reason")})')
                break
except Exception:
    pass
PY
)
if [[ -n "$EXCLUDED" ]]; then log "node guard excludes this node: $EXCLUDED; no pilot started"; exit 0; fi

# OURS: the pilot works in the node's memory, not on /pscratch
# (docs/NERSC_PERLMUTTER.md, The launcher and the direct pilot). Its runtime,
# its job directory with the payload's sandbox and logs, its log archive and
# its end-of-job cleanup are all file operations, and the speed of /pscratch
# varies: from 3 December 2026 creating files there took minutes. The worker
# directory keeps this launch's record and a copy of the logs, appended once
# a minute (start_log_mirror), where they are read while the job runs (Torre
# Wenaus, 2026-10-28: "we NEED to be able to see the logs"). Without a node
# directory the pilot works in the worker directory as before.
RUN_DIR=$WORKDIR
NODE_DIR=$(mktemp -d /tmp/epicprod-pilot.XXXXXX 2>/dev/null) || NODE_DIR=
if [[ -n $NODE_DIR ]] && cd "$NODE_DIR"; then
    RUN_DIR=$NODE_DIR
    log "pilot works on the node in $RUN_DIR ($(df -PhT /tmp 2>/dev/null | awk 'NR == 2 {print $2 ", " $5 " free of " $3}'))"
else
    [[ -n $NODE_DIR ]] && rmdir "$NODE_DIR" 2>/dev/null
    log "no node-local directory for the pilot; it works in $WORKDIR"
fi

# Stage the bounded Perlmutter batch runtime. Perlmutter compute nodes
# cannot read eic.opensciencegrid.org, so immutable HTTPS objects carry it and
# the matching Python 3.13 ES channel. Fail closed; never fall back to ALRB or
# a different pilot after a failed download or verification.
fetch() {
    curl -sfL --retry 2 --connect-timeout 15 -m 90 "$1" -o "$2"
}
verify() {
    echo "$1  $2" | sha256sum -c --quiet
}
fetch "$RUNTIME_URL" native-runtime.tar.gz \
    && verify "$RUNTIME_SHA256" native-runtime.tar.gz \
    && mkdir -p native-runtime \
    && tar -xzf native-runtime.tar.gz -C native-runtime \
    || { log 'native runtime staging failed; no pilot started'; exit 65; }
python3 - native-runtime "$PILOT_SHA256" <<'CHECK' \
    || { log 'native runtime manifest failed; no pilot started'; exit 65; }
import hashlib, json, sys
from pathlib import Path
root = Path(sys.argv[1])
manifest = json.loads((root / 'manifest.json').read_text())
assert manifest['pilot_archive_sha256'] == sys.argv[2], 'wrong pilot archive'
assert manifest.get('es_batch_channel', {}).get('version') == 1, 'batch channel missing'
assert manifest['es_batch_channel']['stageout_s'] == 300, 'wrong reporting cadence'
for name, expected in manifest['files'].items():
    assert hashlib.sha256((root / name).read_bytes()).hexdigest() == expected, name
CHECK
fetch "$ES_CHANNEL_URL" es-channel.tar.gz \
    && verify "$ES_CHANNEL_SHA256" es-channel.tar.gz \
    && tar -xzf es-channel.tar.gz \
    && [[ -r es-channel/python/yampl.cpython-313-x86_64-linux-gnu.so ]] \
    || { log 'Python 3.13 ES channel staging failed; no pilot started'; exit 65; }
fetch "$QUEUE_URL/queuedata.json" queuedata.json \
    && fetch "$QUEUE_URL/ddmendpoints.json" ddmendpoints.json \
    || { log 'queue/storage configuration staging failed; no pilot started'; exit 65; }

# Preserve the site's Harvester identity. A private local proxy copy remains
# readable at the same absolute path inside the campaign image.
umask 077
cp "$HARVESTER_DIR/globus/harvesterproxy" harvesterproxy \
    && chmod 600 harvesterproxy \
    || { log 'Harvester proxy unavailable; no pilot started'; exit 67; }
export X509_USER_PROXY=$RUN_DIR/harvesterproxy
export EPICPROD_NATIVE_PROXY=harvesterproxy
export EPICPROD_NATIVE_BATCH=1
export EPICPROD_NATIVE_ASSETS=$RUN_DIR/native-runtime
export EPICPROD_NATIVE_ARCHIVE=pilot3-native.tar.gz
export EPICPROD_NATIVE_IMAGE=$IMAGE
# OURS: the pilot's certificates and code, about 1,700 small files, unpacked on
# the node's own /tmp and linked into the work tree (docs/NERSC_PERLMUTTER.md,
# The launcher and the direct pilot): creating them on /pscratch took 13 to 44
# minutes from 3 December 2026. Removed when the pilot ends. Without the
# directory, the pilot unpacks in its work directory as before.
UNPACK_DIR=
if UNPACK_DIR=$(mktemp -d /tmp/epicprod-native.XXXXXX 2>/dev/null); then
    export EPICPROD_NATIVE_UNPACK_DIR=$UNPACK_DIR
    log "pilot files go to the node in $UNPACK_DIR"
else
    UNPACK_DIR=
    log "no node-local directory for the pilot files; unpacked in the work directory"
fi
export EPICPROD_ES_CHANNEL=$RUN_DIR/es-channel
export PILOT_ES_EXECUTOR_TYPE=generic
export EPICPROD_SWITCH_ES_BATCH_CHANNEL=1
export EPICPROD_ES_STAGEOUT_GAP=300
# The job's ranges held on the node from its start, 200,000 events of them,
# refilled straight from the server below half (about seven minutes of a fed
# node), and each close credited as it stands, not at the stage-out gap
# (es_batch.py). The size is in events whatever the range size.
export EPICPROD_ES_PREFETCH_EVENTS=200000
export EPICPROD_ES_REPORT_AT_ONCE=1
# Inputs staged at this site ahead of their jobs (swf_epicprod/nersc_stage.py):
# the pilot links a staged copy into the job and asks no catalog for it.
export EPICPROD_SITE_INPUT_DIRS=/global/cfs/cdirs/m3763/epicprod/esinput
export STORAGEDATA_SERVER_URL=file://$RUN_DIR/ddmendpoints.json
export EPICPROD_POOL_SAMPLE=$POOL_SAMPLE
export APPTAINERENV_EPICPROD_POOL_SAMPLE=$POOL_SAMPLE
# One payload thread per physical core; Slurm exposes 256 hardware threads.
export ATHENA_PROC_NUMBER=128
export APPTAINER_BINDPATH=${APPTAINER_BINDPATH:+$APPTAINER_BINDPATH,}/global,/pscratch
export MACHINEFEATURES=$RUN_DIR/sitefeatures
mkdir -p "$MACHINEFEATURES"
printf '%s\n' "$DEADLINE_AT" > "$MACHINEFEATURES/shutdowntime"
export EPICPROD_MIN_TIME_FOR_NEW_JOB=600

# OURS: staggered starts (docs/NERSC_PERLMUTTER.md, The launcher and the
# native pilot). Nodes granted together would start their payloads together
# and load the storage doors in step. Each node takes the next start slot, at
# least START_GAP_S after the previous node's, from a record on the community
# file system that every worker of the account shares; a mkdir lock makes the
# read and the write one step. A node alone starts at once. The record is
# public beside the launch records:
#   https://portal.nersc.gov/cfs/m3763/panda/start-slots/last
# A record that cannot be used is said and the node starts at once: the
# stagger relieves pressure and never stops a launch.
START_SLOTS=/global/cfs/cdirs/m3763/www/panda/start-slots
START_GAP_S=300
claim_start_slot() {
    local lock=$START_SLOTS/lock last now slot t0
    umask 022
    mkdir -p "$START_SLOTS" 2>/dev/null || return 1
    t0=$(date +%s)
    until mkdir "$lock" 2>/dev/null; do
        # A holder keeps the lock for milliseconds; one a minute old belongs
        # to a node that died holding it.
        (( $(date +%s) - $(stat -c %Y "$lock" 2>/dev/null || date +%s) > 60 )) && rmdir "$lock" 2>/dev/null
        (( $(date +%s) - t0 > 120 )) && return 1
        sleep 1
    done
    last=$(cat "$START_SLOTS/last" 2>/dev/null)
    [[ $last =~ ^[0-9]+$ ]] || last=0
    now=$(date +%s)
    slot=$(( last + START_GAP_S > now ? last + START_GAP_S : now ))
    if ! { echo "$slot" > "$START_SLOTS/last.$$" && mv -f "$START_SLOTS/last.$$" "$START_SLOTS/last"; }; then
        rm -f "$START_SLOTS/last.$$"; rmdir "$lock"; return 1
    fi
    rmdir "$lock"
    echo "$slot"
}
if START_SLOT=$(claim_start_slot); then
    START_WAIT=$(( START_SLOT - $(date +%s) ))
    if (( START_WAIT > 0 )); then
        log "start slot $(date -u -d "@$START_SLOT" +%H:%M:%SZ): waiting ${START_WAIT}s, ${START_GAP_S}s after the previous node's start"
        sleep "$START_WAIT"
    else
        log "start slot now: no node started in the last ${START_GAP_S}s"
    fi
else
    log "start slot record $START_SLOTS unusable; starting without a stagger"
fi

SECONDS_LEFT=$(( DEADLINE_AT - $(date +%s) ))
(( SECONDS_LEFT > EPICPROD_MIN_TIME_FOR_NEW_JOB )) \
    || { log 'commissioning worker has insufficient time left; no pilot started'; exit 73; }

native_pid=
forward_host() {
    if [[ -n "$native_pid" ]]; then
        log "signal $1 received, forwarding to native pilot process $native_pid"
        kill -s "$1" "$native_pid" 2>/dev/null || true
        wait "$native_pid"; rc=$?
        exit "$rc"
    fi
    log "signal $1 received before the native pilot started"; exit 1
}
for sig in INT QUIT USR1 TERM CONT XCPU; do trap "forward_host $sig" "$sig"; done
log "native runtime $RUNTIME_SHA256; pilot $PILOT_SHA256; Python 3.13 channel $ES_CHANNEL_SHA256"
# Preserve the scheduler's real identity before entering the common launcher's
# private mount namespace. The CVMFS Apptainer cannot resolve Perlmutter's NSS
# user there. Bind local lookup files in this process namespace only; neither
# the host account files nor the uid/gid change.
uid=$(id -u); gid=$(id -g)
passwd_entry=$(getent passwd "$uid") \
    || { log 'scheduler user lookup failed; no pilot started'; exit 67; }
group_entry=$(getent group "$gid") \
    || { log 'scheduler group lookup failed; no pilot started'; exit 67; }
cp /etc/passwd native-passwd && cp /etc/group native-group \
    || { log 'private identity staging failed; no pilot started'; exit 67; }
if ! awk -F: -v uid="$uid" '$3 == uid {found=1} END {exit !found}' native-passwd; then
    printf '%s\n' "$passwd_entry" >> native-passwd
fi
if ! awk -F: -v gid="$gid" '$3 == gid {found=1} END {exit !found}' native-group; then
    printf '%s\n' "$group_entry" >> native-group
fi
log "staged scheduler identity uid=$uid gid=$gid for private container lookup"
# OURS: the logs the pilot and its job write on the node, copied to the same
# paths in the worker directory once a minute, where they are read while the
# job runs and stay after it. One process for the launch: each pass walks the
# run directory, in the node's memory, and appends to each log's copy the
# bytes not yet copied, from its own record of what it has copied. It never
# lists or reads /pscratch, and nothing waits for it, so a slow /pscratch
# delays the copies and nothing else. At the launch's end it makes a last pass
# (finish_node). Files whose names suggest a credential are never copied.
start_log_mirror() {
    [[ $RUN_DIR != "$WORKDIR" ]] || return 0
    command -v python3 >/dev/null \
        || { log "no python3 on the host: the logs stay on the node, in the job's log archive"; return 0; }
    python3 - "$RUN_DIR" "$WORKDIR" <<'PY' &
import os, signal, stat, sys, time
src, dst = sys.argv[1], sys.argv[2]
INTERVAL_S = 60
SUFFIXES = ('.log', '.txt', '.out', '.err', '.stdout', '.stderr')
PRIVATE = ('proxy', 'token', 'cred', 'secret', 'key')
copied = {}       # path in the run directory: (inode, bytes copied)
made = set()      # directories made in the worker directory
said = set()      # kinds of error already reported
count = {'passes': 0, 'bytes': 0, 'errors': 0, 'longest_s': 0.0}


def say(text):
    print(time.strftime('[%Y-%m-%dT%H:%M:%SZ] ', time.gmtime()) + text, flush=True)


def copy(rel, st):
    inode, done = copied.get(rel, (None, 0))
    mode = 'ab'
    if inode != st.st_ino or st.st_size < done:
        done, mode = 0, 'wb'      # new, or rewritten: copied whole
    elif st.st_size == done:
        return
    target = os.path.join(dst, rel)
    parent = os.path.dirname(target)
    if parent not in made:
        os.makedirs(parent, exist_ok=True)
        made.add(parent)
    with open(os.path.join(src, rel), 'rb') as fin, open(target, mode) as fout:
        fin.seek(done)
        while done < st.st_size:
            chunk = fin.read(min(st.st_size - done, 1 << 20))
            if not chunk:
                break
            fout.write(chunk)
            done += len(chunk)
            count['bytes'] += len(chunk)
    copied[rel] = (st.st_ino, done)


def one_pass():
    started = time.time()
    for root, _, names in os.walk(src):
        for name in names:
            low = name.lower()
            if not low.endswith(SUFFIXES) or any(p in low for p in PRIVATE):
                continue
            path = os.path.join(root, name)
            try:
                st = os.lstat(path)
                if stat.S_ISREG(st.st_mode):
                    copy(os.path.relpath(path, src), st)
            except FileNotFoundError:
                continue              # removed on the node since the walk
            except OSError as error:
                count['errors'] += 1
                if error.strerror not in said:
                    said.add(error.strerror)
                    say('log copy: %s' % error)
    count['passes'] += 1
    count['longest_s'] = max(count['longest_s'], time.time() - started)


signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
while True:
    one_pass()
    if signal.sigtimedwait([signal.SIGTERM], INTERVAL_S) is not None:
        break
one_pass()
say('log copy to the worker directory: %d files, %.1f MB in %d passes, longest pass %.1f s, %d errors'
    % (len(copied), count['bytes'] / 1e6, count['passes'], count['longest_s'], count['errors']))
PY
    MIRROR_PID=$!
    log "logs copied to the worker directory every 60 s"
}
start_log_mirror
log "starting common native pilot in $IMAGE; ${SECONDS_LEFT}s left; one job maximum"
# The public startup record contains only the adapter's own messages. Pilot
# console and job diagnostics stay in the private worker directory, copied
# there from the node, and the normal pilot-log route; never publish an
# environment or unfiltered debug output.
timeout --signal=TERM --kill-after=60s "$SECONDS_LEFT" \
    unshare --user --map-current-user --keep-caps --mount --propagation private -- \
    /bin/bash -ceu 'mount --bind "$1" /etc/passwd; mount --bind "$2" /etc/group; shift 2; exec "$@"' \
    native-site-identity "$RUN_DIR/native-passwd" "$RUN_DIR/native-group" \
    bash "$EPICPROD_NATIVE_ASSETS/epic-native-pilot.sh" \
    -q "$PQ" -i PR -j managed -w generic \
    --url https://pandaserver01.sdcc.bnl.gov -p 25443 \
    --queuedata-url "file://$RUN_DIR/queuedata.json" \
    --storagedata-url "file://$RUN_DIR/ddmendpoints.json" \
    --pilot-user epic --allow-same-user=True --job-type=managed \
    --use-rucio-traces False --rucio-host https://nprucio01.sdcc.bnl.gov:443 \
    --getjobrequests=1 --getjobfailures=1 --cleanup True --noworkerpilotstatusupdate \
    > native-pilot-console.log 2>&1 &
native_pid=$!
wait "$native_pid"; rc=$?
if (( rc != 0 )); then
    # Only the common launcher's startup markers are safe in the public
    # record; the complete console remains private.
    sed -r 's/\x1B\[[0-9;]*[[:alpha:]]//g' native-pilot-console.log \
        | grep -E '^ePIC native pilot(:| startup failed)|^ModuleNotFoundError:|^(FATAL|ERROR|WARNING)[ :]|^(unshare|mount|apptainer):' \
        | tail -12 || true
fi
# The pilot's steps between the payload's end and its own exit, which decide
# how long the node stays allocated after the work and whether its last
# reports reach the server (docs/NERSC_PERLMUTTER.md, The end of a job): the
# ES process's handling of the payload's messages, the executor's reports and
# the end steps; selected timestamped lines, nothing credential-like.
log "native pilot end of job:"
sed -r 's/\x1B\[[0-9;]*[[:alpha:]]//g' native-pilot-console.log \
    | grep -E '^[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9:,]+ \|' \
    | grep -E 'ESProcess finished|receipt archive|final report|tar/zip event ranges|stag(ing|ed) output file|failed to stage out|ES generic executor finished|final server update|this job has now completed|report files in Harvester mode|proceeding with|thread has finished|clean|size of work dir|pilot has finished|exit code|handling out message|reported [0-9]+ messages|report of [0-9]+ messages|server took|range prefetch|range reconciliation|failed ranges|update_event_ranges|Failed to handle|exception caught|PilotException|Stop has been set|stop is set|Payload finished|main loop|Message thread|monitor is checking|No more events|esprocess|ESProcess' \
    | grep -viE 'token|secret|passw|authori|bearer|x509|proxy|cert|pre-merge' \
    | sed -r 's/[A-Za-z0-9+\/=_-]{40,}/<long value>/g' | cut -c1-240 | tail -150 || true
log "native pilot finished with code $rc"
finish_node
exit "$rc"
