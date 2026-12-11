"""The campaign plan's Additional details column names every identity axis of a
physics tag that has no column of its own, so two tags of one process,
beams and Q2 read apart."""
from django.test import SimpleTestCase

from pcs.services import (PLAN_COLUMN_AXES, _PHYSICS_MATCH_FIELDS,
                          physics_other_settings)


class PlanSettingsColumnTests(SimpleTestCase):
    def test_coated_and_uncoated_synrad_read_apart(self):
        plain = {'process': 'SYNRAD', 'beam_energy_electron': '10',
                 'beam_energy_hadron': '275'}
        coated = dict(plain, coating='GoldCoating/10um')
        self.assertEqual(physics_other_settings(plain), [])
        self.assertEqual(physics_other_settings(coated),
                         [('coating', 'GoldCoating/10um')])

    def test_axes_with_a_column_are_left_out(self):
        params = {'process': 'DIS_NC', 'beam_energy_electron': '18',
                  'beam_energy_hadron': '275', 'q2_range': 'minQ2=1',
                  'beam_config': 'hiacc'}
        self.assertEqual(physics_other_settings(params),
                         [('beam_config', 'hiacc')])

    def test_settings_come_in_identity_order(self):
        params = {'process': 'BEAMGAS', 'beam_energy_electron': '10',
                  'beam_energy_hadron': 'N/A',
                  'machine_runtime': 'MachineRuntime50s', 'vacuum': '10000Ahr',
                  'bg_mechanism': 'brems', 'bg_source': 'electron'}
        self.assertEqual(physics_other_settings(params),
                         [('bg_source', 'electron'), ('bg_mechanism', 'brems'),
                          ('vacuum', '10000Ahr'),
                          ('machine_runtime', 'MachineRuntime50s')])

    def test_unset_and_not_applicable_values_are_left_out(self):
        self.assertEqual(
            physics_other_settings({'process': 'SINGLE', 'particle': 'e-',
                                    'gun_energy': '10GeV', 'channel': '',
                                    'beam_species': 'N/A', 'notes': 'x'}),
            [('particle', 'e-'), ('gun_energy', '10GeV')])
        self.assertEqual(physics_other_settings(None), [])

    def test_ep_reads_as_unset_and_other_species_are_named(self):
        base = {'process': 'DIS_NC', 'beam_energy_electron': '18',
                'beam_energy_hadron': '275', 'q2_range': 'minQ2=1'}
        self.assertEqual(physics_other_settings(dict(base, beam_species='ep')),
                         physics_other_settings(base))
        self.assertEqual(physics_other_settings(dict(base, beam_species='eAu')),
                         [('beam_species', 'eAu')])
        # 'ep' on another axis is a value of that axis, and is named.
        self.assertEqual(
            physics_other_settings(dict(base, beam_species='eH2', nucleon='ep')),
            [('beam_species', 'eH2'), ('nucleon', 'ep')])

    def test_every_identity_axis_is_a_column_or_a_setting(self):
        params = {axis: 'v' for axis in _PHYSICS_MATCH_FIELDS}
        named = {axis for axis, _ in physics_other_settings(params)}
        self.assertEqual(named | set(PLAN_COLUMN_AXES), set(_PHYSICS_MATCH_FIELDS))
