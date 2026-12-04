"""Bench-side trial pulses against the shared count-only device."""
from dataclasses import dataclass

from pulse_device import PulseDevice, PulseUnconfirmed
from score.stations import Conflict, get_station, require_id, transaction


@dataclass(frozen=True)
class BenchResult:
    status: str
    station_id: str | None = None
    trial_id: str | None = None
    device_sequence: int | None = None
    reason: str | None = None


def init_schema(connection):
    connection.execute('''
        CREATE TABLE IF NOT EXISTS bench_trials (
            trial_id TEXT PRIMARY KEY NOT NULL,
            station_id TEXT NOT NULL,
            expected INTEGER NOT NULL,
            device_sequence INTEGER,
            CHECK (device_sequence IS NULL OR device_sequence > expected)
        )
    ''')


def _load_trial(connection, trial_id):
    return connection.execute('SELECT * FROM bench_trials WHERE trial_id = ?',
                              (trial_id,)).fetchone()


def _finish(connection, trial_id, station_id, sequence) -> BenchResult:
    connection.execute('UPDATE bench_trials SET device_sequence = ? WHERE trial_id = ?',
                       (sequence, trial_id))
    return BenchResult('closed', station_id, trial_id, sequence)


def _reconcile(connection, device, station_id, trial_id, expected) -> BenchResult:
    """Settle a call whose outcome is unknown against the count-only meter."""
    count = device.count(station_id)
    if count == expected:
        # The meter never moved; the ended call did not pulse. Continue now.
        try:
            pulsed = device.try_pulse(station_id, expected)
        except PulseUnconfirmed:
            return BenchResult('pending', station_id, trial_id, reason='pulse_unconfirmed')
        if not pulsed:
            raise Conflict('pulse device precondition changed')
        return _finish(connection, trial_id, station_id, device.count(station_id))
    if count > expected:
        # The meter advanced past the precondition. Whether that step was this trial's
        # own pulse or a shared holder's (e.g. a formal response), this trial's device
        # sequence is the step produced by its precondition.
        return _finish(connection, trial_id, station_id, expected + 1)
    raise Conflict('pulse device count is inconsistent with the pending trial')


def bench_pulse(coordinator, response, workspace_root, station_id, trial_id) -> BenchResult:
    require_id(station_id, 'station_id')
    require_id(trial_id, 'trial_id')
    with transaction(coordinator, write=False):
        get_station(coordinator, station_id)
    with transaction(response):
        device = PulseDevice(workspace_root)
        existing = _load_trial(response, trial_id)
        if existing is not None:
            if existing['station_id'] != station_id:
                raise Conflict('trial id already identifies another station')
            if existing['device_sequence'] is not None:
                # Idempotent reclaim of the original receipt.
                return BenchResult('closed', station_id, trial_id, existing['device_sequence'])
            return _reconcile(response, device, station_id, trial_id, existing['expected'])
        expected = device.count(station_id)
        response.execute('''
            INSERT INTO bench_trials (trial_id, station_id, expected) VALUES (?, ?, ?)
        ''', (trial_id, station_id, expected))
        try:
            pulsed = device.try_pulse(station_id, expected)
        except PulseUnconfirmed:
            return BenchResult('pending', station_id, trial_id, reason='pulse_unconfirmed')
        if not pulsed:
            # Another holder advanced the shared meter first; reconcile against it.
            return _reconcile(response, device, station_id, trial_id, expected)
        return _finish(response, trial_id, station_id, device.count(station_id))
