#!/usr/bin/env python3
"""Camera multiview helper.

Start it once and leave it running. It serves the multiview page, finds the
cameras on this computer and on the network by itself, and turns RTSP and NDI
video into something a browser can show (that part needs ffmpeg).

    python3 multiview.py              start it and open the multiview
    python3 multiview.py --background start it without opening a browser
    python3 multiview.py --install    add Multiview to the apps menu and start it at login
    python3 multiview.py --uninstall  undo --install
    python3 multiview.py --scan       only print what was found, then exit

Keep camera-multiview.html in the same folder as this file.
Only Python's standard library is used. The server listens on this computer
only (127.0.0.1) and cannot be reached from the network.

Camera logins typed into the page are kept in ~/.config/multiview/config.json,
readable only by you, and are never sent back to the browser.
"""
import array
import atexit
import base64
import concurrent.futures as cf
import ctypes
import glob
import hashlib
import ipaddress
import json
import math
import os
import queue
import re
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
import webbrowser
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlparse, urlunparse
from xml.sax.saxutils import escape as xml_escape

API_VERSION = 4
PORT = int(os.environ.get('MULTIVIEW_PORT') or 8787)    # another port, to try a second copy beside the running one
STREAM_PORTS = 4          # extra ports so many camera streams can run at once
HERE = os.path.dirname(os.path.abspath(__file__))
PAGE = os.path.join(HERE, 'camera-multiview.html')
SKIP_IFACES = ('lo', 'docker', 'br-', 'veth', 'virbr', 'tailscale', 'zt', 'wg', 'tun')
CONFIG = os.environ.get('MULTIVIEW_CONFIG') or os.path.join(
    os.environ.get('XDG_CONFIG_HOME') or os.path.expanduser('~/.config'), 'multiview', 'config.json')
ORIGINS = ('http://localhost:%d' % PORT, 'http://127.0.0.1:%d' % PORT)


PROCS = set()          # ffmpeg processes we started, so none is left behind when the helper stops


def spawn(cmd, **kw):
    proc = subprocess.Popen(cmd, **kw)
    PROCS.add(proc)
    return proc


def reap(proc):
    proc.kill()
    proc.wait()
    PROCS.discard(proc)


@atexit.register
def _stop_children():
    for proc in list(PROCS):
        try:
            proc.kill()
        except OSError:
            pass


def log(text):
    try:
        print(text, flush=True)
    except (OSError, ValueError):
        pass


# ---------------------------------------------------------------- local devices
def local_devices():
    """Video capture devices the operating system sees (V4L2)."""
    out = []
    paths = glob.glob('/sys/class/video4linux/video*')
    paths.sort(key=lambda p: int(re.sub(r'\D', '', os.path.basename(p)) or 0))
    for path in paths:
        def read(name):
            try:
                with open(os.path.join(path, name)) as f:
                    return f.read().strip()
            except OSError:
                return ''
        if read('index') not in ('', '0'):
            continue  # second node of the same camera (metadata), not a picture
        node = os.path.basename(path)
        out.append({'kind': 'local', 'name': read('name') or node, 'address': '/dev/' + node})
    return out


# ---------------------------------------------------------------- network basics
def interfaces():
    """IPv4 addresses of this computer as (ip, prefix length), loopback and virtual links left out."""
    found = []
    try:
        raw = subprocess.run(['ip', '-j', '-4', 'addr', 'show'], capture_output=True, text=True, timeout=3).stdout
        for itf in json.loads(raw or '[]'):
            name = itf.get('ifname', '')
            if name.startswith(SKIP_IFACES) or itf.get('operstate') == 'DOWN':
                continue
            for a in itf.get('addr_info', []):
                if a.get('family') == 'inet' and a.get('local'):
                    found.append((a['local'], int(a.get('prefixlen', 24))))
    except Exception:
        pass
    if not found:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(('192.0.2.1', 9))  # sends nothing, only picks the outgoing address
            found.append((s.getsockname()[0], 24))
            s.close()
        except OSError:
            pass
    return [(ip, p) for ip, p in found if not ip.startswith('127.')]


def mc_socket(ip):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
    s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(ip))
    s.bind((ip, 0))
    return s


def collect(socks, wait):
    """Gather every reply that arrives on these sockets within `wait` seconds."""
    out = []
    end = time.time() + wait
    while socks:
        left = end - time.time()
        if left <= 0:
            break
        ready, _, _ = select.select(socks, [], [], left)
        for s in ready:
            try:
                out.append(s.recvfrom(65535))
            except OSError:
                pass
    for s in socks:
        s.close()
    return out


def ip_key(ip):
    try:
        return int(ipaddress.ip_address(ip))
    except ValueError:
        return 0


# ---------------------------------------------------------------- ONVIF discovery
PROBE = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<e:Envelope xmlns:e="http://www.w3.org/2003/05/soap-envelope"'
    ' xmlns:w="http://schemas.xmlsoap.org/ws/2004/08/addressing"'
    ' xmlns:d="http://schemas.xmlsoap.org/ws/2005/04/discovery"'
    ' xmlns:dn="http://www.onvif.org/ver10/network/wsdl">'
    '<e:Header><w:MessageID>uuid:{id}</w:MessageID>'
    '<w:To e:mustUnderstand="true">urn:schemas-xmlsoap-org:ws:2005:04:discovery</w:To>'
    '<w:Action e:mustUnderstand="true">http://schemas.xmlsoap.org/ws/2005/04/discovery/Probe</w:Action>'
    '</e:Header><e:Body><d:Probe><d:Types>dn:NetworkVideoTransmitter</d:Types></d:Probe></e:Body>'
    '</e:Envelope>'
)


def parse_onvif(text, sender_ip):
    if 'ProbeMatch' not in text:
        return None
    xa = re.search(r'XAddrs>\s*([^<]+)<', text)
    first = xa.group(1).split()[0] if xa and xa.group(1).split() else ''
    ip = (urlparse(first).hostname if first else None) or sender_ip
    sc = re.search(r'Scopes>\s*([^<]+)<', text)
    scopes = sc.group(1) if sc else ''

    def scope(key):
        m = re.search(r'onvif://www\.onvif\.org/%s/([^\s<]+)' % key, scopes)
        return unquote(m.group(1)) if m else ''

    name, hardware = scope('name'), scope('hardware')
    label = ' '.join(x for x in (name, hardware if hardware != name else '') if x) or 'ONVIF camera'
    return {'kind': 'onvif', 'name': label, 'ip': ip, 'address': ip, 'web': first}


def onvif_discover(ifaces, wait=3.0):
    socks = []
    for ip, _ in ifaces:
        try:
            s = mc_socket(ip)
            msg = PROBE.format(id=uuid.uuid4()).encode()
            s.sendto(msg, ('239.255.255.250', 3702))
            s.sendto(msg, ('239.255.255.250', 3702))
            socks.append(s)
        except OSError:
            pass
    found = {}
    for data, addr in collect(socks, wait):
        row = parse_onvif(data.decode('utf-8', 'replace'), addr[0])
        if row:
            found.setdefault(row['ip'], row)
    return list(found.values())


# ---------------------------------------------------------------- mDNS (NDI and RTSP announcements)
SERVICES = {'_ndi._tcp.local': 'ndi', '_rtsp._tcp.local': 'rtsp'}


def dns_query(names):
    q = struct.pack('>HHHHHH', 0, 0, len(names), 0, 0, 0)
    for n in names:
        for label in n.split('.'):
            b = label.encode()
            q += bytes([len(b)]) + b
        q += b'\x00' + struct.pack('>HH', 12, 0x8001)  # PTR, class IN, unicast reply wanted
    return q


def dns_name(buf, off):
    labels, jumped, end, hops = [], False, off, 0
    while off < len(buf):
        n = buf[off]
        if n == 0:
            off += 1
            break
        if n & 0xC0 == 0xC0:
            if off + 1 >= len(buf):
                break
            if not jumped:
                end = off + 2
            off = ((n & 0x3F) << 8) | buf[off + 1]
            jumped = True
            hops += 1
            if hops > 30:
                break
            continue
        off += 1
        labels.append(buf[off:off + n].decode('utf-8', 'replace'))
        off += n
    return '.'.join(labels), (end if jumped else off)


def dns_records(buf):
    """Yield (name, type, data offset, data length) for every record in a DNS reply."""
    try:
        _, _, qd, an, ns, ar = struct.unpack('>HHHHHH', buf[:12])
        off = 12
        for _ in range(qd):
            _, off = dns_name(buf, off)
            off += 4
        for _ in range(an + ns + ar):
            name, off = dns_name(buf, off)
            rtype, _, _, rdlen = struct.unpack('>HHIH', buf[off:off + 10])
            off += 10
            yield name, rtype, off, rdlen
            off += rdlen
    except (struct.error, IndexError):
        return


def parse_mdns(data, sender_ip):
    rows, ports, ptrs = [], {}, []
    for name, rtype, off, rdlen in dns_records(data):
        if rtype == 12:
            target, _ = dns_name(data, off)
            for svc, kind in SERVICES.items():
                if name.lower() == svc and target.lower().endswith('.' + svc):
                    ptrs.append((kind, target[:-len(svc) - 1], target.lower()))
        elif rtype == 33 and rdlen >= 6:
            ports[name.lower()] = struct.unpack('>H', data[off + 4:off + 6])[0]
    for kind, instance, full in ptrs:
        port = ports.get(full)
        if kind == 'ndi':
            rows.append({'kind': 'ndi', 'name': instance, 'ip': sender_ip,
                         'address': sender_ip + (':%d' % port if port else '')})
        else:
            rows.append({'kind': 'rtsp', 'name': instance, 'ip': sender_ip,
                         'address': 'rtsp://%s:%d/' % (sender_ip, port or 554)})
    return rows


def mdns_discover(ifaces, wait=3.0):
    socks = []
    query = dns_query(list(SERVICES))
    for ip, _ in ifaces:
        try:
            s = mc_socket(ip)
            s.sendto(query, ('224.0.0.251', 5353))
            socks.append(s)
        except OSError:
            pass
    rows = []
    for data, addr in collect(socks, wait):
        rows += parse_mdns(data, addr[0])
    return rows


def mdns_ask(ip, name=None, wait=0.7):
    """Ask one device directly what it announces. With a name, return that NDI source's ip:port at once (or None)."""
    rows = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    except OSError:
        return None if name else rows
    try:
        s.sendto(dns_query(list(SERVICES)), (ip, 5353))
        end = time.time() + wait
        while True:
            left = end - time.time()
            if left <= 0 or not select.select([s], [], [], left)[0]:
                break
            data, addr = s.recvfrom(65535)
            found = parse_mdns(data, addr[0])
            rows += found
            for row in found:
                if name and row['kind'] == 'ndi' and row['name'] == name and ':' in row['address']:
                    return row['address']
    except OSError:
        pass
    finally:
        s.close()
    return None if name else rows


