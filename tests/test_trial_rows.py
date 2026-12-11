"""A trial's manifest rows (docs/PCS.md, Trials): the first rows that hold
its events, the last cut to the remainder with its place in the file."""
import unittest

from pcs.commands import trial_rows


class TrialRows(unittest.TestCase):

    FILE_ROWS = ['DIS/a,hepmc3.tree.root,500,0000',
                 'DIS/a,hepmc3.tree.root,500,0001',
                 'DIS/a,hepmc3.tree.root,200,0002,1000',
                 'DIS/b,hepmc3.tree.root,500,0000']

    def test_within_one_row_is_that_row(self):
        # The dispatcher runs it at the trial's count (TRIAL_EVENTS).
        self.assertEqual(trial_rows(self.FILE_ROWS, 100), self.FILE_ROWS[:1])
        self.assertEqual(trial_rows(self.FILE_ROWS, 500), self.FILE_ROWS[:1])

    def test_whole_rows(self):
        self.assertEqual(trial_rows(self.FILE_ROWS, 1000), self.FILE_ROWS[:2])

    def test_cut_row_keeps_its_place_in_the_file(self):
        # The second chunk starts at event 500 of its file.
        self.assertEqual(trial_rows(self.FILE_ROWS, 700),
                         [self.FILE_ROWS[0], 'DIS/a,hepmc3.tree.root,200,0001,500'])

    def test_cut_short_last_chunk_keeps_its_start(self):
        self.assertEqual(trial_rows(self.FILE_ROWS, 1100),
                         self.FILE_ROWS[:2] + ['DIS/a,hepmc3.tree.root,100,0002,1000'])

    def test_cut_first_chunk_of_next_file_needs_no_start(self):
        self.assertEqual(trial_rows(self.FILE_ROWS, 1300),
                         self.FILE_ROWS[:3] + ['DIS/b,hepmc3.tree.root,100,0000'])

    def test_more_than_the_input_holds_takes_all(self):
        self.assertEqual(trial_rows(self.FILE_ROWS, 10_000), self.FILE_ROWS)

    def test_gun_row_skips_nothing(self):
        rows = ['SINGLE/s,steer,100,0000', 'SINGLE/s,steer,100,0001']
        self.assertEqual(trial_rows(rows, 150), ['SINGLE/s,steer,100,0000',
                                                 'SINGLE/s,steer,50,0001'])

    def test_malformed_row_refused(self):
        with self.assertRaises(ValueError):
            trial_rows(['not a row'], 100)


if __name__ == '__main__':
    unittest.main()
