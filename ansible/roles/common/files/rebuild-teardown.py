"""SEC-65 teardown transaction. Only the authenticated host operator can arm it."""

import base64
from contextlib import ExitStack, contextmanager
import fcntl
from hashlib import sha256
import json
import os
import re
import shutil
import stat
import subprocess as sp
import sys
import time

STATE = '/var/lib/kube-sec65'
KEY = STATE + '/attest.key'
JOURNAL = STATE + '/teardown.log'
WIPED = STATE + '/wipe.log'
ARCHIVE = STATE + '/archive'
DATA_PROOF = 'kube-1-donnees'
KUBE = '/etc/kubernetes'
ETCD = '/var/lib/etcd'
UNIT = 'kubelet.service'
SYSTEMCTL = '/usr/bin/systemctl'
# --cache-dir: no discovery cache left on the host.
KUBECTL = ('/usr/bin/kubectl', '--kubeconfig=/etc/kubernetes/admin.conf', '--cache-dir=/dev/null',
           '--request-timeout=8s')
SEALED_KEY = 'sealedsecrets.bitnami.com/sealed-secrets-key='
CRI = ('/usr/bin/crictl', '-D=false', '-r', 'unix:///run/containerd/containerd.sock',
       '-i', 'unix:///run/containerd/containerd.sock')
STATIC = ('kube-scheduler', 'kube-controller-manager', 'kube-apiserver', 'etcd')
ETCDCTL = ('/usr/local/bin/etcdctl', '--endpoints=https://127.0.0.1:2379', '--dial-timeout=3s',
           '--command-timeout=5s', '--insecure-skip-tls-verify=false', '--insecure-transport=false',
           '--cacert=/etc/kubernetes/pki/etcd/ca.crt',
           '--cert=/etc/kubernetes/pki/etcd/healthcheck-client.crt',
           '--key=/etc/kubernetes/pki/etcd/healthcheck-client.key', '-w', 'json')
PROPS = ('LoadState', 'ActiveState', 'SubState', 'MainPID', 'ControlPID', 'ExecStop', 'ExecStopPost',
         'RequiredBy', 'RequisiteOf', 'BoundBy', 'ConsistsOf', 'PropagatesStopTo', 'OnFailure', 'OnSuccess',
         'TriggeredBy', 'FragmentPath')
KUBE_DIRS = ('manifests', 'pki', 'pki/etcd')
KUBE_FILES = ('admin.conf', 'super-admin.conf', 'controller-manager.conf', 'scheduler.conf', 'kubelet.conf',
              'bootstrap-kubelet.conf', 'pki/sa.pub', 'pki/sa.key')
KUBE_PKI = ('ca', 'apiserver', 'apiserver-kubelet-client', 'front-proxy-ca', 'front-proxy-client',
            'apiserver-etcd-client', 'etcd/ca', 'etcd/server', 'etcd/peer', 'etcd/healthcheck-client')
PUB_PREFIX = bytes.fromhex('302a300506032b6570032100')  # SubjectPublicKeyInfo Ed25519.
# Codes relevés sur v1.30.14 après « crictl stop -t 10 » : le controller-manager (PID 1) sort en 2 sur
# SIGTERM, l'API dépasse 10 s de drainage. etcd, seul à porter un état, doit s'arrêter proprement.
# v1.37.4 : mêmes codes relevés sur kube-1 (0, 2, 137, 0) avant le démontage réel.
EXITS = {'kube-scheduler': (0, 143), 'kube-controller-manager': (0, 2, 143),
         'kube-apiserver': (0, 137, 143), 'etcd': (0,)}
# wipe-node : listes fermées. Rien d'autre n'est retiré ; /run/calico (tmpfs) disparaît au redémarrage.
RPM = '/usr/bin/rpm'
WIPE_PACKAGES = ('kubeadm', 'kubelet', 'kubectl', 'cri-tools', 'kubernetes-cni', 'containerd', 'runc')
WIPE_TREES = (KUBE, '/var/lib/kubelet', ETCD, '/etc/containerd', '/var/lib/containerd', '/run/containerd',
              '/etc/cni', '/opt/cni', '/var/lib/cni', '/var/lib/calico', '/var/log/calico', '/var/log/pods',
              '/var/log/containers')
WIPE_FILES = ('/etc/yum.repos.d/kubernetes.repo', '/etc/pki/rpm-gpg/RPM-GPG-KEY-kubernetes',
              '/etc/modules-load.d/k8s.conf', '/etc/sysctl.d/k8s.conf',
              '/etc/sysconfig/kubelet', '/etc/sysconfig/kubelet.rpmsave',
              '/usr/local/share/kube-infra/calico.yaml')
WIPE_LINKS = tuple('/etc/systemd/system/' + name for name in (
    'kubelet.service', 'multi-user.target.wants/kubelet.service', 'multi-user.target.wants/containerd.service'))
BEGIN = 'BEGIN'
COMPLETE = 'COMPLETE'


def need(ok, message):
    if not ok:
        raise ValueError(message)


def before_deadline(plan, margin=0):
    need(plan['not_before'] <= time.time() and time.time() + margin < plan['not_after'], 'hors fenêtre SEC-65')


