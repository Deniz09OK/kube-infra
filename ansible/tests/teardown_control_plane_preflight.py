#!/usr/bin/env python3
"""Run the actual site tags and embedded Python with strict, local transports."""

import json
import os
from pathlib import Path
import runpy
import shutil
import signal
import stat
import subprocess as sp
import sys
import tempfile
from unittest.mock import patch

ANSIBLE = Path(__file__).resolve().parents[1]
CP = Path('roles/control_plane/files/teardown-preflight.py')
TAG = 'preflight-teardown-control-plane'
SUCCESS = 'SEC65_KUBE1_LOCAL_LAYOUT_ONLY — teardown NO-GO'
IP = '10.0.0.98'
PENDING = 'run/kube-sec65-control-plane-teardown.pending'


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def worker_doubles():
    return runpy.run_path(str(ANSIBLE / 'tests/teardown_worker.py'))


def argv_file(root, pid, name, args):
    write(root / f'proc/{pid}/cmdline', '\0'.join([name, *args, '']))


def make(root, case):
    root.mkdir()
    plan = worker_doubles()['plan'](root)
    node = plan['nodes']['kube-1']
    for path in ('var/lib/etcd/member/wal', 'proc/1/ns', 'proc/self/ns', 'run'):
        (root / path).mkdir(parents=True)
    write(root / 'proc/1/ns/mnt', '')
    write(root / 'proc/1/ns/net', '')
    os.link(root / 'proc/1/ns/mnt', root / 'proc/self/ns/mnt')
    write(root / 'proc/sys/kernel/random/boot_id', node['boot'])
    write(root / 'sys/class/dmi/id/product_uuid', node['uuid'] if case != 'wrong-vm' else plan['nodes']['kube-2']['uuid'])
    dev = node['root_dev']
    mounts = f'29 1 {dev} / / rw - xfs /dev/fixture rw\n35 29 0:27 / /run rw - tmpfs tmpfs rw\n'
    mounts += '77 29 0:88 / /mnt/efs rw - nfs4 127.0.0.1:/ rw\n'
    if case == 'mount':
        mounts += '81 29 0:90 / /var/lib/etcd/member/snap rw - nfs4 example.test:/ rw\n'
    if case == 'escaped-alias':
        mounts += f'81 29 {dev} /var/lib/etcd/member /mnt/alias\\040etcd rw - xfs /dev/fixture rw\n'
    if case == 'root-bind':
        mounts += f'81 29 {dev} / /mnt/root-bind rw - xfs /dev/fixture rw\n'
    write(root / 'proc/self/mountinfo', mounts)
    for path in ('mnt/efs/owned', 'etc/cni/net.d/keep', 'var/lib/containerd/keep', 'etc/amazon/ssm/keep',
                 'var/lib/etcd/member/snap/db', 'etc/kubernetes/pki/ca.crt', 'etc/kubernetes/manifests/etcd.yaml',
                 'etc/kubernetes/manifests/kube-apiserver.yaml'):
        write(root / path, 'sentinel')
    for pid, name in ((412, 'etcd'), (425, 'kube-apiserver')):
        p = root / f'proc/{pid}'
        write(p / 'comm', name + '\n')
        write(p / 'stat', f'{pid} ({name}) S ' + ' '.join(['0'] * 18 + ['686500', '0']) + '\n')
        (p / 'ns').mkdir()
        os.link(root / 'proc/1/ns/net', p / 'ns/net')
        (p / 'exe').symlink_to('/usr/local/bin/' + name)
        (p / 'root').symlink_to(root)
    argv_file(root, 412, 'etcd', [f'--name={node["kubelet_name"]}', '--data-dir=/var/lib/etcd',
                                 f'--advertise-client-urls=https://{IP}:2379',
                                 f'--listen-client-urls=https://127.0.0.1:2379,https://{IP}:2379',
                                 f'--initial-cluster={node["kubelet_name"]}=https://{IP}:2380',
                                 f'--initial-advertise-peer-urls=https://{IP}:2380', f'--listen-peer-urls=https://{IP}:2380',
                                 *(['--wal-dir=/mnt/efs'] if case == 'external-wal' else [])])
    address = '10.0.0.99' if case == 'external-etcd' else '127.0.0.1'
    argv_file(root, 425, 'kube-apiserver', [f'--advertise-address={IP}', f'--etcd-servers=https://{address}:2379',
                                           *(['--etcd-servers-overrides=/events#https://10.0.0.99:2379']
                                             if case == 'external-override' else [])])
    if case == 'wrong-data-inode':
        (root / 'proc/412/root').unlink()
        (root / 'other/var/lib/etcd').mkdir(parents=True)
        (root / 'proc/412/root').symlink_to(root / 'other')
    if case in ('hardlink', 'symlink'):
        db = root / 'var/lib/etcd/member/snap/db'
        db.unlink()
        if case == 'hardlink':
            os.link(root / 'mnt/efs/owned', db)
        else:
            db.symlink_to(root / 'mnt/efs/owned')
    if case == 'pending':
        write(root / PENDING, 'do not clear')
    return plan