def deep_discover(hosts, wait=2.5):
    """Ask every address of a video network directly, for devices whose announcements do not reach this computer.
    Returns (onvif rows, NDI and RTSP rows)."""
    if not hosts:
        return [], []
    socks = []
    try:
        for _ in range(2):
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            s.bind(('', 0))
            socks.append(s)
        query, probe = dns_query(list(SERVICES)), PROBE.format(id=uuid.uuid4()).encode()
        for i, h in enumerate(hosts):
            for s, msg, port in ((socks[0], query, 5353), (socks[1], probe, 3702)):
                try:
                    s.sendto(msg, (h, port))
                except OSError:
                    pass
            if i % 64 == 63:
                time.sleep(0.01)       # a burst this size would otherwise be dropped on the way out
    except OSError:
        pass
    wanted = set(hosts)
    onvif, rows = {}, []
    for data, addr in collect(socks, wait):
        if addr[0] not in wanted:
            continue
        if addr[1] == 5353:
            rows += parse_mdns(data, addr[0])
        else:
            row = parse_onvif(data.decode('utf-8', 'replace'), addr[0])
            if row:
                onvif.setdefault(row['ip'], row)
    return list(onvif.values()), rows


# ---------------------------------------------------------------- RTSP port check
def parse_subnets(text):
    """Extra networks typed by the user, as (['10.0.100.0/24', ...], error text or None)."""
    out = []
    for part in re.split(r'[\s,;]+', text or ''):
        if not part:
            continue
        try:
            net = ipaddress.ip_network(part, strict=False)
        except ValueError:
            return [], '"%s" is not a network address. Write it like 10.0.100.0/24.' % part[:40]
        if net.version != 4 or net.prefixlen < 22:
            return [], '%s is too large to search. Use /22 or smaller, for example 10.0.100.0/24.' % net
        if str(net) not in out:
            out.append(str(net))
    if len(out) > 8:
        return [], 'At most 8 extra networks can be searched.'
    return out, None


def scan_hosts(ifaces, extra=(), limit=2560):
    hosts, nets = [], []
    wanted = [ipaddress.ip_network('%s/%d' % (ip, max(prefix, 24)), strict=False) for ip, prefix in ifaces]
    for text in extra:
        try:
            wanted.append(ipaddress.ip_network(text, strict=False))
        except ValueError:
            pass
    for net in wanted:
        if net in nets:
            continue
        nets.append(net)
        hosts += [str(h) for h in net.hosts()] or [str(net.network_address)]
    return list(dict.fromkeys(hosts))[:limit], [str(n) for n in nets]


def rtsp_probe(ip, port):
    try:
        with socket.create_connection((ip, port), timeout=0.5) as s:
            s.settimeout(1.0)
            req = 'OPTIONS rtsp://%s:%d/ RTSP/1.0\r\nCSeq: 1\r\nUser-Agent: multiview\r\n\r\n' % (ip, port)
            s.sendall(req.encode())
            data = s.recv(1024).decode('latin-1', 'replace')
    except OSError:
        return None
    if not data.startswith('RTSP/'):
        return None
    m = re.search(r'^Server:\s*(.+?)\s*$', data, re.M | re.I)
    return {'kind': 'rtsp', 'name': m.group(1) if m else 'RTSP device', 'ip': ip,
            'address': 'rtsp://%s:%d/' % (ip, port)}


def rtsp_scan(hosts, ports=(554, 8554)):
    jobs = [(h, p) for h in hosts for p in ports]
    if not jobs:
        return []
    with cf.ThreadPoolExecutor(max_workers=min(200, len(jobs))) as ex:
        return [r for r in ex.map(lambda j: rtsp_probe(*j), jobs) if r]


# ---------------------------------------------------------------- the whole scan
def merge(onvif, mdns, rtsp):
    order = {'onvif': 0, 'rtsp': 1, 'ndi': 2}
    onvif_ips = {o['ip'] for o in onvif}
    open_port = {}
    for r in rtsp:
        open_port.setdefault(r['ip'], r['address'])
    rows = []
    for o in onvif:
        o['rtsp'] = open_port.get(o['ip'], 'rtsp://%s:554/' % o['ip'])
        rows.append(o)
    seen = set()
    for r in mdns + rtsp:
        if r['kind'] == 'rtsp' and r['ip'] in onvif_ips:
            continue
        key = (r['kind'], r['ip'] if r['kind'] == 'rtsp' else r['address'], r['name'] if r['kind'] == 'ndi' else '')
        if key in seen:
            continue
        seen.add(key)
        rows.append(r)
    rows.sort(key=lambda r: (order.get(r['kind'], 9), ip_key(r['ip']), r['name']))
    return rows


def scan(extra=()):
    ifaces = interfaces()
    hosts, nets = scan_hosts(ifaces, extra)
    with cf.ThreadPoolExecutor(4) as ex:
        f_onvif = ex.submit(onvif_discover, ifaces)
        f_mdns = ex.submit(mdns_discover, ifaces)
        f_rtsp = ex.submit(rtsp_scan, hosts)
        f_deep = ex.submit(deep_discover, scan_hosts([], extra)[0])
        deep_onvif, deep_rows = f_deep.result()
        heard = {o['ip'] for o in f_onvif.result()}
        rows = merge(f_onvif.result() + [o for o in deep_onvif if o['ip'] not in heard],
                     f_mdns.result() + deep_rows, f_rtsp.result())
    return {'local': local_devices(), 'network': rows, 'subnets': nets,
            'ffmpeg': bool(shutil.which('ffmpeg'))}


def print_table(res):
    label = {'local': 'LOCAL', 'onvif': 'ONVIF', 'rtsp': 'RTSP', 'ndi': 'NDI'}
    rows = res['local'] + res['network']
    log('')
    if not rows:
        log('  No video sources found.')
    for r in rows:
        log('  %-6s %-40s %s' % (label.get(r['kind'], r['kind']), r['name'][:40], r.get('rtsp') or r['address']))
    log('')
    log('  %d local, %d on the network. Searched: %s' % (
        len(res['local']), len(res['network']), ', '.join(res['subnets']) or 'no network found'))
    if not res['ffmpeg']:
        log('  ffmpeg is not installed, so RTSP and NDI sources cannot be shown yet (sudo apt install ffmpeg).')
    if any(r['kind'] == 'ndi' for r in res['network']) and not ndi_lib():
        log('  NDI sources were found, but the NDI runtime library (libndi) is not installed,')
        log('  so they cannot be shown as tiles yet.')
    log('')


# ---------------------------------------------------------------- logins (shared by RTSP and ONVIF)
def digest_header(challenge, method, uri, user, password):
    """Authorization value answering one Digest challenge."""
    p = {k.lower(): (q if q is not None else v) for k, q, v in
         re.findall(r'(\w+)\s*=\s*(?:"([^"]*)"|([^,\s]+))', challenge)}
    algo = p.get('algorithm', 'MD5').upper()
    h = (lambda s: hashlib.sha256(s.encode()).hexdigest()) if algo.startswith('SHA-256') \
        else (lambda s: hashlib.md5(s.encode()).hexdigest())
    realm, nonce = p.get('realm', ''), p.get('nonce', '')
    ha1 = h('%s:%s:%s' % (user, realm, password))
    ha2 = h('%s:%s' % (method, uri))
    out = 'Digest username="%s", realm="%s", nonce="%s", uri="%s"' % (user.replace('"', '\\"'), realm, nonce, uri)
    qop = [q.strip() for q in p.get('qop', '').split(',') if q.strip()]
    if 'auth' in qop:
        cnonce = uuid.uuid4().hex[:16]
        response = h('%s:%s:00000001:%s:auth:%s' % (ha1, nonce, cnonce, ha2))
        out += ', qop=auth, nc=00000001, cnonce="%s"' % cnonce
    else:
        response = h('%s:%s:%s' % (ha1, nonce, ha2))
    out += ', response="%s"' % response
    if 'algorithm' in p:
        out += ', algorithm=%s' % p['algorithm']
    if 'opaque' in p:
        out += ', opaque="%s"' % p['opaque']
    return out


def auth_value(challenges, method, uri, user, password):
    digest = next((c for c in challenges if c.strip().lower().startswith('digest')), None)
    if digest:
        return digest_header(digest, method, uri, user, password)
    return 'Basic ' + base64.b64encode(('%s:%s' % (user, password)).encode()).decode()


def split_login(url):
    """rtsp://user:pass@host/path -> (rtsp://host/path, host, user, password)."""
    u = urlparse(url)
    try:
        port = u.port
    except ValueError:
        port = None
    host = u.hostname or ''
    if u.username is None:
        return url, host, None, None
    netloc = host + (':%d' % port if port else '')
    return urlunparse(u._replace(netloc=netloc)), host, unquote(u.username), unquote(u.password or '')


def inject(url, user, password):
    """Put a login into an address for ffmpeg, encoded so symbols in the password are safe."""
    if user is None:
        return url
    clean, host, _, _ = split_login(url)
    u = urlparse(clean)
    return urlunparse(u._replace(netloc='%s:%s@%s' % (quote(user, safe=''), quote(password, safe=''), u.netloc)))


def stream_key(url):
    """One key for the same RTSP stream however it is written (default port, ONVIF's extra options)."""
    try:
        u = urlparse(url)
        port = u.port
    except ValueError:
        return url
    if u.scheme.lower() not in ('rtsp', 'rtsps'):
        return url
    query = '&'.join(p for p in u.query.split('&') if p and p.split('=')[0].lower() not in ('unicast', 'proto'))
    return '%s://%s:%d%s?%s' % (u.scheme.lower(), (u.hostname or '').lower(), port or 554, u.path.rstrip('/'), query)


def url_host(url):
    try:
        return urlparse(url).hostname or ''
    except ValueError:
        return ''


# ---------------------------------------------------------------- RTSP: ask a device what it serves
def rtsp_describe(url, user=None, password=None, timeout=4.0):
    """DESCRIBE one address. Returns (status, sdp); status is None when nothing answered.

    Sends the login at most once, so a wrong password costs one failed attempt on the device.
    """
    u = urlparse(url)
    try:
        host, port = u.hostname, (u.port or 554)
    except ValueError:
        return None, ''
    if not host:
        return None, ''

    def connect():
        s = socket.create_connection((host, port), timeout=timeout)
        s.settimeout(timeout)
        return s

    def exchange(sock, cseq, auth):
        msg = 'DESCRIBE %s RTSP/1.0\r\nCSeq: %d\r\nUser-Agent: multiview\r\nAccept: application/sdp\r\n' % (url, cseq)
        if auth:
            msg += 'Authorization: %s\r\n' % auth
        sock.sendall((msg + '\r\n').encode())
        buf = b''
        while b'\r\n\r\n' not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                raise OSError('closed')
            buf += chunk
            if len(buf) > 65536:
                raise OSError('too long')
        head, _, rest = buf.partition(b'\r\n\r\n')
        lines = head.decode('latin-1').split('\r\n')
        m = re.match(r'RTSP/\d\.\d\s+(\d{3})', lines[0])
        if not m:
            raise OSError('not RTSP')
        hdrs = [(k.strip().lower(), v.strip()) for k, _, v in (ln.partition(':') for ln in lines[1:])]
        try:
            length = min(int(next((v for k, v in hdrs if k == 'content-length'), '0') or 0), 65536)
        except ValueError:
            length = 0
        while len(rest) < length:
            chunk = sock.recv(4096)
            if not chunk:
                break
            rest += chunk
        return int(m.group(1)), hdrs, rest[:length].decode('utf-8', 'replace')

    try:
        sock = connect()
    except OSError:
        return None, ''
    try:
        status, hdrs, body = exchange(sock, 1, None)
        if status == 401 and user is not None:
            challenges = [v for k, v in hdrs if k == 'www-authenticate']
            try:
                status, hdrs, body = exchange(sock, 2, auth_value(challenges, 'DESCRIBE', url, user, password))
            except OSError:
                # The device hung up after its challenge: answer it on a fresh connection.
                sock.close()
                sock = connect()
                status, hdrs, body = exchange(sock, 2, auth_value(challenges, 'DESCRIBE', url, user, password))
            if status == 401 and any('stale=true' in v.lower().replace('"', '') for k, v in hdrs
                                     if k == 'www-authenticate'):
                challenges = [v for k, v in hdrs if k == 'www-authenticate']
                status, hdrs, body = exchange(sock, 3, auth_value(challenges, 'DESCRIBE', url, user, password))
        return status, body
    except OSError:
        return None, ''
    finally:
        try:
            sock.close()
        except OSError:
            pass


