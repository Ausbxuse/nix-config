from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import json
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest

from live import LiveFeed, SharedReads
from server import Handler, ThreadingHTTPServer
from updates import apply_update


class SharedReadTests(unittest.TestCase):
    def test_simultaneous_clients_share_one_load_without_sharing_mutable_results(self):
        reads = SharedReads()
        started, release = threading.Event(), threading.Event()
        def load():
            started.set()
            release.wait(2)
            return {'messages': [{'text': 'Result'}]}
        with ThreadPoolExecutor(max_workers=6) as pool:
            pending = [pool.submit(reads.get, 'a', load) for _ in range(6)]
            self.assertTrue(started.wait(1))
            release.set()
            values = [result.result(2) for result in pending]
        self.assertEqual(reads.loads, 1)
        values[0]['messages'][0]['text'] = 'UI mutation'
        self.assertEqual(values[1]['messages'][0]['text'], 'Result')
        self.assertEqual(reads.get('a', load)['messages'][0]['text'], 'Result')

    def test_refresh_invalidates_inflight_cache_and_failures_are_retryable(self):
        reads = SharedReads()
        started, release = threading.Event(), threading.Event()
        def slow():
            started.set(); release.wait(2); return {'value':'old'}
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(reads.get, 'a', slow)
            self.assertTrue(started.wait(1))
            reads.invalidate()
            self.assertEqual(reads.get('a', lambda: {'value':'new'}), {'value':'new'})
            release.set();first.result(2)
        self.assertEqual(reads.get('a', slow), {'value':'new'})
        def fail(): raise ValueError('temporary')
        with self.assertRaises(ValueError): reads.get('failed', fail)
        self.assertEqual(reads.get('failed', lambda: {'ok':True}), {'ok':True})


