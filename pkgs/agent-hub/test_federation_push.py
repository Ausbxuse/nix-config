"""Peers hold a long-poll instead of asking every second: quiet while nothing changes."""

import threading
import time
import unittest
from unittest.mock import patch

from federation import Mesh
from test_federation import FederationTests as Base


class PushTests(Base):
    def run_sync(self, **kwargs):
        done = {}
        def work():
            started = time.monotonic()
            self.a.mesh.sync('b', **kwargs)
            done['elapsed'] = time.monotonic() - started
        thread = threading.Thread(target=work, daemon=True)
        thread.start()
        return thread, done

    def test_long_poll_wakes_on_new_event(self):
        self.sync()
        thread, done = self.run_sync(wait=30)
        time.sleep(.5)
        self.assertTrue(thread.is_alive(), 'idle: the request is held, not answered')
        self.b.message('assistant', 'pushed from b')
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertLess(done['elapsed'], 3)
        self.assertTrue(any(m['text'] == 'pushed from b' for m in self.a.snapshot()['messages']))

    def test_idle_long_poll_lasts_the_whole_wait(self):
        self.sync()
        thread, done = self.run_sync(wait=1.5)
        thread.join(6)
        self.assertGreaterEqual(done['elapsed'], 1.4)
        self.assertIn('b', self.a.mesh.connected)

    def test_hub_stop_releases_the_waiter(self):
        self.sync()
        thread, done = self.run_sync(wait=60)
        time.sleep(.3)
        self.b.stop.set()
        self.b.mesh.notify()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(self.b.mesh.holders, {})

    def test_one_waiter_per_peer(self):
        self.sync()
        results = []
        def waiter():
            started = time.monotonic()
            self.b.mesh.hold('a', 60, self.a.mesh.cursors())
            results.append(time.monotonic() - started)
        self.b.mesh.sent['a'] = self.b.mesh.fingerprint(self.b.mesh.local_export())
        first = threading.Thread(target=waiter, daemon=True); first.start()
        time.sleep(.3)
        second = threading.Thread(target=waiter, daemon=True); second.start()
        first.join(5)
        self.assertFalse(first.is_alive(), 'the newer request releases the older')
        self.assertEqual(len(self.b.mesh.holders), 1)
        self.b.message('assistant', 'release')
        second.join(5)
        self.assertFalse(second.is_alive())
        self.assertEqual(self.b.mesh.holders, {})

    def test_worker_long_poll_wakes_on_change(self):
        self.make_directional()
        self.a.mesh.sync('b')
        thread, done = self.run_sync(wait=30)
        time.sleep(.5)
        self.assertTrue(thread.is_alive())
        real = self.b.mesh.local_export
        with patch.object(self.b.mesh, 'local_export', side_effect=lambda: {**real(), 'supervisor': {'x': time.time()}}):
            self.b.mesh.notify()
            thread.join(5)
        self.assertFalse(thread.is_alive())

    def test_idle_window_sends_almost_nothing(self):
        """A 6 s idle window with a 2 s keepalive: the old loop made ~120 requests at this interval."""
        self.sync()
        calls = []
        real = Mesh.request
        def counting(mesh, peer_id, method, value=None):
            calls.append((method, (value or {}).get('wait', 0)))
            return real(mesh, peer_id, method, value)
        with patch.object(Mesh, 'request', counting), patch.object(Mesh, 'LONG_POLL', 2):
            thread = threading.Thread(target=self.a.mesh.poll, args=('b',), daemon=True)
            thread.start()
            time.sleep(6)
            self.a.stop.set()
            self.b.stop.set()
            self.a.mesh.notify(); self.b.mesh.notify()
            thread.join(5)
        self.assertEqual(calls[0], ('sync', 0), 'catch-up first')
        self.assertLessEqual(len(calls), 6, calls)

    def test_reconnect_catches_up_without_waiting_then_resumes(self):
        calls, delays = [], []
        outcomes = iter(['ok', 'fail', 'fail', 'ok', 'ok', 'stop'])
        def fake_sync(peer_id, refresh=False, wait=0):
            calls.append(wait)
            outcome = next(outcomes)
            if outcome == 'fail':
                raise Base_error('down')
            if outcome == 'stop':
                self.a.stop.set()
        from bridge import BridgeError as Base_error
        def fake_wait(delay=None):
            delays.append(delay)
            return self.a.stop.is_set()
        with patch.object(self.a.mesh, 'sync', fake_sync), patch.object(self.a.stop, 'wait', fake_wait):
            self.a.mesh.poll('b')
        self.assertEqual(calls, [0, 60, 0, 0, 60, 60])
        self.assertEqual(delays[1:3], [1, 2])  # errors back off; a catch-up that works resets it
        self.assertLess(delays[3], 1)

    def test_backoff_sequence(self):
        delay, seen = 0, []
        for _ in range(8):
            delay = Mesh.backoff(delay)
            seen.append(delay)
        self.assertEqual(seen, [1, 2, 4, 8, 16, 30, 30, 30])


if __name__ == '__main__':
    unittest.main()