def has_video(url, timeout=10):
    """True when ffmpeg gets a picture from this address. None when ffmpeg is not installed."""
    ffmpeg = shutil.which('ffmpeg')
    if not ffmpeg:
        return None
    try:
        r = subprocess.run([ffmpeg, '-nostdin', '-loglevel', 'error', '-rtsp_transport', 'tcp', '-i', url,
                            '-an', '-frames:v', '1', '-f', 'null', '-'],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout)
        return r.returncode == 0
    except (subprocess.TimeoutExpired, OSError):
        return False


def check_video(urls, user, password):
    """Which of these addresses give a picture, as a list of True/False/None."""
    if not urls:
        return []
    with cf.ThreadPoolExecutor(max_workers=min(4, len(urls))) as ex:
        return list(ex.map(lambda u: has_video(inject(u, user, password)), urls))


# Stream paths used by common makes. {n} is the camera number on a recorder.
RTSP_PATTERNS = [
    ('/cam/realmonitor?channel={n}&subtype=1', True),   # Dahua, Lorex, Amcrest
    ('/Streaming/Channels/{n}02', True),                # Hikvision
    ('/h264Preview_{n:02d}_sub', True),                 # Reolink
    ('/media/video2', False),                           # Uniview
    ('/axis-media/media.amp', False),                   # Axis
    ('/stream2', False), ('/stream1', False),           # Tapo and many others
    ('/live/ch00_1', False), ('/12', False), ('/11', False), ('/live', False), ('/', False),
]


def rtsp_guess(base, user, password, any_path=False):
    """Find working stream addresses by trying the paths common makes use. Returns (urls, error)."""
    if any_path:
        return [base + '/'], None
    for path, multi in RTSP_PATTERNS:
        first = base + path.format(n=1)
        status, sdp = rtsp_describe(first, user, password)
        if status is None:
            return [], 'unreachable'
        if status == 401:
            return [], 'auth'
        if status != 200 or 'm=video' not in sdp:
            continue
        urls = [first]
        if multi:
            rest = [base + path.format(n=n) for n in range(2, 17)]
            with cf.ThreadPoolExecutor(max_workers=8) as ex:
                ok = list(ex.map(lambda u: rtsp_describe(u, user, password)[0] == 200, rest))
            urls += [u for u, k in zip(rest, ok) if k]
        seen = check_video(urls, user, password)
        good = [u for u, k in zip(urls, seen) if k]
        return (good or urls), None
    return [], 'none'


# ---------------------------------------------------------------- ONVIF: ask a device for its stream addresses
WSSE = 'http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd'
WSU = 'http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd'
PW_DIGEST = 'http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0#PasswordDigest'
B64 = 'http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-soap-message-security-1.0#Base64Binary'
NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def soap(url, body, user=None, password=None, created=None, timeout=5):
    """POST one ONVIF request. Returns (http status or None, reply bytes)."""
    header = ''
    if user is not None:
        nonce = os.urandom(16)
        created = created or time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
        digest = base64.b64encode(hashlib.sha1(nonce + created.encode() + password.encode()).digest()).decode()
        header = ('<s:Header><Security s:mustUnderstand="1" xmlns="%s"><UsernameToken>'
                  '<Username>%s</Username><Password Type="%s">%s</Password>'
                  '<Nonce EncodingType="%s">%s</Nonce><Created xmlns="%s">%s</Created>'
                  '</UsernameToken></Security></s:Header>') % (
                      WSSE, xml_escape(user), PW_DIGEST, digest, B64, base64.b64encode(nonce).decode(), WSU, created)
    data = ('<?xml version="1.0" encoding="UTF-8"?><s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">'
            + header + '<s:Body>' + body + '</s:Body></s:Envelope>').encode()

    def post(extra):
        headers = {'Content-Type': 'application/soap+xml; charset=utf-8'}
        headers.update(extra)
        try:
            with NO_PROXY.open(urllib.request.Request(url, data, headers), timeout=timeout) as r:
                return r.status, r.read(1 << 20), r.headers
        except urllib.error.HTTPError as e:
            try:
                return e.code, e.read(1 << 20), e.headers
            except OSError:
                return e.code, b'', e.headers
        except (urllib.error.URLError, OSError, ValueError):
            return None, b'', None

    status, reply, hdrs = post({})
    if status == 401 and user is not None and hdrs is not None:
        # Some devices want the login at the HTTP level instead. Answer once, never in a loop.
        challenges = hdrs.get_all('WWW-Authenticate') or []
        if challenges:
            u = urlparse(url)
            uri = (u.path or '/') + ('?' + u.query if u.query else '')
            status, reply, hdrs = post({'Authorization': auth_value(challenges, 'POST', uri, user, password)})
    return status, reply


def xml_root(body):
    try:
        return ET.fromstring(body)
    except ET.ParseError:
        return None


def tag_name(el):
    return el.tag.rsplit('}', 1)[-1] if isinstance(el.tag, str) else ''


def find_all(node, name):
    return [e for e in node.iter() if tag_name(e) == name]


def first_text(node, name):
    for e in node.iter():
        if tag_name(e) == name and e.text and e.text.strip():
            return e.text.strip()
    return ''


def auth_fault(status, body):
    if status in (401, 403):
        return True
    low = body.lower()
    return any(k in low for k in (b'notauthorized', b'not authorized', b'failedauthentication',
                                  b'unauthorized', b'authority failure'))


def fix_host(url, ip):
    """Recorders often report an address from their own camera network; use the one we can reach."""
    u = urlparse(url.strip())
    try:
        port = u.port
    except ValueError:
        port = None
    return urlunparse(u._replace(netloc=ip + (':%d' % port if port else '')))


def onvif_time(url):
    """(device clock as a Created stamp, whether this address speaks ONVIF)."""
    status, body = soap(url, '<GetSystemDateAndTime xmlns="http://www.onvif.org/ver10/device/wsdl"/>', timeout=3)
    now = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
    if status is None or b'Envelope' not in body:
        return now, False
    root = xml_root(body)
    if root is not None:
        utc = next(iter(find_all(root, 'UTCDateTime')), None)
        if utc is not None:
            try:
                vals = tuple(int(first_text(utc, k)) for k in ('Year', 'Month', 'Day', 'Hour', 'Minute', 'Second'))
                return '%04d-%02d-%02dT%02d:%02d:%02dZ' % vals, True
            except ValueError:
                pass
    return now, True


def parse_profiles(body):
    root = xml_root(body)
    out = []
    if root is None:
        return out
    for p in find_all(root, 'Profiles'):
        token = p.get('token')
        if not token:
            continue
        vsc = next(iter(find_all(p, 'VideoSourceConfiguration')), None)
        enc = next(iter(find_all(p, 'VideoEncoderConfiguration') + find_all(p, 'VideoEncoder')), None)
        w = h = 0
        if enc is not None:
            try:
                w, h = int(first_text(enc, 'Width') or 0), int(first_text(enc, 'Height') or 0)
            except ValueError:
                pass
        source = first_text(vsc, 'SourceToken') if vsc is not None else ''
        out.append({'token': token, 'source': source or token, 'w': w, 'h': h})
    return out


def onvif_urls(dev):
    ip = dev['ip']
    if dev.get('web'):
        return [fix_host(dev['web'], ip)]
    urls = []
    for port in (80, 8000, 8080, 2020, 8899):
        try:
            socket.create_connection((ip, port), timeout=0.6).close()
        except OSError:
            continue
        urls.append('http://%s:%d/onvif/device_service' % (ip, port))
    return urls


STREAM_URI = ('<GetStreamUri xmlns="http://www.onvif.org/ver10/media/wsdl"><StreamSetup>'
              '<Stream xmlns="http://www.onvif.org/ver10/schema">RTP-Unicast</Stream>'
              '<Transport xmlns="http://www.onvif.org/ver10/schema"><Protocol>RTSP</Protocol></Transport>'
              '</StreamSetup><ProfileToken>%s</ProfileToken></GetStreamUri>')


def onvif_streams(dev, user, password):
    """One working stream address per camera, as the device itself reports them. Returns (urls, error)."""
    ip = dev['ip']
    for service in onvif_urls(dev):
        created, is_onvif = onvif_time(service)
        if not is_onvif:
            continue
        media = service
        status, body = soap(service, '<GetCapabilities xmlns="http://www.onvif.org/ver10/device/wsdl">'
                            '<Category>Media</Category></GetCapabilities>', user, password, created)
        if status == 200:
            root = xml_root(body)
            node = next(iter(find_all(root, 'Media')), None) if root is not None else None
            xaddr = first_text(node, 'XAddr') if node is not None else ''
            if xaddr.startswith('http'):
                media = fix_host(xaddr, ip)
        elif auth_fault(status, body):
            return [], 'auth'
        status, body = soap(media, '<GetProfiles xmlns="http://www.onvif.org/ver10/media/wsdl"/>',
                            user, password, created)
        if status != 200:
            if auth_fault(status, body):
                return [], 'auth'
            continue
        profiles = parse_profiles(body)
        if not profiles:
            continue
        # One entry per camera, smallest usable picture first: a multiview does not need the 4K stream.
        cams = {}
        for p in profiles:
            cams.setdefault(p['source'], []).append(p)
        cams = [sorted(v, key=lambda p: (p['h'] < 240, p['w'] * p['h'])) for v in list(cams.values())[:32]]

        def uri(profile):
            st, reply = soap(media, STREAM_URI % xml_escape(profile['token']), user, password, created)
            if st != 200:
                return None
            root = xml_root(reply)
            text = first_text(root, 'Uri') if root is not None else ''
            if not re.match(r'^rtsps?://', text, re.I):
                return None
            return split_login(fix_host(text, ip))[0]

        with cf.ThreadPoolExecutor(max_workers=4) as ex:
            small = list(ex.map(lambda c: uri(c[0]), cams))
        seen = dict(zip([u for u in small if u], check_video([u for u in small if u], user, password)))
        # A camera whose small stream gave no picture gets one more try on its next stream.
        again = [i for i, (cam, first) in enumerate(zip(cams, small))
                 if len(cam) > 1 and (not first or seen.get(first) is False)]
        with cf.ThreadPoolExecutor(max_workers=4) as ex:
            second = dict(zip(again, ex.map(lambda i: uri(cams[i][1]), again)))
        seen.update(zip([u for u in second.values() if u],
                        check_video([u for u in second.values() if u], user, password)))
        result = []
        for i, first in enumerate(small):
            if first and seen.get(first) is not False:
                result.append(first)
            elif second.get(i) and seen.get(second[i]) is not False:
                result.append(second[i])
        unverified = [u for u in small if u]
        if result or unverified:
            return (result or unverified[:16]), None
    return [], 'none'


