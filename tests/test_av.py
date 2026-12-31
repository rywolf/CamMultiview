"""Extra networks, sound taps and recording: the parts that need no camera."""
import array
import ctypes
import os
import sys
import tempfile
import unittest

_TMP = tempfile.mkdtemp(prefix='multiview-test-')
os.environ['MULTIVIEW_CONFIG'] = os.path.join(_TMP, 'config.json')
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import multiview as m  # noqa: E402

m.log = lambda *a: None


class SubnetTest(unittest.TestCase):
    def test_parses_and_normalises(self):
        self.assertEqual(m.parse_subnets('10.0.100.5/24, 192.168.1.0/24 10.0.100.0/24'),
                         (['10.0.100.0/24', '192.168.1.0/24'], None))

    def test_single_address_is_one_host(self):
        nets, error = m.parse_subnets('10.0.100.115')
        self.assertEqual((nets, error), (['10.0.100.115/32'], None))
        hosts, _ = m.scan_hosts([], nets)
        self.assertEqual(hosts, ['10.0.100.115'])

    def test_empty_clears(self):
        self.assertEqual(m.parse_subnets('  '), ([], None))

    def test_rejects_junk_and_huge(self):
        for text in ('cameras', '10.0.0.0/8', '10.0.0.0/21', 'fe80::/64'):
            nets, error = m.parse_subnets(text)
            self.assertEqual(nets, [])
            self.assertTrue(error)
        self.assertTrue(m.parse_subnets(' '.join('10.0.%d.0/24' % i for i in range(9)))[1])

    def test_scan_hosts_adds_extras_once(self):
        hosts, nets = m.scan_hosts([('192.168.1.10', 24)], ['10.0.100.0/30', '192.168.1.0/24'])
        self.assertEqual(nets, ['192.168.1.0/24', '10.0.100.0/30'])
        self.assertEqual(len(hosts), 254 + 2)
        self.assertEqual(len(set(hosts)), len(hosts))


def audio_frame(planes, rate=48000):
    n = len(planes[0])
    buf = (ctypes.c_float * (n * len(planes)))(*[v for p in planes for v in p])
    f = m.NDIAudioFrame()
    f.sample_rate, f.no_channels, f.no_samples = rate, len(planes), n
    f.channel_stride_in_bytes = n * 4
    f.p_data = ctypes.addressof(buf)
    f._keep = buf
    return f


class PcmTest(unittest.TestCase):
    def test_stereo_is_interleaved(self):
        rate, ch, data, peak = m.ndi_pcm(audio_frame([[0.1, 0.2, 0.3], [-0.5, 0.0, 0.25]]))
        self.assertEqual((rate, ch), (48000, 2))
        got = array.array('f', data)
        for a, b in zip(got, [0.1, -0.5, 0.2, 0.0, 0.3, 0.25]):
            self.assertAlmostEqual(a, b, places=6)
        self.assertAlmostEqual(peak, 0.5, places=6)

    def test_mono_and_extra_channels(self):
        self.assertEqual(m.ndi_pcm(audio_frame([[0.25, -0.75]]))[1], 1)
        rate, ch, data, peak = m.ndi_pcm(audio_frame([[0.1], [0.2], [9.0]]))
        self.assertEqual((ch, len(data)), (2, 8))
        self.assertAlmostEqual(peak, 0.2, places=6)

    def test_empty_frame(self):
        self.assertIsNone(m.ndi_pcm(m.NDIAudioFrame()))

    def test_peak_ignores_nonsense(self):
        self.assertEqual(m.pcm_peak(array.array('f', [float('nan'), float('inf')])), 0.0)
        self.assertEqual(m.pcm_peak(array.array('f')), 0.0)


class TapTest(unittest.TestCase):
    def test_level_is_peak_since_last_look_with_gain(self):
        tap = m.AudioTap({'id': 'a', 'kind': 'ndi', 'url': 'ndi:X'}, start=False)
        self.assertIsNone(tap.take_level())
        tap.feed(48000, 2, b'x', 2.0)
        tap.feed(48000, 2, b'y', 5.0)
        self.assertAlmostEqual(tap.take_level(), 5.0 * m.NDI_GAIN)
        self.assertEqual(tap.take_level(), 0.0)

    def test_slow_listener_does_not_block(self):
        import queue
        tap = m.AudioTap({'id': 'a', 'kind': 'rtsp', 'url': 'rtsp://x/'}, start=False)
        q = queue.Queue(1)
        tap.listeners.add(q)
        tap.feed(48000, 2, b'one', 0.1)
        tap.feed(48000, 2, b'two', 0.1)
        self.assertEqual(q.get_nowait(), b'one')

    def test_tap_only_for_network_sources(self):
        with m.STORE.lock:
            m.STORE.data['sources'] = [{'id': 'w', 'kind': 'web', 'url': 'http://x/', 'name': 'w', 'hidden': False}]
        made = []
        self.assertIsNone(m.audio_tap('w', make=made.append))
        self.assertIsNone(m.audio_tap('nope', make=made.append))
        self.assertEqual(made, [])


