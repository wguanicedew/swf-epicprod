"""Physics-configuration resolution (CAMPAIGN_CONTINUUM.md).

A physics configuration is the campaign-invariant identity behind
dataset editions: physics tag + evgen identity (+ background tag) +
sample variant. Editions realize it per campaign, adding that campaign's
simu/reco tags, detector config, and version segment. This module
derives a canonical configuration key from any edition and groups
editions by it — the shared core consumed by the instancing merge rule,
the request matcher, and the physics-configuration view.

Resolution policy (never guess):

- **Physics**: the bound physics tag is canonical — tags are created and
  matched on the full physics axis set, so tag equality is physics
  equality.
- **Evgen**: the path observation is derived with
  ``physics_match.derive_evgen`` and compared with the bound tag. Where
  they agree (or only one side resolves), that identity is used. Where
  they conflict, the path wins and the edition is flagged — the known
  overloaded-default bindings (e.g. ``e1`` carrying pythia8 8.310 on
  editions whose paths name other generators) make tag-trust unsafe,
  while a curated tag on a path that derives nothing stands unchallenged.
  Where neither side resolves, the configuration is **unresolved** and
  keyed by its own tag labels so it can never falsely merge. The
  afterburner preset is an axis a path states only in an ``_ABCONV``
  segment; where the path states none, the tag's preset is not a
  conflict and the tag's identity stands (``evgen_tag_refines``).
- **Sample**: the stored ``sample_name``, else the single-particle angle
  derived from the path; empty means the configuration has no variant.
"""
from .physics_match import (_KNOWN_AREAS, _NAMED_BUILDS, derive_evgen,
                            single_particle_angle)


def _source_path(dataset):
    """The edition's observed path: the recorded source location with any
    Rucio scope prefix and leading stage/version segments stripped down to
    the physics-bearing tail."""
    location = ((dataset.metadata or {}).get('source') or {}).get('location', '')
    if not location:
        return ''
    path = location.split(':', 1)[-1].lstrip('/')
    if '/' not in path and path.startswith('group.'):
        # A PanDA-convention dot-named DID (the naming ruling, PCS.md):
        # the readable tail after scope/version/detector follows the same
        # physics grammar dot-separated. Dot-splitting fragments dotted
        # version tokens (pythia8.316-1.0 -> pythia8, 316-1, 0); a pure
        # version fragment re-merges into its predecessor, restoring the
        # slash-path segment shape. A named build's version is its own
        # segment in that shape (pythia6-eic/1.0.0), so the fragment after
        # a named build starts one. Non-version tokens (100MeV, 18x275,
        # q2_1to10) never match the fragment pattern.
        import re
        parts = path.split('.')
        for i, token in enumerate(parts):
            if token in _KNOWN_AREAS:
                segments = []
                for part in parts[i:]:
                    if (segments and re.fullmatch(r'\d+(?:-\d+)*', part)
                            and segments[-1].lower() not in _NAMED_BUILDS):
                        segments[-1] += '.' + part
                    else:
                        segments.append(part)
                path = '/'.join(['EVGEN'] + segments)
                break
        else:
            return ''
    segs = path.split('/')
    # physics_match expects EVGEN-rooted paths. A produced
    # RECO/FULL/SIMU path (<stage>/<version>/<detector>/<physics...>)
    # carries the same physics grammar after its three head segments, so
    # it reduces onto the EVGEN root; an EVGEN path keeps its root.
    for head in ('RECO', 'FULL', 'SIMU'):
        if head in segs[:6]:
            idx = segs.index(head)
            return 'EVGEN/' + '/'.join(segs[idx + 3:])
    if 'EVGEN' in segs[:6]:
        return '/'.join(segs[segs.index('EVGEN'):])
    return path


def evgen_tag_refines(tag_key, path_key):
    """Whether an evgen tag's identity agrees with a path's derived identity,
    both (generator, generator_version, radiative, afterburner_preset)
    lowercased. Equal agrees; so does a tag that adds an afterburner preset
    where the path states none: only an ``_ABCONV`` segment names the preset,
    so a sample converted with a preset other than its beam species' (an eAg
    sample through the eAu preset, e99) is recorded by its tag alone."""
    if tag_key == path_key:
        return True
    return (tuple(tag_key[:3]) == tuple(path_key[:3])
            and not path_key[3] and bool(tag_key[3]))