def stream_names(dev, urls):
    base = re.sub(r'^General\s+', '', dev.get('name') or dev['ip']).strip() or dev['ip']
    if len(urls) == 1:
        return [{'name': base, 'url': urls[0]}]
    out = []
    for i, url in enumerate(urls, 1):
        m = (re.search(r'channel=(\d+)', url) or re.search(r'/Channels/(\d+)0\d', url)
             or re.search(r'Preview_(\d+)_', url))
        out.append({'name': '%s cam %d' % (base, int(m.group(1)) if m else i), 'url': url})
    return out


def discover_streams(dev, user=None, password=None):
    """Every camera a device serves, as [{'name', 'url'}], plus an error word when there are none."""
    ip = dev['ip']
    try:
        port = urlparse(dev.get('rtsp') or dev.get('address') or '').port or 554
    except ValueError:
        port = 554
    base = 'rtsp://%s:%d' % (ip, port)
    # One cheap request settles whether the login is accepted, before anything else uses it.
    status, _ = rtsp_describe('%s/multiview-%s' % (base, uuid.uuid4().hex[:8]), user, password)
    if status is None:
        return [], 'unreachable'
    if status == 401:
        return [], 'auth'
    urls, err = onvif_streams(dev, user, password)
    if not urls:
        urls, err2 = rtsp_guess(base, user, password, any_path=(status == 200))
        err = 'auth' if 'auth' in (err, err2) and not urls else err2
    if not urls:
        return [], err or 'none'
    return stream_names(dev, urls), None


ERRORS = {
    'auth': 'The device refused that username or password. Check them before trying again: '
            'many recorders lock the account for a while after about five wrong tries.',
    'unreachable': 'The device did not answer. Check that it is switched on and on this network.',
    'none': 'No video stream was found on this device. Check that RTSP or ONVIF is turned on in its network settings.',
}


# ---------------------------------------------------------------- what is on the wall (saved between runs)
class Store:
    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        self.data = {'sources': [], 'logins': {}, 'dismissed': [], 'known': {}, 'subnets': [], 'recordDir': '',
                     'ndiHosts': {}, 'recordNdi': 'stream'}
        try:
            with open(path) as f:
                saved = json.load(f)
            for key, default in self.data.items():
                if isinstance(saved.get(key), type(default)):
                    self.data[key] = saved[key]
        except (OSError, ValueError, AttributeError):
            pass

    def save(self):
        with self.lock:
            try:
                os.makedirs(os.path.dirname(self.path), mode=0o700, exist_ok=True)
                tmp = self.path + '.tmp'
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, 'w') as f:
                    json.dump(self.data, f, indent=1)
                os.replace(tmp, self.path)
            except OSError as e:
                log('Could not save settings to %s: %s' % (self.path, e))


STORE = Store(CONFIG)
SCAN = {'result': None, 'at': 0.0, 'busy': False}
SCAN_RUN = threading.Lock()
ANON_TRIED = {}        # device -> what trying it without a login gave, so each is tried once per run


TYPES = ('auto', 'mjpeg', 'snapshot', 'hls', 'whep', 'video', 'page')


def add_source(name, url, kind, type_='auto', auto=False):
    """Add a tile. Returns its name, or None when that address is already on the list."""
    with STORE.lock:
        for s in STORE.data['sources']:
            if stream_key(s['url']) == stream_key(url):
                return None
        STORE.data['sources'].append({'id': 's' + uuid.uuid4().hex[:10], 'name': name or url_host(url) or url,
                                      'url': url, 'kind': kind, 'type': type_, 'auto': bool(auto), 'hidden': False})
        return name or url


def add_manual(name, url, type_='auto'):
    url = (url or '').strip()
    if not url or len(url) > 2000:
        return
    if url.lower().startswith('ndi:'):
        kind = 'ndi'
    elif re.match(r'^rtsps?://', url, re.I):
        kind = 'rtsp'
        url, host, user, password = split_login(url)
        if user is not None and host:
            with STORE.lock:
                STORE.data['logins'][host] = {'user': user, 'password': password}
    else:
        kind = 'web'
    with STORE.lock:
        for s in STORE.data['sources']:
            if stream_key(s['url']) == stream_key(url):
                s['hidden'] = False
                return
    add_source((name or '').strip()[:120], url, kind, type_ if type_ in TYPES else 'auto')


def adopt(dev, streams):
    """Put a device's cameras on the wall. Returns the names that are new."""
    names = []
    with STORE.lock:
        for st in streams:
            if add_source(st['name'], st['url'], 'rtsp', auto=True):
                names.append(st['name'])
            else:
                for s in STORE.data['sources']:
                    if stream_key(s['url']) == stream_key(st['url']):
                        s['hidden'] = False
        STORE.data['known'][dev['ip']] = int(time.time())
        key = 'dev:' + dev['ip']
        if key in STORE.data['dismissed']:
            STORE.data['dismissed'].remove(key)
    return names


def auto_add(res):
    """After a scan: add everything that can be shown without asking the user anything."""
    added, todo, changed = [], [], False
    with STORE.lock:
        hosts = {url_host(s['url']) for s in STORE.data['sources']}
        ndi_ips = {r['ip'] for r in res['network'] if r['kind'] == 'ndi'}
        for r in res['network']:
            if r['kind'] == 'ndi':
                if STORE.data['ndiHosts'].get(r['name']) != r['ip']:
                    STORE.data['ndiHosts'][r['name']] = r['ip']
                    changed = True
                if add_source(r['name'], 'ndi:' + r['name'], 'ndi', auto=True):
                    added.append(r['name'])
            elif r['ip'] in ndi_ips:
                pass                   # the same camera is already on the wall over NDI
            elif (r['ip'] not in STORE.data['known'] and r['ip'] not in hosts and r['ip'] not in ANON_TRIED
                  and 'dev:' + r['ip'] not in STORE.data['dismissed']):
                todo.append(r)
    if todo:   # cameras that need no login can go straight on the wall
        with cf.ThreadPoolExecutor(max_workers=min(8, len(todo))) as ex:
            found = list(ex.map(lambda r: discover_streams(r), todo))
        for r, (streams, _) in zip(todo, found):
            ANON_TRIED[r['ip']] = _ or 'ok'
            if streams:
                added += adopt(r, streams)
    if added or changed:
        STORE.save()
    if added:
        log('Added: ' + ', '.join(added))
    return added


def refresh():
    """Scan now (or reuse a scan from the last few seconds) and add what was found."""
    with SCAN_RUN:
        if SCAN['result'] is not None and time.time() - SCAN['at'] < 5:
            return []
        SCAN['busy'] = True
        try:
            with STORE.lock:
                extra = list(STORE.data['subnets'])
            res = scan(extra)
            added = auto_add(res)
            SCAN['result'], SCAN['at'] = res, time.time()
        finally:
            SCAN['busy'] = False
    return added


def device_row(ip):
    for r in (SCAN['result'] or {}).get('network', []):
        if r['kind'] != 'ndi' and r['ip'] == ip:
            return r
    return None


def state(extra=None):
    """Everything the page needs. Never includes a password."""
    with STORE.lock:
        sources = [dict(s) for s in STORE.data['sources']]
        dismissed = set(STORE.data['dismissed'])
        known = set(STORE.data['known'])
        logins = set(STORE.data['logins'])
    res = SCAN['result'] or {}
    devices = []
    ndi_ips = {r['ip'] for r in res.get('network', []) if r['kind'] == 'ndi'}
    for r in res.get('network', []):
        if r['kind'] == 'ndi' or r['ip'] in ndi_ips:    # an NDI camera's other streams are not listed a second time
            continue
        cams = sum(1 for s in sources if url_host(s['url']) == r['ip'])
        devices.append({'ip': r['ip'], 'name': r['name'], 'kind': r['kind'], 'cameras': cams,
                        'status': 'ok' if (r['ip'] in known or cams) else
                                  'login' if ANON_TRIED.get(r['ip'], 'auth') == 'auth' else 'none',
                        'hasLogin': r['ip'] in logins,
                        'dismissed': ('dev:' + r['ip']) in dismissed})
    with STORE.lock:
        extra_nets = list(STORE.data['subnets'])
        record_ndi = STORE.data['recordNdi']
    out = {'sources': sources, 'devices': devices, 'subnets': res.get('subnets', []),
           'scanned': SCAN['result'] is not None, 'scanning': SCAN['busy'],
           'extraSubnets': extra_nets, 'recordDir': record_dir(), 'recordNdi': record_ndi,
           'recording': rec_state()}
    out.update(extra or {})
    return out


def sign_in(ip, user, password):
    """Use a login typed in the page to find a device's cameras. Returns (new names, error text)."""
    dev = device_row(ip) or {'kind': 'rtsp', 'name': ip, 'ip': ip, 'address': 'rtsp://%s:554/' % ip}
    streams, err = discover_streams(dev, user, password)
    if not streams:
        return [], ERRORS.get(err, ERRORS['none'])
    with STORE.lock:
        STORE.data['logins'][ip] = {'user': user, 'password': password}
        names = adopt(dev, streams)
        STORE.save()
    log('Signed in to %s: %d camera(s)' % (ip, len(streams)))
    return names, None


def with_login(url):
    with STORE.lock:
        login = STORE.data['logins'].get(url_host(url))
    if not login:
        return url
    return inject(url, login.get('user', ''), login.get('password', ''))


# ---------------------------------------------------------------- start at login, apps menu
def desktop_paths():
    config = os.environ.get('XDG_CONFIG_HOME') or os.path.expanduser('~/.config')
    data = os.environ.get('XDG_DATA_HOME') or os.path.expanduser('~/.local/share')
    return os.path.join(config, 'autostart', 'multiview.desktop'), os.path.join(data, 'applications', 'multiview.desktop')


def desktop_entry(background):
    def q(s):
        for ch in ('\\', '"', '`', '$'):
            s = s.replace(ch, '\\' + ch)
        return '"' + s.replace('%', '%%') + '"'
    lines = ['[Desktop Entry]', 'Type=Application', 'Name=Multiview', 'Comment=Every camera on one screen',
             'Exec=%s %s%s' % (q(sys.executable or 'python3'), q(os.path.abspath(__file__)),
                               ' --background' if background else ''),
             'Icon=camera-video', 'Terminal=false', 'Categories=AudioVideo;Video;']
    if background:
        lines.append('X-GNOME-Autostart-enabled=true')
    return '\n'.join(lines) + '\n'


def autostart_on():
    return os.path.exists(desktop_paths()[0])


def set_autostart(on):
    auto, menu = desktop_paths()
    for path, background in ((auto, True), (menu, False)):
        if on:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, 'w') as f:
                f.write(desktop_entry(background))
        else:
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
    return autostart_on()


# ---------------------------------------------------------------- RTSP to browser
def ffmpeg_cmd(ffmpeg, url):
    return [ffmpeg, '-nostdin', '-loglevel', 'error', '-rtsp_transport', 'tcp', '-i', url,
            '-an', '-vf', 'fps=15,scale=-2:540', '-q:v', '6', '-f', 'mpjpeg', 'pipe:1']


# ---------------------------------------------------------------- NDI to browser
# Uses the NDI runtime library (libndi) if it is installed on this computer.
class NDISource(ctypes.Structure):
    _fields_ = [('p_ndi_name', ctypes.c_char_p), ('p_url_address', ctypes.c_char_p)]


class NDIRecvCreate(ctypes.Structure):
    _fields_ = [('source_to_connect_to', NDISource), ('color_format', ctypes.c_int),
                ('bandwidth', ctypes.c_int), ('allow_video_fields', ctypes.c_bool),
                ('p_ndi_recv_name', ctypes.c_char_p)]


