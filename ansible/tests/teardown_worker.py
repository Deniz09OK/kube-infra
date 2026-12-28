#!/usr/bin/env python3
"""Exercise the worker cutover with a real scratch FS and a strict CLI fence."""

from hashlib import sha256
import os
from pathlib import Path
import re
import shutil
import socket
import stat
import subprocess as sp
import tempfile
import time
import unittest
from unittest.mock import patch

ANSIBLE = Path(__file__).resolve().parents[1]
SCRIPT = ANSIBLE / 'roles/workers/files/teardown-worker.py'
API = '10.0.0.98:6443'
CLEAN = ('/usr/bin/kubeadm', 'reset', 'phase', 'cleanup-node', '--cert-dir=/etc/kubernetes/pki',
         '--cri-socket=unix:///run/containerd/containerd.sock', '--cleanup-tmp-dir=false')
PROPS = ('LoadState,ActiveState,SubState,MainPID,ControlPID,ExecStop,ExecStopPost,'
         'RequiredBy,RequisiteOf,BoundBy,ConsistsOf,PropagatesStopTo')
CRI = ('/usr/bin/crictl', '-D=false', '-r', 'unix:///run/containerd/containerd.sock',
       '-i', 'unix:///run/containerd/containerd.sock')
CONFIG = ('/usr/bin/kubectl', '--kubeconfig=/etc/kubernetes/kubelet.conf', 'config', 'view', '--minify',
          r'-o=jsonpath={.clusters[0].cluster.server}{"\n"}{.users[0].user.client-certificate}')
CERT = ('/usr/bin/openssl', 'x509', '-in', '/var/lib/kubelet/pki/kubelet-client-current.pem', '-noout',
        '-subject', '-nameopt', 'RFC2253')
PEM = '/var/lib/kubelet/pki/kubelet-client-current.pem'
PENDING = 'run/kube-sec65-worker-teardown.pending'


def load(source):
    ns = {'__name__': 'worker_fixture'}
    exec(compile(source, str(SCRIPT), 'exec'), ns)
    return ns


def plan(path, version='1.30.14'):
    dev = path.stat().st_dev
    return {'authorization': 'SEC-65:lab-disposable-no-backup',
            'cluster_version': version,
            'maintenance': 'native-release-and-protected-host-paths-reviewed',
            'ca_file_sha256': sha256(b'sentinel').hexdigest(),
            'not_before': int(time.time()) - 10, 'not_after': int(time.time()) + 600,
            'nodes': {f'kube-{n}': {'uuid': f'e0000000-0000-0000-0000-00000000000{n}',
                                   'boot': f'b0000000-0000-0000-0000-00000000000{n}',
                                   'kubelet_name': f'old-node-{n}', 'role': 'worker' if n > 1 else 'control-plane',
                                   'root_dev': f'{os.major(dev)}:{os.minor(dev)}'} for n in range(1, 4)}}


def write(path, contents=''):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(contents)


def modern_kubelet(root):
    """What a 1.37.4 kubelet adds to a 1.30.14 one, spelled out apart from the implementation."""
    base = root / 'var/lib/kubelet'
    for name in ('image_manager/pulling', 'image_manager/pulled', 'pods-api'):
        (base / name).mkdir(parents=True, mode=0o700)
    for name in ('allocated_pods_state', 'actuated_pods_state', 'dra_manager_state',
                 'image_manager/pulled/sha256-' + 'ab' * 32):
        write(base / name, 'state')
    # A socket node is enough here: nothing connects to it, and bind() would exceed sun_path.
    os.mknod(base / 'pods-api/pods-api.sock', 0o600 | stat.S_IFSOCK)