class RecordTest(unittest.TestCase):
    def test_path_is_safe_and_unique(self):
        folder = os.path.join(_TMP, 'rec')
        a = m.rec_path('../CAM 1: stage/left', folder, now=0)
        self.assertEqual(os.path.dirname(a), folder)
        self.assertNotIn('/', os.path.basename(a).replace('.mkv', ''))
        self.assertTrue(a.endswith('.mkv'))
        open(a, 'w').close()
        b = m.rec_path('../CAM 1: stage/left', folder, now=0)
        self.assertNotEqual(a, b)
        self.assertTrue(os.path.basename(m.rec_path('', folder, now=0)).startswith('camera '))

    def test_record_dir_check(self):
        self.assertEqual(m.check_record_dir(''), ('', None))
        path, error = m.check_record_dir(os.path.join(_TMP, 'new', 'deep'))
        self.assertIsNone(error)
        self.assertTrue(os.path.isdir(path))
        blocker = os.path.join(_TMP, 'file')
        open(blocker, 'w').close()
        self.assertTrue(m.check_record_dir(os.path.join(blocker, 'x'))[1])

    def test_start_refuses_other_kinds_and_does_not_double_start(self):
        class Fake:
            def __init__(self, src, path):
                self.src, self.path, self.done, self.error, self.since = src, path, False, None, 0
                self.via = 'ndi'
                self.stopped = False
            def stop(self):
                self.stopped = True
            def wait(self, timeout=30):
                pass
        with m.STORE.lock:
            m.STORE.data['recordDir'] = os.path.join(_TMP, 'rec2')
            m.STORE.data['sources'] = [
                {'id': 'n', 'kind': 'ndi', 'url': 'ndi:CAM', 'name': 'CAM', 'hidden': False},
                {'id': 'w', 'kind': 'web', 'url': 'http://x/', 'name': 'w', 'hidden': False}]
        self.assertTrue(m.rec_start('w', make=Fake))
        self.assertTrue(m.rec_start('nope', make=Fake))
        self.assertIsNone(m.rec_start('n', make=Fake))
        first = m.RECS['n']
        self.assertIsNone(m.rec_start('n', make=Fake))
        self.assertIs(m.RECS['n'], first)
        self.assertEqual(list(m.rec_state()), ['n'])
        m.rec_stop(['n'])
        self.assertTrue(first.stopped)
        self.assertEqual(m.rec_state(), {})


class DeepSearchTest(unittest.TestCase):
    def test_no_hosts_asks_nobody(self):
        self.assertEqual(m.deep_discover([]), ([], []))

    def test_direct_stream_takes_first_path_with_video(self):
        asked = []

        def describe(url, user, password, timeout=4.0):
            asked.append(url)
            if url.endswith('/stream1'):
                return 500, ''
            return 200, 'v=0\r\nm=video 0 RTP/AVP 96\r\n'
        url = m.ndi_direct_stream('CAM', describe=describe, address=lambda n: '10.9.8.7:5961')
        self.assertEqual(url, 'rtsp://10.9.8.7:554/stream2')
        self.assertEqual(asked, ['rtsp://10.9.8.7:554/stream1', 'rtsp://10.9.8.7:554/stream2'])

    def test_direct_stream_none_when_locked_silent_or_unknown(self):
        addr = lambda n: '10.9.8.7:5961'
        self.assertIsNone(m.ndi_direct_stream('CAM', describe=lambda *a, **k: (401, ''), address=addr))
        self.assertIsNone(m.ndi_direct_stream('CAM', describe=lambda *a, **k: (None, ''), address=addr))
        self.assertIsNone(m.ndi_direct_stream('CAM', describe=lambda *a, **k: (404, ''), address=addr))
        self.assertIsNone(m.ndi_direct_stream('CAM', describe=lambda *a, **k: (200, 'm=video'), address=lambda n: None))


if __name__ == '__main__':
    unittest.main()
