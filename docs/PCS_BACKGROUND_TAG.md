# PCS Background Tag (`k`)

The fifth PCS tag type, prefix `k`. It names a background configuration —
beam-gas, synchrotron radiation, or other pre-generated overlay samples — as a
named, reusable tag, independent of any physics signal, taking its place in the
dataset name alongside `p`, `e`, `s`, `r`.

## Purpose

Background is generated independently of any physics signal and mixed into many.
It is not a physics process tied to a particular signal — that
independence is why it is a tag type of its own rather than a field on the
physics or evgen tag. Folding background into the physics tag would multiply the
physics tags by every background; a separate overlay keeps the count additive,
not combinatorial. One background definition is reused across every signal it
overlays.

Historically, the execution fields were spread across `EvgenTag`
(`signal_freq`, `signal_status`, `bg_tag_prefix`, `bg_files`) and `ProdConfig`
(`bg_mixing`, `bg_cross_section`, `bg_evtgen_file`), unnamed and unversioned.
The `k` tag gathers the background-specific fields into one locked record and
gives them a place in the dataset identity. Runtime command generation prefers
the `k` tag when it is specified and keeps the EvGen fields as a legacy fallback.
The EvGen compose form hides those legacy fields; they appear only when an
existing tag that has one of them filled is edited or copied. New background
definitions go on a `k` tag.

## Why `k`

A distinct letter keeps physics tags decimal, rather than folding a background
digit into `p` and forcing rethinking numbering (e.g. hex). `b` is already the block suffix
(`.b1`, `.b2`).

## Schema

In `pcs/schemas.py`. Field values are open strings; the listed values are form
suggestions, not a closed set, so the path parser passes through whatever a
future sample names.

- Required: `background_type` (e.g. `OVERLAY`).
- Overlay/mixing, for a background mixed into a signal: `cross_section`,
  `signal_freq`, `signal_status`, `bg_tag_prefix`, `bg_files`, `evtgen_file`.
  Also `beam_energy_electron`, `beam_energy_hadron`, `beam_species`, `notes`.
- Single-source fields kept for the tags made before standalone backgrounds
  became physics tags: `bg_source`, `bg_mechanism`, `bg_generator`.

## Standalone background samples

A background sample produced on its own (`EVGEN/BACKGROUNDS/BEAMGAS/…`,
`EVGEN/BACKGROUNDS/SYNRAD/…`) is a signal sample of the Background physics
category (digit 6). It has a physics tag of its own and its dataset carries no
`k` tag; the generator and its release are the evgen tag, as for any sample.

| Process | Physics tag parameters, as the path names them |
|---|---|
| `SYNRAD` | beam energies; `coating` (`GoldCoating/10um`) |
| `BEAMGAS` | beam energies (a bare `NGeV` is the electron or hadron beam by source); `bg_source` (`electron`, `proton`); `bg_mechanism` (`brems`, `coulomb`, `touschek`) where the path names one; `vacuum` (`10000Ahr`); `machine_runtime` (`MachineRuntime50s`) |

Each of these is a physics identity axis, so two samples differing in any of
them are different tags. The campaign plan's Additional details column names them, as
it does every identity axis without a column of its own
(`services.physics_other_settings`), and the one-line physics description
includes them (`physics_match.background_setting_words`). The signal-free `p6001` tag and the single-source `k`
tags remain on the records made with them; `physics_match.K_TAG_PROCESSES`,
the processes taken in that way, is empty.

A SYNRAD path names the release of its generator but not the repository
(`BACKGROUNDS/SYNRAD/dataprod_rel_1.0.0/…`). `physics_match.derive_evgen`
reads it as that release of `EIC_SR_Geant4`, with or without the `EVGEN`
root, so a registered dataset, a task taken in by name and a past output
record all resolve to one evgen identity. Its physics tag and that
generator identify a SYNRAD record: the past-campaign import gives it
the evgen tag of its release, and as sample only a path token that
neither the physics tag nor the release reads, which no path produced so
far has (`services._past_arrival_discrimination`).

A path under `BACKGROUNDS/BEAMGAS` that names its generator build
(`BACKGROUNDS/BEAMGAS/electron/GETaLM1.0.0-1.0/10GeV`,
`…/proton/pythia8.306-1.0/275GeV`) is read the same way: the import
gives the record the evgen tag of that build, under the generator name
the path reader gives it (`GETaLM` for any case of the path token), and
as sample only a token that neither tag reads. The beam token counts as
read in the forms the path reader reads, `NxM` and whole-number `NGeV`.

