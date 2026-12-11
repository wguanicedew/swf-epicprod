# Node Event Dispatcher — event-range processing in fixed-lifetime allocations

Work-unit flavors across the system: TF slices (fast processing),
event ranges (this design; the established Event Service term), photon
bunches (GPU coprocessing).

A design for HPC production where the batch allocation's lifetime, not
the payload's needs, bounds the work: the payload becomes a dispatcher
that streams event ranges — contiguous spans of the job's assigned
EVGEN input events — to the allocation's cores until a deadline, then
packages and stages out everything complete and exits cleanly inside
the wall. The work quantum shrinks until the boundary cost is the few
ranges in flight at the deadline, and those are deferred to later
processing, never dropped. The implementation basis is the volunteer-GPU
coprocessor chain, adapted as the node-level dispatch manager.

## The problem, measured

At `NERSC_Perlmutter_epic` (14 days ending 2026-08-23), running ePIC
simulation/reconstruction over EVGEN inputs:

- Worker allocations run at most 4.05 hours (the Slurm walltime);
  each carries on the order of a hundred single-core payloads in one
  wave (306,220 job-worker mappings over 2,941 workers).
- Finished payloads need a median of 1.93 h (p90 2.49 h), but the
  duration tail crosses the wall: 27,265 jobs — 9% of the queue's
  terminal jobs — died as taskbuffer-300 (worker ended while the job
  ran), each burning its full allocation share and losing every event
  it had produced. That is roughly 106k core-hours of discarded work
  per 14 days, against 384k core-hours delivered by the finished
  jobs in the same window: about 22% of the core-hours consumed by
  finished and wall-killed jobs together, before counting the idle
  time of slots whose finished jobs wait out the wave's stragglers.
- The queue record advertises `maxtime` of 96 hours against the real
  4-hour ceiling, so every duration check in brokerage and pilot is
  blind. The pilot's multi-job window (`timefloor`) is no remedy: its
  fetch gate compares only elapsed time, so on a 4-hour wall it would
  admit second jobs destined to die at the wall with their output.
- Memory constrains occupancy to one of the two hardware threads per
  core for ePIC simulation payloads; the dispatcher inherits that
  worker-count budget rather than changing it.

**Allocations by kind (2026-07-02 to 2026-09-27).** The allocation
page draws what every pilot of one batch allocation did
(`/panda/allocations/<harvester>/<worker>/`, linked from each job's
Harvester Worker card). Over the 5,829 production allocations at
`NERSC_Perlmutter_epic` whose worker records PanDA still keeps, every
one ran a single wave: each pilot takes one job and exits, so a core
is idle from its job's end to the allocation's end. 34% of the
allocated core-hours went to jobs that finished; the median allocation
put 26% there. Classified by what dominated each allocation, with a
representative of each:

