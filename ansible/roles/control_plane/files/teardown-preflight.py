"""SEC-65: compare the running kube-1 layout twice; no teardown or RPC."""

from contextlib import contextmanager
from hashlib import sha256
from ipaddress import IPv4Address
import json
import os
from pathlib import Path
import re
import stat
import sys
import time

DATA = '/var/lib/etcd'
KUBE = '/etc/kubernetes'
PENDING = '/run/kube-sec65-control-plane-teardown.pending'
TAG = 'preflight-teardown-control-plane'
SUCCESS = 'SEC65_KUBE1_LOCAL_LAYOUT_ONLY — teardown NO-GO'
UUID = r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}'


class Refusal(ValueError):
    pass


def need(ok, msg):
    if not ok:
        raise Refusal(msg)


def overlap(a, b):
    return a == b or a.startswith(b.rstrip('/') + '/') or b.startswith(a.rstrip('/') + '/')


def mount_fence(text, device):
    def decode(value):
        value = re.sub(r'\\([0-7]{3})', lambda m: chr(int(m[1], 8)), value)
        need(value.startswith('/') and (value == '/' or all(p not in ('', '.', '..') for p in value[1:].split('/'))),
             'chemin mountinfo non canonique')
        return value

    entries = []
    for line in text.splitlines():
        left, right = line.split(' - ', 1)
        mid, _, dev, root, target, *_ = left.split()
        fs, _, _ = right.split()
        entries.append((mid, dev, decode(root), decode(target), fs))
    roots = [m for m in entries if m[3] == '/']
    need(len(roots) == 1 and roots[0][1:4] == (device, '/', '/') and roots[0][4] in ('xfs', 'ext4'),
         'support racine du lab non reconnu')
    need(len({m[0] for m in entries}) == len(entries), 'mountinfo ambigu')
    for mount in entries:
        if mount == roots[0]:
            continue
        _, dev, root, target, _ = mount
        need(not any(overlap(target, p) for p in (DATA, KUBE)), 'montage sur le périmètre')
        need(dev != device or not any(overlap(root, p) for p in (DATA, KUBE)), 'alias du périmètre')


@contextmanager
def path_fd(parent, path, owner, directory=True):
    """Walk only the named components, without following a symlink."""
    fd = os.open(parent, os.O_PATH | os.O_DIRECTORY)
    try:
        components = path.lstrip('/').split('/')
        for i, component in enumerate(components):
            last = i == len(components) - 1
            new = os.open(component, os.O_NOFOLLOW | os.O_PATH, dir_fd=fd)
            os.close(fd)
            fd = new
            s = os.fstat(fd)
            is_dir = directory or not last
            need((stat.S_ISDIR(s.st_mode) if is_dir else stat.S_ISREG(s.st_mode) and s.st_nlink == 1)
                 and s.st_uid == owner and not s.st_mode & 0o022, 'type, lien ou propriétaire refusé')
        yield fd
    finally:
        os.close(fd)


def identity(s):
    return s.st_dev, s.st_ino


