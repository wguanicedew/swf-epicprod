"""
Command generation for PCS production tasks.

Generates Condor (submit_csv.sh) and PanDA (prun) submission commands
from a fully specified ProdTask (Dataset + ProdConfig + overrides).

Reference repos:
- eic/job_submission_condor — Condor submission framework
- eic/simulation_campaign_hepmc3 — in-container execution pipeline
- eic/simulation_campaign_datasets — CSV input files
"""

import json
import os
import re
import shlex

from swf_epicprod.door_paths import evgen_tail

from .background_files import stored as stored_bg_sources


def _bg_param(task, key):
    """Background execution params prefer the k tag, with EvGen as fallback."""
    ds = task.dataset
    bg_params = {}
    if getattr(ds, 'background_tag_id', None) or getattr(ds, 'background_tag', None):
        bg_params = getattr(ds.background_tag, 'parameters', None) or {}
    if bg_params.get(key) not in (None, ''):
        return bg_params[key]
    evgen_params = getattr(ds.evgen_tag, 'parameters', None) or {}
    return evgen_params.get(key)


def _add_background_env(env, task, *, defaults=False):
    if not task.get_effective_config().get('bg_mixing'):
        return
    signal_freq = _bg_param(task, 'signal_freq')
    signal_status = _bg_param(task, 'signal_status')
    bg_tag_prefix = _bg_param(task, 'bg_tag_prefix')
    bg_files = _bg_param(task, 'bg_files')

    if defaults:
        env['SIGNAL_FREQ'] = str(signal_freq if signal_freq is not None else '0')
        env['SIGNAL_STATUS'] = str(signal_status if signal_status is not None else '0')
    else:
        if signal_freq is not None:
            env['SIGNAL_FREQ'] = str(signal_freq)
        if signal_status is not None:
            env['SIGNAL_STATUS'] = str(signal_status)
    if bg_tag_prefix:
        env['TAG_PREFIX'] = bg_tag_prefix
    if bg_files:
        env['BG_FILES'] = bg_files


def bg_files_sources(task):
    """The sources JSON stored in PCS for the ``bg_files`` the task mixes,
    read from the tag that names it (PCS_BACKGROUND_TAG.md, The sources JSON
    is held in PCS); None when it is not stored."""
    ds = task.dataset
    tags = []
    if getattr(ds, 'background_tag_id', None) or getattr(ds, 'background_tag', None):
        tags.append(ds.background_tag)
    tags.append(ds.evgen_tag)
    for tag in tags:
        params = getattr(tag, 'parameters', None) or {}
        if params.get('bg_files') not in (None, ''):
            return stored_bg_sources(params)
    return None


def _add_try_env(env, panda_tasks):
    """Disambiguate payload-managed Rucio output paths for full task reruns."""
    try_number = int(getattr(panda_tasks, 'try_number', 0) or 0)
    if try_number <= 1:
        return
    suffix = f'try{try_number}'
    existing = str(env.get('TAG_PREFIX') or '').strip('/')
    env['TAG_PREFIX'] = f'{existing}/{suffix}' if existing else suffix


def build_condor_command(task):
    """
    Build the Condor submit_csv.sh command from a ProdTask.

    Produces the env-var-prefixed command used in the Colab notebook:
        EBEAM=... PBEAM=... scripts/submit_csv.sh osg_csv hepmc3 {csv} {hours}

    MOTHBALLED: the Condor submission path is no longer the production route —
    PanDA (the prun command and the taskParamMap) is. Kept for reference and the
    ``?fmt=condor`` artifact, but not maintained or used by the readiness/submit
    flow. Do not build new capability on it.
    """
    ds = task.dataset
    cfg = task.get_effective_config()
    physics = ds.physics_tag.parameters
    data = cfg.get('data') or {}

    env = {}
    # Beams from the physics tag, PBEAM carrying the ion isotope the
    # geometry name needs (payload_beams).
    env['EBEAM'], env['PBEAM'], _problem = payload_beams(task)

    # Detector from dataset
    env['DETECTOR_VERSION'] = ds.detector_version
    env['DETECTOR_CONFIG'] = ds.detector_config

    # Software stack from config
    env['JUG_XL_TAG'] = cfg.get('jug_xl_tag') or ''

    # Output flags
    env['COPYRECO'] = 'true' if cfg.get('copy_reco') else 'false'
    env['COPYFULL'] = 'true' if cfg.get('copy_full') else 'false'
    env['COPYLOG'] = 'true' if cfg.get('copy_log') else 'false'

    if cfg.get('use_rucio'):
        env['USERUCIO'] = 'true'
        env['X509_USER_PROXY'] = 'secrets/x509_user_proxy'

    # Rucio RSE override
    if cfg.get('rucio_rse'):
        env['OUT_RSE'] = cfg['rucio_rse']

    # External EVGEN input source (CSV manifest etc.)
    csv_path = task.input_source_location
    if csv_path:
        env['CSV_FILE'] = csv_path

    # Background mixing (conditional)
    _add_background_env(env, task, defaults=True)

    # Build env string (skip empty values)
    env_str = ' \\\n  '.join(f'{k}={v}' for k, v in env.items() if v)

    # Target hours from config (default 2)
    target_hours = cfg.get('target_hours_per_job') or 2

    csv = csv_path or '<csv_file>'
    cmd = f'scripts/submit_csv.sh osg_csv hepmc3 {csv} {target_hours}'

    return f'{env_str} \\\n  {cmd}'


def build_panda_command(task):
    """
    Build the PanDA prun command from a ProdTask.

    Produces prun arguments for PanDA submission. The actual submission
    uses PrunScript.main() from pandaclient, but this generates the
    equivalent CLI command for reference/execution.
    """
    ds = task.dataset
    cfg = task.get_effective_config()
    data = cfg.get('data') or {}

    parts = ['prun']

    # Exec command (the payload) — shlex.quote so inner quotes survive
    exec_cmd = data.get('exec_command', '')
    if exec_cmd:
        parts.append(f'--exec {shlex.quote(exec_cmd)}')

    # Output dataset — the produced dataset's true Rucio DID name (present
    # path-based convention; scope applied at submission). See
    # _output_dataset_name.
    parts.append(f'--outDS {_output_dataset_name(task)}')
    # Official group production (group.EIC scope, EIC.production privilege)
    if data.get('official'):
        parts.append('--official')

    # Container image
    container = cfg.get('container_image') or ''
    if container:
        parts.append(f'--containerImage {container}')

    # Site and queue
    if cfg.get('panda_site'):
        parts.append(f'--site {cfg["panda_site"]}')

    # Working group
    if cfg.get('panda_working_group'):
        parts.append(f'--workingGroup {cfg["panda_working_group"]}')

    # Resource type
    if cfg.get('panda_resource_type'):
        parts.append(f'--resourceType {cfg["panda_resource_type"]}')

    # Authorization
    prod_source = data.get('prod_source_label', 'test')
    parts.append(f'--prodSourceLabel {prod_source}')

    # VO
    vo = 'epic'  # New submissions use one VO, including legacy configs.
    parts.append(f'--vo {vo}')

    # Processing type
    if data.get('processing_type'):
        parts.append(f'--processingType {data["processing_type"]}')

    # Job/event counts
    if data.get('n_jobs'):
        parts.append(f'--nJobs {data["n_jobs"]}')
    if data.get('events_per_job'):
        parts.append(f'--nEventsPerJob {data["events_per_job"]}')

    # Core count
    if data.get('corecount'):
        parts.append(f'--nCore {data["corecount"]}')

    # Flags
    if data.get('no_build'):
        parts.append('--noBuild')
    if data.get('skip_scout'):
        parts.append('--expertOnly_skipScout')

    # JEDI-managed outputs (simple payloads). Real production payloads that
    # self-register in Rucio use noOutput instead — then set neither.
    if data.get('outputs'):
        parts.append(f'--outputs {data["outputs"]}')

    return ' \\\n  '.join(parts)


def _build_env_string(task):
    """Shared env-var string for Condor command and JEDI jobParameters."""
    ds = task.dataset
    cfg = task.get_effective_config()
    physics = ds.physics_tag.parameters

    ebeam, pbeam, _problem = payload_beams(task)
    env = {
        'EBEAM': ebeam,
        'PBEAM': pbeam,
        'DETECTOR_VERSION': ds.detector_version,
        'DETECTOR_CONFIG': ds.detector_config,
        'JUG_XL_TAG': cfg.get('jug_xl_tag') or '',
        'COPYRECO': 'true' if cfg.get('copy_reco') else 'false',
        'COPYFULL': 'true' if cfg.get('copy_full') else 'false',
        'COPYLOG': 'true' if cfg.get('copy_log') else 'false',
    }
    # External EVGEN input source — payload-staged (see JEDI_INTEGRATION.md
    # § External EVGEN Inputs). The payload run.sh reads CSV_FILE and stages
    # the listed files at runtime.
    if task.input_source_location:
        env['CSV_FILE'] = task.input_source_location
    _add_background_env(env, task)
    return ' '.join(f'{k}={v}' for k, v in env.items() if v)