def digest(plan):
    return sha256(json.dumps(plan, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode()).hexdigest()


def lineage(plan):
    """This plan, then each plan it renews. A renewal changes the window and the boots, nothing else."""
    def fixed(p):
        nodes = {name: {k: v for k, v in node.items() if k != 'boot'} for name, node in p['nodes'].items()}
        return {k: v for k, v in p.items() if k not in ('renews', 'not_before', 'not_after')} | {'nodes': nodes}

    plans = [plan]
    while 'renews' in plans[-1]:
        plans.append(plans[-1]['renews'])
        need(fixed(plans[-1]) == fixed(plan) and plans[-1]['not_before'] < plans[-2]['not_before'],
             'plan renouvelé différent de la campagne commencée')
    return plans


def material(plan, node, state):
    return ('SEC65/v1\n' + digest(plan) + '\n' + node + '\n' + state + '\n').encode()


def key_bytes(encoded):
    raw = base64.b64decode(encoded, validate=True)
    need(len(raw) == 44 and raw.startswith(PUB_PREFIX), 'clé publique de preuve invalide')
    return raw


@contextmanager
def memfile(data):
    fd = os.memfd_create('sec65', os.MFD_CLOEXEC)
    try:
        need(os.write(fd, data) == len(data), 'écriture temporaire incomplète')
        os.lseek(fd, 0, os.SEEK_SET)
        yield fd, f'/proc/self/fd/{fd}'
    finally:
        os.close(fd)


def openssl(args, descriptors):
    return sp.run(('/usr/bin/openssl', 'pkeyutl', *args), timeout=5, capture_output=True,
                  stdin=sp.DEVNULL, env={'PATH': '/usr/bin:/usr/sbin', 'LC_ALL': 'C'}, pass_fds=descriptors)


def verify(plan, node, encoded, state=COMPLETE):
    signature = base64.b64decode(encoded, validate=True)
    need(len(signature) == 64, 'signature invalide : ' + node)
    with memfile(material(plan, node, state)) as (d, data), memfile(signature) as (s, sig), \
            memfile(key_bytes(plan['nodes'][node]['receipt_key'])) as (k, pub):
        result = openssl(('-verify', '-pubin', '-keyform', 'DER', '-inkey', pub, '-rawin', '-in', data,
                          '-sigfile', sig), (d, s, k))
    need(result.returncode == 0, 'signature invalide : ' + node)


def sign(host, plan, node, state=COMPLETE):
    attrs = host.path(KEY).lstat()
    need(stat.S_ISREG(attrs.st_mode) and attrs.st_uid == host.owner and attrs.st_nlink == 1
         and stat.S_IMODE(attrs.st_mode) == 0o600, 'clé locale de preuve non admissible')
    with memfile(material(plan, node, state)) as (d, data):
        result = openssl(('-sign', '-inkey', str(host.path(KEY)), '-rawin', '-in', data), (d,))
    need(result.returncode == 0 and len(result.stdout) == 64, 'signature locale impossible')
    encoded = base64.b64encode(result.stdout).decode()
    verify(plan, node, encoded, state)
    return encoded


class Journal:
    def __init__(self, path, owner, plan, name):
        self.path, self.owner = path, owner
        # A renewed plan still recognizes what its campaign wrote; a new journal carries the current plan.
        self.headers = tuple(f'{BEGIN} {digest(p)} {name}\n' for p in lineage(plan))
        self.header = self.headers[0]

    def read(self):
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, 'rb') as file:
            s = os.fstat(file.fileno())
            need(stat.S_ISREG(s.st_mode) and s.st_nlink == 1 and s.st_uid == self.owner
                 and stat.S_IMODE(s.st_mode) == 0o600 and s.st_size < 4096,
                 'journal non admissible : réconcilier sans relance')
            return file.read(4096).decode('ascii')

    def ended(self, text):
        return (text is not None and text.startswith(self.headers) and text.endswith('\n')
                and text.splitlines()[-1] == COMPLETE)

    @contextmanager
    def arm(self, interrupted=None):
        """`interrupted`: text of this very journal, left open; it is continued, never replaced."""
        mode = os.O_CREAT | os.O_EXCL if interrupted is None else os.O_APPEND
        fd = os.open(self.path, os.O_WRONLY | os.O_NOFOLLOW | mode, 0o600)
        with os.fdopen(fd, 'w', encoding='ascii') as file:
            def write(event):
                file.write(event + '\n')
                file.flush()
                os.fsync(file.fileno())
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # Held by the first run as long as it lives.
            except BlockingIOError:
                raise ValueError('exécution précédente encore en cours : attendre sa fin') from None
            if interrupted is None:
                write(self.header.rstrip('\n'))
            else:
                write(('' if interrupted.endswith('\n') else '\n') + 'RESUME')
            parent = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(parent)
            finally:
                os.close(parent)
            try:
                yield write
            except (OSError, ValueError, KeyError, TypeError, sp.SubprocessError):
                write('UNKNOWN_OR_PARTIAL')
                raise ValueError('résultat inconnu ou partiel : réconcilier sans relance (journal local)') from None
            write(COMPLETE)


def unit(host, active=False, masked=False):
    values = host.unit(UNIT, *PROPS)
    expected = ('masked' if masked else 'loaded', 'active' if active else 'inactive',
                'running' if active else 'dead', values['MainPID'] if active else '0', '0')
    need(tuple(values[p] for p in PROPS[:5]) == expected and (not active or int(expected[3]) > 1)
         and not any(values[p] for p in PROPS[5:-1])
         and (masked or values['FragmentPath'] == '/usr/lib/systemd/system/kubelet.service'),
         'unité kubelet, propagation ou hooks non qualifiés')
    if masked:
        need(os.readlink(host.path('/etc/systemd/system/kubelet.service')) == '/dev/null', 'masque kubelet persistant absent')


