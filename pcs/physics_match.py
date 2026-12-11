"""Derive canonical physics-tag parameters from a catalog task's EVGEN path.

The legacy ``csv_import`` catalog encodes a task's real physics in its path
(``EVGEN/<category>/<sub>/.../<beam>/...``), not in a physics tag — the import
pinned every row to one placeholder anchor tag, so the bound physics (beam,
process) is wrong for almost all of them. This module parses the path into the
parameters a physics tag carries, so each task can be matched to the correct
existing tag, or have the right tag created. See EPICPROD_TASK_CATALOG.md.

The single source of truth is the path. ``derive_physics(path)`` returns the
canonical params; the caller matches/creates the PhysicsTag and rebinds.
"""
import re


#: EXCLUSIVE / SIDIS sub-process folders carry this afterburner-conversion suffix.
_ABCONV = '_ABCONV'


def _strip_abconv(s):
    return s[:-len(_ABCONV)] if s.endswith(_ABCONV) else s


def _beam_pair(beam):
    """'18x275' -> ('18', '275'); '' -> ('N/A', 'N/A')."""
    if beam and 'x' in beam:
        e, h = beam.split('x', 1)
        return (e or 'N/A', h or 'N/A')
    return ('N/A', 'N/A')


#: Standalone background processes the record carries as the signal-free
#: ``p6001`` physics tag plus a ``k`` background tag. None is: a beam-gas or
#: synchrotron-radiation sample is a signal sample of the Background category,
#: with a physics tag of its own. Records made before keep the tags they have.
K_TAG_PROCESSES = ()

#: A SYNRAD path names the beam-pipe coating as ``<Material>Coating/<N>um``.
#: The path reader takes it in the path's own case only, so one coating has
#: one spelling on a physics tag; the EVGEN sweep, which holds a lower-cased
#: DID tail, reads it in any case (``_coating(segs, any_case=True)``).
_COATING_RE = re.compile(r'^[A-Za-z]+Coating$')
_THICKNESS_RE = re.compile(r'^\d+(\.\d+)?um$')
_COATING_ANY_CASE_RE = re.compile(_COATING_RE.pattern, re.IGNORECASE)
_THICKNESS_ANY_CASE_RE = re.compile(_THICKNESS_RE.pattern, re.IGNORECASE)
#: A beam-gas path names the machine setting as ``<N>Ahr/MachineRuntime<t>``:
#: the integrated beam current the vacuum is conditioned to, and the machine
#: time the sample covers.
_VACUUM_RE = re.compile(r'^\d+Ahr$')
_RUNTIME_RE = re.compile(r'^MachineRuntime\w+$')


#: The physics-tag settings that tell one standalone background sample from
#: another of the same process and beams: the SYNRAD coating, and the
#: beam-gas source, mechanism, vacuum and machine runtime.
BACKGROUND_SETTING_AXES = ('coating', 'bg_source', 'bg_mechanism', 'vacuum',
                           'machine_runtime')


def background_setting_words(params):
    """'GoldCoating/10um' or 'electron brems 10000Ahr MachineRuntime50s':
    the values a physics tag gives for the standalone-background settings,
    in axis order, '' when it gives none. For a line a person reads; the
    settings are part of the tag's identity, so two tags of one process and
    beams read apart by them."""
    params = params or {}
    return ' '.join(str(params[axis]) for axis in BACKGROUND_SETTING_AXES
                    if params.get(axis) and str(params[axis]).upper() != 'N/A')


def _coating(segs, any_case=False):
    """'GoldCoating/10um' from the segments of a SYNRAD path, '' when the
    path names no coating. ``any_case`` reads a path whose case was not
    kept; the result is then for comparison, not for a tag."""
    coating_re, thickness_re = ((_COATING_ANY_CASE_RE, _THICKNESS_ANY_CASE_RE)
                                if any_case else (_COATING_RE, _THICKNESS_RE))
    for i, s in enumerate(segs):
        if coating_re.match(s):
            if i + 1 < len(segs) and thickness_re.match(segs[i + 1]):
                return f'{s}/{segs[i + 1]}'
            return s
    return ''


