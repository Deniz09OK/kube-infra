"""SEC-65: fenced kubeadm worker cleanup after native workload teardown."""

from hashlib import sha256
import os
from pathlib import Path
import re
import socket
import stat
import struct
import subprocess
import time

K = '/etc/kubernetes/'
L = '/var/lib/kubelet'
CRI = '/run/containerd/containerd.sock'
PENDING = '/run/kube-sec65-worker-teardown.pending'
NETWORKS = '/var/lib/cni/networks'
CONFIGS = tuple(K + name + '.conf' for name in (
    'admin', 'super-admin', 'controller-manager', 'scheduler', 'kubelet', 'bootstrap-kubelet',
))
CP_ONLY = CONFIGS[:4]
TREES = (K + 'manifests', K + 'pki', L)
FENCES = TREES + CONFIGS + ('/var/lib/etcd', NETWORKS, PENDING, CRI)
CLEANUP = ('/usr/bin/kubeadm', 'reset', 'phase', 'cleanup-node', '--cert-dir=' + K + 'pki',
           '--cri-socket=unix://' + CRI, '--cleanup-tmp-dir=false')
UUID = r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}'
CERT = r'kubelet-client-\d{4}-\d\d-\d\d-\d\d-\d\d-\d\d\.pem'
WORKER_ENTRIES = {
    'config.yaml': 'file', 'instance-config.yaml': 'file', 'kubeadm-flags.env': 'file',
    'cpu_manager_state': 'file', 'memory_manager_state': 'file', 'pki': 'dir',
    'pki/kubelet.crt': 'file', 'pki/kubelet.key': 'file', 'pki/kubelet-client-current.pem': 'link',
    'checkpoints': 'dir', 'pods': 'dir', 'plugins': 'dir', 'plugins_registry': 'dir', 'pod-resources': 'dir',
    'pod-resources/kubelet.sock': 'socket', 'device-plugins': 'dir',
    'device-plugins/kubelet.sock': 'socket', 'device-plugins/kubelet_internal_checkpoint': 'file',
}
# Liste fermée. Ce qui est commun aux deux versions (checkpoints, plugins, journaux 0666) reste hors de ce tableau.
# 1.30.14 : ce qui a réellement passé lors de la bascule. 1.37.4 : relevé sur kube-1 et kube-2 reconstruits.
# entries : chemins propres à la version ; files : noms connus seulement par leur forme ;
# volatile : répertoire dont le kubelet peut retirer lui-même le socket en s'arrêtant (sources ; non observé).
VERSIONS = {
    '1.30.14': {'etcd': '3.5.', 'entries': {}, 'files': 'pki/' + CERT, 'volatile': ()},
    '1.37.4': {
        'etcd': '3.7.', 'files': 'pki/' + CERT + r'|image_manager/(?:pulling|pulled)/sha256-[0-9a-f]{64}',
        'volatile': ('pods-api',),
        'entries': {
            'image_manager': 'dir', 'image_manager/pulling': 'dir', 'image_manager/pulled': 'dir',
            'allocated_pods_state': 'file', 'actuated_pods_state': 'file', 'dra_manager_state': 'file',
            'pods-api': 'dir', 'pods-api/pods-api.sock': 'socket',
        },
    },
}
# 'termlog' : termination-log créé en 0666 par kubelet (seul mode relevé), sous un répertoire root 0750.
KINDS = {stat.S_IFDIR: 'dir', stat.S_IFREG: 'file', stat.S_IFLNK: 'link', stat.S_IFSOCK: 'socket'}
KUBELET_STOPPED = {
    'LoadState': 'loaded', 'ActiveState': 'inactive', 'SubState': 'dead', 'MainPID': '0', 'ControlPID': '0',
    **dict.fromkeys(('ExecStop', 'ExecStopPost', 'RequiredBy', 'RequisiteOf', 'BoundBy', 'ConsistsOf',
                     'PropagatesStopTo'), ''),
}
WORKER_CONFIG = ('/usr/bin/kubectl', '--kubeconfig=' + K + 'kubelet.conf', 'config', 'view', '--minify',
                 r'-o=jsonpath={.clusters[0].cluster.server}{"\n"}{.users[0].user.client-certificate}')