class LiveFeedTests(unittest.TestCase):
    def setUp(self):
        self.stop = threading.Event()
        self.feed = LiveFeed(lambda: {'agents': []}, lambda *_: {'messages': []}, self.stop)

    def tearDown(self):
        self.stop.set();self.feed.close()
        if self.feed.thread:self.feed.thread.join(2)

    def test_reconnect_replays_deltas_and_expired_cursor_gets_complete_current_state(self):
        topic = ('state',)
        first = {'agents': [{'id':'a','preview':'x'*20000,'state':'running'}], 'server_time':1}
        self.feed.publish(topic, first)
        event = next(self.feed.stream({topic}))
        self.assertEqual(event['event'], 'reset')
        base = event['data'][0]['packet']
        second = {'agents': [{**first['agents'][0], 'state':'done'}], 'server_time':2}
        self.feed.publish(topic, second)
        update = next(self.feed.stream({topic}, event['id']))
        self.assertEqual(update['event'], 'update')
        self.assertEqual(apply_update(base, update['data']['packet']), second)
        self.assertEqual(next(self.feed.stream({topic}, 'old-process:1'))['event'], 'reset')
        self.feed.events.clear()
        reset = next(self.feed.stream({topic}, event['id']))
        self.assertEqual(reset['event'], 'reset')
        self.assertEqual(reset['data'][0]['packet']['value'], second)

    def test_scopes_do_not_replay_other_agent_content(self):
        a, b = ('preview','a',True), ('preview','b',True)
        self.feed.publish(a, {'text':'Agent A'})
        self.feed.publish(b, {'text':'Agent B'})
        reset = next(self.feed.stream({a}))
        self.assertEqual([item['topic'] for item in reset['data']], [list(a)])
        self.assertNotIn('Agent B', json.dumps(reset))

    def test_terminal_subscription_retains_its_mode_and_independent_deltas(self):
        calls = []
        self.feed.preview = lambda *args: calls.append(args) or {'text': 'same', **({'terminal': {'ansi': '\x1b[31msame'}} if len(args) == 3 and args[2] else {})}
        with self.feed.subscribe(previews=[['a', True], ['a', True, True]]) as topics:
            self.assertEqual(topics, {('state',), ('preview', 'a', True), ('preview', 'a', True, True)})
            for topic in topics:
                self.feed.refresh(topic)
            self.assertIn(('a', True, True), calls)
            raw = next(self.feed.stream({('preview', 'a', True, True)}))['data']
            reader = next(self.feed.stream({('preview', 'a', True)}))['data']
            self.assertIn('terminal', raw[0]['packet']['value'])
            self.assertNotIn('terminal', reader[0]['packet']['value'])

    def test_liveness_ticks_and_ticking_timers_send_no_frame(self):
        agent = {'id': 'a', 'state': 'running', 'activity_elapsed': 84, 'observed_at': 1,
                 'shell': {'command': 'make', 'since': 1796946935}, 'preview': 'Working (1m 24s · esc to interrupt)'}
        self.feed.publish(('state',), {'connections': [{'id': 'timy', 'status': 'online', 'last_seen': 1}], 'agents': [agent],
                                       'watch': {'checked_at': 1}, 'server_time': 1})
        sequence = self.feed.sequence
        for tick in range(2, 6):
            ticked = {**agent, 'activity_elapsed': 84 + tick, 'observed_at': tick, 'shell': {'command': 'make', 'since': 1796946935 + tick % 2},
                      'preview': f'Working (1m {24 + tick}s · esc to interrupt)'}
            self.feed.publish(('state',), {'connections': [{'id': 'timy', 'status': 'online', 'last_seen': tick}], 'agents': [ticked],
                                           'watch': {'checked_at': tick}, 'server_time': tick})
        self.assertEqual(self.feed.sequence, sequence)
        self.feed.publish(('state',), {'connections': [{'id': 'timy', 'status': 'offline', 'last_seen': 9}], 'agents': [agent],
                                       'watch': {'checked_at': 9}, 'server_time': 9})
        self.assertEqual(self.feed.sequence, sequence+1)

    def test_ping_names_the_topics_still_current(self):
        self.feed.publish(('state',), {'agents': []})
        self.feed.publish(('preview', 'a', True), {'error': 'gone'}, error=True)
        stream = self.feed.stream({('state',), ('preview', 'a', True)}, self.feed.epoch + ':' + str(self.feed.sequence))
        ping = next(stream)
        self.assertEqual(ping, {'event': 'ping', 'data': {'fresh': [['state']]}})

    def test_peer_last_seen_ticking_every_second_causes_no_rebuild_or_push(self):
        # A peer hub bumping its connection's last_seen each second (3d2ba01) while nothing else
        # changes: after the first read, no snapshot is rebuilt and no frame is pushed.
        stop, builds = threading.Event(), []
        def snapshot():
            builds.append(time.monotonic())
            return {'connections': [{'id': 'timy', 'status': 'online', 'last_seen': time.time()}], 'agents': [], 'server_time': time.time()}
        feed = LiveFeed(snapshot, lambda *_: {}, stop, deadline=lambda: time.time() + 15)
        try:
            with feed.subscribe() as topics:
                deadline = time.monotonic() + 2
                while not builds and time.monotonic() < deadline:
                    time.sleep(.01)
                time.sleep(.1)
                sequence, first = feed.sequence, len(builds)
                self.assertEqual((sequence, first), (1, 1))
                time.sleep(3.2)  # three of the peer's ticks
                self.assertEqual(len(builds), first)
                self.assertEqual(feed.sequence, sequence)
        finally:
            stop.set();feed.close()
            feed.thread.join(2)

    def test_offline_transition_still_propagates_at_the_staleness_deadline(self):
        stop, start = threading.Event(), time.time()
        stale = start + 1.2  # the connection's last_seen + the staleness limit
        snapshot = lambda: {'connections': [{'id': 'timy', 'status': 'online' if time.time() < stale else 'offline'}]}
        feed = LiveFeed(snapshot, lambda *_: {}, stop, deadline=lambda: stale if time.time() < stale else None)
        try:
            with feed.subscribe():
                end = time.monotonic() + 4
                while time.monotonic() < end and (feed.latest.get(('state',)) or {}).get('value', {}).get('connections', [{}])[0].get('status') != 'offline':
                    time.sleep(.05)
                self.assertEqual(feed.latest[('state',)]['value']['connections'][0]['status'], 'offline')
                self.assertLess(time.time() - stale, 1.5)
                self.assertEqual(feed.reads[('state',)], 2)
        finally:
            stop.set();feed.close()
            feed.thread.join(2)

    def test_an_unchanged_stretch_reads_the_state_once_while_quiet_scans_slide_the_deadline(self):
        # Quiet scans keep last_seen moving, so the stale deadline is always just ahead. Reading
        # the whole state at each deadline found nothing (timy: a full read every ~14 s), and at
        # 0.3 s ahead (scaled here) one read a second.
        stop = threading.Event()
        feed = LiveFeed(lambda: {'connections': [{'id': 'timy', 'status': 'online'}]}, lambda *_: {}, stop,
                        deadline=lambda: time.time() + .3)
        try:
            with feed.subscribe():
                time.sleep(3)
                self.assertLessEqual(feed.reads[('state',)], 2)
                feed.wake()  # a real change still reads at once
                time.sleep(.3)
                self.assertEqual(feed.reads[('state',)], 2)
        finally:
            stop.set();feed.close()
            feed.thread.join(2)

    def test_federation_fingerprint_ignores_liveness_and_timers(self):
        from federation import Mesh
        one = {'connections': [{'id': 'razy', 'status': 'online', 'last_seen': 1}],
               'agents': [{'id': 'a', 'activity_elapsed': 3, 'observed_at': 1, 'activity_fingerprint': 'x', 'shell': {'command': 'make', 'since': 10}}]}
        two = {'connections': [{'id': 'razy', 'status': 'online', 'last_seen': 2}],
               'agents': [{'id': 'a', 'activity_elapsed': 4, 'observed_at': 2, 'activity_fingerprint': 'x', 'shell': {'command': 'make', 'since': 11}}]}
        self.assertEqual(Mesh.fingerprint(None, one), Mesh.fingerprint(None, two))
        two['agents'][0]['activity_fingerprint'] = 'y'
        self.assertNotEqual(Mesh.fingerprint(None, one), Mesh.fingerprint(None, two))

    def test_activity_fingerprint_ignores_ticking_timers(self):
        import bridge
        pane = {'runtime': 'claude', 'state': 'running', 'summary': 'Working', 'live': True}
        one = bridge.observation(pane, '● Probing boards… 4m 18s · ↓ 98.7k tokens\n  1m 25s\n')
        two = bridge.observation(pane, '● Probing boards… 4m 20s · ↓ 98.7k tokens\n  1m 27s\n')
        three = bridge.observation(pane, '● Probing boards… 4m 20s · ↓ 99.1k tokens\n  1m 27s\n')
        self.assertEqual(one['activity_fingerprint'], two['activity_fingerprint'])
        self.assertNotEqual(two['activity_fingerprint'], three['activity_fingerprint'])

    def test_http_stream_initial_and_reconnect_deliver_real_events(self):
        self.feed.publish(('state',), {'agents': [{'id':'a','state':'running','preview':'x'*2000}]})
        with tempfile.TemporaryDirectory() as directory:
            server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
            server.hub = SimpleNamespace(client_allowed=lambda _:True, state_dir=Path(directory), live=self.feed)
            server.allowed_hosts = {'127.0.0.1'}
            thread = threading.Thread(target=server.serve_forever, daemon=True);thread.start()
            connection = HTTPConnection('127.0.0.1', server.server_port, timeout=3)
            try:
                connection.request('GET', '/api/live')
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                self.assertEqual(response.headers['Content-Type'], 'text/event-stream')
                def frame():
                    result = {}
                    while True:
                        line = response.fp.readline().decode().strip()
                        if not line:
                            if 'event' in result:return result
                            continue
                        key, value = line.split(':',1);result[key]=value.strip()
                first = frame()
                self.assertEqual(first['event'], 'reset')
                self.assertIn('state', first['data'])
                self.feed.publish(('state',), {'agents': [{'id':'a','state':'done','preview':'x'*2000}]})
                changed = frame()
                self.assertEqual(changed['event'], 'update')
                self.assertNotEqual(changed['id'], first['id'])
            finally:
                self.stop.set();self.feed.close()
                connection.close();server.shutdown();server.server_close();thread.join(2)
