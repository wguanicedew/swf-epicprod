"""Production status grids: per generator family, beam energy against Q²
range (an x-binned family: species and beam against x; a single particle:
energy against angle), each cell a sample's state in one campaign
(docs/CAMPAIGN_DELIVERY.md, Surfaces, the status grids).

A cell is an EVGEN sample. Its state joins three records the system already
keeps, so the build makes no Rucio or PanDA call:

- registration: the recorded JLab Rucio EVGEN inventory (the evgen-rucio
  snapshot the EVGEN update writes);
- what the campaign asks for and made: the campaign's physics
  configurations, reached from an EVGEN path through the EVGEN-stage records
  bound to them and through the produced outputs (the EVGEN convention map);
- delivery: the campaign-completion cached product, the campaign plan's own
  delivered events and targets per configuration, read from the configuration's
  latest edition with events delivered (``latest_delivery``).

States: ``complete`` (the plan's complete fraction of the target, on the
latest edition), ``partial`` (events
delivered, below target or without one), ``registered`` (registered, nothing
delivered in the campaign), ``missing`` (a configuration in the campaign with
nothing delivered and its EVGEN sample not registered). Registration is a
second fact on every cell: a sample delivered from an input never registered
is complete or partial and says so. A combination of a family's beams and Q²
ranges that no sample or configuration names is left empty.
"""
import logging
import re

from swf_epicprod.door_paths import split_door_prefix

logger = logging.getLogger(__name__)

PRODUCT_KEY = 'status_grids:v4:{campaign}'
PRODUCT_TTL_SECONDS = 3600

# A beam token: electron x hadron energy, e.g. 10x100, 18x137.5.
BEAM_RE = re.compile(r'^(\d+(?:\.\d+)?)x(\d+(?:\.\d+)?)$')
# A Q² token: q2_1to10, q2_1000toINF, q2_10_20, q2_0to0.01, q2_5to1e8, minQ2=10.
Q2_RANGE_RE = re.compile(r'^q2_([\d.]+(?:e\d+)?)(?:to|_)([\d.]+(?:e\d+)?|INF)$', re.IGNORECASE)
Q2_FLOOR_RE = re.compile(r'^(?:minQ2=|q2_)([\d.]+)$', re.IGNORECASE)
# A Bjorken-x window: x_1e-4to1e-3, x_0.001to1.
X_NUM = r'(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?'
X_RANGE_RE = re.compile(rf'^x_({X_NUM})to({X_NUM})$')
# The beam species segment ahead of the beam (ep_noradcor/9x130,
# eAu_EPPS16_noradcor/9x100). An x-binned family runs one beam per species,
# so the species and the beam together are its row: one grid of beam
# against x, not a one-row grid per species.
SPECIES_RE = re.compile(r'^e(?:p|n|[A-Z][a-z]?)(?:_.+)?$')
# A single particle's energy and angular range: 100MeV, 10GeV; 3to50deg.
SINGLE_AREA = 'SINGLE'
ENERGY_RE = re.compile(r'^([\d.]+)(keV|MeV|GeV|TeV)$')
ANGLE_RE = re.compile(r'^([\d.]+)to([\d.]+)deg$')
ENERGY_MEV = {'keV': 1e-3, 'MeV': 1.0, 'GeV': 1e3, 'TeV': 1e6}
# The axes of a grid: rows, then columns.
AXES = {'beam': ('Beam (GeV)', 'Q² (GeV²)'), 'x': ('Species, beam (GeV)', 'Bjorken x'),
        'single': ('Energy', 'Angle'), 'variant': ('Variant, beam (GeV)', 'Q² (GeV²)')}
# A generator-version segment (EpIC1.1.6-1.0, lAger3.7.0-1.1, 1.0.0): the
# end of a family's stem. Sibling families under one stem
# (DDVCS_ABCONV/EpIC1.1.6-1.0/edecay/hminus, .../mudecay/hplus) are one grid.
VERSION_RE = re.compile(r'\d+\.\d+')
# A retry segment of a produced output's path (/RECO/<v>/<config>/try2/...),
# which names the same sample as the base path.
TRY_RE = re.compile(r'^try\d+$')
# Areas left out: background samples are mixing inputs, not production signal.
SKIPPED_AREAS = ('BACKGROUNDS',)


