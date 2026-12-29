"""PTZ control links, tested with a fake libndi: no camera or real receiver is ever touched."""
import functools
import io
import json
import os
import signal
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ['MULTIVIEW_CONFIG'] = os.path.join(tempfile.mkdtemp(), 'config.json')

import multiview  # noqa: E402


class FakeLib:
    """Records every libndi call as (name without prefix, args...)."""

    def __init__(self):
        self.calls = []
        self.on_capture = None
        self.sent = True            # what the PTZ calls answer; False is "not sent"

    def __getattr__(self, name):
        def call(*args):
            short = name.replace('NDIlib_recv_', '').replace('ptz_', '', 1)
            self.calls.append((short,) + args)
            if short == 'capture_v2' and self.on_capture:
                return self.on_capture()
            return self.sent
        return call


class LinkTest(unittest.TestCase):
    def setUp(self):
        self.lib = FakeLib()
        self.link = multiview.PTZLink(self.lib, 'recv', pump=False)
        multiview.PTZ_LINKS.clear()

    def tearDown(self):
        multiview.PTZ_LINKS.clear()

    def test_move_inverts_pan_and_clamps(self):
        self.link.move(2, -0.5, 0.3)
        self.assertEqual(self.lib.calls, [('pan_tilt_speed', 'recv', -1.0, -0.5), ('zoom_speed', 'recv', 0.3)])
        self.assertTrue(self.link.moving)

    def test_zero_move_is_not_moving(self):
        self.link.move(0, 0, 0)
        self.assertFalse(self.link.moving)

    def test_bad_speed_rejected(self):
        for junk in ('x', '0.5', None, True, [1], float('nan'), float('inf'), float('-inf')):
            with self.assertRaises(ValueError, msg=repr(junk)):
                multiview.clamp_speed(junk)
        self.assertEqual(multiview.clamp_speed(99), 1.0)
        self.assertEqual(multiview.clamp_speed(-10 ** 400), -1.0)

    def test_bad_move_sends_nothing(self):
        with self.assertRaises(ValueError):
            self.link.move(0.5, 0.5, 'x')
        self.assertEqual(self.lib.calls, [])
        self.assertFalse(self.link.moving)

    def test_stop_zeroes(self):
        self.link.move(1, 1, 1)
        del self.lib.calls[:]
        self.link.stop()
        self.assertEqual(self.lib.calls, [('pan_tilt_speed', 'recv', 0, 0), ('zoom_speed', 'recv', 0)])
        self.assertFalse(self.link.moving)

    def test_focus_and_supported(self):
        self.link.focus()
        self.assertTrue(self.link.supported())
        self.assertEqual(self.lib.calls, [('auto_focus', 'recv'), ('is_supported', 'recv')])

    def test_presets(self):
        self.link.recall(1)
        self.link.store(9)
        self.assertEqual(self.lib.calls, [('recall_preset', 'recv', 0, 1.0), ('store_preset', 'recv', 8)])
        for bad in (0, 10, 1.5, '1', True, None):
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.link.recall(bad)
            with self.assertRaises(ValueError, msg=repr(bad)):
                self.link.store(bad)
        self.assertEqual(len(self.lib.calls), 2)

    def test_close_stops_a_moving_camera_then_everything_is_a_no_op(self):
        self.link.move(1, 0, 0)
        del self.lib.calls[:]
        self.link.close()
        self.assertEqual(self.lib.calls,
                         [('pan_tilt_speed', 'recv', 0, 0), ('zoom_speed', 'recv', 0), ('destroy', 'recv')])
        del self.lib.calls[:]
        self.link.move(1, 1, 1)
        self.link.stop()
        self.link.focus()
        self.link.recall(1)
        self.link.store(1)
        self.link.close()
        self.assertFalse(self.link.supported())
        self.assertFalse(self.link.moving)
        self.assertEqual(self.lib.calls, [])

    def test_pump_captures_until_closed_then_destroys(self):
        self.link.pumping = True          # as if its thread were running; run the loop here instead

        def capture():
            self.link.close()
            self.assertNotIn(('destroy', 'recv'), self.lib.calls)   # not while a capture is in progress
            return 0
        self.lib.on_capture = capture
        self.link._pump()
        self.assertEqual(self.lib.calls, [('capture_v2', 'recv', None, None, None, 500), ('destroy', 'recv')])

    def test_watchdog_stops_stale_move(self):
        multiview.PTZ_LINKS['A'] = self.link
        self.link.move(1, 0, 0)
        self.link.last_move = self.link.last_used = 0.0
        del self.lib.calls[:]
        multiview.ptz_tick(0.5)
        self.assertEqual(self.lib.calls, [])
        multiview.ptz_tick(1.2)
        self.assertEqual(self.lib.calls, [('pan_tilt_speed', 'recv', 0, 0), ('zoom_speed', 'recv', 0)])
        self.assertFalse(self.link.moving)
        self.assertEqual(self.link.last_used, 0.0)   # the watchdog does not count as use

    def test_failed_stop_is_retried(self):
        multiview.PTZ_LINKS['A'] = self.link
        self.link.move(1, 0, 0)
        self.lib.sent = False
        self.link.stop()
        self.assertTrue(self.link.moving)
        self.link.last_move = self.link.last_used = 0.0
        self.lib.sent = True
        del self.lib.calls[:]
        multiview.ptz_tick(1.2)
        self.assertEqual(self.lib.calls, [('pan_tilt_speed', 'recv', 0, 0), ('zoom_speed', 'recv', 0)])
        self.assertFalse(self.link.moving)

    def test_idle_link_closed(self):
        multiview.PTZ_LINKS['A'] = self.link
        multiview.ptz_tick(self.link.last_used + 59)
        self.assertIn('A', multiview.PTZ_LINKS)
        multiview.ptz_tick(self.link.last_used + 61)
        self.assertNotIn('A', multiview.PTZ_LINKS)
        self.assertIn(('destroy', 'recv'), self.lib.calls)

    def test_stop_all_stops_moving_cameras(self):
        multiview.PTZ_LINKS['A'] = self.link
        self.link.move(1, 0, 0)
        del self.lib.calls[:]
        multiview.ptz_stop_all()
        self.assertEqual(self.lib.calls[:2], [('pan_tilt_speed', 'recv', 0, 0), ('zoom_speed', 'recv', 0)])
        self.assertEqual(multiview.PTZ_LINKS, {})


