"""Synchronous simulator for a count-only pulse device."""
from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3

from score.beats import MAX_BEAT, require_beat
from score.stations import require_id, transaction


class PulseUnconfirmed(RuntimeError):
    """The call has ended without a report of whether it pulsed."""


def _open(path):
    return closing(sqlite3.connect(path, isolation_level=None))


@contextmanager
def _meter(root):
    with _open(Path(root) / 'pulse-meter.sqlite3') as connection:
        connection.execute('''
            CREATE TABLE IF NOT EXISTS counter (
                station_id TEXT PRIMARY KEY NOT NULL,
                total INTEGER NOT NULL CHECK (total >= 0)
            )
        ''')
        yield connection


@contextmanager
def _controls(root):
    with _open(Path(root) / 'pulse-fixture.sqlite3') as connection:
        connection.execute('''
            CREATE TABLE IF NOT EXISTS faults (
                station_id TEXT PRIMARY KEY NOT NULL,
                phase TEXT NOT NULL CHECK (phase IN ('before', 'after'))
            )
        ''')
        yield connection


def arm_next(root, station_id, phase):
    """Fixture control. Arm one call from any process using this device."""
    require_id(station_id, 'station_id')
    if phase not in ('before', 'after'):
        raise ValueError('phase must be before or after')
    with _controls(root) as connection, transaction(connection):
        connection.execute('''
            INSERT INTO faults VALUES (?, ?)
            ON CONFLICT(station_id) DO UPDATE SET phase = excluded.phase
        ''', (station_id, phase))


def _take_fault(root, station_id):
    with _controls(root) as connection, transaction(connection):
        row = connection.execute('SELECT phase FROM faults WHERE station_id = ?', (station_id,)).fetchone()
        if row is None:
            return None
        connection.execute('DELETE FROM faults WHERE station_id = ?', (station_id,))
        return row[0]


def _count(connection, station_id):
    row = connection.execute('SELECT total FROM counter WHERE station_id = ?', (station_id,)).fetchone()
    return 0 if row is None else row[0]


class PulseDevice:
    def __init__(self, root):
        self.root = Path(root)

    def count(self, station_id):
        require_id(station_id, 'station_id')
        with _meter(self.root) as connection:
            return _count(connection, station_id)

    def try_pulse(self, station_id, expected):
        require_id(station_id, 'station_id')
        require_beat(expected)
        phase = _take_fault(self.root, station_id)
        if phase == 'before':
            raise PulseUnconfirmed('pulse call ended without an outcome')
        with _meter(self.root) as connection, transaction(connection):
            if _count(connection, station_id) != expected:
                return False
            if expected == MAX_BEAT:
                raise OverflowError('device counter exhausted')
            connection.execute('''
                INSERT INTO counter VALUES (?, ?)
                ON CONFLICT(station_id) DO UPDATE SET total = excluded.total
            ''', (station_id, expected + 1))
        if phase == 'after':
            raise PulseUnconfirmed('pulse call ended without an outcome')
        return True
