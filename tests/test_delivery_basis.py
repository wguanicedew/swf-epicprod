"""The files behind a delivered event count
(swf_epicprod.analytics.delivery_basis): the store the nightly delivery
rebuild writes beside its daily record, and its agreement with the
record's per-edition counts (docs/CAMPAIGN_DELIVERY.md, The delivery
basis)."""
import datetime as dt
import os
import tempfile
import unittest
from unittest import mock

from swf_epicprod.analytics import delivery_basis, delivery_daily
from swf_epicprod.analytics.delivery_basis import (AFTER_RECORD, COUNTED,
                                                   SUPERSEDED, file_row,
                                                   read_basis, read_files,
                                                   write_store)

BASE = '/RECO/26.07.3/epic_craterlake/DIS/NC/10x100/minQ2=1'
TRY2 = '/RECO/26.07.3/epic_craterlake/try2/DIS/NC/10x100/minQ2=1'
OLD = '/RECO/26.07.1/epic_craterlake/DIS/NC/10x100/minQ2=1'
MAPPED = ('26.07', 'pc6001', '26.07.3')
MAPPED_OLD = ('26.07', 'pc6001', '26.07.1')
OTHER = ('26.07', 'pc6002', '26.07.3')


def name(location, chunk):
    return f'{location}/dis.{chunk:04d}.eicrecon.edm4eic.root'


def row(location, chunk, day, events, kept=True, mapped=MAPPED):
    return file_row(name(location, chunk), f'{day}T12:00:00+00:00', day, 100,
                    events, kept, mapped)


ROWS = [
    row(BASE, 0, '2026-11-20', 1000),
    row(BASE, 1, '2026-11-20', 1000, kept=False),     # superseded by try2's copy
    row(BASE, 2, '2026-11-21', None),                 # counted, not measured
    row(TRY2, 1, '2026-11-22', 1000),                 # chunk 1 run again
    row(TRY2, 3, '2026-11-22', 500),
    row(TRY2, 4, '2026-11-30', 500),                  # after the record
    row(OLD, 0, '2026-10-01', 700, mapped=MAPPED_OLD),
    row('/RECO/26.07.3/epic_craterlake/DIS/CC/10x100/minQ2=100', 0,
        '2026-11-20', 900, mapped=OTHER),
]


class Store(unittest.TestCase):

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, 'basis.sqlite')
        self.written = write_store(ROWS, through_day='2026-11-29',
                                   built_at='2026-11-30T03:00:00+00:00', path=self.path)

    def tearDown(self):
        self.dir.cleanup()

    def test_no_store_is_not_available(self):
        missing = read_basis('26.07', 'pc6001', '26.07.3',
                             path=os.path.join(self.dir.name, 'none.sqlite'))
        self.assertEqual((missing['available'], missing['datasets']), (False, []))
        self.assertEqual(read_files('26.07', 'pc6001', '26.07.3',
                                    path=os.path.join(self.dir.name, 'none.sqlite')), [])

    def test_datasets_of_one_configuration_and_edition(self):
        basis = read_basis('26.07', 'pc6001', '26.07.3', path=self.path)
        self.assertEqual(self.written, len(ROWS))
        self.assertEqual((basis['available'], basis['through_day']), (True, '2026-11-29'))
        by_location = {d['location']: d for d in basis['datasets']}
        self.assertEqual(sorted(by_location), [BASE, TRY2])
        base, try2 = by_location[BASE], by_location[TRY2]
        self.assertEqual((base['files'], base['events'], base['unmeasured'], base[SUPERSEDED]),
                         (2, 1000, 1, 1))
        self.assertEqual((base['first_day'], base['last_day']), ('2026-11-20', '2026-11-21'))
        self.assertEqual((try2['files'], try2['events'], try2[SUPERSEDED],
                          try2[AFTER_RECORD]), (2, 1500, 0, 1))
        self.assertEqual({k: basis['totals'][k] for k in
                          ('files', 'events', 'unmeasured', SUPERSEDED, AFTER_RECORD)},
                         {'files': 4, 'events': 2500, 'unmeasured': 1,
                          SUPERSEDED: 1, AFTER_RECORD: 1})

    def test_another_edition_and_configuration_are_apart(self):
        old = read_basis('26.07', 'pc6001', '26.07.1', path=self.path)
        self.assertEqual((old['totals']['files'], old['totals']['events']), (1, 700))
        self.assertEqual(read_basis('26.07', 'pc6002', '26.07.3',
                                    path=self.path)['totals']['events'], 900)
        self.assertEqual(read_basis('26.05', 'pc6001', '26.07.3',
                                    path=self.path)['datasets'], [])

    def test_file_list_counted_first_and_by_dataset(self):
        files = read_files('26.07', 'pc6001', '26.07.3', path=self.path)
        self.assertEqual([f['standing'] for f in files],
                         [COUNTED] * 4 + [SUPERSEDED, AFTER_RECORD])
        self.assertEqual(sum(f['events'] or 0 for f in files if f['standing'] == COUNTED), 2500)
        one = read_files('26.07', 'pc6001', '26.07.3', TRY2, path=self.path)
        self.assertEqual({f['location'] for f in one}, {TRY2})
        self.assertEqual(len(read_files('26.07', 'pc6001', '26.07.3', path=self.path,
                                        limit=2, offset=1)), 2)

    def test_rebuild_replaces_the_store_whole(self):
        write_store(ROWS[:1], through_day='2026-11-30', built_at='x', path=self.path)
        basis = read_basis('26.07', 'pc6001', '26.07.3', path=self.path)
        self.assertEqual((basis['totals']['files'], basis['through_day']), (1, '2026-11-30'))
        self.assertFalse(os.path.exists(self.path + '.building'))

    def test_no_complete_day_counts_nothing(self):
        write_store([ROWS[0], ROWS[2]], through_day=None, built_at='x', path=self.path)
        basis = read_basis('26.07', 'pc6001', '26.07.3', path=self.path)
        self.assertEqual((basis['totals']['files'], basis['totals'][AFTER_RECORD]), (0, 2))