class Host:
    def __init__(self, root=Path('/'), owner=0):
        self.root, self.owner = root, owner

    def path(self, path):
        return self.root / path.lstrip('/')

    def process(self, name):
        matches = []
        for p in self.path('/proc').iterdir():
            if not p.name.isascii() or not p.name.isdecimal():
                continue
            try:
                if (p / 'comm').read_text().strip() == name:
                    matches.append(p)
            except FileNotFoundError:
                continue  # Unrelated process exited during enumeration.
        need(len(matches) == 1, 'processus absent ou non unique : ' + name)
        p = matches[0]
        start = (p / 'stat').read_text().rsplit(')', 1)[1].split()[19]
        need(start.isdecimal() and os.readlink(p / 'exe').rsplit('/', 1)[-1] == name,
             'processus non identifié : ' + name)
        netns = identity((p / 'ns/net').stat())
        need(netns == identity(self.path('/proc/1/ns/net').stat()), 'namespace réseau non local')
        args = (p / 'cmdline').read_bytes().decode('utf-8').split('\0')
        need(args[-1] == '' and args[0].rsplit('/', 1)[-1] == name, 'commande du processus ambiguë')
        flags = {}
        for arg in args[1:-1]:
            key, sep, value = arg.partition('=')
            need(sep and re.fullmatch(r'--[a-z][a-z0-9-]*', key) and key not in flags,
                 'commande du processus ambiguë')
            flags[key] = value
        return p, start, netns, flags

    def observe(self, node, ip, ca_digest):
        mounts = self.path('/proc/self/mountinfo').read_text()
        mount_fence(mounts, node['root_dev'])
        dev = self.root.stat().st_dev
        need(f'{os.major(dev)}:{os.minor(dev)}' == node['root_dev'] and
             self.path('/sys/class/dmi/id/product_uuid').read_text().strip().lower() == node['uuid'] and
             self.path('/proc/sys/kernel/random/boot_id').read_text().strip() == node['boot'], 'VM, boot ou support différent')
        need(identity(self.path('/proc/self/ns/mnt').stat()) == identity(self.path('/proc/1/ns/mnt').stat()),
             'namespace de montage non hôte')
        need(not os.path.lexists(self.path(PENDING)), 'ancienne tentative à réconcilier ; ne pas relancer')
        etcd = self.process('etcd')
        api = self.process('kube-apiserver')
        local, peer = f'https://{ip}:2379', f'https://{ip}:2380'
        e, a = etcd[3], api[3]
        need(a.get('--etcd-servers') == 'https://127.0.0.1:2379' and '--etcd-servers-overrides' not in a
             and a.get('--advertise-address') == ip, 'etcd externe ou API hors lab')
        listen = e.get('--listen-client-urls', '').split(',')
        need(e.get('--name') == node['kubelet_name'] and e.get('--data-dir') == DATA
             and e.get('--advertise-client-urls') == local
             and len(listen) == 2 and set(listen) == {local, 'https://127.0.0.1:2379'}
             and e.get('--initial-cluster') == f'{node["kubelet_name"]}={peer}'
             and e.get('--initial-advertise-peer-urls') == peer and e.get('--listen-peer-urls') == peer
             and not any(k in ('--config-file', '--wal-dir') or k.startswith('--discovery') for k in e),
             'arguments etcd hors profil local')
        with path_fd(self.root, DATA, self.owner) as host, \
                path_fd(etcd[0] / 'root', DATA, self.owner) as container:
            s = os.fstat(host)
            need(s.st_dev == dev and identity(s) == identity(os.fstat(container)), 'data-dir du processus différent du chemin hôte')
            data_id = identity(s)
        paths = []
        for dest, directory in ((DATA + '/member/snap/db', False), (DATA + '/member/wal', True),
                                (KUBE + '/manifests/etcd.yaml', False), (KUBE + '/manifests/kube-apiserver.yaml', False)):
            with path_fd(self.root, dest, self.owner, directory) as fd:
                s = os.fstat(fd)
                need(s.st_dev == dev, 'support différent dans le périmètre')
                if dest.startswith(DATA + '/'):
                    with path_fd(etcd[0] / 'root', dest, self.owner, directory) as member:
                        need(identity(os.fstat(member)) == identity(s), 'sous-chemin etcd différent du chemin hôte')
                paths.append(identity(s))
        with path_fd(self.root, KUBE + '/pki/ca.crt', self.owner, False) as fd:
            s = os.fstat(fd)
            need(s.st_dev == dev and 0 < s.st_size <= 65536, 'certificat public non admissible')
            # Reopen the checked inode, not the original path.
            with open(f'/proc/self/fd/{fd}', 'rb') as cert:
                public = cert.read(65537)
            need(len(public) == s.st_size and sha256(public).hexdigest() == ca_digest, 'CA publique différente du lab')
            paths.append(identity(s))
        need(self.path('/proc/self/mountinfo').read_text() == mounts, 'montages modifiés pendant le contrôle')
        return mounts, etcd, api, data_id, paths


def preflight(host, tag, node, plan, ip):
    need(tag == TAG and node == 'kube-1', 'phase ou cible hors préflight kube-1')
    need(str(IPv4Address(ip)) == ip, 'adresse IPv4 approuvée invalide')
    roles = {'kube-1': 'control-plane', 'kube-2': 'worker', 'kube-3': 'worker'}
    nodes = plan['nodes']
    need(set(nodes) == set(roles), 'inventaire du plan hors lab')
    for n, role in roles.items():
        o = nodes[n]
        need(o['role'] == role and all(re.fullmatch(UUID, o[k]) for k in ('uuid', 'boot'))
             and re.fullmatch(r'[1-9][0-9]*:[0-9]+', o['root_dev'])
             and re.fullmatch(r'[a-z0-9][a-z0-9.-]{0,252}', o['kubelet_name']), 'identité du plan hors lab')
    need(all(len({n[k] for n in nodes.values()}) == 3 for k in ('uuid', 'boot', 'kubelet_name')),
         'identités du plan non distinctes')
    ca = plan['ca_file_sha256']
    need(re.fullmatch(r'[a-f0-9]{64}', ca), 'empreinte publique de CA invalide')
    start, end = plan['not_before'], plan['not_after']
    need(type(start) is int and type(end) is int and 0 < end - start <= 3600, 'fenêtre du plan invalide')
    since = time.monotonic()
    need(start <= time.time() < end, 'hors fenêtre SEC-65')
    left = host.observe(nodes[node], ip, ca)
    right = host.observe(nodes[node], ip, ca)
    need(left == right, 'observations divergentes ; ne pas conclure')
    need(time.monotonic() - since < 15 and start <= time.time() < end, 'observations périmées')


def main():
    try:
        need(os.getuid() == os.geteuid() == 0 and os.environ.get('SUDO_USER') == 'ec2-user',
             'exiger sudo local depuis ec2-user')
        tag, node, raw, ip = sys.argv[1:]
        preflight(Host(), tag, node, json.loads(raw), ip)
        print(SUCCESS)
    except Refusal as exc:
        sys.exit('SEC65 REFUS : ' + str(exc))
    except (ValueError, KeyError, TypeError, IndexError, OSError) as exc:
        # Do not echo argv, environment, paths or file contents from exceptions.
        sys.exit('SEC65 REFUS : observation impossible (' + type(exc).__name__ + ')')


if __name__ == '__main__':
    main()
