"""Each manifest row counted once in the delivery record, by its latest
try (swf_epicprod.analytics.delivery_daily.count_each_row_once), keyed by
pcs.commands.reco_row_try."""
import datetime as dt
import unittest

from pcs.commands import latest_try_first, reco_row_key, reco_row_try, try_number
from swf_epicprod.analytics.delivery_daily import count_each_row_once

BASE = '/RECO/26.07.1/epic_craterlake/EXCLUSIVE/UPSILON/1S/9x275/hiDiv'
TRY2 = '/RECO/26.07.1/epic_craterlake/try2/EXCLUSIVE/UPSILON/1S/9x275/hiDiv'
TRY3 = TRY2.replace('/try2/', '/try3/')
TRY9 = TRY2.replace('/try2/', '/try9/')
TRY10 = TRY2.replace('/try2/', '/try10/')


def t(hour):
    return dt.datetime(2026, 9, 21, hour, tzinfo=dt.timezone.utc)


def f(location, chunk, hour, nbytes=100):
    return (f'{location}/upsilon_run000.{chunk:04d}.eicrecon.edm4eic.root',
            '26.07', t(hour), nbytes)


class RowsOnce(unittest.TestCase):

    def test_key_is_the_same_across_tries(self):
        self.assertEqual(reco_row_key(f(BASE, 7, 1)[0]), reco_row_key(f(TRY2, 7, 1)[0]))
        self.assertEqual(reco_row_key(f(BASE, 7, 1)[0]),
                         ('26.07.1', 'epic_craterlake', 'EXCLUSIVE/UPSILON/1S/9x275/hiDiv',
                          'upsilon_run000', '0007'))
        self.assertIsNone(reco_row_key('/SIMU/26.07.1/epic_craterlake/x/y.0001.edm4hep.root'))

    def test_try_number_is_read_from_the_path(self):
        self.assertEqual(reco_row_try(f(BASE, 7, 1)[0])[1], 1)
        self.assertEqual(reco_row_try(f(TRY2, 7, 1)[0])[1], 2)
        self.assertEqual(reco_row_try(f(TRY10, 7, 1)[0])[1], 10)
        self.assertEqual(reco_row_try('/SIMU/26.07.1/epic_craterlake/x/y.0001.edm4hep.root'),
                         (None, None))
        prefix = 'Bkg_Exact1S_2us_e_only/GoldCt/10um'
        mixed = f'/RECO/26.07.1/epic_craterlake/{prefix}/try3/EXCLUSIVE/UPSILON/1S/9x275/hiDiv'
        self.assertEqual(reco_row_try(f(mixed, 7, 1)[0], prefix),
                         (reco_row_key(f(BASE, 7, 1)[0]), 3))

    def test_diverted_copy_is_the_same_row(self):
        # A retry's output registered under a derived name (the attempt's
        # mark after the chunk) is a second copy of the row, not a new one.
        # Both are of one try, so the later registration stands.
        diverted = (f'{TRY2}/upsilon_run000.0007.p4614093.eicrecon.edm4eic.root', '26.07', t(5), 100)
        self.assertEqual(reco_row_key(diverted[0]), reco_row_key(f(TRY2, 7, 1)[0]))
        kept, dup = count_each_row_once([f(TRY2, 7, 1), diverted])
        self.assertEqual(([r[0] for r in kept], dup), ([diverted[0]], {TRY2: 1}))

    def test_latest_try_stands(self):
        # Chunk 1 was run in the base and again in try2; chunk 2 only in
        # the base; chunk 3 only in try2.
        records = [f(BASE, 1, 1), f(TRY2, 1, 3), f(BASE, 2, 1), f(TRY2, 3, 4)]
        kept, dup = count_each_row_once(records)
        self.assertEqual(sorted(r[0] for r in kept),
                         sorted([f(TRY2, 1, 3)[0], f(BASE, 2, 1)[0], f(TRY2, 3, 4)[0]]))
        self.assertEqual(dup, {BASE: 1})

    def test_try_outranks_registration_time(self):
        # The base copy registered after the rerun's is still the earlier try.
        kept, dup = count_each_row_once([f(BASE, 1, 9), f(TRY2, 1, 3)])
        self.assertEqual(([r[0] for r in kept], dup), ([f(TRY2, 1, 3)[0]], {BASE: 1}))

    def test_highest_of_several_tries_stands(self):
        records = [f(BASE, 1, 1), f(TRY3, 1, 2), f(TRY2, 1, 5)]
        kept, dup = count_each_row_once(records)
        self.assertEqual(([r[0] for r in kept], dup),
                         ([f(TRY3, 1, 2)[0]], {BASE: 1, TRY2: 1}))

    def test_tries_compare_as_numbers(self):
        kept, dup = count_each_row_once([f(TRY9, 1, 5), f(TRY10, 1, 1)])
        self.assertEqual(([r[0] for r in kept], dup), ([f(TRY10, 1, 1)[0]], {TRY9: 1}))

    def test_row_of_one_try_stands_whatever_its_neighbours(self):
        # A later try that reran other rows takes nothing from this one.
        records = [f(BASE, 5, 1), f(TRY2, 6, 3), f(TRY3, 7, 4)]
        kept, dup = count_each_row_once(records)
        self.assertEqual((sorted(r[0] for r in kept), dup),
                         (sorted(r[0] for r in records), {}))

    def test_same_try_is_settled_by_registration_not_by_name(self):
        # The plain copy registered after the diverted one stands, though
        # its name sorts first.
        diverted = (f'{TRY2}/upsilon_run000.0007.p4614093.eicrecon.edm4eic.root', '26.07', t(1), 100)
        plain = f(TRY2, 7, 5)
        self.assertLess(plain[0], diverted[0])
        kept, dup = count_each_row_once([diverted, plain])
        self.assertEqual(([r[0] for r in kept], dup), ([plain[0]], {TRY2: 1}))

    def test_same_try_and_time_is_settled_by_name(self):
        # Rucio registers to the second, so two copies can share a time;
        # the choice is then the same on every build, whatever the order
        # the inventory lists them in.
        low = (f'{TRY2}/upsilon_run000.0007.p1000.eicrecon.edm4eic.root', '26.07', t(1), 100)
        high = (f'{TRY2}/upsilon_run000.0007.p999.eicrecon.edm4eic.root', '26.07', t(1), 100)
        self.assertLess(low[0], high[0])
        for records in ([low, high], [high, low]):
            kept, dup = count_each_row_once(records)
            self.assertEqual(([r[0] for r in kept], dup), ([high[0]], {TRY2: 1}))

    def test_try1_segment_is_the_first_try(self):
        # A try1 segment and no segment are both the first try, so
        # registration settles them, either way round.
        try1 = TRY2.replace('/try2/', '/try1/')
        kept, dup = count_each_row_once([f(BASE, 1, 1), f(try1, 1, 5)])
        self.assertEqual(([r[0] for r in kept], dup), ([f(try1, 1, 5)[0]], {BASE: 1}))
        kept, dup = count_each_row_once([f(BASE, 1, 5), f(try1, 1, 1)])
        self.assertEqual(([r[0] for r in kept], dup), ([f(BASE, 1, 5)[0]], {try1: 1}))

    def test_versions_are_separate_deliveries(self):
        other = BASE.replace('26.07.1', '26.07.3')
        kept, dup = count_each_row_once([f(BASE, 1, 1), f(other, 1, 2)])
        self.assertEqual((len(kept), dup), (2, {}))

    def test_non_reco_files_pass(self):
        simu = ('/SIMU/26.07.1/epic_craterlake/x/y.0001.edm4hep.root', '26.07', t(1), 5)
        kept, dup = count_each_row_once([simu, simu])
        self.assertEqual((len(kept), dup), (2, {}))

    def test_prefixed_task_rows_counted_once_across_tries(self):
        # A background-mixed task's base and try2 copies of a row are one
        # row once each location is keyed with the task's prefix.
        prefix = 'Bkg_Exact1S_2us_e_only/GoldCt/10um'
        tail = 'EXCLUSIVE/UPSILON/1S/9x275/hiDiv'
        base = f'/RECO/26.07.1/epic_craterlake/{prefix}/{tail}'
        try2 = f'/RECO/26.07.1/epic_craterlake/{prefix}/try2/{tail}'
        records = [f(base, 7, 1), f(try2, 7, 3), f(try2, 8, 3)]
        kept, dup = count_each_row_once(records)
        self.assertEqual((len(kept), dup), (3, {}))
        prefixes = {base.strip('/'): prefix, try2.strip('/'): prefix}
        kept, dup = count_each_row_once(records, prefixes)
        self.assertEqual(sorted(r[0] for r in kept), sorted([f(try2, 7, 3)[0], f(try2, 8, 3)[0]]))
        self.assertEqual(dup, {base: 1})
        # The try decides for a prefixed task too: its base copy
        # registered after the rerun's is still the earlier try.
        kept, dup = count_each_row_once([f(base, 7, 9), f(try2, 7, 3)], prefixes)
        self.assertEqual(([r[0] for r in kept], dup), ([f(try2, 7, 3)[0]], {base: 1}))