class BasisAgreesWithTheRecord(unittest.TestCase):
    """The rows build_snaps hands over sum, through the record's last
    day, to the per-edition count the record itself carries: the number
    a status-grid cell shows."""

    def test_counted_events_equal_the_leaf_edition_count(self):
        inventory = [  # (name, registered, ET day, bytes, events, row stands)
            (name(BASE, 0), 'r', '2026-11-20', 100, 1000, True),
            (name(BASE, 1), 'r', '2026-11-20', 100, 1000, False),
            (name(TRY2, 1), 'r', '2026-11-22', 100, 1000, True),
            (name(TRY2, 3), 'r', '2026-11-22', 100, 500, True),
            (name(OLD, 0), 'r', '2026-10-01', 100, 700, True),
            ('/RECO/26.07.3/epic_craterlake/NOWHERE/x.0000.eicrecon.edm4eic.root',
             'r', '2026-11-20', 100, 50, True),
        ]

        def collect(campaigns, limit_files=0, *, mapped=None, today=None, files=None):
            # collect_files' own account of the same inventory.
            files.extend(inventory)
            daily = {}
            for file_name, _r, day, nbytes, events, stands in inventory:
                if not stands:
                    continue
                slot = daily.setdefault(('/'.join(file_name.split('/')[:-1]), day),
                                        {'files': 0, 'bytes': 0, 'events': 0, 'unmeasured': 0})
                slot['files'] += 1
                slot['bytes'] += nbytes
                slot['events'] += events
            return {'26.07': daily}, {}, {}, {BASE: 1}

        mapping = {BASE.strip('/'): MAPPED, TRY2.strip('/'): MAPPED,
                   OLD.strip('/'): MAPPED_OLD}
        basis = []
        with mock.patch.object(delivery_daily, 'collect_files', side_effect=collect), \
                mock.patch.object(delivery_daily, 'location_map', return_value=mapping), \
                mock.patch.object(delivery_daily, 'expected_map', return_value={}):
            snaps, unmapped, *_ = delivery_daily.build_snaps(('26.07',), basis=basis)

        through_day = '2026-11-22'
        leaf = dict(snaps)[through_day]['campaigns']['26.07']['leaves']['pc6001']
        counted = {}
        for r in basis:
            if delivery_basis.standing(r, through_day) == COUNTED:
                counted[r['edition']] = counted.get(r['edition'], 0) + r['events']
        self.assertEqual(counted, {ed: sub['events'] for ed, sub in leaf['editions'].items()})
        self.assertEqual(counted, {'26.07.3': 2500, '26.07.1': 700})
        # The unmapped location is in no configuration's count and is not stored.
        self.assertEqual(len(basis), 5)
        self.assertEqual(sum(unmapped.values()), 1)

    def test_without_a_basis_list_nothing_is_gathered(self):
        seen = {}

        def collect(campaigns, limit_files=0, *, mapped=None, today=None, files=None):
            seen['files'] = files
            return {'26.07': {}}, {}, {}, {}
        with mock.patch.object(delivery_daily, 'collect_files', side_effect=collect), \
                mock.patch.object(delivery_daily, 'location_map', return_value={}), \
                mock.patch.object(delivery_daily, 'expected_map', return_value={}):
            delivery_daily.build_snaps(('26.07',))
        self.assertIsNone(seen['files'])