# Après join, l'utilisateur du contexte s'appelle default-auth : seul le certificat porte l'identité du nœud.
WORKER_CERT = ('/usr/bin/openssl', 'x509', '-in', L + '/pki/kubelet-client-current.pem', '-noout', '-subject',
               '-nameopt', 'RFC2253')
NODE_VERSION = '-o=jsonpath={.status.nodeInfo.kubeletVersion}'


def need(ok, message):
    if not ok:
        raise ValueError(message)


def within(child, parent):
    return child == parent or child.startswith(parent.rstrip('/') + '/')


def unescape(value):
    return re.sub(r'\\([0-7]{3})', lambda m: chr(int(m[1], 8)), value)


def mount_fence(text, expected):
    mounts = []
    for line in text.splitlines():
        left, right = line.split(' - ', 1)
        mid, _, dev, root, target, *_ = left.split()
        fstype, *_ = right.split()
        root, target = unescape(root), unescape(target)
        need(root.startswith('/') and target.startswith('/'), 'mountinfo invalide')
        mounts.append((mid, dev, root, target, fstype))
    roots = [m for m in mounts if m[3] == '/']
    need(len(roots) == 1 and roots[0][1:4] == (expected, '/', '/') and roots[0][4] in ('xfs', 'ext4'),
         'support racine local autorisé non retrouvé')
    run = [m for m in mounts if m[3] == '/run']
    need(len(run) == 1 and run[0][2:] == ('/', '/run', 'tmpfs'), '/run hors du tmpfs système attendu')
    for mount in mounts:
        _, dev, root, target, _ = mount
        if mount in roots or mount in run:
            continue
        for path in FENCES:
            need(not (within(target, path) or within(path, target)), 'montage dans le périmètre : ' + target)
            if dev == expected:
                need(not (within(root, path) or within(path, root)), 'alias du périmètre : ' + target)
    return roots[0], run[0]


def approval(plan, node):
    roles = {'kube-1': 'control-plane', 'kube-2': 'worker', 'kube-3': 'worker'}
    need(node in ('kube-2', 'kube-3') and set(plan['nodes']) == set(roles), 'cible hors lab worker')
    need(plan.get('cluster_version') in VERSIONS,
         'version du cluster absente ou hors liste fermée : ' + ', '.join(VERSIONS))
    uuids = set()
    names = set()
    for name, role in roles.items():
        item = plan['nodes'][name]
        need(item['role'] == role and re.fullmatch(UUID, item['uuid']) and re.fullmatch(UUID, item['boot']),
             'identité ou rôle non approuvé : ' + name)
        need(re.fullmatch(r'[1-9]\d*:\d+', item['root_dev']), 'support racine non approuvé : ' + name)
        need(re.fullmatch(r'[a-z0-9][a-z0-9.-]{0,252}', item['kubelet_name']), 'nom Kubernetes non approuvé : ' + name)
        uuids.add(item['uuid'])
        names.add(item['kubelet_name'])
    need(len(uuids) == len(names) == 3, 'identités VM / kubelet non uniques')
    need(plan['authorization'] == 'SEC-65:lab-disposable-no-backup' and
         plan['maintenance'] == 'native-release-and-protected-host-paths-reviewed', 'maintenance SEC-65 non attestée')
    need(re.fullmatch(r'[0-9a-f]{64}', plan['ca_file_sha256']), 'empreinte publique de CA non approuvée')
    start, end = plan['not_before'], plan['not_after']
    need(type(start) is int and type(end) is int and 0 < end - start <= 3600,
         'fenêtre SEC-65 invalide (maximum une heure)')
    return plan['nodes'][node]