def snapshot(root):
    result = {}
    for p in root.rglob('*'):
        s = p.lstat()
        data = os.readlink(p) if stat.S_ISLNK(s.st_mode) else p.read_bytes() if stat.S_ISREG(s.st_mode) else None
        result[str(p.relative_to(root))] = (s.st_ino, s.st_mode, s.st_size, s.st_mtime_ns, s.st_ctime_ns, s.st_nlink, data)
    return result


def main_double(case, root, source, tag, node, raw, ip):
    assert source == (ANSIBLE / CP).read_text().rstrip()
    assert (tag, node, ip) == (TAG, 'kube-1', IP)
    ns = {'__name__': 'test_entry'}
    exec(compile(source, str(CP), 'exec'), ns)
    host = ns['Host'](root, os.getuid())
    real_observe = host.observe
    real_read_text = Path.read_text
    observe_count = 0

    def observe(*args):
        nonlocal observe_count
        observe_count += 1
        if case == 'interrupt' and observe_count == 2:
            os.kill(os.getpid(), signal.SIGTERM)
        return real_observe(*args)

    def read_text(path, *args, **kwargs):
        value = real_read_text(path, *args, **kwargs)
        if case == 'drift' and observe_count == 2 and path == root / 'proc/412/stat':
            assert value.count('686500') == 1
            return value.replace('686500', '686501')
        return value

    host.observe = observe
    mutate = {'os.remove', 'os.rename', 'os.rmdir', 'os.mkdir', 'os.symlink', 'os.link',
              'os.chmod', 'os.chown', 'os.truncate', 'os.utime', 'os.system', 'os.exec', 'subprocess.Popen'}
    flags = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND

    def audit(event, args):
        assert event not in mutate and not event.startswith('socket.'), (event, args)
        if event == 'open':
            path, _, mode = args
            assert not mode & flags, (path, mode)
            if str(path).startswith('/proc/self/fd/'):
                assert Path(os.readlink(path)).is_relative_to(root / 'etc/kubernetes/pki'), path
            elif str(path).startswith('/'):
                assert Path(path).is_relative_to(root), path
            else:
                assert '/' not in str(path) and str(path) not in ('.', '..'), path

    with patch.object(sys, 'argv', ['production-entry', tag, node, raw, ip]), \
            patch.object(os, 'getuid', return_value=0), patch.object(os, 'geteuid', return_value=0), \
            patch.object(Path, 'read_text', new=read_text), \
            patch.dict(os.environ, {'SUDO_USER': 'ec2-user'}, clear=True):
        ns['Host'] = lambda: host
        sys.addaudithook(audit)
        ns['main']()
    assert observe_count == 2


def fence_task(task, target, root, case):
    old = task.read_text()
    body = '  no_log: true\n  ansible.builtin.command:\n    expand_argument_vars: false\n'
    old_prefix = '  become: true\n' + body + '    argv:\n      - /usr/bin/python3\n      - -I\n      - -c\n'
    new_prefix = (body + f'    argv:\n      - {sys.executable}\n      - -I\n      - {__file__}\n'
                  f'      - --cp\n      - {case}\n      - {root}\n')
    assert old.count(old_prefix) == 1, task
    target.write_text(old.replace(old_prefix, new_prefix))