| kind | allocations | core-hours | in finished jobs | representative |
|---|---|---|---|---|
| output registration failed (exit 78 in a quarter of the jobs or more) | 31% | 33% | 10% | [20209](https://epic-devcloud.org/prod/panda/allocations/Perlmutter_test_1/20209/): 53 of 75 jobs processed for 1.5 h, then exit 78 |
| every job finished | 21% | 18% | 86% | [15319](https://epic-devcloud.org/prod/panda/allocations/Perlmutter_test_1/15319/) |
| three quarters or more finished | 14% | 17% | 55% | [20281](https://epic-devcloud.org/prod/panda/allocations/Perlmutter_test_1/20281/) |
| a quarter or more ended by the wall (taskbuffer 300) | 9% | 16% | 22% | [19126](https://epic-devcloud.org/prod/panda/allocations/Perlmutter_test_1/19126/) |
| most jobs failed | 14% | 14% | 16% | [21512](https://epic-devcloud.org/prod/panda/allocations/Perlmutter_test_1/21512/) |
| under half the pilots got a job | 10% | 2% | 3% | [15958](https://epic-devcloud.org/prod/panda/allocations/Perlmutter_test_1/15958/): 41 of 128 pilots got a job, the other cores idle for 2 h 24 min; most of this kind are near-empty and end within half an hour |

A clean allocation loses only the wave's ragged end, 13% at the
median, and returns its unused wall ([16081](https://epic-devcloud.org/prod/panda/allocations/Perlmutter_test_1/16081/):
128 jobs finished between 1 h 45 min and 2 h 01 min, the batch job
ended at 2 h 04 min). The losses are in the other four fifths: output
lost at registration after the full processing, jobs ended by the wall,
and pilots that leave after an early failure with the allocation
running on for its slowest job
([19343](https://epic-devcloud.org/prod/panda/allocations/Perlmutter_test_1/19343/):
62 of 128 jobs failed within 20 minutes, 44% of the core-hours in jobs).

The structural cause is a mismatch of quanta: the unit of dispatched
work (a multi-hour job) is comparable to the unit of computing (a
4-hour allocation).

Remeasured 2026-09-08 (the 14 days ending that day): 40,787 jobs
finished and 38,300 failed, 1,740 of them wall-kills, about 2% of the
terminal jobs against 9% in the August window. The queue record now
states `maxtime` 14400 s (Next steps 1).

## Design

One PanDA job occupies one node allocation: submission, brokerage,
pilot stage-in of the job's assigned EVGEN files, and stage-out are
unchanged. The payload is the dispatcher chain:

- **Event stream.** The dispatcher streams the job's assigned input
  events, quantized into ranges (file, first event, count), to N
  single-core simulation workers, handing each finisher its next
  range. N comes from the memory budget.
- **Deadline and drain.** At wall time minus a margin, dispatch stops
  and running ranges drain to completion — the margin is sized to the
  tail range duration plus packaging and stage-out, so abandonment is
  the exception (a pathological straggler), not the rule.
- **Deferral, never loss.** An abandoned or unprocessed range is named
  work: ranges still in flight or undispatched at the deadline return
  to the server's range bookkeeping and are re-dispatched to later
  allocations. This is a correctness requirement, not an
  optimization: ranges abandoned at a deadline are preferentially the
  slow ones, and slowness correlates with physics (multiplicity,
  topology), so dropping rather than deferring them would bias the
  sample against exactly those events.
- **Package: rolling merge, rolling stage-out.** The harness holds an
  uncompressed zip open and appends each range's output the moment it
  completes, deleting the member file — archive-only packing as a
  background trickle, no terminal merge latency, and no double-size
  disk peak (peak is the accumulated volume plus one range output).
  Every ~30 minutes the open zip closes and the harness registers it
  to JLab Rucio as an ordinary output file, on the payload data path
  and credential production uses today (the single-Rucio convention;
  PanDA stays out of the science data). Measured volumes: 0.46
  MB/event and ~552 MB per today's job give ~146 GB per full
  allocation, ~18 GB per 30-minute zip — and roughly 8 output files
  per allocation against ~260 today, so the dataset's file count
  falls thirty-fold. Each zip crosses the wire once, as the final
  product; nothing pre-ships and nothing ships twice.
- **Clean exit.** At the deadline the last zip closes, registers, and
  the job ends inside the wall with every completed range reported.
  The terminal cost is the last zip's transfer and the archive
  directory finalize — minutes. The taskbuffer-300 failure class
  disappears for these jobs except for genuine node failures.

### The aim: fill every core, save as you go

The Event Service means the allocation does productive work from its
first minute to its last, and its output leaves the node regularly,
because the end may come suddenly with no time to tidy up (a wall, a
preemption, a node failure). Three rules follow, and the core
occupancy plot on the job page is how they are judged: green edge to
edge on every lane, blue as short regular bars through the run. A core
here is one single-threaded payload instance the harness keeps on one of
the job's cores, a lane of the plot (`ES_SLOTS` at submission); the
batch slot is the whole allocation.

- **One starting gun.** Every core starts its slow initialization
  (container, geometry, resident EICrecon) at once, and while they
  start the harness gathers their first units and writes each into its
  core's inbox; a core that finishes starting finds its work waiting.
  From then on every free core is fed from the pool, so the stream
  keeps every core busy. Starting a core only when its unit was ready,
  and gating a core on a whole block of ranges, put the starts in
  series behind the ranges: on Perlmutter (job 3618884) core 63 began
  nine minutes after core 0.
- **Work to the wall.** A job is given enough work to last its
  allocation; the only planned drain is the deadline margin, sized to
  the units in flight and one small last close. A job that runs out of
  input early leaves the rest of its allocation idle (job 3618884:
  every core idle from 30 minutes on a 4-hour allocation).
- **Save as you go.** A close merges the units since the last one,
  copies the file off the node to its storage element (checked for size
  and checksum), then registers it, then deletes the unit files and the
  merged file: output is shipped before it is claimed and claimed as it
  is made. Closes are short and frequent, so each merge is small and
  output handling is never bunched at the end; a sudden end loses at
  most the units since the last close. At about 1,000 events a minute on
  a 64-core node and a merge rate of 25 to 60 events a second, a close
  every three minutes keeps each merge to a minute or two. The job's work
  directory then holds only what is in flight. Through payload 0.25.17 a
  close kept its merged file, so the directory grew by every event saved
  (about 0.5 MB an event for DIS RECO) until the pilot's work-directory
  limit (the queue's `maxwdir`, 30,000 MB on `NERSC_Perlmutter_epic_es`)
  killed the payload's process group, the pilot's own included: task
  41260 lost its worker that way 55 minutes in, at about 34 GB, with
  no final update from the pilot (exit 137 in the public launch record).

**What is not yet saved as it goes.** PanDA credits a fine-grained
job's finished ranges at the job's final update: through Perlmutter job
3618884 the server showed 72 ranges finished while 12,225 were merged,
registered and reported to the pilot, and all 20,000 turned done at the
end. The data are safe in JLab Rucio as each close lands, and the
delivery record counts from the registered files' event counts; PanDA's
own credit still depends on a tidy end, which a preemptible resource
does not give.

### Running the node: what the pilot and the queue require

- **The pilot's 30-minute clock.** The pilot answers "No more events"
  when the server has no ranges left for the job, and 30 minutes later
  kills the payload if it is still running (`esprocess.py`,
  `waiting_time`, not configurable). A harness that pulls every range
  at the start hears it early and is killed before its closes report
  (npps0 job 3618786: 6,000 ranges pooled, killed at 30 minutes, none
  credited). The harness therefore pulls just in time, a unit ahead for
  a quarter of its cores (`ES_POOL_LOOKAHEAD`), so "No more events"
  comes only when the work is nearly done (npps0 job 3618821: all 6,000
  credited).
- **Ranges one per request.** The pilot hands the payload one range per
  request from a cache it fills from the server with twice the job's
  core count per fetch, and handles one channel message per 10 ms pass.
  A core starts on the first 16 contiguous events it can have
  (`ES_MIN_UNIT_EVENTS`) rather than wait for its whole block, so the
  one-at-a-time supply delays no core by more than seconds.
- **The core count, from the node.** No queue declaration is needed
  for it (CRIC stays out of it). `ATHENA_PROC_NUMBER`, set where the
  job lands, gives the pilot its fetch size; the pilot takes it over the
  job definition's count.
  - The Perlmutter launcher exports it from the node.
  - A Kubernetes pod sets it from its own CPU limit
    (`valueFrom: resourceFieldRef: limits.cpu`).

  The harness's slots follow from the same node. `ES_SLOTS=auto`, the
  submitter's default since 2026-09-30, makes the job dispatcher
  (`evgen_job_dispatcher.es_slot_count`) take them at runtime, in this
  order:
  1. `ATHENA_PROC_NUMBER`;
  2. the container's CPU quota (a pod's CPU limit is a quota, so
     `nproc` reads the whole node);
  3. the cores the job may run on.

  An automatic job declares one core. A number in `ES_SLOTS` still fixes
  the count. At core count 1 the pilot fetched two ranges per server
  call, so a node without `ATHENA_PROC_NUMBER` starves its slots.
- **Memory is per core.** The task's memory is requested per core
  (`MBPerCoreFixed`), so on a whole-node queue the job asks for that
  times the node's cores; it must fit the node, or no pilot can take the
  job while harvester keeps starting workers for it (task 40225: 922 GB
  requested, 54 workers started and ended empty in four hours). The
  submitter's `--es-ram-per-core-mb` sets it for Event Service tasks.
- **A slot that cannot run ends the job early.** A slot whose
  container exits reports its unit's ranges failed once and takes no
  more; when every slot has exited, the harness stops taking ranges,
  lets a pending close finish and exits 3 with each slot's log tail in
  its log, and the dispatcher's job report carries it (payload 0.24.8).
  Before, the harness held its ranges idle to the deadline and
  re-reported the dead units every pass (job 3809911, apptainer refused
  on a GKE pod).
- **Range reporting keeps up.** The pilot took 6,000 finished-range
  messages in 62 s and tarred a batch of 5,884 in 47 s (npps0 job
  3618821); reporting is not the bottleneck at these scales.
- **The last reports need a receipt.** The pilot handles the payload's
  messages one at a time and in order, only while the payload runs; when
  the payload exits it drops those still queued (pilot3 `esprocess.py`,
  `run`). A unit's ranges are reported when its close stands, so the last
  closes are reported in the job's last seconds. Perlmutter task 41256 had
  its last two closes (4,600 of 32,000 events, all registered) reported in
  its last 30 s, and none of them were credited: the harness's timed grace
  is a pace, not a receipt. With `EPICPROD_SWITCH_ES_REPORT_BARRIER=1`
  (payload 0.25.17, off by default) the harness ends by asking the pilot
  for one more range and waiting, up to 300 s, for the answer, which
  follows every earlier report. A range handed at the barrier is left
  untaken and released with the job's other unprocessed ranges. Ranges a
  job reports nowhere stay unprocessed and return to the file, so a later
  job would simulate events whose output is already registered.

**Measured on one Perlmutter node (2026-09-25, job 3618884, payload
0.22.6).** 64 cores of 163-event units, closes every 10 minutes: the
20,000-event file simulated, reconstructed and registered in 46 minutes
(against 4 hours for the same file before), 20,000 credited, the job
finished inside its deadline. The plot showed the staircase start, the
file exhausted at 30 minutes, the last close alone at the end, and a
12-minute pilot tail, which the three rules above address.

### Preemption

On a preemptible resource (GCP spot nodes, with 30 seconds' notice) the
job ends with its node, at no time it knows. A crash is then the normal
end of a job, and what a preempted job has shipped is kept, not rerun:

- **What is lost** is the processing in flight on each core (up to one
  unit) and the units finished since the last close that stood, whose
  output never left the node. Everything in a close that stood is in
  Rucio and credited.
- **Credit as the closes land.** The pilot passes finished ranges to the
  server every `es_stageout_gap` (pilot3 `genericexecutor.py`,
  `stageout_es`). The queue field `zip_time_gap` maps to it, but the
  pilot's built-in configuration overrides it with 601 s on every queue
  (`pilot/info/configinfo.py`, `resolve_queuedata`, marked "for testing";
  read 2026-10-01 from the GKE pilot's log), so the cadence is about ten
  minutes whatever the queue says, and the server's credit rises in
  those steps (npps0 task 40256: 2,820 to 7,754 events over 22 minutes).
  A shorter cadence needs a pilot change.
- **The server's side exists.** A job whose heartbeat stops is failed
  after the workflow's `HEARTBEAT_TIMEOUT` (panda-server
  `copyArchive.py`, 2 hours by default), and archiving a fine-grained
  job credits its finished ranges, releases the rest to the file for the
  next job and marks the job finished (`fg_partial`) when any were done
  (`job_complex_module.py`, `check_fine_grained_processing`). A
  preemptible queue wants a short timeout, a PanDA operations setting per
  queue workflow.
- **We close the job ourselves, in minutes** (`swf_epicprod/es_closeout.py`).
  Every five minutes the production-operations agent's
  `es_closeout_cycle` reads the running Event Service jobs of the queues
  listed in SysConfig `es_closeout.queues`, unattended (Torre,
  2026-09-26). A job whose shipped record is quiet for `es_closeout.quiet_s`
  (180 s), has not marked its own end (`ended_at`, JOB_REPORTING.md) and
  has not reached its write cap is closed out: the ranges of every close
  that stood credited (`update_event_ranges`) and the job's final update
  sent as `finished` (`update_job`) with the credited count, none
  included: a lost node is not a failure of the job, and a pass without
  progress ends `fg_stumble` (Passes, not failures, below). The one
  exception is the guard against a job that takes its own node down,
  which would look like a node loss on every pass: when the file's
  preceding jobs were also lost with no progress (closed out by us,
  nothing credited) and this one makes `es_closeout.no_progress_limit`
  (3) in a row, it is sent `failed`, so it counts against `maxFailure`,
  and an `es_no_progress_limit` action raises the `es_no_progress`
  alarm for the file (2026-10-01; before, every no-progress close-out
  was sent `failed`, and a routine spot preemption read as a failed
  job). A job whose harness has waited `es_closeout.starve_s` (600 s) for
  the answer to a range request (the record's `channel.waiting_s`, payload
  0.25.32) is closed out the same way while its record is still fresh: the
  pilot answers from the ranges it holds and gives up on an empty cache
  within 300 s, so such a pilot no longer feeds its node (job 6254767,
  NERSC_PERLMUTTER.md, The batch pilot, Failed units). Both are
  production-role calls, and the server archives the job through the
  fine-grained accounting above. Each close-out is an `es_closeout` action.
  `tools/es_force_finish.py` does the same for one job by hand. A node
  lost after the harness ended, during the pilot's stage-out, is left to
  the server's heartbeat timeout. The update must
  carry the job's attempt number: without it the output report is filed
  under attempt 0, the adder drops it and the job stays holding, and a
  second final update is ignored as already done. Never a kill:
  `killJob` bypasses the fine-grained accounting. On npps0 (task 40259,
  job 3618959, cut 57 minutes in) the job was `finished`/`fg_partial` six
  seconds after the update and 110 seconds after the cut, 6,750 ranges
  finished and the other 13,250 released to the file.
- **The record leaves the node as it is made** (JOB_REPORTING.md, The
  Event Service record), so the job page draws a preempted job from its
  last shipped record: the lanes end at the cut, marked in red; light
  yellow is processing cut off, dark yellow output lost on the node.
- **The next job takes up what the cut left** (npps0 task 40271,
  2026-09-27, 25-minute jobs, `maxAttempt` 3). The first job's node was
  cut 150 s into its second close; the agent closed it `fg_partial` with
  854 events, and JEDI's second attempt over the file started a minute
  later, re-ran the cut units and credited 1,710 events, none of them
  already credited; the third attempt credited 1,697 more.
- **Passes, not failures.** Each job over the file is a pass toward its
  completion, and the server counts passes and failures apart
  (`job_complex_module.py`): a pass that credits ranges ends `finished`
  (`fg_partial`), returns the file to `ready` and adds to its `attemptNr`
  only; a pass that credits nothing ends `fg_stumble`, and adds to
  `failedAttempt` as well only when the job's final status is `failed`
  (npps0 job 3618786, reported finished by the pilot with nothing
  credited, counted as a pass). The file gets another pass while `attemptNr`
  is below `maxAttempt` and `failedAttempt` below `maxFailure`. Task
  40271, at `maxAttempt` 3 and no `maxFailure`, ended failed after three
  passes that all made progress, with 15,739 ranges unprocessed (the
  earlier preemption tests, at `maxAttempt` 1, after one). A preemptible
  queue's Event Service tasks therefore set `maxAttempt` high, since
  passes that make progress should continue until the file is done, and
  bound the passes without progress with `maxFailure` (submitter
  `--es-max-attempt`, `--es-max-failure`); a lost node counts there only
  at the close-out's no-progress limit. A pass loses everything only
  when its node goes before the first close stands, so the harness makes
  its first close as soon as a unit has handed over rather than a
  cadence after its start (payload 0.24.9; job 3809939 on a GKE spot
  node lost its node 9 minutes in, its first units done at about 6).
- **The test** (`tools/npps0/preempt_job.sh`, test only) takes a running
  job's node away on npps0: after a chosen close it waits a set time and
  SIGKILLs the job's whole pilot pass at once, so nothing is told and
  nothing reports. The earlier harness-level cut (`ES_PREEMPT_AT_S`, test
  only) kills the cores alone and leaves the pilot to report, which a
  real preemption does not. With `ES_PREEMPT_PILOT=1` (payload 0.25.26)
  the cut also SIGKILLs the pilot above the harness and every process
  under it, for a site where no one outside the job can take its node
  (Perlmutter, NERSC_PERLMUTTER.md, Production); `ES_PREEMPT_FIRST_JOB=1`
  limits the cut to the job given the task's first event, so a whole
  production sample can carry it and its later jobs run whole.

### Completeness and accounting

Range completeness is owned by the **PanDA Event Service** — the
native mode, selected 2026-08-23 after a live probe verified it for
the epic VO.

Ordinary PanDA jobs are atomic over their inputs; the Event Service
is the long-established mode that is not: event ranges are
first-class JEDI state (`JEDI_Events` rows with per-range status,
attempts, and retry policy), enabled per task by standard parameters
(`nEventsPerWorker` switches the mode on; `nEsConsumers`,
`notDiscardEvents`, `esToNormal` refine it). The pilot reports each
range's disposition to the server, which retries unfinished ranges:
deferral-not-loss is this mode's native semantics. Range bookkeeping
rides the server machinery. The harness keeps the node-local fan-out
(a range per free core to N workers, per-range completions back) and
packaging and output registration on the payload data path (Design §
Package; the pilot executor's own zip stage-out machinery goes unused
for science data). How ranges cross between the pilot and the harness
is the open design item recorded under The pilot side below and in
Open questions.

**The probe**
([task 39057](https://epic-devcloud.org/prod/panda/tasks/39057/),
`scripts/es-probe/` in swf-monitor, 2026-08-23): a tiny ES-mode task
against the production queue whose
payload did not speak a range channel. It verified, at the cost of a
few 2-minute single-core jobs: ES task refinement for epic
(`eventservice=1`, through the VO-neutral base refiner), range
creation at job generation (100 events into 10 `JEDI_Events` ranges),
dispatch and start on the site within about 5 minutes, and, on job
failure, cancellation of the attempt's ranges and their re-issue to a
successor job. No ATLAS-only gating appears at generation or retry.
The jobs failed before any Event Service code ran, on a pilot defect
read from the pilot source on 2026-09-08: the pilot's event-service
payload class calls the user module's payload-command builder without
its arguments, and the ePIC user module dereferences them (pilot
error 1310). The probe therefore verified the server side only; the
pilot's executor, its channel and the range round trip were not
exercised.

**The remaining verification (completed 2026-08-23, source-level):**

- *Storage activities*: the pilot resolves stage-out activities in
  order and uses the first with storages defined
  (`pilot/api/data.py`, `prepare_destinations`); with no `es_events`
  entry the ES request `['es_events', 'pw']` resolves to the
  production write storage — BNL_PROD_DISK_1 — with `es_failover`
  falling back the same way. The stage-out cadence needs no
  configuration: the pilot's `es_stageout_gap` maps from the queue field
  `zip_time_gap`, and the pilot's built-in configuration overrides it
  with 601 s (Preemption, Credit as the closes land).
- *Merge*: one ATLAS-only gap exists — registration of the
  pre-merge zips (`zipoutput` files, the `registerEsFiles` path) is
  implemented only in the ATLAS adder plugin; `AdderSimplePlugin`
  registers `output`/`log` types only.

**The pilot side (read 2026-09-08, pilot3 source):**

- Which executor runs an ES job is the site pilot environment's
  choice (`PILOT_ES_EXECUTOR_TYPE`, default `generic`), not the
  task's.
- The generic executor delivers ranges to the payload over a yampl
  socket (`PILOT_EVENTRANGECHANNEL`): the payload asks for events,
  receives one range as JSON (range id, LFN, first and last event,
  GUID, scope) and reports an output path per range. yampl is a C++
  library with Python bindings, absent from the site's pilot install,
  from pilot3's requirements and from our venv.
- The generic executor marks a range finished only after it has
  tarred the reported output and staged it (the `es_events` activity,
  every `es_stageout_gap`). A small per-range receipt as the reported
  output keeps that cost nil while the science data goes on the
  payload path.
- The fine-grained executor reports ranges bare, but its process class
  is an unfinished stub with no ePIC implementation.
- The pilot runs an Event Service payload outside the container unless
  the executor is the ATLAS Ray one (`pilot/util/container.py`, the
  overrule for event service jobs). The harness therefore runs on the
  host and starts its workers in the image itself, which is the
  coprocessor chain's shape already.
- Consumer regeneration is gated on the queue record: when a consumer
  ends with ranges unprocessed, the server creates a new consumer only
  if the queue's CRIC `jobseed` is `all` or `es`
  (`job_complex_module.py`, `ppEventServiceJob`); at a `std` queue it
  fails the job (`es_noevent`, code 125) and leaves the ranges. Deferral
  at the deadline therefore needs `jobseed = all` on the queue, a CRIC
  field the pilot's own queuedata does not reach.
  `NERSC_Perlmutter_epic` carries `std`; the test queue
  `NERSC_Perlmutter_epic_es` carries `all` (2026-09-10,
  [NERSC_PERLMUTTER.md](NERSC_PERLMUTTER.md)).
- The pilot defect the probe died on, above; fixed by PR 220 and
  confirmed on the first run below.

**Building the range channel.** `perlmutter/build-es-channel.sh BUILD
IMAGE` compiles yampl v1.0 and its Python binding inside the named
campaign image. The archive name records the Python ABI and operating
system; the 26.07.3 image produces `es-channel-py313-debian13.tar.gz`.
The extension locates `libyampl.so` relative to itself, and the build
checks the channel from a relocated copy. A failed campaign build can
continue with a third argument, `--resume`. Without `IMAGE`, the script
retains the Perlmutter ALRB Python 3.11 build on AlmaLinux 9.

The campaign build includes the image's Spack headers and libraries
under `/opt/local`. It also corrects the Python binding's parsing of
pkg-config flags: pkgconf omits the trailing space its setup script
assumed, which otherwise removes the last character from the header
path and library name.

**First run of the pilot side (2026-09-09, `BNL_NPPS_GPU`,
[task 39564](https://epic-devcloud.org/prod/panda/tasks/39564/), job
2722535).** Under the canary pilot with PR 220, the generic executor and
yampl, the messaging library it hands event ranges through, installed on the host
([NPPS0_TEST_QUEUE.md](NPPS0_TEST_QUEUE.md)): the pilot chose the
event-service executor, built the payload command, started the generic
executor and its server-side communicator, opened the yampl server
socket (`EventService_EventRanges_<pid>`, context `local`) and exported
its name to the payload as `PILOT_EVENTRANGECHANNEL`. The payload did
not speak the channel, so no range was requested; the executor finished
cleanly and the pilot reported the job finished with zero events. The
server failed it on the `jobseed` gate above and cancelled the job's
one range (the probe task declared one event; the later probes declare
100, ten ranges of ten).

**The round trip (2026-09-09, task 39579, job 2722565).** With a
payload that speaks the channel (swf-monitor
`scripts/es-probe/es_range_client.py`) and two pilot fixes, the pilot
acquired ten ranges from the server, the payload processed and reported
each, the pilot tarred and staged the outputs to the queue's S3 store
and reported the ranges finished: all ten reached status done, the job
record carries ten events. Facts established on the way:

- The released pilot cannot obtain a range from a server with the
  refactored API (panda-server 1.0.0): its event service communicator
  calls `getEventRanges` and `updateEventRanges`, which no longer exist
  ("method getEventRanges is forbidden"). The communicator is ported to
  `api/v1/event/acquire_event_ranges` and `update_event_ranges` on the
  production team's pilot branch, with the api/v1 response envelope.
- The generic executor's event service stage-out raised a TypeError on
  every call since the `es_data.py` refactor of 2026-02 (positional
  argument to a keyword-only constructor); fixed on the same branch.
  Both fixes are [pilot3 PR 221](https://github.com/PanDAWMS/pilot3/pull/221),
  independent of PR 220.
- The server's bulk `update_event_ranges` builds its response as a set
  literal (`event_api.py`), so the response fails to serialize after the
  database update has landed; the pilot logs a warning and the ranges
  are updated. A one-line server fix.
- The pilot hands the channel to a non-Athena payload by string match:
  the payload command must contain `PILOT_EVENTRANGECHANNEL` (the
  pilot then prefixes the export); any other command is given the
  AthenaMP `--preExec` form.
- Event service stage-out needs the `es_events` activity declared on
  the queue with a copytool that reaches the store; undeclared, the
  pilot forces the `objectstore` copytool, a Rucio upload, which a
  non-RSE store refuses.
- A `noInput` task never reaches a finished job: the server's
  post-processing looks for done ranges on files of type `input` only
  (`job_complex_module.py`, `ppEventServiceJob`), so a pseudo-input
  task ends "all event ranges failed" with every range done. The
  production shape, ranges over the job's EVGEN input files, is the
  shape that finishes; it is the next probe.

**The defect and its fix (2026-09-09).** Two call sites build the
payload command without passing the pilot's arguments, and the ePIC
user module dereferences them, so an ePIC event-service job dies before
any event-service code runs. Both are on the event-service path alone;
the ordinary payload path passes the arguments and is unaffected, which
is why production has never seen this.

| where | now | fix |
|---|---|---|
| `pilot/control/payloads/eventservice.py:80` | `user.get_payload_command(job)` | `user.get_payload_command(job, args=self.get_args())` |
| `pilot/eventservice/workexecutor/plugins/baseexecutor.py:174` | `user.get_payload_command(job)` | `user.get_payload_command(job, args=self.args)` |

The first mirrors the working line in the generic payload path. It
reaches the arguments through a new `get_args()` on the parent
executor, beside that class's existing `get_job()`: the subclass could
have read the parent's private attribute directly, which resolves only
because both classes are named `Executor`, and an accessor removes a
rename that would break event-service payload construction silently.
The second class already holds `self.args` and uses it two lines
above.

Verified on 2026-09-09 against the released 3.14.3.3 by driving the
event-service executor with the user module replaced by a recorder:
unpatched, the user plugin is handed `args=None`, which is the
failure; patched, it is handed the pilot arguments object. The pilot's
own event-service test needs a live PanDA server and is no gate.

The fix is [pilot3 PR 220](https://github.com/PanDAWMS/pilot3/pull/220),
against the pilot's `next` branch, and goes into our canary pilot in
CVMFS ([OSG_SUBMISSION.md](OSG_SUBMISSION.md)) so it can be run before
a release carries it.

The pilot/harness boundary is therefore open (Open questions). The
rule for settling it is to resolve maximally in house: in the payload
and the ePIC user module we own, with the smallest change to the pilot
core.

**The merge resolution: no PanDA merge at all.** Epic production
moves no science data through PanDA — the payload self-registers
outputs to JLab Rucio under the single-Rucio convention — and the
dispatcher harness inherits that path: it rolls its own zips and
registers each to JLab as it closes (Design § Package). The Event
Service supplies range dispatch, bookkeeping, and retry; its own
zip stage-out and merge machinery (esmerge jobs, `onSiteMerging`,
`zipoutput` registration) go unused, which takes the ATLAS-only
gap out of the path entirely. One consequence to confirm in
the harness smoke run: the harness reports ranges finished over the
channel without attached zip records — the server-side update
handler treats the zip block as conditional
(`task_event_module.py`), so this should hold.

An epicprod coverage-layer alternative — manifest-declared range
completion diffed against campaign assignments by the produced-output
machinery of EPICPROD_DATA_LINEAGE.md — was considered and set aside
in favor of the native mechanism.

**The flavor is fine-grained processing (2026-09-21, `BNL_NPPS_GPU`,
tasks 40121 and 40122).** The harness as a real Event Service job
(payload 0.20.1, four cores, twenty events of a real input in ranges
of five) had every range done on the server in 5.5 minutes, and the
job then failed on the server: the ordinary flavor closes a consumer
by generating an ES merge job whatever the task says, and that job's
insert died (`ppEventServiceJob`, a varchar(250) truncation); the
retry a minute later found no range left to move and failed the job
with "no ES queues available for new consumers". The merge is not
optional in that flavor. PanDA's other flavor is: fine-grained
processing (`fineGrainedProc` on the task, split rule `FP`, job flag
6, JEDI `GenTaskRefiner`) makes every event a range, counts a job's
finished ranges at its end (`check_fine_grained_processing`) and
releases the rest to the file for the next job attempt, with no merge
and no consumer spawned; the pilot sees an ordinary Event Service job
and uses the same channel. Probe 40122 closed clean: job 3556341
finished `fg_done`, twenty events, the input file finished. The
`jobseed` gate above does not apply to it: deferral is the next job
over the same file, under the task's `maxAttempt`. The submitter's
`--es-fine-grained` selects it. Its granularity is one event per
range, fixed in the job generator, so the loss quantum is the
harness's: it pools the job's ranges (the server hands them in no
order: 6 8 10 3 15 4 ...), sorts them, and runs up to K consecutive
events of one block of K as one chunk of the row, the block's index
naming the outputs as a chunk's does, K from `ES_EVENTS_PER_UNIT`
(`--es-events-per-range`); a unit that does not open its block (the
events left after a partial job) names its outputs by its start as
well. The cost is a `JEDI_Events` row per event and, at the job's
start, one server call per sixteen events to pool them. The row per event
bounds a task's size: a job's insertion writes a row for every event it
leaves unprocessed, inside JEDI's 600-second limit (NERSC_PERLMUTTER.md,
Production), and every range is a server update and a line of the server's
event log. The harness and the close-out therefore count in events, not
ranges: a unit, its cap at the deadline, the pool's look-ahead and the
record's counts are sums of range spans, a range is never split, and the
record carries the range size the job's ranges showed (`range_events`), from
which the close-out derives a unit's range ids. Ranges of several events in
a fine-grained task need JEDI to cut them; until it does, the production ES
definition refuses a `range_events` above one. Two things
learned on the way: the pilot hands a direct-access queue's input as a
TURL and the ePIC pilot module writes no PoolFileCatalog, so runGen
must be told to take the input as given (`--givenPFN`, added by the
submitter for `--es-direct-input`); and concurrent cold cores must not
share a working directory, since the geometry's file loader builds its
`calibrations/` cache there on the first npsim and three of four
cores died on the race (each core now runs the payload in its own run
directory with the sandbox's files linked in).

**The drain, proven (2026-09-21, task 40124).** Two cores, units of
five, a deadline of 120 s with a 60 s margin over twenty events: the
first job took two units at its start, passed the margin, took no
more, and ended `fg_partial` with ten events; the server set its ten
finished ranges done, cancelled the ten it never took, and JEDI's next
job over the file (attempt 2) held exactly those ten. That job's
units were declined at landing (JLab Rucio refused connections for a
minute; exit 80, nothing started, the cause in the range record) and
the job ended `fg_stumble`; attempt 3 ran the ten and ended
`fg_done`; the task is done. The task's `maxAttempt` bounds the jobs
over a file, so it is the drain's retry budget.

**Both queues, and the record (2026-09-21).** The same submission
closed on `NERSC_Perlmutter_epic_es` (task 40125: one core, the
queue's 128-pilots-per-node shape, a node in 4.5 minutes, twenty
events in four sequential units in 11.7 minutes) and on
`BNL_NPPS_GPU` (task 40126: four cores, four units of about 100 s
each, the job 5.5 minutes). An Event Service task carries none of the
container pre- and post-process steps of an ordinary submission: the
harness runs outside the pilot's container in one step, the
post-process runGen ran after the work directory was gone and every
ES job carried pilot error 1357 though the server finished it, and
the server discards a failed job's metadata, so no job report reached
the record until the steps were dropped. The report now lands
(`metaTable`): the harness's summary under `es`, each unit's record
with its events, wall, outputs and, for a failed unit, the payload's
failed stage and error lines.

Per-range reporting also closes the events-source gap: each completed
range carries its exact event count, entering the measurement store as
a highest-provenance tier (`reported`) in place of today's
byte-size-class inference (CAMPAIGN_DELIVERY.md § The events source).

## Implementation basis: the coprocessor chain

The volunteer-GPU coprocessor workflow (`tools/worker/coprocessor/`,
WORK_UNIT_CONTRACT.md) is working, PanDA-verified code for the node
fan-out this design needs: the payload spawns its worker chain on the
node, the whole chain starting and ending with the job. The site
sees the same batch job and container as today: no services, no ports
beyond localhost, no new infrastructure; harvester submits one
standard mcore worker per allocation and sees output data only.

Under the native Event Service, the harness is the coprocessor chain
with the range transport swapped: the pilot owns server reporting, so
the harness's job is the node-local fan-out and the output path — take
ranges from the pilot, keep N single-core workers fed through the
inbox/outbox contract, hand per-range completions back, and run the
rolling zip merger with its 30-minute closes registered to JLab Rucio
(Design § Package). Two shapes of the pilot/harness boundary are on
the table (Open questions): the harness speaks the pilot's range
channel, which needs the generic executor and yampl, the messaging library
it hands ranges through, at the site; or an ePIC process class on the pilot side speaks the
harness's own contract, so the inbox/outbox contract is the interface
and the pilot needs no yampl.

The streaming reconstruction payload settles the shape of that
contract. EICrecon's managed socket (the fast-processing transformer,
swf-transform) takes an input file, a skip count and an event count
per request and answers with the events processed: the fields of a
range. The coprocessor's unit spec is the file-borne form of the same
request. One payload contract can serve every feeder: a broker slice,
a pilot range, an EJFAT push. Component disposition:

- The harness front end takes ranges from the pilot in the shape
  settled under Open questions (in the role `dispatcher.py` plays for
  the volunteer pool, where it remains in service unchanged); the
  in-node lease/retry of a died worker's range is preserved.
- `worker_agent.py` staging and the inbox/outbox/done contract:
  reused as-is, one work directory per core.
- A new contract executable wraps the simulation payload: consume a
  unit spec of the contract's input form extended with an event range,
  run the payload for that range, write outputs and counts per the
  contract. Specs are opaque to the staging layer; the contract is
  versioned for new source forms without schema change.
- The driver spawns N agent/executable pairs and mediates between
  the pilot's ranges and the unit contract. The per-unit counts and
  timing records and the in-job reference-unit check (a fixed-seed
  physics canary) carry over unchanged.

The new code is a few hundred lines against roughly eight hundred
proven ones; the substantial work is validation at the site.

## What it does not fix

- Genuine node failures (NODE_FAIL, ~2,900 of the 14-day 300s) still
  lose the node's open zip — at most ~30 minutes of one node's output
  under the rolling closes — and the server's range bookkeeping
  recovers the work. Node failure is ~1% of allocations; pre-shipping
  protection beyond the rolling closes is not justified for it.
- The memory-bound half-thread occupancy is a payload property,
  untouched here.

## The packaging trial (2026-09-21)

Four units of five events from task 40126 (per-unit RECO files at
JLab, 2.5-3.6 MB each, 12.5 MB in all) packaged three ways in the
production image and read back by every consumer that matters,
through the JLab door where the reader allows it:

| package | size | to build | podio-dump | ROOT, RDataFrame, TChain | EICrecon | uproot | through the door |
|---|---|---|---|---|---|---|---|
| per-unit files (today) | 12.5 MB, 4 files | nothing | yes | yes | yes | yes | yes |
| stored zip, members read as `file.zip#member` | 12.5 MB | 0.3 s | yes | yes | yes, 5 events from a remote member | no | yes: 676 kB read of a 2.9 MB member |
| `podio-merge-files` | 7.4 MB | 19.7 s, about 5 events/s | yes: runs 4, metadata 1, events 20 | yes | yes | yes | yes |
| `hadd -k` | 10.6 MB | 2.5 s | yes, with 4 `podio_metadata` entries | yes | not tried | yes | yes |

What the numbers say. The zip is free to build and every ROOT-based
reader, EICrecon included, reads a member through the door without
unpacking; its one cost is uproot, which cannot open a member and
which the working groups' analyses use, so the zip would need an
unpack step at the consuming site or a reader change there. A merged
podio file is transparent to every reader and, at five events a
unit, 40 percent smaller than the units it merges: over half of a
five-event file is podio's per-file overhead, which falls to a few
percent at the 200-event units of a 20-minute quantum. The merge is
a Python pass at about five events a second, a background trickle
beside cores that produce one or two events a second between them.
`hadd` is eight times faster but leaves one metadata entry per
input, readable today and a liability with a stricter podio.

**The Package as built (2026-09-21, payload 0.21.0, on Torre's
choice of the merged podio file).** With `ES_CLOSE_S` set
(`--es-close-s` at submission) a unit's run.sh hands its validated
RECO to the harness instead of registering it (`EPICPROD_RECO_HANDOFF`:
the file and a record of its registration terms, the dataset, RSE,
metadata, lifetime and preservation it would have used), and the
harness, every `ES_CLOSE_S` seconds and once more when nothing else is
coming, runs a close in the image (`es/es_close.sh`): the units since
the last close merged by `podio-merge-files` into
`<row>.<PanDA job id>.<close index>.eicrecon.edm4eic.root`, validated
(the merged file's own event count against the units' sum), registered
by the payload's registrar under the units' terms with that count, the
unit files removed. A unit's ranges are reported to the pilot only
when its close stands (registered, or pending on an unreachable
catalog with the file preserved), so a close that fails sends its
events back to the server rather than counting them done; the
deadline's margin must cover the last close. The closes are in the job
report under `es.closes`. Without `ES_CLOSE_S` each unit registers its
own file, as before.

**The unit from the record (2026-09-21).** The unit is the loss
quantum over the configuration's measured seconds per event on the
queue: the monitor reads it from the record
(`/api/panda/seconds-per-event/`: the median of wall over the payload's
own event count across the configuration's finished production jobs on
the queue over 14 days) and the submitter's `--es-quantum-s` divides.
Upsilon3S on NERSC_Perlmutter_epic reads 7.36 s per event over 9,249
jobs (median 736 s for 100 events), so a 20-minute quantum is 163
events; a test queue with no production of its own measures on the
queue whose nodes it runs (`--es-measure-queue`). No measurement, no
submission.

The pilot's cadence sets when a unit can start: it serves one range per
ask from a cache it refills with `corecount` times two ranges per
fetch, a fetch every half minute or so through its communication
manager (job 3556537 on a one-core Perlmutter pilot: forty ranges in
ten minutes), so a job's 326 ranges take over an hour to arrive on a
one-core pilot and a few minutes on an eight-core one. The harness
therefore gathers the ranges in the background and cuts a unit as soon
as its block is whole (payload 0.21.1), rather than after every range
has arrived; the first unit of a one-core job still waits for its
block, which is one more reason for the one-job-per-node worker shape.
The pilot also takes one report per pass of its loop, ten milliseconds
each, and drops what it has not taken when the payload exits: the first
20-minute run (task 40133, two units of 163 events, one close of 326)
had 116 of its 326 reports land and the rest went back to the server
as unprocessed. The harness therefore waits, before it ends, five
seconds plus fifty milliseconds a report for the pilot to take the last
burst (0.21.3).

**The 20-minute quantum and the scale run (2026-09-21 to 22).** On
`NERSC_Perlmutter_epic_es` (task 40136, payload 0.21.3, one core): two
units of 163 events, each 577 s on the node (3.6 s an event, against
the record's 7.4 s a whole job), each closed and registered on its own
(16 s and 12 s), the job `fg_done` with all 326, the task done. On
`BNL_NPPS_GPU` (task 40137, six cores, 250-event units, 3,000 events):
twelve units of 523 to 624 s (median 569 s: 2.28 s an event with the
resident EICrecon, so a 20-minute unit there is about 525 events), two
closes of 1,500 events each in 38 s and 34 s (the merge runs at about
fifty events a second once past its start; the small trial's five a
second was its start), 505 MB and 482 MB registered with their counts,
the dataset's derived total 3,000, the job 31.7 minutes for 3,000
events, every range reported and done. The pilot's fetch pace on a
six-core job put the first six units on their cores within four
seconds of the start.

## Resident simulation with external EVGEN input

`EPICPROD_SWITCH_RESIDENT_SIM=1` together with
`EPICPROD_SWITCH_RESIDENT_EVGEN=1` enables file-fed simulation through the
same per-slot resident npsim service as the particle gun. Both switches
are off by default. The existing staging, reconstruction, rolling closes
and PanDA range accounting are retained.

Before each request, `es/evgen_ranges.py` uses HepMC3 directly to extract
the assigned zero-based positions into a small ASCII HepMC3 file. It
retains complete events, units, topology, attributes, weights and run
information, and verifies a round trip against canonical event hashes.
HepMC3's ROOT tree reader adds the source's generator entries to the run
information again with every event it reads, so the hash takes each
distinct generator entry once (EPICPROD_PAYLOAD.md, Evolution, item 28).
The source reader supports the campaign's HepMC3 ROOT trees and HepMC3
ASCII. The range manifest records source identity, positions and hashes;
the simulation reply retains its summary and event-content hash, and the
range file and manifest are removed once the request completes.

`es/evgen_source.py` opens each prepared file independently. It reuses the
installed DDG4 HepMC3 particle converter and normal primary chain, while
avoiding framework file switching and seeking. A request can therefore
move to an earlier range or another input file without rebuilding the
detector or physics kernel. Original HepMC event numbers become output
event numbers; a second event-number offset is refused. Random streams
use the common resident service's request seed, independently of preceding
requests.

The adapter is attached to the image's existing npsim runner. Creating a
replacement DDSim runner would discard EIC-specific particle-truth
configuration. Processing measurements use the common first/last Geant4
event action, so preprocessing and lazy first-run initialization do not
become green processing time.

`scripts/validate-resident-evgen.py`, run in the campaign image with
`--input <source> --work <new evidence directory>`, checks complete input
content, separated source ranges, seeded replay, one simulation PID,
original output event numbers, and generated truth and every FULL
collection size against normal cold npsim.

On Perlmutter, task 41241 (job 6048343; four slots, 64 events of the 5x130
DIS source in eight-event units, payload 0.25.12) registered all 64 events
in three closes. Each slot ran its two units on one npsim process: kernel
readiness about 39 s, then about 30 s of lazy physics setup before the first
event. Normal 26.07.3 PODIO readback found event IDs 0 to 63 once each and
all 387 collections. `scripts/es-readback.py --evgen --source <file>` also
compares each event with the source event at its position, with HepMC3
reading the source; the saved ID is that event's own number in the source
(EPICPROD_PAYLOAD.md, Event Service input offset). It compares every
final-state species, and the momentum of every final-state particle with no
generator decay among its ancestors. A generator decay is handed to Geant4
as a pre-assigned decay, so its products' momenta follow the parent through
field and material (event 19: a Σ⁺'s neutron and π⁺), through intermediate
states too (a D meson's pion through a status-11 resonance). All 64 events
matched.

At 128 slots a node needs shared reconstruction (EPICPROD_PAYLOAD.md,
Shared resident reconstruction).

## Open questions

- PanDA credit while the job runs: finished ranges are credited at the
  job's final update (The aim), so a preempted job's registered output
  is not credited in PanDA. Where the pilot or the server holds the
  credit until the end, and how to credit as each close lands.
- The worker-shape configuration for one-job-per-allocation
  submission (the harvester and Globus Compute endpoint on the
  site's login node). The 4-hour allocation itself stays: short
  single-node requests backfill well — queue wait is 7 minutes at
  the median — and under event ranges the wall costs only the
  deadline margin.
- Whether the server accepts range-finished updates without attached
  zip records (the update handler reads the zip block conditionally;
  the harness reports ranges bare) — to confirm in the harness smoke
  run.
- The pilot/harness boundary: which side speaks which contract, the
  yampl messaging library the site's pilot lacks, and the pilot defect the
  probe died on (Completeness and accounting, The pilot side). Under
  discussion; the rule is to resolve maximally in house, in the
  payload and the ePIC user module.
- Queue-record hygiene independent of this design: `maxtime` states
  the real ceiling since 2026-09-08 (14400 s), so every duration check
  regains meaning.

## Benefits

- **Stops throwing away finished work.** Today the clock kills 9% of
  the jobs at NERSC — 27,265 jobs in two weeks, about 106,000
  core-hours, roughly a fifth of the core-hours consumed — and every
  event they produced is thrown away. With
  small work units, the clock can only catch the last few minutes of
  work, and even that gets re-run later.
- **Stops paying for idle cores.** Today a core that finishes its
  two-hour job sits idle while the slowest job in the allocation
  runs on; in an allocation that reaches its four-hour limit, that
  can idle half the capacity. With an event stream, every core stays
  busy to the deadline.
- **Keeps the physics unbiased.** The events the clock catches are
  preferentially the slow ones — high multiplicity — and dropping
  them would skew the sample. They are re-run instead.
- **Counts events exactly.** Every completed range reports exactly
  how many events it produced; the delivery bookkeeping stops
  estimating event counts from file sizes.
- **Thirty times fewer files.** About 8 files of ~18 GB per
  allocation instead of ~260 small ones — easier on the catalogs and
  the storage at both ends.
- **No end-of-job pileup.** Merging happens continuously as results
  arrive, so at the deadline there is nothing left to do but close
  and ship the last file — minutes, with no double-size disk spike
  on the node.
- **A node failure costs half an hour, not several hours.** About
  1% of nodes fail, today taking their jobs' completed work with
  them. With results shipped every 30 minutes, a failure loses at
  most half an hour of one node's output, and the affected events
  are re-run automatically.
- **One architecture, used twice.** This is the same work-unit
  design as the volunteer GPU coprocessor — the same contract and
  much of the same code, already proven in PanDA jobs. Building one
  improves the other, and both are facets of the same streaming
  approach.
- **A small build on proven parts.** No new site infrastructure and
  no changes to PanDA or harvester; on the pilot side, the ePIC
  pieces recorded under Completeness and accounting, resolved
  maximally in house. A few hundred new lines on top of working
  coprocessor code, driving established Event Service machinery.

## Next steps

- **0. Completed** — the Event Service probe
  ([task 39057](https://epic-devcloud.org/prod/panda/tasks/39057/),
  2026-08-23) verified the server side live for the epic VO: ES task
  refinement, range creation at job generation, dispatch and start
  on the site within minutes, and range-level cancel and re-issue on
  job failure. On that result the native Event Service was
  selected as the completeness mechanism. The pilot side was not
  exercised there: the jobs died on a pilot defect before any Event
  Service code ran. It was exercised on 2026-09-09 on the test queue
  (Completeness and accounting, First run of the pilot side).
- **0. Completed** — the remaining Event Service verification
  (2026-08-23, source-level): stage-out activities resolve to
  BNL_PROD_DISK_1 with no configuration work and the zip cadence is
  already set (`zip_time_gap`); the one ATLAS-only gap found
  (`zipoutput` registration exists only in the ATLAS adder) does not
  apply under the merge resolution: no PanDA merge, harness-rolled
  zips registered on the payload data path. Details in Completeness
  and accounting.
- **1. Completed** (2026-09-08) — the queue record states `maxtime`
  14400 s, the real allocation ceiling.
- **2.** Arrange the worker-shape change with the site operator:
  one mcore job per allocation, on the existing 4-hour wall. The
  other site facts are recorded: harvester runs on the site login
  node via Globus Compute, the wall request is 4 hours, and queue
  wait is 7 minutes at the median (p90 about 12 hours). The queue
  record needs `jobseed = all` in CRIC (The pilot side): done on the
  Perlmutter test queue `NERSC_Perlmutter_epic_es` (2026-09-10), and
  on the production queue with the worker-shape change. How a pilot
  starts at the site, and the arrangement under which production
  operations controls the pilot on the test queue, are in
  [NERSC_PERLMUTTER.md](NERSC_PERLMUTTER.md).
- **3.** Build the node harness: the pilot-side bridge in the shape
  settled under Open questions, the range-form unit spec, the
  simulation contract executable, the N-pair driver, and the rolling
  zip merger with 30-minute closes
  registered to JLab Rucio; smoke-run as a loopback on a development
  host, the coprocessor pattern, then as Event Service jobs on the
  `BNL_NPPS_GPU` test queue ([NPPS0_TEST_QUEUE.md](NPPS0_TEST_QUEUE.md)),
  where the pilot side, the boundary and the harness are proved
  before any other queue is involved. The smoke run also confirms
  bare range-finished reporting (Open questions).
- **4.** Settle the packaged-output consumer contract with the
  downstream processing step.
- **5.** Run a first task on the queue — a few one-node allocations
  under the Event Service, validated against a reference sample —
  then scale and retire the wave model.

## Related

- [NPPS0_TEST_QUEUE.md](https://github.com/BNLNPPS/swf-epicprod/blob/main/docs/NPPS0_TEST_QUEUE.md)
  — the test queue where the pilot side of this design runs first:
  the canary pilot, the Event Service path, the boundary, the harness.
- [WORK_UNIT_CONTRACT.md](https://github.com/BNLNPPS/swf-epicprod/blob/main/docs/WORK_UNIT_CONTRACT.md)
  and
  [VOLUNTEER_GPU_PLAN.md](https://github.com/BNLNPPS/swf-epicprod/blob/main/docs/VOLUNTEER_GPU_PLAN.md)
  — the coprocessor work-unit loop this design adapts: an executable
  may exit cleanly at any unit boundary, and an unfinished unit is
  simply reprocessed. Code:
  [tools/worker/coprocessor/](https://github.com/BNLNPPS/swf-epicprod/tree/main/tools/worker/coprocessor).
- [EPICPROD_EVGEN_INPUTS.md](https://github.com/BNLNPPS/swf-epicprod/blob/main/docs/EPICPROD_EVGEN_INPUTS.md)
  — the EVGEN inputs production consumes, and the definitions cost
  model.
- [EPICPROD_DATA_LINEAGE.md](https://github.com/BNLNPPS/swf-epicprod/blob/main/docs/EPICPROD_DATA_LINEAGE.md)
  — the produced-output coverage machinery; the basis of the
  considered coverage-layer alternative.
- [CAMPAIGN_DELIVERY.md](https://github.com/BNLNPPS/swf-epicprod/blob/main/docs/CAMPAIGN_DELIVERY.md)
  — the delivered-data record and the events source that per-range
  reporting feeds.
- [JEDI_INTEGRATION.md](https://github.com/BNLNPPS/swf-epicprod/blob/main/docs/JEDI_INTEGRATION.md)
  — submission design; payload-side data handling.
- [PANDA_ANCILLARY_AUDIT.md](https://github.com/BNLNPPS/swf-epicprod/blob/main/docs/PANDA_ANCILLARY_AUDIT.md)
  — the Event Service's integration status for the epic VO.
- [swf-transform](https://github.com/BNLNPPS/swf-transform)
  — the fast-processing transformer and the EICrecon managed-socket
  payload interface, the reconstruction form of the unit contract;
  described in the WFMS documentation under Streaming Reconstruction
  Integration.