# ── physics-tag token vocabulary (scanned at ANY path position) ───────────────
# The catalog paths are not positional: a physics token (q2, species, decay,
# beam-config, ...) can sit at any depth, be compounded (coherent_ep), or live
# in a filename (UPSILON). Derivation recognises tokens by pattern, not slot.
_KNOWN_AREAS = {'SINGLE', 'DIS', 'DDIS', 'SIDIS', 'EXCLUSIVE', 'EW_BSM', 'BACKGROUNDS'}
_BEAM_RE    = re.compile(r'^\d+x\d+$')
#: minQ2 appears as ``minQ2=N`` in EVGEN paths and ``minQ2-N`` in PanDA
#: tasknames (the submission pipeline replaces '='); both normalize to the
#: '=' form so either source matches the same tag.
_Q2_RE      = re.compile(r'^(minQ2[=-]\d+|q2_\S+)$')
#: A range bound as the paths write it: decimal or exponent (0.001, 1e-4, 1E+0).
NUM = r'(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?'
#: Bjorken-x window, ``x_<lo>to<hi>`` (x_0.001to1, x_1e-4to1e-3). Without it
#: the x bins of one species and beam derived as one sample and the first
#: approved bin stood for the rest (pythia6-lhapdf 1.1.0, 2026-10-27).
_X_RE       = re.compile(rf'^x_({NUM})to({NUM})$')


def _x_range(tok):
    """``tok`` when it is an x window with ordered bounds in [0, 1], else None."""
    m = _X_RE.match(tok)
    if not m:
        return None
    lo, hi = float(m.group(1)), float(m.group(2))
    return tok if 0 <= lo < hi <= 1 else None


def invalid_x_window(path):
    """The first ``x_`` path segment that is not a valid x window, or ''.
    A path naming its x bin badly has no identity: read without the bin it
    would derive as the binless sample."""
    for seg in (path or '').split('/'):
        if seg.startswith('x_') and not _x_range(seg):
            return seg
    return ''
#: an ion beam: 'e' and an element symbol, with or without its mass number
#: (eAu, eHe3, eAg). A list of species dropped an unlisted one silently and
#: the path derived as an ep sample (eAg, 2026-10-18). The symbol must be an
#: element: 'eA' is the electron-ion directory of the definition paths.
_ION_RE     = re.compile(r'^e([A-Z][a-z]?)[0-9]*$')
_ELEMENTS   = frozenset((
    'H He Li Be B C N O F Ne Na Mg Al Si P S Cl Ar K Ca Sc Ti V Cr Mn Fe Co '
    'Ni Cu Zn Ga Ge As Se Br Kr Rb Sr Y Zr Nb Mo Tc Ru Rh Pd Ag Cd In Sn Sb '
    'Te I Xe Cs Ba La Ce Pr Nd Pm Sm Eu Gd Tb Dy Ho Er Tm Yb Lu Hf Ta W Re '
    'Os Ir Pt Au Hg Tl Pb Bi Po At Rn Fr Ra Ac Th Pa U Np Pu Am Cm Bk Cf Es '
    'Fm Md No Lr').split())


def _is_ion(tok):
    m = _ION_RE.match(tok)
    return bool(m) and m.group(1) in _ELEMENTS