class InventoryHandsOverItsFiles(unittest.TestCase):
    """collect_files gives the caller every delivered file it counted or
    left out as superseded by another copy of its row, with the day and events it counted them at.
    Over a fake Rucio; no network."""

    def test_files_carry_day_events_and_standing(self):
        from pcs import services
        from swf_epicprod.analytics import file_events
        first, later, plain = name(BASE, 1), name(TRY2, 1), name(BASE, 2)
        meta = [{'name': first, 'created_at': 'Fri, 20 Nov 2026 15:00:00 UTC', 'bytes': 10},
                {'name': later, 'created_at': 'Sun, 22 Nov 2026 15:00:00 UTC', 'bytes': 11},
                # 03:00 UTC is the evening before in Eastern Time
                {'name': plain, 'created_at': 'Sat, 21 Nov 2026 03:00:00 UTC', 'bytes': 12}]
        files = []
        with mock.patch.object(services, '_jlab_rucio_auth', return_value='t'), \
                mock.patch.object(services, '_jlab_rucio_get', return_value=''), \
                mock.patch.object(services, '_ndjson',
                                  side_effect=[[first, later, plain], []]), \
                mock.patch.object(file_events, 'delivered_names',
                                  side_effect=lambda get, wanted: (wanted, {})), \
                mock.patch.object(delivery_daily, 'load_file_events',
                                  return_value={first: 1000, later: 1000}), \
                mock.patch.object(delivery_daily, '_bulkmeta', return_value=meta), \
                mock.patch.object(delivery_daily, 'output_prefixes', return_value={}):
            daily, _unknown, _unattached, duplicates = delivery_daily.collect_files(
                ('26.07',), today=dt.date(2026, 11, 30), files=files)
        by_name = {f[0]: f for f in files}
        self.assertEqual(sorted(by_name), sorted([first, later, plain]))
        self.assertEqual(by_name[first][2:], ('2026-11-20', 10, 1000, False))
        self.assertEqual(by_name[later][2:], ('2026-11-22', 11, 1000, True))
        self.assertEqual(by_name[plain][2:], ('2026-11-20', 12, None, True))
        self.assertEqual(duplicates, {BASE: 1})
        # What was handed over as standing is what the counts were made from.
        counted = sum(slot['files'] for slot in daily['26.07'].values())
        self.assertEqual(counted, sum(1 for f in files if f[5]))