def records(node):
    """Relevé d'une VM en 1.37.4 (type mode uid liens chemin) : {chemin: (type, mode)}, parents d'abord."""
    tree, base = {}, None
    for line in (ANSIBLE / f'tests/releves/kubelet-1.37.4-{node}.txt').read_text().splitlines()[2:]:
        if line.startswith('## '):
            base = {'cni': '', 'etcd': 'var/lib/etcd'}.get(line.split()[1], line.split()[1].strip('/'))
            continue
        kind, mode, uid, links, *name = line.split(' ', 4)
        assert uid == '0' and (kind == 'd' or links == '1'), line
        tree['/'.join(part.strip('/') for part in (base, *name) if part)] = kind, int(mode, 8)
    return tree


def lay_records(root, node, released):
    """Rebuild the recorded tree; `released`: once the kubelet has removed every pod but the static ones."""
    for path in ('var/lib/kubelet', 'var/lib/cni', 'etc/kubernetes'):
        shutil.rmtree(root / path, ignore_errors=True)
    tree = {path: entry for path, entry in records(node).items()
            if not (released and re.match(r'var/lib/kubelet/pods/[0-9a-f]{8}-', path))}
    pem = next(path for path in tree if re.search(r'/kubelet-client-\d', path))
    for path, (kind, mode) in tree.items():
        target = root / path
        if kind == 'd':
            target.mkdir(parents=True, exist_ok=True)
        elif kind == 'f' and not target.exists():
            write(target, 'sentinel')
        elif kind == 's':
            os.mknod(target, stat.S_IFSOCK | 0o600)
        elif kind == 'l':
            target.symlink_to('/' + pem)
            continue
        target.chmod(mode)
    return tree