def looping(values):
    # `prepare` enables kubelet; after a reboot and without configuration it exits and systemd retries for ever.
    return (values['LoadState'], values['ActiveState'], values['MainPID']) == ('loaded', 'activating', '0')


def mask(host):
    unit(host)
    host.run((SYSTEMCTL, 'mask', UNIT), timeout=15)
    unit(host, masked=True)


def topology(host, node, worker):
    mounts = host.path('/proc/self/mountinfo').read_text()
    worker['mount_fence'](mounts, node['root_dev'])
    dev = host.root.stat().st_dev
    need(f'{os.major(dev)}:{os.minor(dev)}' == node['root_dev'] and
         host.path('/sys/class/dmi/id/product_uuid').read_text().strip().lower() == node['uuid'] and
         host.path('/proc/sys/kernel/random/boot_id').read_text().strip() == node['boot'], 'VM, boot ou support différent')
    local, init = (host.path(f'/proc/{n}/ns/mnt').stat() for n in ('self', '1'))
    need((local.st_dev, local.st_ino) == (init.st_dev, init.st_ino), 'namespace de montage non hôte')
    return mounts


def clean(host, worker, runtime=True):
    if runtime:
        host.runtime()
        need(not host.run(CRI + ('pods', '-q')) and not host.run(CRI + ('ps', '-a', '-q')), 'CRI non libéré')
    paths = worker['CONFIGS']
    for path in paths:
        host.expect_absent(path, 'file')
    for path in (KUBE + '/manifests', KUBE + '/pki', '/var/lib/kubelet', ETCD):
        host.tree(path, {})
    host.expect_absent('/var/lib/cni/networks', 'dir')


def settled(host, worker, wiping):
    """No cluster on this host, as observed now: a journal alone never proves it. Returns the kubelet state.

    `wiping`: the wipe of this host has begun, so its units, containerd or crictl may be gone."""
    values = host.unit(UNIT, 'LoadState', 'ActiveState', 'MainPID')
    cri = (not wiping or values['LoadState'] == 'loaded' or
           host.unit('containerd.service', 'ActiveState')['ActiveState'] == 'active' and os.path.lexists(host.path(CRI[0])))
    clean(host, worker, runtime=cri)
    if not cri:  # No runtime left to ask: every running container or sandbox has a shim process.
        for process in host.path('/proc').iterdir():
            try:
                need(not process.name.isdecimal() or (process / 'comm').read_text().strip() != 'containerd-shim',
                     'conteneur encore présent sans runtime')
            except FileNotFoundError:
                continue  # Process exited during enumeration.
    return values


def cp_files(host, worker, pod_paths):
    paths = dict.fromkeys(KUBE_DIRS, 'dir') | dict.fromkeys(KUBE_FILES, 'file')
    paths |= {f'manifests/{name}.yaml': 'file' for name in STATIC}
    paths |= {f'pki/{name}.{ext}': 'file' for name in KUBE_PKI for ext in ('crt', 'key')}
    host.tree(worker['NETWORKS'], {})
    return {base: host.tree(base, allow) for base, allow in
            ((KUBE, paths), ('/var/lib/kubelet', worker['WORKER_ENTRIES'] | host.profile['entries'] | pod_paths))}


def stable(host, entries):
    # The sources let a stopping 1.37 kubelet unlink its pods API socket (not seen on the VMs, where it stays):
    # only the ctime of that directory may move.
    return [(path, ident[:3] if path in host.profile['volatile'] else ident) for path, ident in entries]


def fsync_dir(fd):
    # path_fd is O_PATH; reopen this very directory before fsync.
    sync = os.open('.', os.O_RDONLY | os.O_DIRECTORY, dir_fd=fd)
    try:
        os.fsync(sync)
    finally:
        os.close(sync)


def cp_cleanup(host, cp, trees, fence):
    # Avoid kubeadm reset's data initializer fetching cluster config via stale admin.conf.
    for base, (_, entries) in trees.items():
        for path, identity in reversed(entries):
            parent, _, name = path.rpartition('/')
            with cp['path_fd'](host.root, base + ('/' + parent if parent else ''), host.owner) as fd:
                fence()
                attrs = os.stat(name, dir_fd=fd, follow_symlinks=False)
                # Directories legitimately changed ctime as their checked children were removed.
                need((attrs.st_dev, attrs.st_ino, attrs.st_mode) == identity[:3] and
                     (stat.S_ISDIR(attrs.st_mode) or attrs.st_ctime_ns == identity[3]), 'dérive de fichier kubeadm')
                if stat.S_ISDIR(attrs.st_mode):
                    os.rmdir(name, dir_fd=fd)
                else:
                    os.unlink(name, dir_fd=fd)
                fsync_dir(fd)


def read_json(host, args):
    return json.loads(host.run(args))