def build_task_dump(task):
    """
    Build a fully-resolved dict describing a ProdTask and everything it
    references: dataset, all four tags with parameters, the ProdConfig
    as stored, and the effective config (after task-level overrides).

    Suitable for human inspection or downstream tooling. Pure read.
    """
    ds = task.dataset
    cfg = task.prod_config

    def _tag(t):
        if t is None:
            return None
        return {
            'tag_label': t.tag_label,
            'tag_number': t.tag_number,
            'status': t.status,
            'description': t.description,
            'parameters': dict(t.parameters or {}),
            'created_by': t.created_by,
            'created_at': t.created_at.isoformat() if t.created_at else None,
        }

    def _cfg(c):
        if c is None:
            return None
        out = {}
        for f in c._meta.get_fields():
            if not hasattr(f, 'attname'):
                continue
            if f.name in ('id',):
                continue
            val = getattr(c, f.name, None)
            if hasattr(val, 'isoformat'):
                val = val.isoformat()
            out[f.name] = val
        return out

    effective = task.get_effective_config()
    for k, v in list(effective.items()):
        if hasattr(v, 'isoformat'):
            effective[k] = v.isoformat()

    return {
        'task': {
            'id': task.id,
            'composed_name': task.composed_name,
            'name': task.name,
            'description': task.description,
            'status': task.status,
            'csv_file': task.csv_file,
            'overrides': task.overrides or {},
            'input_dataset_dids': [d.did for d in task.input_datasets],
            'output_dataset_dids': [d.did for d in task.output_dataset_overrides],
            'intermediate_dataset_dids': [d.did for d in task.intermediate_datasets],
            'created_by': task.created_by,
            'created_at': task.created_at.isoformat() if task.created_at else None,
            'updated_at': task.updated_at.isoformat() if task.updated_at else None,
        },
        'dataset': {
            'id': ds.id,
            'composed_name': ds.composed_name,
            'dataset_name': ds.dataset_name,
            'did': ds.did,
            'scope': ds.scope,
            'detector_version': ds.detector_version,
            'detector_config': ds.detector_config,
            'blocks': ds.blocks,
            'description': ds.description,
            'created_by': ds.created_by,
            'created_at': ds.created_at.isoformat() if ds.created_at else None,
        },
        'tags': {
            'physics': _tag(ds.physics_tag),
            'evgen':   _tag(ds.evgen_tag),
            'simu':    _tag(ds.simu_tag),
            'reco':    _tag(ds.reco_tag),
        },
        'prod_config': _cfg(cfg),
        'effective_config': effective,
    }


def _output_dataset_name(task):
    """Output dataset name in the present (path-based) Rucio convention — the
    produced dataset's true DID name, scopeless::

        /RECO/<campaign>/<detector_config>/<suffix>

    Grounded in the catalog data, not assumed:

    - Stage RECO: the current campaign's recorded outputs are 100% RECO.
    - ``<campaign>`` is the task's production campaign (``Campaign.name``); the
      recorded produced version matches it (e.g. ``26.05.0``), not the input
      ``detector_version`` (``26.02.0``).
    - ``<suffix>`` is the requested EVGEN path with its door prefix
      (``/cache/eic/EPIC/`` or the former ``/volatile/eic/EPIC/``) and
      ``EVGEN/`` stripped (case preserved). The path is the dataset's
      identity, so the RECO DID mirrors it per row — carrying the per-task
      angle/beam detail the tag composition collapses.

    Reconstructed from the task's own source path: deterministic, free of the
    lineage gather's over-matched siblings, and verified identical to the
    recorded true DID. The group.EIC scope is applied where the DID is formed
    (``out_dataset``/``log_dataset`` prepend ``ds.scope``). Falls back to the
    flat ``task_name`` when no EVGEN path or campaign is available.
    """
    ds = task.dataset
    suffix = evgen_tail(ds.source_location)
    if task.campaign_id and suffix:
        return f'/RECO/{task.campaign.name}/{ds.detector_config}/{suffix}'
    return ds.task_name


def build_task_params(task):
    """
    Build a JEDI ``taskParamMap`` dict from a ProdTask.

    The returned dict can be passed directly to
    ``pandaclient.Client.insertTaskParams()`` for JEDI submission.
    Pure mapping — no database writes, no network.

    Field mapping follows ``docs/JEDI_INTEGRATION.md``.
    """
    ds = task.dataset
    cfg = task.get_effective_config()
    data = cfg.get('data') or {}

    out_ds_name = _output_dataset_name(task)  # true Rucio DID name (dataset level)
    # LFN base built from the tag system — short, manageable filename control,
    # which is what tags are for. The dataset DID keeps the Rucio path-name and
    # LFNs are always resolved via Rucio, so a tag-based LFN preserves full
    # discoverability while staying short. Underscores per ePIC practice.
    # $PANDAID is substituted server-side per job (always — job_complex_module
    # line 3056) and is globally unique, so it makes each file LFN unique even
    # when datasets share the same tags (e.g. single-particle angle variants).
    tag_lfn = '_'.join(filter(None, [
        ds.physics_tag.tag_label, ds.evgen_tag.tag_label,
        ds.simu_tag.tag_label, ds.reco_tag.tag_label,
        ds.background_tag.tag_label if ds.background_tag_id else '',
    ]))
    working_group = cfg.get('panda_working_group') or 'EIC'

    params = {
        # Identity
        'taskName': out_ds_name,
        'userName': task.created_by,
        'vo': 'epic',
        'workingGroup': working_group,
        'campaign': ds.detector_version,

        # Processing
        'prodSourceLabel': data.get('prod_source_label', 'test'),
        'taskType': data.get('task_type', 'production'),
        'processingType': data.get('processing_type', 'epicproduction'),
        'taskPriority': data.get('task_priority', 900),

        # Executable (containerized)
        'transPath': data.get(
            'transformation',
            'https://pandaserver-doma.cern.ch/trf/user/runGen-00-00-02',
        ),
        'transUses': '',
        'transHome': '',
        'architecture': '',
        'container_name': cfg.get('container_image') or '',

        # Splitting (MC generation: noInput=True)
        'noInput': True,
        'nFilesPerJob': data.get('files_per_job', 1),
        'coreCount': data.get('corecount', 1),
        'ramCount': data.get('ram_count', 2000),
        'ramUnit': 'MBPerCore',

        # Site selection
        'site': cfg.get('panda_site') or '',
        'cloud': data.get('cloud', working_group),
    }

    # Job count — for noInput tasks this drives the number of jobs
    if data.get('n_jobs'):
        params['nFiles'] = data['n_jobs']
    if data.get('events_per_job'):
        params['nEventsPerJob'] = data['events_per_job']
    if cfg.get('events_per_task'):
        params['nEvents'] = cfg['events_per_task']

    # Walltime in seconds (JEDI expects seconds)
    hours = cfg.get('target_hours_per_job')
    if hours is not None:
        params['walltime'] = int(float(hours) * 3600)

    # Flags
    if data.get('skip_scout'):
        params['skipScout'] = True
    if data.get('disable_auto_retry'):
        params['disableAutoRetry'] = True
    if cfg.get('use_rucio'):
        params['useRucio'] = True

    # Output/log datasets carry the true Rucio DID name (scoped via ds.scope);
    # the LFN filename bases stay flat — slashes are not valid in an LFN.
    log_dataset = f'{ds.scope}:{out_ds_name}.log'
    out_dataset = f'{ds.scope}:{out_ds_name}'
    log_filename = f'{tag_lfn}.$PANDAID.log.${{SN}}.log.tgz'
    params['log'] = {
        'dataset': log_dataset,
        'type': 'template',
        'param_type': 'log',
        'token': 'local',
        'destination': 'local',
        'value': log_filename,
        # A log held by the pilot's fallback is absent from its report; the
        # adder sets it to nooutput instead of failing the job
        # (docs/LOG_STAGEOUT_FALLBACK.md).
        'allowNoOutput': True,
    }

    # jobParameters: env + exec command, then output template
    env_str = _build_env_string(task)
    exec_cmd = data.get('exec_command') or './run.sh'
    constant_value = f'{env_str} {exec_cmd}' if env_str else exec_cmd
    output_filename = f'{tag_lfn}.$PANDAID.${{SN}}.edm4eic.root'
    params['jobParameters'] = [
        {
            'type': 'constant',
            'value': constant_value,
        },
        {
            'type': 'template',
            'param_type': 'output',
            'token': 'local',
            'destination': 'local',
            'dataset': out_dataset,
            'value': output_filename,
            'offset': data.get('output_offset', 1000),
        },
    ]

    return params


# Known ePIC EVGEN file extensions, longest-match first. EVGEN filenames carry
# version dots (e.g. lAger3.6.1-1.0_jpsi_..._run1.hepmc3.tree.root), so the
# extension is a known multi-dot suffix, NOT everything after the first dot.
_EVGEN_EXTS = ('hepmc3.tree.root', 'hepmc.gz', 'hepmc3.gz', 'hepmc3', 'hepmc')


