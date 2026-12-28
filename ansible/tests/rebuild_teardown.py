#!/usr/bin/env python3
"""Exercise the teardown tags in a private network namespace, without sudo or host writes."""

import base64
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import signal
import subprocess as sp
import sys
import tempfile
import time

ANSIBLE = Path(__file__).resolve().parents[1]
TASK = Path('roles/common/tasks/rebuild-teardown.yml')
SOURCE = Path('roles/common/files/rebuild-teardown.py')
CP = runpy.run_path(str(ANSIBLE / 'tests/teardown_control_plane_preflight.py'))
WORKER = runpy.run_path(str(ANSIBLE / 'tests/teardown_worker.py'))
IP = CP['IP']
JOURNAL = 'var/lib/kube-sec65/teardown.log'
PACKAGES = ('kubeadm', 'kubelet', 'kubectl', 'cri-tools', 'kubernetes-cni', 'containerd', 'runc')
PREFIX = ('  become: true\n  no_log: true\n  ansible.builtin.command:\n'
          '    expand_argument_vars: false\n    argv:\n      - /usr/bin/python3\n      - -I\n      - -c\n')


def command(*args):
    return sp.check_output(args, stderr=sp.PIPE)


def make_plan(root, version='1.30.14', run=1):
    plan = WORKER['plan'](root, version)
    plan['run_id'] = f'd0000000-0000-0000-0000-00000000000{run}'
    plan['not_after'] = plan['not_before'] + 3600  # Longest admitted: these suites run for several minutes.
    for node, ip in zip(plan['nodes'].values(), (IP, '10.0.0.212', '10.0.0.213')):
        node['private_ip'] = ip
        os_key = root / node['uuid']
        command('/usr/bin/openssl', 'genpkey', '-algorithm', 'ED25519', '-out', str(os_key))
        der = command('/usr/bin/openssl', 'pkey', '-in', str(os_key), '-pubout', '-outform', 'DER')
        node['receipt_key'] = base64.b64encode(der).decode()
    return plan


def place_key(root, control, plan, node):
    location = root / 'var/lib/kube-sec65'
    location.mkdir(mode=0o700, parents=True, exist_ok=True)
    shutil.copyfile(control / plan['nodes'][node]['uuid'], location / 'attest.key')
    (location / 'attest.key').chmod(0o600)