class DatasetsInTheOrderTheRecordRanksThem(unittest.TestCase):
    """scripts/check_try_duplicates.py lists a tail's datasets with the
    standing one first: the highest try, by number, and the base last."""

    def test_try_number_of_a_segment(self):
        self.assertEqual([try_number(s) for s in ('try2', 'try10', 'try1', 'EXCLUSIVE', '', None)],
                         [2, 10, 1, 1, 1, 1])

    def test_highest_try_first_and_base_last(self):
        root = '/RECO/26.07.1/epic_craterlake'
        self.assertEqual(latest_try_first([BASE, TRY2, TRY10, TRY9, TRY3], root),
                         [TRY10, TRY9, TRY3, TRY2, BASE])

    def test_base_after_try1(self):
        """The base and try1 are both the first try; the path with the
        try segment is listed first, whichever way the names sort."""
        root = '/RECO/26.07.1/epic_craterlake'
        try1 = f'{root}/try1/EXCLUSIVE/UPSILON/1S/9x275/hiDiv'
        self.assertEqual(latest_try_first([BASE, try1, TRY2], root), [TRY2, try1, BASE])

    def test_under_a_task_prefix(self):
        root = '/RECO/26.07.1/epic_craterlake/Bkg_Exact1S_2us_e_only/GoldCt/10um'
        tail = 'EXCLUSIVE/UPSILON/1S/9x275/hiDiv'
        names = [f'{root}/{tail}', f'{root}/try2/{tail}', f'{root}/try10/{tail}']
        self.assertEqual(latest_try_first(names, root),
                         [f'{root}/try10/{tail}', f'{root}/try2/{tail}', f'{root}/{tail}'])