class Fixture:
    def __init__(self, base, node, source):
        self.base, self.node, self.code = base, node, load(source)
        self.fd = os.open(base, os.O_DIRECTORY | os.O_RDONLY)
        self.root = Path(f'/proc/self/fd/{self.fd}')  # Keep the fixture AF_UNIX path below sun_path's bound.
        self.host = self.code['Host'](self.root, os.getuid())
        self.plan = plan(base)
        identity = self.plan['nodes'][node]
        write(base / 'sys/class/dmi/id/product_uuid', identity['uuid'] + '\n')
        write(base / 'proc/sys/kernel/random/boot_id', identity['boot'] + '\n')
        mount = base / 'proc/self/mountinfo'
        self.mounts = (f"29 1 {identity['root_dev']} / / rw - xfs /dev/uninformative rw\n"
                       '35 29 0:27 / /run rw - tmpfs tmpfs rw\n'
                       '77 29 0:88 / /mnt/efs rw - nfs4 127.0.0.1:/ rw\n')
        write(mount, self.mounts)
        for path in ('proc/self/ns', 'proc/1/ns', f'proc/{os.getpid()}/ns'):
            (base / path).mkdir(parents=True, exist_ok=True)
        write(base / 'proc/self/ns/mnt')
        for pid in (1, os.getpid()):
            os.link(base / 'proc/self/ns/mnt', base / f'proc/{pid}/ns/mnt')
        for path in ('etc/kubernetes/kubelet.conf', 'etc/kubernetes/pki/ca.crt', 'var/lib/kubelet/config.yaml',
                     'var/lib/kubelet/kubeadm-flags.env', 'var/lib/kubelet/pki/kubelet-client-2026-03-01-00-00-00.pem',
                     'mnt/efs/owned', 'etc/cni/net.d/keep', 'var/lib/containerd/keep', 'etc/amazon/ssm/keep'):
            write(base / path, 'sentinel')
        (base / 'etc/kubernetes/manifests').mkdir()
        # Laissés par kubelet 1.30 et par Calico sur les VM réelles.
        (base / 'var/lib/kubelet/checkpoints').mkdir(mode=0o700)
        (base / 'var/lib/cni/networks').mkdir(parents=True)
        (base / 'var/lib/kubelet/pki/kubelet-client-current.pem').symlink_to('kubelet-client-2026-03-01-00-00-00.pem')
        (base / 'run/containerd').mkdir(parents=True)
        self.server = socket.socket(socket.AF_UNIX)
        self.server.bind(str(self.root / 'run/containerd/containerd.sock'))
        self.server.listen(16)
        self.calls = []
        self.fault = ''
        self.binary = 'v1.30.14'
        self.nread = 0

    def close(self):
        if self.fd is not None:
            self.server.close()
            os.close(self.fd)
            self.fd = None

    def run(self, args, **kw):
        assert kw == {'check': True, 'capture_output': True, 'text': True, 'timeout': 60 if args == CLEAN else 8,
                      'stdin': sp.DEVNULL, 'env': {'PATH': '/usr/bin:/usr/sbin', 'LC_ALL': 'C', 'HOME': '/'}}
        assert isinstance(args, tuple)
        self.calls.append(args)
        if args == ('/usr/bin/systemctl', 'show', '--all', '-p', PROPS, 'kubelet.service'):
            values = ['loaded', 'active' if self.fault == 'active' else 'inactive', 'dead', '0', '0'] + [''] * 7
            if self.fault == 'hook':
                values[6] = 'some command'
            # Comme systemd 252 : ExecStop et ExecStopPost vides ne sont pas imprimés.
            out = ''.join(f'{key}={value}\n' for key, value in reversed(list(zip(PROPS.split(','), values)))
                          if (value or not key.startswith('Exec')) and not (self.fault == 'props' and key == 'RequiredBy'))
        elif args == ('/usr/bin/systemctl', 'show', '--all', '-p', 'ActiveState,MainPID', 'containerd.service'):
            out = f'ActiveState=active\nMainPID={os.getpid() + int(self.fault == "peer")}\n'
        elif args == CRI + ('pods', '-q'):
            out = 'unclassified-sandbox\n' if self.fault == 'pods' else ''
        elif args == CRI + ('ps', '-a', '-q'):
            self.nread += 1
            out = 'non-kubernetes-container\n' if self.fault == 'containers' else ''
            if self.fault == 'drift' and self.nread == 3:
                write(self.base / 'var/lib/kubelet/config.yaml', 'drift while armed')
        elif args == CONFIG:
            out = f'https://{API}\n{PEM}' if self.fault != 'config' else f'https://autre:6443\n{PEM}'
        elif args == CERT:
            owner = 'autre' if self.fault == 'cert' else f'old-node-{self.node[-1]}'
            out = f'subject=CN=system:node:{owner},O=system:nodes\n'
        elif args == ('/usr/bin/kubeadm', 'version', '-o', 'short'):
            out = self.binary + '\n' if self.fault != 'version' else 'v1.37.4\n'
        elif args == CLEAN:
            assert (self.base / PENDING).is_file()
            if self.fault == 'timeout':
                (self.base / 'etc/kubernetes/kubelet.conf').unlink()
                raise sp.TimeoutExpired(args, 60)
            if self.fault != 'warning':
                (self.base / 'etc/kubernetes/kubelet.conf').unlink()
                for name in ('etc/kubernetes/pki', 'var/lib/kubelet'):
                    directory = self.base / name
                    for p in directory.iterdir():
                        shutil.rmtree(p) if p.is_dir() else p.unlink()
            out = ''
        else:
            raise AssertionError(f'argv interdit : {args}')
        return sp.CompletedProcess(args, 0, out, '')

    def execute(self, action='teardown-worker', node=None, approved=None):
        with patch.object(self.code['subprocess'], 'run', self.run):
            return self.code['execute'](self.host, action, node or self.node, approved or self.plan, API)


