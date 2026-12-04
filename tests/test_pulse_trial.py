from http.server import HTTPServer
from threading import Thread

from issue.http import build_bench_handler, request_json
from pulse_device import PulseDevice, arm_next
from tests.support import WorkshopCase


class PulseTrialTests(WorkshopCase):
    def setUp(self):
        super().setUp()
        self.device = PulseDevice(self.root)

    def bench_server(self):
        server = HTTPServer(('127.0.0.1', 0), build_bench_handler(self.workspace, quiet=True))
        worker = Thread(target=server.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f'http://127.0.0.1:{server.server_port}'

    def bench(self, base, status=200, **body):
        observed, value = request_json(base, '/bench-pulse', body)
        self.assertEqual(observed, status, (body, value))
        return value

    def issue_trial(self, revision, *, permit='follow', flag=True, status=200):
        return self.call('/issue', status=status, permit_id=permit, revision_id=revision,
                         device_response=flag)

    def _prepared_trial(self, candidates=(4,)):
        revision = self.prepare(candidates)
        self.issue_trial(revision)
        self.advance(3)
        self.lead(4)
        self.advance(4)
        return revision


class IssueOptionTests(PulseTrialTests):
    def test_device_response_flag_round_trips_and_defaults_off(self):
        revision = self.prepare()
        ordinary = self.issue(revision)
        self.assertFalse(ordinary['permit']['device_response'])
        lookup = self.call('/lookup', permit_id='follow')
        self.assertFalse(lookup['permit']['device_response'])
        # A second, independent session exercises the trial option end to end.
        self.call('/session', session_id='afternoon', lead_station='west',
                 response_station='east')
        draft = self.call('/draft', session_id='afternoon', lead_station='west',
                          response_station='east', candidates=[12], demo_plan=[])
        other = self.call('/freeze', session_id='afternoon', draft_id=draft['draft_id'])
        self.issue_trial(other['revision_id'], permit='trial', flag=True)
        self.assertTrue(self.call('/lookup', permit_id='trial')['permit']['device_response'])

    def test_changing_device_response_is_conflict(self):
        revision = self.prepare()
        original = self.issue_trial(revision)
        self.issue_trial(revision, flag=False, status=409)
        self.assertEqual(self.issue_trial(revision), original)

    def test_device_response_must_be_boolean(self):
        revision = self.prepare()
        self.call('/issue', status=400, permit_id='follow', revision_id=revision,
                  device_response='yes')


class BenchPulseTests(PulseTrialTests):
    def test_trial_receipt_reclaim_and_conflicts(self):
        self.call('/station', station_id='other', role='response')
        base = self.bench_server()
        first = self.bench(base, station_id='east', trial_id='t-1')
        self.assertEqual(first, {'station_id': 'east', 'trial_id': 't-1', 'device_sequence': 1})
        self.assertEqual(self.bench(base, station_id='east', trial_id='t-1'), first)
        self.bench(base, status=409, station_id='other', trial_id='t-1')
        self.assertEqual(self.device.count('east'), 1)
        self.assertEqual(self.device.count('other'), 0)

    def test_bench_error_codes(self):
        base = self.bench_server()
        self.bench(base, status=400, station_id='east', trial_id='')
        self.bench(base, status=400, station_id='east', trial_id=7)
        self.bench(base, status=404, station_id='ghost', trial_id='t-9')

    def test_trial_unconfirmed_then_reclaimed_with_same_request(self):
        base = self.bench_server()
        arm_next(self.root, 'east', 'after')
        status, pending = request_json(base, '/bench-pulse',
                                       {'station_id': 'east', 'trial_id': 't-2'})
        self.assertIn(status, (200, 202))
        if status == 202:
            receipt = self.bench(base, station_id='east', trial_id='t-2')
        else:
            receipt = pending
        self.assertEqual(receipt['device_sequence'], 1)
        # Reopening the bench process must hand back the same original receipt.
        self.reopen()
        base = self.bench_server()
        self.assertEqual(self.bench(base, station_id='east', trial_id='t-2'), receipt)

    def test_bench_trial_is_not_in_field_book(self):
        base = self.bench_server()
        self.bench(base, station_id='east', trial_id='off-book')
        self.assertEqual(self.state()['actions'], [])


class PendingResponseTests(PulseTrialTests):
    def _advance_pending(self, phase, target):
        arm_next(self.root, 'east', phase)
        status, value = request_json(self.base, '/advance',
                                     {**self.station, 'target': target})
        self.assertEqual(status, 202, value)
        self.assertEqual(value['status'], 'pending')
        return value

    def test_after_fault_keeps_beat_open_and_blocks_demo_and_close(self):
        self._prepared_trial()
        self._advance_pending('after', 6)
        state = self.state()
        self.assertEqual(state['closed_beat'], 4)
        self.assertEqual(state['actions'], [])
        self.assertEqual(self.device.count('east'), 1)
        self.demo(5, status=409, demo_id='take-beat')
        self.close(status=202)
        self.call('/archive', status=404, review_id='review-1')

    def test_before_fault_can_reconcile_and_pulse_on_retry(self):
        self._prepared_trial()
        self._advance_pending('before', 6)
        self.assertEqual(self.device.count('east'), 0)
        advanced = self.advance(6)
        self.assertEqual(advanced['status'], 'closed')
        (action,) = advanced['actions']
        self.assertEqual((action['kind'], action['beat'], action['device_sequence']),
                         ('response', 5, 1))
        self.assertEqual(self.device.count('east'), 1)

    def test_signal_link_down_stays_at_503_without_pulsing(self):
        self._prepared_trial()
        self.call('/fixture/links', signal=False)
        self.advance(6, status=503)
        self.assertEqual(self.device.count('east'), 0)
        self.assertEqual(self.state()['closed_beat'], 4)
        # Field queries and close must never drive the device.
        self.close(status=202)
        self.assertEqual(self.device.count('east'), 0)
        self.call('/fixture/links', signal=True)
        self.assertEqual(self.advance(6)['actions'][0]['device_sequence'], 1)
        self.assertEqual(self.device.count('east'), 1)

    def test_after_fault_reconciles_original_pulse_without_a_new_one(self):
        self._prepared_trial()
        self._advance_pending('after', 6)
        advanced = self.advance(6)
        (action,) = advanced['actions']
        self.assertEqual(action['device_sequence'], 1)
        # Reconciliation must not pulse again: the meter stays where it was.
        self.assertEqual(self.device.count('east'), 1)
        self.assertEqual(self.advance(6)['actions'], [])

    def test_archive_carries_device_sequence_but_ordinary_actions_do_not(self):
        self._prepared_trial()
        self.advance(6)
        book = self.call('/archive', review_id=self.close()['review_id'])
        snapshot = book['snapshot']
        self.assertEqual(snapshot['response']['device_sequence'], 1)
        response_entry = next(item for item in snapshot['timeline'] if item['kind'] == 'response')
        self.assertEqual(response_entry['device_sequence'], 1)
        lead_entry = next(item for item in snapshot['timeline'] if item['kind'] == 'lead')
        self.assertIsNone(lead_entry['device_sequence'])

    def test_ordinary_session_archive_has_no_device_sequence(self):
        self.issue(self.prepare())
        self.advance(6)
        self.lead(7)
        response = self.advance(9)['actions'][0]
        self.assertIsNone(response['device_sequence'])
        book = self.call('/archive', review_id=self.close()['review_id'])
        self.assertIsNone(book['snapshot']['response']['device_sequence'])


class SharedMeterReconciliationTests(PulseTrialTests):
    def test_bench_pulse_between_fault_and_reopen_assigns_distinct_sequences(self):
        # After-phase fault: the formal response already produced sequence 1, then the
        # bench trial takes sequence 2. Reopening must book sequence 1 for the response.
        self._prepared_trial()
        self.demo(7, demo_id='D')
        arm_next(self.root, 'east', 'after')
        status, _ = request_json(self.base, '/advance', {**self.station, 'target': 7})
        self.assertEqual(status, 202)
        base = self.bench_server()
        arm_next(self.root, 'east', 'after')
        status, first = request_json(base, '/bench-pulse',
                                     {'station_id': 'east', 'trial_id': 'check'})
        if status == 202:
            first = self.bench(base, station_id='east', trial_id='check')
        self.assertEqual(first['device_sequence'], 2)
        self.reopen()
        advanced = self.advance(7)
        formal = next(action for action in advanced['actions'] if action['kind'] == 'response')
        self.assertEqual(formal['device_sequence'], 1)
        self.assertEqual(self.device.count('east'), 2)
        self.close()

    def test_bench_pulse_proves_formal_call_did_not_pulse_before_phase(self):
        # Before-phase fault: the bench trial owns sequence 1, so the formal response is
        # confirmed unpulsed and its continuation pulse takes sequence 2.
        self._prepared_trial()
        self.demo(7, demo_id='D')
        arm_next(self.root, 'east', 'before')
        status, _ = request_json(self.base, '/advance', {**self.station, 'target': 7})
        self.assertEqual(status, 202)
        base = self.bench_server()
        first = self.bench(base, station_id='east', trial_id='check')
        self.assertEqual(first['device_sequence'], 1)
        self.reopen()
        advanced = self.advance(7)
        formal = next(action for action in advanced['actions'] if action['kind'] == 'response')
        self.assertEqual(formal['device_sequence'], 2)
        self.assertEqual(self.device.count('east'), 2)
        self.close()
