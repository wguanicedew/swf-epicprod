"""A production sample owns every dataset under its own prefix
(pcs.services.production_sample_owners): the Rucio match gives those
datasets to the sample and to no task of the same species and energy
(docs/EPICPROD_DATA_LINEAGE.md, Output ownership)."""
import unittest
from types import SimpleNamespace
from unittest import mock

from pcs import services
from pcs.services import production_sample_output_key, production_sample_owner

CFG = 'epic_craterlake'
SAMPLE_TASK = f'group.EIC.26.07.3.{CFG}.p1107.e37.s11.r11.3to50deg.cES000002'
OWNERS = {('26.07.3', CFG, 'cES000002'): SAMPLE_TASK}


def did(tail, stage='RECO', version='26.07.3'):
    return f'epic:/{stage}/{version}/{CFG}/{tail}'


SAMPLE_TRY8 = did('cES000002/try8/SINGLE/neutron/5GeV/3to50deg.cES000002')
SAMPLE_TRY9 = did('cES000002/try9/SINGLE/neutron/5GeV/3to50deg.cES000002')
PLAIN = did('SINGLE/neutron/5GeV/3to50deg')


class SampleKey(unittest.TestCase):

    def test_key_is_version_config_and_leading_segment(self):
        self.assertEqual(production_sample_output_key(SAMPLE_TRY8),
                         ('26.07.3', CFG, 'cES000002'))

    def test_every_try_of_the_sample_has_its_owner(self):
        for name in (SAMPLE_TRY8, SAMPLE_TRY9,
                     did('cES000002/SINGLE/neutron/5GeV/3to50deg.cES000002'),
                     did('cES000002/try5/SINGLE/neutron/5GeV/3to50deg.cES000002', stage='FULL')):
            self.assertEqual(production_sample_owner(name, OWNERS), SAMPLE_TASK, name)

    def test_other_outputs_have_none(self):
        for name in (PLAIN,
                     did('cES000001/SINGLE/neutron/5GeV/3to50deg.cES000001'),
                     did('cES000002/try8/SINGLE/neutron/5GeV/3to50deg.cES000002', version='26.07.1'),
                     'epic:/RECO/26.07.3', ''):
            self.assertEqual(production_sample_owner(name, OWNERS), '', name)


SAMPLE_RECORD = {'production_sample': {'sample': 'cES000002'}}


class Rows:
    """The ProdTask rows of a campaign as ``production_sample_owners``
    queries them: ``filter`` applies the ``has_key`` lookups it is given
    and ``values_list`` returns the fields it is asked for, so a row the
    query would not select is not handed to the code under test."""

    def __init__(self, rows):
        self.rows = rows

    def filter(self, **lookups):
        rows = self.rows
        for lookup, value in lookups.items():
            if lookup.endswith('__has_key'):
                field = lookup[:-len('__has_key')]
                rows = [r for r in rows if value in (r[field] or {})]
        return Rows(rows)

    def order_by(self, field):
        return Rows(sorted(self.rows, key=lambda r: r[field]))

    def values_list(self, *fields):
        return [tuple(r[f] for f in fields) for r in self.rows]


CAMPAIGN = SimpleNamespace(pk=7, name='26.07', data={})


def marked_test(campaign):
    """The edition's record once scripts/mark-test-sample.py has taken
    the sample out of ``campaign``."""
    return {'production_sample': {'sample': 'cES000002',
                                  'test': {'by': 'x', 'campaign': campaign}}}


def row(pk, name, overrides, metadata=SAMPLE_RECORD, campaign_id=CAMPAIGN.pk):
    return {'pk': pk, 'name': name, 'overrides': overrides,
            'campaign_id': campaign_id, 'dataset__metadata': metadata,
            'dataset__detector_version': '26.07.3',
            'dataset__detector_config': CFG}