def sandbox(host, node, view):
    """Only the four known static sandboxes and their exact containers may remain."""
    containers = {}
    pods, uids, pod_paths = {}, {}, {}
    host.runtime()
    for pod in read_json(host, CRI + ('pods', '-o', 'json'))['items']:
        ident = pod['id']
        meta = pod['metadata']
        names = [name for name in STATIC if meta['name'] == f'{name}-{node["kubelet_name"]}']
        need(meta['namespace'] == 'kube-system' and len(names) == 1 and names[0] not in pods
             and re.fullmatch('[a-f0-9]{64}', ident) and ident not in pods.values(), 'sandbox hors profil statique')
        status = read_json(host, CRI + ('inspectp', '-o', 'json', ident))['status']
        name, uid = names[0], meta['uid']
        need(re.fullmatch('[a-f0-9]{32}', uid) and uid not in uids.values() and
             status['id'] == ident and status['metadata'] == meta and status['state'] == 'SANDBOX_READY' and
             status['annotations'].get('kubernetes.io/config.source') == 'file' and
             status['linux']['namespaces']['options']['network'] in ('NODE', 2), 'sandbox statique non attesté')
        pods[name], uids[name] = ident, uid
        path = 'pods/' + uid
        pod_paths.update(dict.fromkeys((path, path + '/containers', path + '/containers/' + name,
                                       path + '/plugins', path + '/volumes', path + '/volume-subpaths'), 'dir'))
        pod_paths[path + '/etc-hosts'] = 'file'
    need(set(pods) == set(STATIC), 'sandbox statique incomplet')
    for c in read_json(host, CRI + ('ps', '-a', '-o', 'json'))['containers']:
        name, ident = c['metadata']['name'], c['id']
        need(name in pods and c['podSandboxId'] == pods[name] and name not in containers and ident not in containers.values()
             and c['state'] == 'CONTAINER_RUNNING' and re.fullmatch('[a-f0-9]{64}', ident), 'conteneur hors profil statique')
        containers[name] = ident
    need(set(containers) == set(STATIC), 'conteneur statique incomplet')
    for name in STATIC:
        data = read_json(host, CRI + ('inspect', '-o', 'json', containers[name]))
        status = data['status']
        need(status['id'] == containers[name] and status['metadata']['name'] == name and
             status['labels'].get('io.kubernetes.pod.uid') == uids[name] and
             not status['annotations'].get('io.kubernetes.container.preStopHandler'), 'conteneur statique non attesté')
        if name in ('etcd', 'kube-apiserver'):
            process = view[1 if name == 'etcd' else 2]
            need(data['info']['pid'] == int(process[0].name), 'PID CRI non corrélé : ' + name)
        for mount in status['mounts']:
            parent = 'pods/' + uids[name] + '/containers/' + name + '/'
            tail = mount['hostPath'].removeprefix('/var/lib/kubelet/' + parent)
            if mount['containerPath'] == '/dev/termination-log':
                need(re.fullmatch('[a-f0-9]{8}', tail), 'chemin du journal de terminaison non qualifié')
                # kubelet garde un journal de terminaison par redémarrage du conteneur.
                for log in host.path('/var/lib/kubelet/' + parent).iterdir():
                    need(re.fullmatch('[a-f0-9]{8}', log.name), 'journal de terminaison non qualifié')
                    pod_paths[parent + log.name] = 'termlog'
                need(parent + tail in pod_paths, 'journal de terminaison courant absent')
    return tuple((name, pods[name], containers[name]) for name in STATIC), pod_paths


def listeners(host):
    result = []
    for family in ('tcp', 'tcp6'):
        rows = (line.split() for line in host.path(f'/proc/net/{family}').read_text().splitlines()[1:])
        result.extend((row[1], row[9]) for row in rows if row[3] == '0A')
    return result


def membership(host, node, ip, view, etcd):
    p = view[1][0]
    need(not any(part.startswith((b'ETCD_', b'ETCDCTL_', b'HTTP_PROXY=', b'HTTPS_PROXY=', b'ALL_PROXY=',
                                  b'http_proxy=', b'https_proxy=', b'all_proxy=')) and part != b'ETCDCTL_API=3'
                 for part in (p / 'environ').read_bytes().split(b'\0')),
         'configuration etcd par environnement non qualifiée')
    endpoint = [inode for addr, inode in listeners(host) if addr == '0100007F:094B']
    need(len(endpoint) == 1 and f'socket:[{endpoint[0]}]' in {os.readlink(fd) for fd in (p / 'fd').iterdir()},
         'listener TLS loopback non corrélé au PID etcd')
    tls = view[1][3]
    need(all(tls.get('--' + flag) == value for flag, value in {
        'client-cert-auth': 'true', 'cert-file': KUBE + '/pki/etcd/server.crt',
        'key-file': KUBE + '/pki/etcd/server.key', 'trusted-ca-file': KUBE + '/pki/etcd/ca.crt',
    }.items()), 'TLS etcd hors profil kubeadm attendu')
    cmd = CRI + ('exec', etcd) + ETCDCTL
    members = read_json(host, cmd + ('member', 'list'))
    status = read_json(host, cmd + ('endpoint', 'status'))
    need(len(members['members']) == len(status) == 1, 'membre etcd unique non attesté')
    m, s = members['members'][0], status[0]
    h, sh = members['header'], s['Status']['header']
    need(s['Endpoint'] == 'https://127.0.0.1:2379' and m['name'] == node['kubelet_name']
         and m['clientURLs'] == [f'https://{ip}:2379'] and m['peerURLs'] == [f'https://{ip}:2380']
         and m.get('isLearner', False) is False and not s['Status'].get('errors')
         and type(h['cluster_id']) is int and h['cluster_id'] == sh['cluster_id'] > 0
         and type(m['ID']) is int and m['ID'] == h['member_id'] == sh['member_id'] == s['Status']['leader'] > 0,
         'membre etcd unique non attesté')
    need(s['Status']['version'].startswith(host.profile['etcd']), 'version etcd observée hors profil du plan')
    return h['cluster_id'], m['ID']