def signed(control, plan, node, state='COMPLETE'):
    """Receipt of another node, with the documented format and the real OpenSSL."""
    canonical = json.dumps(plan, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode()
    data = control / 'material'
    data.write_text(f'SEC65/v1\n{sha256(canonical).hexdigest()}\n{node}\n{state}\n')
    return base64.b64encode(command('/usr/bin/openssl', 'pkeyutl', '-sign', '-inkey', str(control / plan['nodes'][node]['uuid']),
                                    '-rawin', '-in', str(data))).decode()


def make_cp(root, case, control, plan):
    CP['make'](root, case)
    modern = plan['cluster_version'] == '1.37.4'
    CP['write'](root / 'var/lib/etcd/member/wal/0000000000000000-0000000000000000.wal', 'wal')
    CP['write'](root / 'var/lib/etcd/member/wal/1.tmp', '')  # Tampon alterné par etcd (0.tmp ou 1.tmp).
    CP['write'](root / 'proc/412/environ', 'PATH=/usr/bin\0')
    cli = root / 'proc/412/cmdline'
    cli.write_text(cli.read_text() + '--client-cert-auth=true\0--cert-file=/etc/kubernetes/pki/etcd/server.crt\0'
                   '--key-file=/etc/kubernetes/pki/etcd/server.key\0--trusted-ca-file=/etc/kubernetes/pki/etcd/ca.crt\0'
                   + ('--feature-gates=InitialCorruptCheck=true\0--watch-progress-notify-interval=5s\0' if modern else
                      '--experimental-initial-corrupt-check=true\0--experimental-watch-progress-notify-interval=5s\0'))
    (root / 'proc/412/fd').mkdir()
    (root / 'proc/412/fd/8').symlink_to('socket:[12345]')
    CP['write'](root / 'proc/net/tcp', 'head\n 0: 0100007F:094B 00000000:0000 0A 0:0 00:0 0 0 0 12345\n')
    CP['write'](root / 'proc/net/tcp6', 'head\n')
    for n, label in enumerate(('kube-scheduler', 'kube-controller-manager', 'kube-apiserver', 'etcd'), 1):
        pod = root / f'var/lib/kubelet/pods/{str(n) * 32}'
        for log in ('113355aa', '99bbddff'):  # Instance courante et redémarrage antérieur.
            CP['write'](pod / f'containers/{label}/{log}', '')
            (pod / f'containers/{label}/{log}').chmod(0o666)
        (pod / 'plugins').mkdir()
    (root / 'var/lib/kubelet/checkpoints').mkdir(mode=0o700)
    (root / 'var/lib/cni/networks').mkdir(parents=True)
    if case == 'cni-lease':
        CP['write'](root / 'var/lib/cni/networks/k8s-pod-network/10.0.0.9', '')
    if case == 'termlog-mode':
        (root / f'var/lib/kubelet/pods/{"4" * 32}/containers/etcd/99bbddff').chmod(0o777)
    if case == 'unknown-pod-file':
        CP['write'](root / f'var/lib/kubelet/pods/{"4" * 32}/containers/etcd/inconnu', '')
    if modern:
        WORKER['modern_kubelet'](root)
    if case.startswith('records'):
        (root / 'var/lib/etcd/member/wal/1.tmp').unlink()  # Le relevé porte 0.tmp.
        WORKER['lay_records'](root, 'kube-1', case != 'records-busy')
    place_key(root, control, plan, 'kube-1')


def rejoin(root):
    """The host as left by `prepare` then a 1.37.4 join: running kubelet, journal and key still there."""
    for path in ('etc/kubernetes/kubelet.conf', 'etc/kubernetes/pki/ca.crt', 'var/lib/kubelet/config.yaml',
                 'var/lib/kubelet/kubeadm-flags.env', 'var/lib/kubelet/pki/kubelet-client-2026-12-01-00-00-00.pem'):
        WORKER['write'](root / path, 'sentinel')
    (root / 'etc/kubernetes/manifests').mkdir(exist_ok=True)
    (root / 'var/lib/kubelet/checkpoints').mkdir(mode=0o700)
    (root / 'var/lib/cni/networks').mkdir(parents=True)
    (root / 'var/lib/kubelet/pki/kubelet-client-current.pem').symlink_to('kubelet-client-2026-12-01-00-00-00.pem')
    WORKER['modern_kubelet'](root)
    (root / 'fixture-stopped').unlink()
    (root / 'fixture-actions').unlink()


def proof(output):
    matches = re.findall(r'SEC65_RECEIPT:[A-Za-z0-9+/=]+', output)
    assert len(matches) == 1, output
    return matches[0].split(':')[1]


def transport(case, root, source, worker_source, cp_source, tag, node, raw, proofs, ip):
    assert source == (ANSIBLE / SOURCE).read_text().rstrip()
    assert worker_source == (ANSIBLE / WORKER['SCRIPT']).read_text().rstrip()
    assert cp_source == (ANSIBLE / CP['CP']).read_text().rstrip()
    assert ip == IP
    ns = {'__name__': 'fixture'}
    exec(compile(source, str(SOURCE), 'exec'), ns)
    worker = ns['load'](worker_source, 'worker')
    cp = ns['load'](cp_source, 'preflight')
    base = ns['host_class'](worker, cp)
    plan = json.loads(raw)
    cp_action = node == 'kube-1'
    cri = ns['CRI']
    names = ns['STATIC']
    keys = [str(n) * 64 for n in range(1, 9)]
    pod_ids, container_ids = dict(zip(names, keys[:4])), dict(zip(names, keys[4:]))
    pod_uids = {n: ident[:32] for n, ident in pod_ids.items()}
    logs = dict.fromkeys(names, '113355aa')
    if case.startswith('records') and cp_action:  # Real UIDs and termination logs of the static pods.
        found = re.findall(r'^var/lib/kubelet/pods/([0-9a-f]{32})/containers/([^/]+)/([0-9a-f]{8})$',
                           '\n'.join(WORKER['records'](node)), re.M)
        assert sorted(n for _, n, _ in found) == sorted(names)
        pod_uids, logs = {n: uid for uid, n, _ in found}, {n: log for _, n, log in found}
    events = root / 'fixture-actions'
    phase = root / 'etc/systemd/system/kubelet.service'
    version = f'v{plan.get("cluster_version")}'

    def kubectl(args):
        conf = 'admin.conf' if cp_action else 'kubelet.conf'
        head = ('/usr/bin/kubectl', f'--kubeconfig=/etc/kubernetes/{conf}', '--cache-dir=/dev/null', '--request-timeout=8s')
        assert args[:4] == head, args
        args = args[1:]
        if args[3:] == ('get', 'node', plan['nodes'][node]['kubelet_name'], '-o=jsonpath={.status.nodeInfo.kubeletVersion}'):
            return 'v1.36.0' if case == 'wrong-observed' else version
        assert cp_action and args[3] == f'--server=https://{ip}:6443', args
        if args[4:] == ('version', '-o', 'json'):
            return json.dumps({'serverVersion': {'gitVersion': 'v1.36.0' if case == 'wrong-server' else version}})
        everything = case.startswith('data-all')
        # Exact argv: an output format on Secrets would make the API server send their contents.
        if args[4:] == ('get', 'pv', '--no-headers'):
            return 'pv-efs   8Gi   RWX   Retain   Bound   app/mysql   efs      3d\n' if everything or case == 'data-pv' else ''
        if args[4:] == ('get', 'pvc', '-A', '--no-headers'):
            return 'app   mysql   Bound   pv-efs   8Gi   RWX   efs      3d\n' if everything or case == 'data-pvc' else ''
        assert args[4:] == ('get', 'secrets', '-A', '--show-labels', '--no-headers'), args
        rows = 'kube-system   bootstrap-token-abcdef   bootstrap.kubernetes.io/token   6   3d   <none>\n'
        if everything or case == 'data-key':
            rows += 'kube-system   sealed-secrets-keyx7k2p   kubernetes.io/tls   2   3d   <none>\n'
        if case == 'data-labelled-key':
            rows += 'ops   restored   kubernetes.io/tls   2   3d   a=b,sealedsecrets.bitnami.com/sealed-secrets-key=active\n'
        return rows

    class Double(base):
        def unit(self, name, *properties):
            packages = (root / 'fixture-packages').read_text().split() if (root / 'fixture-packages').exists() else ()
            if name == 'containerd.service':
                assert properties in (('ActiveState',), ('LoadState',)), properties
                stopped = packages == [] or (root / 'fixture-runtime-stopped').exists()
                return {'ActiveState': 'inactive' if stopped else 'active',
                        'LoadState': 'not-found' if packages == [] else 'loaded'} if len(properties) > 1 else {
                            properties[0]: ('inactive' if stopped else 'active') if properties == ('ActiveState',) else
                            'not-found' if packages == [] else 'loaded'}
            if packages == [] and not phase.is_symlink():
                values = {'LoadState': 'not-found', 'ActiveState': 'inactive', 'MainPID': '0'}
                return {key: values[key] for key in properties}
            assert name == ns['UNIT'], name
            loaded = 'masked' if phase.is_symlink() else 'loaded'
            active = not phase.is_symlink() and not (root / 'fixture-stopped').exists()
            values = dict.fromkeys(ns['PROPS'], '') | {
                'LoadState': loaded, 'ActiveState': 'active' if active else 'inactive',
                'SubState': 'running' if active else 'dead', 'MainPID': '260' if active else '0',
                'ControlPID': '0', 'FragmentPath': '/usr/lib/systemd/system/kubelet.service',
            }
            if loaded == 'loaded' and (root / 'fixture-looping').exists():
                values |= {'ActiveState': 'activating', 'SubState': 'auto-restart', 'MainPID': '0'}
            return {key: values[key] for key in properties}

        def runtime(self):
            return 320

        def alter(self, args):
            assert (root / JOURNAL).read_text().startswith('BEGIN '), args
            with events.open('a') as log:
                log.write(' '.join(args) + '\n')

        def run(self, args, timeout=8):
            assert isinstance(args, tuple)
            if args[0] == ns['SYSTEMCTL']:
                self.alter(args)
                if args[1:] in (('disable', '--now', 'containerd.service'), ('daemon-reload',)):
                    if args[1] == 'disable':
                        assert not (root / 'fixture-packages').exists() or (root / 'fixture-packages').read_text(), 'unit already gone'
                        (root / 'fixture-runtime-stopped').touch()
                        if case == 'wipe-interrupt-early':
                            os.kill(os.getpid(), signal.SIGTERM)
                elif args[1:] == ('stop', ns['UNIT']):
                    assert not cp_action or (root / 'var/lib/etcd/member/snap/db').exists()
                    (root / 'fixture-stopped').touch()
                    (root / 'fixture-looping').unlink(missing_ok=True)
                    # The 1.37 kubelet gracefully stops its pods API server, which unlinks the socket.
                    (root / 'var/lib/kubelet/pods-api/pods-api.sock').unlink(missing_ok=True)
                    if case == 'interrupt':
                        os.kill(os.getpid(), signal.SIGTERM)
                elif args[1:] == ('mask', ns['UNIT']):
                    phase.parent.mkdir(parents=True, exist_ok=True)
                    phase.symlink_to('/dev/null')
                elif args[1:] == ('unmask', ns['UNIT']):
                    phase.unlink()
                else:
                    raise AssertionError(args)
                return ''
            if args[0] == '/usr/bin/rpm':
                packages = root / 'fixture-packages'
                rpms = packages.read_text().split()
                if args[1:] == ('-qa', '--qf', '%{NAME}\\n'):
                    return '\n'.join(rpms) + '\n'
                inside = [n for n in rpms if n in PACKAGES]
                if args[1:] == ('-e', '--test', *inside):
                    if case == 'wipe-dependent':
                        raise sp.CalledProcessError(1, args, '', 'error: Failed dependencies:\n'
                                                    '\tcontainerd is needed by (installed) docker-25.0.8-1.aarch64\n')
                    return ''
                assert args[1:] == ('-e', *inside) and (root / 'fixture-runtime-stopped').exists(), args
                self.alter(args)
                if case == 'wipe-interrupt':
                    packages.write_text('kubelet\nkubectl')  # Transaction coupée au milieu.
                    os.kill(os.getpid(), signal.SIGTERM)
                packages.write_text('')  # Seuls les nôtres étaient suivis ici : voir PACKAGES.
                if case == 'wipe-interrupt-late':
                    os.kill(os.getpid(), signal.SIGTERM)
                return ''
            if args == ('/usr/bin/kubeadm', 'version', '-o', 'short'):
                return 'v1.36.0\n' if case == 'wrong-binary' else version + '\n'
            if args == worker['WORKER_CONFIG'] and not cp_action:
                return f'https://{ip}:6443\n{WORKER["PEM"]}'
            if args == worker['WORKER_CERT'] and not cp_action:
                return f'subject=CN=system:node:{plan["nodes"][node]["kubelet_name"]},O=system:nodes\n'
            if args[0] == '/usr/bin/kubectl':
                return kubectl(args)
            if args == worker['CLEANUP']:
                assert timeout == 60
                self.alter(args)
                assert not cp_action
                for item in ('etc/kubernetes/pki', 'etc/kubernetes/manifests', 'var/lib/kubelet'):
                    path = root / item
                    if path.exists():
                        shutil.rmtree(path)
                return (root / 'etc/kubernetes/kubelet.conf').unlink(missing_ok=True) or ''
            assert args[:len(cri)] == cri, args
            op = args[len(cri):]
            removed = set(events.read_text().splitlines()) if events.exists() else set()
            if op in (('pods', '-q'), ('ps', '-a', '-q')):
                if not cp_action:
                    return 'other-workload\n' if case == 'worker-still-busy' else ''
                op_name, ids = ('rmp', pod_ids) if op[0] == 'pods' else ('rm', container_ids)
                return '\n'.join(i for i in ids.values() if ' '.join(cri + (op_name, i)) not in removed)
            assert cp_action, args
            meta = {n: {'name': f'{n}-{plan["nodes"][node]["kubelet_name"]}', 'namespace': 'kube-system', 'uid': pod_uids[n]}
                    for n in names}
            if op == ('pods', '-o', 'json'):
                data = {'items': [{'metadata': meta[n], 'id': pod_ids[n]} for n in names]}
            elif op == ('ps', '-a', '-o', 'json'):
                data = {'containers': [{'metadata': {'name': n}, 'id': container_ids[n], 'podSandboxId': pod_ids[n],
                                        'state': 'CONTAINER_RUNNING'} for n in names]}
            elif op[:3] == ('inspectp', '-o', 'json'):
                n = next(n for n in names if pod_ids[n] == op[3])
                state = 'SANDBOX_NOTREADY' if ' '.join(cri + ('stopp', op[3])) in removed else 'SANDBOX_READY'
                data = {'status': {'id': op[3], 'metadata': meta[n], 'state': state,
                                   'annotations': {'kubernetes.io/config.source': 'file'},
                                   'linux': {'namespaces': {'options': {'network': 'NODE'}}}}}
            elif op[:3] == ('inspect', '-o', 'json'):
                n = next(n for n, i in container_ids.items() if op[3] == i)
                state = 'CONTAINER_EXITED' if ' '.join(cri + ('stop', '-t', '10', op[3])) in removed else 'CONTAINER_RUNNING'
                data = {'status': {'id': op[3], 'metadata': {'name': n}, 'annotations': {},
                                   'state': state, 'exitCode': 137 if case == 'uncertain-etcd-stop' and n == 'etcd' else
                                   {'kube-controller-manager': 2, 'kube-apiserver': 137}.get(n, 0),
                                   'labels': {'io.kubernetes.pod.uid': pod_uids[n]}, 'mounts': [
                                       {'containerPath': '/dev/termination-log',
                                        'hostPath': f'/var/lib/kubelet/pods/{pod_uids[n]}/containers/{n}/{logs[n]}'}]},
                        'info': {'pid': 412 if n == 'etcd' else 425}}
            elif op[:2] == ('exec', container_ids['etcd']):
                assert op[2:-2] == ns['ETCDCTL'], op
                header = {'cluster_id': 123, 'member_id': 678}
                member = {'ID': 678, 'name': plan['nodes'][node]['kubelet_name'],
                          'clientURLs': [f'https://{ip}:2379'], 'peerURLs': [f'https://{ip}:2380']}
                if op[-2:] == ('member', 'list'):
                    data = {'header': header, 'members': [member] * (2 if case == 'multi-member' else 1)}
                else:
                    assert op[-2:] == ('endpoint', 'status'), op
                    etcd = '3.5.15' if version == 'v1.30.14' or case == 'wrong-etcd' else '3.7.0'
                    data = [{'Endpoint': 'https://127.0.0.1:2379',
                             'Status': {'header': header, 'leader': 678, 'version': etcd}}]
            else:
                assert (root / 'fixture-stopped').exists() and phase.is_symlink() and (root / 'var/lib/etcd/member/snap/db').is_file(), op
                actions = [('stop', '-t', '10', container_ids[n]) for n in names]
                actions = [step for a, n in zip(actions, names)
                           for step in (a, ('rm', a[-1]), ('stopp', pod_ids[n]), ('rmp', pod_ids[n]))]
                assert op == actions[sum(line.startswith(' '.join(cri)) for line in removed)], op
                self.alter(args)
                if op[0] == 'stop' and op[-1] in (container_ids['kube-apiserver'], container_ids['etcd']):
                    shutil.rmtree(root / 'proc' / ('425' if op[-1] == container_ids['kube-apiserver'] else '412'))
                    if op[-1] == container_ids['etcd']:
                        (root / 'proc/net/tcp').write_text('head\n')
                return ''
            return json.dumps(data)

    if case == 'interrupt-after-cut':
        remove = ns['member_entries']

        def partial(host, cp, expected=None, check_mounts=None):
            if expected is not None:
                def stop_after_first_unlink():
                    check_mounts()
                    if not (root / 'var/lib/etcd/member/snap/db').exists():
                        os.kill(os.getpid(), signal.SIGTERM)
                return remove(host, cp, expected, stop_after_first_unlink)
            return remove(host, cp)

        ns['member_entries'] = partial

    try:
        print(ns['execute'](Double(root, os.getuid()), tag, node, plan, json.loads(proofs), ip, worker, cp))
    except (ValueError, KeyError, TypeError, OSError, sp.SubprocessError) as error:
        message = str(error) if type(error) is ValueError and not hasattr(error, 'doc') else type(error).__name__
        sys.exit('SEC65 REFUS : ' + message.replace('\r', ' ').replace('\n', ' '))


def exercise():
    assert os.geteuid() != 0, 'test only as non-root'
    current_net = os.readlink('/proc/self/ns/net')
    if 'SEC65_TEST_PARENT_NET' not in os.environ:
        os.execvpe('unshare', ['unshare', '--user', '--map-current-user', '--net', sys.executable, __file__],
                   dict(os.environ, SEC65_TEST_PARENT_NET=current_net))
    assert current_net != os.environ['SEC65_TEST_PARENT_NET'], 'test requires a private network namespace'
    with tempfile.TemporaryDirectory(prefix='rebuild.') as temp:
        temp = Path(temp).resolve()
        safe = temp / 'ansible'
        shutil.copytree(ANSIBLE, safe)
        plan = make_plan(temp)
        fake = temp / 'bin'
        fake.mkdir()
        for binary in ('sudo', 'kubeadm', 'kubectl', 'crictl', 'etcdctl', 'mount', 'umount', 'systemctl', 'sysctl'):
            p = fake / binary
            p.write_text('#!/bin/sh\nexit 93\n')
            p.chmod(0o700)
        env = dict(os.environ, ANSIBLE_CONFIG=str(safe / 'ansible.cfg'), ANSIBLE_NOCOLOR='1', KUBECONFIG='/dev/null',
                   ANSIBLE_DISPLAY_SKIPPED_HOSTS='false', PATH=f'{fake}:{os.environ["PATH"]}')
        variables = temp / 'vars.json'

        def run(root, case, tag, node, inputs, rc, msg, plan=plan):
            old = (ANSIBLE / TASK).read_text()
            assert old.count(PREFIX) == 1
            new = PREFIX.replace('  become: true\n', '').replace('      - /usr/bin/python3\n', f'      - {sys.executable}\n')
            new = new.replace('      - -c\n', f'      - {__file__}\n      - --double\n      - {case}\n      - {root}\n')
            (safe / TASK).write_text(old.replace(PREFIX, new))
            if tag == 'prepare':
                # Fenced target probes; retain imports, guards, exact argv and their real order.
                site = (ANSIBLE / 'playbooks/site.yml').read_text()
                site = site.replace('      become: true\n      ansible.builtin.stat:', '      become: false\n      ansible.builtin.stat:')
                site = site.replace('      become: true\n      tags: prepare', '      become: false\n      tags: prepare')
                site = site.replace('        - /', f'        - {root}/')
                site = site.replace('path: /var/lib/kube-sec65', f'path: {root}/var/lib/kube-sec65')
                (safe / 'playbooks/site.yml').write_text(site)
                for role in ('prerequisites', 'containerd', 'kubernetes'):
                    (safe / f'roles/{role}/tasks/main.yml').write_text('---\n- ansible.builtin.debug: {msg: FIXTURE-PREPARE}\n')
                (fake / 'sysctl').write_text('#!/bin/sh\n[ "$1" = -n ] || exit 93\nprintf "1\\n"\n')
            values = {'sec65_old_lab': plan, 'sec65_worker_receipts': inputs,
                      'ansible_facts': {'distribution': 'Amazon', 'distribution_major_version': '2023',
                                        'architecture': 'aarch64', 'user_id': 'ec2-user', 'swaptotal_mb': 0,
                                        'all_ipv4_addresses': [IP, '10.0.0.212', '10.0.0.213']}}
            variables.write_text(json.dumps(values))
            cmd = ['ansible-playbook', str(safe / 'playbooks/site.yml'), '--limit', node, '--tags', tag, '-e', f'@{variables}']
            got = sp.run(cmd, env=env, text=True, capture_output=True, timeout=40)
            assert got.returncode == rc and msg in got.stdout, case + '\n' + got.stdout + got.stderr
            print(f'{case}: ansible_rc={got.returncode}, expected={msg}', flush=True)
            removed = ('etc/cni/net.d/keep', 'var/lib/containerd/keep') if (root / 'fixture-wiped').exists() else ()
            for path in {'mnt/efs/owned', 'etc/cni/net.d/keep', 'var/lib/containerd/keep', 'etc/amazon/ssm/keep'} - set(removed):
                assert (root / path).read_text() == 'sentinel', (case, path)
            return got.stdout

        recorded(temp, run)
        roots = {}
        for node in ('kube-2', 'kube-3'):
            root = temp / node
            root.mkdir()
            f = WORKER['Fixture'](root, node, (ANSIBLE / WORKER['SCRIPT']).read_text())
            f.close()
            roots[node] = root
            place_key(root, temp, plan, node)
        first = roots['kube-2']
        second = roots['kube-3']
        incomplete = run(first, 'incomplete', 'verify-teardown-worker', 'kube-2', {}, 2, 'worker non prêt')
        assert 'SEC65_RECEIPT:' not in incomplete
        run(first, 'worker-still-busy', 'teardown-worker', 'kube-2', {}, 2, 'libération kubelet/CRI/CNI non prouvée')
        assert not (first / JOURNAL).exists() and not (first / 'fixture-actions').exists()
        run(second, 'out-of-order', 'teardown-worker', 'kube-3', {}, 2, 'preuve manquante : kube-2')
        run(first, 'worker-cleanup', 'teardown-worker', 'kube-2', {}, 0, 'SEC65_TEARDOWN_COMPLETE')
        one = proof(run(first, 'worker-verify', 'verify-teardown-worker', 'kube-2', {}, 0, 'SEC65_RECEIPT:'))
        run(second, 'worker-cleanup', 'teardown-worker', 'kube-3', {'kube-2': one}, 0, 'SEC65_TEARDOWN_COMPLETE')
        two = proof(run(second, 'worker-verify', 'verify-teardown-worker', 'kube-3', {'kube-2': one}, 0, 'SEC65_RECEIPT:'))
        valid = {'kube-2': one, 'kube-3': two}
        for case, inputs, message in (
                ('worker-incomplete', {'kube-2': one}, 'preuve manquante : kube-3'),
                ('forged-worker', {'kube-2': one, 'kube-3': one}, 'signature invalide'),
                ('wrong-vm', valid, 'VM, boot ou support différent'),
                ('external-etcd', valid, 'etcd externe ou API hors lab'),
                ('multi-member', valid, 'membre etcd unique non attesté'),
                ('mount', valid, 'montage dans le périmètre'),
                ('cni-lease', valid, 'résidu non attribué'),
                ('unknown-pod-file', valid, 'journal de terminaison non qualifié'),
                ('termlog-mode', valid, 'type / propriétaire / lien refusé'),
                ('uncertain-etcd-stop', valid, 'résultat inconnu'),
                ('interrupt', valid, 'résultat inconnu'),
                ('interrupt-after-cut', valid, 'résultat inconnu'),
                ('success', valid, 'SEC65_TEARDOWN_COMPLETE')):
            root = temp / case
            make_cp(root, case, temp, plan)
            if case != 'success':
                run(root, case, 'teardown-control-plane', 'kube-1', inputs, 2, message)
                assert (root / 'var/lib/etcd/member/snap/db').is_file() == (case != 'interrupt-after-cut'), case
                if not (case.startswith('interrupt') or case == 'uncertain-etcd-stop'):
                    assert not (root / JOURNAL).exists(), case
                    continue
                journal = (root / JOURNAL).read_bytes()
                assert b'BEGIN' in journal and b'COMPLETE' not in journal
                assert (b'IRREVERSIBLE_ETCD_DELETE' in journal) == (case == 'interrupt-after-cut')
                run(root, 'resume-refused', 'teardown-control-plane', 'kube-1', valid, 2, 'réconcilier sans relance')
                assert (root / JOURNAL).read_bytes() == journal
            else:
                run(root, case, 'teardown-control-plane', 'kube-1', valid, 0, message)
                assert not (root / 'var/lib/etcd/member').exists()
                assert not (root / 'var/lib/cni/networks').exists()
                cp_proof = proof(run(root, 'control-plane-verify', 'verify-teardown-control-plane', 'kube-1', valid, 0, 'SEC65_RECEIPT:'))
                run(root, 'no-destructive-replay', 'teardown-control-plane', 'kube-1', valid, 2, 'utiliser la vérification')
                wiping(run, second, root, temp / 'worker-incomplete', valid, cp_proof)
                out = run(first, 'prepare-blocked', 'prepare', 'kube-2', valid, 2, 'preuve manquante : kube-1')
                assert 'FIXTURE-PREPARE' not in out
                run(first, 'prepare-gate', 'prepare', 'kube-2', valid | {'kube-1': cp_proof}, 0, 'SEC65_PREPARE_UNMASKED')
                run(first, 'prepare-replay', 'prepare', 'kube-2', valid | {'kube-1': cp_proof}, 0, 'SEC65_PREPARE_ALLOWED')

        # 1.30.14 also refuses unapproved data before the etcd boundary, with the same tags and receipts.
        root = temp / 'data-pv'
        make_cp(root, 'data-pv', temp, plan)
        run(root, 'data-pv', 'teardown-control-plane', 'kube-1', valid, 2, 'sans accord dans le plan : pv/pv-efs')
        assert not (root / JOURNAL).exists() and (root / 'var/lib/etcd/member/snap/db').is_file()

        replay(temp, run, plan, first)
        renewal(temp, run)


def wiping(run, host, stopped_cp, live, valid, cp_proof):
    """wipe-node: closed perimeter, only after the proven teardown of the three nodes."""
    proofs = valid | {'kube-1': cp_proof}
    ours = ('etc/yum.repos.d/kubernetes.repo', 'etc/pki/rpm-gpg/RPM-GPG-KEY-kubernetes', 'etc/modules-load.d/k8s.conf',
            'etc/sysctl.d/k8s.conf', 'etc/containerd/config.toml', 'opt/cni/bin/calico', 'var/log/pods/a/0.log')
    others = ('etc/yum.repos.d/amazonlinux.repo', 'etc/sysctl.d/99-hote.conf', 'usr/bin/kernel', 'opt/aws/keep')
    for root in (host, stopped_cp, live):
        for path in ours + others:
            WORKER['write'](root / path, 'sentinel')
        (root / 'fixture-packages').write_text('\n'.join(PACKAGES))
    (host / 'var/lib/containerd/lien').symlink_to(host / 'mnt/efs')  # Jamais suivi.
    log = host / 'var/lib/kube-sec65/wipe.log'
    before = (host / 'fixture-actions').read_text()

    run(live, 'wipe-live', 'wipe-node', 'kube-1', proofs, 2, 'remise à nu interdite sans démontage terminé')
    run(host, 'wipe-without-proof', 'wipe-node', 'kube-3', valid, 2, 'preuve manquante : kube-1')
    run(host, 'worker-still-busy', 'wipe-node', 'kube-3', proofs, 2, 'CRI non libéré')
    run(host, 'wipe-dependent', 'wipe-node', 'kube-3', proofs, 2, 'paquet hors liste à retirer aussi : docker-25.0.8-1.aarch64')
    mounts = host / 'proc/self/mountinfo'
    text = mounts.read_text()
    for target in ('/var/lib/containerd/reste', '/opt/cni'):
        mounts.write_text(text + f'99 1 0:77 / {target} rw - tmpfs tmpfs rw\n')
        run(host, 'wipe-mount', 'wipe-node', 'kube-3', proofs, 2, 'montage dans le périmètre : ' + target)
    mounts.write_text(text)
    assert not log.exists() and (host / 'fixture-actions').read_text() == before
    assert all((host / path).is_file() for path in ours + others)

    (host / 'fixture-wiped').touch()
    run(host, 'wipe', 'wipe-node', 'kube-3', proofs, 0, 'SEC65_NODE_WIPED')
    assert log.read_text().splitlines()[1:] == ['STOP_CONTAINERD', 'REMOVE_PACKAGES', 'REMOVE_FILES', 'COMPLETE']
    assert not any(os.path.lexists(host / path) for path in ours)
    assert not any((host / path).exists() for path in ('etc/kubernetes', 'var/lib/kubelet', 'var/lib/containerd', 'etc/cni'))
    assert all((host / path).read_text() == 'sentinel' for path in others)
    assert (host / JOURNAL).is_file() and (host / 'var/lib/kube-sec65/attest.key').is_file()
    run(host, 'wipe-replay', 'wipe-node', 'kube-3', proofs, 2, 'remise à nu déjà terminée')
    out = run(host, 'prepare-after-wipe', 'prepare', 'kube-3', proofs, 0, 'SEC65_PREPARE_ALLOWED')
    assert 'FIXTURE-PREPARE' in out

    # Interrupted three times, at each step: never prepared over, always continued on the same closed lists.
    log = stopped_cp / 'var/lib/kube-sec65/wipe.log'
    (stopped_cp / 'fixture-wiped').touch()
    for case in ('wipe-interrupt-early', 'wipe-interrupt', 'wipe-interrupt-late'):
        run(stopped_cp, case, 'wipe-node', 'kube-1', proofs, 2, 'résultat inconnu')
        run(stopped_cp, 'wipe-unfinished', 'prepare', 'kube-1', proofs, 2, 'remise à nu inachevée')
        assert (stopped_cp / 'opt/cni/bin/calico').is_file()
        run(stopped_cp, 'wipe-unfinished-verify', 'verify-teardown-control-plane', 'kube-1', valid, 0, 'SEC65_RECEIPT:')
    text = log.read_text()
    shim = stopped_cp / 'proc/777'
    WORKER['write'](shim / 'comm', 'containerd-shim\n')
    run(stopped_cp, 'wipe-resume-container', 'wipe-node', 'kube-1', proofs, 2, 'conteneur encore présent sans runtime')
    shutil.rmtree(shim)
    marker = stopped_cp / 'etc/kubernetes/admin.conf'
    WORKER['write'](marker, 'x')
    run(stopped_cp, 'wipe-resume-marker', 'wipe-node', 'kube-1', proofs, 2, 'marqueur hors périmètre')
    marker.unlink()
    mounts = stopped_cp / 'proc/self/mountinfo'
    before = mounts.read_text()
    mounts.write_text(before + '99 1 0:77 / /opt/cni rw - tmpfs tmpfs rw\n')
    run(stopped_cp, 'wipe-resume-mount', 'wipe-node', 'kube-1', proofs, 2, 'montage dans le périmètre : /opt/cni')
    mounts.write_text(before)
    log.write_text('BEGIN ' + '0' * 64 + ' kube-1\nSTOP_CONTAINERD\n')
    run(stopped_cp, 'wipe-resume-other-plan', 'wipe-node', 'kube-1', proofs, 2, 'journal de remise à nu d’une autre campagne')
    log.write_text(text)
    with log.open() as held:  # The first run is still alive somewhere.
        fcntl.flock(held, fcntl.LOCK_EX)
        run(stopped_cp, 'wipe-resume-alive', 'wipe-node', 'kube-1', proofs, 2, 'exécution précédente encore en cours')
    assert log.read_text() == text and (stopped_cp / 'opt/cni/bin/calico').is_file()
    run(stopped_cp, 'wipe-resume', 'wipe-node', 'kube-1', proofs, 0, 'SEC65_NODE_WIPED')
    assert log.read_text().startswith(text) and log.read_text().splitlines()[-4:] == [
        'STOP_CONTAINERD', 'REMOVE_PACKAGES', 'REMOVE_FILES', 'COMPLETE']
    assert not any(os.path.lexists(stopped_cp / path) for path in ours)
    assert all((stopped_cp / path).read_text() == 'sentinel' for path in others)
    run(stopped_cp, 'prepare-after-resumed-wipe', 'prepare', 'kube-1', proofs, 0, 'SEC65_PREPARE_ALLOWED')


def renewal(temp, run):
    """Window over or VM rebooted after the teardown began: same campaign, renewed window, state observed again."""
    control = temp / 'renewal'
    control.mkdir()
    old = make_plan(control, '1.37.4', 4)
    now = int(time.time())
    old |= {'not_before': now - 7200, 'not_after': now - 3600}
    boots = {n: v['boot'] for n, v in old['nodes'].items()}
    old['nodes']['kube-2']['boot'] = 'd9999999-0000-0000-0000-000000000000'  # Rebooted since.
    plan = old | {'renews': old, 'not_before': now - 60, 'not_after': now + 3500,
                  'nodes': {n: v | {'boot': boots[n]} for n, v in old['nodes'].items()}}
    old_digest, new_digest = (sha256(json.dumps(p, sort_keys=True, separators=(',', ':')).encode()).hexdigest() for p in (old, plan))

    def done(node, name=None, header=old_digest, closing='COMPLETE'):
        """Host left by a finished teardown under the first window."""
        root = control / (name or node)
        root.mkdir()
        WORKER['Fixture'](root, node, (ANSIBLE / WORKER['SCRIPT']).read_text()).close()
        for path in ('etc/kubernetes', 'var/lib/kubelet', 'var/lib/etcd', 'var/lib/cni/networks'):
            shutil.rmtree(root / path, ignore_errors=True)
        (root / 'etc/systemd/system').mkdir(parents=True, exist_ok=True)
        (root / 'etc/systemd/system/kubelet.service').symlink_to('/dev/null')
        place_key(root, control, plan, node)
        (root / JOURNAL).write_text(f'BEGIN {header} {node}\nSTOP_KUBELET\n{closing}\n')
        (root / JOURNAL).chmod(0o600)
        (root / 'fixture-stopped').touch()
        return root

    tag = 'verify-teardown-worker'
    host = done('kube-2')
    kept = {path: (host / 'var/lib/kube-sec65' / path).read_bytes() for path in ('teardown.log', 'attest.key')}
    stale = {n: signed(control, old, n) for n in plan['nodes']}
    run(host, 'expired', tag, 'kube-2', {}, 2, 'hors fenêtre SEC-65', old)
    run(host, 'expired-prepare', 'prepare', 'kube-2', stale, 2, 'hors fenêtre SEC-65', old)
    reopened = old | {'not_before': now - 60, 'not_after': now + 3500, 'nodes': plan['nodes']}
    run(host, 'reopened-without-lineage', tag, 'kube-2', {}, 2, 'journal existant', reopened)
    # Only the window and the boots may differ, and the journal must belong to the renewed plan.
    for case, forged in (('ca', plan | {'ca_file_sha256': '0' * 64}), ('run', plan | {'run_id': plan['run_id'][:-1] + '9'}),
                         ('loss', plan | {'accepted_data_loss': ['pv/pv-efs']}),
                         ('node', plan | {'nodes': plan['nodes'] | {'kube-3': plan['nodes']['kube-3'] | {'uuid': 'e' * 8 + plan['nodes']['kube-3']['uuid'][8:]}}}),
                         ('same-window', plan | {'not_before': old['not_before'], 'not_after': old['not_after']})):
        run(host, 'renewed-' + case, tag, 'kube-2', {}, 2, 'plan renouvelé différent de la campagne', forged)
    run(host, 'renewed-wrong-boot', tag, 'kube-2', {}, 2, 'VM, boot ou support différent',
        plan | {'nodes': plan['nodes'] | {'kube-2': old['nodes']['kube-2']}})
    run(done('kube-2', 'other-plan', '0' * 64), 'renewed-other-plan', tag, 'kube-2', {}, 2, 'journal existant', plan)
    # Observed state, not the journal.
    marker = host / 'etc/kubernetes/kubelet.conf'
    WORKER['write'](marker, 'x')
    run(host, 'renewed-marker', tag, 'kube-2', {}, 2, 'marqueur hors périmètre', plan)
    marker.unlink()
    run(host, 'worker-still-busy', tag, 'kube-2', {}, 2, 'CRI non libéré', plan)
    run(host, 'renewed-old-receipts', 'prepare', 'kube-2', stale, 2, 'signature invalide', plan)

    # Partial teardown: kube-2 proven again, kube-3 still in service, data refused as ever.
    one = proof(run(host, 'renewed-worker', tag, 'kube-2', {}, 0, 'SEC65_RECEIPT:', plan))
    live = control / 'live'
    live.mkdir()
    WORKER['Fixture'](live, 'kube-3', (ANSIBLE / WORKER['SCRIPT']).read_text()).close()
    WORKER['modern_kubelet'](live)
    place_key(live, control, plan, 'kube-3')
    data = {'kube-1-donnees': signed(control, plan, 'kube-1', 'DATA')}
    run(live, 'renewed-without-proof', 'teardown-worker', 'kube-3', data, 2, 'preuve manquante : kube-2', plan)
    run(live, 'renewed-without-data-proof', 'teardown-worker', 'kube-3', {'kube-2': one}, 2, 'preuve manquante : kube-1-donnees', plan)
    run(live, 'renewed-stale-proof', 'teardown-worker', 'kube-3', data | {'kube-2': stale['kube-2']}, 2, 'signature invalide', plan)
    cp = control / 'data-pv'
    make_cp(cp, 'data-pv', control, plan)
    run(cp, 'data-pv', 'verify-data-control-plane', 'kube-1', {}, 2, 'pv/pv-efs', plan)
    assert not (live / JOURNAL).exists() and not (live / 'fixture-actions').exists()
    run(live, 'renewed-teardown', 'teardown-worker', 'kube-3', data | {'kube-2': one}, 0, 'SEC65_TEARDOWN_COMPLETE', plan)
    assert (live / JOURNAL).read_text().startswith(f'BEGIN {new_digest} kube-3\n')
    fresh = control / 'fresh'
    fresh.mkdir()
    WORKER['Fixture'](fresh, 'kube-2', (ANSIBLE / WORKER['SCRIPT']).read_text()).close()
    WORKER['modern_kubelet'](fresh)
    place_key(fresh, control, plan, 'kube-2')
    run(fresh, 'renewed-nothing-done', 'teardown-worker', 'kube-2', data, 2, 'sans aucun nœud démonté', plan)
    assert not (fresh / JOURNAL).exists()

    # Three nodes down: prepare, then again after a reboot that leaves the enabled kubelet restarting in a loop.
    proofs = {'kube-2': one, 'kube-3': signed(control, plan, 'kube-3'), 'kube-1': signed(control, plan, 'kube-1')}
    run(host, 'renewed-prepare', 'prepare', 'kube-2', proofs, 0, 'SEC65_PREPARE_UNMASKED', plan)
    (host / 'fixture-stopped').touch()
    (host / 'fixture-looping').touch()
    run(host, 'looping-verify', tag, 'kube-2', {}, 0, 'SEC65_RECEIPT:', plan)
    run(host, 'looping-prepare', 'prepare', 'kube-2', proofs, 0, 'SEC65_PREPARE_KUBELET_STOPPED', plan)
    run(host, 'looping-prepare-replay', 'prepare', 'kube-2', proofs, 0, 'SEC65_PREPARE_ALLOWED', plan)
    assert kept == {path: (host / 'var/lib/kube-sec65' / path).read_bytes() for path in kept}

    # Open journal: a renewed window never helps. The documented closing by hand is still checked against the host.
    for closing in ('CLEANUP_WORKER', 'UNKNOWN_OR_PARTIAL'):
        root = done('kube-2', closing.lower(), closing=closing)
        for phase, inputs in ((tag, {}), ('prepare', proofs), ('teardown-worker', data)):
            run(root, 'open-journal', phase, 'kube-2', inputs, 2, 'réconcilier sans relance', plan)
    with (root / JOURNAL).open('a') as log:
        log.write('RECONCILED responsable 2026-12-28T20:00:00Z\nCOMPLETE\n')
    WORKER['write'](root / 'etc/kubernetes/kubelet.conf', 'x')
    run(root, 'reconciled-too-early', tag, 'kube-2', {}, 2, 'marqueur hors périmètre', plan)
    (root / 'etc/kubernetes/kubelet.conf').unlink()
    run(root, 'reconciled', tag, 'kube-2', {}, 0, 'SEC65_RECEIPT:', plan)


def recorded(temp, run):
    """Trees recorded on kube-1 and kube-2 once rebuilt in 1.37.4, through the real tags."""
    control = temp / 'recorded'
    control.mkdir()
    plan = make_plan(control, '1.37.4', 3)
    worker = control / 'kube-2'
    worker.mkdir()
    WORKER['Fixture'](worker, 'kube-2', (ANSIBLE / WORKER['SCRIPT']).read_text()).close()
    trees = {worker: WORKER['lay_records'](worker, 'kube-2', True)}
    place_key(worker, control, plan, 'kube-2')
    data = {'kube-1-donnees': signed(control, plan, 'kube-1', 'DATA')}
    run(worker, 'records-worker', 'teardown-worker', 'kube-2', data, 0, 'SEC65_TEARDOWN_COMPLETE', plan)
    gone = {n: signed(control, plan, n) for n in ('kube-2', 'kube-3')}
    busy, cp = control / 'busy', control / 'released'
    make_cp(busy, 'records-busy', control, plan)
    run(busy, 'records-busy', 'teardown-control-plane', 'kube-1', gone, 2,
        'résidu non attribué : /var/lib/kubelet/pods/2eddebb2-', plan)
    assert not (busy / JOURNAL).exists() and not (busy / 'fixture-actions').exists()
    assert all(os.path.lexists(busy / path) for path in WORKER['records']('kube-1'))
    make_cp(cp, 'records', control, plan)
    trees[cp] = WORKER['records']('kube-1')
    run(cp, 'records', 'teardown-control-plane', 'kube-1', gone, 0, 'SEC65_TEARDOWN_COMPLETE', plan)
    run(cp, 'records', 'verify-teardown-control-plane', 'kube-1', gone, 0, 'SEC65_RECEIPT:', plan)
    for root, tree in trees.items():
        assert not (root / 'var/lib/cni/networks').exists()
        for base in ('var/lib/kubelet', 'var/lib/etcd', 'etc/kubernetes'):
            assert not [p for p in (root / base).rglob('*') if not p.is_dir()], base
        # CNI results and configuration stay as recorded.
        assert all((root / path).read_text() == 'sentinel' for path, (kind, _) in tree.items()
                   if kind == 'f' and '/cni/' in path)


def replay(temp, run, old, host):
    """Second campaign: dismantle the 1.37.4 cluster, starting with a host that went through the first one."""
    control = temp / 'second'
    control.mkdir()
    plan = make_plan(control, '1.37.4', 2)
    state = host / 'var/lib/kube-sec65'
    kept = state / 'archive' / old['run_id']
    before = {name: (state / name).read_bytes() for name in ('teardown.log', 'attest.key')}

    def second(root, case, tag, node, inputs, rc, msg, approved=plan):
        return run(root, case, tag, node, inputs, rc, msg, approved)

    def untouched(root):
        assert not (root / JOURNAL).exists() and not (root / 'fixture-actions').exists()

    # Campaign change: only a finished campaign, on a rebuilt node, identified by its own plan.
    second(host, 'archive-before-rebuild', 'archive-campaign', 'kube-2', {}, 2, 'nœud non reconstruit', old)
    rejoin(host)
    data = {'kube-1-donnees': signed(control, plan, 'kube-1', 'DATA')}
    second(host, 'new-plan-over-old-journal', 'teardown-worker', 'kube-2', data, 2, 'journal existant')
    second(host, 'archive-wrong-plan', 'archive-campaign', 'kube-2', {}, 2, 'différente ou non terminée')
    assert not (state / 'archive').exists()
    WORKER['write'](state / 'wipe.log', 'trace de remise à nu')
    second(host, 'archive', 'archive-campaign', 'kube-2', {}, 0, 'SEC65_CAMPAIGN_ARCHIVED', old)
    assert before == {name: (kept / name).read_bytes() for name in before}
    assert (kept / 'attest.key').stat().st_mode & 0o777 == 0o600 and not (state / 'attest.key').exists()
    assert (kept / 'wipe.log').read_text() == 'trace de remise à nu' and not (state / 'wipe.log').exists()
    second(host, 'archive-replay', 'archive-campaign', 'kube-2', {}, 2, 'différente ou non terminée', old)
    # Interrupted between key and journal: the same command finishes the job.
    (kept / 'teardown.log').rename(state / 'teardown.log')
    second(host, 'archive-resume', 'archive-campaign', 'kube-2', {}, 0, 'SEC65_CAMPAIGN_ARCHIVED', old)
    assert before == {name: (kept / name).read_bytes() for name in before}
    place_key(host, temp, old, 'kube-2')
    second(host, 'archived-campaign-replay', 'teardown-worker', 'kube-2', {}, 2, 'campagne déjà archivée', old)
    second(host, 'reused-run-id', 'teardown-worker', 'kube-2', data, 2, 'campagne déjà archivée', plan | {'run_id': old['run_id']})
    place_key(host, control, plan, 'kube-2')

    # kube-1 inventories the data before the first worker goes.
    tag = 'verify-data-control-plane'
    for case, message in (('data-pv', 'pv/pv-efs'), ('data-pvc', 'pvc/app/mysql'),
                          ('data-key', 'sealed-secrets-key/kube-system/sealed-secrets-keyx7k2p'),
                          ('data-labelled-key', 'sealed-secrets-key/ops/restored'),
                          ('wrong-binary', 'kubeadm attendu : v1.37.4'),
                          ('wrong-observed', 'version observée du nœud différente du plan'),
                          ('wrong-server', 'version observée de l’API différente du plan')):
        root = control / case
        make_cp(root, case, control, plan)
        out = second(root, case, tag, 'kube-1', {}, 2, message)
        assert 'SEC65_RECEIPT' not in out
        # Same refusal at the last moment, with both workers already gone.
        gone = {n: signed(control, plan, n) for n in ('kube-2', 'kube-3')}
        second(root, case, 'teardown-control-plane', 'kube-1', gone, 2, message)
        untouched(root)
        assert (root / 'var/lib/etcd/member/snap/db').is_file()
    for version in ('1.36.0', None):
        second(root, f'version-{version}', tag, 'kube-1', {}, 2, 'hors liste fermée', plan | {'cluster_version': version})

    cp = control / 'success'
    make_cp(cp, 'success', control, plan)
    data = {'kube-1-donnees': proof(second(cp, 'no-data', tag, 'kube-1', {}, 0, 'SEC65_RECEIPT:'))}
    second(host, 'data-proof-missing', 'teardown-worker', 'kube-2', {}, 2, 'preuve manquante : kube-1-donnees')
    second(host, 'data-proof-forged', 'teardown-worker', 'kube-2',
           {'kube-1-donnees': signed(control, plan, 'kube-1')}, 2, 'signature invalide')
    for case, message in (('wrong-binary', 'kubeadm attendu : v1.37.4'), ('wrong-observed', 'version observée du nœud')):
        second(host, case, 'teardown-worker', 'kube-2', data, 2, message)
    untouched(host)
    second(host, 'worker-1.37.4', 'teardown-worker', 'kube-2', data, 0, 'SEC65_TEARDOWN_COMPLETE')
    second(host, 'same-campaign-replay', 'teardown-worker', 'kube-2', data, 2, 'utiliser la vérification')
    gone = {'kube-2': proof(second(host, 'worker-verify', 'verify-teardown-worker', 'kube-2', data, 0, 'SEC65_RECEIPT:'))}
    gone['kube-3'] = signed(control, plan, 'kube-3')
    root = control / 'wrong-etcd'
    make_cp(root, 'wrong-etcd', control, plan)
    second(root, 'wrong-etcd', 'teardown-control-plane', 'kube-1', gone, 2, 'version etcd observée hors profil')
    untouched(root)
    second(cp, 'control-plane-1.37.4', 'teardown-control-plane', 'kube-1', gone, 0, 'SEC65_TEARDOWN_COMPLETE')
    assert not (cp / 'var/lib/etcd/member').exists() and not list((cp / 'var/lib/kubelet').iterdir())
    gone['kube-1'] = proof(second(cp, 'control-plane-verify', 'verify-teardown-control-plane', 'kube-1', gone, 0, 'SEC65_RECEIPT:'))
    second(host, 'prepare-second-campaign', 'prepare', 'kube-2', gone, 0, 'SEC65_PREPARE_UNMASKED')

    # The accord names each object; a partial one is still a refusal.
    names = ['pv/pv-efs', 'pvc/app/mysql', 'sealed-secrets-key/kube-system/sealed-secrets-keyx7k2p']
    root = control / 'data-all'
    make_cp(root, 'data-all', control, plan)
    second(root, 'data-all-partial-accord', tag, 'kube-1', {}, 2, 'plan : ' + ', '.join(names[1:]),
           plan | {'accepted_data_loss': names[:1]})
    agreed = plan | {'accepted_data_loss': names}
    second(root, 'data-all-accord', tag, 'kube-1', {}, 0, 'SEC65_RECEIPT:', agreed)
    gone = {n: signed(control, agreed, n) for n in ('kube-2', 'kube-3')}
    second(root, 'data-all-accord', 'teardown-control-plane', 'kube-1', gone, 0, 'SEC65_TEARDOWN_COMPLETE', agreed)


if __name__ == '__main__':
    os.umask(0o022)
    if len(sys.argv) > 1:
        _, _, case, root, *rest = sys.argv
        transport(case, Path(root), *rest)
    else:
        exercise()