class SampleOwners(unittest.TestCase):
    """The owner map is read from the tasks that write under a sample
    prefix (``production_sample_prefix``). A trial of a sample carries a
    copy of the edition's ``production_sample`` record and no prefix
    (pcs.trials), so it is not an owner."""

    SAMPLE_OVERRIDES = {'production_sample_prefix': 'cES000002',
                        'event_service': {'events': 1000}, 'copy_reco': True}

    def owners(self, rows):
        with mock.patch.object(services.ProdTask, 'objects', Rows(rows)):
            return services.production_sample_owners(CAMPAIGN)

    def test_sample_task_owns_its_prefix(self):
        self.assertEqual(
            self.owners([row(8856, SAMPLE_TASK, self.SAMPLE_OVERRIDES)]), OWNERS)

    def test_trial_of_a_sample_is_not_an_owner(self):
        # The trial as pcs.trials composes it: the sample's overrides less
        # the ones a trial drops, on an edition that keeps the sample's
        # production_sample record. It is composed after the sample, so it
        # is the later row, the one that would win the key.
        from pcs.trials import TRIAL_DROPPED_OVERRIDES
        trial_overrides = {k: v for k, v in self.SAMPLE_OVERRIDES.items()
                           if k not in TRIAL_DROPPED_OVERRIDES}
        self.assertNotIn('production_sample_prefix', trial_overrides)
        self.assertEqual(
            self.owners([row(8856, SAMPLE_TASK, self.SAMPLE_OVERRIDES),
                         row(8900, SAMPLE_TASK + '.t1', trial_overrides)]),
            OWNERS)

    def test_task_without_the_prefix_is_not_an_owner(self):
        self.assertEqual(
            self.owners([row(8900, SAMPLE_TASK + '.t1', {'event_service': {}})]), {})

    def test_sample_marked_as_a_test_still_owns_its_prefix(self):
        # Marked, the sample's rows and tasks have no campaign, and its
        # datasets are still in the campaign's Rucio listing.
        for named in ('26.07', '26.05, 26.07'):
            self.assertEqual(
                self.owners([row(8856, SAMPLE_TASK, self.SAMPLE_OVERRIDES,
                                 metadata=marked_test(named), campaign_id=None)]),
                OWNERS, named)

    def test_sample_of_another_campaign_is_not_an_owner(self):
        for other in (row(8856, SAMPLE_TASK, self.SAMPLE_OVERRIDES, campaign_id=9),
                      row(8856, SAMPLE_TASK, self.SAMPLE_OVERRIDES,
                          metadata=marked_test('25.10'), campaign_id=None),
                      row(8856, SAMPLE_TASK, self.SAMPLE_OVERRIDES, campaign_id=None),
                      row(8856, SAMPLE_TASK, self.SAMPLE_OVERRIDES,
                          metadata=marked_test('26.07'), campaign_id=9)):
            self.assertEqual(self.owners([other]), {})


PAST_TASK = 'past.RECO.26.07.3.1f591516c609'


class SamplePrefixOutranksARegisteredRow(unittest.TestCase):
    """A past row registered at a sample's try (dataset 8914, task 8857)
    does not own it: the submission record first, then the sample's
    prefix, then the registered row (_output_owner_names)."""

    def names(self, precreated):
        rows = mock.MagicMock()
        rows.only.return_value = [
            SimpleNamespace(pk=8914, composed_name=PAST_TASK, dataset_name=PAST_TASK,
                            metadata={'source': {'location': SAMPLE_TRY8},
                                      'past_output': {'stage': 'RECO'}}),
            SimpleNamespace(pk=7814, composed_name='past.plain', dataset_name='past.plain',
                            metadata={'source': {'location': PLAIN},
                                      'past_output': {'stage': 'RECO'}})]
        tasks = mock.MagicMock()
        tasks.order_by.return_value.values_list.return_value = [
            (8914, PAST_TASK, PAST_TASK, 'past_output'),
            (7814, 'past.plain', 'past.plain', 'past_output')]
        with mock.patch.object(services.Dataset.objects, 'filter', return_value=rows), \
                mock.patch.object(services.ProdTask.objects, 'filter', return_value=tasks), \
                mock.patch.object(services, 'precreated_output_owners',
                                  return_value=dict(precreated)), \
                mock.patch.object(services, 'production_sample_owners', return_value=OWNERS):
            return services._output_owner_names(CAMPAIGN)

    def test_sample_owns_a_try_a_past_row_is_registered_at(self):
        self.assertEqual(self.names({}), {SAMPLE_TRY8: SAMPLE_TASK, PLAIN: 'past.plain'})

    def test_submission_record_outranks_the_sample(self):
        self.assertEqual(self.names({SAMPLE_TRY8: 'recorded'})[SAMPLE_TRY8], 'recorded')


