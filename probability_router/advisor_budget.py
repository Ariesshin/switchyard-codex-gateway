"""Durable advisor accounting; the local model owns consultation decisions.

The ledger provides request correlation and historical cost estimates only.
No fixed request cadence, hourly attempt cap, or USD cap gates a consultation.
Legacy constructor fields remain accepted so old state/config can be read.
"""
import json
import os
import tempfile
import threading
import time
from pathlib import Path

INPUT_CEILING = 20.0       # assumed USD / 1M input for admission only
OUTPUT_CEILING = 75.0      # assumed USD / 1M output incl. reasoning


def reserve_usd(messages, output_tokens):
    # UTF-8 bytes upper-bound text tokens conservatively, plus envelope slack.
    text_bytes = sum(len(m['content'].encode()) for m in messages) + 1024
    return round((text_bytes * INPUT_CEILING + output_tokens * OUTPUT_CEILING) / 1e6, 6)


class AdvisorGate:
    def __init__(self, path=None, every=7, hourly_calls=12, hourly_usd=3.0, now=time.time):
        self.path = Path(path) if path else None
        self.every, self.hourly_calls, self.hourly_usd, self.now = every, hourly_calls, hourly_usd, now
        self.lock = threading.Lock()
        self.state = {'requests': 0, 'last_consult': -every, 'attempts': []}
        if self.path and self.path.exists():
            self.state = json.loads(self.path.read_text())
            if not isinstance(self.state.get('attempts'), list):
                raise ValueError('Invalid advisor ledger')

    def _save(self):
        if not self.path:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode='w', dir=self.path.parent, delete=False) as out:
            try:
                json.dump(self.state, out, allow_nan=False)
                out.flush()
                os.fsync(out.fileno())
                os.replace(out.name, self.path)
            finally:
                Path(out.name).unlink(missing_ok=True)

    def request(self):
        with self.lock:
            self.state['requests'] += 1
            self._save()
            return self.state['requests']

    def consult(self, request_no, force=False):
        with self.lock:
            self.state['last_consult'] = request_no
            self._save()
            return True

    def reserve(self, candidate, usd, charge_usd=None):
        """Record one estimate, optionally adjusted for a prepaid candidate."""
        charge = usd if charge_usd is None else charge_usd
        with self.lock:
            now = self.now()
            self.state['attempts'] = [a for a in self.state['attempts'] if now - a['at'] < 3600]
            # Keep only a rolling hour of metadata. This is not a throttle.
            attempt = {'at': now, 'candidate': candidate, 'ceiling_usd': usd, 'charge_usd': charge}
            self.state['attempts'].append(attempt)
            self._save()  # No successful save -> no upstream call.
            return attempt, None

    def snapshot(self):
        with self.lock:
            attempts = [a for a in self.state['attempts'] if self.now() - a['at'] < 3600]
            return {'scope': 'gateway-wide', 'request_spacing': None,
                    'cadence_every_n_requests': None, 'hourly_throttle': False,
                    'hourly_attempt_limit': None, 'hourly_ceiling_usd': None,
                    'hourly_attempts': len(attempts),
                    'hourly_reserved_ceiling_usd': round(sum(a['ceiling_usd'] for a in attempts), 6),
                    'hourly_charged_usd': round(sum(a.get('charge_usd', a['ceiling_usd']) for a in attempts), 6),
                    'price_basis': 'conservative admission ceiling, not a bill'}