def is_production_sample(metadata):
    """Whether an edition is a small whole production sample
    (``pcs.production_samples.compose``): the event-service validation runs
    and the site feeders' samples, named by a discriminator after the gun
    sample (``3to50deg.gES1``, ``gOP000001``, ``cES000001``). No production
    request asks for them, so they are in no grid; their output path carries
    the discriminator ahead of the physics area
    (``/RECO/<v>/<config>/cES000001/SINGLE/...``), which would otherwise
    place a cell of its own. The discriminator is any short identifier, so
    the sample is known by the record ``compose`` writes, not by its name."""
    return bool((metadata or {}).get('production_sample'))


def sample_name(metadata):
    """The discriminator a production sample writes its outputs under
    (``production_sample.sample``, ``cES000002``), or ''."""
    return str(((metadata or {}).get('production_sample') or {}).get('sample') or '')


def under_sample_prefix(path, samples):
    """Whether an EVGEN path made from a produced output
    (``/EVGEN/cES000002/try8/SINGLE/...``) leads with a production
    sample's discriminator. Such a path is the sample's output whichever
    task's record holds it: the Rucio match has attributed a sample's
    unrecorded tries to tasks of the same species and energy, and through
    them the path would place a grid of its own."""
    tokens = [t for t in str(path or '').split('/') if t]
    return len(tokens) > 1 and tokens[0] == 'EVGEN' and tokens[1] in samples


def evgen_path(location):
    """``/EVGEN/<tail>`` from a DID (``epic:/EVGEN/...``), a door path
    (``/cache/eic/EPIC/EVGEN/...`` or ``/volatile/eic/EPIC/EVGEN/...``)
    or a tail; '' when none."""
    text = str(location or '').strip()
    if ':' in text and not text.startswith('/'):
        text = text.partition(':')[2]
    text = split_door_prefix(text)[1]
    text = '/' + text.lstrip('/')
    if not text.startswith('/EVGEN/'):
        text = '/EVGEN' + text
    tokens = [t for t in text.split('/') if t][1:]
    while tokens and TRY_RE.match(tokens[0]):
        tokens = tokens[1:]
    return '/EVGEN/' + '/'.join(tokens) if tokens else ''


def q2_label(token):
    """How a Q² token reads in the grid's header, in GeV²."""
    if not token:
        return 'all'
    hit = Q2_RANGE_RE.match(token)
    if hit:
        low, high = hit.groups()
        return f'> {low}' if high.upper() == 'INF' else f'{low} to {high}'
    hit = Q2_FLOOR_RE.match(token)
    return f'≥ {hit.group(1)}' if hit else token


def column_label(token):
    """A column's heading: a Q² range in GeV², a Bjorken-x window, or a
    single particle's angular range in degrees."""
    hit = ANGLE_RE.match(token or '') or X_RANGE_RE.match(token or '')
    if hit:
        low, high = hit.groups()
        return f'x {low} to {high}' if token.startswith('x_') else f'{low} to {high}°'
    if Q2_RANGE_RE.match(token or '') or Q2_FLOOR_RE.match(token or ''):
        return f'Q² {q2_label(token)} GeV²'
    return token or 'all'


def _column_order(token):
    hit = ANGLE_RE.match(token or '') or X_RANGE_RE.match(token or '')
    if hit:
        return (float(hit.group(1)), float(hit.group(2)))
    return _q2_order(token)


def _row_order(token):
    hit = ENERGY_RE.match(token or '')
    if hit:
        return (float(hit.group(1)) * ENERGY_MEV[hit.group(2)], 0.0)
    species, _, beam = (token or '').rpartition(' ')
    return (*_beam_order(beam), species)