_NUCLEON    = {'ep', 'en'}
_MASS_RE    = re.compile(r'^ma_[0-9]')
_CHANNEL_RE = re.compile(r'^aem')
#: lepton-flavour-violating channels of an electron beam, read under
#: EW_BSM/LFV only: e to tau, e to mu
_LFV_CHANNELS = {'etau', 'emu'}
_UPSILON_RE = re.compile(r'^upsilon(1s|2s|3s)(photo|_threshold)_ab_(hiAcc|hiDiv)_(\d+x\d+)')
_BEAMCONFIG = {'hiAcc', 'hiDiv'}
#: proton energies at which the afterburner has one configuration (ip6_ep_)
_AB_SINGLE_CONFIG_HADRON = {'130', '250'}
_DECAY      = {'edecay', 'mudecay'}
_CHARGE     = {'hplus', 'hminus'}
_HELICITY   = {'hel_plus', 'hel_minus'}
#: two-beam polarization state as the DJANGOH CC paths spell it
_BEAM_POL_RE = re.compile(r'^e(Plus|Minus)-p(Plus|Minus)$')
#: excited state as a directory segment (Upsilon1S, Upsilon2S, Upsilon3S)
_UPSILON_STATE_RE = re.compile(r'^Upsilon([123])S$')
_COHERENCE  = {'coherent', 'Coherent'}
_MODEL      = {'bsat'}
_POLAR      = {'unpolarised', 'polarised'}
_FINAL_STATE = {'pi+', 'pi-', 'pi0', 'K+', 'K-', 'K0', 'K+Lambda'}
#: radiation (Rad/noRad) and generator tokens are EVGEN-tag axes — not physics.


def taskname_remainder_path(remainder):
    """PanDA-taskname remainder -> derivation path. Dots separate tokens,
    except inside decimal numbers, which stay intact so decimal-valued
    physics tokens (``ma_0.1``) survive as single tokens instead of
    fragmenting before derivation sees them. A dot before a beam token
    (``eHe3.9x166``, ``Pb208.5x110``) separates: the digit ending an ion
    species and the digit starting the beam pair are not a decimal, and
    gluing them lost the species (the 26.07 BeAGLE eHe3 tags). The digits
    beside a dot are looked at, not consumed, so every dot of a version
    run stays (``pythia6-eic.1.0.0`` -> ``pythia6-eic/1.0.0``; consuming
    them read ``1.0/0``)."""
    protected = re.sub(r'(?<=\d)\.(?!\d+x\d+(?:\.|$))(?=\d)', '\x00', remainder or '')
    return protected.replace('.', '/').replace('\x00', '.')


def _split_compounds(tok):
    """Yield a segment and its '_'-split parts so embedded physics tokens are
    seen: 'coherent_ep' -> coherent, ep; 'ep_noradcor' -> ep (noradcor ignored)."""
    yield tok
    if '_' in tok:
        yield from tok.split('_')


def _physics_area_segments(path):
    """Return path segments from the first recognised physics area onward,
    dropping any leading prefix — the ``EVGEN`` root, or a past Rucio-DID
    background-overlay chain (``Bkg_*/Synrad_*/GoldC*/<um>/…``). ``[]`` if no
    physics area is present."""
    segs = [s for s in (path or '').split('/') if s]
    for i, s in enumerate(segs):
        if s in _KNOWN_AREAS:
            return segs[i:]
    return []


def _beam_split(tok):
    e, h = tok.split('x', 1)
    return (e or 'N/A', h or 'N/A')


