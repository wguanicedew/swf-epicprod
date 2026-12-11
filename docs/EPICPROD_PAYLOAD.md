# The epicprod payload

## Principle

epicprod implements the in-job path end to end: the runner PanDA executes,
the payload it runs, the handling of what the payload produces, and
the registration of that output in the catalog of record. PanDA
carries the job. The campaign container supplies the software stack:
detector descriptions, npsim, eicrecon, ROOT, the background merger,
the Rucio client. The submission sandbox carries the runner and the
payload. The container image supplies no scripts the job runs.

The starting point is a clone of the production team's payload,
`run.sh` and its helpers from `eic/simulation_campaign_hepmc3`, taken
into this tree as it stands and evolved here rather than as patches
to the external repository: the payload is core epicprod function and
will change substantially, beginning with the registration step
(RUCIO_REGISTRATION_CONTRACT.md, RUCIO_RESILIENCE.md) and the payload
reporting continuous production depends on (CONTINUOUS_PRODUCTION.md
§ Payload metrics).

## The path

The client-API EVGEN submission (JEDI_INTEGRATION.md § Client-API
EVGEN submission) ships a sandbox holding the manifest, an
`environment-<csv>.sh`, the JLab `eicprod` proxy, staged background
files, the in-job dispatcher `evgen_job_dispatcher.py`, and, since
stage 0 (2026-09-06), the epicprod payload as `payload/`. The
dispatcher reads its manifest row and hands it to `payload/run.sh` in
the sandbox, with the row's start as `EPICPROD_SKIP_EVENTS` when the row
carries one (JEDI_INTEGRATION.md § Components); the container's own copy of the production team's
scripts at `/opt/campaigns/hepmc3/scripts/` is no longer referenced.
The stages of run.sh, as cloned:

| Stage | What run.sh does | Depends on |
|---|---|---|
| Environment | sources `environment*.sh` from the working directory by glob; prints host, site, disk, condor ads | the sandbox env file |
| Software | sources the detector setup for `DETECTOR_VERSION`; sets `RUCIO_CONFIG` to its own `rucio.cfg`, account `eicprod` | the container |
| Landing | `landing_check.py`: a TLS handshake with the Rucio server named in `rucio.cfg` and a TCP connect to the input door, each with a short timeout and one retry, the node guard's published exclusion fetched once (this node listed by a live document in force), and the write door when the job's outputs have no other way home (`xrdfs stat`, then the date on the certificate the door serves), and a storage token from the PanDA server at the door the outputs go to (item 30); a definite negative exits 80 in seconds with the reason in the stage log and the report, an expired write-door certificate exits 86, a token the server refuses twice exits 90, doubt proceeds | `RUCIO_CONFIG`, `XRDRURL`, `NODE_EXCLUSION_URL`, `LANDING_WRITE_DOOR`, `LANDING_TOKEN_DOOR`, `LANDING_TOKEN_PATH` |
| Geometry | resolves the detector compact file for the beams, `<config>_<e>x<p>.xml`, or for the stand-in beams `DETECTOR_BEAMS` names when the image has no geometry for the physics beams; a missing file exits 83 in seconds, before any generation or simulation | the container, `EBEAM`, `PBEAM`, `DETECTOR_BEAMS` |
| Input | stats a `hepmc3.tree.root` input at the JLab door (`xrdfs stat`, twice; the door's "no such file" exits 85 in seconds, any other answer proceeds) and streams it, or, unless `EPICPROD_SWITCH_INPUT_COPY=0`, copies the job's own events to its disk first (item 29); copies other inputs (a hand-written steering file) with `xrdcp` into the job scratch and hands npsim the copy (0.25.34; from 0.25.8, 2026-10-25, to 0.25.33 npsim was given the row's relative path and found no file) | `XRDRURL`, `XRDRBASE` |
| Background | merges signal and background with the merger `BG_MERGER` selects (`SignalBackgroundMerger` by default, TimeFrameBuilder on request) from `BG_FILES`, rate-scaled skips and a seed mixed from the input name, then checks the merged file holds the frames asked for (see Background merging) | the container, staged `BG_FILES` |
| Simulation | `npsim` under `prmon`, seeded per chunk | the container |
| Reconstruction | `eicrecon` under `prmon` | the container |
| Metadata | `parse_podio_metadata.py` reads geometry, beams and gun parameters from the FULL file; the software release from `eic-info` | PyROOT |
| Logs | tars the stage logs and prmon outputs; uploads with `register_to_rucio.py --noregister` when `COPYLOG`, to `LOG_RSE` and on failure to the output store. Every path through the block records a stage outcome — started, uploaded, fell back, failed, copied by xrootd, or skipped by configuration — so a successful upload is distinguishable from a block that never ran, and a job killed mid-upload reports the stage as unfinished rather than not at all | a PanDA token, else the proxy (item 22) |
| Outputs | validates each output (`validate_rootfile.py`, exit 65 on failure); uploads each into its dataset, created at submission with its rule and metadata, and attaches it with its event count through `register_to_rucio.py` (exit 78 on failure), reporting whether the dataset's metadata agrees with what the job read from its file | a PanDA token, else the proxy (item 22); JLab Rucio |
| Condor branches | bearer-token discovery under `_CONDOR_CREDS`, `xrdcp` fallbacks when Rucio is off, `.job.ad` and `.machine.ad` dumps | the condor path |

Consequences of this split:

- As cloned, no produced FULL or RECO file carried an `events` count,
  so no dataset total could be derived
  (RUCIO_REGISTRATION_CONTRACT.md). Evolution item 1 writes it.
- Registration failure fails the job at its last step, after the
  payload work is done: the 2026-08-31 loss of 4,400 finished
  Perlmutter jobs (RUCIO_RESILIENCE.md). The measures planned there
  need the registration step implemented in this tree.
- As cloned, the payload report was the pilot's lift of
  `jobReport.json` (`write_job_report` in the dispatcher) with the
  exit code and message only; events processed, stage timings and
  CPU, the basis for scouts and honest efficiency, were not reported.
  The payload report below carries them.
- As cloned, the payload's behavior was bound to the image build: a
  change needed a container rebuild, and a task's payload version was
  recorded nowhere epicprod reads. The payload now ships in the
  submission sandbox from the release, and its version is on the job
  report and the task's association row.

## The payload package

The payload lives in this repository inside the package, as
`swf_epicprod/payload/`: `run.sh`, `register_to_rucio.py`,
`validate_rootfile.py`, `parse_podio_metadata.py`, `shared_utils.py`,
`rucio.cfg`, `check_output.py`, `count_events.py`,
`payload_report.py`, the merger adapters under `mergers/`, with a `VERSION` file naming the payload version
and the upstream commit it was cloned from. Package
data, so the deploy's non-editable freeze of swf-epicprod carries it
and the submit doer finds it in the interpreter it runs under; the doer
copies the directory whole into the sandbox as `payload/`, from the
release, the way the canary probe ships its kit (`site-canary`
`probe_kit/build-sandbox.sh`): a submission carries a committed payload
version rather than a working tree. The dispatcher's entry point is
`payload/run.sh` in the sandbox; the container path is not referenced.
The payload version is written into `jobReport.json` on every job and
recorded on the task's `PandaTasks` row (`metadata.payload_version`),
so every job and task states what payload ran it.

### Stage 0: the clone

The first commit is a byte-identical copy of the six files from
`eic/simulation_campaign_hepmc3` at commit 3244c0a, with one change,
the dispatcher's entry point (2026-09-06). Acceptance: one manifest row
run through the container's payload and through the sandbox payload on
the same queue produces FULL and RECO files that agree in event count,
podio metadata and validation, and identical registration records
apart from the DID try namespace. This is the canary payload run of
the submission ladder (CONTINUOUS_PRODUCTION.md § The submission
ladder, rung 2) applied to the payload itself; it is the gate before
the payload serves a campaign task. It runs as a **payload canary** on
the canary page (site-canary IMPLEMENTATION.md § Payload canaries): the
production payload on one manifest row of a PCS task, as a canary task
on a chosen queue, with a checklist verdict read from the payload's
report. The payload's canary settings, set by the dispatcher's
payload-canary mode and never in production: `CANARY_OUTPUT_DATASET`
points both output directories at one flat dataset under `epic:/TEST/`
and turns the JLab log upload off; `CANARY_LIFETIME_S` puts a lifetime
on the rule and the DIDs it registers, so the dataset removes itself;
`PAYLOAD_STAGES_LOG` names the stage log. The stage log, one line per
stage start, end and failure, is written on every run and is the first
piece of payload reporting (evolution item 3).

### The payload report

Every run of `run.sh` leaves `payload-report.json` in the working
directory (`PAYLOAD_REPORT`), written from an EXIT trap so a report
exists on every exit path with the stages reached. It carries the
payload version and exit code; the events requested by the manifest
row and the events simulated and reconstructed, each the `events` tree
entry count of the output file; per stage, the outcome and the wall
time between its start and end lines in the stage log; per stage, what
prmon measured; the output files with their sizes and counts; and the
registration outcome with the DIDs registered.

Every stage that runs a program runs under its own prmon, through the
`monitor` function, which names the output for the stage. prmon exits
with the exit code of the program it watches, so wrapping a stage
leaves its failure handling unchanged, and a worker without prmon runs
the program unwatched. The pilot measures the job as a whole with a
prmon of its own, attached to the payload's process tree, and reports
memory, CPU, disk and a memory-growth fit into the PanDA job record;
what it cannot do is attribute any of it to a stage, since it sees one
process tree and no stage boundaries. The payload's per-stage
measurement is the complement, not a duplicate: from each stage's
summary come wall time, user and system CPU, the CPU efficiency they
imply, peak resident, proportional and virtual memory, and bytes read
and written; from each stage's time series come the sample count and
span, the least-squares growth rate of the stage's memory, its
starting value and peak, and how well a straight line fits — the same
shape the pilot computes for the job, per stage, so a leak is
attributed to the stage that leaks. Stages are discovered in the
report from the prmon output present, so a newly wrapped stage in
`run.sh` reports without a reporting change.

The event counts ride opens the payload already performs where it can:
the reconstructed count comes from the ROOT open the RECO validation
holds (`validate_rootfile.py --events-file`). The simulated count is
taken separately after simulation (`count_events.py`), which is what
makes it available when the FULL output is not copied. Either count
costs the same whatever the file holds, since it reads the tree header
and no event data. The stage log gains an `events` line after simulation and
after reconstruction, and a `metadata` stage around the podio metadata
extraction. The dispatcher carries the report into `jobReport.json`
under `payload`, with the reconstructed count as `nEvents`, on
production and canary jobs alike; the pilot ships `jobReport.json` as
job metadata, which the server keeps for finished jobs. The canary
verdict's events check reads the reconstructed count.

**Scratch disk.** Unless `EPICPROD_SWITCH_SCRATCH_PEAK=0`, the stage
marker measures the scratch (`TMPDIR`, the batch system's job scratch
where it has one) at every stage start and end, into
`payload-scratch.log`: its size (`du -skx`) and its file count, the
inodes it holds (`du -sx --inodes`), since a site can run out of
inodes before bytes (GREX did in October 2026). The payload's files
only grow until the closeout, so the largest samples are its peaks: on
a simulation-and-reconstruction job, the FULL and RECO files together
at the end of reconstruction. The report carries them as `scratch`
(the peak in KB with the stage and time it was measured at, each
stage's largest, the peak file count and its stage, the sample count),
which reaches the job's metadata for finished jobs. The job metrics do
not carry them: the pilot takes at most ten payload metrics in 200
characters, which the stage trail nearly fills. The direct pilot
reads the same scratch log and reports its peaks in the job metrics
(`scratchPeakMB`, `scratchPeakFiles`) for every job; it starts no process
of its own to measure the scratch. Until 2026-11-11 it ran a shell loop in
every job that walked the scratch twice a minute, about 480 processes an
hour per job. A `du` that fails or
runs over a minute leaves its line out and never marks a stage. On
OSG, HTCondor's own peak (`DiskUsage` in the job's terminate event) is
the cross-check. The peak is what a task's disk request is to be set
from: its bytes per event times its events per job.

**Cleaning up after each job.** A pilot runs several jobs in one batch
job, and a GREX allocation runs eight pilots in one Slurm scratch; the
batch system clears its scratch only when the batch job ends. The
payload removed only a scratch it made itself, so on OSG and GREX each
job's FULL and RECO files stayed for the rest of the batch job: on
2026-10-24 an OSG pilot's peak disk was 2.1 GB after one job and 4.1 GB
after two (226 pilots), no pilot ran a third job in a 4.5 GB slot, and
on GREX the leftovers of up to eight pilots shared one scratch. Unless
`EPICPROD_SWITCH_OWN_SCRATCH=0`, the payload works in
`epicprod-payload-<pid>` under the batch scratch and removes it at exit,
after the report has read it (`EPICPROD_KEEP_TMPDIR=1` keeps it, as for
a scratch of its own). The stage, report and scratch logs are in the job
working directory and stay.

### Reporting from a job that fails

Simulation and reconstruction run through `fatal_watch.py` outside their
prmon process. An explicit SIGABRT, SIGBUS, SIGFPE or SIGSEGV message in
the stage log is saved as `*.fatal.json`, including its stage and log tail,
and immediately copied into the payload report and pilot digest. Geometry
warnings and event-abort messages alone do not qualify.

After a fatal signal, fresh prmon samples must show unchanged user/system
CPU and file-I/O counters for 120 seconds before the watchdog terminates
the stage. Missing or stale samples reset this interval. Before termination
it records the counters and bounded process identities and wait states;
it then sends TERM to its own stage process group, allows ten seconds,
and sends KILL to remaining members. The supervisor returns 128 plus the
observed signal so the existing crash trap captures and reports the failure.
This is a supervisor exit; the report separately records the observed
signal and the watchdog intervention. Ordinary idle stages are unaffected.

The report's `fatal` object survives subsequent stage-report rewrites.
The digest carries `payloadFatalSignal`, `payloadFatalStage`, and, after
watchdog termination, `payloadFatalStalled=1`, independently of `payloadExit`.
The existing capped report sender carries the final report; the watchdog
adds no network writes or additional reporting loop.

A job that fails reports none of this. The PanDA server keeps job
metadata for finished jobs only. Over the thirty days to 2026-09-06,
363,621 failed jobs carried metadata not once, and the log tarball is
no fallback, its dataset being marked failed for every one of them. The
jobs whose account is most wanted are the jobs whose account is
discarded.

What the server does keep, whatever state a job ends in, is the job
metrics string, and the pilot rebuilds and sends it on every heartbeat:
over the same thirty days it was present on 209,575 of those failed
jobs, and on 33,245 of the 45,821 killed with their worker. In the
quieter last seven days of that window it was present on 10,883 of
10,932, so the shortfall is concentrated in the storms, where a job can
die before it sends anything at all. So the payload
refreshes its report as each stage starts and as it ends, and declares
in it a compact digest: the stage reached and its outcome, the trail of stages behind
it, the events done, the registration state, the payload version, and
the exit code once there is one. The pilot's ePIC plugin appends the
digest to the job metrics it sends. Both files are written atomically,
since the pilot reads them while the job runs.

The heartbeat is 1800 seconds, so this channel's resolution is half an
hour and the payload's refresh does not accumulate: each rewrite
replaces the last, and a heartbeat carries the state at that moment,
not the transitions since the previous one. That is why the digest
carries the trail rather than the current stage alone — a job of
ordinary length speaks once or twice in its life, and a single message
has to say the whole path. A job that dies inside its first heartbeat
period still says nothing.

The refresh at a stage's start is what accounts for a job killed inside
a long stage: the pilot's kill at the wall leaves the payload no exit
path, so the last refresh is the record, and it names the stage in
progress as `unfinished` with its start time and what it set out to do
(the simulation start line carries the events requested). Without it a
job killed mid-simulation reported only the stages before, and where it
had died was not to be seen (task 39623, 2026-09-10).

The digest is small by design and is not the report. The whole report
reaches the production system by the job writing it to object storage
as it runs, which is [JOB_REPORTING.md](JOB_REPORTING.md): every stage
end, under a hard per-job cap, from every site class ePIC runs on.

Two consumers remain to be connected: the task page, and the scout
gate. The job page reads the report today.

### The job digest

PanDA keeps 500 characters of a job's metrics and drops the rest, and
the pilot's own keys share them with the digest. With long names a
GREX job's metrics ran past the limit after the registration field, so
its payload version, threads and exit code were lost; 3.7% of the jobs
of 2026-10-27 were at 480 characters or more. One table,
`swf_epicprod/payload/metric_keys.py`, names every field the payload
and the direct pilot write, its short name and the long name written
before, and every reader goes through it, taking the short name first
and the long one where a job carries that.

Under `EPICPROD_SWITCH_SHORT_METRICS=1` (payload 0.25.35) the digest
writes the short names (`pStage`, `pStat`, `pTrail`, `pReg`, `pVer`,
`pThr`, `pExit`, `pSig`, `pSigStage`, `pStalled`) and no longer repeats
the event count, which is the pilot's own `nEvents`. The direct pilot
writes its disk readings under short names (`dT`, `ceFree`, `scFree`,
`scPeakMB` and the rest) and leaves out the pilot directory's readings
where that directory is on the scratch's filesystem, since they were
the scratch's twice (GREX runtime `native-grex-shortnames-fabf634`,
NATIVE_PILOT_CANARY.md). A GREX canary job's metrics went from 489
characters, cut after `pReg`, to 381 with every field kept (canaries
42000 and 42002, 2026-11-16).

Under the same switch (payload 0.25.36) the report carries `logs`, the
size of each stage's full log (`<task>.<program>.log`; the prmon series
are left out) and their total, and the digest carries the total in MB,
rounded up, as `pLogMB`. It is the measure behind the Hilog kind of the
crash catalog (SEGFAULT_DIAGNOSIS.md, Hilog); the pilot's log tarball
cannot give it, as the pilot keeps the last 1000 lines of each stage.
Canary task 42003 (2026-11-16) carried `pLogMB=1` in 391 characters,
its report 238 KB of stage logs for 100 events.