class NDIVideoFrame(ctypes.Structure):
    _fields_ = [('xres', ctypes.c_int), ('yres', ctypes.c_int), ('FourCC', ctypes.c_int),
                ('frame_rate_N', ctypes.c_int), ('frame_rate_D', ctypes.c_int),
                ('picture_aspect_ratio', ctypes.c_float), ('frame_format_type', ctypes.c_int),
                ('timecode', ctypes.c_int64), ('p_data', ctypes.c_void_p),
                ('line_stride_in_bytes', ctypes.c_int), ('p_metadata', ctypes.c_void_p),
                ('timestamp', ctypes.c_int64)]


NDI_FRAME_VIDEO, NDI_FRAME_ERROR = 1, 4
NDI_UYVY = (0x59565955, 0x41565955)   # 'UYVY', and 'UYVA' whose first plane is the same UYVY picture
_ndi = {'lib': None, 'tried': False}
_ndi_lock = threading.Lock()


def ndi_lib():
    """Load libndi once. Returns None when the NDI runtime is not installed."""
    with _ndi_lock:
        if _ndi['tried']:
            return _ndi['lib']
        _ndi['tried'] = True
        names = ['libndi.so.6', 'libndi.so.5', 'libndi.so.4', 'libndi.so']
        dirs = [os.environ.get(v) for v in ('NDI_RUNTIME_DIR_V6', 'NDI_RUNTIME_DIR_V5',
                                            'NDI_RUNTIME_DIR_V4', 'NDI_RUNTIME_DIR_V3')]
        dirs += ['/usr/local/lib', '/usr/lib', '/usr/lib64', '/usr/lib/x86_64-linux-gnu',
                 '/usr/lib/aarch64-linux-gnu', os.path.expanduser('~/.local/lib')]
        candidates = [os.environ.get('NDI_LIB')] + names
        candidates += [os.path.join(d, n) for d in dirs if d for n in names]
        for path in candidates:
            if not path:
                continue
            try:
                lib = ctypes.CDLL(path)
                lib.NDIlib_initialize.restype = ctypes.c_bool
                lib.NDIlib_recv_create_v3.restype = ctypes.c_void_p
                lib.NDIlib_recv_create_v3.argtypes = [ctypes.POINTER(NDIRecvCreate)]
                lib.NDIlib_recv_capture_v2.restype = ctypes.c_int
                lib.NDIlib_recv_capture_v2.argtypes = [ctypes.c_void_p, ctypes.POINTER(NDIVideoFrame),
                                                       ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32]
                lib.NDIlib_recv_free_video_v2.restype = None
                lib.NDIlib_recv_free_video_v2.argtypes = [ctypes.c_void_p, ctypes.POINTER(NDIVideoFrame)]
                lib.NDIlib_recv_destroy.restype = None
                lib.NDIlib_recv_destroy.argtypes = [ctypes.c_void_p]
                if not lib.NDIlib_initialize():
                    continue
            except (OSError, AttributeError):
                continue
            _ndi['lib'] = lib
            break
        return _ndi['lib']


def ndi_address(name):
    """Current ip:port of an NDI source, looked up fresh because the port changes when the sender restarts."""
    try:
        with STORE.lock:
            ip = STORE.data['ndiHosts'].get(name)
        if ip:                         # asking the camera itself is quick, and works across networks
            addr = mdns_ask(ip, name)
            if addr:
                return addr
        for row in mdns_discover(interfaces(), wait=1.2):
            if row['kind'] == 'ndi' and row['name'] == name and ':' in row['address']:
                return row['address']
    except Exception:
        pass
    return None


NDI_STREAM_PATHS = ('/stream1', '/stream2', '/live', '/media/video1', '/')


def ndi_direct_stream(name, describe=None, address=None):
    """The RTSP address of the camera behind an NDI source, when it also offers its own stream. None otherwise.
    Recording that stream costs almost nothing here and keeps every frame; decoding 4K NDI does not."""
    addr = (address or ndi_address)(name)
    if not addr:
        return None
    base = 'rtsp://%s:554' % addr.rsplit(':', 1)[0]
    with STORE.lock:
        login = STORE.data['logins'].get(url_host(base + '/')) or {}
    for path in NDI_STREAM_PATHS:
        status, sdp = (describe or rtsp_describe)(base + path, login.get('user'), login.get('password'), timeout=2.0)
        if status is None or status == 401:
            return None
        if status == 200 and 'm=video' in sdp:
            return base + path
    return None


def ndi_ffmpeg_cmd(ffmpeg, width, height, full=False):
    """Raw frames in, browser pictures out. full keeps the source's own size (an enlarged tile)."""
    cmd = [ffmpeg, '-loglevel', 'error', '-f', 'rawvideo', '-pix_fmt', 'uyvy422' if full else 'bgr0',
           '-video_size', '%dx%d' % (width, height), '-framerate', '15', '-i', 'pipe:0', '-an']
    if full:
        cmd += ['-q:v', '5']
    else:
        cmd += ['-vf', 'scale=-2:min(540\\,ih)', '-q:v', '6']
    return cmd + ['-f', 'mpjpeg', 'pipe:1']


# ---------------------------------------------------------------- NDI PTZ control
# One video-less receiver per camera carries the commands. Page convention: pan +1 is right,
# tilt +1 is up, zoom +1 is in. A camera that is not told to keep moving is stopped.
NDI_BANDWIDTH_METADATA_ONLY = -10
PTZ_STALE = 1.0           # seconds a move lasts without being repeated
PTZ_IDLE = 60             # seconds before an unused control link is closed
PTZ_LINKS = {}            # NDI source name -> PTZLink
PTZ_LOCK = threading.Lock()
_ptz_opening = {}         # NDI source name -> lock, so each camera is opened only once


def ndi_ptz_api(lib):
    """Declare libndi's PTZ functions. False when this library does not have them."""
    handle, number = ctypes.c_void_p, ctypes.c_float
    try:
        for name, args in (('is_supported', []), ('pan_tilt_speed', [number, number]),
                           ('zoom_speed', [number]), ('auto_focus', []),
                           ('recall_preset', [ctypes.c_int, number]), ('store_preset', [ctypes.c_int])):
            func = getattr(lib, 'NDIlib_recv_ptz_' + name)
            func.restype = ctypes.c_bool
            func.argtypes = [handle] + args
    except AttributeError:
        return False
    return True


def clamp_speed(v):
    """A speed from the page, held to -1..1. ValueError for anything that is not a real number."""
    if isinstance(v, bool) or not isinstance(v, (int, float)) or (isinstance(v, float) and not math.isfinite(v)):
        raise ValueError('speed must be a number')
    return float(max(-1, min(1, v)))


def preset_index(n):
    """Presets 1-9 on the page are 0-8 to NDI."""
    if type(n) is not int or not 1 <= n <= 9:
        raise ValueError('preset must be 1 to 9')
    return n - 1


class PTZLink:
    """The control connection to one camera. Safe to use from several threads; does nothing once closed."""

    def __init__(self, lib, recv, pump=True):
        self.lib, self.recv = lib, recv
        self.lock = threading.RLock()
        self.closed = self.moving = False
        self.last_move = 0.0
        self.last_used = time.monotonic()
        self.pumping = pump
        if pump:
            threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self):
        """Keep reading, so the camera's PTZ-supported flag arrives. Destroys the receiver when closed."""
        try:
            while not self.closed:
                if self.lib.NDIlib_recv_capture_v2(self.recv, None, None, None, 500) == NDI_FRAME_ERROR:
                    time.sleep(0.5)
        finally:
            with self.lock:
                self.closed = True
                self.lib.NDIlib_recv_destroy(self.recv)

    def _call(self, func, *args):
        with self.lock:
            if self.closed:
                return False
            self.last_used = time.monotonic()
            return bool(getattr(self.lib, 'NDIlib_recv_ptz_' + func)(self.recv, *args))

    def supported(self):
        return self._call('is_supported')

    def move(self, pan, tilt, zoom):
        pan, tilt, zoom = clamp_speed(pan), clamp_speed(tilt), clamp_speed(zoom)
        with self.lock:
            if self.closed:
                return False
            moving = bool(pan or tilt or zoom)
            self.moving = self.moving or moving
            self.last_move = time.monotonic()
            panned = self._call('pan_tilt_speed', -pan, tilt)    # libndi's pan is +1 = left
            zoomed = self._call('zoom_speed', zoom)
            if not moving and panned and zoomed:
                self.moving = False     # a stop that was not sent is retried by the watchdog
            return panned and zoomed

    def stop(self):
        return self.move(0, 0, 0)

    def focus(self):
        return self._call('auto_focus')

    def recall(self, n):
        return self._call('recall_preset', preset_index(n), 1.0)

    def store(self, n):
        return self._call('store_preset', preset_index(n))

    def stop_if_stale(self, now):
        with self.lock:
            if self.moving and now - self.last_move > PTZ_STALE:
                used = self.last_used
                self.stop()
                self.last_used = used       # stopping on our own is not use

    def close(self):
        with self.lock:
            if self.closed:
                return
            if self.moving:
                self.stop()
            self.closed = True
            if not self.pumping:            # otherwise _pump destroys it, after its current capture
                self.lib.NDIlib_recv_destroy(self.recv)


def ndi_control_recv(name):
    """A receiver that carries no video, only commands. None when it cannot be opened."""
    lib = ndi_lib()
    if not lib or not ndi_ptz_api(lib):
        return None
    cfg = NDIRecvCreate()
    cfg.source_to_connect_to.p_ndi_name = name.encode()
    addr = ndi_address(name)
    if addr:
        cfg.source_to_connect_to.p_url_address = addr.encode()
    cfg.bandwidth = NDI_BANDWIDTH_METADATA_ONLY
    cfg.allow_video_fields = False
    cfg.p_ndi_recv_name = b'Multiview PTZ'
    return lib.NDIlib_recv_create_v3(ctypes.byref(cfg)) or None


def ptz_link(name, open_recv=ndi_control_recv):
    """The control link for a camera, opened on first use. None when it cannot be opened."""
    with PTZ_LOCK:
        opening = _ptz_opening.setdefault(name, threading.Lock())
    with opening:                   # opening takes a second or more; PTZ_LOCK stays free for the watchdog
        with PTZ_LOCK:
            link = PTZ_LINKS.get(name)
            if link and not link.closed:
                link.last_used = time.monotonic()
                return link
            PTZ_LINKS.pop(name, None)       # closed: its reader thread died, so open a fresh one
        recv = open_recv(name)
        if not recv:
            return None
        link = PTZLink(ndi_lib(), recv)
        with PTZ_LOCK:
            PTZ_LINKS[name] = link
        return link


def ptz_tick(now):
    """Stop cameras that were not told to keep moving, and close links nobody is using."""
    with PTZ_LOCK:
        idle = [PTZ_LINKS.pop(name) for name, link in list(PTZ_LINKS.items()) if now - link.last_used > PTZ_IDLE]
        links = list(PTZ_LINKS.values())
    for link in links:
        link.stop_if_stale(now)
    for link in idle:
        link.close()


def ptz_watchdog():
    while True:
        time.sleep(0.25)
        try:
            ptz_tick(time.monotonic())
        except Exception as e:      # this thread must not die: it is what stops a runaway camera
            log('PTZ watchdog: %s' % e)