def evgen_identity(dataset):
    """(identity, provenance) for the edition's evgen axis.

    identity: (generator, generator_version, radiative, afterburner_preset) lowercased, or
    None when unresolved. provenance: 'tag' | 'path' | 'tag+path' |
    'path-over-tag' (conflict, path won) | 'unresolved'.
    """
    # Unsaved probe editions (pcs/reconcile.py) carry no evgen_tag; the
    # _id guard keeps the non-nullable FK descriptor from raising on them.
    tag = dataset.evgen_tag if dataset.evgen_tag_id else None
    params = (tag.parameters or {}) if tag else {}
    tag_key = None
    if params.get('generator'):
        tag_key = (str(params.get('generator', '')).lower(),
                   str(params.get('generator_version', '')).lower(),
                   str(params.get('radiative', '')).lower(),
                   str(params.get('afterburner_preset', '')).lower())
    derived = derive_evgen(_source_path(dataset))
    path_key = None
    if derived and derived.get('generator'):
        path_key = (str(derived.get('generator', '')).lower(),
                    str(derived.get('generator_version', '')).lower(),
                    str(derived.get('radiative', '')).lower(),
                    str(derived.get('afterburner_preset', '')).lower())

    if tag_key and path_key:
        if evgen_tag_refines(tag_key, path_key):
            return tag_key, 'tag+path'
        return path_key, 'path-over-tag'
    if tag_key:
        return tag_key, 'tag'
    if path_key:
        return path_key, 'path'
    return None, 'unresolved'


def sample_identity(dataset):
    """The edition's sample variant: stored name, else the derived
    single-particle angle, else ''."""
    if dataset.sample_name:
        return dataset.sample_name
    return single_particle_angle(_source_path(dataset)) or ''


def physics_config_key(dataset):
    """The edition's physics-configuration key and resolution detail.

    Returns {'key': tuple, 'evgen': tuple|None, 'evgen_source': str,
    'sample': str, 'resolved': bool}. The key is hashable and stable:
    (physics tag label, evgen identity, background tag label, sample).
    Unresolved evgen keys embed the edition's own tag labels so distinct
    unresolved editions never merge.
    """
    physics = dataset.physics_tag.tag_label if dataset.physics_tag else ''
    background = dataset.background_tag.tag_label if dataset.background_tag else ''
    evgen, source = evgen_identity(dataset)
    sample = sample_identity(dataset)
    if evgen is None:
        evgen_part = ('unresolved',
                      dataset.evgen_tag.tag_label if dataset.evgen_tag_id else '',
                      dataset.pk)
    else:
        evgen_part = evgen
    return {
        'key': (physics, evgen_part, background, sample),
        'evgen': evgen,
        'evgen_source': source,
        'sample': sample,
        'resolved': evgen is not None and bool(physics),
    }


def group_editions(datasets):
    """Group dataset editions by physics configuration.

    Returns {key: {'editions': [(dataset, detail), ...],
    'campaigns': {campaign_name, ...}}} — one entry per configuration,
    its editions across whatever campaigns the input spans. Callers pass
    one row per composed identity (block rows collapse upstream).

    Two passes: the first resolves every edition and observes which evgen
    tags conflict with path derivations anywhere in the population; the
    second demotes tag-only resolutions on those observed-overloaded tags
    to unresolved — a tag caught asserting the wrong generator elsewhere
    (the e1 default-binding pool) cannot stand uncorroborated, and an
    unresolved edition keys uniquely so it can never falsely merge.
    """
    details = [(dataset, physics_config_key(dataset)) for dataset in datasets]
    overloaded = {
        dataset.evgen_tag_id for dataset, detail in details
        if detail['evgen_source'] == 'path-over-tag' and dataset.evgen_tag_id
    }
    groups = {}
    for dataset, detail in details:
        if (detail['evgen_source'] == 'tag'
                and dataset.evgen_tag_id in overloaded):
            detail = dict(detail)
            detail['evgen'] = None
            detail['evgen_source'] = 'unresolved'
            detail['resolved'] = False
            physics, _, background, sample = detail['key']
            detail['key'] = (physics,
                             ('unresolved',
                              dataset.evgen_tag.tag_label, dataset.pk),
                             background, sample)
        entry = groups.setdefault(detail['key'],
                                  {'editions': [], 'campaigns': set()})
        entry['editions'].append((dataset, detail))
        if dataset.campaign_id:
            entry['campaigns'].add(dataset.campaign.name)
    return groups


def config_name(detail):
    """Canonical physics-configuration name from a physics_config_key
    result: the invariant parts composed — physics tag, semantic evgen
    identity, background tag, sample. One string serving as display
    name, URL slug, and the stored PhysicsConfig.config_key; matched
    whole, never parsed."""
    physics, evgen_part, background, sample = detail['key']
    evgen = detail['evgen']
    if evgen is not None:
        generator, version, radiative, preset = evgen
        segment = generator + (f'-{version}' if version else '')
        if radiative == 'off':
            segment += '.norad'
        elif radiative == 'on':
            segment += '.rad'
        elif radiative:
            segment += f'.{radiative}'
        if preset:
            segment += f'.{preset}'
    else:
        segment = '.'.join(str(part) for part in evgen_part if part != '')
    parts = [physics or 'p0', segment]
    if background:
        parts.append(background)
    if sample:
        parts.append(sample)
    return '.'.join(parts)