def derive_physics(path, beam=''):
    """Full physics-tag parameter set from an EVGEN path or a past Rucio-DID
    path remainder. Token-scanning, not positional. Returns the schema-named
    param dict, or ``None`` when no physics area is present. Excludes the angle
    range (a sample variant), radiation, and generator (EVGEN-tag axes).

    BACKGROUNDS resolve to process BEAMGAS or SYNRAD, tagged like any signal:
    SYNRAD by its beam energies and the beam-pipe coating its path names,
    BEAMGAS by its beam, the beam that scatters (``bg_source``), the mechanism
    where the path names one, and the machine setting (``vacuum``,
    ``machine_runtime``). The generator and its release are the evgen tag's.
    """
    segs = _physics_area_segments(path)
    if not segs or invalid_x_window(path):
        return None
    area, rest = segs[0], segs[1:]

    if area == 'SINGLE':
        return {'process': 'SINGLE',
                'beam_energy_electron': 'N/A', 'beam_energy_hadron': 'N/A',
                'particle': rest[0] if rest else '',
                'gun_energy': rest[1] if len(rest) > 1 else ''}

    if area == 'BACKGROUNDS':
        e, h = _beam_pair(beam)
        sub = rest[0] if rest else ''
        if sub == 'SYNRAD':
            if (e, h) == ('N/A', 'N/A'):
                e, h = _bg_beam(rest, '')
            out = {'process': 'SYNRAD', 'beam_energy_electron': e, 'beam_energy_hadron': h}
            coating = _coating(rest)
            if coating:
                out['coating'] = coating
            return out
        source = rest[1] if len(rest) > 1 else ''
        if (e, h) == ('N/A', 'N/A'):
            e, h = _bg_beam(rest, source)
        out = {'process': 'BEAMGAS', 'beam_energy_electron': e, 'beam_energy_hadron': h,
               'bg_source': source,
               'bg_mechanism': rest[2] if len(rest) > 2 and rest[2] in _BG_MECHANISMS else ''}
        vacuum = next((t for t in rest if _VACUUM_RE.match(t)), '')
        runtime = next((t for t in rest if _RUNTIME_RE.match(t)), '')
        if vacuum:
            out['vacuum'] = vacuum
        if runtime:
            out['machine_runtime'] = runtime
        return out

    sig = {}
    if area in ('DIS', 'DDIS'):
        proc = 'DDIS' if area == 'DDIS' else 'DIS'
        if 'NC' in rest:
            proc = 'DIS_NC'
        elif 'CC' in rest:
            proc = 'DIS_CC'
        sig['process'] = proc
    elif area == 'SIDIS':
        sub = _strip_abconv(rest[0]) if rest else ''
        sig['process'] = 'SIDIS_' + sub if sub in ('D0', 'DIJET', 'Lc') else 'SIDIS'
    elif area == 'EXCLUSIVE':
        sig['process'] = _strip_abconv(rest[0]) if rest else 'EXCLUSIVE'
    elif area == 'EW_BSM':
        sig['process'] = rest[0] if rest else 'EW_BSM'       # ALP, LFV
    else:
        sig['process'] = area

    ions, nucleons = [], []
    for raw in rest:
        m = _UPSILON_RE.match(raw)
        if m:
            sig['state'] = m.group(1)
            sig['mechanism'] = m.group(2).lstrip('_')
            sig['beam_config'] = m.group(3)
            sig['beam_energy_electron'], sig['beam_energy_hadron'] = _beam_split(m.group(4))
            continue
        for tok in _split_compounds(raw):
            if _BEAM_RE.match(tok):
                sig['beam_energy_electron'], sig['beam_energy_hadron'] = _beam_split(tok)
            elif _Q2_RE.match(tok):       sig['q2_range'] = tok.replace('minQ2-', 'minQ2=')
            elif _x_range(tok):           sig['x_range'] = tok
            elif _is_ion(tok):            ions.append(tok)
            elif tok in _NUCLEON:         nucleons.append(tok)
            elif tok in _BEAMCONFIG:      sig['beam_config'] = tok
            elif tok in _DECAY:           sig['decay_mode'] = tok
            elif tok in _CHARGE:          sig['hadron_charge'] = tok
            elif tok in _HELICITY:        sig['helicity'] = tok
            elif _BEAM_POL_RE.match(tok):
                sig['beam_polarization'] = tok
                nucleons.append('ep')
            elif _UPSILON_STATE_RE.match(tok):
                sig['state'] = _UPSILON_STATE_RE.match(tok).group(1) + 's'
            elif tok in _COHERENCE:       sig['coherence'] = 'coherent'
            elif tok in _MODEL:           sig['model'] = tok
            elif tok in _POLAR:           sig['polarization'] = tok
            elif tok in _FINAL_STATE:     sig['final_state'] = tok
            elif _MASS_RE.match(tok):     sig['mass'] = tok
            elif _CHANNEL_RE.match(tok):  sig['channel'] = tok
            elif sig['process'] == 'LFV' and tok in _LFV_CHANNELS:
                sig['channel'] = tok

    if ions:
        sig['beam_species'] = ions[0]
        if nucleons:
            sig['nucleon'] = nucleons[0]
    elif nucleons:
        sig['beam_species'] = nucleons[0]        # bare 'ep' = electron-proton beam
    if 'beam_energy_electron' not in sig:
        if beam and 'x' in beam:
            sig['beam_energy_electron'], sig['beam_energy_hadron'] = _beam_split(beam)
        else:
            sig['beam_energy_electron'] = sig['beam_energy_hadron'] = 'N/A'
    return sig