def _q2_order(token):
    hit = Q2_RANGE_RE.match(token or '')
    if hit:
        low, high = hit.groups()
        return (float(low), float('inf') if high.upper() == 'INF' else float(high))
    hit = Q2_FLOOR_RE.match(token or '')
    if hit:
        return (float(hit.group(1)), float('inf'))
    return (float('inf'), float('inf'))


def _beam_order(token):
    hit = BEAM_RE.match(token or '')
    return (float(hit.group(1)), float(hit.group(2))) if hit else (float('inf'), 0.0)


def split_path(path):
    """(area, family, row, column, sample) of an EVGEN path, or None for a
    path outside the grids. A produced output mixed with backgrounds carries
    the background chain ahead of the physics area (``Bkg_*/GoldCt/10um/DIS/...``):
    the chain names the family's background and ``sample`` is the EVGEN path
    of the signal, the one registration is read for. The family is the path
    without its beam and Q² segments, the row its beam and the column its Q²
    range; a single particle's (``SINGLE/e+/100MeV/3to50deg``) is the path
    without its energy and angle, the row its energy and the column its
    angular range, or the segment after the energy (``etaScan``). An
    x-binned path (``.../ep_noradcor/9x130/x_1e-4to1e-3``) has its x window
    for the column and the species segment with the beam for the row
    (``ep_noradcor 9x130``)."""
    from pcs.physics_match import _KNOWN_AREAS
    tokens = [t for t in path.split('/') if t][1:]  # drop 'EVGEN'
    start = next((i for i, t in enumerate(tokens) if t in _KNOWN_AREAS), None)
    if start is None or tokens[start] in SKIPPED_AREAS:
        return None
    background, tokens = tokens[:start], tokens[start:]
    species = None  # the index of a species segment folded into the row
    if tokens[0] == SINGLE_AREA:
        beam = next((t for t in tokens if ENERGY_RE.match(t)), '')
        after = tokens[tokens.index(beam) + 1:] if beam else []
        q2 = next((t for t in after if ANGLE_RE.match(t)), after[0] if after else '')
    else:
        beam = next((t for t in tokens if BEAM_RE.match(t)), '')
        x = next((t for t in tokens if X_RANGE_RE.match(t)), '')
        q2 = x or next((t for t in tokens if Q2_RANGE_RE.match(t) or Q2_FLOOR_RE.match(t)), '')
        at = tokens.index(beam) if beam else 0
        if x and at > 0 and SPECIES_RE.match(tokens[at - 1]):
            species = at - 1
    family = '/'.join(t for i, t in enumerate(tokens) if i != species and t not in (beam, q2))
    if species is not None:
        beam = f'{tokens[species]} {beam}'
    if background:
        family += ', with background ' + '/'.join(background)
    return tokens[0], family, beam, q2, '/EVGEN/' + '/'.join(tokens)


def events_label(n, unit=None):
    """Events as a person reads them, 4.95M or 66.3k; ``unit`` ('M' or
    'k') holds a delivered/target pair to one unit."""
    if n is None:
        return ''
    n = float(n)
    unit = unit or ('M' if n >= 1e6 else 'k' if n >= 1e3 else '')
    if unit == 'M':
        return f'{n / 1e6:.2f}M'
    if unit == 'k':
        return f'{n / 1e3:.1f}k'
    return f'{int(n)}'


def pair_label(delivered, target):
    """'4.95M / 5.00M', in the unit of the larger; 'no target' without one."""
    top = max(float(delivered or 0), float(target or 0))
    # 999,999 reads as 1.00M beside its neighbours' 1.00M, not as 1000.0k
    unit = 'M' if top >= 0.9995e6 else 'k' if top >= 1e3 else ''
    shown = events_label(delivered or 0, unit)
    return f'{shown} / {events_label(target, unit)}' if target else f'{shown}, no target'


def _edition_order(edition):
    """An edition's numeric order: 26.07.10 is after 26.07.3."""
    return tuple(int(t) for t in re.findall(r'\d+', edition or ''))


