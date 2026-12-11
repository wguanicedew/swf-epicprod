"""Trials: proving a configuration by running it small and for real.

A trial is a standing production task of its own, modelled on the
configuration it proves — the same tags, the same input, the same
payload, the same submission path — differing only in scale, in where
its outputs land, and in that it counts toward no physics
(docs/PCS.md, Trials). It is offered to the requesting physics group,
and what its role is for them is theirs to say.

Its identity is the configuration's name with the logical trial suffix,
``…r1.trial`` and then ``.trial2`` for the variants a configuration
needs before it is right. The trial number lives in the dataset's
metadata and the composed name is derived from it on every save, so the
name and the flag cannot disagree. Nothing here touches the
configuration it proves.
"""
import logging

from django.db import transaction

from .models import Dataset, ProdTask
from .name_tokens import trial_number_from_name

_log = logging.getLogger(__name__)

# What a trial runs by default: enough events to exercise the whole
# chain and see concurrency behave, few enough to finish in minutes.
DEFAULT_TRIAL_EVENTS = 100

# Trial outputs land here, beside the canary's own root, each trial under
# its own composed name with the production substructure beneath, so a
# physics group reads them in the shape real data has, nothing can
# mistake them for production, and no two trials share a DID.
TRIAL_OUTPUT_ROOT = 'TEST/trial'


def trial_output_root(name):
    """Where the trial named ``name`` lands its outputs, its own root."""
    return f'{TRIAL_OUTPUT_ROOT}/{name}'

# Long enough for a group to look, short enough that nobody curates it:
# what survives a trial is the acceptance and the record, not the data.
TRIAL_LIFETIME_DAYS = 14

# The source's overrides that belong to its own run, not to a trial of its
# configuration (PCS.md § Trials): its sample's output namespace and the site
# feeders' markers, since a trial runs under its own name; a site's
# input-staging record, which names the source's staging job; and where the
# source was placed, since the trial runs where it is composed for
# (trial_site); and the source's recorded output datasets (outputs,
# output_refs), since a trial writes only under its own root. Copied, the
# source's pin overrode the trial's site, and the trial was listed as a
# producer of the source's production datasets. The Event Service setup is
# kept: a trial of an Event Service task runs as Event Service at the trial's
# event count (production_es.trial_settings).
TRIAL_DROPPED_OVERRIDES = ('production_sample_prefix', 'google_production',
                           'perlmutter_production', 'site_input', 'panda_site', 'placed_by',
                           'outputs', 'output_refs')


# A trial of more events than one job holds runs as a task of jobs this long
# when the configuration sets no target job length (docs/PCS.md, Trials).
TRIAL_JOB_HOURS = 2


def _per_job_from_cost(cost, hours):
    """Events in a job of ``hours`` at a measured cost, the production team's
    formula: (3600 × hours − fixed seconds) / seconds per event, at least
    one. None when the cost measures nothing."""
    try:
        per_event = float((cost or {}).get('per_event_s') or 0)
        init_s = float((cost or {}).get('init_s') or 0)
    except (TypeError, ValueError):
        return None
    if per_event <= 0:
        return None
    return max(1, int((3600.0 * float(hours) - init_s) / per_event))


def estimate_events_per_job(task, edition=None):
    """The per-job event count a trial of ``task``'s configuration runs at
    when the composer gives none, and the basis for it, as ``(events,
    basis)`` (docs/PCS.md, Trials): the configuration's ``events_per_job``,
    else the edition's measured cost over the configuration's target job
    length, two hours where it sets none. ``edition`` is the edition whose
    cost is read, the task's own by default. The task's own per-job bound
    caps the result. ``(0, '')`` for an Event Service task, whose trial is
    one Event Service job, and when the edition has no measured cost: such
    a trial runs DEFAULT_TRIAL_EVENTS first to measure it."""
    if (task.overrides or {}).get('event_service'):
        return 0, ''
    from .commands import events_per_job_override  # late import: avoid cycle
    cfg = task.get_effective_config()
    data = cfg.get('data') or {}
    hours = float(cfg.get('target_hours_per_job') or TRIAL_JOB_HOURS)
    events = int(data.get('events_per_job') or 0)
    basis = f"the configuration's {events:,} events per job" if events > 0 else ''
    if events <= 0:
        if edition is None:
            edition = task.dataset if task.dataset_id else None
        cost = ((edition.metadata or {}).get('cost') or {}) if edition else {}
        events = _per_job_from_cost(cost, hours) or 0
        if events > 0:
            basis = (f"the measured {float(cost['per_event_s']):g} s per event, "
                     f"{hours:g}-hour jobs")
    cap = events_per_job_override(task)
    if cap and events > cap:
        events = cap
        basis += f", bounded by the task's {cap:,} events per job"
    return (events, basis) if events > 0 else (0, '')