class Host:
    profile = {}  # Set from the approved plan before any tree is read.

    def __init__(self, root=Path('/'), owner=0):
        self.root, self.owner = root, owner

    def path(self, name):
        return self.root / name.lstrip('/')

    def run(self, argv, timeout=8):
        return subprocess.run(argv, check=True, capture_output=True, text=True, timeout=timeout,
                              stdin=subprocess.DEVNULL, env={'PATH': '/usr/bin:/usr/sbin', 'LC_ALL': 'C', 'HOME': '/'}).stdout

    def unit(self, name, *properties):
        pairs = self.run(('/usr/bin/systemctl', 'show', '--all', '-p', ','.join(properties), name)).splitlines()
        values = dict(pair.split('=', 1) for pair in pairs)
        # systemd 252 (AL2023) omet les listes de commandes vides, même avec --all.
        for name in {'ExecStop', 'ExecStopPost'} & set(properties):
            values.setdefault(name, '')
        need(set(values) == set(properties) and len(dict(pair.split('=', 1) for pair in pairs)) == len(pairs),
             'réponse systemd incomplète')
        return values

    def runtime(self):
        unit = self.unit('containerd.service', 'ActiveState', 'MainPID')
        pid = int(unit['MainPID'])
        need(unit['ActiveState'] == 'active' and pid > 1, 'containerd inactif')
        ns = self.path('/proc/self/ns/mnt').stat()
        for p in (1, pid):
            other = self.path(f'/proc/{p}/ns/mnt').stat()
            need((ns.st_dev, ns.st_ino) == (other.st_dev, other.st_ino), 'namespace de montage distinct')
        with socket.socket(socket.AF_UNIX) as conn:
            conn.settimeout(4)
            conn.connect(str(self.path(CRI)))
            peer, uid, _ = struct.unpack('3i', conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        need(peer == pid and uid == self.owner, 'le socket CRI ne correspond pas au processus containerd')
        return pid

    def entry(self, name, kind):
        target = self.path(name)
        for path in reversed((target, *target.parents)):
            if path == self.root or self.root not in path.parents:
                continue
            try:
                st = path.lstat()
            except FileNotFoundError:
                return None
            expected = kind if path == target else 'dir'
            need(KINDS.get(stat.S_IFMT(st.st_mode)) == ('file' if expected == 'termlog' else expected) and
                 st.st_uid == self.owner and
                 (expected in ('socket', 'link', 'termlog') or st.st_mode & 0o022 == 0) and
                 (expected != 'termlog' or stat.S_IMODE(st.st_mode) == 0o666) and
                 (expected not in ('file', 'termlog') or st.st_nlink == 1), 'type / propriétaire / lien refusé : ' + str(path))
        return (st.st_dev, st.st_ino, st.st_mode, st.st_ctime_ns)

    def expect_absent(self, path, kind):
        need(self.entry(path, kind) is None, 'marqueur hors périmètre : ' + path)

    def drop_networks(self):
        # Calico (install-cni) laisse ce répertoire vide ; rmdir refuse tout bail host-local restant.
        self.tree(NETWORKS, {})
        if self.entry(NETWORKS, 'dir') is not None:
            self.path(NETWORKS).rmdir()

    def tree(self, base, allowed):
        entries = []
        root = self.entry(base, 'dir')
        if root is None:
            return root, entries

        def visit(directory):
            for path in sorted(directory.iterdir()):
                relative = str(path.relative_to(self.path(base)))
                kind = allowed.get(relative)
                if kind is None and base == L and re.fullmatch(self.profile['files'], relative):
                    kind = 'file'
                need(kind is not None, 'résidu non attribué : ' + base + '/' + relative)
                ident = self.entry(base + '/' + relative, kind)
                need(ident is not None, 'dérive pendant la lecture du répertoire')
                if kind == 'link':
                    link = os.readlink(path)
                    candidate = L + '/pki/' + link if '/' not in link else link
                    match = re.fullmatch(L + '/pki/' + CERT, candidate)
                    # Production kubelet writes an absolute or sibling link; never dereference it.
                    need(match and self.entry(L + '/pki/' + Path(candidate).name, 'file'), 'lien kubelet non attribué')
                entries.append((relative, ident))
                if kind == 'dir':
                    visit(path)

        visit(self.path(base))
        return root, entries

    def snapshot(self, node, *, stopped=True):
        # Observe topology before reading any potentially mounted path.
        text = self.path('/proc/self/mountinfo').read_text()
        mounts = mount_fence(text, node['root_dev'])
        root = self.root.stat().st_dev
        need(f'{os.major(root)}:{os.minor(root)}' == node['root_dev'], 'support de / différent de mountinfo')
        need(self.path('/sys/class/dmi/id/product_uuid').read_text().strip().lower() == node['uuid'] and
             self.path('/proc/sys/kernel/random/boot_id').read_text().strip() == node['boot'], 'VM ou boot différent')
        for path in CP_ONLY:
            self.expect_absent(path, 'file')
        self.tree(NETWORKS, {})
        self.tree('/var/lib/etcd', {})
        if stopped:
            need(self.unit('kubelet.service', *KUBELET_STOPPED) == KUBELET_STOPPED,
                 'kubelet non arrêté ou propagation / hook systemd non qualifié')
        cri_id = self.entry(CRI, 'socket')
        need(cri_id is not None, 'socket CRI absent')
        pid = self.runtime()
        cri = ('/usr/bin/crictl', '-D=false', '-r', 'unix://' + CRI, '-i', 'unix://' + CRI)
        need(self.run(cri + ('pods', '-q')) == '' and self.run(cri + ('ps', '-a', '-q')) == '',
             'libération kubelet/CRI/CNI non prouvée : sandbox ou conteneur encore présent')
        self.tree(TREES[0], {})
        pki = self.tree(TREES[1], {'ca.crt': 'file'})
        kubelet = self.tree(L, WORKER_ENTRIES | self.profile['entries'])
        confs = tuple(self.entry(path, 'file') for path in CONFIGS[4:])
        need(self.path('/proc/self/mountinfo').read_text() == text, 'dérive des montages pendant la lecture')
        return (mounts, pid, cri_id, pki, kubelet, confs), bool(pki[1] or kubelet[1] or any(confs))


def binary(host, plan):
    wanted = 'v' + plan['cluster_version']
    need(host.run(('/usr/bin/kubeadm', 'version', '-o', 'short')).strip() == wanted, 'kubeadm attendu : ' + wanted)


def observed(host, plan, node, kubeconfig):
    """The kubelet version seen by the API must match the plan too."""
    wanted = 'v' + plan['cluster_version']
    found = host.run(('/usr/bin/kubectl', '--kubeconfig=' + K + kubeconfig, '--cache-dir=/dev/null',
                      '--request-timeout=8s', 'get', 'node', node['kubelet_name'], NODE_VERSION), timeout=12)
    need(found == wanted, 'version observée du nœud différente du plan : ' + wanted)


def attest(host, plan, node, api, state):
    # Require normal joined-worker markers instead of adopting partial/unknown state.
    need(state[-1][0] is not None and state[-1][1] is None and
         {'config.yaml', 'kubeadm-flags.env'} <= {name for name, _ in state[-2][1]},
         'empreinte kubeadm worker absente ou partielle')
    ca = K + 'pki/ca.crt'
    need(host.entry(ca, 'file') is not None, 'CA worker absente')
    with os.fdopen(os.open(host.path(ca), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as cert:
        need(sha256(cert.read(65536)).hexdigest() == plan['ca_file_sha256'] and not cert.read(1),
             'CA worker différente de celle du lab approuvé')
    need(host.run(WORKER_CONFIG) == f'https://{api}\n{L}/pki/kubelet-client-current.pem' and
         host.run(WORKER_CERT).strip() == f"subject=CN=system:node:{node['kubelet_name']},O=system:nodes",
         'kubeconfig worker non associé au nœud / API approuvés')
    binary(host, plan)


def execute(host, action, name, plan, api):
    need(action in ('teardown-worker', 'verify-teardown-worker'), 'phase inconnue')
    node = approval(plan, name)
    host.profile = VERSIONS[plan['cluster_version']]

    def window(seconds=0):
        now = time.time()
        need(plan['not_before'] <= now and now + seconds < plan['not_after'], 'hors fenêtre SEC-65')

    window()
    state, populated = host.snapshot(node)
    pending = host.entry(PENDING, 'file')
    if action == 'verify-teardown-worker':
        need(not populated and pending is None, 'worker non prêt pour prepare (ou exécution à réconcilier)')
        return False
    need(pending is None, 'tentative précédente indéterminée : ne pas relancer')
    if not populated:
        return False
    attest(host, plan, node, api, state)
    need(host.snapshot(node) == (state, populated), 'dérive avant nettoyage')
    window(60)
    fd = os.open(host.path(PENDING), os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY, 0o600)
    os.close(fd)
    need(host.snapshot(node) == (state, populated), 'dérive à la frontière de mutation : réconcilier')
    window(60)
    host.run(CLEANUP, timeout=60)
    _, remaining = host.snapshot(node)
    need(not remaining, 'cleanup-node incomplet : réconcilier sans relance automatique')
    host.path(PENDING).unlink()
    return True