#: BEAMGAS 4th path segment is a physical mechanism when it is one of these;
#: otherwise it names the generator.
_BG_MECHANISMS = ('brems', 'coulomb', 'touschek')
_BG_BEAM_NXM = re.compile(r'^(\d+)x(\d+)$')
_BG_BEAM_SINGLE = re.compile(r'^(\d+)GeV$')


def _bg_beam(segs, source):
    """Beam energies from a backgrounds path. 'NxM' -> (N, M). A bare 'NGeV' is
    assigned by source: a proton source to the hadron beam, otherwise electron."""
    for s in segs:
        m = _BG_BEAM_NXM.match(s)
        if m:
            return m.group(1), m.group(2)
        m = _BG_BEAM_SINGLE.match(s)
        if m:
            return ('N/A', m.group(1)) if source == 'proton' else (m.group(1), 'N/A')
    return 'N/A', 'N/A'


def derive_background(path):
    """Canonical background (k) tag params from a stripped EVGEN/BACKGROUNDS path,
    or None if the path is not a backgrounds entry.

    BEAMGAS: ``EVGEN/BACKGROUNDS/BEAMGAS/<source>/<mechanism-or-generator>/…/<beam>/…``.
    The 4th segment is a physical mechanism (brems/coulomb/touschek) when it is
    one, otherwise it is the generator. SYNRAD has no source or mechanism. All
    values are open strings — the parser passes through whatever the path names.
    Always returns the full set of match fields (blank where not present) so the
    tag-dedup lookup is consistent.
    """
    segs = (path or '').split('/')
    if len(segs) < 3 or segs[0] != 'EVGEN' or segs[1] != 'BACKGROUNDS':
        return None
    sub = segs[2]
    params = {
        'background_type': sub,
        'bg_source': '', 'bg_mechanism': '', 'bg_generator': '',
        'beam_energy_electron': 'N/A', 'beam_energy_hadron': 'N/A',
    }
    if sub == 'SYNRAD':
        if len(segs) > 3:
            params['bg_generator'] = segs[3]
    else:
        source = segs[3] if len(segs) > 3 else ''
        params['bg_source'] = source
        seg4 = segs[4] if len(segs) > 4 else ''
        if seg4 in _BG_MECHANISMS:
            params['bg_mechanism'] = seg4
            gen_parts = [s for s in segs[5:7]
                         if s and not _BG_BEAM_NXM.match(s) and not _BG_BEAM_SINGLE.match(s)]
            params['bg_generator'] = '/'.join(gen_parts)
        else:
            params['bg_generator'] = seg4
    e, h = _bg_beam(segs, params['bg_source'])
    params['beam_energy_electron'] = e
    params['beam_energy_hadron'] = h
    return params


#: Generator family names whose version follows the name in a token. pythia is
#: handled separately because its family carries the major-version digit
#: (pythia8 / pythia6).
_EVGEN_NAMES = ('EpIC', 'BeAGLE', 'sartre', 'eSTARlight', 'eicMesonSFGen',
                'lAger', 'rapgap', 'DEMPgen', 'DJANGOH', 'GETaLM')