def trials_of(dataset):
    """Every trial dataset of one configuration, oldest number first."""
    if dataset is None:
        return Dataset.objects.none()
    base = dataset.composed_name
    return (Dataset.objects
            .filter(composed_name__startswith=f'{base}.trial')
            .order_by('id'))


def next_trial_number(dataset):
    """The number the next trial of this configuration takes."""
    used = {trial_number_from_name(d.composed_name) for d in trials_of(dataset)}
    number = 1
    while number in used:
        number += 1
    return number


@transaction.atomic
def compose_trial(source_task, events=DEFAULT_TRIAL_EVENTS, site='',
                  created_by='', trial_number=None, prod_config=None,
                  input_did='', events_per_job=None):
    """Mint a trial of ``source_task``'s configuration and return its task.

    The trial is a new Dataset and ProdTask carrying the source's tags
    unchanged; only the metadata differs, and the name follows from it.
    The source task and its dataset are not touched — a trial is never
    the production task wearing trial apparatus.

    ``events_per_job`` sizes the jobs of a trial larger than one job; when
    it is not given the estimate (``estimate_events_per_job``) is recorded
    with its basis. A trial within one job runs as that one job.
    """
    source = source_task.dataset
    if source is None:
        raise ValueError(
            f'{source_task.name} has no dataset to model a trial on')
    number = int(trial_number or next_trial_number(source))
    events = int(events or DEFAULT_TRIAL_EVENTS)
    if events_per_job:
        per_job = int(events_per_job)
        per_job_basis = 'set when the trial was composed'
    else:
        per_job, per_job_basis = estimate_events_per_job(source_task)
    # Without a per-job count a trial larger than the default runs the
    # default first to measure the timing, then the rest at the count the
    # timing gives (trials_awaiting_cost, release_awaiting_trials).
    measure_first = (not per_job and events > DEFAULT_TRIAL_EVENTS
                     and not (source_task.overrides or {}).get('event_service'))

    # A task's inputs are read from its dataset's matched Rucio entries
    # (ProdTask.inputs, EPICPROD_EVGEN_INPUTS.md), so a trial takes the
    # source's matched inputs, or the one named here when the source has
    # none — which is the case for a configuration PCS adopted from PanDA
    # rather than composed. The assimilation refreshes the detail later.
    matched = list((((source.metadata or {}).get('rucio') or {})
                    .get('matched') or []))
    if not matched and input_did:
        matched = [{'did': input_did, 'stage': 'evgen'}]

    edition = Dataset(
        scope=source.scope,
        detector_version=source.detector_version,
        detector_config=source.detector_config,
        campaign=source.campaign,
        physics_tag=source.physics_tag,
        evgen_tag=source.evgen_tag,
        simu_tag=source.simu_tag,
        reco_tag=source.reco_tag,
        background_tag=source.background_tag,
        sample_name=source.sample_name,
        blocks=1, block_num=1,
        metadata={
            'trial': number,
            'trial_events': events,
            **({'trial_events_per_job': per_job,
                'trial_events_per_job_basis': per_job_basis} if per_job else {}),
            **({'trial_measure_first': True} if measure_first else {}),
            'trial_site': site or '',
            'trial_lifetime_days': TRIAL_LIFETIME_DAYS,
            'source': {'kind': 'trial', 'location': source.composed_name},
            **({'rucio': {'matched': matched}} if matched else {}),
            # A production sample's gun identity and generation plan
            # (pcs.production_samples): its sample name is the gun's angular
            # range and the sample discriminator, read from this record.
            **({'production_sample': source.metadata['production_sample']}
               if (source.metadata or {}).get('production_sample') else {}),
        },
        created_by=created_by or 'trial',
    )
    # build_dataset_name reads the trial number from metadata, so the
    # composed name carries the suffix without anyone appending it.
    name = edition.build_dataset_name()
    edition.dataset_name = name
    edition.composed_name = name
    edition.did = f'{edition.scope}:{name}.b1'
    # The output root carries the trial's own name, so its files and its
    # dataset are its own: the payload names an output by directory and
    # input file, and a root shared by every trial of a configuration
    # gave them all one DID.
    edition.metadata['trial_output_root'] = trial_output_root(name)
    edition.save()

    # inputs and input_source_location are derived properties, not
    # fields: a task's input is its dataset's matched entries, set above.
    task = ProdTask(
        name=name, status='draft', dataset=edition,
        campaign=source_task.campaign,
        prod_config=prod_config or source_task.prod_config,
        request=source_task.request,
        requestor=source_task.requestor,
        overrides={key: value for key, value in (source_task.overrides or {}).items()
                   if key not in TRIAL_DROPPED_OVERRIDES},
        created_by=created_by or 'trial',
    )
    task.save()
    _log.info('trial %s composed from %s (%s events, %s per job: %s)',
              name, source_task.name, events, per_job or 'one job',
              per_job_basis or 'no estimate')
    return task