@atexit.register
def ptz_stop_all():
    """Stop every moving camera and close all links, when the helper exits."""
    with PTZ_LOCK:
        links = list(PTZ_LINKS.values())
        PTZ_LINKS.clear()
    for link in links:
        link.close()


def ptz_command(src_id, req, link_for=ptz_link, wait=3.0):
    """Carry out one PTZ request from the page. Returns (HTTP status, reply).
    A status request gives the camera up to `wait` seconds to say that it can move."""
    with STORE.lock:
        src = next((dict(s) for s in STORE.data['sources'] if s['id'] == src_id), None)
    if not src:
        return 404, {'error': 'No such camera.'}
    if src['kind'] != 'ndi':
        return 400, {'error': 'Only NDI cameras can be moved.'}
    op = req.get('op')
    if op not in ('status', 'move', 'stop', 'focus', 'recall', 'store'):
        return 400, {'error': 'Unknown PTZ command.'}
    link = link_for(src['url'][4:].lstrip('/'))
    if not link:
        return 503, {'error': 'Could not open a control connection to this camera.'}
    if op == 'status':      # on a new link the camera's flag takes a moment to arrive
        deadline = time.monotonic() + wait
        supported = link.supported()
        while not supported and time.monotonic() < deadline:
            time.sleep(0.1)
            supported = link.supported()
        return 200, {'supported': supported}
    try:
        if op == 'move':
            sent = link.move(req.get('pan'), req.get('tilt'), req.get('zoom'))
        elif op in ('recall', 'store'):
            sent = getattr(link, op)(req.get('n'))
        else:
            sent = getattr(link, op)()
    except ValueError as e:
        return 400, {'error': str(e)}
    if not sent:
        return 502, {'error': 'The camera is not answering.'}
    return 200, {'ok': True}


# ---------------------------------------------------------------- sound: levels and listening
class NDIAudioFrame(ctypes.Structure):
    _fields_ = [('sample_rate', ctypes.c_int), ('no_channels', ctypes.c_int), ('no_samples', ctypes.c_int),
                ('timecode', ctypes.c_int64), ('p_data', ctypes.c_void_p), ('channel_stride_in_bytes', ctypes.c_int),
                ('p_metadata', ctypes.c_void_p), ('timestamp', ctypes.c_int64)]


NDI_FRAME_AUDIO = 2
NDI_BANDWIDTH_AUDIO_ONLY = 10
NDI_GAIN = 1.0         # measured: these cameras send NDI sound at the same level as their own stream (full scale 1.0)
AUDIO_IDLE = 5.0       # a tap nobody has asked about for this long is closed
AUDIO_RETRY = 20.0     # a source whose sound could not be opened is left alone for this long
NET_KINDS = ('rtsp', 'ndi')


def find_source(sid):
    with STORE.lock:
        return next((dict(s) for s in STORE.data['sources'] if s['id'] == sid), None)


def ndi_name(src):
    return src['url'][4:].lstrip('/')


def ndi_audio_api(lib):
    """Declare libndi's audio call. False when this library does not have it."""
    try:
        lib.NDIlib_recv_free_audio_v2.restype = None
        lib.NDIlib_recv_free_audio_v2.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    except AttributeError:
        return False
    return True


def ndi_recv(name, bandwidth, color_format=0, label=b'Multiview'):
    """Open an NDI receiver. None when the library is missing or the source cannot be opened."""
    lib = ndi_lib()
    if not lib:
        return None
    cfg = NDIRecvCreate()
    cfg.source_to_connect_to.p_ndi_name = name.encode()
    addr = ndi_address(name)
    if addr:
        cfg.source_to_connect_to.p_url_address = addr.encode()
    cfg.color_format = color_format
    cfg.bandwidth = bandwidth
    cfg.allow_video_fields = False
    cfg.p_ndi_recv_name = label
    return lib.NDIlib_recv_create_v3(ctypes.byref(cfg)) or None


def pcm_peak(samples):
    """Largest sample of an array of floats, 0.0 for silence or nonsense."""
    if not samples:
        return 0.0
    peak = max(max(samples), -min(samples))
    return peak if 0.0 <= peak < 1e6 else 0.0


def ndi_pcm(frame):
    """One NDI audio frame as (rate, channels, interleaved float32 bytes, peak). At most two channels are kept."""
    n, ch = frame.no_samples, frame.no_channels
    if not frame.p_data or n <= 0 or ch <= 0 or frame.sample_rate <= 0:
        return None
    stride = frame.channel_stride_in_bytes or n * 4
    use = min(ch, 2)
    planes = [array.array('f', ctypes.string_at(frame.p_data + c * stride, n * 4)) for c in range(use)]
    peak = max(pcm_peak(p) for p in planes)
    if use == 1:
        return frame.sample_rate, 1, planes[0].tobytes(), peak
    out = array.array('f', bytes(n * 8))
    out[0::2], out[1::2] = planes[0], planes[1]
    return frame.sample_rate, 2, out.tobytes(), peak