class BoundsOnSuperseding(unittest.TestCase):
    """A later copy does not take a row out of the record: not from a
    day the record does not write yet, not from a location no task
    output maps, and not its events while it has none measured."""

    def test_copy_of_the_build_day_supersedes_nothing_yet(self):
        # The rerun's copy is registered on the day the build runs, a day
        # not written: the base copy still stands, and the new copy
        # passes for its own (unwritten) day.
        base, rerun = f(BASE, 1, 1), f(TRY2, 1, 20)
        kept, dup = count_each_row_once([base, rerun], before=t(12))
        self.assertEqual((sorted(r[0] for r in kept), dup),
                         (sorted([base[0], rerun[0]]), {}))
        # At the next build its day is complete, and it stands.
        kept, dup = count_each_row_once([base, rerun], before=t(23))
        self.assertEqual(([r[0] for r in kept], dup), ([rerun[0]], {BASE: 1}))

    def test_copy_registered_at_the_cut_is_of_the_build_day(self):
        kept, dup = count_each_row_once([f(BASE, 1, 1), f(TRY2, 1, 12)], before=t(12))
        self.assertEqual((len(kept), dup), (2, {}))

    def test_unmapped_copy_never_stands_over_a_mapped_one(self):
        base, rerun = f(BASE, 1, 1), f(TRY2, 1, 3)
        kept, dup = count_each_row_once([base, rerun], mapped={BASE.strip('/')})
        self.assertEqual(([r[0] for r in kept], dup), ([base[0]], {TRY2: 1}))

    def test_unmeasured_copy_never_stands_over_a_measured_one(self):
        base, rerun = f(BASE, 1, 1), f(TRY2, 1, 3)
        kept, dup = count_each_row_once([base, rerun], measured={base[0]})
        self.assertEqual(([r[0] for r in kept], dup), ([base[0]], {TRY2: 1}))

    def test_try_decides_among_measured_copies_and_among_unmeasured_ones(self):
        base, rerun = f(BASE, 1, 1), f(TRY2, 1, 3)
        for measured in ({base[0], rerun[0]}, {rerun[0]}, set(), None):
            kept, dup = count_each_row_once([base, rerun], measured=measured)
            self.assertEqual(([r[0] for r in kept], dup), ([rerun[0]], {BASE: 1}), measured)

    def test_an_unmapped_measured_copy_does_not_stand_over_a_mapped_unmeasured_one(self):
        base, rerun = f(BASE, 1, 1), f(TRY2, 1, 3)
        kept, dup = count_each_row_once([base, rerun], mapped={TRY2.strip('/')},
                                        measured={base[0]})
        self.assertEqual(([r[0] for r in kept], dup), ([rerun[0]], {BASE: 1}))

    def test_try_decides_among_mapped_copies_and_among_unmapped_ones(self):
        base, rerun = f(BASE, 1, 1), f(TRY2, 1, 3)
        for mapped in ({BASE.strip('/'), TRY2.strip('/')}, set(), None):
            kept, dup = count_each_row_once([base, rerun], mapped=mapped)
            self.assertEqual(([r[0] for r in kept], dup), ([rerun[0]], {BASE: 1}), mapped)

    def test_mapped_rerun_stands_over_an_unmapped_base(self):
        base, rerun = f(BASE, 1, 5), f(TRY2, 1, 3)
        kept, dup = count_each_row_once([base, rerun], mapped={TRY2.strip('/')})
        self.assertEqual(([r[0] for r in kept], dup), ([rerun[0]], {BASE: 1}))