def member_entries(host, cp, expected=None, check_mounts=None):
    """Enumerate only the kubeadm member tree; never recursively delete an unknown path."""
    with ExitStack() as stack:
        fds = {name: stack.enter_context(cp['path_fd'](host.root, ETCD + ('/' + name if name else ''), host.owner))
               for name in ('', 'member', 'member/snap', 'member/wal')}
        allowed = {'': {'member'}, 'member': {'snap', 'wal'}}
        for path, names in allowed.items():
            need(set(os.listdir(f'/proc/self/fd/{fds[path]}')) == names, 'arborescence etcd non attribuée')
        entries = []
        for path, pattern in (('member/snap', r'(?:db|[0-9a-f]{16}-[0-9a-f]{16}\.snap|[0-9a-f]{16}\.snap\.db)'),
                              ('member/wal', r'(?:[0-9a-f]{16}-[0-9a-f]{16}\.wal|[01]\.tmp)')):
            names = sorted(os.listdir(f'/proc/self/fd/{fds[path]}'))
            need(('db' in names if path.endswith('/snap') else any(x.endswith('.wal') for x in names)),
                 'état etcd incomplet')
            for name in names:
                need(re.fullmatch(pattern, name), 'fichier etcd non attribué')
                attrs = os.stat(name, dir_fd=fds[path], follow_symlinks=False)
                need(stat.S_ISREG(attrs.st_mode) and attrs.st_uid == host.owner and attrs.st_nlink == 1 and
                     not attrs.st_mode & 0o022 and attrs.st_dev == host.root.stat().st_dev,
                     'fichier etcd non local ou lié')
                entries.append((path, name, attrs.st_dev, attrs.st_ino))
        directory_ids = tuple((os.fstat(fd).st_dev, os.fstat(fd).st_ino) for fd in fds.values())
        need(all(dev == host.root.stat().st_dev for dev, _ in directory_ids), 'support etcd différent')
        if expected is not None:
            need(directory_ids == expected, 'racine etcd remplacée depuis l’attestation')
            for path, name, dev, ino in entries:
                check_mounts()
                s = os.stat(name, dir_fd=fds[path], follow_symlinks=False)
                need((s.st_dev, s.st_ino, s.st_nlink) == (dev, ino, 1), 'dérive à la frontière etcd')
                os.unlink(name, dir_fd=fds[path])
            for path in ('member/snap', 'member/wal', 'member'):
                check_mounts()
                parent, _, name = path.rpartition('/')
                found = os.stat(name, dir_fd=fds[parent], follow_symlinks=False)
                anchored = os.fstat(fds[path])
                need((found.st_dev, found.st_ino) == (anchored.st_dev, anchored.st_ino), 'répertoire etcd remplacé')
                fsync_dir(fds[path])
                os.rmdir(name, dir_fd=fds[parent])
            fsync_dir(fds[''])
        return directory_ids


def cluster_version(host, plan, ip, worker):
    worker['binary'](host, plan)
    worker['observed'](host, plan, plan['nodes']['kube-1'], 'admin.conf')
    server = read_json(host, KUBECTL + ('--server=https://' + ip + ':6443', 'version', '-o', 'json'))['serverVersion']
    need(server['gitVersion'] == 'v' + plan['cluster_version'], 'version observée de l’API différente du plan')


def protected(host, plan, ip):
    """Refuse persistent data and sealing keys unless the signed plan names them. Never print a value."""
    def rows(*args):
        # Default output only: the API server renders a table without the data of Secrets; -o json would return it.
        table = host.run(KUBECTL + ('--server=https://' + ip + ':6443', 'get', *args, '--no-headers'), timeout=12)
        return [line.split() for line in table.splitlines()]

    found = {'pv/' + row[0] for row in rows('pv')} | {'pvc/' + '/'.join(row[:2]) for row in rows('pvc', '-A')}
    found |= {'sealed-secrets-key/' + '/'.join(row[:2]) for row in rows('secrets', '-A', '--show-labels')
              if row[1].startswith('sealed-secrets-key') or SEALED_KEY in row[-1]}
    accepted = plan.get('accepted_data_loss', [])
    need(type(accepted) is list, 'accord de perte invalide : liste de noms attendue')
    missing = sorted(found - set(accepted))
    need(not missing, 'données présentes sans accord dans le plan : ' + ', '.join(missing))