_PYTHIA_RE = re.compile(r'^[Pp]ythia[ _]?(\d)(.*)$')
#: Named pythia builds whose version is the next path segment
#: (``pythia6-lhapdf/1.1.0``, ``pythia6-eic/1.0.0``). Split as one token
#: such a build reads as pythia6 at version '6-lhapdf' / '6-eic', which
#: merges every release of the build into one generator identity.
_NAMED_BUILDS = {'pythia6-lhapdf', 'pythia6-eic'}
#: Background processes whose path names a ``dataprod_rel`` release but
#: not the repository it is a release of: the generator is the repository
#: (``EVGEN/BACKGROUNDS/SYNRAD/dataprod_rel_1.0.0/...``). Their standalone
#: records carry no sample: the physics tag and this generator identify them.
_RELEASE_REPOSITORY = {'SYNRAD': 'EIC_SR_Geant4'}
#: Repositories a background path names itself, in the segment above the
#: ``dataprod_rel`` release (``BACKGROUNDS/BEAMGAS/electron/brems/
#: EIC_ESR_Xsuite/dataprod_rel_1.0.1/...``): the generator is the
#: repository, under this spelling for any case of the path segment (the
#: EVGEN sweep holds a lower-cased DID tail).
_PATH_REPOSITORIES = {'eic_esr_xsuite': 'EIC_ESR_Xsuite'}
_RELEASE_SEGMENT_RE = re.compile(r'^dataprod_rel_\d+(\.\d+)*$')
_SEG_VERSION_RE = re.compile(r'^v?\d+(\.\d+)+$')


def _named_build(segs):
    """(generator, version) from a named build followed by its version
    segment, or None."""
    for name, ver in zip(segs, segs[1:]):
        if name.lower() in _NAMED_BUILDS and _SEG_VERSION_RE.match(ver):
            return name.lower(), ver
    return None


def _split_gen_token(tok):
    """Split a '<Generator><Version>' token into (generator, generator_version),
    or (None, None) when there is no known generator *with a non-empty version*.

    A bare generator name (e.g. 'pythia8', 'eSTARlight') has no version in the
    source and resolves to (None, None) — left for manual association, not
    guessed. The leading 'v' of a version is preserved (EpIC 'v1.1.6-1.2');
    pythiaN keeps its major-version digit in both the family and the version.
    """
    t = (tok or '').strip()
    if not t:
        return None, None
    m = _PYTHIA_RE.match(t)
    if m:
        if not m.group(2).strip(' ._-'):     # bare 'pythia8' / 'Pythia 8'
            return None, None
        return f'pythia{m.group(1)}', f'{m.group(1)}{m.group(2)}'.lstrip('._- ')
    for g in _EVGEN_NAMES:
        if t.lower().startswith(g.lower()):
            ver = t[len(g):].lstrip('._- ')   # keep a leading 'v'
            return (g, ver) if ver else (None, None)
    return None, None


