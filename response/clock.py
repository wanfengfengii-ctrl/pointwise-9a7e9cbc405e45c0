from dataclasses import dataclass
from pulse_device import PulseUnconfirmed
from response.calendar import ResponseActual, read_progress
from response.play import consume_lead_signal, execute_response_beat
from score.beats import require_beat
from score.stations import Conflict, transaction


@dataclass(frozen=True)
class AdvanceResult:
    status: str
    closed_beat: int
    actions: tuple[ResponseActual, ...]


def read_clock(connection, session_id, station_id) -> int:
    return read_progress(connection, session_id, station_id)


def advance_clock(connection, session_id, station_id, target, signals_for_beat,
                  device) -> AdvanceResult:
    target = require_beat(target)
    with transaction(connection):
        previous = read_clock(connection, session_id, station_id)
        if target < previous:
            raise Conflict('clock cannot move backwards')
        actions = []
        closed = previous
        for beat in range(previous + 1, target + 1):
            for signal in signals_for_beat(beat):
                consume_lead_signal(connection, signal, beat=beat)
            try:
                action = execute_response_beat(connection, session_id, station_id, beat, device)
            except PulseUnconfirmed:
                # The device call ended without an outcome; this beat stays open and the
                # pending precondition is already persisted for reconciliation on retry.
                return AdvanceResult('pending', closed, tuple(actions))
            if action is not None:
                actions.append(action)
            connection.execute('UPDATE response_sessions SET closed_beat = ? WHERE session_id = ?',
                               (beat, session_id))
            closed = beat
        return AdvanceResult('closed', target, tuple(actions))