def archive(host, plan, name, worker, journal):
    """Keep the journal and key of a finished campaign under its run_id; `plan` is the plan of that campaign."""
    # Its digest in the journal proves which plan ran: an older plan schema is not judged again.
    need(re.fullmatch(worker['UUID'], plan['run_id']), 'identifiants de campagne non admissibles')
    need(host.path('/sys/class/dmi/id/product_uuid').read_text().strip().lower() == plan['nodes'][name]['uuid'],
         'VM différente de la campagne à archiver')
    need(host.entry(STATE, 'dir') is not None and journal.ended(journal.read()),
         'campagne absente, différente ou non terminée : ne rien archiver')
    need(host.entry(KUBE + '/kubelet.conf', 'file') is not None and
         host.unit(UNIT, 'ActiveState')['ActiveState'] == 'active', 'nœud non reconstruit : journal requis par prepare')
    target = ARCHIVE + '/' + plan['run_id']
    for path in (ARCHIVE, target):
        need(host.entry(path, 'dir') is not None or not os.path.lexists(host.path(path)), 'archive non admissible')
        host.path(path).mkdir(mode=0o700, exist_ok=True)

    def sync():
        for path in (target, ARCHIVE, STATE):
            fd = os.open(host.path(path), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)

    # Key first, journal last: an interrupted archive resumes and never looks like a host without campaign.
    key, log = target + '/attest.key', target + '/teardown.log'
    need(host.entry(log, 'file') is None, 'archive existante')
    if host.entry(key, 'file') is None:
        need(host.entry(KEY, 'file') is not None, 'clé de campagne absente')
        os.rename(host.path(KEY), host.path(key))
        sync()
    need(host.entry(KEY, 'file') is None, 'clé déjà archivée et nouvelle clé présente')
    if host.entry(WIPED, 'file') is not None:
        os.rename(host.path(WIPED), host.path(target + '/wipe.log'))
    os.rename(host.path(JOURNAL), host.path(log))
    sync()
    return 'SEC65_CAMPAIGN_ARCHIVED'


def wipe(host, plan, node, worker, journal, interrupted):
    """Back to a host without our packages, after a proven teardown. rpm -e never removes more than its arguments.

    `interrupted`: journal of a wipe that did not finish. Same closed lists, on whatever is left of them."""
    def installed():
        return [p for p in host.run((RPM, '-qa', '--qf', '%{NAME}\\n'), timeout=60).splitlines() if p in WIPE_PACKAGES]

    if interrupted is None:
        unit(host, masked=True)
        clean(host, worker)
    else:
        need(interrupted.startswith(journal.headers), 'journal de remise à nu d’une autre campagne')
        values = settled(host, worker, wiping=True)
        need(values['ActiveState'] == 'inactive' and values['MainPID'] == '0', 'kubelet actif pendant la remise à nu')
    present = {path: host.entry(path, kind) for kind, paths in (('dir', WIPE_TREES), ('file', WIPE_FILES))
               for path in paths}
    packages = installed()
    need(interrupted is not None or ('containerd' in packages and 'kubelet' in packages),
         'paquets attendus absents : état inconnu')
    try:
        if packages:
            host.run((RPM, '-e', '--test', *packages), timeout=60)
    except sp.CalledProcessError as error:
        others = sorted(set(re.findall(r'is needed by \(installed\) (\S+)', error.stderr or '')))
        raise ValueError('paquet hors liste à retirer aussi : ' + (', '.join(others) or 'rpm --test en échec')) from None
    before_deadline(plan, 300)
    with journal.arm(interrupted) as log:
        log('STOP_CONTAINERD')
        if interrupted is not None:
            host.run((SYSTEMCTL, 'daemon-reload'), timeout=30)
        if interrupted is None or host.unit('containerd.service', 'LoadState')['LoadState'] != 'not-found':
            host.run((SYSTEMCTL, 'disable', '--now', 'containerd.service'), timeout=60)
        need(host.unit('containerd.service', 'ActiveState')['ActiveState'] == 'inactive', 'containerd encore actif')
        topology(host, node, worker)
        log('REMOVE_PACKAGES')
        if packages:
            host.run((RPM, '-e', *packages), timeout=120)
        need(not installed(), 'paquet encore installé')
        log('REMOVE_FILES')
        for path in WIPE_TREES:
            topology(host, node, worker)  # No mount may appear below a tree about to be removed.
            found = host.entry(path, 'dir')
            if found is not None:
                need(present[path] is not None and found[:2] == present[path][:2], 'répertoire remplacé : ' + path)
                shutil.rmtree(host.path(path))
        for path in WIPE_FILES:
            if host.entry(path, 'file') is not None:
                host.path(path).unlink()
        for path in WIPE_LINKS:
            if host.path(path).is_symlink():
                host.path(path).unlink()
        host.run((SYSTEMCTL, 'daemon-reload'), timeout=30)
        for name in (UNIT, 'containerd.service'):
            need(host.unit(name, 'LoadState')['LoadState'] == 'not-found', 'unité encore présente : ' + name)
    return 'SEC65_NODE_WIPED'