class RegistryTest(unittest.TestCase):
    def setUp(self):
        multiview.PTZ_LINKS.clear()
        self.opened = []
        for patch in (mock.patch.object(multiview, 'ndi_lib', return_value=FakeLib()),
                      mock.patch.object(multiview, 'PTZLink',
                                        functools.partial(multiview.PTZLink, pump=False))):
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(multiview.PTZ_LINKS.clear)

    def opener(self, name):
        self.opened.append(name)
        return 'recv-' + name

    def test_link_reused(self):
        first = multiview.ptz_link('A', self.opener)
        first.last_used = 0.0
        self.assertIs(multiview.ptz_link('A', self.opener), first)
        self.assertEqual(self.opened, ['A'])
        self.assertGreater(first.last_used, 0.0)

    def test_failed_open_is_not_kept(self):
        self.assertIsNone(multiview.ptz_link('A', lambda name: None))
        self.assertEqual(multiview.PTZ_LINKS, {})
        self.assertIsNotNone(multiview.ptz_link('A', self.opener))

    def test_slow_open_does_not_block_the_watchdog(self):
        def opener(name):
            self.assertFalse(multiview.PTZ_LOCK.locked())
            return 'recv'
        multiview.ptz_link('A', opener)

    def test_closed_link_is_replaced(self):
        first = multiview.ptz_link('A', self.opener)
        first.closed = True                 # what its reader thread does when it dies
        second = multiview.ptz_link('A', self.opener)
        self.assertIsNot(second, first)
        self.assertFalse(second.closed)
        self.assertIs(multiview.PTZ_LINKS['A'], second)
        self.assertEqual(self.opened, ['A', 'A'])

    def test_closed_link_is_dropped_when_reopening_fails(self):
        multiview.ptz_link('A', self.opener).closed = True
        self.assertIsNone(multiview.ptz_link('A', lambda name: None))
        self.assertEqual(multiview.PTZ_LINKS, {})


def use_temp_store(case):
    """Give the test its own wall: one NDI camera and one RTSP camera."""
    store = multiview.Store(os.path.join(tempfile.mkdtemp(), 'config.json'))
    store.data['sources'] = [{'id': 'cam', 'kind': 'ndi', 'url': 'ndi://HOST (Cam)'},
                             {'id': 'rtsp', 'kind': 'rtsp', 'url': 'rtsp://10.0.0.2/1'}]
    patch = mock.patch.object(multiview, 'STORE', store)
    patch.start()
    case.addCleanup(patch.stop)