class Cases(unittest.TestCase):
    def make(self, node='kube-2'):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        f = Fixture(Path(temp.name), node, SCRIPT.read_text())
        self.addCleanup(f.close)
        return f

    def test_apply_and_replay_both_workers(self):
        for node in ('kube-2', 'kube-3'):
            f = self.make(node)
            self.assertTrue(f.execute())
            self.assertFalse(f.execute())
            self.assertFalse(f.execute('verify-teardown-worker'))
            self.assertEqual(f.calls.count(CLEAN), 1)
            for path in ('mnt/efs/owned', 'etc/cni/net.d/keep', 'var/lib/containerd/keep', 'etc/amazon/ssm/keep'):
                self.assertEqual((f.base / path).read_text(), 'sentinel')

    def test_closed_version_list_and_kubelet_profile(self):
        for version in ('1.30.14', '1.37.4'):
            f = self.make()
            f.plan['cluster_version'], f.binary = version, 'v' + version
            modern_kubelet(f.base)
            with self.subTest(version=version):
                if version == '1.37.4':
                    self.assertTrue(f.execute())
                    continue
                # The 1.30.14 profile does not adopt files of a newer kubelet.
                with self.assertRaisesRegex(ValueError, 'résidu non attribué'):
                    f.execute()
                self.assertNotIn(CLEAN, f.calls)
        for name in ('image_manager/pulled/unknown', 'image_manager/pulled/sha256-' + 'ab' * 32 + '.tmp',
                     'dra_health_state', 'unknown'):  # dra_health_state: only written once a DRA driver registers.
            f = self.make()
            f.plan['cluster_version'], f.binary = '1.37.4', 'v1.37.4'
            modern_kubelet(f.base)
            write(f.base / 'var/lib/kubelet' / name, 'x')
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, 'résidu non attribué'):
                f.execute()
        for version in ('1.36.0', 'v1.37.4', '', None):
            f = self.make()
            with self.subTest(version=version), self.assertRaisesRegex(ValueError, 'hors liste fermée'):
                f.execute(approved={**f.plan, 'cluster_version': version})
            self.assertEqual(f.calls, [])
        f = self.make()
        with self.assertRaisesRegex(ValueError, 'kubeadm attendu : v1.37.4'):
            f.plan['cluster_version'] = '1.37.4'
            f.execute()
        self.assertNotIn(CLEAN, f.calls)

    def test_records_of_a_real_1_37_4_worker(self):
        def recorded(released=True):
            f = self.make()
            f.plan['cluster_version'], f.binary = '1.37.4', 'v1.37.4'
            return f, lay_records(f.base, 'kube-2', released)

        f, tree = recorded()
        self.assertTrue(f.execute())
        self.assertFalse(f.execute('verify-teardown-worker'))
        kept = [path for path, (kind, _) in tree.items() if kind == 'f' and '/cni/' in path]
        self.assertEqual(len(kept), 12)
        for path in kept:
            self.assertEqual((f.base / path).read_text(), 'sentinel')
        # Same host before its pods are released: refused, nothing changed.
        f, tree = recorded(released=False)
        with self.assertRaisesRegex(ValueError, 'résidu non attribué : /var/lib/kubelet/pods/1abc795d-'):
            f.execute()
        self.assertNotIn(CLEAN, f.calls)
        self.assertTrue(all(os.path.lexists(f.base / path) for path in tree))
        # 0666 is only for termination logs, never for another recorded file.
        for path in ('config.yaml', 'dra_manager_state', 'allocated_pods_state'):
            f, _ = recorded()
            (f.base / 'var/lib/kubelet' / path).chmod(0o666)
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, 'type / propriétaire'):
                f.execute()
        # The older profile does not adopt this host.
        f, _ = recorded()
        f.plan['cluster_version'], f.binary = '1.30.14', 'v1.30.14'
        with self.assertRaisesRegex(ValueError, 'résidu non attribué'):
            f.execute()

    def test_mount_protected_unknown_and_same_device_alias(self):
        for target in ('/var/lib/kubelet/pods/mount', '/etc/kubernetes/pki', '/var/lib/etcd'):
            f = self.make()
            write(f.base / 'proc/self/mountinfo', f.mounts + f'80 29 0:88 / {target} rw - nfs4 127.0.0.1:/ rw\n')
            with self.assertRaisesRegex(ValueError, 'montage dans le périmètre'):
                f.execute()
            self.assertEqual(f.calls, [])
        f = self.make()
        dev = f.plan['nodes'][f.node]['root_dev']
        write(f.base / 'proc/self/mountinfo', f.mounts +
              f'80 29 {dev} /var/lib/kubelet/pods /mnt/alias\\040k rw - xfs /dev/alias rw\n')
        with self.assertRaisesRegex(ValueError, 'alias du périmètre : /mnt/alias k'):
            f.execute()
        self.assertEqual(f.calls, [])

    def test_identity_markers_service_and_CRI_refusals(self):
        for fault, match in {'active': 'kubelet non arrêté', 'hook': 'hook systemd', 'props': 'réponse systemd incomplète', 'pods': 'sandbox',
                             'containers': 'conteneur', 'config': 'kubeconfig worker', 'cert': 'kubeconfig worker', 'version': 'v1.30.14'}.items():
            f = self.make()
            f.fault = fault
            with self.subTest(fault=fault), self.assertRaisesRegex(ValueError, match):
                f.execute()
            self.assertNotIn(CLEAN, f.calls)
            self.assertFalse((f.base / PENDING).exists())
        for path, match in {'var/lib/etcd/member': 'résidu non attribué', 'etc/kubernetes/manifests/etcd.yaml': 'résidu non attribué',
                            'var/lib/cni/networks/k8s-pod-network/10.0.0.9': 'résidu non attribué',
                            'var/lib/kubelet/checkpoints/etat.tar': 'résidu non attribué',
                            'etc/kubernetes/admin.conf': 'marqueur hors périmètre',
                            'sys/class/dmi/id/product_uuid': 'VM ou boot différent'}.items():
            f = self.make()
            write(f.base / path, 'wrong')
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, match):
                f.execute()
            self.assertNotIn(CLEAN, f.calls)
        f = self.make()
        with self.assertRaisesRegex(ValueError, 'hors lab worker'):
            f.execute(node='kube-1')
        with self.assertRaisesRegex(ValueError, 'hors fenêtre'):
            f.execute(approved={**f.plan, 'not_before': 10, 'not_after': 20})
        with self.assertRaisesRegex(ValueError, 'worker non prêt'):
            f.execute('verify-teardown-worker')
        with self.assertRaisesRegex(ValueError, 'CA worker différente'):
            f.execute(approved={**f.plan, 'ca_file_sha256': '0' * 64})
        self.assertNotIn(CLEAN, f.calls)
        f = self.make()
        (f.base / 'proc/self/ns/mnt').touch()
        wrong_pid = f.base / f'proc/{os.getpid()+1}/ns/mnt'
        wrong_pid.parent.mkdir(parents=True, exist_ok=True)
        os.link(f.base / 'proc/self/ns/mnt', wrong_pid)
        f.fault = 'peer'
        with self.assertRaisesRegex(ValueError, 'socket CRI ne correspond pas'):
            f.execute()
        self.assertNotIn(CLEAN, f.calls)

    def test_symlink_or_hardlink_refusal(self):
        for kind in ('symbolic', 'hard'):
            f = self.make()
            p = f.base / 'var/lib/kubelet/config.yaml'
            p.unlink()
            target = f.base / 'mnt/efs/owned'
            p.symlink_to(target) if kind == 'symbolic' else os.link(target, p)
            with self.assertRaisesRegex(ValueError, 'lien refusé'):
                f.execute()
            self.assertNotIn(CLEAN, f.calls)
            self.assertEqual(target.read_text(), 'sentinel')

    def test_drift_timeout_and_swallowed_failure(self):
        for fault, error in (('drift', ValueError), ('timeout', sp.TimeoutExpired), ('warning', ValueError)):
            f = self.make()
            f.fault = fault
            with self.subTest(fault=fault), self.assertRaises(error):
                f.execute()
            self.assertTrue((f.base / PENDING).is_file())
            self.assertEqual(f.calls.count(CLEAN), 0 if fault == 'drift' else 1)
            with self.assertRaisesRegex(ValueError, 'tentative précédente'):
                f.execute()
            self.assertEqual(f.calls.count(CLEAN), 0 if fault == 'drift' else 1)

if __name__ == '__main__':
    os.umask(0o022)
    unittest.main(verbosity=2)