def control(host, plan, ip, worker, cp, journal):
    node = plan['nodes']['kube-1']
    topology(host, node, worker)
    unit(host, active=True)
    first = host.observe(node, ip, plan['ca_file_sha256'])
    ids, pod_paths = sandbox(host, node, first)
    config = cp_files(host, worker, pod_paths)
    disk = member_entries(host, cp)
    who = membership(host, node, ip, first, ids[-1][2])
    cluster_version(host, plan, ip, worker)
    protected(host, plan, ip)
    need(host.observe(node, ip, plan['ca_file_sha256']) == first and sandbox(host, node, first) == (ids, pod_paths) and
         membership(host, node, ip, first, ids[-1][2]) == who, 'dérive avant arrêt kube-1')
    before_deadline(plan, 300)
    with journal.arm() as log:
        topology(host, node, worker)
        log(f'ETCD_MEMBER {who[0]} {who[1]}')
        log('STOP_KUBELET')
        unit(host, active=True)
        host.run((SYSTEMCTL, 'stop', UNIT), timeout=20)
        mask(host)
        need(host.observe(node, ip, plan['ca_file_sha256']) == first and sandbox(host, node, first) == (ids, pod_paths) and
             membership(host, node, ip, first, ids[-1][2]) == who, 'dérive après arrêt kubelet')
        for name, pod, container in ids:
            before_deadline(plan, 60)
            topology(host, node, worker)
            host.runtime()
            log('STOP_STATIC ' + name)
            host.run(CRI + ('stop', '-t', '10', container), timeout=15)
            stopped = read_json(host, CRI + ('inspect', '-o', 'json', container))['status']
            need(stopped['id'] == container and stopped['state'] == 'CONTAINER_EXITED' and
                 stopped['exitCode'] in EXITS[name], 'arrêt de conteneur non confirmé')
            host.run(CRI + ('rm', container), timeout=8)
            host.run(CRI + ('stopp', pod), timeout=15)
            stopped = read_json(host, CRI + ('inspectp', '-o', 'json', pod))['status']
            need(stopped['id'] == pod and stopped['state'] == 'SANDBOX_NOTREADY', 'arrêt de sandbox non confirmé')
            host.run(CRI + ('rmp', pod), timeout=8)
        def fence():
            before_deadline(plan)
            topology(host, node, worker)
        fence()
        unit(host, masked=True)
        host.runtime()
        need(not host.run(CRI + ('pods', '-q')) and not host.run(CRI + ('ps', '-a', '-q')), 'CRI non libéré')
        need(not any((host.path('/proc') / first[i][0].name).exists() for i in (1, 2)) and
             not any(addr.endswith((':094B', ':094C', ':192B')) for addr, _ in listeners(host)), 'etcd ou API encore actif')
        files = cp_files(host, worker, pod_paths)
        need(files[KUBE] == config[KUBE] and files['/var/lib/kubelet'][0] == config['/var/lib/kubelet'][0] and
             all(entry in stable(host, config['/var/lib/kubelet'][1])
                 for entry in stable(host, files['/var/lib/kubelet'][1])),
             'dérive des fichiers kubeadm avant démontage')
        need(member_entries(host, cp) == disk, 'racine etcd remplacée depuis l’attestation')
        before_deadline(plan, 75)
        log('IRREVERSIBLE_ETCD_DELETE')
        member_entries(host, cp, expected=disk, check_mounts=fence)
        fence()
        need(cp_files(host, worker, pod_paths) == files, 'dérive des fichiers kubeadm après démontage etcd')
        log('CLEANUP_STATIC_FILES')
        cp_cleanup(host, cp, files, fence)
        host.drop_networks()
        fence()
        unit(host, masked=True)
        clean(host, worker)


def load(source, name):
    scope = {'__name__': name}
    exec(compile(source, name, 'exec'), scope)
    return scope


def host_class(worker, cp):
    class ControlHost(worker['Host'], cp['Host']):
        def observe(self, *args):
            try:
                return super().observe(*args)
            except cp['Refusal'] as error:
                raise ValueError(str(error)) from None
    return ControlHost


