# PCS — Physics Configuration System

PCS is the Physics Configuration System within **epicprod**, the ePIC automated
production system. PCS manages the configuration and campaign records that
epicprod uses to submit, monitor, retry, and account for production work through
PanDA and Rucio.

PCS is one subsystem, not the whole production system. The broader epicprod
system includes the task catalog, PanDA monitor views, production operations
agent, Rucio lineage/update flows, payload-log retrieval, alarms, system-status
checks, and external access through the production web face. PCS supplies the
structured physics/configuration layer for that system: tags, datasets,
production configs, production tasks, and request/catalog linkage. The
system-level description of the whole WFMS, above these implementation docs,
is <https://epic-wfms-docs.readthedocs.io>.

**URL:** `/swf-monitor/pcs/`

## What It Does

Production configuration is organized as **tags** — named parameter sets that capture the settings for each stage of the simulation pipeline:

| Tag Type | Prefix | What It Captures | Example |
|----------|--------|-----------------|---------|
| **Physics** | p | Process, beam energies, species, Q2 range | p2004 — DIS 5x41 |
| **EvGen** | e | Generator name and version, backgrounds | e1 — pythia8 8.310 |
| **Simulation** | s | Detector sim version, background config | s1 — npsim 26.02.0 |
| **Reconstruction** | r | Reco version, calibration, alignment | r1 — eicrecon 26.02.0 |

Physics tags are grouped by **category**, reflected in their numbering: Single Particle tags are p1xxx, DIS are p2xxx, DVCS are p3xxx, SIDIS are p4xxx, Exclusive are p5xxx, and Background are p6xxx.