def latest_delivery(row):
    """(edition, events) of a completion row's latest edition with events
    delivered, a withdrawn edition left out. A row from a record without the
    per-edition split reads (None, its total)."""
    editions = row.get('delivered_editions') or []
    delivered = [e for e in editions if e['events'] and not e.get('withdrawn')]
    if not delivered:
        return None, (0 if editions else row.get('delivered_events') or 0)
    latest = max(delivered, key=lambda e: _edition_order(e['edition']))
    return latest['edition'], latest['events']


def build_status_grids(campaign_name):
    """The grids of one campaign. Raises when the EVGEN inventory or the
    completion record cannot be read, so a missing input never stores as
    an empty product."""
    from monitor_app.cached_product import get_product
    from pcs.models import Campaign, Dataset, ProdTask
    from pcs.services import evgen_convention_paths_cached, evgen_registered_paths
    from swf_epicprod.analytics.completion import (COMPLETE_FRACTION,
                                                   completion_product_value)

    campaign = Campaign.objects.filter(name=campaign_name).first()
    if campaign is None:
        raise ValueError(f'no campaign {campaign_name!r}')
    registered = evgen_registered_paths()
    if not registered:
        raise RuntimeError('the EVGEN Rucio inventory is not recorded')
    product = get_product('prod_hub_campaign_completion', completion_product_value,
                          ttl_seconds=600)
    entry = next((e for e in (product['value'] or [])
                  if e.get('campaign') == campaign_name), None)
    completion = {r['pc']: r for r in ((entry or {}).get('pcs') or [])}

    # The campaign's configurations and an edition of each, for the link.
    # A production sample's edition is left out, so its output places no
    # cell and it is not counted as unplaced.
    edition_by_pc = {}
    name_by_version = {}
    samples = set()
    for label, name, metadata, version in (Dataset.objects
                                           .filter(campaign=campaign,
                                                   physics_config__isnull=False)
                                           .order_by('pk')
                                           .values_list('physics_config__label', 'composed_name',
                                                        'metadata', 'detector_version')):
        if is_production_sample(metadata):
            samples.add(sample_name(metadata))
        else:
            edition_by_pc.setdefault(label, name)
            name_by_version.setdefault((label, version), name)
    samples.discard('')

    # The configurations behind each EVGEN path, three ways: an EVGEN-stage
    # record that matched the registered dataset; the produced output (the
    # payload's path law, /RECO/<campaign>/<config>/<tail> is made from
    # /EVGEN/<tail>: the EVGEN convention map), which reaches samples
    # produced from inputs never registered; and an EVGEN-stage record whose
    # request names a path Rucio does not have.
    pcs_by_path = {}
    for record in (Dataset.objects.filter(metadata__stage='evgen',
                                          physics_config__isnull=False)
                   .select_related('physics_config')):
        label = record.physics_config.label
        metadata = record.metadata or {}
        dids = [m.get('did') for m in ((metadata.get('rucio') or {}).get('matched') or [])
                if m.get('did')]
        for did in dids:
            pcs_by_path.setdefault(evgen_path(did), set()).add(label)
        if not dids:
            path = evgen_path((metadata.get('source') or {}).get('location')
                              or getattr(record, 'source_location', ''))
            if path:
                pcs_by_path.setdefault(path, set()).add(label)
    task_pc = {t.composed_name: t.dataset.physics_config.label
               for t in (ProdTask.objects
                         .filter(campaign=campaign, dataset__physics_config__isnull=False)
                         .select_related('dataset__physics_config'))
               if not is_production_sample(t.dataset.metadata)}
    convention = evgen_convention_paths_cached() or {}
    for path, info in convention.items():
        if path.startswith('/EVGEN/') and not under_sample_prefix(path, samples):
            for task in info.get('tasks') or []:
                if task in task_pc:
                    pcs_by_path.setdefault(evgen_path(path), set()).add(task_pc[task])

    cells = {}
    for path in set(registered) | set(pcs_by_path):
        parts = split_path(path)
        if parts is None:
            continue
        # The campaign's configuration for the sample: the one with the
        # most delivered on its latest edition, when several name it.
        in_campaign = [pc for pc in (pcs_by_path.get(path) or ()) if pc in edition_by_pc]
        pc = max(in_campaign, key=lambda p: (latest_delivery(completion.get(p) or {})[1], p),
                 default=None)
        is_registered = parts[4] in registered
        if pc is None and path not in registered:
            continue  # neither registered nor asked for by this campaign
        row = completion.get(pc) or {}
        delivered_edition, delivered = latest_delivery(row)
        target = row.get('target')
        if target and delivered / target >= COMPLETE_FRACTION:
            state = 'complete'
        elif delivered:
            state = 'partial'
        elif is_registered:
            state = 'registered'
        else:
            state = 'missing'
        cells[path] = {
            'path': path, 'area': parts[0], 'family': parts[1],
            'beam': parts[2], 'q2': parts[3], 'state': state, 'pc': pc,
            'registered': is_registered,
            'edition': (name_by_version.get((pc, delivered_edition))
                        or edition_by_pc.get(pc)) if pc else None,
            'delivered_edition': delivered_edition,
            'delivered': delivered,
            'target': target,
            'label': (pair_label(delivered, target)
                      if state in ('complete', 'partial') else
                      'reg.' if state == 'registered' else 'missing'),
            'in_flight': bool(row.get('in_flight')),
        }
    placed = {c['pc'] for c in cells.values() if c['pc']}
    unplaced = [{'pc': pc, 'edition': edition_by_pc[pc]}
                for pc in sorted(set(edition_by_pc) - placed)]

    merge_variants(cells.values())

    # Families, each a grid over the beams and Q² ranges its samples name.
    families = {}
    for cell in cells.values():
        families.setdefault((cell['area'], cell['family']), []).append(cell)
    grids = []
    for (area, family), members in sorted(families.items()):
        beams = sorted({c['beam'] for c in members}, key=_row_order)
        q2s = sorted({c['q2'] for c in members}, key=_column_order)
        by_key = {(c['beam'], c['q2']): c for c in members}
        rows = [{'beam': b or 'all',
                 'cells': [by_key.get((b, q)) for q in q2s]} for b in beams]
        axes = AXES['single' if area == SINGLE_AREA
                    else 'x' if any(X_RANGE_RE.match(q or '') for q in q2s)
                    else 'variant' if any(c.get('variant') for c in members) else 'beam']
        grids.append({'area': area, 'family': family,
                      'row_axis': axes[0], 'column_axis': axes[1],
                      'columns': [{'token': q, 'label': column_label(q)} for q in q2s],
                      'rows': rows,
                      'counts': _counts(members)})
    return {
        'campaign': campaign_name,
        'grids': grids,
        'counts': _counts(list(cells.values())),
        # campaign configurations no EVGEN path reaches, so in no grid
        'configurations': len(edition_by_pc),
        'no_evgen_path': len(unplaced),
        'unplaced': unplaced,
        'completion_built_at': (product['built_at'].isoformat()
                                if product.get('built_at') else None),
    }


