# Campaign Delivery — the delivered-data record and its views

The crucial campaign deliverable is available data: events delivered
and accessible, stated in physics-configuration terms, absolute and as
a fraction of what the campaign is set up to produce. The epicprod
Snapper scope records the production machinery (jobs, tasks); this
document defines the delivered-data record beside it, its historical
backfill, the PCS extensions it requires, and the surfaces it feeds.
The record is in production: daily snaps under capture policy
`delivery-daily-v1` in the epicprod scope, rebuilt nightly by the
`delivery_daily_rebuild` step of the catalog_sync chain, covering every
complete ET day from 2026-06-11.

## Metrics

- **Events available** per physics configuration (PC) — the primary
  metric. Events are not reported by the pilot in practice (PanDA
  `nevents` is unpopulated for these payloads; verified 2026-07-27),
  so delivered events = files placed × events/file, with events/file
  equal to the events/job fixed in the production configuration.
- **Completion fraction** = events available / expected events. The
  denominator follows a recorded precedence chain per PC:
  **campaign-included** (what the campaign is set up to produce) →
  **requested** (the original request) → **derived** (from the
  record's own evidence; see Completion below) → **absent**. Where
  absent, no fraction is shown; the PC carries an unobtrusive, visible
  no-target marker, the same marker in every surface. A future
  automated campaign processing system requires the campaign-included
  number, which is therefore recorded as production data.
- **Bytes placed** — the practical companion metric. The disk/tape
  split and the disk fraction of total capacity are wanted but second
  order (operations rather than delivery); live capture only, since
  Rucio retains no lock-state history to reconstruct the split.
- **Arrivals/day** — the delivery rate, at daily granularity.
- Excluded from this record: stuck files and transfer state, which are
  production operations and surface there, and assessment verdicts;
  the views present information for the reader's own assessment.

### Composition

A group's absolute is the sum of its PCs' delivered events. A group's
fraction is Σdelivered / Σexpected over its constituent PCs, weighting
each PC by its expected events. With mixed target coverage the
fraction is computed over the PCs that have targets and labeled with
its coverage ("82% of target, over 14 of 17 PCs with targets").

## The record

A **campaign delivery** Snapper component in the epicprod scope, one
per active campaign, published by the catalog-sync/analytics chain
(the same owner-publishes pattern as the panda component) and curated
to sweep cadence, so every recorded change is a change worth keeping.

The component JSON is **leaf-keyed by PC**: per PC — events available,
expected events with its provenance tier, files, bytes. Two
consequences:

- **Lenses are read-time projections.** A categorization — physics
  category, PWG, DSC, and later additions — is an N-way labeling of
  PCs held in PCS as named tag-sets; the labelings may overlap. The
  series builder sums leaves into the chosen lens's group curves at
  extraction time, so a lens defined later re-plots the entire record,
  backfill included, without re-capture.
- **Drilldown serves from the same snap.** Curves draw at lens-group
  level; the cut card lists a group's samples with their completion at
  that instant, each linking to its PCS dataset page. Deep per-RSE and
  rule detail stays live in PCS and Rucio pages, outside the record.

A production that mixes a background into a real signal is a physics
configuration of its own: the background tag is part of the
configuration's identity (PCS.md, Datasets), so its leaf, target and
completion are its own (26.07: pc6703, p4258 mixed with k26, beside
the unmixed pc6581).

## The daily record

The record is reconstructible at any time: JLab Rucio file DIDs carry
registration times and sizes, and events/file is time-independent
configuration. Events and bytes arrival series therefore reconstruct
exactly, keyed to PCs through the DID–PCS mapping, at daily
resolution on Eastern-Time calendar days. Reconstruction is the
production method: each build rebuilds the record in full, so
historical and current days are one record with one producer. Snaps
carry capture policy `delivery-daily-v1`, one per complete ET day,
stamped at day end. Each leaf also carries the cumulative split by
edition (events, files, bytes per detector version, attributed through
the producing task's dataset), so a configuration delivered across
several editions can be stated per edition. The placement split does
not reconstruct (no lock-state history) and is deferred with the
disk/tape metric.

### Nightly production

A `delivery_daily_rebuild` step of the nightly `catalog_sync` chain
(the production-operations agent, 02:47 ET) performs the rebuild: the
full file inventory is read from Rucio with per-file registration
times and sizes, locations are mapped to physics configurations
through the PCS task output records, events are joined from the
measurement store, and every complete ET day through yesterday is
written, replacing the previous build. A file DID's registration time
and size do not change, so the build takes them from the previous
build's delivery basis for the files it holds and reads them from Rucio
only for the rest, four bulk-metadata requests at a time
(`BULK_CONNECTIONS`); read one request at a time for every file, they
took 45 of the build's 58 minutes on 2026-12-02. Full reconstruction on every
run means newly measured events, newly mapped locations, and revised
denominators refine the entire history, and a missed night is covered
by the next run with no cursor state. The rebuild covers every
campaign already in the record, the current and last lifecycle slots,
and any campaign currently producing — recorded history is never
dropped, and the metadata pass scales with active campaigns, not the
full catalog. A file is in the record when it is attached to its
dataset, the catalog of record's own content: a file DID exists before
its bytes move (the Rucio upload client registers the DID and a COPYING
replica, transfers, and attaches only then; every other writer attaches
in the registering call), so the DIDs failed uploads leave behind are
named under a location but attached to nothing, and the name search
that inventories the roots returns them (6,707 in one Upsilon location,
261 GB, after the BNL-XRD door died on 2026-09-20). Each location's
attached set is read once per build and the rest is left out. A
manifest row is counted once: a RECO file is keyed to its row as the
residual keys it (`pcs.commands.reco_row_key`: version, configuration,
input directory, stem, chunk, the same below every try segment and
with or without a diverted registration's mark after the chunk; a
prefixed task's files are keyed with the prefix of the task whose
output record holds the location, `delivery_daily.output_prefixes`), and
where more than one try of a version delivered the row, the copy of the
latest try stands and the copies of earlier tries are left out of
files, bytes and events (2,098 Upsilon rows in 26.07.1, each in a base
dataset and one rerun's). A try is a collection of files and a file may
be run again in a later one, so the rule is per row: the try is the
path's `tryN` segment, 1 without one (`pcs.commands.reco_row_try`); a
row only one try delivered stands as it is; two copies of a row in one
try are settled by registration, the later standing. A row therefore
arrives in the record on the day its latest try's copy was registered,
and leaves the earlier day it was counted on. Three bounds keep a later
copy from taking a row, or its events, out of the record: a copy
registered on the day the build runs, a day the record does not write
yet, supersedes nothing until the next build; a copy at a location no
task output maps never stands over a copy at a mapped one; and a copy
with no measured events never stands over a measured copy of its row,
so the row keeps the events it was counted with until the latest try's
copy is measured, and moves to that copy's day at the next build after.
Rows are matched by chunk
number, which rests on a production rule: a rerun keeps the chunk size
of the tries before it. A rerun with another chunk size would replace
the rows it shares by number and leave the earlier try's other rows, so
the events of that input would over-count; the record does not detect
it. Unmapped locations, files not resolving to a
target campaign, unattached DIDs and duplicate row copies are counted
in the build summary, never dropped silently.

The preceding `file_events_measure` step keeps the measurement store
current (The events source, below). Its JLab Rucio reads try a dropped
connection again after one minute and again after five
(`DROP_RETRY_WAITS`): drops near 03:15 ET failed the step on 2026-11-13
and 2026-11-14, and it reran clean by hand minutes later. Both steps record their outcome
in the epicprod action stream, and the `delivery_record_freshness`
alarm fires when the newest daily snap is older than 30 hours — one
missed night. At step completion the agent buffers one Capcom notice
(source `swf-campaign-delivery`) in the monitor's notice store
(`/api/capcom/notices/`): the newest recorded day's
arrivals linking to the campaign view, or a warning on failure. Feed
consumers poll the store from their own side; no external feed
credential is held in SWF. Build logic: `swf_epicprod/analytics/delivery_daily.py`,
invoked by the agent through
`swf-monitor/scripts/delivery-daily-rebuild.py`; hand runs use
`scripts/backfill_delivery_history.py` (dry-run default).

### The events source

No per-output-file event count is recorded anywhere the system reads
(verified 2026-07-28, confirmed with the production operator): the
live production tasks bind no configuration carrying a rate, Rucio's
native `events` field is unpopulated at registration, and the condor
chunker computed each submission's chunk size from that day's timing
without retaining the chunk lists — chunk sizes therefore vary by
dataset and submission. Two recorded facts substitute: Rucio has every
file's size, and the ANL campaign catalog (the timing feed the condor
submitter reads) has exact event totals per EVGEN source file.

`swf_epicprod/analytics/file_events.py` derives per-file events from
them — nightly as the `file_events_measure` chain step, by hand via
`scripts/measure_file_events.py`:
files in one dataset location cluster into uniform byte-size classes,
one per chunking; one xrootd read per class (the `events` tree entry
count, via uproot on a disk replica) anchors the class rate, and
members inherit it. Classes with no readable replica (tape-only) are
derived from the catalog where the source's chunks are fully delivered
and the location is dormant; derived rows recompute on every run.
Provenance per file: `reported`, `measured`, `sampled-rate`,
`catalog-derived`, or `sandbox`.

`reported` is the highest: the count the job itself wrote on the file
DID at registration, Rucio's `events` attribute, which the epicprod
payload has set from its own output since 2026-09-06
(RUCIO_REGISTRATION_CONTRACT.md § 1) and which a node harness close's
merged file carries too (NODE_EVENT_DISPATCHER.md, The Package as
built). It comes with the inventory's bulk metadata read at no file
open, is taken before any inference, is never replaced by an inferred
or a sandbox row, and its files take no part in the size classes. The
statements above about the field being unpopulated describe the data
produced before that date, which the other tiers exist for.

The bulk metadata read covers only the files without a final count
(`reported` or `measured`): a final row is never rewritten, so its file
is not read again. On 2026-12-05 the re-read of all 3.1 million delivered
files took 50 of the nightly run's 55 minutes against its 60-minute
limit. A location's latest activity, which orders the run and decides
dormancy, takes its final files from the store, at the time each was
recorded.

The `sandbox` provenance is the planned count from the submission
itself, available for the production team's PanDA path: the task's
sandbox on the PanDA server carries the submission CSV, one row per job
(source file, extension, events per job, chunk index), and the campaign
run script names the outputs from the same row, so a delivered RECO
file maps to its row. The row's count is the file's count except the
last chunk of a source, which holds what remains of the source: the
smaller of the row's count and the catalog total less the preceding
chunks. A size guard withholds the planned count from any file well
under the median size of its location's files planned at the same
count (an input shorter than assumed, a dropped event): such files,
files two submissions named with different chunk sizes, and files with
no size basis keep their existing row and are reported. Sandbox rows
replace inferred rows and never a measured one; every measured anchor
they meet is compared and the disagreements reported. The PanDA server
keeps sandboxes for ninety days after a task ends (EPICPROD_RETRIES.md),
so the pass caches each task's CSV
and environment under `/data/wenauseic/swf-delivery/panda-sandboxes/`
(the submitter's proxy is never written) and a campaign's older tasks
are recoverable only while their sandbox lasts. Hand-run through
`scripts/sandbox_file_events.py` (dry by default; `--apply` writes the
store only). Nothing is written to Rucio and no data file is read.
Results accumulate in a SQLite store
(`/data/wenauseic/swf-delivery/file_events.sqlite`) that the daily
record builder joins at build time, emitting per-PC `arrived_events`,
cumulative `events`, and an explicit `unmeasured_files` count — event
sums are floors wherever measurement is incomplete, and the campaign
view states that coverage. Catalog totals cross-check the assignment
per location.

### The delivery basis

The daily record keeps counts; the delivery basis keeps the files those
counts were summed from. Each applied rebuild writes it from the same
inventory, after the record: one row per delivered file of a mapped
location (`swf_epicprod.analytics.delivery_basis`, store
`/data/wenauseic/swf-delivery/delivery_basis.sqlite`), with its dataset,
campaign, configuration, edition, registration day, size, events, and
its standing in the count:

| Standing | Meaning |
|---|---|
| `counted` | In the count. A counted file with no measured events adds none. |
| `superseded` | A copy of a manifest row that another copy stands for: a later try's, within one try the one registered later, or a measured copy where this one has no measured events. Left out. |
| `after_record` | Registered after the last complete day the record covers; joins the count at the next rebuild. |

The counted events of a configuration and edition, summed from the
store, equal the record's per-edition count of the same build. Files of
a location no task output maps are in no configuration's count and are
not stored. The store is rewritten whole and swapped in with one rename.
The next build reads each stored file's registration time and size from
it (`delivery_basis.registrations`); an unreadable store is reported and
the build reads every file's from Rucio.
A failure to write it is reported in the rebuild's summary
(`basis_error`) and leaves the record as written.

The page of a delivered count (`pcs/status-grids/basis/`) also names the
EVGEN input of the tasks behind the count
(`delivery_basis.evgen_sources`). The tasks are those with an output at
one of the count's datasets, as the record maps a location to a
configuration; a particle-gun task reads no EVGEN file and is left out.
A task's input is the matched Rucio datasets on its own record or, for a
RECO or FULL edition, on the EVGEN record with the same physics tag,
EVGEN tag and sample name, each linked to its Rucio page; a task with
no match gives the /EVGEN path of its request or of that EVGEN record,
marked as not matched in Rucio. The looser fallback `ProdTask.inputs`
takes, an EVGEN record with the same two tags whatever its sample, is
not used here.

It is the tasks' input as PCS resolves it at the request, not a record
of what each file was made from, and it is not in the store. A task
with an event target reads its datasets in name order and stops at the
target, so it may have read only the first, and the match is the
current one, which a later EVGEN registration can extend.

## PCS extensions

1. **Campaign-included expected events per PC** — a validated field on
   the PC's campaign record, set at campaign assembly from the request
   and configuration, adjusted when dispositions change scope. The
   requested count is retained separately; each denominator records
   its provenance tier (included / requested / derived). For 26.06 and
   26.07 this is a one-time curation: prefilled from bound
   configurations and EVGEN input dataset sizes, hand-declared where
   configurations are placeholders, provenance-marked either way.
2. **Events/job in adopted configurations** — the placeholder-config
   backfill (e.g. the association-sweep adoptions), which the events
   metric depends on.
3. **N-way categorization assignment** — the lens labelings a PC can
   carry N of, with the assignment surface. These live on the
   `PhysicsConfig` entity (PCS.md § Datasets), whose first association
   is the requesting-group list seeded from PC-anchored requests.

## Completion

The campaign's completion is stated from the recorded targets against
delivered events, per physics configuration, and rolled up. Where the
intake supplies no target, the record's own evidence supplies one, so
that the statement covers as much of the campaign as the evidence
allows and states the coverage it does not reach. A withdrawn edition
(test-only output, marked on the campaign) keeps its share in the daily
record but leaves the delivered counts; the campaign plan shows the
per-edition split beneath a configuration's delivered total when the
delivery is spread across editions or a withdrawn edition holds a
share, the withdrawn line struck through.

### Derived targets

`scripts/derive_expected_events.py` (dry-run default; rules in
`swf_epicprod/analytics/completion.py`) proposes a target for every PC
in the campaign that has none and writes the proposals through the
expected-events service with source `derived`, one service call per
rule, the rule and its evidence in the comment. Existing
targets of any source are never overwritten; re-running is idempotent.
Rules, in precedence:

- **R1 round closure** — the PC's delivered events close within 3% on
  a round sample size (10M, 5M, 4M, 2M, 1M, 500k, 400k, 200k, 100k)
  and no task is in flight: the round number. Production samples are
  sized in round numbers, and a sample that reached one has reached
  its size.
- **R2 prior campaign** — the same PC's delivered events in the newest
  earlier campaign in the daily record, snapped to a round size. A
  continued configuration is expected at its previous size unless the
  request says otherwise.

A PC matching neither rule keeps no target and is reported as
uncovered. PanDA job counts are not a basis: a task's job total counts
every retry, so a task that delivered one file from thousands of
attempts would derive a target thousands of times its sample size. A
recorded target at or above 10⁹ events is not a sample size; the
script clears such rows with a comment.

### The estimate

The `campaign_completion` analytics member (EPICPROD_ASSESSMENTS.md)
reads the recorded targets of every source — per PC, the best-sourced
target among its edition heads, included over requested over derived,
and among equals the first edition head carrying one, the rule every
denominator reader shares (`completion.pc_targets`) — against delivered
events from the newest daily delivery snap:

- per PC, completion = min(delivered / target, 1); a PC with no files,
  no events, and no task in flight counts as not started (0); a PC
  delivering without a target has no completion and is counted as
  uncovered;
- **PC-weighted fraction** = the mean over PCs with a completion value,
  stated with its coverage (covered of total PCs);
- **events-weighted fraction** = Σ capped delivered / Σ targets over
  targeted PCs;
- the same rollups by physics category and by request priority (with a
  `none` bucket for configurations carrying no prioritized request),
  the target count by source, and the unmeasured-file count, since
  event sums are floors where files are unmeasured.

### The one-line summary

`completion.completion_line` renders the estimate as one summary, broken once after the covered population:

```
26.07: ~40% complete, the mean completion over 363 of the campaign's 538 physics configurations: 259 with an event count target, 60 with explicitly requested count and 199 derived (guessed), plus 104 not started;
175 physics configurations have delivered data but no event count target, so their completion is unknown and they are left out of the average · 133 physics configurations complete · Delivered since Jul 13: 498M events, 283 TB
```

The line states the PC-weighted fraction and exactly what it is the
mean of — the PCs with a target, by provenance, plus the PCs not
started — and what it leaves out, then the PCs complete (≥ 97% of
target) and the delivered totals since the campaign's first recorded
arrivals. It is the `line` field of the member block; the production
home completion panel (surface 4 below, served as a cached product)
shows only its delivered-totals tail (`delivered_summary`), the
by-priority table carrying the rest.

## Surfaces

1. **Campaign plan list** (PCS): the Physics Configurations page's row
   spine, scoped to one active or future campaign's included and
   proposed PCs, with **target events as a number column** — filled
   where set, visibly missing where not. This page is the curation
   surface for the denominator (per-row entry, bulk prefill for the
   backfill) and makes campaign membership explicit before production
   exists. Targets are set by the physics analysis coordinators and
   operations, as priorities are (swf-monitor docs/AUTHORITY.md); other
   accounts see them without the controls. The list of PCs with targets
   constitutes the campaign's machine-readable production plan and the
   input to future automation. For a campaign the completion record covers, each row
   also carries request priority, delivered events, completion
   fraction, and status (complete / below target / not started / no
   target), with priority and status filter rows — joined from the
   campaign-completion cached product, never built in the request
   path. A per-configuration view (`view=pc`) rolls the list up to one
   row per PC — the campaign completion table the home panel's counts
   link into; the edition view remains the target-curation surface.
   A background-mixed configuration's row names its background tag in
   the configuration cell (Torre Wenaus, 2026-10-22, on Sakib Rahman's
   report that the plan did not tell the two apart): its physics,
   process, beam, Q², additional details and generator columns read as
   its unmixed sibling's.
   A row's link opens the configuration's current work: its newest
   task in the campaign that is not a past-output record, whichever
   edition it is on. The row's target and delivery stay those of its
   representative edition, so a configuration continued on a patched
   release (lAger 3.6.1: delivered on 26.07.1, composed again on
   26.07.3) shows the delivery and opens the new task. The new task's
   readiness reads the same target, so its edition needs none of its own.
   The page carries the campaign's last-7-day arrivals quilt and
   accrued-files stack (the snapper embed), pruned to the active
   filters; its click-through opens the campaign view with the same
   filters carried.
2. **Snapper campaign view**: one campaign shown at a time, selected
   by tab, defaulting to the current campaign; the window opens at the
   campaign's first recorded delivery. The primary display is the
   arrivals quilt: stacked per-configuration daily arrivals, one color
   per PC, production bursts visible as attributed bumps. Cumulative
   series (absolute, and fraction of target where events are known)
   are a secondary family, off by default. Curves draw only from the
   daily registered-basis record, so the plotted series ends at the
   last complete day and never mixes bases with the live
   placement-checked component, which feeds the cut cards. Lens
   factorization applies over the quilt as the noise-reduction knob. The cut card provides the drilldown, from a group to
   its samples with completion to each sample's PCS dataset page. The
   lens and campaign are carried in the URL, so a group's view is a
   bookmarkable link. The view is a report-page preset over the existing scope
   machinery. It also accepts the campaign plan's filter parameters
   (priority, status, process, ...), narrowing the plotted
   configurations to the plan page's slice with the restriction stated
   on the page and carried through the cut and window stepping.
3. **Ops dashboard embed**: the existing snapper embed carrying the
   delivery curve family, click-through to the campaign view.
4. **Production home completion panel**: a framed panel per current or
   producing campaign — the delivered totals linking to the campaign
   view, over a table of completion by request priority
   (priorities 1–3, no priority, all: configurations below target /
   not started / without a target / complete). Each count links into
   the campaign plan list carrying the matching priority and status
   filters.

5. **Production status grids** (PCS, `pcs/status-grids/`, under Data):
   Sakib Rahman's request (epic-prod-ops, 2026-10-20) for a summary
   report with grid views that identify missing configurations, showing
   whether each input is registered and how much output exists, after
   his registration-and-production report for 26.07. The page has three
   levels, each in the URL, and every level shows grids, as the report
   does. The summary (the default) gives the campaign's counts, a table
   of the physics areas, the grid of every family with samples missing
   or registered and not produced, by area, and the configurations no
   EVGEN path reaches. An area (`area=`) shows the grid of each of its
   families, the families with something missing first. A family
   (`family=`) shows its grid alone. A family is an EVGEN path without its beam and Q²
   segments, its grid beam energy against Q² range. A family binned in
   Bjorken x (`x_1e-4to1e-3`) runs one beam per species, so it is the path
   without its species, beam and x segments, its grid species and beam
   (`ep_noradcor 9x130`) against x range. Sibling families under one
   generator version (`EXCLUSIVE/DDVCS_ABCONV/EpIC1.1.6-1.0/edecay/hminus`,
   `.../mudecay/hplus`) are one grid: the family is the path through the
   version with the segments its members share, and the segments that
   differ lead the row (`edecay/hminus 10x100`); an x-binned family is not
   merged with a Q² one. A single-particle
   family is the particle, its grid energy against angle. A cell is one
   EVGEN sample and reads delivered / target events on its latest edition
   with events delivered, which it names (a sample delivered on 26.07.1
   and 26.07.3 reads 26.07.3's events, not their sum, and its state and
   the page's totals follow; the campaign plan keeps the sum), coloured complete,
   below target or without one, registered and not produced, or missing
   (a configuration of the campaign with nothing delivered and its EVGEN
   sample not registered); a combination no sample or configuration
   names is grey. Registration is a second fact on the cell: a sample
   delivered from an input never registered says so. A cell with events
   delivered opens the delivery basis of that configuration and edition
   (`pcs/status-grids/basis/`): the Rucio datasets its count was summed
   from, each with its counted files and events and the files left out,
   then the file list, by dataset, as CSV, and as root:// addresses to
   pass to an analysis (the counted files' replicas on the production
   disk, `services.ROOT_URL_RSES`, looked up in JLab Rucio at the
   request; a counted file with no available replica there is left out
   of the list and has an empty address in the CSV that carries them).
   That page shows only what
   the count used and links the data page of that edition, where every
   dataset of the configuration is listed. Another cell opens the data
   page of that edition directly. `pc=` on the grids page opens the
   family grid holding that configuration's cell and outlines the cell;
   the find page (`pcs/find/`) links it, and the delivery basis of a
   cell with events delivered, from every produced dataset's row in the
   dataset's campaign and from every configuration Jev ranks in the
   current campaign, read from the stored grids
   (`status_grids.cells_by_configuration`). A sample reaches its configuration
   through the EVGEN-stage record that matched it in Rucio, through the
   produced output (`/RECO/<v>/<config>/<tail>` is made from
   `/EVGEN/<tail>`: the EVGEN convention map, retry segments folded),
   or through a request that names it; a production mixed with
   backgrounds is a family of its own, named with its background chain,
   and its registration is the signal sample's. Configurations reached by
   none of these are listed on the summary. Delivery and targets are the
   campaign plan's own (the completion product). The grids are a
   cached product (`status_grids:v3:<campaign>`,
   `swf_epicprod.analytics.status_grids`) rebuilt behind the page
   hourly; its inputs refresh nightly. The summary prints as a report.

Candidates not committed in this plan: delivered-dataset arcs as
episodic lanes (a tile per dataset from first arrival to fully
placed), and the disk/tape/capacity presentation.

## Delivery sequence

Each step is a functional delivery and release boundary:

1. PCS: the expected-events field and the campaign plan list, making
   target curation live; then the 26.06/26.07 target curation pass.
2. The delivery component: publisher on the catalog-sync chain, plus
   the backfill builder producing the 26.06/26.07 daily record.
3. The Snapper campaign view: lens projection in the provider, the
   campaign tabs and preset, the delivery cut card.
4. The ops dashboard embed placement.
5. Completion: derived targets, the completion member, and the summary
   strip.

Categorization assignment (extension 3) can land any time after step
2; lenses apply retroactively by construction.
