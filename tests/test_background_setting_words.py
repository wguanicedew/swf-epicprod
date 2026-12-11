"""A standalone background's coating or beam-gas settings are named on the
lines a person reads, so two physics tags of one process and beams read
apart."""
from django.test import SimpleTestCase

from pcs.physics_match import BACKGROUND_SETTING_AXES, background_setting_words
from pcs.services import _PHYSICS_MATCH_FIELDS


class BackgroundSettingWordsTests(SimpleTestCase):
    def test_coating_is_named(self):
        self.assertEqual(
            background_setting_words({'process': 'SYNRAD', 'coating': 'GoldCoating/10um'}),
            'GoldCoating/10um')

    def test_uncoated_sample_adds_nothing(self):
        self.assertEqual(background_setting_words({'process': 'SYNRAD'}), '')
        self.assertEqual(background_setting_words({'process': 'SYNRAD', 'coating': ''}), '')
        self.assertEqual(background_setting_words(None), '')

    def test_beam_gas_settings_come_in_axis_order(self):
        self.assertEqual(
            background_setting_words({
                'process': 'BEAMGAS', 'machine_runtime': 'MachineRuntime50s',
                'vacuum': '10000Ahr', 'bg_mechanism': 'brems',
                'bg_source': 'electron'}),
            'electron brems 10000Ahr MachineRuntime50s')

    def test_not_applicable_value_adds_nothing(self):
        self.assertEqual(
            background_setting_words({'process': 'BEAMGAS', 'bg_source': 'proton',
                                      'bg_mechanism': 'N/A'}), 'proton')

    def test_signal_tag_adds_nothing(self):
        self.assertEqual(
            background_setting_words({'process': 'DIS_NC', 'q2_range': 'minQ2=1',
                                      'beam_config': 'hiacc'}), '')

    def test_every_setting_is_an_identity_axis(self):
        for axis in BACKGROUND_SETTING_AXES:
            self.assertIn(axis, _PHYSICS_MATCH_FIELDS)
