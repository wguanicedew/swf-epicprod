"""A standalone background sample (synchrotron radiation, beam gas) is a
signal sample of the Background physics category: the path reader gives
it a physics identity of its own, and no process is carried as the
signal-free p6001 tag plus a k tag."""
from django.test import SimpleTestCase

from pcs import services
from pcs.physics_match import K_TAG_PROCESSES, derive_evgen, derive_physics
from pcs.schemas import TAG_SCHEMAS

ROOT = 'EVGEN/BACKGROUNDS/SYNRAD/dataprod_rel_1.0.0'
BEAMGAS = 'EVGEN/BACKGROUNDS/BEAMGAS'


class StandaloneBackgroundSignalTests(SimpleTestCase):
    def test_synrad_maps_to_the_background_category(self):
        self.assertEqual(services._PROCESS_CATEGORY['SYNRAD'], 6)

    def test_synrad_is_not_a_k_tag_process(self):
        self.assertNotIn('SYNRAD', K_TAG_PROCESSES)

    def test_beam_energies_come_from_the_path(self):
        self.assertEqual(
            derive_physics(f'{ROOT}/18x275', beam=''),
            {'process': 'SYNRAD', 'beam_energy_electron': '18',
             'beam_energy_hadron': '275'})

    def test_given_beam_is_kept(self):
        derived = derive_physics(f'{ROOT}/10x275', beam='10x275')
        self.assertEqual((derived['beam_energy_electron'],
                          derived['beam_energy_hadron']), ('10', '275'))
        self.assertNotIn('coating', derived)

    def test_coating_is_part_of_the_identity(self):
        plain = derive_physics(f'{ROOT}/10x275', beam='10x275')
        coated = derive_physics(f'{ROOT}/10x275/GoldCoating/10um', beam='10x275')
        self.assertEqual(coated['coating'], 'GoldCoating/10um')
        self.assertIn('coating', services._PHYSICS_MATCH_FIELDS)
        self.assertNotEqual(services._physics_key(plain),
                            services._physics_key(coated))

    def test_past_output_path_derives_the_same_identity(self):
        self.assertEqual(
            derive_physics('BACKGROUNDS/SYNRAD/dataprod_rel_1.0.0/18x275', beam='18x275'),
            derive_physics(f'{ROOT}/18x275', beam=''))

    def test_beamgas_maps_to_the_background_category(self):
        self.assertEqual(services._PROCESS_CATEGORY['BEAMGAS'], 6)
        self.assertNotIn('BEAMGAS', K_TAG_PROCESSES)

    def test_beamgas_identity_from_a_mechanism_path(self):
        self.assertEqual(
            derive_physics(f'{BEAMGAS}/electron/brems/EIC_ESR_Xsuite/dataprod_rel_1.0.1/'
                           '10x275/10000Ahr/MachineRuntime50s', beam='10x275'),
            {'process': 'BEAMGAS', 'beam_energy_electron': '10',
             'beam_energy_hadron': '275', 'bg_source': 'electron',
             'bg_mechanism': 'brems', 'vacuum': '10000Ahr',
             'machine_runtime': 'MachineRuntime50s'})

    def test_beamgas_generator_segment_is_not_a_mechanism(self):
        electron = derive_physics(f'{BEAMGAS}/electron/GETaLM1.0.0-1.0/10GeV', beam='')
        self.assertEqual(electron, {
            'process': 'BEAMGAS', 'beam_energy_electron': '10',
            'beam_energy_hadron': 'N/A', 'bg_source': 'electron', 'bg_mechanism': ''})
        proton = derive_physics(f'{BEAMGAS}/proton/pythia8.306-1.0/275GeV', beam='')
        self.assertEqual((proton['beam_energy_electron'], proton['beam_energy_hadron'],
                          proton['bg_source'], proton['bg_mechanism']),
                         ('N/A', '275', 'proton', ''))

    def test_beamgas_samples_are_distinct_tags(self):
        root = f'{BEAMGAS}/electron'
        tail = 'EIC_ESR_Xsuite/dataprod_rel_1.0.1/18x275/10000Ahr/MachineRuntime50s'
        keys = {services._physics_key(derive_physics(p, beam=''))
                for p in (f'{root}/brems/{tail}', f'{root}/coulomb/{tail}',
                          f'{root}/touschek/{tail}',
                          f'{root}/brems/EIC_ESR_Xsuite/dataprod_rel_1.0.0/18x275/'
                          '10000Ahr/MachineRuntime10ms',
                          f'{root}/GETaLM1.0.0-1.1/18GeV',
                          f'{BEAMGAS}/proton/pythia8.306-1.0/275GeV',
                          f'{BEAMGAS}/proton/pythia8.306-1.0/100GeV')}
        self.assertEqual(len(keys), 7)

    def test_a_record_takes_only_the_dataset_of_its_coating(self):
        from types import SimpleNamespace as NS
        plain = NS(physics_tag=NS(parameters={'process': 'SYNRAD'}))
        coated = NS(physics_tag=NS(parameters={
            'process': 'SYNRAD', 'coating': 'GoldCoating/10um'}))
        tail = 'BACKGROUNDS/SYNRAD/dataprod_rel_1.0.0/10x275'
        self.assertTrue(services._coating_admits(plain, tail))
        self.assertFalse(services._coating_admits(plain, f'{tail}/GoldCoating/10um'))
        self.assertTrue(services._coating_admits(coated, f'{tail}/GoldCoating/10um'))
        self.assertFalse(services._coating_admits(coated, tail))
        self.assertTrue(services._coating_admits(
            NS(physics_tag=None), 'DIS/NC/10x275/minQ2=1'))

    def test_coating_is_read_from_the_sweep_lower_cased_tail(self):
        from types import SimpleNamespace as NS
        plain = NS(physics_tag=NS(parameters={'process': 'SYNRAD'}))
        coated = NS(physics_tag=NS(parameters={
            'process': 'SYNRAD', 'coating': 'GoldCoating/10um'}))
        did = 'epic:/EVGEN/BACKGROUNDS/SYNRAD/dataprod_rel_1.0.0/10x275'
        tail = services._evgen_did_tail(did)
        coated_tail = services._evgen_did_tail(f'{did}/GoldCoating/10um')
        self.assertEqual(coated_tail, coated_tail.lower())
        self.assertTrue(services._coating_admits(plain, tail))
        self.assertFalse(services._coating_admits(plain, coated_tail))
        self.assertTrue(services._coating_admits(coated, coated_tail))
        self.assertFalse(services._coating_admits(coated, tail))

    def test_path_reader_takes_the_coating_in_its_own_case_only(self):
        off_case = derive_physics(f'{ROOT}/10x275/goldcoating/10um')
        self.assertNotIn('coating', off_case)
        from pcs.physics_match import _coating
        segs = ['goldcoating', '10um']
        self.assertEqual(_coating(segs), '')
        self.assertEqual(_coating(segs, any_case=True), 'goldcoating/10um')

    def test_thickness_is_read_in_its_own_case_by_the_path_reader(self):
        from pcs.physics_match import _coating
        segs = ['GoldCoating', '10UM']
        self.assertEqual(_coating(segs), 'GoldCoating')
        self.assertEqual(_coating(segs, any_case=True), 'GoldCoating/10UM')
        self.assertEqual(derive_physics(f'{ROOT}/10x275/GoldCoating/10UM')['coating'],
                         'GoldCoating')

    def test_candidates_offer_a_single_beam_task_its_datasets(self):
        """The pre-filter in task_evgen_candidates alone decides here: the
        derivation and the edition comparison accept every dataset."""
        from types import SimpleNamespace as NS
        from unittest import mock
        from pcs import registered_samples as rs
        proton = 'epic:/EVGEN/BACKGROUNDS/BEAMGAS/proton/pythia8.306-1.0'
        inventory = [{'did': d, 'events': 1} for d in (
            f'{proton}/275GeV', f'{proton}/275GeV/combined', f'{proton}/100GeV',
            'epic:/EVGEN/BACKGROUNDS/BEAMGAS/electron/GETaLM1.0.0-1.0/10GeV',
            f'epic:/{ROOT}/10x275')]

        def offered(path):
            task = NS(dataset=NS(physics_tag=NS(parameters=derive_physics(path))))
            with mock.patch.object(rs, '_matched_dids', return_value=set()), \
                    mock.patch.object(rs, '_inventory_records', return_value=inventory), \
                    mock.patch.object(rs, 'derive_registered_sample',
                                      return_value=({}, '')), \
                    mock.patch.object(rs, '_fits_edition', return_value=''), \
                    mock.patch.object(services, '_rucio_evgen_entry', return_value={}):
                return [c['did'] for c in rs.task_evgen_candidates(task)]

        self.assertEqual(offered(f'{BEAMGAS}/proton/pythia8.306-1.0/275GeV'),
                         [f'{proton}/275GeV', f'{proton}/275GeV/combined'])
        self.assertEqual(offered(f'{BEAMGAS}/electron/GETaLM1.0.0-1.0/10GeV'),
                         ['epic:/EVGEN/BACKGROUNDS/BEAMGAS/electron/GETaLM1.0.0-1.0/10GeV'])
        self.assertEqual(offered(f'{ROOT}/10x275'), [f'epic:/{ROOT}/10x275'])
        self.assertEqual(len(offered('EVGEN/SINGLE/e-/10GeV/130to177deg')), 5)

    def test_candidate_pre_filter_names_the_beam_as_the_path_does(self):
        from pcs.registered_samples import _beam_path_token
        for path, token in (
                (f'{BEAMGAS}/proton/pythia8.306-1.0/275GeV', '275GeV'),
                (f'{BEAMGAS}/electron/GETaLM1.0.0-1.0/10GeV', '10GeV'),
                (f'{ROOT}/10x275', '10x275'),
                ('EVGEN/SINGLE/e-/10GeV/130to177deg', '')):
            derived = derive_physics(path)
            self.assertEqual(_beam_path_token(derived), token)
            if token:
                self.assertIn(token, path.split('/'))

    def test_synrad_release_path_names_its_generator(self):
        """With the EVGEN root (a registered dataset, a record's reduced
        source path) and without it (intake and the tag repair pass the
        path below the detector configuration)."""
        want = {'generator': 'EIC_SR_Geant4', 'generator_version': 'dataprod_rel_1.0.0'}
        rootless = ROOT[len('EVGEN/'):]
        for root in (ROOT, rootless):
            for tail in ('10x275', '18x275', '10x275/GoldCoating/10um'):
                self.assertEqual(derive_evgen(f'{root}/{tail}'), want)
        for path in ('EVGEN/BACKGROUNDS/SYNRAD/10x275',
                     'EVGEN/BACKGROUNDS/SYNRAD/dataprod_release_notes/10x275',
                     'EVGEN/BACKGROUNDS/SYNRAD/dataprod_rel_/10x275',
                     'BACKGROUNDS/SYNRAD',
                     f'SIDIS/{rootless}/10x275',
                     'EVGEN/DIS/NC/10x275/minQ2=1', ''):
            self.assertIsNone(derive_evgen(path))

    def test_release_tag_repository_stands_over_the_path(self):
        url = 'https://github.com/eic/Some_Fork/releases/tag/dataprod_rel_1.0.0'
        self.assertEqual(derive_evgen(f'{ROOT}/10x275', url), {
            'generator': 'Some_Fork', 'generator_version': 'dataprod_rel_1.0.0'})

    def test_registered_sample_takes_the_release_generator(self):
        from types import SimpleNamespace as NS
        from unittest import mock
        from pcs import registered_samples as rs
        from pcs.models import PhysicsConfig
        tag = NS(tag_label='p6521')
        no_config = mock.Mock()
        no_config.filter.return_value.first.return_value = None
        with mock.patch.object(services, 'find_or_create_physics_tag',
                               return_value=(tag, False)), \
                mock.patch.object(PhysicsConfig, 'objects', no_config):
            identity, reason = rs.derive_registered_sample(
                f'epic:/{ROOT}/10x275/GoldCoating/10um')
        self.assertEqual(reason, '')
        self.assertEqual(identity['evgen'], {
            'generator': 'EIC_SR_Geant4', 'generator_version': 'dataprod_rel_1.0.0'})
        self.assertEqual(identity['physics']['coating'], 'GoldCoating/10um')
        self.assertEqual(identity['physics_tag'], 'p6521')

    def test_catalogue_records_take_the_generator_of_their_path(self):
        """An output record on a tag that names another generator, or
        none, is identified by the release its path names; one already on
        the release's tag agrees with it."""
        from types import SimpleNamespace as NS
        from pcs.physics_config import evgen_identity
        tail = ROOT[len('EVGEN/'):]
        want = ('eic_sr_geant4', 'dataprod_rel_1.0.0', '', '')

        def record(generator, version, location):
            return NS(evgen_tag=NS(parameters={'generator': generator,
                                               'generator_version': version}),
                      evgen_tag_id=1, metadata={'source': {'location': location}})

        reco = f'epic:/RECO/26.07.1/epic_craterlake/{tail}/10x275'
        full = f'epic:/FULL/25.10.2/epic_craterlake/{tail}/18x275'
        self.assertEqual(evgen_identity(record('unrecorded', 'unrecorded', reco)),
                         (want, 'path-over-tag'))
        self.assertEqual(evgen_identity(record('pythia8', '8.310', full)),
                         (want, 'path-over-tag'))
        self.assertEqual(
            evgen_identity(record('EIC_SR_Geant4', 'dataprod_rel_1.0.0', reco)),
            (want, 'tag+path'))

    def test_tag_repair_reads_the_generator_from_a_record_source(self):
        from types import SimpleNamespace as NS
        tail = ROOT[len('EVGEN/'):]
        record = NS(metadata={'source': {
            'kind': 'rucio_did',
            'location': f'epic:/RECO/26.03.0/epic_craterlake/{tail}/18x275'}})
        path, release = services._source_path_for_evgen(record)
        self.assertEqual(path, f'{tail}/18x275')
        self.assertEqual(derive_evgen(path, release), {
            'generator': 'EIC_SR_Geant4', 'generator_version': 'dataprod_rel_1.0.0'})

    def test_past_synrad_row_takes_its_release_tag_and_no_sample(self):
        tail = ROOT[len('EVGEN/'):]
        want = {'evgen_params': {'generator': 'EIC_SR_Geant4',
                                 'generator_version': 'dataprod_rel_1.0.0'}}
        for remainder in (f'{tail}/18x275', f'{tail}/10x275/GoldCoating/10um'):
            derived = derive_physics(remainder, beam='')
            self.assertEqual(derived['process'], 'SYNRAD')
            self.assertEqual(
                services._past_arrival_discrimination(remainder, derived), want)

    def test_past_synrad_row_keeps_a_token_nothing_else_reads(self):
        """Two listings that differ only in such a token stay two records."""
        tail = ROOT[len('EVGEN/'):]
        for remainder, sample in ((f'{tail}/18x275/shielded', 'shielded'),
                                  (f'{tail}/10x275/goldcoating/10um',
                                   'goldcoating.10um')):
            derived = derive_physics(remainder, beam='')
            plan = services._past_arrival_discrimination(remainder, derived)
            self.assertEqual(plan['sample'], sample)
            self.assertEqual(plan['evgen_params']['generator'], 'EIC_SR_Geant4')
        other = 'BACKGROUNDS/SYNRAD/v2/18x275'
        self.assertEqual(
            services._past_arrival_discrimination(
                other, derive_physics(other, beam='')),
            {'sample': 'v2.18x275'})

    def test_past_beamgas_row_without_a_named_generator_keeps_its_sample(self):
        for remainder, sample in (
                ('BACKGROUNDS/BEAMGAS/proton/100GeV', 'proton.100GeV'),
                # A repository without its release names no generator.
                ('BACKGROUNDS/BEAMGAS/electron/brems/EIC_ESR_Xsuite/18x275',
                 'electron.brems.EIC_ESR_Xsuite.18x275')):
            derived = derive_physics(remainder, beam='')
            self.assertEqual(
                services._past_arrival_discrimination(remainder, derived),
                {'sample': sample})

    def test_xsuite_path_names_its_repository_and_release(self):
        """With and without the EVGEN root, and in the lower case the
        EVGEN sweep holds; one generator name for every case."""
        tail = 'electron/brems/EIC_ESR_Xsuite/dataprod_rel_1.0.1/18x275/10000Ahr/MachineRuntime50s'
        want = {'generator': 'EIC_ESR_Xsuite', 'generator_version': 'dataprod_rel_1.0.1'}
        for path in (f'{BEAMGAS}/{tail}', f'BACKGROUNDS/BEAMGAS/{tail}',
                     f'BACKGROUNDS/BEAMGAS/{tail}'.lower()):
            self.assertEqual(derive_evgen(path), want)
        self.assertEqual(
            derive_evgen(f'{BEAMGAS}/electron/coulomb/EIC_ESR_Xsuite/dataprod_rel_1.0.0/'
                         '18x275/10000Ahr/MachineRuntime10ms'),
            {'generator': 'EIC_ESR_Xsuite', 'generator_version': 'dataprod_rel_1.0.0'})
        for path in (f'{BEAMGAS}/electron/brems/EIC_ESR_Xsuite/18x275',
                     f'{BEAMGAS}/electron/brems/dataprod_rel_1.0.1/18x275',
                     f'{BEAMGAS}/electron/brems/EIC_ESR_Xsuite/notes/dataprod_rel_1.0.1',
                     'DIS/NC/EIC_ESR_Xsuite/dataprod_rel_1.0.1/18x275'):
            self.assertIsNone(derive_evgen(path))

    def test_past_xsuite_row_takes_its_release_tag_and_no_sample(self):
        want = {'evgen_params': {'generator': 'EIC_ESR_Xsuite',
                                 'generator_version': 'dataprod_rel_1.0.1'}}
        for mechanism in ('brems', 'coulomb', 'touschek'):
            for beam in ('5x100', '10x275', '18x275'):
                remainder = (f'BACKGROUNDS/BEAMGAS/electron/{mechanism}/EIC_ESR_Xsuite/'
                             f'dataprod_rel_1.0.1/{beam}/10000Ahr/MachineRuntime50s')
                self.assertEqual(
                    services._past_arrival_discrimination(
                        remainder, derive_physics(remainder, beam='')), want)
        older = ('BACKGROUNDS/BEAMGAS/electron/brems/EIC_ESR_Xsuite/'
                 'dataprod_rel_1.0.0/18x275/10000Ahr/MachineRuntime10ms')
        self.assertEqual(
            services._past_arrival_discrimination(
                older, derive_physics(older, beam='')),
            {'evgen_params': {'generator': 'EIC_ESR_Xsuite',
                              'generator_version': 'dataprod_rel_1.0.0'}})

    def test_past_xsuite_row_keeps_a_token_nothing_else_reads(self):
        remainder = ('BACKGROUNDS/BEAMGAS/electron/brems/EIC_ESR_Xsuite/'
                     'dataprod_rel_1.0.1/18x275/10000Ahr/MachineRuntime50s/rerun')
        plan = services._past_arrival_discrimination(
            remainder, derive_physics(remainder, beam=''))
        self.assertEqual(plan['sample'], 'rerun')
        self.assertEqual(plan['evgen_params']['generator'], 'EIC_ESR_Xsuite')

    def test_xsuite_output_record_takes_the_generator_of_its_path(self):
        """A past output record on the unrecorded tag is identified by the
        release its path names, as its EVGEN record on the release's tag is."""
        from types import SimpleNamespace as NS
        from pcs.physics_config import evgen_identity
        tail = ('BACKGROUNDS/BEAMGAS/electron/touschek/EIC_ESR_Xsuite/'
                'dataprod_rel_1.0.1/5x100/10000Ahr/MachineRuntime50s')
        want = ('eic_esr_xsuite', 'dataprod_rel_1.0.1', '', '')

        def record(generator, version, location):
            return NS(evgen_tag=NS(parameters={'generator': generator,
                                               'generator_version': version}),
                      evgen_tag_id=1, metadata={'source': {
                          'kind': 'rucio_did', 'location': location}})

        reco = f'epic:/RECO/26.07.1/epic_craterlake/{tail}'
        self.assertEqual(evgen_identity(record('unrecorded', 'unrecorded', reco)),
                         (want, 'path-over-tag'))
        self.assertEqual(
            evgen_identity(record('EIC_ESR_Xsuite', 'dataprod_rel_1.0.1', reco)),
            (want, 'tag+path'))
        path, release = services._source_path_for_evgen(record('', '', reco))
        self.assertEqual(derive_evgen(path, release), {
            'generator': 'EIC_ESR_Xsuite', 'generator_version': 'dataprod_rel_1.0.1'})

    def test_evgen_input_of_an_xsuite_record_is_its_own_release(self):
        """The sweep's lower-cased DID tail of the record's release is
        admitted, another release of the repository is not."""
        from types import SimpleNamespace as NS
        record = NS(evgen_tag=NS(parameters={
            'generator': 'EIC_ESR_Xsuite', 'generator_version': 'dataprod_rel_1.0.1'}))
        tail = services._evgen_did_tail(
            'epic:/EVGEN/BACKGROUNDS/BEAMGAS/electron/brems/EIC_ESR_Xsuite/{}/'
            '18x275/10000Ahr/MachineRuntime50s')
        self.assertEqual(tail, tail.lower())
        self.assertTrue(services._evgen_tag_admits(
            record, tail.format('dataprod_rel_1.0.1')))
        self.assertFalse(services._evgen_tag_admits(
            record, tail.format('dataprod_rel_1.0.0')))
        unrecorded = NS(evgen_tag=NS(parameters={
            'generator': 'unrecorded', 'generator_version': 'unrecorded'}))
        self.assertFalse(services._evgen_tag_admits(
            unrecorded, tail.format('dataprod_rel_1.0.1')))

    def test_past_beamgas_row_takes_the_generator_its_path_names(self):
        """The build in the path is the evgen tag; the physics tag carries
        the source and the beam, so nothing is left for a sample."""
        for remainder, generator, version in (
                ('BACKGROUNDS/BEAMGAS/electron/GETaLM1.0.0-1.0/10GeV',
                 'GETaLM', '1.0.0-1.0'),
                ('BACKGROUNDS/BEAMGAS/electron/GETaLM1.0.0-1.1/18GeV',
                 'GETaLM', '1.0.0-1.1'),
                ('BACKGROUNDS/BEAMGAS/proton/pythia8.306-1.0/275GeV',
                 'pythia8', '8.306-1.0')):
            derived = derive_physics(remainder, beam='')
            self.assertEqual(
                services._past_arrival_discrimination(remainder, derived),
                {'evgen_params': {'generator': generator,
                                  'generator_version': version}})

    def test_past_beamgas_row_keeps_a_token_nothing_else_reads(self):
        """Two listings that differ only in such a token stay two records."""
        remainder = 'BACKGROUNDS/BEAMGAS/proton/pythia8.306-1.0/275GeV/combined'
        plan = services._past_arrival_discrimination(
            remainder, derive_physics(remainder, beam=''))
        self.assertEqual(plan['sample'], 'combined')
        self.assertEqual(plan['evgen_params']['generator'], 'pythia8')

    def test_past_beamgas_row_keeps_a_beam_token_the_reader_does_not_read(self):
        """A decimal beam energy is read by nothing, so it stays in the
        sample and two such listings stay two records."""
        remainder = 'BACKGROUNDS/BEAMGAS/electron/GETaLM1.0.0-1.0/9.5GeV'
        derived = derive_physics(remainder, beam='')
        self.assertEqual(derived['beam_energy_electron'], 'N/A')
        plan = services._past_arrival_discrimination(remainder, derived)
        self.assertEqual(plan['sample'], '9.5GeV')
        self.assertEqual(plan['evgen_params']['generator'], 'GETaLM')

    def test_past_merged_row_does_not_take_a_generator_it_names(self):
        """A MERGED path is read as the beam-gas process; a build among
        its tokens is not its generator, and its sample stays whole."""
        remainder = ('BACKGROUNDS/MERGED/HEPMC_merger-1.0.2/'
                     'GETaLM1.0.0-1.0/10GeV')
        derived = derive_physics(remainder, beam='')
        self.assertEqual(derived['process'], 'BEAMGAS')
        self.assertEqual(
            services._past_arrival_discrimination(remainder, derived),
            {'sample': 'HEPMC_merger-1.0.2.GETaLM1.0.0-1.0.10GeV'})

    def test_input_sweep_gives_a_record_the_copy_that_is_its_sample(self):
        """A proton sample is registered as 100 files and again as one
        combined file of the same events; a record takes one of them."""
        from types import SimpleNamespace as NS
        plain = 'epic:/EVGEN/BACKGROUNDS/BEAMGAS/proton/pythia8.306-1.0/275GeV'
        combined = f'{plain}/combined'
        request = services._evgen_did_tail(plain)
        for did in (plain, combined):
            self.assertTrue(services._evgen_input_match(
                request, services._evgen_did_tail(did)))
        no_sample, of_combined = NS(sample_name=''), NS(sample_name='combined')
        self.assertEqual([services._sample_admits(no_sample, d)
                          for d in (plain, combined)], [True, False])
        self.assertEqual([services._sample_admits(of_combined, d)
                          for d in (plain, combined)], [False, True])

    def test_input_sweep_sample_check_leaves_other_paths_alone(self):
        from types import SimpleNamespace as NS
        record = NS(sample_name='')
        for did in (
                'epic:/EVGEN/BACKGROUNDS/SYNRAD/dataprod_rel_1.0.0/10x275/GoldCoating/10um',
                'epic:/EVGEN/BACKGROUNDS/BEAMGAS/electron/GETaLM1.0.0-1.0/10GeV',
                'epic:/EVGEN/BACKGROUNDS/BEAMGAS/electron/brems/EIC_ESR_Xsuite/'
                'dataprod_rel_1.0.1/18x275/10000Ahr/MachineRuntime50s',
                # not a path the rule identifies: admitted whatever the sample
                'epic:/EVGEN/BACKGROUNDS/MERGED/HEPMC_merger-1.0.2/10x100/1SignalPerFrame',
                'epic:/EVGEN/DIS/NC/pythia8.316-1.0/noRad/ep/10x100/q2_1to10',
                'epic:/EVGEN/SINGLE/e-/10GeV/3to50deg'):
            self.assertTrue(services._sample_admits(record, did), did)
        angled = NS(sample_name='3to50deg')
        self.assertTrue(services._sample_admits(
            angled, 'epic:/EVGEN/SINGLE/e-/10GeV/3to50deg'))

    def test_tag_repair_reads_the_beamgas_generator_from_a_record_source(self):
        """The repair of a past output record names the build as the path
        spells it, not the detector configuration and not a lower-cased
        copy."""
        class Edition:
            metadata = {'source': {
                'kind': 'rucio_did',
                'location': 'epic:/RECO/25.12.0/epic_craterlake/BACKGROUNDS/'
                            'BEAMGAS/electron/GETaLM1.0.0-1.0/10GeV'}}
        path, gen_version = services._source_path_for_evgen(Edition())
        self.assertEqual(derive_evgen(path, gen_version),
                         {'generator': 'GETaLM', 'generator_version': '1.0.0-1.0'})

    def test_tag_form_offers_synrad_and_the_coating(self):
        schema = TAG_SCHEMAS['p']
        self.assertIn('SYNRAD', schema['choices']['process'])
        self.assertIn('coating', schema['optional'])