class CommandTest(unittest.TestCase):
    def setUp(self):
        use_temp_store(self)
        self.lib = FakeLib()
        self.link = multiview.PTZLink(self.lib, 'recv', pump=False)
        self.asked = []

    def link_for(self, name):
        self.asked.append(name)
        return self.link

    def run_op(self, src_id='cam', **req):
        return multiview.ptz_command(src_id, req, link_for=self.link_for)

    def assert_error(self, reply, code):
        self.assertEqual(reply[0], code)
        self.assertEqual(list(reply[1]), ['error'])

    def test_unknown_source_404(self):
        for src_id in ('nope', '', None, ['cam']):
            self.assert_error(self.run_op(src_id, op='stop'), 404)
        self.assertEqual(self.asked, [])

    def test_non_ndi_400(self):
        self.assert_error(self.run_op('rtsp', op='stop'), 400)
        self.assertEqual(self.asked, [])

    def test_bad_op_400(self):
        for op in ('explode', None, ['move']):
            self.assert_error(self.run_op(op=op), 400)
        self.assertEqual(self.asked, [])      # an unknown command opens nothing
        self.assert_error(self.run_op(op='move', pan='x', tilt=0, zoom=0), 400)
        self.assert_error(self.run_op(op='move'), 400)
        self.assert_error(self.run_op(op='recall', n=0), 400)
        self.assert_error(self.run_op(op='store'), 400)
        self.assertEqual(self.lib.calls, [])

    def test_no_link_503(self):
        self.assert_error(multiview.ptz_command('cam', {'op': 'stop'}, link_for=lambda name: None), 503)

    def test_move_reaches_link(self):
        self.assertEqual(self.run_op(op='move', pan=1, tilt=0.5, zoom=0), (200, {'ok': True}))
        self.assertEqual(self.asked, ['HOST (Cam)'])
        self.assertEqual(self.lib.calls, [('pan_tilt_speed', 'recv', -1.0, 0.5), ('zoom_speed', 'recv', 0.0)])

    def test_other_ops_reach_link(self):
        for req in ({'op': 'stop'}, {'op': 'focus'}, {'op': 'recall', 'n': 2}, {'op': 'store', 'n': 3}):
            self.assertEqual(self.run_op(**req), (200, {'ok': True}), req)
        self.assertEqual([c[0] for c in self.lib.calls],
                         ['pan_tilt_speed', 'zoom_speed', 'auto_focus', 'recall_preset', 'store_preset'])

    def test_unsent_command_502(self):
        self.lib.sent = False
        for req in ({'op': 'move', 'pan': 1, 'tilt': 0, 'zoom': 0}, {'op': 'stop'}, {'op': 'focus'},
                    {'op': 'recall', 'n': 1}, {'op': 'store', 'n': 1}):
            self.assertEqual(self.run_op(**req), (502, {'error': 'The camera is not answering.'}), req)

    def test_closed_link_502(self):
        self.link.close()
        self.assertEqual(self.run_op(op='move', pan=1, tilt=0, zoom=0)[0], 502)

    def status(self, flag_on_poll):
        """Ask for status on a fake clock, the camera's flag arriving on the given poll (None: never).
        Returns (reply, polls made, seconds waited)."""
        now, polls = [100.0], []

        def supported():
            self.assertFalse(multiview.STORE.lock._is_owned())     # nothing global is held while waiting
            self.assertFalse(multiview.PTZ_LOCK.locked())
            polls.append(now[0])
            return flag_on_poll is not None and len(polls) >= flag_on_poll

        def sleep(seconds):
            now[0] += seconds
        self.link.supported = supported
        with mock.patch.object(multiview, 'time', mock.Mock(monotonic=lambda: now[0], sleep=sleep)):
            reply = self.run_op(op='status')
        return reply, len(polls), now[0] - 100.0

    def test_status_returns_at_once_when_the_flag_is_there(self):
        self.assertEqual(self.status(flag_on_poll=1), ((200, {'supported': True}), 1, 0.0))

    def test_status_waits_for_the_flag(self):
        reply, polls, waited = self.status(flag_on_poll=5)
        self.assertEqual((reply, polls), ((200, {'supported': True}), 5))
        self.assertAlmostEqual(waited, 0.4)

    def test_status_gives_up_after_the_wait(self):
        reply, _, waited = self.status(flag_on_poll=None)
        self.assertEqual(reply, (200, {'supported': False}))
        self.assertAlmostEqual(waited, 3.0, delta=0.11)

    def test_status_wait_can_be_turned_off(self):
        self.lib.sent = False
        self.assertEqual(multiview.ptz_command('cam', {'op': 'status'}, link_for=self.link_for, wait=0),
                         (200, {'supported': False}))
        self.assertEqual(self.lib.calls, [('is_supported', 'recv')])