class EvgenSources(unittest.TestCase):
    """The EVGEN input the page names: of the tasks behind the count, by
    their own match or the EVGEN record of the same tags and sample."""

    KEY = (7, 9, 'minQ2=1')

    @staticmethod
    def task(outputs=(), matched=None, trial=False, location='', key=KEY, dataset=True):
        from types import SimpleNamespace
        metadata = {'rucio': {'matched': [{'did': d} for d in matched]}} if matched else {}
        if trial:
            metadata['trial'] = {'of': 'x'}
        ds = SimpleNamespace(metadata=metadata, physics_tag_id=key[0], evgen_tag_id=key[1],
                             sample_name=key[2]) if dataset else None
        return SimpleNamespace(outputs=[{'did': d} for d in outputs], dataset=ds,
                               input_source_location=location)

    @staticmethod
    def tables(matched=None, paths=None):
        calls = []

        def table(name, exact):
            def build():
                calls.append(name)
                return {'exact': exact or {}, 'loose': {(7, 9): ['LOOSE']}}
            return build
        return table('matched', matched), table('paths', paths), calls

    def test_tasks_with_an_output_at_a_counted_dataset(self):
        mine = self.task(['epic:/RECO/26.07.3/c/DIS/NC/10x100/minQ2=1'])
        rerun = self.task(['epic:/RECO/26.07.3/c/try2/DIS/NC/10x100/minQ2=1'])
        trial = self.task(['epic:/TEST/RECO/26.07.3/c/DIS/NC/10x100/minQ2=1'], trial=True)
        draft = self.task()
        kept = delivery_basis.tasks_behind(
            [mine, rerun, trial, draft],
            ['/RECO/26.07.3/c/DIS/NC/10x100/minQ2=1', '/RECO/26.07.3/c/try2/DIS/NC/10x100/minQ2=1'])
        self.assertEqual(kept, [mine, rerun])
        self.assertEqual(delivery_basis.tasks_behind(
            [mine, rerun], ['/RECO/26.07.3/c/try2/DIS/NC/10x100/minQ2=1']), [rerun])

    def test_without_the_datasets_tasks_with_outputs_that_are_not_trials(self):
        mine = self.task(['epic:/RECO/a'])
        trial = self.task(['epic:/TEST/RECO/a'], trial=True)
        self.assertEqual(delivery_basis.tasks_behind([mine, trial, self.task()]), [mine])

    def test_a_task_with_no_dataset_record_has_no_input(self):
        bare = self.task(['epic:/RECO/a'], dataset=False)
        matched, paths, calls = self.tables()
        self.assertEqual(delivery_basis.tasks_behind([bare]), [bare])
        self.assertEqual(delivery_basis.task_evgen_input(bare, matched, paths), ([], []))
        self.assertEqual(calls, [])

    def test_a_particle_gun_task_is_left_out(self):
        mine, gun = self.task(['epic:/RECO/a']), self.task(['epic:/RECO/a'])
        self.assertEqual(delivery_basis.tasks_behind(
            [mine, gun], ['/RECO/a'], is_gun=lambda task: task is gun), [mine])

    def test_own_match_reads_no_table(self):
        matched, paths, calls = self.tables()
        task = self.task(matched=['epic:/EVGEN/A/b'])
        self.assertEqual(delivery_basis.task_evgen_input(task, matched, paths),
                         (['epic:/EVGEN/A/b'], []))
        self.assertEqual(calls, [])

    def test_match_of_the_record_with_the_same_tags_and_sample(self):
        matched, paths, calls = self.tables({self.KEY: [{'did': 'epic:/EVGEN/A/b'}]})
        self.assertEqual(delivery_basis.task_evgen_input(self.task(), matched, paths),
                         (['epic:/EVGEN/A/b'], []))
        self.assertEqual(calls, ['matched'])

    def test_another_sample_of_the_same_tags_is_not_taken(self):
        matched, paths, _ = self.tables({(7, 9, 'minQ2=10'): [{'did': 'epic:/EVGEN/A/other'}]},
                                        {(7, 9, 'minQ2=10'): ['/EVGEN/A/other']})
        self.assertEqual(delivery_basis.task_evgen_input(self.task(), matched, paths), ([], []))

    def test_no_match_names_the_request_path_then_the_record_path(self):
        matched, paths, calls = self.tables(paths={self.KEY: ['/EVGEN/A/rec']})
        named = self.task(location='/cache/eic/EPIC/EVGEN/A/req/')
        self.assertEqual(delivery_basis.task_evgen_input(named, matched, paths),
                         ([], ['/EVGEN/A/req']))
        self.assertEqual(calls, ['matched'])
        self.assertEqual(delivery_basis.task_evgen_input(self.task(), matched, paths),
                         ([], ['/EVGEN/A/rec']))

    def test_a_task_without_tags_reads_no_table(self):
        matched, paths, calls = self.tables()
        task = self.task(key=(None, None, ''))
        self.assertEqual(delivery_basis.task_evgen_input(task, matched, paths), ([], []))
        self.assertEqual(calls, [])

    def test_each_dataset_once_and_in_order(self):
        sources = delivery_basis.evgen_sources_of([
            (['epic:/EVGEN/DIS/NC/10x100/minQ2=10', 'epic:/EVGEN/DIS/NC/10x100/minQ2=1'], []),
            (['epic:/EVGEN/DIS/NC/10x100/minQ2=1'], [])])
        self.assertEqual(sources, [
            {'did': 'epic:/EVGEN/DIS/NC/10x100/minQ2=1', 'scope': 'epic',
             'name': 'EVGEN/DIS/NC/10x100/minQ2=1', 'path': '/EVGEN/DIS/NC/10x100/minQ2=1',
             'in_rucio': True},
            {'did': 'epic:/EVGEN/DIS/NC/10x100/minQ2=10', 'scope': 'epic',
             'name': 'EVGEN/DIS/NC/10x100/minQ2=10', 'path': '/EVGEN/DIS/NC/10x100/minQ2=10',
             'in_rucio': True}])

    def test_a_named_path_is_not_in_rucio_and_a_match_stands_over_it(self):
        named, matched = ([], ['/EVGEN/A/b']), (['epic:/EVGEN/A/b'], [])
        self.assertEqual([s['in_rucio'] for s in delivery_basis.evgen_sources_of([named])],
                         [False])
        for order in ([named, matched], [matched, named]):
            self.assertEqual([s['in_rucio'] for s in delivery_basis.evgen_sources_of(order)],
                             [True])

    def test_malformed_and_other_stage_dids_are_left_out(self):
        bad = ['epic:', 'epic:/', ':/EVGEN/x', 'epic:/EVGEN/a\nb', 'epic:/RECO/26.07.3/c/x',
               'epic:/EVGEN/']
        self.assertEqual(delivery_basis.evgen_sources_of([(bad, ['/RECO/x', ''])]), [])
        self.assertEqual([s['did'] for s in delivery_basis.evgen_sources_of(
            [(['/EVGEN/A/b', 'user.x:EVGEN/A/c'], [])])],
            ['epic:/EVGEN/A/b', 'user.x:/EVGEN/A/c'])

    def test_no_inputs_no_sources(self):
        self.assertEqual(delivery_basis.evgen_sources_of([]), [])