class TheBuildAppliesTheBounds(unittest.TestCase):
    """collect_files hands count_each_row_once the build's day and the
    mapped locations; build_snaps gives it the location map's paths and
    the caller's day. Over a fake Rucio; no network."""

    def collect(self, today, mapped=None, rerun_created='Sun, 22 Nov 2026 15:00:00 UTC',
                measured=None, field='files'):
        from unittest import mock

        from pcs import services
        from swf_epicprod.analytics import delivery_daily, file_events
        base, rerun = f(BASE, 1, 1)[0], f(TRY2, 1, 1)[0]
        meta = [{'name': base, 'created_at': 'Fri, 20 Nov 2026 15:00:00 UTC', 'bytes': 10},
                {'name': rerun, 'created_at': rerun_created, 'bytes': 11}]
        with mock.patch.object(services, '_jlab_rucio_auth', return_value='t'), \
                mock.patch.object(services, '_jlab_rucio_get', return_value=''), \
                mock.patch.object(services, '_ndjson', side_effect=[[base, rerun], []]), \
                mock.patch.object(file_events, 'delivered_names',
                                  side_effect=lambda get, wanted: (wanted, {})), \
                mock.patch.object(delivery_daily, 'load_file_events',
                                  return_value={base: 1000} if measured == 'base' else {}), \
                mock.patch.object(delivery_daily, '_bulkmeta', return_value=meta), \
                mock.patch.object(delivery_daily, 'output_prefixes', return_value={}):
            daily, _unknown, _unattached, duplicates = delivery_daily.collect_files(
                ('26.07',), mapped=mapped, today=today)
        return {key: slot[field] for key, slot in daily['26.07'].items()}, duplicates

    def test_rerun_of_the_build_day_leaves_the_base_copy_counted(self):
        counted, duplicates = self.collect(dt.date(2026, 11, 22))
        self.assertEqual(counted, {(BASE, '2026-11-20'): 1, (TRY2, '2026-11-22'): 1})
        self.assertEqual(duplicates, {})

    def test_rerun_of_a_complete_day_stands(self):
        counted, duplicates = self.collect(dt.date(2026, 11, 23))
        self.assertEqual((counted, duplicates), ({(TRY2, '2026-11-22'): 1}, {BASE: 1}))

    def test_the_build_day_starts_at_eastern_midnight(self):
        """A rerun registered at 02:00 UTC on the build's date is of the
        evening before in Eastern time, a complete day: it stands."""
        counted, duplicates = self.collect(dt.date(2026, 11, 22),
                                           rerun_created='Sun, 22 Nov 2026 02:00:00 UTC')
        self.assertEqual((counted, duplicates), ({(TRY2, '2026-11-21'): 1}, {BASE: 1}))

    def test_an_unmeasured_rerun_leaves_the_measured_base_copy_counted(self):
        """The row keeps its events: the measured base copy stands while
        the rerun's copy has none measured."""
        for field, value in (('events', 1000), ('unmeasured', 0), ('files', 1)):
            counted, duplicates = self.collect(dt.date(2026, 11, 23), measured='base',
                                               field=field)
            self.assertEqual((counted, duplicates), ({(BASE, '2026-11-20'): value}, {TRY2: 1}))

    def test_unmapped_rerun_leaves_the_mapped_base_copy_counted(self):
        counted, duplicates = self.collect(dt.date(2026, 11, 23), mapped={BASE.strip('/')})
        self.assertEqual((counted, duplicates), ({(BASE, '2026-11-20'): 1}, {TRY2: 1}))

    def test_build_snaps_passes_the_map_and_the_day(self):
        from unittest import mock

        from swf_epicprod.analytics import delivery_daily
        seen = {}

        def collect(campaigns, limit_files=0, *, mapped=None, today=None, files=None):
            seen.update(mapped=mapped, today=today)
            return {'26.07': {}}, {}, {}, {}
        mapping = {BASE.strip('/'): ('26.07', 'pc1', '26.07.1')}
        with mock.patch.object(delivery_daily, 'collect_files', side_effect=collect), \
                mock.patch.object(delivery_daily, 'location_map', return_value=mapping), \
                mock.patch.object(delivery_daily, 'expected_map', return_value={}):
            delivery_daily.build_snaps(('26.07',), today=dt.date(2026, 11, 23))
        self.assertEqual(seen, {'mapped': {BASE.strip('/')}, 'today': dt.date(2026, 11, 23)})


if __name__ == '__main__':
    unittest.main()