class RouteTest(unittest.TestCase):
    """The request handler on its own: no socket, no server."""

    def request(self, method, path, body=None, **headers):
        handler = multiview.Handler.__new__(multiview.Handler)
        raw = json.dumps(body).encode()
        handler.path = path
        handler.headers = {'Host': 'localhost:8787', 'Content-Length': str(len(raw)), **headers}
        handler.rfile = io.BytesIO(raw)
        handler.send_json, handler.send_error = mock.Mock(), mock.Mock()
        with mock.patch.object(multiview, 'ptz_command', return_value=(502, {'error': 'e'})) as command:
            getattr(handler, 'do_' + method)()
        return handler, command

    def test_get_asks_for_status(self):
        handler, command = self.request('GET', '/api/ptz?id=cam')
        command.assert_called_once_with('cam', {'op': 'status'})
        handler.send_json.assert_called_once_with({'error': 'e'}, 502)

    def test_post_replies_with_the_command_result(self):
        body = {'id': 'cam', 'op': 'stop'}
        handler, command = self.request('POST', '/api/ptz', body, **{'X-Multiview': '1'})
        command.assert_called_once_with('cam', body)
        handler.send_json.assert_called_once_with({'error': 'e'}, 502)

    def test_other_sites_are_refused(self):
        for method, headers in (('GET', {'Sec-Fetch-Site': 'cross-site'}), ('POST', {}),
                                ('POST', {'X-Multiview': '1', 'Origin': 'http://evil.example'})):
            handler, command = self.request(method, '/api/ptz?id=cam', {'id': 'cam', 'op': 'stop'}, **headers)
            handler.send_error.assert_called_once_with(403)
            command.assert_not_called()


class ServeTest(unittest.TestCase):
    def serve(self, hup=signal.SIG_DFL):
        """Run serve() with the server, threads and signals all faked. Nothing listens."""
        with mock.patch.object(multiview, 'ThreadingHTTPServer'), \
                mock.patch.object(multiview.threading, 'Thread') as thread, \
                mock.patch.object(multiview.signal, 'signal') as install, \
                mock.patch.object(multiview.signal, 'getsignal', return_value=hup), \
                mock.patch.object(multiview.Handler, 'stream_ports', []), \
                mock.patch.object(multiview, 'log'):
            multiview.serve(open_browser=False)
        return thread, {c.args[0]: c.args[1] for c in install.call_args_list}

    def test_starts_the_watchdog(self):
        thread, _ = self.serve()
        self.assertIn(mock.call(target=multiview.ptz_watchdog, daemon=True), thread.call_args_list)

    @unittest.skipUnless(hasattr(signal, 'SIGHUP'), 'no SIGHUP here')
    def test_sighup_and_sigterm_exit_cleanly(self):
        _, handlers = self.serve()
        for sig in (signal.SIGTERM, signal.SIGHUP):
            with mock.patch.object(multiview.signal, 'signal'), self.assertRaises(SystemExit):
                handlers[sig](sig, None)

    def test_a_second_signal_cannot_cut_the_exit_short(self):
        _, handlers = self.serve()
        with mock.patch.object(multiview.signal, 'signal') as install:
            with self.assertRaises(SystemExit):
                handlers[signal.SIGTERM](signal.SIGTERM, None)
        ignored = [getattr(signal, n) for n in ('SIGTERM', 'SIGHUP', 'SIGINT') if hasattr(signal, n)]
        self.assertEqual(install.call_args_list, [mock.call(sig, signal.SIG_IGN) for sig in ignored])

    @unittest.skipUnless(hasattr(signal, 'SIGHUP'), 'no SIGHUP here')
    def test_ignored_sighup_stays_ignored(self):
        _, handlers = self.serve(hup=signal.SIG_IGN)     # started with nohup
        self.assertNotIn(signal.SIGHUP, handlers)


class ApiTest(unittest.TestCase):
    def test_declares_functions_or_says_no(self):
        self.assertTrue(multiview.ndi_ptz_api(mock.Mock()))
        self.assertFalse(multiview.ndi_ptz_api(mock.Mock(spec=[])))

    def test_control_recv_is_metadata_only(self):
        lib = mock.Mock()
        seen = {}

        def create(ref):
            cfg = ref._obj
            seen.update(name=cfg.source_to_connect_to.p_ndi_name, addr=cfg.source_to_connect_to.p_url_address,
                        bandwidth=cfg.bandwidth, recv_name=cfg.p_ndi_recv_name)
            return 1234
        lib.NDIlib_recv_create_v3 = create
        with mock.patch.object(multiview, 'ndi_lib', return_value=lib), \
                mock.patch.object(multiview, 'ndi_address', return_value='10.0.0.1:5961'):
            self.assertEqual(multiview.ndi_control_recv('CAM (A)'), 1234)
        self.assertEqual(seen, {'name': b'CAM (A)', 'addr': b'10.0.0.1:5961',
                                'bandwidth': -10, 'recv_name': b'Multiview PTZ'})

    def test_control_recv_without_ndi(self):
        with mock.patch.object(multiview, 'ndi_lib', return_value=None):
            self.assertIsNone(multiview.ndi_control_recv('A'))


if __name__ == '__main__':
    unittest.main()