class RootAddresses(unittest.TestCase):
    """The root:// address of each file on the production disk
    (pcs.services.fetch_jlab_rucio_root_urls). Over a fake Rucio; no
    network."""

    def resolve(self, replies, names, **kw):
        import json

        from pcs import services
        posted = []

        def post(path, token, body, **_):
            posted.append((path, body))
            wanted = {d['name'] for d in body['dids']}
            return ''.join(json.dumps(r) + '\n' for r in replies if r['name'] in wanted)
        with mock.patch.object(services, '_jlab_rucio_auth', return_value='t'), \
                mock.patch.object(services, '_jlab_rucio_post', side_effect=post):
            return services.fetch_jlab_rucio_root_urls('epic', names, **kw), posted

    def reply(self, file_name, **rses):
        return {'name': file_name,
                'rses': {rse: [f'root://{rse.lower()}//{file_name}'] for rse in rses},
                'states': dict(rses)}

    def test_first_production_storage_that_holds_the_file(self):
        both, jlab = name(BASE, 0), name(BASE, 1)
        found, posted = self.resolve(
            [self.reply(both, **{'EIC-XRD': 'AVAILABLE', 'BNL-XRD': 'AVAILABLE'}),
             self.reply(jlab, **{'EIC-XRD': 'AVAILABLE'})], [both, jlab])
        self.assertEqual(found, {both: ('BNL-XRD', f'root://bnl-xrd//{both}'),
                                 jlab: ('EIC-XRD', f'root://eic-xrd//{jlab}')})
        path, body = posted[0]
        self.assertEqual((path, body['schemes'], body['rse_expression']),
                         ('/replicas/list', ['root'], 'BNL-XRD|EIC-XRD'))

    def test_file_with_no_available_production_replica_has_no_address(self):
        copying, elsewhere, absent = name(BASE, 0), name(BASE, 1), name(BASE, 2)
        found, _ = self.resolve(
            [self.reply(copying, **{'BNL-XRD': 'COPYING'}),
             self.reply(elsewhere, **{'JLAB-TAPE-SE': 'AVAILABLE'})],
            [copying, elsewhere, absent])
        self.assertEqual(found, {})

    def test_unavailable_first_choice_falls_to_the_next(self):
        f0 = name(BASE, 0)
        found, _ = self.resolve(
            [self.reply(f0, **{'BNL-XRD': 'UNAVAILABLE', 'EIC-XRD': 'AVAILABLE'})], [f0])
        self.assertEqual(found, {f0: ('EIC-XRD', f'root://eic-xrd//{f0}')})

    def test_files_are_asked_for_in_batches(self):
        names = [name(BASE, c) for c in range(2500)]
        found, posted = self.resolve(
            [self.reply(n, **{'BNL-XRD': 'AVAILABLE'}) for n in names], names)
        self.assertEqual((len(found), sorted(len(b['dids']) for _p, b in posted)),
                         (2500, [500, 1000, 1000]))

    def test_rucio_failure_is_a_service_error(self):
        import urllib.error

        from pcs import services
        with mock.patch.object(services, '_jlab_rucio_auth', return_value='t'), \
                mock.patch.object(services, '_jlab_rucio_post',
                                  side_effect=urllib.error.URLError('down')):
            with self.assertRaises(services.ServiceError) as raised:
                services.fetch_jlab_rucio_root_urls('epic', [name(BASE, 0)])
        self.assertEqual(raised.exception.status, 502)


if __name__ == '__main__':
    unittest.main()