class ConsolidateMovesSampleOutputsToTheSample(unittest.TestCase):
    """A task left holding a sample's try that no record or row names
    keeps a ref, and the sample holds the entry."""

    def test_holder_of_a_sample_try_keeps_a_ref(self):
        entry = {'did': SAMPLE_TRY9, 'checked_at': '2026-11-26T12:00:00Z'}
        plain = {'did': PLAIN, 'checked_at': '2026-11-26T12:00:00Z'}
        saved = []

        def held(name, outputs):
            t = SimpleNamespace(name=name, overrides={'outputs': outputs})
            t.save = lambda **kw: saved.append(t.name)
            return t
        holder, sample = held(PAST_TASK, [plain, entry]), held(SAMPLE_TASK, [])
        with mock.patch.object(services.ProdTask.objects, 'filter',
                               return_value=[holder, sample]), \
                mock.patch.object(services, '_output_owner_names', return_value={}), \
                mock.patch.object(services, 'production_sample_owners', return_value=OWNERS):
            result = services.consolidate_output_ownership(CAMPAIGN)
        self.assertEqual(holder.overrides['outputs'], [plain])
        self.assertEqual([(r['did'], r['owner']) for r in holder.overrides['output_refs']],
                         [(SAMPLE_TRY9, SAMPLE_TASK)])
        self.assertEqual(sample.overrides['outputs'], [entry])
        self.assertEqual((result['moved_to_refs'], sorted(saved)),
                         (1, sorted([PAST_TASK, SAMPLE_TASK])))


def task(name, filters):
    saved = []
    t = SimpleNamespace(name=name, overrides={'csv_import': {'filters': filters}},
                        dataset=SimpleNamespace(metadata={}, detector_config=CFG))
    t.save = lambda **kw: saved.append(kw)
    return t


def snapshot(*dids):
    return {'fetched_at': '2026-11-26T12:00:00Z',
            'campaigns': {'/RECO/26.07.3': {'datasets': [
                {'did': d, 'length': 0, 'bytes': 0, 'rse_replicas': []} for d in dids]}}}


class MatchGivesSampleOutputsToTheSample(unittest.TestCase):

    def run_match(self, tasks, snap):
        campaign = self.campaign = SimpleNamespace(
            pk=7, name='26.07', data={}, save=lambda **kw: None)
        qs = mock.MagicMock()
        qs.select_related.return_value = tasks
        with mock.patch.object(services.ProdTask.objects, 'filter', return_value=qs), \
                mock.patch.object(services, '_output_owner_names', return_value={}), \
                mock.patch.object(services, 'precreated_output_owners', return_value={}), \
                mock.patch.object(services, 'production_sample_owners', return_value=OWNERS), \
                mock.patch.object(services, 'consolidate_output_ownership', return_value={}):
            services.match_requests_to_rucio_snapshot(snap, campaign=campaign)
        return {t.name: t.overrides for t in tasks}

    def test_sample_tries_go_to_the_sample_and_not_to_a_task_of_the_same_physics(self):
        gun = {'physics': 'SINGLE', 'species': 'neutron', 'energy': '5GeV',
               'beam': '', 'q2': '', 'detector': CFG}
        bystander = task(f'group.EIC.26.02.0.{CFG}.p1107.e37.s0.r0.130to177deg', gun)
        sample = task(SAMPLE_TASK, {})
        out = self.run_match([bystander, sample], snapshot(SAMPLE_TRY8, SAMPLE_TRY9, PLAIN))

        # The filters still match the plain dataset, so the bystander is a
        # task the filters would have handed the sample's tries to.
        self.assertEqual([o['did'] for o in out[bystander.name]['outputs']], [PLAIN])
        self.assertEqual(out[bystander.name]['output_refs'], [])
        self.assertEqual(sorted(o['did'] for o in out[SAMPLE_TASK]['outputs']),
                         sorted([SAMPLE_TRY8, SAMPLE_TRY9]))


    def test_test_sample_tries_go_to_no_task_and_are_not_unmatched(self):
        # Marked as a test, the sample is no task of the campaign: its
        # tries still go to no task of the same physics, and are owned,
        # so they are not listed as unmatched output either.
        gun = {'physics': 'SINGLE', 'species': 'neutron', 'energy': '5GeV',
               'beam': '', 'q2': '', 'detector': CFG}
        bystander = task(f'group.EIC.26.02.0.{CFG}.p1107.e37.s0.r0.130to177deg', gun)
        stray = did('SINGLE/pion/5GeV/3to50deg')
        out = self.run_match([bystander], snapshot(SAMPLE_TRY8, SAMPLE_TRY9, PLAIN, stray))
        self.assertEqual([o['did'] for o in out[bystander.name]['outputs']], [PLAIN])
        self.assertEqual(out[bystander.name]['output_refs'], [])
        self.assertEqual([u['did'] for u in self.campaign.data['rucio_unmatched']], [stray])


