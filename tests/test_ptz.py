"""PTZ control links, tested with a fake libndi: no camera or real receiver is ever touched."""
import functools
import os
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