def execute(host, action, name, plan, receipts, ip, worker, cp):
    names = ('kube-2', 'kube-3', 'kube-1')
    need(name in names and type(receipts) is dict, 'cible ou preuves hors lab')
    is_cp = name == 'kube-1'
    kind = 'control-plane' if is_cp else 'worker'
    need(action in ('teardown-' + kind, 'verify-teardown-' + kind, 'prepare', 'archive-campaign', 'wipe-node',
                    *(('verify-data-control-plane',) if is_cp else ())), 'phase hors cible')
    journal = Journal(host.path(JOURNAL), host.owner, plan, name)
    if action == 'archive-campaign':
        return archive(host, plan, name, worker, journal)
    worker['approval'](plan, 'kube-2')
    host.profile = worker['VERSIONS'][plan['cluster_version']]
    need(ip == plan['nodes']['kube-1']['private_ip'], 'IP d’API différente du plan')
    need(re.fullmatch(worker['UUID'], plan['run_id']) and
         len({n['boot'] for n in plan['nodes'].values()}) == 3 and
         len({key_bytes(n['receipt_key']) for n in plan['nodes'].values()}) == 3, 'identifiants de campagne non admissibles')
    before_deadline(plan)
    worker['FENCES'] += (STATE, KUBE, '/etc/systemd/system/kubelet.service', cp['PENDING'])
    if action == 'wipe-node':
        worker['FENCES'] += WIPE_TREES + WIPE_FILES
    node = plan['nodes'][name]
    topology(host, node, worker)
    attrs = host.path(STATE).lstat()
    need(host.entry(STATE, 'dir') is not None and stat.S_IMODE(attrs.st_mode) == 0o700, 'répertoire de transaction non admissible')
    need(not os.path.lexists(host.path(ARCHIVE + '/' + plan['run_id'])),
         'campagne déjà archivée : nouveau run_id et nouvelle clé exigés')
    current = journal.read()
    ended = journal.ended(current)
    need(current is None or ended, 'journal existant : réconcilier sans relance')
    wipe_journal = Journal(host.path(WIPED), host.owner, plan, name)
    wiped = wipe_journal.read()
    # An unfinished wipe can only be proven stopped, or continued: never prepared over.
    need(wiped is None or (ended and (wipe_journal.ended(wiped) or action.startswith(('wipe-', 'verify-teardown-')))),
         'remise à nu inachevée : la terminer par wipe-node')
    need(not os.path.lexists(host.path(cp['PENDING'])) and not os.path.lexists(host.path(worker['PENDING'])),
         'ancienne tentative à réconcilier sans relance')
    required = (names if action in ('prepare', 'wipe-node') else () if action == 'verify-data-control-plane'
                else names[:names.index(name)])
    for previous in required:
        need(previous in receipts, 'preuve manquante : ' + previous)
        verify(plan, previous, receipts[previous])
    if action == 'teardown-worker' and plan['cluster_version'] != '1.30.14':
        # Only kube-1 can list the data: prove its absence, or the accord, before the first worker goes.
        need(DATA_PROOF in receipts, 'preuve manquante : ' + DATA_PROOF)
        verify(plan, 'kube-1', receipts[DATA_PROOF], 'DATA')
    if action == 'verify-data-control-plane':
        need(current is None, 'démontage terminé : inventaire impossible')
        unit(host, active=True)
        host.observe(node, ip, plan['ca_file_sha256'])
        cluster_version(host, plan, ip, worker)
        protected(host, plan, ip)
        return 'SEC65_RECEIPT:' + sign(host, plan, name, 'DATA')
    if action == 'wipe-node':
        need(ended, 'remise à nu interdite sans démontage terminé')
        need(not wipe_journal.ended(wiped), 'remise à nu déjà terminée')
        return wipe(host, plan, node, worker, wipe_journal, wiped)
    if action == 'prepare':
        need(ended, 'préparation interdite sans journal terminé')
        # Wiped host: no crictl nor kubelet until this very phase installs them.
        values = settled(host, worker, wiped is not None)
        topology(host, node, worker)
        if wiped is not None and values['LoadState'] == 'not-found':
            return 'SEC65_PREPARE_ALLOWED'
        if 'renews' in plan and looping(values):
            host.run((SYSTEMCTL, 'stop', UNIT), timeout=20)
            unit(host)
            return 'SEC65_PREPARE_KUBELET_STOPPED'
        need(values['ActiveState'] == 'inactive' and values['MainPID'] == '0' and values['LoadState'] in ('masked', 'loaded'),
             'kubelet inattendu avant préparation')
        if values['LoadState'] == 'masked':
            unit(host, masked=True)
            host.run((SYSTEMCTL, 'unmask', UNIT), timeout=15)
            unit(host)
            return 'SEC65_PREPARE_UNMASKED'
        unit(host)
        return 'SEC65_PREPARE_ALLOWED'
    if action.startswith('verify-'):
        need(ended, 'worker non prêt ou démontage non terminé')
        values = settled(host, worker, wiped is not None)
        if wiped is not None and values['LoadState'] in ('masked', 'not-found'):
            need(values['ActiveState'] == 'inactive' and values['MainPID'] == '0', 'kubelet actif après démontage')
        elif 'renews' in plan and values['LoadState'] == 'loaded':
            # Already unmasked by `prepare` in an earlier window, and still without any cluster.
            if not looping(values):
                unit(host)
        else:
            unit(host, masked=True)
        topology(host, node, worker)
        return 'SEC65_RECEIPT:' + sign(host, plan, name)
    need(not ended, 'démontage terminé : utiliser la vérification')
    # kube-3 and kube-1 already need the receipts of the nodes before them, signed again under the renewed plan.
    need('renews' not in plan or required, 'plan renouvelé sans aucun nœud démonté : nouvelle campagne exigée')
    sign(host, plan, name)  # Prove the local signing key matches the reviewed plan before arming.
    if is_cp:
        control(host, plan, ip, worker, cp, journal)
    else:
        # Do not stop or clear a worker with workloads, mounts or unknown state; only native release is allowed.
        active = host.unit(UNIT, 'ActiveState')['ActiveState'] == 'active'
        unit(host, active=active)
        state, populated = host.snapshot(node, stopped=not active)
        need(populated, 'worker non prêt : aucun état joint à qualifier')
        api = ip + ':6443'
        worker['attest'](host, plan, node, api, state)
        worker['observed'](host, plan, node, 'kubelet.conf')
        before_deadline(plan, 100)
        with journal.arm() as log:
            if active:
                need(host.snapshot(node, stopped=False) == (state, populated), 'libération worker modifiée')
                log('STOP_KUBELET')
                unit(host, active=True)
                host.run((SYSTEMCTL, 'stop', UNIT), timeout=20)
            log('CLEANUP_WORKER')
            host.drop_networks()
            need(worker['execute'](host, action, name, plan, api), 'nettoyage worker non démontré')
            topology(host, node, worker)
            mask(host)
            clean(host, worker)
    return 'SEC65_TEARDOWN_COMPLETE'


def main():
    worker = load(sys.argv[1], 'worker')
    cp = load(sys.argv[2], 'preflight')
    action, name, raw, proofs, ip = sys.argv[3:]
    need(os.getuid() == os.geteuid() == 0 and os.environ.get('SUDO_USER') == 'ec2-user', 'exiger sudo local depuis ec2-user')
    host = (host_class(worker, cp) if name == 'kube-1' else worker['Host'])()
    print(execute(host, action, name, json.loads(raw), json.loads(proofs), ip, worker, cp))


if __name__ == '__main__':
    try:
        main()
    except (ValueError, KeyError, TypeError, OSError, sp.SubprocessError) as error:
        message = str(error) if type(error) is ValueError and not hasattr(error, 'doc') else type(error).__name__
        sys.exit('SEC65 REFUS : ' + message.replace('\r', ' ').replace('\n', ' '))