class ReconcileGivesSampleOutputsToTheSample(unittest.TestCase):
    """An unowned try of a sample (cES000002/try8 became past output
    group.EIC.26.07.3.epic_craterlake.p1107.e52.s11.r11, task 8857) is
    attached to the sample task, and no past-output row is created."""

    def test_unowned_sample_try_attaches_to_the_sample(self):
        from pcs import reconcile
        sample_task = SimpleNamespace(name=SAMPLE_TASK)
        campaign = SimpleNamespace(name='26.07')
        task_qs = mock.MagicMock()
        task_qs.order_by.return_value.first.return_value = sample_task
        empty = mock.MagicMock()
        empty.__iter__.return_value = iter([])
        empty.select_related.return_value.order_by.return_value.distinct.return_value = []
        upserts = []
        with mock.patch.object(reconcile.Campaign.objects, 'get', return_value=campaign), \
                mock.patch.object(reconcile.ProdTask.objects, 'filter', return_value=task_qs), \
                mock.patch.object(reconcile.Dataset.objects, 'filter', return_value=empty), \
                mock.patch.object(reconcile.Dataset.objects, 'get_or_create') as create_row, \
                mock.patch.object(reconcile.ProdTask.objects, 'create') as create_task, \
                mock.patch.object(reconcile, 'group_editions', return_value={}), \
                mock.patch.object(reconcile, '_upsert_task_output',
                                  side_effect=lambda task, entry: upserts.append((task.name, entry['did']))), \
                mock.patch.object(services, 'load_rucio_snapshot', return_value=snapshot(SAMPLE_TRY8)), \
                mock.patch.object(services, '_ensure_csvimport_anchors', return_value=(None,) * 6), \
                mock.patch.object(services, 'precreated_output_owners', return_value={}), \
                mock.patch.object(services, 'production_sample_owners', return_value=OWNERS), \
                mock.patch.object(services, 'consolidate_output_ownership', return_value={}), \
                mock.patch('monitor_app.epicprod_logging.log_epicprod_action'), \
                mock.patch('monitor_app.models.PersistentState.get_state', return_value={}), \
                mock.patch('monitor_app.models.PersistentState.update_state'):
            result = reconcile.reconcile_campaign_from_rucio('26.07')
        self.assertEqual(upserts, [(SAMPLE_TASK, SAMPLE_TRY8)])
        create_row.assert_not_called()
        create_task.assert_not_called()
        self.assertEqual((result.get('attached'), result.get('created')), (1, 0))


class ReconcileKeepsEveryOutputOfOneTask(unittest.TestCase):
    """A sample with a submission record for one try and none for
    another receives both: the two are attached through one instance of
    the task, so the second save does not write over the first."""

    def test_recorded_and_prefix_only_tries_are_both_kept(self):
        from pcs import reconcile
        stored = {'overrides': {}}

        def load(**lookup):
            # Each query is a fresh read of the row, as from the database.
            t = SimpleNamespace(name=SAMPLE_TASK, overrides=dict(stored['overrides']))
            t.save = lambda **kw: stored.update(overrides=dict(t.overrides))
            qs = mock.MagicMock()
            qs.order_by.return_value.first.return_value = t
            return qs
        empty = mock.MagicMock()
        empty.__iter__.return_value = iter([])
        empty.select_related.return_value.order_by.return_value.distinct.return_value = []
        with mock.patch.object(reconcile.Campaign.objects, 'get',
                               return_value=SimpleNamespace(name='26.07')), \
                mock.patch.object(reconcile.ProdTask.objects, 'filter', side_effect=load), \
                mock.patch.object(reconcile.Dataset.objects, 'filter', return_value=empty), \
                mock.patch.object(reconcile, 'group_editions', return_value={}), \
                mock.patch.object(services, 'load_rucio_snapshot',
                                  return_value=snapshot(SAMPLE_TRY8, SAMPLE_TRY9)), \
                mock.patch.object(services, '_ensure_csvimport_anchors', return_value=(None,) * 6), \
                mock.patch.object(services, 'precreated_output_owners',
                                  return_value={SAMPLE_TRY9: SAMPLE_TASK}), \
                mock.patch.object(services, 'production_sample_owners', return_value=OWNERS), \
                mock.patch.object(services, 'consolidate_output_ownership', return_value={}), \
                mock.patch('monitor_app.epicprod_logging.log_epicprod_action'), \
                mock.patch('monitor_app.models.PersistentState.get_state', return_value={}), \
                mock.patch('monitor_app.models.PersistentState.update_state'):
            reconcile.reconcile_campaign_from_rucio('26.07')
        self.assertEqual(sorted(o['did'] for o in stored['overrides']['outputs']),
                         sorted([SAMPLE_TRY8, SAMPLE_TRY9]))


if __name__ == '__main__':
    unittest.main()
