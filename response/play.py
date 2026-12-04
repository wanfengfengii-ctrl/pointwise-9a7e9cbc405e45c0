from lead.signals import LeadSignal
from pulse_device import PulseDevice, PulseUnconfirmed
from response.admission import (
    ResponseCommitment, load_commitment, mark_pulse_pending, record_commitment_progress,
)
from response.calendar import ResponseActual, append_actual, demo_at, read_progress
from score.beats import require_beat, response_window
from score.stations import Conflict, require_id


def _bench_owns_meter_step(connection, station_id, expected) -> bool:
    """Whether the meter step right after ``expected`` belongs to a bench trial.

    The meter is count-only and is shared with bench trials. A higher count therefore
    does not prove that the ended formal call pulsed; only a bench record claiming that
    exact precondition identifies the pulse as a trial rather than this response.
    """
    row = connection.execute(
        'SELECT 1 FROM bench_trials WHERE station_id = ? AND expected = ? LIMIT 1',
        (station_id, expected),
    ).fetchone()
    return row is not None


def _settle_pending_pulse(connection, commitment: ResponseCommitment, beat, device: PulseDevice):
    """Reconcile an unconfirmed device call against the count-only meter."""
    expected = commitment.pulse_expected
    station_id = commitment.response_station
    count = device.count(station_id)
    bench_took_step = count > expected and _bench_owns_meter_step(connection, station_id, expected)
    if count == expected or bench_took_step:
        # The meter either never moved, or moved only because a bench trial (a separate
        # business number) claimed this precondition. Either way the formal call did not
        # pulse; continue by pulsing now, with the meter as the precondition authority.
        current = device.count(station_id)
        try:
            pulsed = device.try_pulse(station_id, current)
        except PulseUnconfirmed:
            # The retry also ended without an outcome; remember the new precondition so
            # the next attempt reconciles against the right count.
            mark_pulse_pending(connection, commitment, current)
            raise
        if not pulsed:
            raise Conflict('pulse device precondition changed')
        sequence = device.count(station_id)
    elif count > expected:
        # The meter advanced without a bench holder: the ended formal call itself pulsed.
        # Its device sequence is the step produced by its precondition.
        sequence = expected + 1
    else:
        raise Conflict('pulse device count is inconsistent with the pending call')
    actual = append_actual(connection, commitment.session_id, station_id, beat,
                           'response', commitment.lead_action_id, commitment.permit_id,
                           device_sequence=sequence)
    record_commitment_progress(connection, commitment, lead_action_id=commitment.lead_action_id,
                               lead_beat=commitment.lead_beat, response_beat=beat)
    return actual


def consume_lead_signal(connection, signal: LeadSignal, *, beat: int) -> str:
    require_beat(signal.beat)
    require_id(signal.action_id, 'action_id')
    commitment = load_commitment(connection, signal.session_id)
    if commitment is None or (
        commitment.permit_id, commitment.lead_station, commitment.response_station, commitment.fingerprint
    ) != (signal.permit_id, signal.lead_station, signal.response_station, signal.fingerprint):
        raise Conflict('signal does not identify a local permit')
    if signal.beat not in commitment.candidates:
        raise Conflict('signal beat is outside the local permit')
    if commitment.lead_action_id is not None:
        if (signal.action_id, signal.beat) != (commitment.lead_action_id, commitment.lead_beat):
            raise Conflict('signal disagrees with the original actual lead')
        return 'duplicate'
    closed = read_progress(connection, signal.session_id, signal.response_station)
    if signal.beat != beat or signal.beat != closed + 1:
        raise Conflict('signal must arrive at the opening of its beat')
    record_commitment_progress(connection, commitment, lead_action_id=signal.action_id,
                               lead_beat=signal.beat, response_beat=None)
    return 'delivered'


def execute_response_beat(connection, session_id, station_id, beat,
                          device: PulseDevice) -> ResponseActual | None:
    booking = demo_at(connection, session_id, station_id, beat)
    if booking is not None:
        return append_actual(connection, session_id, station_id, beat, 'demo', booking.demo_id)
    commitment = load_commitment(connection, session_id)
    if commitment is None or commitment.lead_beat is None or commitment.response_beat is not None:
        return None
    if beat not in response_window(commitment.lead_beat):
        return None
    if commitment.pulse_expected is not None:
        return _settle_pending_pulse(connection, commitment, beat, device)
    if not commitment.device_response:
        actual = append_actual(connection, session_id, station_id, beat, 'response',
                               commitment.lead_action_id, commitment.permit_id)
        record_commitment_progress(connection, commitment, lead_action_id=commitment.lead_action_id,
                                   lead_beat=commitment.lead_beat, response_beat=beat)
        return actual
    expected = device.count(station_id)
    mark_pulse_pending(connection, commitment, expected)
    try:
        pulsed = device.try_pulse(station_id, expected)
    except PulseUnconfirmed:
        # The precondition stays recorded; the beat remains open for reconciliation.
        raise
    if not pulsed:
        # Another holder advanced the shared meter; reconcile against the new count.
        return _settle_pending_pulse(connection, commitment, beat, device)
    actual = append_actual(connection, session_id, station_id, beat, 'response',
                           commitment.lead_action_id, commitment.permit_id,
                           device_sequence=device.count(station_id))
    record_commitment_progress(connection, commitment, lead_action_id=commitment.lead_action_id,
                               lead_beat=commitment.lead_beat, response_beat=beat)
    return actual