def evgen_display(detail):
    """Human-readable evgen identity segment for presentation."""
    evgen = detail['evgen']
    if evgen is None:
        return 'unresolved'
    generator, version, radiative, preset = evgen
    bits = [generator, version]
    if radiative == 'off':
        bits.append('noRad')
    elif radiative == 'on':
        bits.append('Rad')
    elif radiative:
        bits.append(radiative)
    if preset:
        bits.append(preset)
    return ' '.join(bit for bit in bits if bit)


def ensure_physics_config(dataset):
    """Find-or-create the PhysicsConfig row for an edition's identity —
    the single bind path (Dataset.save and the backfill both land
    here). Composition implies the configuration; nothing else creates
    one."""
    from .models import PhysicsConfig, _allocate_simple_tag

    detail = physics_config_key(dataset)
    key = config_name(detail)
    row = PhysicsConfig.objects.filter(config_key=key).first()
    if row is None:
        row = PhysicsConfig.objects.create(
            label=f"pc{_allocate_simple_tag('pcs_next_physics_config')}",
            config_key=key,
            physics_tag=dataset.physics_tag,
            background_tag=(dataset.background_tag
                            if dataset.background_tag_id else None),
            sample_name=detail['sample'],
            evgen_display=evgen_display(detail),
            created_by=dataset.created_by or '',
        )
    return row


def backfill_physics_configs():
    """Idempotent sweep binding every existing edition to its
    configuration row. Uses queryset update, not save(), so legacy rows
    are bound without re-validation side effects. Returns counts."""
    from .models import Dataset, PhysicsConfig

    before = PhysicsConfig.objects.count()
    bound = 0
    rows = (Dataset.objects
            .select_related('physics_tag', 'evgen_tag', 'background_tag')
            .all())
    for dataset in rows.iterator():
        config = ensure_physics_config(dataset)
        if dataset.physics_config_id != config.pk:
            Dataset.objects.filter(pk=dataset.pk).update(
                physics_config=config)
            bound += 1
    return {'editions_bound': bound,
            'configs_total': PhysicsConfig.objects.count(),
            'configs_created': PhysicsConfig.objects.count() - before}


# The physics parameters that say what a configuration simulates, in the
# order a reader wants them after the process; beams, Q2 and the gun
# energy are rendered by summary() itself.
_SUMMARY_PARAMS = ('particle', 'final_state', 'state', 'channel', 'decay_mode',
                   'mechanism', 'coherence', 'nucleus', 'nucleon', 'beam_species',
                   'mass', 'beam_config', 'polarization', 'beam_polarization')


def summary(pc, requestors=True):
    """One line saying what a physics configuration is, for display beside
    its label: the physics tag's process and defining parameters, beams,
    Q2 range, the generator, sample, background and requesting groups
    (left out with ``requestors=False``, for a surface that shows the
    groups itself). ``pc`` is a PhysicsConfig with physics_tag and
    background_tag loaded."""
    import re
    p = (pc.physics_tag.parameters if pc.physics_tag_id else {}) or {}
    parts = [str(p.get('process') or pc.physics_tag.tag_label)]
    parts += [str(p[k]) for k in _SUMMARY_PARAMS if p.get(k) not in (None, '', 'N/A')]
    e, h = p.get('beam_energy_electron'), p.get('beam_energy_hadron')
    if e and h and 'N/A' not in (e, h):
        parts.append(f'{e}x{h} GeV')
    elif p.get('gun_energy'):
        parts.append(str(p['gun_energy']))
    q2 = str(p.get('q2_range') or '')
    if q2.lower().startswith('minq2='):
        parts.append('Q² > ' + q2.split('=', 1)[1])
    elif q2:
        parts.append('Q² ' + re.sub(r'(?<=\d)(to|_)(?=\d)', '–', q2.removeprefix('q2_')))
    line = ' '.join(parts)
    evgen = '' if set(pc.evgen_display.split()) <= {'unrecorded'} else pc.evgen_display
    extra = [x for x in (evgen, pc.sample_name,
                         pc.background_tag.tag_label if pc.background_tag_id else '') if x]
    if extra:
        line += ' · ' + ', '.join(extra)
    if requestors and pc.requestors:
        line += ' · ' + ', '.join(pc.requestors)
    return line