Since payload 0.25.37 the switch is on by default; `=0` turns it off.
Its one reading is `metric_keys.short_names_on()`.

## Exit codes

The payload says how it failed through its exit code, which PanDA
stores on every failed job as `transexitcode`. That makes the code a
population-wide channel: a failure mode is countable across a whole
task or site without reading a single log, and it is one of the
evidence grades used to correct unreliable pilot labels
([ERROR_ATTRIBUTION.md](https://github.com/BNLNPPS/swf-monitor/blob/main/docs/ERROR_ATTRIBUTION.md)).
Every distinct failure path in the payload has a code here, and a new
path adds one rather than exiting 1.

| Code | Meaning |
|---|---|
| 0 | The work completed, or an earlier attempt of this job had already delivered its output and this one had nothing to do, or the output was produced and uploaded and its registration is pending because the catalog could not be reached. |
| 65 | An output file failed ROOT validation and was not uploaded. |
| 66 | The podio metadata was not produced as JSON, so nothing could be registered with it. |
| 78 | Registration in the catalog of record failed after the output was produced. |
| 79 | The output name is held by a failed earlier attempt of this job and cannot be regenerated under it; the residual rerun as a new try is the route. |
| 80 | The landing was declined: the Rucio server or the input door could not be reached from this worker, twice, or the node guard's published exclusion lists this node (a live document in force), in the payload's first seconds, so no work was started. The reason is in the stage log and the report; PanDA's retry sends the job elsewhere. |
| 82 | Event generation failed (internal EVGEN, EPICPROD_INTERNAL_EVGEN.md): the steering could not be composed, the driver did not build or run, the afterburner did not build from the shipped source, or the afterburner refused the beams. Nothing downstream ran; the step that refused is the last ERROR line of the evgen stage log. |
| 128+N | The stage's program died on signal N (134 SIGABRT, 135 SIGBUS, 136 SIGFPE, 139 SIGSEGV); the stage log names the stage. The payload does not map these to its own codes, so the signal number survives; the crash trap puts the last 200 lines of the failing stage's log into the report's note and runs the log upload before exiting (SEGFAULT_DIAGNOSIS.md). |
| 83 | No detector geometry for the beams: the image has no compact file for the physics tag's beam energies (or for the stand-in `DETECTOR_BEAMS` names), so no work was started. The image's ep geometries are 5x41, 5x100, 9x100, 9x130, 9x250, 9x275, 10x100, 10x130, 10x250, 10x275 and 18x275 (26.07.1); a trial at another pair declares a stand-in through the configuration's `detector_beams`. |
| 86 | The write door this job's outputs must pass serves a certificate that has already expired, so the door will refuse every session the production client opens and the job has nowhere to deliver. Read in the payload's first seconds, so no work was started. Unlike 80, no other worker escapes this: PanDA's retry runs the job again, in seconds, until the door's certificate is replaced. Also: the background merger `BG_MERGER` names is unknown or its program is not in the image, so no merge ran; the background stage's reason and the report's note name which. |
| 87 | The background merge exited without error but the merged file does not hold the frames the job asked for, or cannot be read, so simulation was not started. The stage reason gives the count found. |
| 85 | The input is not at the door: `xrdfs stat` of the streamed `hepmc3.tree.root` input was answered "no such file or directory" twice, ten seconds apart, so no work was started. The door's answer is in the stage log and the report; PanDA's retry runs the job again. A stat that gets no answer (a timeout, an unreachable door) proceeds. |
| 88 | The door refused the streamed input when npsim opened it, after the input stage had found it there, and npsim died on the failed open (ROOT's `TNetXNGFile::Open` server error in the simulation log, then a signal). The door's line is in the report's note; PanDA's retry runs the job again. On since payload 0.24.17; `EPICPROD_SWITCH_INPUT_REFUSAL=0` turns it off, and such a job then exits with the signal's status (139) and lands in the crash catalog, as before (SEGFAULT_DIAGNOSIS.md, findings f-13, f-16, f-17). |

| 89 | The job's own input events could not be copied from the door to its disk in three attempts (item 29), so no work was started. The last failure is in the report's note and the input log; PanDA's retry runs the job again. |
| 90 | The PanDA server refused the storage token the job's outputs will need, twice, 10 s apart, at the landing (item 30), so no work was started. The server mints the token through CILogon, so the refusal is the same for every worker. |
| 91 | The output was produced, its registration failed, and the PanDA server refused the stash's storage token as well (item 30): CILogon's refusal at upload. Exit 78 before payload 0.25.47, and with `EPICPROD_SWITCH_LANDING_TOKEN=0`. |

Codes 65, 78 and 79 also appear in the run script's stage log and in
the payload report, so a job that dies before its report is sent is
still classified by its code alone.

The delivered-output check before any work is authoritative rather than
existential: it carries the event count the job is to produce, and asks
about both produced outputs where both are registered. A registered
replica whose recorded count is absent or different is not this job's
delivered output, so the work goes ahead and the registration diverts
(see below). A job has nothing to do only when everything it would
deliver is already delivered.

Registration adopts or diverts, and never discards validated data. An
available replica under the owed name carrying the same event count is
the same work: the job adopts it and exits success. One carrying
different content is a genuine clash, and the file registers under a
derived name — the original name with the attempt's own mark, the
PanDA job id before the level suffix,
`<name>.p<pandaid>.eicrecon.edm4eic.root` — with the
divergence left for content validation and a person, rather than the
job throwing away physics to protect a naming rule. A diverted
registration is recorded as the registration stage's outcome with the
name it actually used, so the production record carries a diverted row
rather than a delivered one.

78 now means what it says and no more: the catalog answered, and the
output is not registered. When the catalog cannot be reached at all —
neither to register the output nor to say whether it is already there —
`register_to_rucio.py` exits 81 and `run.sh` records the registration
stage as **pending** with the DID, and the job exits on its physics.
81 is a code between those two files and never becomes a job's exit
code; the pending outcome travels in the payload report, where the
registrar reads it (docs/RUCIO_RESILIENCE.md, Measure 2). A job whose
registration is pending has its bytes at the RSE and its record
unconfirmed, which is a bookkeeping task rather than lost work.

The output dataset exists before the task is submitted
(RUCIO_REGISTRATION_CONTRACT.md § 2): `register_to_rucio.py` asks the
catalog for it before any bytes move, and a dataset that is not there
is exit 84 to `run.sh`, which records the registration failed and
exits 78 without stashing, since the submission path, not the catalog,
is what failed. After a registration the script compares the dataset's
declared metadata with the metadata the job read from its own file and
writes the comparison for the payload report
(`registration.metadata`: per dataset the keys that agree, differ and
are absent); a difference is reported, never a failure.

## Background merging

The background stage runs one of two mergers, chosen by `BG_MERGER` in
the job environment: `hepmcmerger`, SignalBackgroundMerger
(`eic/HEPMC_Merger`), the default, or `timeframebuilder`,
`timeframe_builder` (`eic/TimeframeBuilder`). `run.sh` keeps everything
the two share: reading `BG_FILES`, the rate-scaled and seed-driven
background skips, the signal skip, the status offsets and the stable
and decay status lists handed to npsim, the output path, the stage
records and the prmon and fatal-signal watch. It passes the chosen
adapter, `mergers/<BG_MERGER>.sh`, one normalized argument set: seed,
frame count, integration window, output, and for the signal and each
background its file, frequency in kHz, skip and status offset. The
adapter translates that set to its program's command line and replaces
itself with the program, so the program's exit status, a signal exit
included, is the stage's. Both write the merged HepMC3 file npsim reads
with its skip reset to zero, and the prmon label is the merger's name,
reported under the `background` stage either way.

The `hepmcmerger` adapter gives SignalBackgroundMerger the command
`run.sh` built inline through payload 0.23.1, argument for argument.
The `timeframebuilder` adapter maps frequencies from kHz to events per
ns (factor 1e-6); a signal frequency of 0 to a static signal source of
one event per frame, a positive one to a frequency-driven signal
source; the signal's skip and status offset, with its weight kept; and
each background to a source `bgN` with its file, frequency, skip and
status offset, repeating at end of file, which the seed-driven skips
rely on. SignalBackgroundMerger reads a background frequency of 0 or
less as a weighted source sampled by event weight; TimeFrameBuilder has
no such mode, and the adapter refuses the background rather than place
no events from it.

Before simulation, the merged file's `hepmc3_tree` entry count must
equal the frames asked for (`count_events.py --tree hepmc3_tree`);
otherwise the stage fails with exit 87. A merger can stop short and
still exit 0, as TimeFrameBuilder does when a source without repeat
runs out.

TimeFrameBuilder is opt-in for validation only. A payload canary
selects it with `submit-evgen-task.py --canary-bg-merger
timeframebuilder` (swf-monitor), which rides into the job environment;
no production configuration sets `BG_MERGER`. It is not used for a
campaign until an image carries a build with HepMC3 support and the
fixes the source reading at `53da5be` calls for (the event index
advanced twice per event, end of file reopening the same file, skips
larger than a file handled by recursive reopening, and exit 0 on a
short output), and its output has been compared with
SignalBackgroundMerger's under criteria agreed with production
coordination.

## Evolution

In order, each a committed step on the clone:

0. **The delivered-output check** (2026-09-06, the first change the
   clone carries). Before any work, `run.sh` asks the catalog about
   this job's RECO output name (`check_output.py`, one replica read
   with the job's credential). Registered with an available replica:
   an earlier attempt of this job delivered it, and the job exits
   success in seconds. Registered with no available replica: a failed
   earlier attempt holds the name, which cannot be regenerated under
   it, and the job exits 79 in seconds; the residual rerun as a new
   try is the route. Not registered: proceed. At registration, a DID
   already registered with an available replica is likewise delivery,
   not failure. Why: a job whose payload uploads and registers, then
   dies with its batch slot, is counted failed by PanDA and retried;
   each retry re-runs the simulation and fails at registration on the
   existing DID, because the output is not bit-reproducible. Task
   39054 lost 6,400 retries this way, thousands of Perlmutter node
   hours, for a dataset that was already complete.
1. **Event counts at registration** (2026-09-06). After a successful
   upload, `register_to_rucio.py --events` writes the output's
   `events` tree entry count to its file DID and reads the dataset's
   derived total back, held to the sum of its files. A count that
   cannot be read, written or verified is reported by name and the
   upload stands. This closes the contract's open row.
2. **Registration resilience** (RUCIO_RESILIENCE.md). Measure 1: a
   randomized delay before registration and one attempt with backoff
   and jitter. Measure 2: the job uploads, makes one attempt, records
   a pending registration in `jobReport.json` on failure and exits
   success on good physics plus completed upload; an ops-agent
   registrar completes pending registrations in batches at bounded
   concurrency; the BNL interim stash when the upload path itself
   fails (RUCIO_FAILOVER_STASH.md). A registration failure then costs
   no completed compute. Measure 1's payload half landed last
   (2026-09-13, payload 0.15.0): one random wait of up to
   `REGISTRATION_STAGGER_MAX_S` seconds (default 180) before the job's
   first registration; 0 disables it.
3. **Payload reporting** (2026-09-06, the payload report above).
   `jobReport.json` carries the payload's report: events requested and
   produced, every stage's outcome and wall time, every stage's prmon
   summary and memory trend, output sizes, the registration outcome,
   the payload version; any pending registration joins it with item 2.
   The pilot lifts it into the job record (pilot 3.14.1.31 and later).
   The job record's own event count is set from the report by a change
   to the pilot's ePIC plugin, without which no ePIC job records
   events at all. The job and task pages read the report; the scout
   gate follows.
4. **The landing check** (2026-09-07, payload 0.4.0). Before any
   work, `landing_check.py` asks whether this worker can reach the
   Rucio server named in `rucio.cfg` (a TLS handshake) and the input
   door (a TCP connect), each with a 15 s timeout and one retry after
   10 s. Both reachable: the `landing` stage is ok and the run
   proceeds. Either unreachable twice: the stage records the reason,
   the report carries it as its note, and the payload exits 80 having
   started nothing. A check that cannot be formed proceeds, since
   doubt proceeds and a definite negative is the only thing that
   declines. Why: trial 39305's job 2721306 at BNL_OSG_PanDA_1 ran the
   whole simulation and reconstruction, then spent ten minutes on each
   log upload and 3,015 s on registration before a TLS handshake to
   rucio-server.jlab.org timed out, and delivered nothing. The same
   endpoint answered from pandaserver02 and from AWS in under 0.2 s,
   so the worker's own egress was the problem, and it was already the
   problem in the job's first second. The exit code makes declines
   countable per queue from the PanDA record alone; the ePIC queues
   page shows them (swf-monitor, ePIC Compute Queues, Declined).
5. **PanDA-only shape.** The condor branches go: the bearer-token
   discovery, the `xrdcp` fallbacks, the ad dumps. The environment is
   the one file the doer writes, read by name; exits carry reasons in
   the report; the software stack is the only thing taken from the
   container.
6. **Inputs.** Streaming from the JLab door stays. Rucio-resident
   input by DID (JEDI_INTEGRATION.md § Payload-staged external EVGEN)
   follows once the EVGEN registration coverage is complete.
7. **Internal EVGEN stage** as a payload stage ahead of the input
   stage (EPICPROD_INTERNAL_EVGEN.md): the generator in the campaign
   image writes the sample the job then simulates, at the path an
   external sample would have had, so nothing downstream changes.
8. **Output datasets created at submission** (2026-09-14, payload
   0.16.0; RUCIO_REGISTRATION_CONTRACT.md § 2). The submission doer
   creates each output dataset with its rule and metadata before the
   task is submitted; `register_to_rucio.py` uploads and attaches the
   file, passing no dataset metadata and no lifetime, and a missing
   dataset is a registration failure. The metadata stage stays: the
   job compares what it reads from its own output file with the
   dataset's metadata and reports a difference in the stage log and
   the payload report, never as a failure.
9. **The input at the door** (2026-09-16, payload 0.17.0). Before a
   streamed `hepmc3.tree.root` input is handed to npsim, the input
   stage stats it at the door (`xrdfs stat`, a 30 s timeout, one retry
   after 10 s). The door's "no such file or directory" twice is a
   definite negative: the stage records the door's answer, the report
   carries it as its note, and the payload exits 85 having started
   nothing. Any other answer proceeds, since doubt proceeds and the
   landing check has spoken for reachability. Why: task 39973
   (2026-09-15) lost 443 jobs in three and a half minutes when the door
   answered "no such file" for its input; nothing in the job had
   touched the file before npsim opened it six minutes in, and npsim
   dies on SIGSEGV on the open it is refused (segfault finding f-13).
   The stat makes the same condition a ten-second input error with its
   own exit code, countable per task and per queue from the PanDA
   record.
10. **The node guard's exclusion at the landing** (2026-09-16, payload
    0.18.0; site-canary docs/NODE_GUARD.md, Actuation). The landing
    check fetches the exclusion document the guard publishes on the
    devcloud bucket's public pilot prefix
    (`https://epic-devcloud-stageout.s3.us-east-1.amazonaws.com/pilot/node-exclusion.json`,
    `NODE_EXCLUSION_URL`), once, with a 10 s timeout. This worker is
    excluded when the document is live, inside its validity
    (`valid_until`, twenty minutes from the cycle that wrote it), and
    lists this host on this queue: the full name, or the bare name when
    the record holds a bare name, and the queue from `PILOT_SITENAME`
    when the pilot's environment reaches the payload. Excluded: exit 80
    with the node, queue, reason and the time of the trip in the stage
    log and the report, so PanDA's retry lands elsewhere. A shadow
    document is read and reported ("would decline") and never
    declines; a document that cannot be fetched or read proceeds. The
    cost of a decline is one attempt; the guard's expiry bounds it.
11. **The registrar's exit reaches its handling** (2026-09-16, payload
    0.18.1). Since 0.4.2 the three registration calls were bare
    commands under the script's ERR trap, so a registrar that exited
    nonzero ended the job with that raw code, 1 or 81, before the
    pending, stash and 78 paths of item 2 could run: the paths were
    dead. Task 39994 showed it, 113 jobs with 100 events simulated,
    reconstructed and validated thrown away at registration while the
    JLab catalog faltered under three 50,000-job tasks. The calls now
    run in an `if`, the exit code reaches `REG_RC`, and the handling
    is live: 81 records the registration pending and the job exits on
    its physics, other failures stash the output at BNL, 78 only when
    the stash refuses too.
12. **Preserve first** (2026-09-18, payload 0.19.0). Item 11 made the
    registration failure survivable and left a hole the day proved:
    the registration script asked the catalog whether the output
    dataset existed before it moved a byte, and `rucio upload` itself
    registers before it copies, so a catalog that did not answer
    produced a job that exited success with "registration pending" and
    no file anywhere. Of the 31,000 such jobs of 2026-09-17 the
    registrar's first sample found five in six with no output at the
    storage. Now, when the output RSE is the one behind the stash door
    (`OUT_RSE` = `STASH_RSE`, BNL-XRD, every production configuration
    until 2026-10-28, when production output moved to EIC-XRD),
    the first act with a finished output is `xrdcp` to its home at the
    RSE, the path the RSE's naming gives its logical name, with the
    job's own credential and no word to the catalog; the copy is
    verified at the door by size and adler32 against the local file;
    only then is the catalog asked (dataset present, replica
    registered in place with the verified size and checksum, attached,
    the event count set). A catalog that does not answer at any of
    those steps leaves the file home and exits 81, recorded pending
    with the name the file is under; the registrar completes the entry
    where the file already lies. Never overwrites: a file already at
    the path is an earlier attempt's, and this attempt's bytes go under
    the derived name (Measure 3), pending or registered under that name.
    A copy that cannot be made or verified falls back to the upload
    client and the paths of item 11. `register_to_rucio.py
    --preserve-door --preserve-prefix --preserve-timeout`.
13. **One catalog question per job, none about the whole dataset**
    (2026-09-18, payload 0.19.1). Since the events contract of 9/6
    every job, after registering its file, listed every file of its
    output dataset to verify the dataset's derived event count: 50,000
    rows streamed per job on a 50,000-job task, a server thread held
    for seconds each time, at one to three jobs a second; the JLab
    server, one 4-CPU VM for auth, API and daemons, saturated under it
    on 9/16 and 9/17 (Anil Panta's reading of the server logs, and his
    PR #1). The per-job dataset listing is gone; the dataset's derived
    total is verified once per task in the lineage sweep. The
    registration in place is one call, `add_files_to_datasets` with the
    RSE (the pilot's stage-out call, from PR #1), which registers the
    replica and attaches the file together, in place of `add_replicas`
    + `attach_dids`; the event count is written once. A job now makes
    about five small catalog calls: the dataset check, the registration,
    the event count, and the dataset metadata read of the comparison.
14. **The pool sample in the report** (2026-09-19, payload 0.19.2).
    Where the pilot launch is ours and sampled the batch pool before
    the container started (NERSC_PERLMUTTER.md, the pool sample:
    `squeue` and `sinfo` on the node, `pool-sample/1`), the report
    carries the sample under `pool`: from the path the launch's
    environment names (`EPICPROD_POOL_SAMPLE`), else a
    `pool-sample.json` in the working directory or an ancestor. No
    sample, no block; a sample that cannot be read is an error in the
    block. The monitor reads it as the reading of a pool no collector
    answers for (swf-monitor docs/POOL_REPORTER.md, Pools we cannot
    read).
15. **The Event Service range as a chunk, and the node harness**
    (2026-09-21, payload 0.20.0; NODE_EVENT_DISPATCHER.md). A range
    runs through run.sh as a chunk of its manifest row (the range's
    length of events, skipped start minus one), so registration,
    validation and the report are the one payload. Two switches for
    the harness: `EPICPROD_INPUT_LOCAL` names the input the harness
    staged once for the job, read in place of the door;
    `EPICPROD_RECO_SOCKET` names the slot's resident EICrecon on its
    managed PODIO socket, started on the slot's first range with the
    configuration's geometry and asked per range through
    `es/zmq_request.py` (libzmq through ctypes; the image has no
    pyzmq), exit 86 when it does not answer. With the stagger off
    (`REGISTRATION_STAGGER_MAX_S=0`) a 5-event range on the loopback
    costs the events' own time plus npsim's start, reconstruction 4 s
    against 25 s for a fresh eicrecon, registration 7 s. The harness
    itself is `es/es_harness.py` (the front end on the pilot's range
    channel, N slots, the deadline) and `es/es_slot.py` (one long-lived
    container per slot, the inbox/outbox contract of
    WORK_UNIT_CONTRACT.md); a Unix socket path is at most 108 bytes, so
    the socket lives in /tmp. A failed range's record carries the
    payload's own account (the failed stage line and the log tail,
    0.20.1), since the pilot removes the job directory, logs included,
    when the job ends, and an Event Service job has no log tarball.
    Each slot runs the payload in its own run directory with the
    sandbox's files linked in (0.20.1): the geometry's file loader
    builds its `calibrations/` cache under the working directory on
    the first npsim, and concurrent cold slots in one directory raced
    on it. A unit of a fine-grained task is up to K consecutive
    single-event ranges of one block of K (0.20.2; the harness pools
    and sorts the job's ranges): the block's index names the chunk,
    `EPICPROD_SKIP_EVENTS` tells run.sh where the unit starts, and
    `EPICPROD_CHUNK_LABEL` names the outputs of a unit that does not
    open its block apart from the block's own. A unit's reports on the
    object channel go under the job and the unit
    (`EPICPROD_REPORT_ID`, 0.20.3; JOB_REPORTING.md).
16. **The close** (2026-09-21, payload 0.21.0; NODE_EVENT_DISPATCHER.md,
    The Package as built). `EPICPROD_RECO_HANDOFF` names a directory:
    run.sh moves its validated RECO there with a record of the
    registration terms it would have used (`<name>.handoff.json`) and
    marks the registration `deferred` in the stage log; the harness's
    `es/es_close.sh` merges the units of a close into one podio file,
    validates it and registers it under those terms with the merged
    file's own event count.
17. **The write door at the landing** (2026-09-22, payload 0.21.5).
    The host certificate of the BNL-XRD write door,
    `epicxrd1.sdcc.bnl.gov:1094`, expired on 2026-09-20 and was not
    renewed for two days. Preserve first (item 12) goes to that door
    and the upload client's fallback goes to the same door, so for
    every job whose output RSE is BNL-XRD there was no way home: the
    job simulated and reconstructed its 100 events, validated the
    file, and died at registration. 17,565 Perlmutter jobs on 9/21 and
    1,760 more between 04:00 and 12:40 ET on 9/22, each about twelve
    minutes of finished physics, delivered nothing (job 3558625 carries
    the chain: `preserve: xrdcp ... exited 51: [FATAL] TLS error ...
    error_ssl`, then the upload client's `Failed to stat file` at
    BNL-XRD). The landing check now reads that door when run.sh names
    it in `LANDING_WRITE_DOOR`, which it does when `OUT_RSE` is
    `STASH_RSE` — on another output RSE the door is only the failover
    and its state does not decide the landing. One `xrdfs stat`; if the
    door answers, the landing proceeds. If it does not, the date on the
    certificate the door serves is read with `openssl`, and only a date
    already past declines, exit 86. The certificate decides rather than
    the client's complaint, because the complaint is not portable —
    the pilot's client named TLS, a client without a proxy times out at
    the same dead door — while the date is the same fact for every
    worker. A certificate in force, or one that cannot be read, always
    proceeds: a decline spends one of the job's attempts.
18. **Pending only when home** (2026-09-23, payload 0.21.6). Item 12
    left three exits of `register_to_rucio.py` recording a pending
    registration where the file was not home: the dataset check before
    any byte moved (the path without a preserve door), and the two
    catalog probes after the upload client's fallback had failed. On
    2026-09-21, with the BNL-XRD write door's certificate expired, the
    preserve and the fallback both failed at that door, a probe then
    failed, and 5,576 jobs of tasks 40052-40054 exited success with
    "registration pending" and no file at the door or in the stash
    drain's record (job 3393038). Those exits are now a registration
    failure, which `run.sh` hands to the stash and fails with 78 when
    the stash refuses too, and which the Event Service close records
    failed instead of deleting its units. Pending is exited only after a
    preserve that verified at the door.
19. **The JLab read door moves to dtn2304** (2026-09-23, payload
    0.21.7). JLab decommissions dtn2201 on 2026-10-01; `dtn-eic.jlab.org`,
    the door every job streamed its EVGEN input from, is an alias of it.
    The volatile area is exported read-only, without a credential, by
    JLab's OSDF origin: `XRDRURL` defaults to
    `root://dtn2304.jlab.org:8443/` and `XRDRBASE` to
    `/jlab-osdf-ro/eic/EPIC/volatile` (the old `/volatile/eic/EPIC`;
    `/cache` from payload 0.25.40, item 27).
    The same file answers with the same identity at both doors. PCS's
    own reads of the area (`pcs/services.py`, `XROOTD_EPIC_*`) and the
    crash reproduction's input moved with it. Output registration is
    untouched: EIC-XRD's door is `dtn-rucio.jlab.org`.
20. **Interchangeable background mergers** (2026-09-28, payload
    0.24.0; Background merging above). The merge runs through an
    adapter chosen by `BG_MERGER`, SignalBackgroundMerger by default
    and TimeFrameBuilder on request, inside a `background` stage with
    start, success and failure records and the fatal-signal watch; a
    missing merger exits 86 and a merged file short of its frames
    exits 87. The default adapter gives SignalBackgroundMerger the
    same command as before.
21. **No fallback through the door that just failed** (2026-10-08,
    payload 0.24.11). When the output RSE is the stash RSE, a preserve
    that did not home the output fell back to the upload client. That
    client writes through the same door, so it could not succeed where
    the preserve failed; when the preserve had copied the file and only
    its verification went unanswered, the client found the file present
    and failed, and its cleanup set the replica unavailable and
    tombstoned it. `run.sh` then stashed the output to the same
    deterministic path, and Rucio's reaper deleted it there: the job
    finished with its output reported stashed and no file at the
    storage (job 4601765, task 40584: a 120 s stat timeout; the stash
    drain found about three such outputs a day in early October).
    The preserve now asks an unanswering door again, three times twenty
    seconds apart, and a preserve that still does not home the output
    exits not home, which `run.sh` stashes, with no upload-client
    fallback and no tombstone.
22. **Tokens from PanDA, the proxy kept as fallback** (2026-10-19,
    payload 0.24.14). A job asks the PanDA server
    (`/api/v1/creds/get_access_token`) for the tokens it writes with,
    signing in with its pilot's PanDA token (`OIDC_AUTH_TOKEN` or
    `PANDA_AUTH_TOKEN`, with its origin) when the pilot carries one, and
    otherwise with the pilot's own proxy, harvester's robot credential,
    which `run.sh` keeps as `PILOT_X509_USER_PROXY` before the sandbox
    environment points `X509_USER_PROXY` at the JLab proxy. The server
    gives tokens to an identity with `p` in its `GRIDPREF` (the robot,
    `iddssv1`, since 2026-10-20). A job that cannot sign in, or one PanDA
    refuses, keeps the `eicprod` proxy, as before. `payload/tokens.py`
    fetches them and
    `payload/rucio_auth.sh` applies them:
    - Rucio: before each Rucio step (`check_output.py`, and every
      `register_to_rucio.py` call in `run.sh` and `es/es_close.sh`)
      `rucio_auth` fetches a fresh token from the `rucio` client and
      points `RUCIO_CONFIG` at a copy of `rucio.cfg` that uses it
      (`auth_type = oidc`). With oidc the Rucio client takes the first
      token WLCG discovery finds (`BEARER_TOKEN`, `BEARER_TOKEN_FILE`,
      `$XDG_RUNTIME_DIR/bt_u<uid>`, `/tmp/bt_u<uid>`) before the file
      its config names, so `tokens.rucio_client()` makes the one client
      of `check_output.py` and `register_to_rucio.py` with
      `BEARER_TOKEN_FILE` naming this job's token, and a stray token on
      the node never stands in for it; the upload clients share that
      client. The upload client gets its own path-scoped storage token
      from the Rucio server for the copy (`get_upload_token`, on RSEs
      with `oidc_support`), and otherwise sends no bearer and writes with
      the proxy. That is the Rucio client with the token upload patch
      (eic/eic-spack#1072, on 40.2.0); an unpatched client hands its
      Rucio session token to the storage as the bearer, so the token
      path needs the patched client. The July images (26.07.1,
      26.07.3) and 26.10.0 carry 40.2.0 without it, and their jobs
      run after the `eicprod` certificate expires on 2026-10-28, so
      the payload ships the client: `rucio-clients-40.2.0.tgz`, the
      package and its licence as the 26.07.3 image has it, with the
      patch as `rucio-clients-token-upload.patch`
      (`rucio-clients.VERSION`). A token step uses the image's client
      when it has the patch; where the image has 40.2.0 without it,
      `tokens.py patched-client` unpacks and patches the shipped
      client once in the job and `rucio_auth` puts it first on
      `PYTHONPATH` for that step; any other client keeps the proxy
      for the step. An X.509 step always runs the image's client.
    - Preserve: the copy home and its verification use a token from the
      `storage` client, audience the door's host, scope
      `storage.create` on that one path. It never overwrites.
    - Stash: the `xrdcp -f` uses a token for that one path with
      `storage.create` and `storage.modify`, so it overwrites as it does
      with the proxy.

    The storage scope is the door path less the RSE's `oidc_base_path`,
    given as `STASH_TOKEN_BASE` (empty by default, as on BNL-XRD).
    The token file is read at each fetch: the pilot refreshes it in
    place during the job (pilot3 `refresh_oidc_token`), so a long job
    gets a current token. The payload sends no `token_key`, so the
    `rucio` and `storage` clients must not be configured with
    `use_token_key` on the server; if they are, every job falls back
    to the proxy. Validated by hand: token writes at BNL-XRD
    (`epicxrd1.sdcc.bnl.gov:1094`) and LANCASTER-XRD, and a Rucio
    upload with a scoped storage token.
23. **The door's refusal of the input is the door's** (2026-10-22,
    payload 0.24.15 behind `EPICPROD_SWITCH_INPUT_REFUSAL=1`; on by
    default since 0.24.17, after canary 40982 ran with the switch). The
    input stage finds the streamed input at the door, and minutes
    later the door can still refuse npsim's open of it; npsim then
    dies on SIGSEGV, and the job was counted as a crash (findings f-13,
    f-16, f-17). With the switch, a simulation that dies on a signal
    after ROOT's `TNetXNGFile::Open` server error exits 88 with the
    door's line in the report's note (Exit codes).
24. **The particle gun composed in the job** (2026-10-24, payload
    0.25.0 behind `EPICPROD_SWITCH_PARTICLE_GUN=1`; on by default since
    0.25.1, after canaries 41093 and 41094 ran with the switch, and
    `EPICPROD_SWITCH_PARTICLE_GUN=0` turns it off;
    EPICPROD_INTERNAL_EVGEN.md, Single-particle guns). An internal-EVGEN
    row of generator `particle_gun` has `evgen_generate.py` write the
    npsim steering from the generation environment, an angle range or an
    eta point, line for line as the production team's hand-written
    files have it, and run nothing else; npsim then runs the gun from it
    as before. The seed mixes the stem's SHA-256 with the chunk, so gun
    datasets do not share random streams, and the evgen stage log
    records the steering. With the switch at 0 the gun is refused at the
    evgen stage (exit 82).
25. **The scratch peak in the job record** (2026-10-24, payload 0.25.2
    behind `EPICPROD_SWITCH_SCRATCH_PEAK=1`, Torre Wenaus: "we should
    record peak payload disk usage"). The stage marker measures the
    scratch's size and file count at each stage boundary; the report's
    `scratch` carries the peaks (The payload report, Scratch disk). PanDA held no payload disk use before: the pilot's
    `workDirSize` measures its own job directory, not the scratch the
    payload writes in. On by default from payload 0.25.3 (2026-10-24),
    after clean canaries on BNL_OSG_PanDA_1 and UM_GREX_PanDA_1 (tasks
    41109, 41108: a 130 MB peak at registration, 203 files); `0` turns
    it off.
26. **Each job cleans up its scratch** (2026-10-24, payload 0.25.2
    behind `EPICPROD_SWITCH_OWN_SCRATCH=1`; Torre Wenaus: "we should clean
    up after each job"). The payload works in its own directory under the
    batch system's scratch and removes it at exit, so a pilot's next job,
    or another pilot in the same allocation, starts with the scratch as
    the batch system gave it (The payload report, Cleaning up after each
    job). On by default from payload 0.25.3, after the same canaries;
    `0` turns it off.
27. **EVGEN input reads from `/cache`** (2026-11-23, payload 0.25.40).
    EIC-XRD serves the EVGEN area as `/cache/eic/EPIC` (its protocol
    prefix and `oidc_base_path`); `/volatile` was its former prefix.
    `XRDRBASE` defaults to `/jlab-osdf-ro/eic/EPIC/cache` on the same
    OSDF door, where `.../EPIC/volatile` still lists the same files;
    manifest rows stay relative to `EVGEN/`, so tasks and manifests are
    unchanged. `evgen_es.JLAB_READ`, the Event Service input stage's
    read path, moves with it (`tests/test_evgen_read_base.py` holds the
    two together).
28. **The range check takes repeated generator entries once** (2026-11-29,
    payload 0.25.41). An Event Service unit over external EVGEN extracts
    its events into a range file and compares each event's hash, run
    information included, with the source's (`es/evgen_ranges.py`;
    NODE_EVENT_DISPATCHER.md, Resident simulation with external EVGEN
    input). HepMC3's ROOT tree reader adds the source's generator entries
    to the run information again with every event it reads, so for a
    source whose run information names a generator the range file never
    matched, and every unit failed with "EVGEN range serialization changed
    event content": all of Perlmutter task 42226's units (p4265,
    pythia6-eic), 186 jobs with no event done. The hash now takes each
    distinct generator entry once.
29. **The job's own events copied before any work** (2026-12-01,
    payload 0.25.42 behind `EPICPROD_SWITCH_INPUT_COPY=1`; on by default
    since 0.25.43, the same day, after canary 42284, and
    `EPICPROD_SWITCH_INPUT_COPY=0` streams; Torre Wenaus: "copy only the
    job's events."). A streamed input can fail at a TLS
    handshake minutes into the job, and npsim then dies on the tree it
    could not read: finding f-20, 2,309 crashes in 16 tasks from
    2026-10-24, nearly all on SU-ITS hosts on BNL_OSG_PanDA_1. With the
    switch the input stage reads the row's events, its skip and its
    count, from the door into a HepMC3 file on the job's disk through the
    Event Service's extraction (`es/evgen_ranges.py`), which compares
    each copied event's content with the source's; the merger and npsim
    read the copy from its first event, and the background skips, seed
    and output names are unchanged. A row of 100 events of 42182's
    BeAGLE eAg sample is 2.5 MB, copied and checked in 13 s; the whole 500,000-event
    source file is 2.9 GB. An attempt has `INPUT_COPY_TIMEOUT_S` (300 s)
    and the input log (`<task>.input.log`) records each; three failed
    attempts, 20 s and 40 s apart, exit 89 with nothing started. A
    frequency-driven signal (`SIGNAL_FREQ` above 0 with background)
    draws an open number of events, and an image that cannot run the
    extraction (its exit 3, or a shell's 126 or 127) says nothing about
    the input: both stream,
    as before, and the input stage's line says so.
30. **The storage token at the landing** (2026-12-04, payload 0.25.47,
    on by default; `EPICPROD_SWITCH_LANDING_TOKEN=0` turns it off). The PanDA server and the
    JLab Rucio server mint storage tokens through CILogon. On 2026-12-04
    CILogon refused them from 09:30 to 10:20 ET and from 14:20 to 14:58
    ET, and 9,257 jobs ran their payloads and then failed at upload,
    about 1,240 core-hours; 8,812 of them had started after the refusals
    began. Job 6987307 carries the chain: the upload client's "Failed to
    obtain token: received None for audience='xgate.hec.lancs.ac.uk'",
    then the stash's "PanDA refused a storage token: 'token' not found
    for storage". The landing check now asks the PanDA server for a
    storage token at the stash's door (`LANDING_TOKEN_DOOR`), under the
    task's RECO directory (`LANDING_TOKEN_PATH`, `LANDING_TOKEN_BASE`;
    set by run.sh), at a path the task's jobs share for five minutes,
    `<directory>/.landing-token/<interval>.<attempt>`. The server caches
    a storage token per path for an hour and keeps a file and a lock per
    path in its `/tmp/proxies` (84,933 of them on 2026-12-04, since
    2026-11-25): a path per job would ask CILogon at every job start and
    add two files there, and one path for good would hide an outage for
    the hour. Issued, the landing proceeds. Refused, meaning the server
    answered and gave none, it asks once more 10 s later, at a path of
    its own, so the second answer is CILogon's and not the server's
    memory of the first, and a second refusal exits 90 with nothing
    started. A refusal is found within five minutes of its start. A request with no
    answer, or a job with no PanDA identity to ask with, proceeds. An
    Event Service unit asks nothing: its harness's close does the upload.
    A job whose output was produced, whose registration failed and whose
    stash's token the server refused as well exits 91 instead of 78
    (`tokens.py` exits 5 on the server's refusal and `stash_token_auth`
    records it), so a refusal that began after the landing is still
    counted as CILogon's.

## Event Service input offset

`EPICPROD_SWITCH_ES_INPUT_OFFSET=<N>` (payload 0.25.39, off when unset)
places an Event Service task's events N positions into its input file: a
unit's skip is N plus its start less one (`resident_unit.input_skip`, which
gives run.sh its `EPICPROD_SKIP_EVENTS` and the resident simulation its
`--skipNEvents`). The harness hands the switch to its slots, whose
containers start clean. A recovery task reads the segment of a file that an earlier
task left unread (NERSC_PERLMUTTER.md, EVGEN input in production). Its
ranges, unit names and record stay in PanDA's terms, numbered from 1. Since
0.25.46 its seed follows the position: a unit draws the seed of the chunk that
holds its first event in the file (`resident_unit.seed_chunk`), the seed a task
reading the file from its start gave the same events, so a unit reproduces
that task's simulation of them.
A value other than a nonnegative integer fails the unit.

npsim writes each EVGEN event's own number in the source to `EventHeader`.
A generator can number its events with gaps (pythia6 keeps the numbers of
the events it generated), so a saved ID equals its position in the file
only for a source numbered 0, 1, 2 and on. `scripts/es-readback.py
--source` reads the expected positions (`--input-offset N` for a recovery
task) in the source and expects those events' numbers.

## Event Service closes

Event Service closes can opt into fast ROOT merging with
`EPICPROD_SWITCH_ES_FAST_MERGE=1` (payload 0.25.7). The payload carries
PODIO's upstream TFileMerger implementation at dabf374, adapted to finish
writers in the older campaign images. It preserves the input compression,
copies event data through ROOT, and rewrites the metadata category with
the input-file list. The ordinary validation and registration follow.
`ES_CLOSE_MAX_FILES` bounds each batch and makes a full batch eligible for
immediate closing; unset retains the existing cadence and batch behavior.
`ES_CLOSE_CONCURRENCY` (default 1, payload 0.25.24) lets that many closes run
at once: a close on the cadence starts while earlier ones still register, for
output faster than one close carries (Perlmutter gun RECO, 78 MB/s against
about 35 MB/s a close). The first close still goes as soon as a unit hands
over.
The work-directory guard (payload 0.25.25) measures the pilot's job
directory, `PILOT_HOME/PanDA_Pilot-<PANDAID>`, once a minute as the pilot
does (file sizes, symbolic links left out), against the pilot's own limit:
the queue's `maxwdir` from the `queuedata.json` in the pilot's home, plus
its `pilot_maxwdir_grace` (20%), 188.7 GB on Perlmutter. From 70% of it the
harness starts no unit and closes what it holds at once; units start again
under 50%. Held with every unit closed, it measures again, and a directory
still at 70% (a failed close's files, the slots' own) ends the job cleanly,
its untaken ranges back to the server, instead of the pilot killing it
(job 6071469). Without a pilot home or a limit to read the guard is off. Its
state rides in the record, the call-home status and the summary as
`workdir`.

The close budget (payload 0.25.45; `EPICPROD_SWITCH_ES_CLOSE_BUDGET=0` turns
it off) keeps every close inside the job's deadline. The pilot stops the
job there, and a close that registers after it leaves its file in the catalog
with its units unreported: PanDA returns their ranges, and a later job
simulates and registers the events again. Closes near a job's end run at the
cadence's concurrency and slow each other: Perlmutter job 6869758's last two
started 502 s and 290 s before its deadline and took 851 s and 631 s against a
600 s margin (task 42271, 1 December, 28,600 events registered twice by three
such jobs). With the switch a close needs the slowest close of the job that
stood, a quarter more and a minute; before any has stood, the margin. No close
starts with less than that left before the deadline: the units awaiting one
are given up, their ranges back to the server unreported, as under a notice,
and the record counts them under `close_budget`. The drain's margin is at least
the same budget, so the units cut to end at it can still be closed. Replayed
on job 6869758's record, the rule starts neither of its two late closes. In
Perlmutter canary 42327 (job 6896290, a 1,800 s deadline) the budget was
358 s: no close started after 1,442 s, the 237 units then awaiting one
(67,320 events) went back unreported, all eleven closes stood, the last
257 s before the deadline, and the job's credit equalled its registered
events, 444,690.
Close input paths travel in a manifest rather than one shell argument.
The shipped ES record includes the active close's stage and merged bytes,
so a stalled merge can be distinguished from validation or registration.

Perlmutter task 41215 established parallel startup in 128 execution slots,
with the first processing starts spread over 1.18 seconds, but did not
establish sustained saved work: only its first 32 events were registered.
Its second close held 255 unit files and 11,515 events until the worker
ended; the last snapshot still lacked a normal harness end. No cause is
assigned from the pilot's batch-time-limit label alone.

On Google (2026-10-26) the default `podio-merge-files` costs 4 to 5 s per unit
file whatever its size. Job 6050590's closes of 172 and 283 files took 881 s
and 2,229 s. With the fast merge, job 6052018 closed 11,164 and 13,750 events
of about 50 resident units each in 32 s and 36 s. Normal 26.07.3 PODIO readback
of its three registered closes found all 24,919 expected event IDs exactly
once, 24,919 distinct neutron truth records within 3 to 50 degrees, and all
387 collections. Google's feeder tasks use the fast merge from then on.

## Event Service ranges that fail every time

A failed range goes back to the server, which gives it to a later job. A
range whose events fail every time is therefore taken by job after job, and
each job's end costs its input file an attempt until the file fails: in task
42271 an npsim crash on events 865011 to 865020 and an EICrecon hang on events
972601 to 972610 failed two of the task's 20 files (2 December).

`EPICPROD_SWITCH_ES_FATAL_RANGES=1` (payload 0.25.46; off by default) runs the
ranges of a failed unit once more, each alone and in fresh processes: run.sh's
own npsim and eicrecon, never the slot's residents or the job's reconstruction
pool (`es_slot.run_unit`, a unit spec's `fresh`), seeded per event as a
production job is. A second run is given ahead of any new unit, to another slot
where one is free, with the time the resident path gives one unit: 3,600 s, a
simulation's start and request (600 s, 1,800 s) and a reconstruction's (600 s
each). Past it, its processes are killed and it has failed in the stage it was
in. A range whose second run fails in the same stage as its unit's first,
simulation or reconstruction, while other units of the job have finished since,
is reported fatal: the batch pilot sends it with status `fatal` (the payload's
`EPICPROD_ES_FAILED_V1` message carries `"fatal": true`), and the server, with
the panda-server patch `fine-grained-fatal-ranges` (distcomp-services), never
dispatches it again and no longer counts it among the file's remaining events.
Its events are lost to the task; the unit's other ranges are delivered. A
second failure in another stage, or with no unit finished since the first, is
reported failed, as is a second run that cannot start before the deadline
margin. Each such unit's record carries `failed_stage`, `first_failure`,
`repeated_failure` and `fatal`, and the job's record counts the second runs
under `second_runs` (given, passed, failed again, fatal, not run). The crash
catalog files a repeated failure as an Event Service unit crash of its stage,
with the range's input file and events (SEGFAULT_KINDS.md, Event Service
units).

Production tasks set the switch through the setup key `fatal_ranges`
(`production_es`), on from 4 December 2026 in the gun and EVGEN shapes of
`NERSC_Perlmutter_epic_es` and `BNL_ePIC_GOOGLE_es`, and so in Perlmutter's
daily canary. Both queues' batch pilots (from archive `21aa04c1`) send `fatal`; a
pilot without it reports such a range failed. Canary task 42354, the daily
shape with the switch on, ended with no unit failed and all 80,000 events
registered and credited.

## Resident particle-gun simulation

`EPICPROD_SWITCH_RESIDENT_SIM=1` keeps one initialized simulation per Event
Service slot for internal particle-gun workloads. It is off by default.
The image's npsim entry point supplies its normal detector, optical physics
and particle handling; a DDG4 kernel adapter accepts successive requests
after initialization and terminates the kernel when the slot stops.
Each request finishes a distinct EDM4hep file before the existing resident
EICrecon request and output-validation and registration path proceed.

The seed identifies a request's complete random stream. The stock event
seeder is disabled for this path because it retains the first seed and
mixes in the process's run history. The adapter resets the random engine
and run ID for each request, sets the absolute event-number offset, and
updates the run metadata. Replaying the same request is independent of
which earlier requests the slot processed. The unit record carries the
resident PID, sequence, initialization interval, request interval, seed,
CPU time and process peak RSS. The latter is a resident-process peak,
not a peak measured independently for each request.

Listener readiness does not end simulation startup: Geant4 performs additional
lazy physics setup on the first run. A DDG4 event action records the first event
begin and last event end. Task and job plots count the first request's interval
through that first event as initialization, and only the event interval as
simulation processing. Output finalization and the remaining unit work stay
separate. Subsequent requests retain the original initialization timestamps as
process provenance without charging that initialization again.

`scripts/validate-resident-gun.py`, run inside the matching campaign image,
checks one PID across successive requests, exact event IDs, seeded replay,
distinct generated truth, every collection's readability and size, and
agreement with a cold npsim using the same request-stream seed mode.

## Resident Event Service units

The quantity that matters is a slot's turnaround from the last event of one
unit to the first event of the next. With residents alone, Google job
6041910 (14 slots, 250-event units, payload 0.25.11) spent 75 s of each
106 s unit processing events and about 31 s in run.sh: 17 s before the
simulation request (environment, landing check, gun steering, report
uploads at every stage), 5 s between simulation and reconstruction (a ROOT
open to count events), and 7 s after (validation, metadata, handoff).
Another 10 s on average passed between units waiting for the harness and
the range feed.

`EPICPROD_SWITCH_ES_RESIDENT_UNIT=1` (payload 0.25.12, off by default;
`resident_unit` in a production ES definition, which needs `resident_sim`)
removes both:

- A slot's first unit runs run.sh and writes the slot's unit template
  (`unit-template.json`). The template holds the resident request's
  arguments, the output name and seed run.sh derived for the chunk, the
  simulated and reconstructed counts, and the handoff's registration terms.
- Before using the template, the slot recomputes that unit's name, seed and
  event offset. It keeps every unit on run.sh if they differ from run.sh's
  own, if FULL output is retained, or if the request is neither a particle
  gun nor external EVGEN read from the job's staged input. An EVGEN unit
  whose input run.sh prepares itself, a per-unit background merge, keeps
  run.sh. A later EVGEN unit varies its skip (`--skipNEvents`) with its
  start, beside the seed, the event count and the output name.
- Later units are one request to the resident simulation, one to the
  resident EICrecon, and a handoff to the close (`es/resident_unit.py`).
  Counts are the residents' own: the completed simulation's events and
  EICrecon's `events_processed`. The close counts its merged file against
  the units' sum, as for any unit. Each unit record names its path
  (`unit_path`) and carries the same simulation and reconstruction
  intervals, so the core plots separate processing from overhead as before.
- Each slot holds its next unit in its inbox while the current one runs, and
  starts it as the current one hands off. Near the deadline only idle slots
  are fed, with units cut to what fits. The harness passes every 0.25 s and
  slots poll their inbox every 0.1 s.
- A prestaged unit is cut only as a whole block. The server hands out a
  file's single-event ranges in no event order: `task_event_module.py`
  orders by task, job and file only. On the legacy channel the pool
  therefore fills with fragments. A slot idle for 2 s takes the longest
  pooled run, however short (payload 0.25.14), unless the task's
  `ES_MIN_UNIT_EVENTS` equals its unit (0.25.16). The default close merge,
  `podio-merge-files`, costs 4 to 5 s per file whatever its size, so short
  units let the closes fall behind.
- A finished unit is reported with its own range IDs and start time, taken
  before the slot promotes its queued unit (payload 0.25.19). Payloads 0.25.12
  to 0.25.18 reported the successor's: a slot's first unit was never credited,
  and each later unit was credited one unit early, before its output was
  saved. A range left uncredited is simulated again by a later job, so its
  events are registered twice (GKE_PILOT_FLOW.md, Resident-unit production).
- A slot's dead resident simulation is restarted
  (`EPICPROD_SWITCH_ES_RESIDENT_RESTART=1`, payload 0.25.33, on with
  `resident_unit` in a production ES definition). Before, a resident that had
  stopped kept its descriptor, and every later request of the slot failed at
  once: in Perlmutter job 6254767 slot 122's resident hung, its request timed
  out at 1,800 s, the resident died, and the slot failed 960 more units of 500
  events in no time each while the other 127 slots ran. Their 480,000 failed
  ranges, one pilot message each, starved the job's feed (NERSC_PERLMUTTER.md,
  The batch pilot, Failed units). A request that times out or loses its
  connection now kills the resident and marks it failed; the next request sets
  its descriptor aside and starts a new resident, at most three times a slot.
  A slot whose restarts are spent ends, and the harness gives it no more units.
- A slot's first unit runs `run.sh`, which as an ordinary job signs in to
  PanDA for a Rucio token, asks the catalog whether its output already exists
  and uploads a log of its own. None of these concerns a unit: the close
  registers the merged file under its own name, and the job's log carries the
  units' logs. With `EPICPROD_SWITCH_ES_UNIT_LOCAL=1` a unit that hands its
  RECO to the harness makes none of these calls; without it a node's 128 slots
  made 128 token requests and 128 catalog queries together at the job's start
  (task 41479, 2026-10-28).
- From 28 October on Perlmutter, each unit's handoff, after its validation and
  before its outcome marker, was served one unit at a time across the node, 6
  to 23 s each, so units waited for it in turn: first units 3 to 45 minutes,
  resident units a median 51 minutes from simulated to done (job 6289946), and
  a node made about 0.4 events a second against 27.8 (task 41262). The
  handoff's one move of a file between directories is the step it removes:
  with `EPICPROD_SWITCH_ES_HANDOFF_IN_PLACE=1` a unit's RECO is written in its
  handoff directory, on both the `run.sh` and the resident path, and a failed
  resident unit's RECO is removed. `run.sh` stamps each handoff step in the
  unit's `payload.log`.
- The step after a resident unit's reconstruction was still served one unit
  at a time across the node, about a minute each (canary 41481), while
  `/pscratch` measured healthy from a login node. A job's own small transient
  files stay off the shared file system: with `EPICPROD_SWITCH_ES_LOCAL_SCRATCH=1`
  the units' scratch (the simulation output, removed after reconstruction) is
  in the node's `/tmp`; with `EPICPROD_SWITCH_ES_LOCAL_WORK=1` the whole
  harness work tree is (slot inboxes, unit records and markers, handed-off
  RECO, merges, the reconstruction pool's locks and state), and only the logs
  stay on the shared tree at their usual paths. The work-directory guard then
  also holds new units while the node has under 40 GB of memory available.
  Each resident unit records its steps after the reconstruction's reply
  (`post_reco`: pool bookkeeping, checks, handoff, scratch removal).
- A unit that runs `run.sh` (a slot's first unit, and a failed unit's second
  run) writes its stages to the slot's log as it ends, each as its start and
  end in seconds from the unit's start (payload 0.25.48,
  `es_slot.stage_trail`); the time before the first stage is run.sh's
  environment and software setup. The slot's log stays on the shared tree,
  while under `EPICPROD_SWITCH_ES_LOCAL_WORK` the unit's own stage log is in
  the node's `/tmp` and goes with the node. Perlmutter canary 42357's first
  units ran a median 774 s against canary 42354's 463 s on the same
  simulation CPU time, and no stage time remained to show where the
  difference arose.

On Google, with the batch channel and the fast merge, the median turnaround is
0.7 s and fourteen slots keep 93% of the job's core-time in units, 82% in saved
event processing (job 6056086, 50,000 events in 20 minutes).

On npps0 (`scripts/validate-resident-es.py --resident-unit`, one slot,
5-event units) the three units after the template unit took 1.2 to 1.9 s
of wall for 0.4 to 1.0 s of simulation events and 0.3 s of reconstruction,
all on one resident PID. The two closes registered all 20 events, and
normal 26.07.3 PODIO readback found 20 unique event IDs, 20 distinct
neutron truth records and all 387 collections.

## Shared resident reconstruction

A slot with a resident simulation and its own resident EICrecon holds both
processes for the life of the job. On Perlmutter (canary 41241, 26.07.3,
5x130 DIS) the resident npsim's proportional set size (PSS) was 1.96 GB
(1.87 GB private) and the resident EICrecon's 2.32 to 2.45 GB, growing by
about 0.13 GB private between its first and second request. 128 slots of
both need about 560 GB; a CPU node has 512 GB, 491 GB of it available to
the job. Task 41229 (128 slots, per-unit npsim, a resident EICrecon per
slot) had 8.0 GB available eleven minutes in. Its record then stopped,
while the worker ran on for 71 minutes. The job ended `fg_partial` with 418
events credited.

Reconstruction takes about 0.4 s per event against about 3 s for
simulation, so it occupies a slot about an eighth of the time.
`EPICPROD_SWITCH_ES_RECO_POOL=<R>` (payload 0.25.17, off by default;
`reco_pool` in a production ES definition) replaces the per-slot EICrecon
with R resident members shared by all of the job's slots
(`es/reco_pool.py`). At 128 slots and 32 members the estimate is 128 × 1.96
+ 32 × 2.45 ≈ 330 GB.

- A member is a lock file, a state file and a socket under the job's work
  tree (`reco-pool/`). A unit takes the lock of any free member, starting
  with the member its slot's number names, and waits while every member is
  busy. Holding the lock, it starts the member if the member is absent or
  dead, sends its request and releases the lock. A member therefore serves
  one unit at a time and is started by exactly one unit. A member that does
  not answer within the request timeout is killed under its lock, and the
  next unit to take it starts it again.
- Members are started with the arguments run.sh uses for a slot's own
  EICrecon. A member keeps one geometry: a request for another is refused.
- run.sh and resident units (`es/resident_unit.py`) both reconstruct
  through `reco_pool.request`. The reply carries the member, the wait for
  it (`pool.wait_s`), its request count and memory after the request, and
  the member's initialization interval only when this unit started it. The
  unit record's reconstruction interval begins when the request is sent,
  so a wait for a member is outside it and a startup is charged once.
- The harness forwards the switch to its slots and ends the members after
  the slots have stopped.

Perlmutter task 41249 (job 6050988; 128 slots, 32 members, resident units,
5x130 DIS EVGEN) held 135 to 140 GB available once every process was
resident: simulations at 1.93 GB private, members at 2.5 to 2.9 GB after
about ten requests, with no further growth. The median wait for a member
was zero (maximum 52 s). All 34,416 registered events read back against
their source events. Started together, the 128 simulations took about
five minutes to their first events, against 70 s for four.

The harness also reads the `EPICPROD_SWITCH_*` settings of the sandbox's
environment file at its start, where a payload canary's switches travel,
so a canary can set switches the harness itself reads.

## Asynchronous reconstruction

A resident unit simulates, then reconstructs, so a slot's simulation waits
for its own reconstruction: about an eighth of the slot's time at the rates
above. `EPICPROD_SWITCH_ES_RECO_ASYNC=1` (payload 0.25.17, off by default;
`reco_async` in a production ES definition, which needs `resident_unit`)
takes reconstruction off the slot's critical path:

- A resident unit returns once its simulation has finished
  (`resident_unit.simulate`). Its reconstruction, handoff and outcome
  marker finish on a thread of the slot (`resident_unit.reconstruct`),
  through the shared EICrecon when the pool is on, while the slot simulates
  the unit it holds next. The slot's first unit, which runs run.sh and
  writes the template, stays synchronous.
- The harness counts a unit in flight until its marker appears, as for any
  unit. When the unit has simulated, the slot writes `simulated` in its
  outbox, and a slot whose unit carries it and that holds no next unit is
  fed as an idle one (`es_harness.idle_since`): from that moment its core
  is free, and the wait before it takes any pooled run counts from it. A
  slot still simulating receives its next unit only as a whole block.
- A unit's record keeps its own simulation and reconstruction intervals.
  A slot's reconstruction can therefore overlap its next simulation, and
  its wall (`wall_s`) runs from the start of simulation to the handoff.
- A slot that stops joins its threads first. A slot that is cut ends with
  its threads, so the units in flight are lost, as on a lost node.

Measured on Perlmutter over the same 900 s of steady running (60 s after
the first events), with 128 slots and 32 members: synchronous resident units
(task 41249) simulated 87.6% of slot time and 26.6 events/s;
asynchronous ones (task 41256, which also ran the whole-block prestaging)
simulated 92.9% and 27.5 events/s. Reconstruction was about 7.5% of slot
time in both. Of 146 consecutive resident units, 118 began during their
predecessor's reconstruction; the slot's turnaround from last event to
next first event was 1.5 s at the tenth percentile and 21 s at the median.
The remainder was the slot waiting for a whole block while it counted as
busy, which the `simulated` marker removes (payload 0.25.17).

## Multithreading

Resident Event Service reconstruction startup uses a PID-based wait by
default from payload 0.25.5; `EPICPROD_SWITCH_RESIDENT_PID_WAIT=0` retains the
old process scan for diagnosis. The switch-enabled 0.25.4 proof was Google
task 41121/job 5897518, which finished all 20 events and registered both output
closes. Google job 5896226's unit starting at event 29 failed
at 19:39:53 UTC on 24 October 2026 because `pgrep` found no resident, yet that
resident subsequently created `/tmp/esreco-537.sock` and remained alive;
the container recorded zero OOM kills. The wait tracks the launched PID from
fork through exec, with `setsid --wait` retaining that PID if setsid must fork.
A process that actually exits or fails to create its socket still fails the
unit with exit 86. This is shared payload code, independent of the pilot's
site or Event Service commissioning configuration.

From 26.10, npsim (`--numberOfThreads N`) and eicrecon (`-Pnthreads=N`)
run multithreaded. The thread count is the task's core count: the
production configuration's `corecount` becomes the task's `coreCount`,
and the submission writes it into the job environment as
`EPICPROD_NTHREADS` (swf-monitor `scripts/submit-evgen-task.py`).
`run.sh` caps it at the CPUs the job may run on (`nproc`, which follows
the job's CPU affinity) and passes both options only when the result is
above one and the image's npsim offers `--numberOfThreads`, the marker
of a release whose simulation and reconstruction are both thread-safe.
Otherwise both run single-threaded, with the reason in the payload log.
The report carries the count used (`threads`, and `payloadThreads` in
the job metrics). An Event Service unit stays single-threaded: the
job's slots are its parallelism.

Memory stays per core (`MBPerCoreFixed`), so an N-core job asks for N
times the configured memory. Multithreaded memory grows less than
linearly with threads; the canaries measure the curve, and a memory
term that is not per core follows from it. Canaries at a chosen thread
count: `--canary-threads N`, with `--canary-container` naming an image
that carries the options (the nightly does; 26.07 does not).

## Container contract

The image supplies the software stack; the payload takes nothing else
from it. What the payload needs from it: the detector setup and
descriptions for the task's `DETECTOR_VERSION`, npsim, eicrecon, ROOT
with PyROOT, the
background merger, `prmon`, `jq`, the xrootd client, and a Python with
the Rucio client and jsonschema. The image is pinned per campaign by
`ProdConfig.container_image`. The presence of the Rucio client and of
uproot in the campaign image is to be confirmed; a missing Python
dependency is vendored in the sandbox, as the canary kit vendors its
package.

## Validation and cut-over

The epicprod path is not yet the production submission path, so the
cut-over carries no compatibility constraint with running production.
Validation is the canary payload run: a one- or two-job task per
configuration through the sandbox payload, outputs compared with a
reference run, before that payload serves a campaign. The 26.12 tasks
submitted through epicprod use the epicprod payload from the first
task. The production team's planned run-script changes for September
land in this tree; the condor submission path keeps its own copy.

## Sequencing

1. Stage 0: the clone under `swf_epicprod/payload/`, shipped in the
   sandbox from the release, entry point switched, version recorded on
   job and task, and the delivered-output check (done 2026-09-06);
   canary payload run compared with the container payload (pending).
2. Event counts at registration, verified against the dataset's
   derived total (done 2026-09-06).
3. Payload reporting in `jobReport.json`, every stage measured (done
   2026-09-06); the job record's event count through the pilot plugin,
   the job and task pages reading it (done 2026-09-06); the job
   record's event count through the pilot plugin, and the scout gate
   reading it (pending).
4. Registration resilience, Measure 1 then Measure 2, with the
   registrar under the ops agent and the pending-registration view.
5. PanDA-only shape.
6. Rucio-resident inputs; the internal EVGEN stage.

## Asks and open items

- The production team: agreement that PanDA production's payload
  evolves in this tree, and that the September run-script changes land
  here.
- Container: confirmation of the Rucio client, jsonschema and uproot
  in the campaign image, or vendoring in the sandbox.
- Storage operations: the BNL interim stash allocation
  (RUCIO_FAILOVER_STASH.md).
- Credentials: a PanDA token where the pilot carries one, else the
  `eicprod` proxy shipped in the sandbox (item 22).