An Xsuite beam-gas path names the repository and, in the next segment,
its release
(`BACKGROUNDS/BEAMGAS/electron/brems/EIC_ESR_Xsuite/dataprod_rel_1.0.1/18x275/10000Ahr/MachineRuntime50s`).
`physics_match.derive_evgen` reads the pair as that release of
`EIC_ESR_Xsuite`, with or without the `EVGEN` root and in any case of
the path, so the EVGEN input sweep, which holds a lower-cased dataset
name, admits to a record only the datasets of its tag's release. The
physics tag carries the source, the mechanism, the vacuum, the machine
runtime and the beam, so the import gives such a record the evgen tag of
the release and no sample.

The sample of such a path is read in one place
(`services._identified_background`) for the import and for the EVGEN
input sweep. A proton beam-gas sample is registered twice, as
`…/proton/pythia8.306-1.0/275GeV` (100 files) and as
`…/275GeV/combined` (one file of the same events), and the sweep's path
match offers a record every dataset below its path. The sweep therefore
gives a record only the dataset whose sample is its own
(`services._sample_admits`): a record with no sample takes the plain
dataset, a record with sample `combined` the combined file, and neither
takes both.

A beam-gas path that names no generator the reader knows
(`BACKGROUNDS/BEAMGAS/proton/100GeV`, or the repository without its
release) and a `BACKGROUNDS/MERGED` path keep the token string below the
family root as their sample.

## Behavior

`k` is structurally identical to `e`/`s`/`r`: sequential labels `k1`, `k2`, …,
`draft → locked`, creator-owned, no categories. A dataset carries at most one
background tag, set independently of its physics tag.

A dataset that carries a background tag over a real signal mixes: the `k` tag
in its identity says so, and a run without the mix would be published under a
name that claims it. The task's effective configuration therefore has
`bg_mixing` on, noted as coming from the background tag, whatever its
configuration or overrides say; a standalone background sample carries no `k`
tag and mixes nothing. The configuration's `bg_mixing` remains the
switch for older definitions that keep their background on the EvGen tag.

When a task mixes, the submission environment uses the dataset's background tag
parameters first: `signal_freq` and `signal_status` become `SIGNAL_FREQ` and
`SIGNAL_STATUS`, `bg_tag_prefix` becomes `TAG_PREFIX`, and `bg_files` becomes
`BG_FILES`, the name of the JSON of background sources and frequencies the
job mixes. The task is not ready until its background tag carries both
`bg_files` and `bg_tag_prefix`: the files say what to mix, and the prefix keeps
the mixed output out of the signal-only sample's paths. If the dataset has no
usable `k` value, PCS falls back to the same parameters on the EvGen tag for
older definitions.

### The sources JSON is held in PCS

The JSON's contents are stored on the tag beside its name, as
`bg_files_content` (`{file, sources, loaded_from, loaded_at, loaded_by}`), so
production does not depend on the campaign datasets repository
(eic/simulation_campaign_datasets, to be archived; Sakib Rahman and Torre
Wenaus, 2026-10-22). Submission passes the contents to the submit doer
(`BG_FILES_CONTENT`), which writes them into the sandbox under the `BG_FILES`
name. The contents count only while their `file` is the tag's current
`bg_files`, so a tag pointed at another file needs its contents loaded again,
and until then a task that mixes is not ready ("the background sources JSON
… is not stored in PCS"). `pcs/background_files.py` loads them from the
repository's `config_data` (the eicweb mirror, or a checkout given with
`--source-dir`), once per file: `python -m pcs.background_files [--tag k26]
[--apply]`. Editing a tag on its page keeps the stored contents. A submission
prepared before the contents were stored arrives without them; the doer then
still downloads the file from `config_data`, and its log says so.

## The no-signal physics tag

`p6001` is a single physics tag in category 6, all parameters blank, meaning
"no physics signal; see the background tag." The records of standalone
background samples made before those samples had physics tags of their own
name it; new ones do not (Standalone background samples, above). A dataset
that mixes background into a real signal keeps that signal's physics tag and
adds a `k`.

During alpha commissioning, `k` tags and `p6001` are created `draft`, not
`locked` — like every other PCS tag — so ops can shape the campaign-to-tag
mapping freely; reproducibility locking moves to submission prep. See
[Commissioning Relaxations](COMMISSIONING_RELAXATIONS.md).

## Dataset name

`k` appends after reco, before the Rucio block:

```
{scope}.{detector_version}.{detector_config}.{p}.{e}.{s}.{r}.{k}   →   DID …{k}.b{N}
```

The segment is present only when the dataset carries a background.