def family_stem(family):
    """(stem, variant) of a family: the stem runs through its last
    generator-version segment, the variant is the segments after it as a
    list (``EXCLUSIVE/DDVCS_ABCONV/EpIC1.1.6-1.0``, ``['edecay', 'hminus']``).
    A family with no version segment is its own stem. A background chain
    (``, with background ...``) stays on the stem."""
    name, sep, background = family.partition(', with background ')
    tokens = name.split('/')
    at = max((i for i, t in enumerate(tokens) if VERSION_RE.search(t)), default=None)
    if at is None:
        return family, []
    return '/'.join(tokens[:at + 1]) + sep + background, tokens[at + 1:]


def merge_variants(cells):
    """Sibling families under one stem become one family, in place: the
    family is the stem with the variant segments its members share, and
    each cell's row is the segments that differ ahead of its beam
    (``edecay/hminus 10x100``). The single-particle area keeps its own
    families, an x-binned family is not merged with a Q² one, and a stem
    with one family is left as it is."""
    stems = {}
    for cell in cells:
        if cell['area'] == SINGLE_AREA:
            continue
        stem, variant = family_stem(cell['family'])
        # an x-binned family (its species already in the row) stays apart
        # from a Q² family of the same generator
        binned = bool(X_RANGE_RE.match(cell['q2'] or ''))
        stems.setdefault((cell['area'], stem, binned), []).append((cell, variant))
    for (_, stem, _), members in stems.items():
        if len({c['family'] for c, _ in members}) < 2:
            continue
        shared = []
        for column in zip(*(v for _, v in members)):
            if len(set(column)) > 1:
                break
            shared.append(column[0])
        name, sep, background = stem.partition(', with background ')
        family = '/'.join([name, *shared]) + sep + background
        for cell, variant in members:
            cell['family'] = family
            cell['variant'] = '/'.join(variant[len(shared):])
            cell['beam'] = f"{cell['variant']} {cell['beam']}".strip()