def exercise():
    assert os.geteuid() != 0, 'test only as non-root'
    with tempfile.TemporaryDirectory(prefix='cp-test.') as temp:
        temp = Path(temp).resolve()
        safe = temp / 'play'
        shutil.copytree(ANSIBLE, safe)
        fake = temp / 'bin'
        fake.mkdir()
        sentinel = temp / 'binaries-called'
        for name in ('sudo', 'kubeadm', 'kubectl', 'crictl', 'etcdctl', 'systemctl', 'mount', 'umount'):
            p = fake / name
            p.write_text(f'#!/bin/sh\nprintf "%s\\n" "$0" >> "{sentinel}"\nexit 93\n')
            p.chmod(0o700)
        env = dict(os.environ, ANSIBLE_CONFIG=str(safe / 'ansible.cfg'), ANSIBLE_NOCOLOR='1', KUBECONFIG='/dev/null',
                   ANSIBLE_DISPLAY_SKIPPED_HOSTS='false', PATH=f'{fake}:{os.environ["PATH"]}')
        cases = (
            ('local-success', TAG, 'kube-1', 0, SUCCESS),
            ('outside-window', TAG, 'kube-1', 2, 'hors fenêtre SEC-65'),
            ('wrong-vm', TAG, 'kube-1', 2, 'VM, boot ou support différent'),
            ('wrong-limit', TAG, 'kube-2', 2, 'Utiliser une session locale'),
            ('no-limit', TAG, None, 2, 'Utiliser une session locale'),
            ('external-etcd', TAG, 'kube-1', 2, 'etcd externe ou API hors lab'),
            ('external-override', TAG, 'kube-1', 2, 'etcd externe ou API hors lab'),
            ('external-wal', TAG, 'kube-1', 2, 'arguments etcd hors profil local'),
            ('wrong-data-inode', TAG, 'kube-1', 2, 'data-dir du processus différent'),
            ('mount', TAG, 'kube-1', 2, 'montage sur le périmètre'),
            ('escaped-alias', TAG, 'kube-1', 2, 'alias du périmètre'),
            ('root-bind', TAG, 'kube-1', 2, 'alias du périmètre'),
            ('symlink', TAG, 'kube-1', 2, 'type, lien ou propriétaire refusé'),
            ('hardlink', TAG, 'kube-1', 2, 'type, lien ou propriétaire refusé'),
            ('drift', TAG, 'kube-1', 2, 'observations divergentes'),
            ('interrupt', TAG, 'kube-1', 2, 'Préflight rc=-15'),
            ('read-only-replay', TAG, 'kube-1', 0, SUCCESS),
            ('pending', TAG, 'kube-1', 2, 'ancienne tentative à réconcilier'),
            ('combined-tags-no-apply', TAG + ',teardown-control-plane', 'kube-1', 2, 'Utiliser une session locale'),
        )
        for case, tag, limit, rc, msg in cases:
            root = temp / case
            actual_root = temp / 'interrupt' if case == 'read-only-replay' else root
            if case == 'read-only-replay':
                plan = old_plan
            else:
                plan = make(root, case)
            if case == 'outside-window':
                plan['not_before'], plan['not_after'] = 1, 2
            if case == 'interrupt':
                old_plan = plan
            before = snapshot(actual_root)
            vals = {'sec65_old_lab': plan,
                    'ansible_facts': {'distribution': 'Amazon', 'distribution_major_version': '2023',
                                      'architecture': 'aarch64', 'user_id': 'ec2-user',
                                      'all_ipv4_addresses': [IP, '10.0.0.212', '10.0.0.213']}}
            variables = temp / 'vars.json'
            write(variables, json.dumps(vals))
            task = Path('roles/control_plane/tasks/teardown_preflight.yml')
            fence_task(ANSIBLE / task, safe / task, actual_root, case)
            cmd = ['ansible-playbook', str(safe / 'playbooks/site.yml'), '-e', f'@{variables}', '--tags', tag]
            if limit:
                cmd += ['--limit', limit]
            got = sp.run(cmd, env=env, text=True, capture_output=True, timeout=45)
            assert got.returncode == rc and msg in got.stdout and 'changed=0' in got.stdout, case + '\n' + got.stdout + got.stderr
            assert (SUCCESS in got.stdout) == (rc == 0), case
            assert not sentinel.exists() and snapshot(actual_root) == before, case
            print(f'{case}: ansible_rc={got.returncode}, changed=0, protected_state=unchanged', flush=True)
        print(f'{len(cases)} scenarios; no external binary called', flush=True)


if __name__ == '__main__':
    os.umask(0o022)
    if len(sys.argv) > 1:
        transport, case, root, *rest = sys.argv[1:]
        assert transport == '--cp'
        main_double(case, Path(root), *rest)
    else:
        exercise()