def derive_evgen(path, gen_version=''):
    """Curated (generator, generator_version) for a catalog row, or None when no
    confident resolution exists — left for manual association, never guessed.

    - ``EVGEN/SINGLE/...`` samples are the particle gun.
    - A background ``dataprod_rel`` release names no generator; the generator is
      the repository (e.g. EIC_ESR_Xsuite, EIC_SR_Geant4), from the release
      tag where it gives one, else the repository of the path's process
      (``BACKGROUNDS/SYNRAD/dataprod_rel_1.0.0`` is a release of
      EIC_SR_Geant4) or the repository the path names above the release
      (``BACKGROUNDS/BEAMGAS/.../EIC_ESR_Xsuite/dataprod_rel_1.0.1``),
      with or without the ``EVGEN`` root: a produced dataset's path below
      its detector configuration has none.
    - Otherwise a '<Generator><Version>' token from the gen_version release tag
      or the path is split; a bare generator with no version resolves to None.
    """
    segs = (path or '').split('/')
    if len(segs) > 1 and segs[0] == 'EVGEN' and segs[1] == 'SINGLE':
        return {'generator': 'particle_gun', 'generator_version': ''}
    # Radiative corrections are a generator run-mode that genuinely changes the
    # physics, so they belong in the evgen tag (not a sample discriminator): a
    # 'Rad' / 'noRad' path segment splits an otherwise-identical generator into
    # distinct tags. Only set when the path names it; absent elsewhere.
    radiative = ''
    if 'noRad' in segs:
        radiative = 'off'
    elif 'Rad' in segs:
        radiative = 'on'

    # The afterburner preset is a generation-step setting (the beam
    # crossing and optics the generated events were converted with), so
    # it is part of the evgen tag. It is stated only for samples whose
    # path records the conversion (an _ABCONV class): the preset is the
    # IP6 configuration named by the beam-configuration segment, or the
    # plain electron-proton one where the path names none.
    preset = ''
    if any(seg.endswith(_ABCONV) for seg in segs):
        beam = next((seg for seg in segs if _BEAM_RE.match(seg)), '')
        if beam:
            e, h = beam.split('x', 1)
            cfg = next((seg for seg in segs if seg in _BEAMCONFIG), '')
            # The afterburner names its proton configurations
            # ip6_hiacc_/ip6_hidiv_ at 41, 100 and 275 GeV and ip6_ep_ at
            # 130 and 250 GeV, where it has one configuration; the path's
            # beam-configuration segment selects among the former only.
            if h in _AB_SINGLE_CONFIG_HADRON or not cfg:
                preset = f'ip6_ep_{h}x{e}'
            else:
                preset = f'ip6_{cfg}_{h}x{e}'

    def _with_rad(params):
        if radiative:
            params['radiative'] = radiative
        if preset:
            params['afterburner_preset'] = preset
        return params

    gv = (gen_version or '').strip()
    # PYTHIA-RAD-CORR releases are bare versions and the path's pythia6 segment
    # is not a clean generator+version — ambiguous, left for manual association.
    if 'pythia-rad-corr' in gv.lower():
        return None
    release = gv.rstrip('/').split('/')[-1] if gv else ''
    if release.startswith('dataprod_rel') and 'github.com/' in gv:
        repo = gv.split('github.com/', 1)[1].split('/releases', 1)[0].split('/')[-1]
        if repo:
            return _with_rad({'generator': repo, 'generator_version': release})
    body = segs[1:] if segs[0] == 'EVGEN' else segs
    if (len(body) > 2 and body[0] == 'BACKGROUNDS'
            and body[1] in _RELEASE_REPOSITORY
            and _RELEASE_SEGMENT_RE.match(body[2])):
        return {'generator': _RELEASE_REPOSITORY[body[1]],
                'generator_version': body[2]}
    if body and body[0].upper() == 'BACKGROUNDS':
        for name, rel in zip(body[1:], body[2:]):
            if (name.lower() in _PATH_REPOSITORIES
                    and _RELEASE_SEGMENT_RE.match(rel)):
                return {'generator': _PATH_REPOSITORIES[name.lower()],
                        'generator_version': rel}
    # A named build is read before the token split, which would take its
    # name for '<family><version>' — from the release tag first, then the path.
    build = _named_build([s for s in gv.split('/') if s])
    if build:
        return _with_rad({'generator': build[0], 'generator_version': build[1]})
    for tok in (release, gv):
        g, v = _split_gen_token(tok)
        if g:
            return _with_rad({'generator': g, 'generator_version': v})
    build = _named_build(segs)
    if build:
        return _with_rad({'generator': build[0], 'generator_version': build[1]})
    for tok in segs:
        g, v = _split_gen_token(tok)
        if g:
            return _with_rad({'generator': g, 'generator_version': v})
    return None


def single_particle_angle(path):
    """Angular-range tail of a single-particle path, or '' if none.

    Single-particle samples share a ``(particle, gun_energy)`` physics tag but
    differ by polar-angle range; the angle is a per-task detail, not part of the
    reusable tag (``derive_physics`` deliberately omits it). This returns the
    path tail after ``EVGEN/SINGLE/<particle>/<energy>/`` so the importer can
    store it as a per-task override. Returns '' for a non-single-particle path.
    """
    segs = (path or '').split('/')
    if len(segs) < 2 or segs[0] != 'EVGEN' or segs[1] != 'SINGLE':
        return ''
    return '/'.join(segs[4:])