def _split_evgen_ext(basename):
    """Split an EVGEN filename into (stem, ext) by a known multi-dot suffix.
    Raises ValueError on an unrecognized extension — no silent last-dot guess,
    which would mangle a version-dotted name (lAger3.6.1-1.0_…)."""
    for ext in _EVGEN_EXTS:
        if basename.endswith('.' + ext):
            return basename[:-(len(ext) + 1)], ext
    raise ValueError(
        f'unrecognized EVGEN file extension: {basename!r} '
        f'(known: {", ".join(_EVGEN_EXTS)})')


def events_per_job_override(task):
    """A fixed events-per-job the task carries, or None: a hand-set
    ``overrides['max_events_per_job']``, else the ``MAX_EVENTS_PER_CHUNK``
    of the legacy line it was ingested from — the production team's
    bypass of the timing formula, honoured as an upper bound."""
    overrides = task.overrides or {}
    for value in (overrides.get('max_events_per_job'),
                  ((overrides.get('ingest') or {}).get('job') or {})
                  .get('MAX_EVENTS_PER_CHUNK')):
        try:
            n = int(str(value).strip())
        except (TypeError, ValueError):
            continue
        if n > 0:
            return n
    return None


def _chunk_rows(file_col, ext, file_events, events_per_job):
    """The manifest rows of one input file: one job when its events fit
    the per-job count, otherwise chunks of the per-job count, the last
    taking what remains, so every event of the file is read. The payload
    starts a row at ``ichunk × nevents``; a short last chunk starts where
    the full chunks end and carries that start as its fifth field
    (JEDI_INTEGRATION.md § Components). A file whose count is unknown is
    one job at the per-job count. The production team's rule
    (csv_to_chunks.sh), ceil(total / per-job) equal chunks of
    total // chunks events, left each file's remainder unread."""
    from .manifests import Row, format_rows
    if not file_events or file_events <= events_per_job:
        nevents = file_events if file_events else events_per_job
        return format_rows([Row(file_col, ext, nevents, 0)])
    chunks = -(-file_events // events_per_job)
    full = chunks - 1
    rows = [Row(file_col, ext, events_per_job, i) for i in range(full)]
    rows.append(Row(file_col, ext, file_events - events_per_job * full, full,
                    events_per_job * full))
    return format_rows(rows)


EPIC_CONFIGURATIONS_DIR = os.environ.get(
    'EPIC_CONFIGURATIONS_DIR', '/data/wenauseic/github/epic/configurations')


def known_beam_geometries(detector_config):
    """The beam-specific geometries the detector repository defines for a
    configuration, ``{'10x100': ['', 'Au197'], '18x110': ['', 'Au', 'He3', ...]}``:
    the ion token each beam pair has a compact file for, the empty token
    the ep one. Read from the repository clone the nightly pull keeps;
    empty when the clone is absent, which the caller reports as unknown
    rather than as no geometry."""
    out = {}
    try:
        names = os.listdir(EPIC_CONFIGURATIONS_DIR)
    except OSError:
        return out
    prefix = f'{detector_config.replace("epic_", "")}_'
    for name in names:
        if not name.startswith(prefix) or not name.endswith('.yml'):
            continue
        body = name[len(prefix):-len('.yml')]
        beams, _, token = body.partition('_')
        if 'x' not in beams:
            continue
        out.setdefault(beams, []).append(token)
    return out


def payload_beams(task):
    """The EBEAM and PBEAM the payload composes its detector geometry from.

    The payload picks ``<config>_<EBEAM>x<PBEAM>.xml``, and for an ion beam
    the geometry name carries the isotope — ``10x100_Au197``, ``5x41_He3``
    — so PBEAM must, as the production team's lines do (``PBEAM=100_Au197``).
    A bare energy would select the electron-proton geometry, which exists,
    and the ion sample would simulate silently against the wrong one.

    The isotope comes, in order, from the line the edition was ingested
    from (its environment is on the edition), from ``overrides['ion_isotope']``
    set by hand, and from the detector repository's own geometry names for
    the beam pair when exactly one ion geometry of the species' element
    exists. Returns ``(ebeam, pbeam, problem)``; ``problem`` names what
    readiness must report when an ion beam's isotope cannot be settled,
    and PBEAM then carries the element so the payload refuses the job at
    its geometry check rather than running the wrong geometry.
    """
    ds = task.dataset
    # A particle gun has no physics beams: its tags carry N/A or another
    # sample's energies, and its field configuration is DETECTOR_BEAMS
    # (GUN_DEFAULT_BEAMS, docs/EPICPROD_INTERNAL_EVGEN.md § Single-particle guns).
    if is_particle_gun(task):
        return '', '', ''
    physics = (ds.physics_tag.parameters or {}) if ds and ds.physics_tag_id else {}
    ebeam = str(physics.get('beam_energy_electron') or '').strip()
    energy = str(physics.get('beam_energy_hadron') or '').strip()
    species = str(physics.get('beam_species') or 'ep').strip()
    # A tag that writes no beam energy (N/A: the 26.07.1 single-particle
    # tasks that read hand-written steering files, whose EvGen tag is not
    # the gun's) has no physics beams either. The campaign's run.sh then
    # simulates with the configuration's own compact file, composed from
    # empty beams, and the payload does the same; passing N/A on made a
    # reproduction look for <config>_N/AxN/A.xml and exit 83.
    if not re.fullmatch(r'\d+(\.\d+)?', ebeam) or not re.fullmatch(r'\d+(\.\d+)?', energy):
        return '', '', ''
    if species in ('', 'ep') or not species.startswith('e') or not energy:
        return ebeam, energy, ''
    element = species[1:]

    ingested = (((ds.metadata or {}).get('ingest') or {}).get('env') or {})
    line_pbeam = str(ingested.get('PBEAM') or '').strip()
    if '_' in line_pbeam and line_pbeam.split('_', 1)[0] == energy:
        return ebeam, line_pbeam, ''
    by_hand = str(((task.overrides or {}).get('ion_isotope')) or '').strip()
    if by_hand:
        return ebeam, f'{energy}_{by_hand}', ''
    geometries = known_beam_geometries(ds.detector_config)
    candidates = [t for t in geometries.get(f'{ebeam}x{energy}', [])
                  if t and t.startswith(element)]
    if len(candidates) == 1:
        return ebeam, f'{energy}_{candidates[0]}', ''
    if not geometries:
        problem = (f'Ion beam {species}: the isotope for the geometry is not '
                   f'recorded and the detector repository clone is not '
                   f'readable to look it up; set ion_isotope on the task '
                   f'(e.g. Au197).')
    elif candidates:
        problem = (f'Ion beam {species} at {ebeam}x{energy}: the detector '
                   f'repository has {len(candidates)} geometries '
                   f'({", ".join(candidates)}); set ion_isotope on the task.')
    else:
        problem = (f'Ion beam {species} at {ebeam}x{energy}: the detector '
                   f'repository defines no {element} geometry for this beam '
                   f'pair; set ion_isotope on the task if the image carries one.')
    return ebeam, f'{energy}_{element}', problem


def _evgen_manifest_from_inputs(task, events_per_job):
    """Resolve the task's matched JLab Rucio EVGEN DID(s) to per-job manifest
    rows ``file,ext,nevents,ichunk[,start]``.

    The matched DIDs live on the bound dataset's ``metadata['rucio']['matched']``
    (``task.inputs``), written by the EVGEN assimilation. A Rucio file's name IS
    the xrootd path below ``EVGEN/`` — the payload prepends
    its read base (``root://…/jlab-osdf-ro/eic/EPIC/cache/``) to ``EVGEN/<file>`` and streams it; nothing
    is read from local disk. A file registered with its event count (every
    registration counts them now) is chunked against the per-job count; a
    file registered without one is one job at that count. Resolution is a
    public ``eicread`` read of JLab Rucio.

    With the dataset's included expected-events target, the rows stop at
    the first one that reaches it: the input usually holds more events
    than the target, and every file expanded ran ~10x it (JEDI 41354,
    pc6783-6786, 2026-10-27). The cut is at a row boundary, never a
    shortened row, since a row is the unit a job delivers; DIDs and
    their files are taken in name order so a rebuild keeps the same rows.

    Raises ValueError if the task has no matched input or it resolves to no
    files — a task with no real input must fail loudly, never submit empty.
    """
    from .services import fetch_jlab_rucio_did_files  # late import: avoid cycle
    matched = task.inputs
    if not matched:
        raise ValueError(
            'task has no matched Rucio EVGEN input (run the EVGEN matcher first)')
    rows = []
    for inp in sorted(matched, key=lambda i: i.get('did') or ''):
        did = inp.get('did') or ''
        scope, sep, name = did.partition(':')
        if not sep:
            scope, name = 'epic', did
        files = []
        for f in sorted(fetch_jlab_rucio_did_files(scope, name),
                        key=lambda f: f.get('name') or ''):
            fname = f.get('name') or ''
            rel = fname[len('/EVGEN/'):] if fname.startswith('/EVGEN/') else fname.lstrip('/')
            head, _, base = rel.rpartition('/')
            stem, ext = _split_evgen_ext(base)
            files.append((f'{head}/{stem}' if head else stem, ext, f))
        # A sample registered in two formats (the tree and the ASCII it was
        # converted from) is one sample: the tree is the input, since the
        # payload mixes background only into a hepmc3.tree.root signal.
        trees = {col for col, ext, _ in files if ext == 'hepmc3.tree.root'}
        for file_col, ext, f in files:
            if ext != 'hepmc3.tree.root' and file_col in trees:
                continue
            try:
                file_events = int(f.get('events') or 0)
            except (TypeError, ValueError):
                file_events = 0
            rows.extend(_chunk_rows(file_col, ext, file_events, events_per_job))
    if not rows:
        raise ValueError(
            'matched Rucio EVGEN DID(s) resolved to no files: '
            f'{[i.get("did") for i in matched]}')
    ds = task.dataset
    target = ds.expected_events if (ds.expected_events_source or '') == 'included' else None
    if target and target > 0:
        total = 0
        for n, row in enumerate(rows, 1):
            total += int(row.split(',')[2])
            if total >= target:
                return rows[:n]
    return rows


def _evgen_env(task):
    """The payload environment for the client-API path, as a dict.

    These are the ``osg_csv.sh.in`` keys (minus ``CSV_FILE``, which is the
    Condor convention — the client-API path carries inputs in the manifest,
    not this env — and minus ``X509_USER_PROXY``, injected by the doer when it
    copies the proxy into the sandbox, so no credential reference reaches the
    web tier). The payload's run.sh sources ``environment*.sh`` itself.
    """
    ds = task.dataset
    cfg = task.get_effective_config()
    data = cfg.get('data') or {}
    physics = ds.physics_tag.parameters
    env = {
        'COPYRECO': 'true' if cfg.get('copy_reco') else 'false',
        'COPYFULL': 'true' if cfg.get('copy_full') else 'false',
        'COPYLOG': 'true' if cfg.get('copy_log') else 'false',
        'USERUCIO': 'true' if cfg.get('use_rucio') else 'false',
        'OUT_RSE': cfg.get('rucio_rse') or '',
        'LOG_RSE': data.get('log_rse') or '',
        'DETECTOR_VERSION': ds.detector_version,
        'DETECTOR_CONFIG': ds.detector_config,
        'EBEAM': payload_beams(task)[0],
        'PBEAM': payload_beams(task)[1],
        # The beams whose detector geometry the job simulates with, when
        # they are not the physics tag's own: a trial's declared stand-in
        # for a beam pair the image has no compact file for, or a particle
        # gun's field configuration, 5x41 unless the config declares one.
        'DETECTOR_BEAMS': str(data.get('detector_beams')
                              or (GUN_DEFAULT_BEAMS if is_particle_gun(task) else '')),
    }
    _add_background_env(env, task)
    prefix = (task.overrides or {}).get('production_sample_prefix')
    if prefix:
        env['TAG_PREFIX'] = str(prefix)
    # The doer writes these into the sandbox under the BG_FILES name and
    # leaves them out of the environment file.
    sources = bg_files_sources(task) if env.get('BG_FILES') else None
    if sources is not None:
        env['BG_FILES_CONTENT'] = json.dumps(sources)
    if str(data.get('workflow_mode') or 'external_evgen') == 'internal_evgen':
        env.update(_internal_evgen_env(task))
    return {k: v for k, v in env.items() if v != ''}


# Single-particle guns (docs/EPICPROD_INTERNAL_EVGEN.md § Single-particle
# guns): the steering is composed in the job from the tags and the sample
# name. gun_config is the one resolver the environment, the sample layout
# and the manifest read.
GUN_GENERATOR = 'particle_gun'
# The field configuration every gun production has simulated with.
GUN_DEFAULT_BEAMS = '5x41'
GUN_PARTICLE_RE = re.compile(r'[A-Za-z0-9_+-]+')
GUN_ENERGY_RE = re.compile(r'(\d+(?:\.\d+)?)(MeV|GeV)')
GUN_ANGLE_RE = re.compile(r'(\d+(?:\.\d+)?)to(\d+(?:\.\d+)?)deg')
GUN_ETA_RE = re.compile(r'eta(-?\d+\.\d)')
# The four-digit chunk of the payload's names: 0000 to 9999.
GUN_MAX_CHUNKS = 10000


def is_particle_gun(task):
    """True when the task's EvGen tag is the particle gun."""
    ds = task.dataset if task.dataset_id else None
    if ds is None or not ds.evgen_tag_id:
        return False
    return str((ds.evgen_tag.parameters or {}).get('generator') or '') == GUN_GENERATOR


def gun_config(task):
    """The gun a particle-gun task's jobs run: the particle, the energy
    as the tag writes it and as a g4units factor (``100MeV`` ->
    ``100*MeV``), and the variant its sample name declares, theta bounds
    in degrees (``3to50deg``) or one eta point (``eta-1.7``). Anything
    missing or malformed is refused, so a bad tag or name fails at
    submission rather than in the job."""
    ds = task.dataset
    physics = (ds.physics_tag.parameters or {}) if ds.physics_tag_id else {}
    particle = str(physics.get('particle') or '').strip()
    energy = str(physics.get('gun_energy') or '').strip()
    sample = str(ds.sample_name or '').strip()
    production = (ds.metadata or {}).get('production_sample') or {}
    angular_sample = str(production.get('gun_sample') or sample)
    if production.get('gun_sample'):
        variant = str(production.get('sample') or '')
        if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{0,19}', variant) or sample != angular_sample + '.' + variant:
            raise ValueError('particle-gun production sample identity disagrees with its provenance')
    problems = []
    if not GUN_PARTICLE_RE.fullmatch(particle):
        problems.append(f'physics tag particle (got {particle!r})')
    m_energy = GUN_ENERGY_RE.fullmatch(energy)
    if not m_energy or float(m_energy.group(1)) <= 0:
        problems.append(f'physics tag gun_energy as <number>MeV or <number>GeV (got {energy!r})')
    m_angle = GUN_ANGLE_RE.fullmatch(angular_sample)
    m_eta = GUN_ETA_RE.fullmatch(angular_sample)
    if m_angle:
        if not 0 <= float(m_angle.group(1)) < float(m_angle.group(2)) <= 180:
            problems.append(f'theta bounds 0 <= N < M <= 180 (got {sample!r})')
    elif not m_eta:
        problems.append(f'sample name <N>to<M>deg or eta<value> (got {sample!r})')
    if problems:
        raise ValueError('a particle gun needs ' + ', '.join(problems))
    gun = {'particle': particle, 'energy': energy, 'sample': sample,
           'energy_g4': f'{m_energy.group(1)}*{m_energy.group(2)}'}
    if m_angle:
        gun.update(theta_min=m_angle.group(1), theta_max=m_angle.group(2))
    else:
        gun['eta'] = m_eta.group(1)
    return gun


def _gun_evgen_env(task):
    """The generation environment of a particle-gun task: what the
    payload's gun branch composes the steering from. No beams, generator
    version or afterburner: the gun has none."""
    gun = gun_config(task)
    env = {
        'EVGEN_INTERNAL': 'true',
        'EVGEN_GENERATOR': GUN_GENERATOR,
        'EVGEN_PARTICLE': gun['particle'],
        'EVGEN_GUN_ENERGY': gun['energy_g4'],
        # A steering file is not an event sample, so nothing is kept.
        'COPYEVGEN': 'false',
    }
    if 'eta' in gun:
        env['EVGEN_GUN_ETA'] = gun['eta']
    else:
        env['EVGEN_GUN_THETA_MIN'] = gun['theta_min']
        env['EVGEN_GUN_THETA_MAX'] = gun['theta_max']
    return env


def _internal_evgen_env(task):
    """The generation environment of an internal-EVGEN task
    (docs/EPICPROD_INTERNAL_EVGEN.md § PCS): what the payload's
    evgen_generate.py composes the steering from, read from the tags
    and the production config. Every value the steering needs is here
    or the spec refuses: a job that starts without them would fail in
    its first minute for a reason known at submission."""
    if is_particle_gun(task):
        return _gun_evgen_env(task)
    ds = task.dataset
    cfg = task.get_effective_config()
    data = cfg.get('data') or {}
    physics = ds.physics_tag.parameters or {}
    evgen = ds.evgen_tag.parameters or {}
    process = str(physics.get('process') or '')
    needed = [
        ('physics tag process', process),
        ('physics tag beam_energy_electron', physics.get('beam_energy_electron')),
        ('physics tag beam_energy_hadron', physics.get('beam_energy_hadron')),
        ('evgen tag generator', evgen.get('generator')),
        ('evgen tag generator_version', evgen.get('generator_version')),
    ]
    # A Q^2 range is the DIS steering's phase space; an exclusive process
    # is steered by its state, mechanism and beam configuration instead,
    # passed through below when the tag carries them.
    if process.upper().startswith('DIS'):
        needed.append(('physics tag q2_range', physics.get('q2_range')))
    missing = [name for name, value in needed if not str(value or '').strip()]
    if missing:
        raise ValueError(
            'internal EVGEN needs ' + ', '.join(missing) + ' on the composed tags')
    env = {
        'EVGEN_INTERNAL': 'true',
        'EVGEN_GENERATOR': str(evgen.get('generator')),
        'EVGEN_GENERATOR_VERSION': str(evgen.get('generator_version')),
        'EVGEN_RADIATIVE': str(evgen.get('radiative') or 'off'),
        'EVGEN_PROCESS': process,
        'EVGEN_BEAM_SPECIES': str(physics.get('beam_species') or 'ep'),
        'EVGEN_AB_PRESET': str(data.get('afterburner_preset') or '1'),
        'COPYEVGEN': 'true' if data.get('copy_evgen') else 'false',
    }
    for key, name in (('q2_range', 'EVGEN_Q2_RANGE'), ('state', 'EVGEN_STATE'),
                      ('mechanism', 'EVGEN_MECHANISM'), ('channel', 'EVGEN_CHANNEL'),
                      ('x_range', 'EVGEN_X_RANGE'),
                      ('beam_config', 'EVGEN_BEAM_CONFIG')):
        if str(physics.get(key) or '').strip():
            env[name] = str(physics[key])
    return env


def internal_evgen_sample(task):
    """The generated sample's path below EVGEN/ and its file stem, in the
    production team's EVGEN layout, from the composed tags. DIS:
    ``DIS/pythia8.316-1.0/NC/noRad/ep/10x100/q2_10to100`` and
    ``pythia8.316-1.0_NC_noRad_ep_10x100_q2_10to100``. Any other
    process follows the exclusive samples' layout, the physics tag's
    category as the top directory and the tag's state, mechanism and
    beam_config (those present, in that order) as the qualifier:
    ``EXCLUSIVE/UPSILON/eSTARlight1.2.0/ep/9x275/1s_photo_hiAcc`` and
    ``eSTARlight1.2.0_UPSILON_1s_photo_hiAcc_ep_9x275``. The name a job
    generates under is this stem with ``_run<NNN>`` for its row. A
    particle gun takes the SINGLE layout its produced samples have:
    ``SINGLE/pi+/1GeV/3to50deg`` and ``pi+_1GeV_3to50deg``."""
    if is_particle_gun(task):
        gun = gun_config(task)
        parts = (gun['particle'], gun['energy'], gun['sample'])
        return 'SINGLE/' + '/'.join(parts), '_'.join(parts)
    ds = task.dataset
    physics = ds.physics_tag.parameters or {}
    evgen = ds.evgen_tag.parameters or {}
    process = str(physics.get('process') or '')
    # The generator token as the layout writes it, the inverse of the
    # catalog grammar (pcs/physics_match.py _split_gen_token): pythia8
    # with version 8.316-1.0 is 'pythia8.316-1.0', the major digit shared
    # by family and version; any other generator is name and version
    # joined as they came apart.
    gen_name = str(evgen.get('generator') or '')
    gen_version = str(evgen.get('generator_version') or '')
    m = re.fullmatch(r'pythia(\d)', gen_name.lower())
    if m and gen_version.startswith(m.group(1)):
        generator = f'pythia{gen_version}'
    else:
        generator = f'{gen_name}{gen_version}'
    species = str(physics.get('beam_species') or 'ep')
    beams = f"{physics.get('beam_energy_electron')}x{physics.get('beam_energy_hadron')}"
    if process.upper().startswith('DIS'):
        category, _, current = process.partition('_')
        current = current or 'NC'
        rad = 'noRad' if str(evgen.get('radiative') or 'off').lower() == 'off' else 'Rad'
        q2 = str(physics.get('q2_range') or '')
        path = '/'.join([category, generator, current, rad, species, beams, q2])
        stem = '_'.join([generator, current, rad, species, beams, q2])
        return path, stem
    area = str(ds.physics_tag.category.name or 'Exclusive').upper().replace(' ', '_')
    qualifier = '_'.join(str(physics[key])
                         for key in ('state', 'mechanism', 'channel', 'beam_config')
                         if physics.get(key))
    path = '/'.join([area, process.upper(), generator, species, beams]
                    + ([qualifier] if qualifier else []))
    stem = '_'.join([generator, process.upper()] + ([qualifier] if qualifier else [])
                    + [species, beams])
    return path, stem


def _evgen_manifest_internal(task, events_per_job):
    """One manifest row per job for an internal-EVGEN task: the sample
    the job generates, named as an external one would be, so the
    payload's naming and registration run unchanged. The job count is
    the config's ``n_jobs``; a trial takes the first row."""
    path, stem = internal_evgen_sample(task)
    if is_particle_gun(task):
        return _gun_manifest(task, path, stem, events_per_job)
    cfg = task.get_effective_config()
    data = cfg.get('data') or {}
    n_jobs = int(data.get('n_jobs') or 1)
    if n_jobs <= 0:
        raise ValueError('n_jobs on the config must be positive for internal EVGEN')
    return [f'{path}/{stem}_run{i:03d},hepmc3.tree.root,{events_per_job},0000'
            for i in range(n_jobs)]


def _gun_manifest(task, path, stem, events_per_job):
    """A particle-gun task's rows: one stem and its chunks, as the legacy
    steering manifests were, summing to the dataset's included
    expected-events target exactly, the last chunk carrying the
    remainder (a gun row skips no events, so a short one is safe). A
    trial with no target is sized by its own event count."""
    ds = task.dataset
    target = ds.expected_events if (ds.expected_events_source or '') == 'included' else None
    if (not target or target <= 0) and (ds.metadata or {}).get('trial'):
        # A trial's target is its own event count, in chunks of its per-job
        # count; within one chunk it is one row (PCS.md § Trials).
        target = int((ds.metadata or {}).get('trial_events') or events_per_job)
    if not target or target <= 0:
        raise ValueError(
            'a particle-gun task is sized by its dataset\'s included '
            'expected-events target, and none is recorded')
    chunks = -(-int(target) // events_per_job)
    if chunks > GUN_MAX_CHUNKS:
        raise ValueError(
            f'{chunks} chunks of {events_per_job} events for {target}, past '
            f'the {GUN_MAX_CHUNKS} the four-digit chunk names (0000 to 9999) allow')
    last = int(target) - events_per_job * (chunks - 1)
    return [f'{path}/{stem},steer,{events_per_job if i < chunks - 1 else last},{i:04d}'
            for i in range(chunks)]


# A diverted registration carries the attempt's mark after the chunk
# (``<stem>.<chunk>.p<mark>.eicrecon.edm4eic.root``, register_to_rucio
# derived_did_name): the same row, a second copy.
RECO_LFN_TAIL_RE = re.compile(r'\.(\d{4,})(?:\.p\w+)?\.eicrecon\.edm4eic\.root$')
TRY_SEGMENT_RE = re.compile(r'^try\d+$')


def try_number(segment):
    """The try a path segment names: N for ``tryN``, 1 for anything else
    (a file or dataset under no try segment is of the first run)."""
    return int(segment[len('try'):]) if TRY_SEGMENT_RE.match(segment or '') else 1


def latest_try_first(datasets, root):
    """Dataset paths under ``root`` in the try order of the delivery
    record (``delivery_daily.count_each_row_once``): the highest try
    first, the base dataset (no try segment) last, so the first holder
    of a row is the latest try's copy. It is that rule's try order
    restated for ``scripts/check_try_duplicates.py``: keep the two the
    same. Only the try order is restated. The record's three bounds (a
    copy at an unmapped location, of the build day, or with no measured
    events) are not, and
    the record settles a base copy against a ``try1`` copy, both of the
    first try, by registration, which a dataset path does not show: the
    base goes after ``try1`` here."""
    def order(name):
        segment = name[len(root):].strip('/').split('/', 1)[0]
        return -try_number(segment), not TRY_SEGMENT_RE.match(segment), name
    return sorted(datasets, key=order)


def reco_row_try(name, prefix=''):
    """(row key, try number) of a RECO file: the manifest row it delivers,
    as (version, config, relative dir, stem, chunk), and the try it was
    written by, or (None, None) for a name that is not a RECO output. The
    payload's naming convention (simulation_campaign_hepmc3 run.sh)
    writes each input row's RECO file to ``RECO/<ver>/<config>/<input dir
    below EVGEN>/<stem>.<chunk>.eicrecon.edm4eic.root``, and a rerun
    writes under its try segment (TAG_PREFIX=tryN, _add_try_env) with
    the row the same below it, and a diverted registration carries the
    attempt's mark after the chunk, so the key maps one-to-one onto
    manifest rows across every attempt and every copy of a version. The
    try number is the segment's N, and 1 for a file under no try
    segment: the first run of the task.

    ``prefix`` is the task's own output prefix (``output_prefix``), which
    the payload writes between the configuration and the try segment:
    ``RECO/<ver>/<config>/<prefix>/[tryN/]<input dir>/...`` for a
    background-mixed task. It is left out of the key when the name
    carries it, so a prefixed task's files key onto its manifest rows
    like any other task's. A name without the prefix is keyed as it is."""
    m = RECO_LFN_TAIL_RE.search(name)
    if not m:
        return None, None
    parts = [p for p in name[:m.start()].split('/') if p]
    if len(parts) < 4 or parts[0] != 'RECO':
        return None, None
    below = parts[3:]
    lead = [p for p in str(prefix or '').split('/') if p]
    if lead and below[:len(lead)] == lead:
        below = below[len(lead):]
    number = try_number(below[0]) if below else 1
    if below and TRY_SEGMENT_RE.match(below[0]):
        below = below[1:]
    if not below:
        return None, None
    return (parts[1], parts[2], '/'.join(below[:-1]), below[-1], m.group(1)), number


def reco_row_key(name, prefix=''):
    """The manifest row a RECO file delivers, as (version, config,
    relative dir, stem, chunk), or None for a name that is not a RECO
    output: the key of ``reco_row_try``, the same for every try and every
    copy of a version."""
    return reco_row_try(name, prefix)[0]


def output_prefix(task):
    """The path prefix the task's outputs carry between the configuration
    and the input directory, before any try segment; '' for a task
    without one. It is the ``TAG_PREFIX`` ``_evgen_env`` gives the
    payload: the sample prefix (``production_sample_prefix``) where one
    is set, else the background tag's ``bg_tag_prefix`` for a
    background-mixed task. Read from those two directly, so a caller
    keying every task of a campaign does not compose a payload
    environment per task."""
    prefix = (task.overrides or {}).get('production_sample_prefix')
    if not prefix and task.get_effective_config().get('bg_mixing'):
        prefix = _bg_param(task, 'bg_tag_prefix')
    return str(prefix or '').strip('/')


def _delivered_row_keys(task):
    """The (relative-dir, stem, chunk) keys of every RECO file already
    delivered for this task across its attempts — registered in JLab
    Rucio and arrived, with an AVAILABLE replica on at least one RSE —
    with the DIDs checked and the per-DID arrival counts.

    Sources the task's recorded RECO outputs (``overrides['outputs']``
    entries and ``output_refs``, written by the lineage sweeps) and lists
    each against JLab Rucio. Arrival is judged first at the dataset level
    (one fast call: registered versus available file counts per RSE); a
    dataset complete on any RSE needs no file resolution, otherwise the
    files are resolved by DID in batches and those without an available
    replica anywhere are left out of the delivered set. The payload's
    naming convention (simulation_campaign_hepmc3 run.sh) writes each
    input row's RECO file to ``RECO/<ver>/<config>/<input dir below
    EVGEN>/<stem>.<chunk>.eicrecon.edm4eic.root``, so the key maps
    one-to-one onto manifest rows. Returns (None, [], {}) when the task
    records no RECO outputs — there is nothing to diff against, and the
    caller refuses.
    """
    from .services import (fetch_jlab_rucio_did_files,
                           fetch_jlab_rucio_dataset_arrival,
                           fetch_jlab_rucio_unarrived_files)
    overrides = task.overrides or {}
    # Only the task's own outputs count. output_refs are datasets owned
    # by other tasks, attached by filter overlap (EPICPROD_DATA_LINEAGE.md
    # § Output ownership); their files share the path below the version
    # and the stem with this task's, so diffing against them credited
    # rows whose own output is missing (task 7392: 5392 rows, 5389 files).
    dids = []
    for entry in (overrides.get('outputs') or []):
        if str(entry.get('stage', '')).upper() == 'RECO' and entry.get('did'):
            dids.append(entry['did'])
    dids = sorted(set(dids))
    if not dids:
        return None, [], {}
    # A background-mixed task writes under its background tag's prefix
    # (RECO/<ver>/<config>/Bkg_.../[tryN/]<input dir>); the key leaves
    # the prefix out so the files match the manifest rows.
    prefix = output_prefix(task)
    keys = set()
    arrival = {}
    for did in dids:
        scope, sep, name = did.partition(':')
        if not sep:
            scope, name = 'epic', did
        names = [str(f.get('name') or '')
                 for f in fetch_jlab_rucio_did_files(scope, name)]
        summary = fetch_jlab_rucio_dataset_arrival(scope, name)
        complete = any(
            r.get('length') is not None
            and r.get('available_length') == r.get('length')
            for r in summary)
        unarrived = (set() if complete
                     else fetch_jlab_rucio_unarrived_files(scope, names))
        arrival[did] = {'registered': len(names),
                        'unarrived': len(unarrived),
                        'rses': summary}
        for fname in names:
            if fname in unarrived:
                continue
            key = reco_row_key(fname, prefix)
            if key is not None:
                keys.add(key[2:])
    return keys, dids, arrival


def _residual_rows(task, csv_rows, delivered=None, exclude=None):
    """The manifest rows whose RECO output is not delivered — not
    registered, or registered without an available replica — with the
    coverage record. ``delivered`` is the precomputed
    ``_delivered_row_keys`` result when the caller already has it.
    Raises ValueError with the refusal reason when the residual cannot
    be established honestly (design: JEDI_INTEGRATION.md § Residual
    rerun)."""
    keys, dids, arrival = (delivered if delivered is not None
                           else _delivered_row_keys(task))
    if keys is None:
        raise ValueError(
            'no recorded RECO outputs to diff against — run the Rucio '
            'update first, or rerun the entire task')
    exclude = exclude or set()
    residual = []
    excluded = 0
    for seq, row in enumerate(csv_rows, 1):
        file_col, _ext, _nev, chunk = row.split(',')[:4]
        head, _, stem = file_col.rpartition('/')
        if (head, stem, chunk) not in keys:
            if seq in exclude:
                excluded += 1
            else:
                residual.append(row)
    files_registered = sum(a['registered'] for a in arrival.values())
    files_unarrived = sum(a['unarrived'] for a in arrival.values())
    if not residual:
        if excluded:
            raise ValueError(f'zero residual: all undelivered rows are excluded ({excluded}); nothing to rerun')
        raise ValueError(
            f'zero residual: all {len(csv_rows)} manifest rows have '
            f'RECO outputs registered and arrived at JLab; nothing to '
            f'rerun')
    return residual, {
        'rows_total': len(csv_rows),
        'rows_residual': len(residual),
        'rows_excluded': excluded,
        'checked_dids': dids,
        'files_registered': files_registered,
        'files_unarrived': files_unarrived,
        'arrival': arrival,
    }


# The PanDA taskPriority band of production (CONTINUOUS_PRODUCTION.md,
# The dispatcher, Priority): priority levels 1, 2 and 3 map to 950, 900
# and 850; a task with no level submits at 800; PanDA dispatches
# activated jobs by this value within a global share.
TASK_PRIORITY_BY_LEVEL = {1: 950, 2: 900, 3: 850}
TASK_PRIORITY_UNSET = 800
PRIORITY_LEVELS = (1, 2, 3)


def prodtask_events_per_job(task, cfg=None):
    """The per-job event count of a task's manifest: the configuration's
    ``events_per_job``, else the measured cost of a trial of the edition
    and the configuration's target job length (the production team's own
    formula), bounded by the task's own override where it carries one.
    0 when nothing sizes it."""
    es = (task.overrides or {}).get('event_service')
    if es:
        from swf_epicprod.production_es import definition
        return definition(es)['events_per_job']
    md = (task.dataset.metadata if task.dataset_id else None) or {}
    if md.get('trial') and int(md.get('trial_events_per_job') or 0) > 0:
        # A trial's per-job count, given or estimated when it was composed
        # or set from the timing its measuring run took (PCS.md § Trials).
        return int(md['trial_events_per_job'])
    if cfg is None:
        cfg = task.get_effective_config()
    data = cfg.get('data') or {}
    n_events = int(data.get('events_per_job') or 0)
    if n_events <= 0:
        from .services import events_per_job_from_cost
        n_events = events_per_job_from_cost(
            task.dataset, cfg.get('target_hours_per_job')) or 0
    override = events_per_job_override(task)
    if override:
        n_events = min(n_events, override) if n_events > 0 else override
    if n_events <= 0:
        # A trial runs its own event count when nothing else sizes the job:
        # it is how the per-job count is measured (PCS.md § Trials).
        if md.get('trial'):
            n_events = int(md.get('trial_events') or 0)
    return n_events


def prodtask_manifest_rows(task, cfg=None):
    """The number of jobs a first submission of the task declares: the
    rows of its per-job manifest over the matched inputs (one row per
    job for an internal-EVGEN task). None when the task cannot be sized
    or has no input."""
    es = (task.overrides or {}).get('event_service')
    if es:
        from swf_epicprod.production_es import definition
        bounded = definition(es)
        if bounded.get('input') == 'evgen':
            return bounded['files']  # one job per staged file
        return bounded['events'] // bounded['events_per_job']
    if cfg is None:
        cfg = task.get_effective_config()
    n_events = prodtask_events_per_job(task, cfg=cfg)
    if n_events <= 0:
        return None
    data = cfg.get('data') or {}
    try:
        if str(data.get('workflow_mode') or 'external_evgen') == 'internal_evgen':
            return len(_evgen_manifest_internal(task, n_events))
        if not task.has_input:
            return None
        return len(_evgen_manifest_from_inputs(task, n_events))
    except ValueError:
        return None


def pinned_site(task, cfg=None, ds=None):
    """The PanDA queue a task is placed on, '' when nobody placed it
    (CONTINUOUS_PRODUCTION.md, Placement): an unplaced task is placed on
    the recommended production queue when it is submitted. A trial's
    site is the destination it was fired at to qualify, so it outranks
    the task's and the configuration's: a trial that records GREX and
    submits to OSG qualifies the wrong path and reports success for it."""
    if cfg is None:
        cfg = task.get_effective_config()
    if ds is None:
        ds = task.dataset
    trial_site = str(((ds.metadata if ds is not None else None) or {}).get('trial_site') or '')
    return trial_site or cfg.get('panda_site') or ''


def prodtask_priority_level(task, plan=None):
    """The production priority level of a task (1 to 3, or None) and its
    source: the task's own value (seeded from its request, carried by
    instancing), else the campaign plan's entry for the task's physics
    configuration, else the request's: the task's own request, else the
    best of the requests anchored to its configuration, the priority the
    plan row shows. ``(level, source)`` with source
    one of task, plan, request, none. ``plan`` is the campaign's plan
    document when the caller holds it (a page reading a thousand tasks
    reads the plan once); absent, it is read here."""
    if task.priority in PRIORITY_LEVELS:
        return task.priority, 'task'
    ds = task.dataset
    pc = getattr(ds, 'physics_config', None) if ds is not None else None
    if pc is not None and task.campaign_id:
        if plan is None:
            from .services import campaign_plan_get
            plan = campaign_plan_get(task.campaign.name)
        entry = plan.get(pc.label) or {}
        if entry.get('priority') in PRIORITY_LEVELS:
            return entry['priority'], 'plan'
    req = task.request
    if req is not None and req.priority in PRIORITY_LEVELS:
        return req.priority, 'request'
    if ds is not None and ds.physics_config_id:
        from .services import pc_anchored_request_priorities
        level = pc_anchored_request_priorities().get(ds.physics_config_id)
        if level in PRIORITY_LEVELS:
            return level, 'request'
    return None, 'none'


def prodtask_task_priority(task, cfg=None, plan=None):
    """The PanDA ``taskPriority`` of a task and how it was set: an
    explicit value on the task's overrides (an operator's escalation) or
    on the effective configuration's ``task_priority``, else the band of
    its priority level. Returns ``(value, {'level', 'source'})``; raises
    ValueError when an explicit value is not an integer. ``plan`` as in
    ``prodtask_priority_level``."""
    if cfg is None:
        cfg = task.get_effective_config()
    for source, value in (('override', (task.overrides or {}).get('task_priority')),
                          ('config', (cfg.get('data') or {}).get('task_priority'))):
        if value in (None, ''):
            continue
        try:
            return int(value), {'level': None, 'source': source}
        except (TypeError, ValueError):
            raise ValueError(
                f'task_priority on the {source} is {value!r}, not an integer')
    level, source = prodtask_priority_level(task, plan=plan)
    return TASK_PRIORITY_BY_LEVEL.get(level, TASK_PRIORITY_UNSET), {'level': level, 'source': source}


def task_container_image(cfg, override=None):
    """The exact image spelling the submission sends to dispatch."""
    image = override or cfg.get('container_image') or ''
    if not image and cfg.get('jug_xl_tag'):
        image = f"/cvmfs/singularity.opensciencegrid.org/eicweb/eic_xl:{cfg['jug_xl_tag']}"
    if not image:
        raise ValueError('no container image (set container_image or jug_xl_tag on the config)')
    return image


def build_evgen_task_params(task, panda_tasks=None, residual=False,
                            residual_of=None, rows=None, container=None,
                            bad_input_preview=False, residual_exclusion=None,
                            es_canary=None):
    """Build the client-API EVGEN production submission spec from a ProdTask.

    This is the production reproduction of the proven condor-side recipe
    (eic/job_submission_condor submit_csv.sh + submit_panda_api.py, spec only):
    a noInput+noOutput PanDA task whose containerized payload xrootd-streams the
    EVGEN input from JLab and self-registers RECO to JLab Rucio. PCS is the
    single source of truth for the task definition; this returns the high-level
    spec the submit-evgen-task doer turns into the taskParamMap + sandbox under
    the prod-ops agent's credentials. The doer owns the submission kernel; the
    web tier holds no credential and builds no taskParamMap. See
    docs/JEDI_INTEGRATION.md § External EVGEN Inputs.

    Pure mapping — no DB writes, no network. Raises ValueError if the task has
    no EVGEN input bound (a misconfigured task must fail loudly).
    """
    ds = task.dataset
    cfg = task.get_effective_config()
    data = cfg.get('data') or {}

    event_service = (task.overrides or {}).get('event_service')
    # An attempt with a setup of its own (an EVGEN task's tail, the file JEDI
    # leaves out: swf_epicprod/evgen_es.py, tails) is built from it.
    attempt_es = (getattr(panda_tasks, 'metadata', None) or {}).get('event_service') \
        if panda_tasks is not None else None
    if attempt_es:
        event_service = attempt_es
    if es_canary:
        # An Event Service canary of a gun sample: its queue's production
        # shape now, over the sample's plan, ``es_canary`` = (queue, events)
        # (production_es.canary_settings).
        from swf_epicprod.production_es import canary_settings
        event_service = canary_settings(event_service, *es_canary)
    trial = _trial_spec(ds).get('trial')
    if event_service and trial and not es_canary:
        # A trial of an Event Service task runs as Event Service: the task's
        # shape over its input at the trial's event count (docs/PCS.md, Trials).
        from swf_epicprod.production_es import trial_settings
        event_service = trial_settings(event_service, int(trial['events']))
    if event_service:
        if residual:
            raise ValueError('production ES uses native event retries; row-based residual rerun is not supported')
        from swf_epicprod.production_es import definition
        event_service = definition(event_service)
        if event_service.get('input') != 'evgen':
            # A gun sample's one steering row; an EVGEN sample keeps its
            # manifest, whose files the staged input dataset holds.
            rows = [event_service['row']]

    if residual_exclusion is None and panda_tasks is not None:
        residual_exclusion = (getattr(panda_tasks, 'metadata', None) or {}).get('residual_exclusion')
    if residual_exclusion:
        residual_of = residual_exclusion['of']
    residual_coverage = None
    if rows:
        # Explicit rows: a reproduction runs a crashed job's own manifest
        # row (SEGFAULT_DIAGNOSIS.md, Reproduction), so the manifest is
        # given and neither the EVGEN input resolution nor the per-job
        # count is asked of the configuration. Each row is
        # file,ext,nevents,ichunk[,start] as the manifest carries it.
        from . import manifests
        csv_rows = []
        for row in rows:
            if not manifests.MANIFEST_ROW_RE.match(str(row).strip()):
                raise ValueError(f'malformed manifest row: {row!r}')
            csv_rows.append(str(row).strip())
    elif residual:
        # Residual rerun: the workload is the undelivered remainder of the
        # attempt being completed, over the rows that attempt actually ran
        # (pcs/manifests.py; JEDI_INTEGRATION.md § Residual rerun). Each
        # row carries its own nevents, ichunk and start, so nothing is asked of
        # the configuration's per-job event count. Refusal reasons
        # propagate as ValueError.
        from . import manifests
        delivered = _delivered_row_keys(task)
        if delivered[0] is None:
            raise ValueError(
                'no recorded RECO outputs to diff against — run the Rucio '
                'update first, or rerun the entire task')
        try:
            attempt = manifests.choose_attempt(task, residual_of)
            rows, info = manifests.attempt_manifest(
                task, attempt, delivered_keys=delivered[0])
        except manifests.ManifestUnavailable as e:
            raise ValueError(str(e))
        from . import residual_exclusions
        exclude = residual_exclusions.excluded_rows(attempt, rows, residual_exclusion)
        csv_rows, residual_coverage = _residual_rows(
            task, manifests.format_rows(rows), delivered, exclude=exclude)
        residual_coverage['manifest'] = manifests.to_json(info)
        if residual_exclusion:
            residual_coverage['exclusion'] = {
                k: v for k, v in residual_exclusion.items() if k != 'seq_numbers'}
        if bad_input_preview:
            residual_coverage['bad_input'] = residual_exclusions.preview(
                task, attempt, rows, info, csv_rows)
        # The rerun reruns the attempt's own chunks, so its walltime is
        # measured from that attempt's finished jobs, not taken from the
        # configuration's target (JEDI_INTEGRATION.md § Residual rerun).
        from .services import panda_attempt_walltime_hours
        attempt_hours, evidence, longest_hours = panda_attempt_walltime_hours(
            attempt.jedi_task_id)
        residual_coverage['walltime'] = {'hours': attempt_hours,
                                         'evidence': evidence,
                                         'observed_longest_hours': longest_hours}
    else:
        # Per-job manifest (file,ext,nevents,ichunk[,start]), one row per job over
        # the matched Rucio EVGEN files; PanDA's %RNDM→${SEQNUMBER} selects
        # the row in-job.
        n_events = prodtask_events_per_job(task, cfg=cfg)
        if n_events <= 0:
            raise ValueError(
                'set events_per_job on the config, max_events_per_job on the '
                'task, or run a trial so the cost gives the per-job count')
        if str(data.get('workflow_mode') or 'external_evgen') == 'internal_evgen':
            # Internal EVGEN (docs/EPICPROD_INTERNAL_EVGEN.md): the job
            # generates its own sample, so the manifest names the sample
            # each job would have read, one row per job, and the
            # generation environment travels with the payload environment.
            csv_rows = _evgen_manifest_internal(task, n_events)
        else:
            csv_rows = _evgen_manifest_from_inputs(task, n_events)
        trial_md = (ds.metadata or {}) if ds is not None else {}
        if trial_md.get('trial') and not event_service:
            # A trial runs the first rows that hold its events, as a task of
            # that many jobs when it is larger than one (PCS.md § Trials).
            csv_rows = trial_rows(csv_rows, int(trial_md.get('trial_events') or 100))

    # The composed PCS identity is the logical campaign task. The physical
    # PanDA task/outDS name is attempt-specific when this is a retry or site race
    # (try2, try3, ...), carried by the PandaTasks association row.
    env = _evgen_env(task)
    _add_try_env(env, panda_tasks)
    out_ds = (
        getattr(panda_tasks, 'task_name', '') or
        task.composed_name or ds.composed_name or ds.build_dataset_name()
    )

    # Container: the caller's image (a reproduction runs the image the
    # crashed task ran) wins; else the configuration's explicit image; else
    # the cvmfs eic_xl ref from the jug_xl tag, as submit_csv.sh does.
    container = task_container_image(cfg, container)

    # csv_base: a filesystem-safe stem for the per-task manifest in the sandbox.
    csv_base = re.sub(r'[^A-Za-z0-9._-]', '_', out_ds) or 'evgen_input'

    hours = cfg.get('target_hours_per_job')
    walltime_hours = float(hours) if hours is not None else float(data.get('walltime_hours', 2.0))
    site = pinned_site(task, cfg=cfg, ds=ds)
    if residual_coverage and (residual_coverage.get('walltime') or {}).get('hours'):
        walltime_hours = max(walltime_hours,
                             float(residual_coverage['walltime']['hours']))
        # Held just under the named queue's maxtime so brokerage accepts
        # it; the record keeps the estimate, the limit and whether the
        # attempt's jobs outran the declaration (services.panda_queue_walltime_cap).
        from .services import panda_queue_walltime_cap
        walltime_hours, cap = panda_queue_walltime_cap(
            site, walltime_hours, residual_coverage['walltime'].get('observed_longest_hours'))
        if cap:
            residual_coverage['walltime']['queue_limit'] = cap

    task_priority, priority_source = prodtask_task_priority(task, cfg=cfg)

    # The task's owner in PanDA is who submitted this attempt (recorded on
    # it at allocation); a row created by automation (association_sweep,
    # nightly_cron) otherwise credited every submission to the automation.
    submitted_by = str(((panda_tasks.metadata if panda_tasks is not None else None)
                        or {}).get('submitted_by') or '')
    spec = {
        'outDS': out_ds,
        'vo': 'epic',
        'userName': submitted_by or task.created_by,
        'workingGroup': cfg.get('panda_working_group') or 'EIC',
        'site': site,
        'prodSourceLabel': data.get('prod_source_label', 'test'),
        'taskType': data.get('task_type', 'prod'),
        'processingType': data.get('processing_type', 'epicproduction'),
        # The priority line: the level from the task, plan or request,
        # mapped to the production band; the source rides on the spec so
        # the submission record says where the value came from.
        'taskPriority': task_priority,
        'priority': priority_source,
        'containerImage': container,
        'nCore': int(data.get('corecount', 1)),
        'memory': int(data.get('ram_count', 4096)),
        'disk': int(data.get('disk_count', 4096)),
        'walltimeHours': walltime_hours,
        # Scouts default OFF on this path during commissioning (Torre: "this is a
        # test") — skipScout uses walltime directly and avoids the noInput
        # pseudo-input HS06 brokerage pitfall. A config can flip it on later.
        'skipScout': bool(data.get('skip_scout', True)),
        # The PanDA server's reassignment off (JEDI_INTEGRATION.md, Flags):
        # production places and moves its own work, and each server
        # reassignment of a waiting job costs its input an attempt (task
        # 40584, 10/7: 50,000 jobs closed unrun at an idle queue).
        'disableReassign': True,
        'nJobs': len(csv_rows),
        'nEventsPerJob': 1,
        'exec': f'python3 evgen_job_dispatcher.py %RNDM=0 {csv_base}',
        'csvBase': csv_base,
        'csvRows': csv_rows,
        'env': env,
        'residual': residual_coverage,
        # A trial submits as a trial because it is one: its settings ride
        # on the spec so no caller has to remember a flag, and the Submit
        # button on a trial task does the right thing unchanged
        # (docs/PCS.md, Trials).
        **_trial_spec(ds),
    }
    # The datasets the jobs register into, with their metadata, created
    # by the submission doer before the task goes to PanDA
    # (docs/RUCIO_REGISTRATION_CONTRACT.md § 2).
    from swf_epicprod.output_datasets import (
        DID_NAME_MAX, longest_output_did, output_datasets)
    if spec.get('trial'):
        # A trial is the run we read, so everything is on whatever the
        # configuration says: FULL, RECO and a generated EVGEN registered
        # through Rucio and the logs uploaded. Set before the output
        # datasets are derived from this environment, so the datasets
        # created at submission and the job agree (docs/PCS.md, Trials).
        # A particle gun's steering file is not an event sample, so even a
        # trial keeps no EVGEN record of it.
        gun = spec['env'].get('EVGEN_GENERATOR') == GUN_GENERATOR
        spec['env'] = dict(spec['env'], COPYFULL='true', COPYRECO='true',
                           COPYLOG='true', COPYEVGEN='false' if gun else 'true',
                           USERUCIO='true')
        if event_service:
            # An Event Service trial registers what Event Service production
            # registers: the RECO its closes merge (production_es.apply).
            spec['env'].update(COPYFULL='false', COPYLOG='false', COPYEVGEN='false')
    if spec.get('trial') and not event_service:
        spec['trial'] = dict(spec['trial'], jobs=len(csv_rows))
    spec['outputs'] = output_datasets(spec, cfg)
    if event_service:
        from swf_epicprod.production_es import apply
        apply(spec, event_service)
    # Rucio refuses a name past its limit, and a job whose outputs cannot
    # be registered runs for nothing: refuse the spec instead.
    length, name = longest_output_did(spec, spec['outputs'])
    if event_service:
        # ES closes append the PanDA id and close number to the base name.
        length += 32
    if length > DID_NAME_MAX:
        raise ValueError(
            f'an output file name would be {length} characters, past '
            f"Rucio's {DID_NAME_MAX}: {name}")
    return spec


def trial_rows(rows, events):
    """The manifest rows a trial of ``events`` events runs (PCS.md § Trials):
    the task's manifest rows in order until they hold the trial's events, the
    last cut to the remainder. A cut row of an input file keeps its place in
    the file by carrying its start; a particle gun's steering row skips
    nothing and carries none. A trial within the first row's events is that
    row alone, which the dispatcher runs at the trial's count
    (``TRIAL_EVENTS``). When the rows hold fewer events than the trial asks,
    all of them are taken: a trial cannot run events its input does not hold.
    """
    from . import manifests
    parsed = []
    for row in rows:
        m = manifests.MANIFEST_ROW_RE.match(str(row).strip())
        if not m:
            raise ValueError(f'malformed manifest row: {row!r}')
        parsed.append((str(row).strip(), m))
    if not parsed or events <= int(parsed[0][1]['nevents']):
        return [r for r, _ in parsed[:1]]
    out, total = [], 0
    for row, m in parsed:
        n = int(m['nevents'])
        if total + n < events:
            out.append(row)
            total += n
            continue
        left = events - total
        if left == n:
            out.append(row)
        else:
            start = m['start']
            if start is None and m['ext'] != 'steer':
                start = str(int(m['chunk']) * n)
            cut = f"{m['file']},{m['ext']},{left},{m['chunk']}"
            if m['ext'] != 'steer' and start is not None and int(start) > 0:
                cut += f',{start}'
            out.append(cut)
        break
    return out


def _trial_spec(ds):
    """The trial settings of a trial's dataset, or nothing at all.

    The trial number and its settings live in the dataset's metadata and
    the composed name is derived from them, so this reads the record
    rather than parsing the name.
    """
    from .trials import trial_output_root  # late import: avoid cycle
    md = (ds.metadata or {}) if ds is not None else {}
    number = md.get('trial')
    if not number:
        return {}
    return {'trial': {
        'number': int(number),
        'events': int(md.get('trial_events') or 100),
        'outputRoot': str(md.get('trial_output_root')
                          or trial_output_root(ds.composed_name)),
        'lifetimeDays': int(md.get('trial_lifetime_days') or 14),
        'site': str(md.get('trial_site') or ''),
    }}