The system is seeded with configurations from the [26.02.0 production campaign](https://eic.github.io/epic-prod/FULL/26.02.0/): physics, evgen, simu, and reco tags derived from that campaign's datasets. The live tag counts grow as new configurations are added.

A fifth tag type, **background** (`k`), captures a named, versioned background configuration (beam-gas, synchrotron radiation, or overlay samples) independent of any physics signal. It is implemented and optionally composed into a dataset — see [Background Tag](PCS_BACKGROUND_TAG.md).

## Tag Lifecycle

```
draft  ──►  locked
```

- **Draft** — editable. You can modify parameters or copy from other tags. Every issued identity is permanent.
- **Locked** — immutable. One-way transition. Ensures reproducibility: once a tag is used in production, its meaning never changes.

A draft can be edited or locked by its creator or by a holder of the ops role. Anyone can copy any tag to create their own variant.

During alpha commissioning all tags remain draft and the lock requirement for datasets and submission is lifted; see [Commissioning Relaxations](COMMISSIONING_RELAXATIONS.md) for the current relaxation and how it is re-tightened.

## Using the Tag Panel

The main interface is the **panel view** — a split-pane layout with a tag browser on the left and detail/edit panel on the right. Access it from the PCS dropdown in the nav bar (Physics Tags, EvGen Tags, Simu Tags, Reco Tags).

### Browsing

- **Arrow keys** navigate the tag list (keyboard focus is on the list at page load)
- **Search box** filters by any text in tag name, description, category, or parameter values
- **Status pills** filter by draft/locked
- **Creator pills** filter by who created the tag (appears when multiple creators exist)
- **Parameter dropdowns** filter by distinct values of each parameter (e.g. filter physics tags to only `beam_species=eAu`)
- **Clear** button appears when any filter is active; resets everything

### Viewing

Click any tag to see its full detail on the right: description, creator, and all parameters.

### Creating

Click **New Tag** to enter create mode. The form shows required fields (marked with *) and optional fields. For fields with known values, a dropdown offers choices; select "Other..." to enter a free value.

While creating, click any existing tag in the list — its values fill in as suggestions (grey italic). Fields you've already edited show a yellow suggestion bar instead of overwriting, so you can compose a new tag from pieces of existing ones.

The title shows the predicted next tag number (e.g. "New Tag p1020"). The actual number is assigned on save.

### Editing

Your own draft tags show an **Edit** button. Editing works in the same panel — no separate page. Changed fields appear in dark green. The Save button stays disabled until you actually change something, and re-disables if you revert all changes.

While editing, click other tags to see suggestion bars for differing values. Click "Apply" to adopt a suggested value.

### Copying

Any tag (yours or others') has a **Copy** button. This fills the create form with all values from the source tag, sets you as creator, and lets you modify before saving. Useful for creating variants of existing configurations.

### Locking and Disposition

Your own active drafts show **Lock**. **Disposition & history** records retirement, invalidation or supersession with a reason, while retaining the identity and its links permanently. See [Permanent identities](PCS_PERMANENT_IDENTITIES.md) for the database guarantees and recovery procedure.

## Tag Numbering

Tag numbers are auto-assigned. You never pick a number manually.

- **Physics tags**: `category digit * 1000 + global suffix`. The suffix increments globally across all categories, so numbers within a category may have gaps (e.g. p2001, p2005, p2020). This is expected.
- **EvGen/Simu/Reco tags**: Simple sequential increment (e1, e2, ... / s1, s2, ... / r1, r2, ...).

All counters are managed atomically via PersistentState to prevent conflicts.

## Parameter Schemas

Each tag type has required and optional parameters defined in `pcs/schemas.py`. Adding a field there makes it appear in forms and validation — no database migration needed.

**Physics (p):**
- Required: `process`, `beam_energy_electron`, `beam_energy_hadron`
- Optional: `beam_species`, `q2_range`, `decay_mode`, `hadron_charge`, `coherence`, `model`, `polarization`, `notes`

**EvGen (e):**
- Required: `generator`, `generator_version`
- Optional: `signal_freq`, `signal_status`, `bg_tag_prefix`, `bg_files`, `notes`

**Background (k):**
- Required: `background_type`
- Optional: `bg_source`, `bg_mechanism`, `bg_generator`, `beam_energy_electron`,
  `beam_energy_hadron`, `beam_species`, `cross_section`, `signal_freq`,
  `signal_status`, `bg_tag_prefix`, `bg_files`, `evtgen_file`, `notes`

**Simulation (s):**
- Required: `detector_sim`, `sim_version`
- Optional: `background_config`, `digitization`, `notes`

**Reconstruction (r):**
- Required: `reco_version`, `reco_config`
- Optional: `calibration_tag`, `alignment_tag`, `notes`

## REST API

Base URL: `/swf-monitor/pcs/api/`

Tags support list, create, get, update (draft only), and lock. Replace `{type}` with `physics-tags`, `evgen-tags`, `simu-tags`, or `reco-tags`.

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/{type}/` | List tags |
| POST | `/{type}/` | Create tag (number auto-assigned) |
| GET | `/{type}/{number}/` | Tag detail |
| PATCH | `/{type}/{number}/` | Update draft tag |
| POST | `/{type}/{number}/lock/` | Lock tag (permanent) |
| POST | `/{type}/{number}/lifecycle/` | Record disposition with reason and optional replacement |

Physics tag creation requires a `category` field (digit). Tag numbers are always auto-assigned.

`DELETE /pcs/api/prod-tasks/<name>/` deletes a task as the compose page's Delete does: only a draft (anything else is refused with 409), a trial's own dataset with it, and one `task_delete` action-stream record naming who deleted it.

### Production Tasks — submission artifacts

A single read-only endpoint regenerates a task's submission artifact from current PCS state on every call (no DB writes):

```
GET /swf-monitor/pcs/api/prod-tasks/command/?name=<task_name>&fmt=<format>
```

| `fmt` | Content-Type | Contents |
|-------|--------------|----------|
| `condor` | `text/plain` | env-prefixed `submit_csv.sh` command |
| `panda` | `text/plain` | `prun` command |
| `jedi` | `application/json` | `taskParamMap` for `Client.insertTaskParams()` |
| `dump` | `application/json` | Full view: task + dataset + all four tags + prod config + effective config |

The parameter is named `fmt` because DRF reserves `format` for its own content-negotiation.

### `pcs-task-cmd` — the CLI wrapper

`scripts/pcs-task-cmd` is a stdlib-only Python client over the endpoint above. It is the recommended way for production operators and automation scripts to fetch submission artifacts — no Django import, no DB credentials.

```bash
pcs-task-cmd <task_name> --format {condor|panda|jedi|dump}
```

Environment:

| Variable | Default | Purpose |
|----------|---------|---------|
| `SWFMON_URL` | `https://epic-devcloud.org/prod` | swf-monitor base URL |
| `SWFMON_TOKEN` | *(unset)* | Optional DRF token for non-public deployments |

Examples:

```bash
# Inspect everything about a task
pcs-task-cmd group.EIC.26.02.0.epic_craterlake.p3001.e1.s1.r1 --format dump

# Submit to JEDI (requires a valid PanDA auth context: proxy or OIDC token)
pcs-task-cmd <name> --format jedi | python -c '
import json, sys
from pandaclient import Client
print(Client.insertTaskParams(json.load(sys.stdin)))
'

# Inspect what would go to PanDA prun
pcs-task-cmd <name> --format panda

# Get the env-prefixed Condor command (pipe into bash)
eval "$(pcs-task-cmd <name> --format condor)"
```

## Datasets

A dataset is the concrete production unit: one sample, produced by a single task and registered as a single Rucio dataset. Its identity composes the classification tags with any sample-variant discriminators into one name, which serves as both the produced Rucio dataset name and the PanDA task name (`outDS`).

```
{scope}.{detector_version}.{detector_config}.{physics_tag}.{evgen_tag}.{simu_tag}.{reco_tag}[.{background_tag}][.{sample_name}]
```

Examples:

```
group.EIC.26.02.0.epic_craterlake.p3001.e1.s1.r1
group.EIC.26.02.0.epic_craterlake.p1141.e37.s1.r1.45to135deg
```

The version segment is the detector version: it describes the conditions of the produced data. Campaign membership is bookkeeping for production operations and does not rename the dataset identity. Reproducibility locking of the composed tags is enforced at submission prep, not at composition; during alpha that requirement is relaxed (see [Commissioning Relaxations](COMMISSIONING_RELAXATIONS.md)).

Because the version segment is part of the identity, each campaign's realization of a sample is its own dataset row — its **edition**. The campaign-invariant identity behind the editions is the **physics configuration**: physics tag + evgen tag (+ background tag) + sample variant — the thing the system is named for, what a requester asks for, and what a disposition decides about ("family" in earlier notes; distinct from a production config, the execution workflow settings). The simu and reco tags are not part of it: they are campaign-supplied software, bound per edition along with the detector config and version segment. A generator version bump deliberately breaks the physics configuration — that is a replacement, recorded with `replaced_by`.

No tag is ever a placeholder that reads as real software. Every intake and import binds the simulation and reconstruction pair whose parameters name the release in the version segment (26.07.1 carries s9.r9, `npsim 26.07.1` and `eicrecon 26.07.1`), minting the pair in the release ladder's form when it is absent (`campaign_stage_tags`); s0 and r0 keep their one meaning, EVGEN-stage request material. The evgen tag is the one the source names — the generator and version derived from the path or the release — and where nothing recorded them the edition carries an unrecorded sentinel that says so in its parameters and its description (`evgen_unrecorded_tag`), never a real tag's version. The 26.07 family was rebound to this rule on 2026-09-08 (`rebind_anchor_editions`; each edition's change in `metadata['rebind']`, one `edition_rebind` action record), which replaced the e1.s1.r1 import and intake anchors on 618 editions; a renamed edition still answers to its former name, from that history. The same repair scoped to one evgen tag (`evgen_tag`, run by `scripts/rebind-evgen-tag.py`) replaces a tag its sources do not name: on 2026-11-27 the 16 editions of e55 (`pythia6 6-eic`, bound to two pythia6-eic releases) took e112 (pythia6-eic 1.0.0) and e113 (pythia6-eic 1.3.0), and e55 was retired. With `--edition` the script bounds the run to named editions (`editions`), reads the family from each, and refuses, writing nothing, unless every one of them takes a tag its source names (an s1 or r1 anchor on a named edition is replaced in the same run, as in any run); it is for a correction that concerns a few records on a tag many others carry. A request row's s0.r0 lasts until the row is about to run: submission and trial composition bind the release pair first (`prodtask_bind_release_tags`, an `edition_bind` record), so the attempt is named and the output registered under the tags of the software that produced it, and nothing submits as s0.r0.

The physics configuration is an entity (`PhysicsConfig`), added when PC-level associations arrived (requesting groups; categorization lenses to follow). Each PC carries a minted short label in the tag vocabulary (`pc147`) — its name in URLs, UI, and service calls — and a canonical identity key computed only by `pcs/physics_config.py`. The identity key uses the semantic evgen identity (generator, version, radiation), not the e-tag label, so editions of one PC merge across campaigns even when their e-tag numbering differs. Rows are created and bound automatically as editions save — composition implies the configuration; nothing else creates one — and every edition carries a `physics_config` reference, so an edition is a physics configuration × campaign. The PC page (`/pcs/config/<label>/`) presents the identity read-only and is the curation surface for associations, which are set only through the service layer with a required comment and append-only history. The intended end state is an edition slimmed to the PC reference plus campaign-supplied bindings; identity fields on the edition remain until every consumer reads them through the reference.

Two dataset fields plan the configuration's future across campaigns:

- `propagation` — this edition's disposition, consumed at next-campaign creation: `continue` (default; mints the successor edition), `hold` (stays in the catalog, no next-campaign production), `final` (produced this campaign, then the configuration ends). Operators flip states, sometimes by approving an AI proposal; ingest never does.
- `replaced_by` — composed-name reference to the successor configuration when a retirement has a designated replacement (campaign-level changes such as an energy migration). A name reference, not a foreign key: the successor may not be materialized yet.

A physics configuration retired in campaign N is one whose N edition is `final`; one new in N has no N−1 edition. The campaign-over-campaign delta (continued / held / retired / replaced / new) is computed from these fields and feeds the campaign narrative and generated summaries ([EPICPROD_NARRATIVES.md](EPICPROD_NARRATIVES.md)).

Campaign lifecycle labels (`current`, `last`, `past`, `future`) are stored, singular, and human-owned: `current` is one campaign — the working catalog. **Producing** is derived, never stored: a campaign with Rucio arrivals inside `campaign_producing_window_days` (SysConfig, default 3) gets its own catalog tab ("26.06.0 · producing") for as long as data flows, whatever slot it occupies. The producing tab carries the one-click rotation — "Make <campaign> current" — which atomically promotes it while the incumbent current becomes last and the incumbent last becomes past (`campaign_promoted` event). Detection is automatic; the transition is always a human click. A campaign renamed before any work is placed in it (the future campaign 26.09 became 26.12 on 2026-12-08) takes `scripts/campaign-rename.py`, which refuses a campaign that holds tasks or datasets and carries its open plan proposals to the new name.

Every disposition change records why. `dataset_propagation_set` (`pcs.services`; REST `POST /pcs/api/datasets/propagation/`) requires a free-text **comment** — the reason and its source together ("10×130 replaced by 9×130 per PSC meeting 2026-07-08") — and appends an entry (state, previous, comment, changed_by, changed_at; when the successor reference is touched, `replaced_by` — the new value, empty on an explicit clear — and `previous_replaced_by` when it changed) to the identity's append-only `metadata['propagation']['history']`; the column mirrors the newest entry, and every flip is unwindable from its own history entry. The successor reference is set with `replaced_by`, left untouched when empty, and blanked only by the explicit `clear_replaced_by` flag. Disposition proposal batches are named `<next-campaign>-dispositions-<YYYYMMDD>`, with `<next-campaign>` the full three-segment version (`26.07.0`, never `26.07`) — the batch name is where the successor campaign's name enters the system, becoming the campaign row and the version segment of every edition it mints; the catalog's Future tab derives the likely next campaign from pending batches so the coming transition is visible before the campaign row exists. One call covers a single dataset or a bulk selection and logs exactly one `dataset_propagation_set` action-stream event carrying the changed count, the comment, and the selecting filter — never one event per dataset. The catalog's bulk bar drives it: filter to the target set, select all, choose the state, enter the comment (prefilled with the user's last, remembered per user). Rows with a non-`continue` disposition carry a badge in the catalog list.

The Rucio DID adds the scope prefix and a block suffix: `group.EIC:...r1.45to135deg.b1`. Block `.b1` is always present. Blocks are the planned subdivision of a large dataset (`.b1`, `.b2`, …), with Rucio datasets kept to a manageable file count (100k cited as Rucio's limit; data management prefers fewer per dataset). PCS records blocks and adds one by hand (Add block); nothing subdivides automatically yet, and jobs register into the path-named JLab Rucio datasets (`swf_epicprod/output_datasets.py`), which carry no block. The logical task name is the dataset name without the `.bN` suffix.

The detector-version identity and the sample variants below are extensions to the dataset model, defined here.

### Linking to datasets

The compose view is the canonical surface for reaching a dataset from any
other page: link `/pcs/datasets/compose/?selected=<dataset_name>` with the
composed name as the link text. The pk detail route
(`/pcs/datasets/<id>/`) is not a linking target — numeric ids carry no
identity, and composed identity governs URLs and API references
throughout (the convention already applied to task URLs).

The compose page carries the campaign's tasks and editions as light
inline entries, the heavy fields hydrated on open: a task's submission
spec, cached commands, overrides and PanDA association rows, a
dataset's tag parameters, all come from the `compose-detail` routes
when an item is opened; only the item the URL selects carries its own
on the page. What is computed per task for the list (readiness,
priority) reads the campaign plan and each edition's standard
configuration once for the page, never once per task. The task list's
rows go out as facts (`pcs.views._compose_task_row`, one small JSON
list) and the list partial's script builds their markup, so the server
renders no row and the campaign's tasks are loaded once. This is the
rule the page keeps: 2026-09-16 the tasks blob had grown to 4 MB and
the render to 24 s and 3,200 queries for 1,100 tasks, the third time
the page had grown this way; the light-entry rule, the once-per-page
reads and the rows as facts took it to 3.9 MB, 4 s and 19 queries, of
which the editions blob is 1 MB and the row facts 1.5 MB. The datasets
compose page keeps the same rule: an edition's entry names its tags by
id and label, and the page resolves a tag's description and parameters
from its one list of tags (`allTags`); embedding each tag's document
per edition had made that page 7.4 MB and 7 s for 6,500 editions, now
4.2 MB and 3 s.

### Composed-name Suffixes

PCS separates the logical composed name from dynamic physical suffixes. The logical name is the stable PCS dataset/task identity. Physical PanDA and Rucio names may append suffixes so repeated submissions and Rucio block subdivisions have unique names.

Known dynamic tokens:

- `kN`: optional background-tag segment. It appears immediately after the `.pN.eN.sN.rN` tag run and is part of the logical PCS identity.
- `.tryN`: terminal PanDA/JEDI attempt suffix. This is the physical-attempt naming feature that lets one logical campaign task produce multiple concrete PanDA tasks without output-name collision. Attempt 1 has no suffix; attempt 2 is `.try2`.
- `.bN`: terminal Rucio block suffix. It is not part of the logical PCS identity or PanDA task name.
- `.trial`, `.trialN`: the trial of a configuration (Trials, below). Unlike the two above it belongs to the logical identity, not to transport, and is therefore never stripped by default — stripping it would collapse a trial onto the configuration it proves, and a trial is a standing task of its own. The first trial is the bare `.trial`; further trials number from 2.

The canonical physical order is:

```
logical[.trialN][.tryN][.bN]
```

Examples:

```
logical             -> logical PCS identity, first PanDA attempt
logical.b1          -> block 1 of the first attempt
logical.try2        -> second PanDA attempt
logical.try2.b1     -> block 1 of the second attempt
```

Interpretation strips registered terminal suffixes from right to left. Thus `logical.b1` and `logical.try2.b1` both resolve back to logical identity `logical`, with parsed block/attempt metadata. The trial suffix is registered separately and stripped only when a caller asks for it, so `logical.trial.b1` resolves to `logical.trial`. The implementation lives in `pcs/name_tokens.py`; new dynamic suffixes belong there first, then in this section, so name parsing does not fragment across services.

### Trials

A trial is a small, real run of a composed configuration, produced by the path production uses: the requesting group's tags, their input, the production payload, the production submission path, real registered output. It differs from the production run of that configuration in three things and nothing else — its scale, where its outputs land, and that it counts toward no physics.

The trial is offered to the group whose configuration it is. What role it serves for them — a check that the configuration is what they asked for, the sample their benchmarks first run over, the evidence behind their own sign-off — is for them and production to settle, and is not decided here.

**Identity.** A trial is a standing task of its own, not the production task wearing trial apparatus, so it takes its own composed identity: the configuration's name with the trial suffix, `group.EIC.26.07.1.epic_craterlake.p2340.e1.s1.r1.trial`, then `.trial2` and `.trial3` for the variants a configuration needs before it is right. Being its own name it is its own dataset, task and completion unit: it completes, validates and accounts entirely on its own and touches nothing belonging to the configuration it proves.

**Composition.** `pcs.trials.compose_trial` mints a trial from an existing task, carrying that task's tags, campaign, request and requestor unchanged, and binding a production configuration and an input where the source carries neither — the normal case for a configuration PCS adopted from PanDA by name match rather than composed itself. The trial number and its settings live in the dataset's `metadata`, and `build_dataset_name` derives the composed name from the trial number on every save, so the name and the record cannot drift apart. It carries the source's overrides except those that belong to the source's own run: its sample's output namespace and the site feeders' markers (`production_sample_prefix`, `google_production`, `perlmutter_production`), a site's input-staging record (`site_input`), the source's placement (`panda_site`, `placed_by`), since a trial runs where it is composed for, and the source's recorded output datasets (`outputs`, `output_refs`), since a trial writes only under its own root. The Event Service setup (`event_service`) is carried, and so is a production sample's record (`metadata['production_sample']`), which names its gun's angular range and its generation plan. The source task and its dataset are not modified. Composition asks the source to be able to make its run, but not for what only the campaign plan supplies: a trial needs no event target and no priority, and no per-job event count, since it sets its own (Scale and outputs) and is how that count is measured. The same holds for the trial task when it is locked and submitted.

**Composing one.** Trial on a selected task of the compose page opens a dialog with the event count, 100 unless changed, an optional events per job, and an optional site; a blank site leaves the trial unplaced, and submission places it on the recommended production queue (Torre Wenaus, 2026-12-08: "specifying site is optional. yes, ev count should be settable."). A blank events per job takes the estimate the dialog shows with its basis (Torre Wenaus, 2026-12-08: "offer a per-job ev count on the ui. if not specified, you estimate and set it."). An Event Service task's dialog has no events per job, since its trial is one Event Service job. The same action is `POST /pcs/api/prod-tasks/<name>/trial/` with `events`, `events_per_job` and `site`. The request list shows each request's trials, those of its configuration and those composed from its own tasks, with their state.

**Scale and outputs.** A trial runs its own event count, 100 by default, against the real input. Within one job's events it is one job of its manifest at that count. A larger trial runs as a task of jobs (Torre Wenaus, 2026-12-08: "for a large evcount, i think it should partition jobs suitably, run as a task."): the manifest's first rows that hold its events, one job each at the per-job count, the last cut to the remainder and keeping its place in its input file (`pcs.commands.trial_rows`); a trial asking more events than its input holds runs all of it. The per-job count is the one given at composition; else the configuration's `events_per_job`; else the edition's measured cost (Cost) over the configuration's target job length, two hours where it sets none (`pcs.trials.estimate_events_per_job`); a task's own per-job override bounds the estimate. The trial records the count and its basis in its `metadata`.

A larger trial whose configuration has none of these is measured first. Its submission composes and submits a trial of 100 events of the same configuration, which records the cost, and the larger trial waits; its Submit button reads "Waiting for its timing". When the cost is recorded, the larger trial takes its per-job count from it and is submitted with the submitter's placement (`release_trials_awaiting`, a `prodtask_trial_release` record).

A trial's outputs land in one directory per level under its own root, `epic:/TEST/trial/<trial name>/<FULL|RECO|LOG|EVGEN>/`. The root cannot be mistaken for production. There is one root per trial because the payload names an output by its directory and input file, so a shared root would give every trial of a configuration the same DID. The trial's name carries its tags, so the production physics tree is not repeated beneath it: repeated, it pushed file names past Rucio's 250-character limit (trial 40354, 2026-09-30). Everything a trial registers carries a lifetime, two weeks by default. What survives a trial is the acceptance and the record, not the data.

This is deliberately unlike a payload canary, which flattens its output into one dataset and skips the log upload because nobody reads what it produces. A trial keeps the production levels as separate datasets and uploads its logs the way production does, because the path production uses is the thing a trial exists to prove. Everything is on for a trial whatever its configuration says: its submission spec sets the job environment so that FULL and RECO (and a generated EVGEN) are registered through Rucio, and the output datasets created at submission are derived from that same environment, and the logs are uploaded, and the job sends its payload report to the report channel, which otherwise carries Event Service jobs only.

**Submission.** `submit-evgen-task.py --trial` submits a trial as one job, or a larger trial as a task of its rows, whose jobs retry as production's do, with the trial settings riding as an environment prefix on the dispatcher command; the dispatcher passes them to the payload, which routes the outputs and applies the lifetime. The processing type and owner stay production's, and the trial records its PanDA task back to PCS like any other task. Only PCS knows it is a trial, from the suffix in its name.

**Event Service.** A trial of an Event Service task runs as Event Service: the task's own shape over its own input, at the trial's event count, as one job (`production_es.trial_settings`). A particle-gun sample runs the first events of its generation plan; a sample over registered EVGEN input runs the first events of its first file, as one segment at offset 0. It registers what Event Service production registers, the RECO its closes merge, in `<trial root>/RECO` with the trial lifetime: the root and lifetime reach each unit through the sandbox's environment file, and the dispatcher's `es-production` mode takes that dataset as the task's declared output. A test of Event Service at a queue is a trial of an Event Service task composed for that queue, never a production sample, whose outputs are production by design.

**Cost.** A trial's job runs a known event count through the production path, so its payload report is the measurement the production team's timing script takes by hand, from the run itself: the fixed seconds a job spends before simulation, the seconds per event across simulation and reconstruction, and the FULL and RECO kilobytes per event. When the report is swept in, the cost lands on the edition the trial proves, `metadata['cost']`, naming the trial and the job (`record_trial_cost`, a `trial_cost` record). The manifest builder derives events per job from it and the config's target job length, (3600 × hours − fixed) / per event, where the config sets no `events_per_job`; a task's own override bounds the result either way.

### Sample Variants

The tags carry the physics. They do not distinguish samples that share a physics configuration but are produced as separate datasets. Single-particle production illustrates this: a particle and energy define the physics tag (`particle`, `gun_energy`), while each angular range (`3to50deg`, `45to135deg`, `130to177deg`) is generated as its own dataset and task. The angular range is a production discriminator, not a physics parameter, so it is not a tag.

A sample variant attaches such a discriminator to a tag composition at the dataset level. A variant is a `(name, submit_params)` pair: a short name that becomes the trailing component of the dataset name, and the submission parameters that produce that sample (for an angular range, the gun angle bounds). Each variant materializes as a distinct dataset and task; the variant name is the only segment distinguishing them. The name is the literal discriminator value, `45to135deg`. On catalog import it is taken from the source path; in the panel a user enters it. The panel is the datasets compose page's Sample variant field, which writes `sample_name` through `POST`/`PATCH /pcs/api/datasets/`; a particle gun's variant is checked there for the `<N>to<M>deg` (0 ≤ N < M ≤ 180) or `eta<value>` form its submission reads, and a composed name another edition holds is refused.

A tag composition that defines a variant list materializes as its variants, and the bare-tag dataset is then a template rather than a produced unit. A composition with no variants is itself the produced dataset; most compositions have none.

Generality is bounded: a variant is a single named sample with its parameters, not a set of independent dimensions the system multiplies out. Two production axes are expressed by naming each resulting sample, not by a composable key-and-value syntax in the name.

A small ES production sample is a whole task with its own sample discriminator,
event target and RECO namespace. `pcs.production_samples.compose` copies the
source particle-gun configuration, fixes a finite event budget,
and places the new task through normal image admission. The source task is
unchanged. The first implementation accepts an internally generated particle
gun without background mixing and retains RECO only. Its new sample stem gives
it fresh random streams; all possible range-start seeds are checked against the
source's original chunks. The sample metadata records the original angular
setting separately from the new identity. A registered JSON generation plan
supplies JEDI's event ledger and records the physics and seed provenance; it is
not an EVGEN physics file. Its event metadata equals the whole-task budget.
Fine-grained ES uses the direct pilot's worker credential; no live proxy is uploaded in
its sandbox. Explicit bounded placement may commission an ES queue while its
registry state stays commissioning and its automatic front remains disabled.

Outputs have normal production metadata and no trial lifetime. Range reports
and registered event totals establish coverage; there is no fixed CSV-row output
inventory because ES closes aggregate ranges. Row-based residual reruns are
refused. Unfinished ranges remain with the task's ES recovery. Commissioning
acceptance requires exact event coverage, registration and normal-reader checks
before accepting the sample as usable production.

**Parsing.** The name is read positionally, not by splitting on `.`. The tag run `.p<n>.e<n>.s<n>.r<n>` occurs once and anchors the name; a `.k<n>` segment follows when present; the remainder is the sample name, taken verbatim and permitted to contain periods (`ma_0.1`). Registered terminal suffixes such as `.try<n>` and `.b<n>` are stripped first by the central suffix utility. Two reserved-token rules keep the parse unambiguous: a sample name's first segment must not match `k<n>` (the background tag) and its last segment must not match a terminal suffix token such as `try<n>` or `b<n>`. Discriminator values satisfy both.

Within one tag composition a sample name is unique. Identity, the duplicate check, and the completion unit all key on the tags together with the sample name; that unit is what completes and triggers validation (see [Validation](EPICPROD_VALIDATION.md)).

**Uniqueness enforcement.** The composed name is unique across the catalog, enforced by monitoring rather than a DB constraint: direct-to-PanDA auto-intake derives a discriminating sample (or flags an unguardable collision) before creating a dataset; the identity resolver refuses an ambiguous name with the candidate list and resolves a pre-repair bare name to its sample-suffixed descendants; and the `composed-name-integrity` System page collector alarms above zero collisions, buffering a Capcom notice while broken. The invariant, its 2026-08-11 restoration, and the enforcement design are in [PCS_COMPOSED_NAME_INTEGRITY.md](PCS_COMPOSED_NAME_INTEGRITY.md).

### External EVGEN Inputs

As an interim production-planning capability, PCS can represent externally
supplied generator-level inputs using `Dataset.metadata` rather than new schema
fields. This is intended for the current mode where PWGs or DSCs provide EVGEN
files or CSV manifests that PCS records but does not independently produce.

Example metadata:

```json
{
  "stage": "evgen",
  "source": {
    "kind": "csv_manifest",
    "location": "path/to/input.csv"
  }
}
```

The dataset API exposes convenience fields derived from this metadata:
`stage`, `external`, `source_kind`, and `source_location`. The full `metadata`
object remains the writable transport for this interim model.

## Production Configs

A production config is a reusable template capturing everything needed to build a submit command beyond what tags and datasets define.

**Dedicated fields** (DB columns):
- **Background mixing**: Enable/disable, cross section, EvtGen file
- **Output control**: Which output files to copy (reco, full, log), Rucio usage
- **Software stack**: JUG_XL tag, container image
- **Resource targets**: Target walltime per job, events per task
- **Condor template**: HTCondor submission template text
- **PanDA overrides**: Site, queue, working group, resource type
- **Rucio overrides**: RSE, replication rules

Each campaign carries a `<campaign> Standard Production` config; the
standalone creator `scripts/create_standard_prodconfig.py` (dry-run
default) clones the fullest prior standard row — including the
submission `data` block below — overrides the campaign identity
(container, JUG_XL tag, RSE), and can rebind the campaign's tasks still
pointing at a legacy config. Tasks with no bound configuration anchor to
the dedicated `Placeholder — no bound configuration` row, never to a
real config (see `EPICPROD_TASK_CATALOG.md` on auto-intake).

**Submission parameters** (JSON `data` field, extensible without migrations):

| Key | Example | Purpose |
|-----|---------|---------|
| `workflow_mode` | `external_evgen` | Production workflow mode: `external_evgen` (default; payload consumes a CSV-manifest input) or `internal_evgen` (payload runs evgen + sim + reco internally). Surfaced as `ProdConfig.workflow_mode`. |
| `submission_path` | `condor` | Submission path for tasks built on this config: `condor` (default; `submit_csv.sh` via `condor_submit`) or `panda` (JEDI `taskParamMap` via `Client.insertTaskParams`). Surfaced as `ProdConfig.submission_path`. Independent of `workflow_mode` (whether evgen runs in-house or is read from input files). See `EPICPROD_TASK_CATALOG.md` §2. |
| `transformation` | `runGen-00-00-02` | PanDA TRF script name/version |
| `processing_type` | `epicproduction` | PanDA classification |
| `prod_source_label` | `managed` | PanDA authorization (managed/test) |
| `vo` | `epic` | Virtual organization for new submissions; existing `wlcg` tasks retain their submitted identity |
| `n_jobs` | `1000` | Jobs per task submission |
| `events_per_job` | `100` | Events per individual job; stored in `ProdConfig.data` and surfaced as `Events/Job` |
| `events_per_file` | `1000` | Events per output file |
| `files_per_job` | `1` | Output files per job |
| `corecount` | `1` | Cores per job |
| `no_build` | `true` | Skip PanDA build step |
| `skip_scout` | `true` | Skip PanDA scout jobs. Surfaced in the Prod Config UI as the positive **Scout Mode** toggle; unchecked writes `skip_scout=true`. New configs use the last saved toggle state from the user's database-backed JSON preferences; with no remembered value, scout mode defaults off. |
| `exec_command` | `./run.sh` | Payload command (--exec) |
| `log_rse` | `EIC-XRD-LOG` | Log-output RSE passed to the payload as `LOG_RSE`; stored in `ProdConfig.data` and surfaced as `Log RSE` |
| `scope` | `group.EIC` | Rucio scope for submission |

Production configs are always mutable — they are working templates. The PanDA task/job spec is the immutable record of what actually ran.

## External Access

PCS pages and REST endpoints reach external users via the swf-remote
proxy at `epic-devcloud.org`. All `pcs/` pages and the `pcs/api/`
REST surface are proxied wholesale by catch-all routes in
`swf-remote/src/remote_app/urls.py`, so a new PCS URL needs no
swf-remote change; explicit named entries are needed only outside the
proxied trees or where swf-remote resolves the route by `{% url %}`
name. See [External Access](EXTERNAL_ACCESS.md) for the contract,
including the write-action trigger rules.

## JEDI Integration

PCS is being extended to submit tasks directly to JEDI (PanDA's Job Execution and Definition Interface) via the PanDA Python API, replacing the current approach of generating `prun` CLI commands as text. See:

- [JEDI Integration Design](JEDI_INTEGRATION.md) — architecture, field mapping, implementation plan
- [JEDI ePIC Proposal](JEDI_EPIC_PROPOSAL.md) — technical proposal for PanDA team review
- [Dataset Request Workflow](PCS_DATASET_REQUEST_WORKFLOW.md) — PCS-centered plan for Mattermost/DISpatcher dataset request intake, external datasets, public catalogue projection, and future EVGEN workflow stages

## MCP Tools

MCP tools for AI-assisted tag browsing and lookup:

| Tool | Description |
|------|-------------|
| `pcs_list_tags(tag_type)` | List tags with label, description, status, key params |
| `pcs_get_tag(tag_label)` | Full tag detail with all parameters |
| `pcs_search_tags(query, tag_type)` | Full-text search across tag labels, descriptions, and parameter values |

Tag creation, locking and disposition changes, and dataset/prod-config management go through the REST API and the web UI — see the sections above. The submission-artifact endpoint (`/prod-tasks/command/`) plus the `pcs-task-cmd` CLI are the programmatic path for production operators.

The dataset and production-task MCP tools (`pcs_dataset_*`, `pcs_prodtask_*`) identify a dataset or task by its composed tag name — the same canonical identity used in URLs and REST (see [Datasets](#datasets)) — return it as `composed_name`, and accept it as the lookup key; legacy names remain resolvable.
