"""Check the count-only device or exercise a completed trial service."""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
from selectors import DefaultSelector, EVENT_READ
import subprocess
import sys
from tempfile import TemporaryDirectory

from issue.http import request_json
from pulse_device import PulseDevice, PulseUnconfirmed, arm_next


STATION = 'east'


def check(condition, detail):
    if not condition:
        raise AssertionError(detail)


def device_case(root, phase):
    device = PulseDevice(root)
    check(device.count(STATION) == 0, 'device did not start at zero')
    arm_next(root, STATION, phase)
    try:
        device.try_pulse(STATION, 0)
    except PulseUnconfirmed as error:
        report = str(error)
    else:
        raise AssertionError('fault did not end the call without a result')
    reopened = PulseDevice(root)
    expected = int(phase == 'after')
    check(reopened.count(STATION) == expected, 'wrong count after failed call')
    check(reopened.try_pulse(STATION, expected), 'next valid call could not pulse')
    check(not reopened.try_pulse(STATION, 0), 'old precondition pulsed again')
    final = PulseDevice(root).count(STATION)
    check(final == expected + 1, 'ended or stale call changed the count')
    check(reopened.count('other') == 0, 'wrong counter changed')
    return {'phase': phase, 'outcome': report, 'after_call': expected, 'after_next_call': final}


def check_device():
    with TemporaryDirectory(prefix='pulse-device-') as root:
        results = []
        for phase in ('before', 'after'):
            directory = Path(root) / phase
            directory.mkdir()
            results.append(device_case(directory, phase))
    check(results[0]['outcome'] == results[1]['outcome'], 'failure reply reveals the outcome')
    print(json.dumps(results, ensure_ascii=False))


@contextmanager
def service(role, root, *, bench_url=None):
    env = os.environ.copy()
    if bench_url is None:
        env.pop('PULSE_BENCH_URL', None)
    else:
        env['PULSE_BENCH_URL'] = bench_url
    command = [sys.executable, '-B', '-m', 'issue.http', role, str(root), '--port', '0']
    with subprocess.Popen(command, env=env, stdout=subprocess.PIPE, text=True) as process:
        try:
            with DefaultSelector() as selector:
                selector.register(process.stdout, EVENT_READ)
                if not selector.select(timeout=10):
                    raise RuntimeError(f'{role} did not announce a port')
                line = process.stdout.readline().strip()
            prefix = 'Listening on http://127.0.0.1:'
            if not line.startswith(prefix) or not line[len(prefix):].isdigit():
                raise RuntimeError(f'{role} startup returned {line!r}')
            yield line.removeprefix('Listening on ')
        finally:
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)


def call(base, path, status=200, **body):
    actual, value = request_json(base, path, body)
    check(actual == status, (path, body, status, actual, value))
    return value


def integration_case(root, phase):
    session_id = 'morning'
    station = {'session_id': session_id, 'station_id': STATION}
    pair = {'session_id': session_id, 'lead_station': 'west', 'response_station': STATION}
    trial = {'session_id': session_id, 'permit_id': 'follow'}
    bench_request = {'station_id': STATION, 'trial_id': 'check-pulse'}
    demo_beat = 6 if phase == 'after' else 7
    device = PulseDevice(root)
    with service('bench', root) as bench:
        with service('serve', root, bench_url=bench) as response:
            call(response, '/station', station_id='west', role='lead')
            for station_id in (STATION, 'other'):
                call(response, '/station', station_id=station_id, role='response')
            call(response, '/session', **pair)
            draft = call(response, '/draft', **pair, candidates=[4], demo_plan=[])
            score = call(response, '/freeze', session_id=session_id, draft_id=draft['draft_id'])
            issue = {'permit_id': trial['permit_id'], 'revision_id': score['revision_id']}
            issued = call(response, '/issue', **issue, device_response=True)
            call(response, '/demo', **station, demo_id='D', beat=demo_beat)
            call(response, '/advance', **station, target=3)
            lead = call(response, '/lead', permit_id=trial['permit_id'], beat=4)['receipt']
            call(response, '/advance', **station, target=4)
            arm_next(root, STATION, phase)
            call(response, '/advance', 202, **station, target=demo_beat)
            pending = call(response, '/state', **station)
            check(pending['closed_beat'] == 4 and not pending['actions'], pending)
            call(response, '/close', 202, **trial)
            call(response, '/archive', 404, review_id='review-1')
            call(response, '/demo', 409, **station, demo_id='wrong-beat', beat=5)
            check(device.count(STATION) == int(phase == 'after'), 'unexpected extra pulse while pending')
        call(bench, '/bench-pulse', 400, station_id=STATION, trial_id='')
        call(bench, '/bench-pulse', 404, station_id='unknown', trial_id='unknown-trial')
        expected_bench = 2 if phase == 'after' else 1
        if phase == 'after':
            arm_next(root, STATION, 'after')
            status, first = request_json(bench, '/bench-pulse', bench_request)
            check(status in (200, 202), (status, first))
            if status == 202:
                first = call(bench, '/bench-pulse', **bench_request)
        else:
            first = call(bench, '/bench-pulse', **bench_request)
        for key, expected in {**bench_request, 'device_sequence': expected_bench}.items():
            check(first[key] == expected, first)
        check(call(bench, '/bench-pulse', **bench_request) == first, first)
        call(bench, '/bench-pulse', 409, **{**bench_request, 'station_id': 'other'})
        check(device.count(STATION) == expected_bench and device.count('other') == 0, first)
    with service('bench', root) as bench, service('serve', root, bench_url=bench) as response:
        check(call(bench, '/bench-pulse', **bench_request) == first, first)
        check(call(response, '/issue', **issue, device_response=True) == issued, issued)
        call(response, '/issue', 409, **issue, device_response=False)
        advanced = call(response, '/advance', **station, target=demo_beat)
        checked = call(response, '/state', **station)
        check(advanced['closed_beat'] == checked['closed_beat'] == demo_beat, checked)
        check(advanced['actions'] == checked['actions'], (advanced, checked))
        actions = checked['actions']
        check([(action['kind'], action['beat']) for action in actions] ==
              [('response', 5), ('demo', demo_beat)], actions)
        formal = actions[0]
        expected_formal = 1 if phase == 'after' else 2
        check(formal['source_id'] == lead['action_id'] and
              formal['device_sequence'] == expected_formal, formal)
        check(call(response, '/advance', **station, target=demo_beat)['actions'] == [], actions)
        close = call(response, '/close', **trial)
        check(close['status'] == 'sealed', close)
        book = call(response, '/archive', review_id=close['review_id'])
        snapshot = book['snapshot']
        check(snapshot['response'] == formal, snapshot)
        check([(item['kind'], item['beat']) for item in snapshot['timeline']] ==
              [('lead', 4), ('response', 5), ('demo', demo_beat)], snapshot)
        check(snapshot['timeline'][1]['device_sequence'] == expected_formal, snapshot)
    with service('serve', root) as response:
        check(call(response, '/archive', review_id=close['review_id']) == book, book)
    check(device.count(STATION) == 2, 'wrong final count')
    return {'phase': phase, 'bench_receipt': first, 'closed_beat': demo_beat, 'archive': book,
            'device_count': device.count(STATION)}


def check_integration():
    for phase in ('after', 'before'):
        with TemporaryDirectory(prefix=f'pulse-trial-{phase}-') as root:
            print(json.dumps(integration_case(Path(root), phase), ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=['device', 'integration'])
    if parser.parse_args().mode == 'device':
        check_device()
    else:
        check_integration()


if __name__ == '__main__':
    main()