class AudioTap:
    """The sound of one source, decoded once and shared by its level meter and anyone listening."""

    def __init__(self, src, start=True):
        self.src = src
        self.gain = NDI_GAIN if src['kind'] == 'ndi' else 1.0
        self.rate = self.channels = None
        self.peak = None               # loudest sample since the last look; None until sound arrives
        self.asked = time.time()
        self.ended = None
        self.listeners = set()
        self.lock = threading.Lock()
        self.stopping = threading.Event()
        self.proc = None
        if start:
            threading.Thread(target=self._run, daemon=True).start()

    def feed(self, rate, channels, data, peak):
        with self.lock:
            self.rate, self.channels = rate, channels
            self.peak = max(self.peak or 0.0, peak * self.gain)
            for q in self.listeners:
                try:
                    q.put_nowait(data)
                except queue.Full:
                    pass           # a listener that fell behind skips ahead

    def take_level(self):
        with self.lock:
            level = self.peak
            if level is not None:
                self.peak = 0.0
            return level

    def _run(self):
        try:
            if self.src['kind'] == 'ndi':
                self._ndi()
            else:
                self._rtsp()
        except Exception:
            pass
        finally:
            with self.lock:
                self.ended = time.time()
                for q in self.listeners:
                    try:
                        q.put_nowait(None)
                    except queue.Full:
                        pass

    def _ndi(self):
        lib = ndi_lib()
        if not lib or not ndi_audio_api(lib):
            return
        recv = ndi_recv(ndi_name(self.src), NDI_BANDWIDTH_AUDIO_ONLY, label=b'Multiview audio')
        if not recv:
            return
        frame = NDIAudioFrame()
        try:
            while not self.stopping.is_set():
                kind = lib.NDIlib_recv_capture_v2(recv, None, ctypes.addressof(frame), None, 500)
                if kind == NDI_FRAME_ERROR:
                    break
                if kind != NDI_FRAME_AUDIO:
                    continue
                try:
                    pcm = ndi_pcm(frame)
                finally:
                    lib.NDIlib_recv_free_audio_v2(recv, ctypes.addressof(frame))
                if pcm:
                    self.feed(*pcm)
        finally:
            lib.NDIlib_recv_destroy(recv)

    def _rtsp(self):
        ffmpeg = shutil.which('ffmpeg')
        if not ffmpeg:
            return
        self.proc = spawn([ffmpeg, '-nostdin', '-loglevel', 'error', '-rtsp_transport', 'tcp',
                           '-i', with_login(self.src['url']), '-vn', '-f', 'f32le', '-ar', '48000', '-ac', '2',
                           'pipe:1'], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            while not self.stopping.is_set():
                chunk = self.proc.stdout.read(19200)        # a twentieth of a second
                chunk = chunk[:len(chunk) - len(chunk) % 8]
                if not chunk:
                    break
                self.feed(48000, 2, chunk, pcm_peak(array.array('f', chunk)))
        finally:
            reap(self.proc)

    def close(self):
        self.stopping.set()
        proc = self.proc
        if proc is not None:
            try:
                proc.kill()
            except OSError:
                pass


AUDIO = {}             # source id -> AudioTap
AUDIO_LOCK = threading.Lock()


def audio_tap(sid, make=AudioTap):
    """The tap for a source, opened on first use. None for a source that has no sound to offer."""
    src = find_source(sid)
    if not src or src['kind'] not in NET_KINDS:
        return None
    now = time.time()
    with AUDIO_LOCK:
        tap = AUDIO.get(sid)
        if tap is not None and tap.ended is not None:
            if now - tap.ended < AUDIO_RETRY:
                return None
            tap = None
        if tap is None:
            tap = AUDIO[sid] = make(src)
        tap.asked = now
        return tap


def audio_tick(now):
    """Close taps nobody is watching or listening to."""
    with AUDIO_LOCK:
        idle = [(sid, tap) for sid, tap in AUDIO.items()
                if not tap.listeners and now - tap.asked > (AUDIO_RETRY if tap.ended is not None else AUDIO_IDLE)]
        for sid, _ in idle:
            del AUDIO[sid]
    for _, tap in idle:
        tap.close()


def audio_levels(ids):
    out = {}
    for sid in ids[:64]:
        tap = audio_tap(sid)
        out[sid] = tap.take_level() if tap else None
    return out


def housekeeping():
    while True:
        time.sleep(1.0)
        try:
            audio_tick(time.time())
        except Exception:
            pass


# ---------------------------------------------------------------- recording
DEFAULT_RECORD_DIR = os.path.join(os.path.expanduser('~'), 'Videos', 'Multiview')


def record_dir():
    with STORE.lock:
        return STORE.data['recordDir'] or DEFAULT_RECORD_DIR


def check_record_dir(text):
    """A folder typed by the user as (absolute path, error text or None). Empty means the default folder."""
    text = (text or '').strip()
    if not text:
        return '', None
    path = os.path.abspath(os.path.expanduser(text))
    try:
        os.makedirs(path, exist_ok=True)
    except OSError as e:
        return '', 'Could not use that folder: %s' % (e.strerror or e)
    if not os.access(path, os.W_OK):
        return '', 'That folder cannot be written to.'
    return path, None


def rec_path(name, folder=None, now=None):
    """Where a new recording of this camera goes. Never an existing file."""
    folder = folder or record_dir()
    os.makedirs(folder, exist_ok=True)
    safe = re.sub(r'[^\w.\- ()]+', '_', name or '').strip(' ._')[:80] or 'camera'
    base = '%s %s' % (safe, time.strftime('%Y-%m-%d %H.%M.%S', time.localtime(now)))
    path, n = os.path.join(folder, base + '.mkv'), 1
    while os.path.exists(path):
        n += 1
        path = os.path.join(folder, '%s (%d).mkv' % (base, n))
    return path


def drain(q, f):
    """Write what a queue hands over until it hands over None."""
    try:
        while True:
            data = q.get()
            if data is None:
                break
            f.write(data)
    except (OSError, ValueError):
        pass
    finally:
        try:
            f.close()
        except OSError:
            pass


def offer(q, data):
    try:
        q.put_nowait(data)
    except queue.Full:
        pass               # the disk or the encoder cannot keep up: drop this piece rather than stall the camera


class Recording:
    """One camera being written to a file until stop() is called or the camera goes away."""

    def __init__(self, src, path):
        self.src, self.path = src, path
        self.since = time.time()
        self.error = None
        self.done = False
        self.via = 'stream' if src['kind'] == 'rtsp' else 'ndi'
        self.stopping = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        try:
            ffmpeg = shutil.which('ffmpeg')
            if not ffmpeg:
                raise RuntimeError('ffmpeg is not installed.')
            if self.src['kind'] == 'ndi':
                with STORE.lock:
                    prefer = STORE.data['recordNdi'] != 'ndi'
                direct = ndi_direct_stream(ndi_name(self.src)) if prefer else None
                if direct:
                    self.via = 'stream'
                    try:
                        self._rtsp(ffmpeg, direct)
                    except RuntimeError:
                        direct = None          # the stream gave nothing after all: use NDI
                if not direct and not self.stopping.is_set():
                    self.via = 'ndi'
                    self._ndi(ffmpeg)
            else:
                self._rtsp(ffmpeg, self.src['url'])
            if not self.stopping.is_set():
                self.error = 'The camera stopped sending, so the recording ended.'
        except Exception as e:
            self.error = str(e) or 'The recording failed.'
        finally:
            self.done = True

    def _finish(self, proc, interrupt):
        """Let ffmpeg close the file properly."""
        if proc.poll() is None and interrupt:
            try:
                proc.send_signal(signal.SIGINT)
            except OSError:
                pass
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        PROCS.discard(proc)

    def _rtsp(self, ffmpeg, url):
        """The camera's own stream, copied as it is: no quality is lost and little work is done."""
        proc = spawn([ffmpeg, '-nostdin', '-loglevel', 'error', '-y', '-rtsp_transport', 'tcp',
                      '-i', with_login(url), '-map', '0:v:0', '-map', '0:a?', '-c', 'copy',
                      '-f', 'matroska', self.path], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL)
        try:
            while proc.poll() is None and not self.stopping.wait(0.5):
                pass
        finally:
            self._finish(proc, interrupt=True)
        if not self.stopping.is_set() and not (os.path.exists(self.path) and os.path.getsize(self.path)):
            raise RuntimeError('No video from this camera, so nothing was recorded.')

    def _ndi(self, ffmpeg):
        """The source's full-size picture and its sound, encoded here (NDI has no file format of its own)."""
        lib = ndi_lib()
        if not lib:
            raise RuntimeError('The NDI runtime library (libndi) is not installed.')
        sound = ndi_audio_api(lib)
        recv = ndi_recv(ndi_name(self.src), 100, color_format=100, label=b'Multiview recorder')
        if not recv:
            raise RuntimeError('Could not open this NDI source.')
        video, audio = NDIVideoFrame(), NDIAudioFrame()
        proc = size = fmt = first_sound = seen = None
        vq, aq, writers = queue.Queue(6), queue.Queue(400), []
        deadline = time.time() + 10
        try:
            while not self.stopping.is_set():
                kind = lib.NDIlib_recv_capture_v2(recv, ctypes.byref(video),
                                                  ctypes.addressof(audio) if sound else None, None, 500)
                if kind == NDI_FRAME_ERROR:
                    break
                if kind == NDI_FRAME_AUDIO:
                    try:
                        pcm = ndi_pcm(audio)
                    finally:
                        lib.NDIlib_recv_free_audio_v2(recv, ctypes.addressof(audio))
                    if pcm and proc is None:
                        first_sound = first_sound or pcm[:2]
                    elif pcm and pcm[:2] == fmt:
                        offer(aq, pcm[2])
                elif kind == NDI_FRAME_VIDEO:
                    try:
                        w, h, stride = video.xres, video.yres, video.line_stride_in_bytes
                        if not video.p_data or w <= 0 or h <= 0:
                            continue
                        if video.FourCC not in NDI_UYVY:
                            raise RuntimeError('This NDI source sends a picture format that cannot be recorded here.')
                        if proc is None:
                            seen = seen or time.time()
                            if sound and first_sound is None and time.time() - seen < 1.5:
                                continue       # give the sound a moment to show up before the file is laid out
                            size, fmt = (w, h), first_sound
                            proc, pipes = self._encoder(ffmpeg, w, h, fmt)
                            for q, f in zip((vq, aq), pipes):
                                t = threading.Thread(target=drain, args=(q, f), daemon=True)
                                t.start()
                                writers.append((q, t))
                        elif (w, h) != size:
                            break              # the camera changed its picture size: end this file cleanly
                        row = w * 2
                        if stride <= row:
                            offer(vq, ctypes.string_at(video.p_data, row * h))
                        else:
                            raw = ctypes.string_at(video.p_data, stride * h)
                            offer(vq, b''.join(raw[y * stride:y * stride + row] for y in range(h)))
                    finally:
                        lib.NDIlib_recv_free_video_v2(recv, ctypes.byref(video))
                elif proc is None and time.time() > deadline:
                    raise RuntimeError('No video from this NDI source, so nothing was recorded.')
                if proc is not None and proc.poll() is not None:
                    raise RuntimeError('The recording stopped by itself. Check that the disk is not full.')
        finally:
            lib.NDIlib_recv_destroy(recv)
            for q, t in writers:
                try:
                    q.put(None, timeout=5)
                except queue.Full:
                    if proc is not None:
                        proc.kill()
            for q, t in writers:
                t.join(timeout=10)
            if proc is not None:
                self._finish(proc, interrupt=False)

    def _encoder(self, ffmpeg, w, h, fmt):
        """Start ffmpeg for raw pictures on its standard input and, when there is sound, raw sound on a second pipe."""
        cmd = [ffmpeg, '-nostdin', '-loglevel', 'error', '-y',
               '-thread_queue_size', '64', '-use_wallclock_as_timestamps', '1',
               '-f', 'rawvideo', '-pix_fmt', 'uyvy422', '-video_size', '%dx%d' % (w, h), '-i', 'pipe:0']
        fds = ()
        if fmt:
            r, wr = os.pipe()
            fds = (r,)
            cmd += ['-thread_queue_size', '256', '-use_wallclock_as_timestamps', '1',
                    '-f', 'f32le', '-ar', str(fmt[0]), '-ac', str(fmt[1]), '-i', 'pipe:%d' % r]
        cmd += ['-c:v', 'libx264', '-preset', 'ultrafast', '-crf', '21', '-pix_fmt', 'yuv420p', '-fps_mode', 'vfr']
        if fmt:
            cmd += ['-af', 'volume=%g,aresample=async=1000' % NDI_GAIN, '-c:a', 'aac', '-b:a', '192k']
        cmd += ['-f', 'matroska', self.path]
        proc = spawn(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, pass_fds=fds)
        pipes = [proc.stdin]
        if fmt:
            os.close(r)
            pipes.append(os.fdopen(wr, 'wb'))
        return proc, pipes

    def stop(self):
        self.stopping.set()

    def wait(self, timeout=30):
        self.thread.join(timeout=timeout)


RECS = {}              # source id -> Recording
REC_LOCK = threading.Lock()


def rec_start(sid, make=Recording):
    """Start recording a source. Returns an error text, or None."""
    src = find_source(sid)
    if not src or src['kind'] not in NET_KINDS:
        return 'Only network and NDI cameras can be recorded.'
    with REC_LOCK:
        cur = RECS.get(sid)
        if cur is not None and not cur.done:
            return None
        try:
            path = rec_path(src.get('name') or sid)
        except OSError as e:
            return 'Could not write to %s: %s' % (record_dir(), e.strerror or e)
        RECS[sid] = make(src, path)
    log('Recording %s to %s' % (src.get('name') or sid, path))
    return None


def rec_stop(sids=None, wait=True):
    """Stop these recordings (all of them when sids is None) and wait until their files are closed."""
    with REC_LOCK:
        recs = [RECS.pop(sid) for sid in list(RECS) if sids is None or sid in sids]
    for rec in recs:
        rec.stop()
    if wait:
        for rec in recs:
            rec.wait()


def rec_state():
    with REC_LOCK:
        return {sid: {'since': int(rec.since), 'file': rec.path, 'error': rec.error, 'done': rec.done,
                      'via': rec.via}
                for sid, rec in RECS.items()}


@atexit.register
def rec_stop_all():
    rec_stop()


# ---------------------------------------------------------------- the local web server
class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.0'
    stream_ports = []

    def log_message(self, *args):
        pass

    def local_host(self):
        return (self.headers.get('Host') or '').rsplit(':', 1)[0].lower() in ('localhost', '127.0.0.1')

    def allowed(self):
        """Only this computer's own browser, on this page, may use the helper."""
        return self.local_host() and self.headers.get('Sec-Fetch-Site', 'none') in ('none', 'same-origin', 'same-site')

    def send_json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def info(self):
        return {'helper': True, 'version': API_VERSION, 'ffmpeg': bool(shutil.which('ffmpeg')),
                'ndi': bool(ndi_lib()), 'streamPorts': self.stream_ports,
                'autostart': autostart_on(), 'canAutostart': sys.platform.startswith('linux')}

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == '/api/ping' and self.local_host():      # lets the page, opened as a file, see that we are running
            self.send_response(204)
            self.send_header('Cache-Control', 'no-store')
            return self.end_headers()
        if not (self.allowed() or (u.path in ('/', '/index.html') and self.local_host())):
            return self.send_error(403)
        if u.path in ('/', '/index.html'):
            try:
                with open(PAGE, 'rb') as f:
                    body = f.read()
            except OSError:
                return self.send_error(500, 'camera-multiview.html must sit next to multiview.py')
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif u.path == '/api/info':
            self.send_json(self.info())
        elif u.path == '/api/state':
            self.send_json(state())
        elif u.path == '/api/stream':
            query = parse_qs(u.query)
            self.stream(query.get('id', [''])[0], full=query.get('full', [''])[0] == '1')
        elif u.path == '/api/levels':
            ids = [i for i in parse_qs(u.query).get('ids', [''])[0].split(',') if i]
            self.send_json({'levels': audio_levels(ids), 'recording': rec_state()})
        elif u.path == '/api/audio':
            self.audio(parse_qs(u.query).get('id', [''])[0])
        elif u.path == '/api/ptz':
            code, reply = ptz_command(parse_qs(u.query).get('id', [''])[0], {'op': 'status'})
            self.send_json(reply, code)
        else:
            self.send_error(404)

    def do_POST(self):
        # Changes are accepted from the multiview page only: the header below cannot be sent by another site.
        origin = self.headers.get('Origin')
        if not self.allowed() or (origin and origin not in ORIGINS) or self.headers.get('X-Multiview') != '1':
            return self.send_error(403)
        try:
            length = int(self.headers.get('Content-Length') or 0)
            req = json.loads(self.rfile.read(length) or b'{}') if 0 <= length <= 262144 else None
        except ValueError:
            req = None
        if not isinstance(req, dict):
            return self.send_error(400)
        path = urlparse(self.path).path
        if path == '/api/ptz':      # answers with its own result, not the wall's state
            code, reply = ptz_command(req.get('id'), req)
            return self.send_json(reply, code)
        extra = {}

        def text(key, limit=300):
            v = req.get(key)
            return v.strip()[:limit] if isinstance(v, str) else ''

        if path == '/api/scan':
            extra['added'] = refresh()
        elif path == '/api/login':
            ip = text('ip')
            user, password = req.get('user'), req.get('password')
            if not re.match(r'^[A-Za-z0-9.\-]{1,253}$', ip) or not isinstance(user, str) or not isinstance(password, str):
                return self.send_error(400)
            added, error = sign_in(ip, user.strip()[:200], password[:200])
            extra = {'added': added, 'error': error} if error else {'added': added}
        elif path == '/api/add':
            add_manual(text('name'), text('url', 2000), text('type'))
            STORE.save()
        elif path == '/api/import':
            for s in (req.get('sources') or [])[:200]:
                if isinstance(s, dict) and isinstance(s.get('url'), str):
                    add_manual(s.get('name') if isinstance(s.get('name'), str) else '', s['url'],
                               s.get('type') if isinstance(s.get('type'), str) else 'auto')
            STORE.save()
        elif path in ('/api/remove', '/api/hide', '/api/rename'):
            with STORE.lock:
                for s in list(STORE.data['sources']):
                    if s['id'] != req.get('id'):
                        continue
                    if path == '/api/remove':
                        STORE.data['sources'].remove(s)
                    elif path == '/api/hide':
                        s['hidden'] = bool(req.get('hidden'))
                    elif text('name', 120):
                        s['name'] = text('name', 120)
                STORE.save()
        elif path == '/api/dismiss':
            key = 'dev:' + text('ip')
            with STORE.lock:
                if req.get('on') and key not in STORE.data['dismissed']:
                    STORE.data['dismissed'].append(key)
                elif not req.get('on') and key in STORE.data['dismissed']:
                    STORE.data['dismissed'].remove(key)
                STORE.save()
        elif path == '/api/record':
            on = bool(req.get('on'))
            if req.get('all'):
                with STORE.lock:
                    ids = [s['id'] for s in STORE.data['sources'] if s['kind'] in NET_KINDS and not s['hidden']]
            else:
                ids = [text('id')]
            if on:
                errors = [e for e in (rec_start(i) for i in ids) if e]
                if errors:
                    extra['error'] = errors[0]
            else:
                rec_stop(None if req.get('all') else ids)
        elif path == '/api/settings':
            if isinstance(req.get('subnets'), str):
                nets, error = parse_subnets(req['subnets'][:400])
                if error:
                    extra['error'] = error
                else:
                    with STORE.lock:
                        STORE.data['subnets'] = nets
                        STORE.save()
                    SCAN['at'] = 0.0           # the next scan must not reuse the last one
            if req.get('recordNdi') in ('stream', 'ndi'):
                with STORE.lock:
                    STORE.data['recordNdi'] = req['recordNdi']
                    STORE.save()
            if isinstance(req.get('recordDir'), str) and 'error' not in extra:
                folder, error = check_record_dir(req['recordDir'][:500])
                if error:
                    extra['error'] = error
                else:
                    with STORE.lock:
                        STORE.data['recordDir'] = folder
                        STORE.save()
        elif path == '/api/autostart':
            try:
                extra['autostart'] = set_autostart(bool(req.get('on')))
            except OSError as e:
                extra = {'autostart': autostart_on(), 'error': 'Could not change the startup setting: %s' % e}
        else:
            return self.send_error(404)
        self.send_json(state(extra))

    def stream(self, sid, full=False):
        with STORE.lock:
            src = next((dict(s) for s in STORE.data['sources'] if s['id'] == sid), None)
        if not src:
            return self.send_error(404, 'no such source')
        if src['kind'] == 'ndi':
            return self.ndi(src['url'][4:].lstrip('/'), full)
        if src['kind'] == 'rtsp':
            return self.mjpeg(with_login(src['url']))
        self.send_error(400, 'this source plays in the browser directly')

    def audio(self, sid):
        """A source's sound as raw float samples, for the page to play. Ends when the page stops reading."""
        tap = audio_tap(sid)
        if not tap:
            return self.send_error(404, 'no sound from this source')
        q = queue.Queue(100)
        with tap.lock:
            tap.listeners.add(q)
        try:
            deadline = time.time() + 6
            while tap.rate is None and tap.ended is None and time.time() < deadline:
                time.sleep(0.1)
            if tap.rate is None:
                return self.send_error(502, 'no sound from this source')
            self.send_response(200)
            self.send_header('Content-Type', 'application/octet-stream')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Audio-Rate', str(tap.rate))
            self.send_header('X-Audio-Channels', str(tap.channels))
            self.send_header('X-Audio-Gain', '%g' % tap.gain)
            self.end_headers()
            while True:
                data = q.get(timeout=5)
                if data is None:
                    break
                self.wfile.write(data)
        except (queue.Empty, BrokenPipeError, ConnectionResetError, OSError, ValueError):
            pass
        finally:
            with tap.lock:
                tap.listeners.discard(q)

    def start_stream(self):
        self.send_response(200)
        self.send_header('Content-Type', 'multipart/x-mixed-replace;boundary=ffmpeg')
        self.send_header('Cache-Control', 'no-store')
        origin = self.headers.get('Origin', '')
        if origin in ORIGINS:
            self.send_header('Access-Control-Allow-Origin', origin)
        self.end_headers()

    def pump(self, proc):
        """Copy ffmpeg's output to the browser until either side stops."""
        try:
            while True:
                chunk = proc.stdout.read1(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError, OSError, ValueError):
            pass
        finally:
            proc.kill()

    def ndi(self, name, full=False):
        """full: the source's main stream at its own size (costly to decode), used for one enlarged tile."""
        if not name or len(name) > 255:
            return self.send_error(400, 'missing NDI source name')
        lib = ndi_lib()
        if not lib:
            return self.send_error(503, 'NDI runtime library (libndi) not found')
        ffmpeg = shutil.which('ffmpeg')
        if not ffmpeg:
            return self.send_error(503, 'ffmpeg is not installed')
        cfg = NDIRecvCreate()
        cfg.source_to_connect_to.p_ndi_name = name.encode()
        addr = ndi_address(name)
        if addr:
            cfg.source_to_connect_to.p_url_address = addr.encode()
        if full:
            cfg.color_format = 100    # fastest: UYVY, no colour conversion in libndi
            cfg.bandwidth = 100       # highest: the source's main stream
        else:
            cfg.color_format = 0      # BGRX / BGRA
            cfg.bandwidth = 0         # lowest: the source's small preview stream
        cfg.allow_video_fields = False
        cfg.p_ndi_recv_name = b'Multiview'
        recv = lib.NDIlib_recv_create_v3(ctypes.byref(cfg))
        if not recv:
            return self.send_error(502, 'could not open this NDI source')
        frame = NDIVideoFrame()
        proc = worker = size = None
        last = 0.0
        deadline = time.time() + 8
        try:
            while True:
                kind = lib.NDIlib_recv_capture_v2(recv, ctypes.byref(frame), None, None, 1000)
                if kind == NDI_FRAME_ERROR:
                    break
                if kind != NDI_FRAME_VIDEO:
                    if proc is None and time.time() > deadline:
                        break
                    if proc is not None and proc.poll() is not None:
                        break
                    continue
                try:
                    now = time.time()
                    w, h, stride = frame.xres, frame.yres, frame.line_stride_in_bytes
                    if now - last < 1 / 16 or not frame.p_data or w <= 0 or h <= 0:
                        continue
                    last = now
                    if full and frame.FourCC not in NDI_UYVY:
                        break  # a pixel layout this helper does not convert
                    if size is None:
                        size = (w, h)
                        proc = spawn(ndi_ffmpeg_cmd(ffmpeg, w, h, full), stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                        self.start_stream()
                        worker = threading.Thread(target=self.pump, args=(proc,), daemon=True)
                        worker.start()
                    elif (w, h) != size:
                        break  # picture size changed; the page reconnects
                    row = w * (2 if full else 4)
                    if stride <= row:
                        data = ctypes.string_at(frame.p_data, row * h)
                    else:
                        raw = ctypes.string_at(frame.p_data, stride * h)
                        data = b''.join(raw[y * stride:y * stride + row] for y in range(h))
                    proc.stdin.write(data)
                finally:
                    lib.NDIlib_recv_free_video_v2(recv, ctypes.byref(frame))
        except (BrokenPipeError, ConnectionResetError, OSError, ValueError):
            pass
        finally:
            lib.NDIlib_recv_destroy(recv)
            if proc is not None:
                reap(proc)
                if worker is not None:
                    worker.join(timeout=2)
        if proc is None:
            try:
                self.send_error(502, 'no video from this NDI source')
            except OSError:
                pass

    def mjpeg(self, url):
        if not re.match(r'^rtsps?://\S+$', url):
            return self.send_error(400, 'only rtsp:// addresses')
        ffmpeg = shutil.which('ffmpeg')
        if not ffmpeg:
            return self.send_error(503, 'ffmpeg is not installed')
        proc = spawn(ffmpeg_cmd(ffmpeg, url), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            first = proc.stdout.read(1)
            if not first:
                return self.send_error(502, 'no video from this address')
            self.start_stream()
            self.wfile.write(first)
            while True:
                chunk = proc.stdout.read1(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            reap(proc)


def running_helper():
    """The answer of a helper that already holds our port, or None."""
    try:
        with NO_PROXY.open('http://127.0.0.1:%d/api/info' % PORT, timeout=2) as r:
            info = json.loads(r.read(65536))
        return info if isinstance(info, dict) and info.get('helper') else None
    except (urllib.error.URLError, OSError, ValueError):
        return None


def ignore_exit_signals():
    """A second signal must not cut short the camera stops made on the way out."""
    for name in ('SIGTERM', 'SIGHUP', 'SIGINT'):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), signal.SIG_IGN)


def exit_on_signal(*_):
    ignore_exit_signals()
    sys.exit(0)


def serve(open_browser=True):
    if not os.path.exists(PAGE):
        sys.exit('camera-multiview.html must sit in the same folder as multiview.py (%s).' % HERE)
    url = 'http://localhost:%d/' % PORT
    try:
        main = ThreadingHTTPServer(('127.0.0.1', PORT), Handler)
    except OSError:
        other = running_helper()
        if other and other.get('version', 1) >= API_VERSION:
            if open_browser:
                webbrowser.open(url)
            log('Multiview is already running at %s' % url)
            return
        if other:
            sys.exit('An older Multiview helper is still running. Stop it (Ctrl+C in its terminal), then start this one again.')
        sys.exit('Port %d is in use by another program, so Multiview cannot start.' % PORT)
    main.daemon_threads = True
    for port in range(PORT + 1, PORT + 1 + STREAM_PORTS):
        try:
            extra = ThreadingHTTPServer(('127.0.0.1', port), Handler)
        except OSError:
            continue
        extra.daemon_threads = True
        Handler.stream_ports.append(port)
        threading.Thread(target=extra.serve_forever, daemon=True).start()
    log('Multiview running at %s   (Ctrl+C to stop)' % url)
    signal.signal(signal.SIGTERM, exit_on_signal)             # stop cleanly at logout too
    if hasattr(signal, 'SIGHUP') and signal.getsignal(signal.SIGHUP) != signal.SIG_IGN:    # not under nohup
        signal.signal(signal.SIGHUP, exit_on_signal)          # and when its terminal is closed
    threading.Thread(target=ptz_watchdog, daemon=True).start()
    threading.Thread(target=housekeeping, daemon=True).start()
    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        main.serve_forever()
    except KeyboardInterrupt:
        ignore_exit_signals()
        log('\nStopped.')


if __name__ == '__main__':
    if '--scan' in sys.argv:
        log('Scanning this computer and the local network...')
        print_table(scan())
    elif '--install' in sys.argv:
        set_autostart(True)
        log('Multiview is now in your apps menu and will start by itself when you log in.')
        serve(open_browser=True)
    elif '--uninstall' in sys.argv:
        set_autostart(False)
        log('Removed Multiview from the apps menu and from startup.')
    else:
        serve(open_browser=not ({'--background', '--no-browser'} & set(sys.argv)))