def places(cells):
    """Where cells sit in their family's grid, one line per row:
    '10x100: Q² 1 to 10, 10 to 100 GeV²', '100MeV: 45 to 135°'."""
    by_row = {}
    for c in cells:
        by_row.setdefault(c['beam'], []).append(c['q2'])
    lines = []
    for beam in sorted(by_row, key=_row_order):
        columns = sorted(by_row[beam], key=_column_order)
        if all(Q2_RANGE_RE.match(t or '') or Q2_FLOOR_RE.match(t or '') for t in columns):
            text = 'Q² ' + ', '.join(q2_label(t) for t in columns) + ' GeV²'
        else:
            text = ', '.join(column_label(t) for t in columns)
        lines.append(f"{beam or 'all'}: {text}")
    return lines


def _counts(cells):
    """States counted, with the events delivered and the targets set."""
    out = {'complete': 0, 'partial': 0, 'registered': 0, 'missing': 0}
    for c in cells:
        out[c['state']] += 1
    out['samples'] = len(cells)
    out['delivered'] = sum(c.get('delivered') or 0 for c in cells)
    out['target'] = sum(c.get('target') or 0 for c in cells)
    return out


def cells_by_configuration(value):
    """{configuration: where its cell is} of a campaign's built grids, for
    a page that names a configuration to link its cell: the grid's area
    and family, the cell's state and label, and the edition whose
    delivered events it reads (``delivered_edition``, with ``edition`` the
    name of that edition's record), both empty when nothing is delivered.
    A cell without a configuration (a sample registered and not asked for)
    is in no entry."""
    out = {}
    for grid in (value or {}).get('grids') or []:
        for row in grid.get('rows') or []:
            for cell in row.get('cells') or []:
                if not cell or not cell.get('pc'):
                    continue
                delivered = bool(cell.get('delivered') and cell.get('delivered_edition'))
                out.setdefault(cell['pc'], {
                    'area': grid['area'], 'family': grid['family'],
                    'state': cell.get('state') or '', 'label': cell.get('label') or '',
                    'delivered_edition': cell.get('delivered_edition') if delivered else '',
                    'edition': (cell.get('edition') or '') if delivered else '',
                })
    return out


def status_grids_product(campaign_name, refresh=False):
    """The stored grids of a campaign (CACHED_PRODUCTS.md): served at once,
    rebuilt behind the page when older than the TTL. Their inputs refresh
    nightly (the EVGEN sweep, the delivery rebuild), so an hourly rebuild
    keeps the grids as current as their sources."""
    from monitor_app.cached_product import get_product
    return get_product(PRODUCT_KEY.format(campaign=campaign_name),
                       lambda: build_status_grids(campaign_name),
                       ttl_seconds=PRODUCT_TTL_SECONDS, refresh=refresh)
