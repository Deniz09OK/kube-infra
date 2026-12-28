#!/usr/bin/env python3
"""Run site.yml --tags prepare on local doubles; never run host sysctl or become."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

import yaml


ANSIBLE = Path(__file__).resolve().parents[1]
FORWARD = 'net.ipv4.ip_forward'
BRIDGE = ('net.bridge.bridge-nf-call-iptables', 'net.bridge.bridge-nf-call-ip6tables')
KEYS = (*BRIDGE, FORWARD)
FIXTURE = '''
import json, os, sys
from pathlib import Path

root = Path(__file__).parent
state_file = root / 'state.json'
state = json.loads(state_file.read_text())
flag, value = sys.argv[1:]
with (root / 'calls.jsonl').open('a') as log:
    print(json.dumps([os.environ['FIXTURE_HOST'], flag, value]), file=log)
assert os.geteuid() != 0
forward, bridge = {forward!r}, {bridge!r}
fault = os.environ['FIXTURE_FAULT']
if flag == '-n' and value in (*bridge, forward):
    print('0' if fault == 'second-host' and os.environ['FIXTURE_HOST'] == 'fixture-worker' else state[value])
    sys.exit(9 if fault == 'read-error' and value == forward else 0)
if flag == '-w' and value.endswith('=1') and value[:-2] in (*bridge, forward):
    if fault != 'bridge-drift':
        state[value[:-2]] = '1'
elif flag == 'step':
    if value.startswith('kubernetes/systemd') and fault == 'forward-drift':
        state[forward] = '0'
else:
    sys.exit('Unexpected sysctl or step')
state_file.write_text(json.dumps(state))
'''


def load(path):
    return yaml.safe_load(path.read_text())


def save(path, value):
    path.write_text(yaml.safe_dump(value, sort_keys=False))


class PrepareSysctl(unittest.TestCase):
    def test_prepare_entrypoint(self):
        ansible = shutil.which('ansible-playbook')
        self.assertIsNotNone(ansible)
        with TemporaryDirectory(prefix='prepare-sysctl-') as name:
            root = Path(name)
            repo = root / 'ansible'
            shutil.copytree(ANSIBLE, repo)
            sysctl = root / 'sysctl'
            sysctl.write_text(f'#!{sys.executable}\n' + FIXTURE.format(forward=FORWARD, bridge=BRIDGE))
            sysctl.chmod(0o700)
            site = repo / 'playbooks/site.yml'
            play, = load(site)
            play['environment'] = dict(PATH=str(root), FIXTURE_HOST='{{ inventory_hostname }}',
                                       FIXTURE_FAULT='{{ fixture_fault }}')
            # Keep the real play, guards, imports, ordering and task tags. Only substitute
            # target-dependent inventory probes and the non-sysctl role bodies.
            for i, task in enumerate(play['pre_tasks']):
                if 'ansible.builtin.setup' in task:
                    play['pre_tasks'][i] = dict(name=task['name'], tags=task['tags'], **{
                        'ansible.builtin.set_fact': {'ansible_facts': {
                            'distribution': 'Amazon', 'distribution_major_version': '2023',
                            'architecture': 'aarch64', 'user_id': 'ec2-user',
                            'swaptotal_mb': "{{ 1024 if fixture_fault == 'swap' else 0 }}",
                            'all_ipv4_addresses': ['{{ kube_node_private_ip }}'],
                        }},
                    })
                elif 'ansible.builtin.stat' in task:
                    play['pre_tasks'][i] = dict(name=task['name'], tags=task['tags'], **{
                        'ansible.builtin.set_fact': {'kube_state_markers': {'results': []}},
                    })
            for i, task in enumerate(play['tasks']):
                if task.get('register') == 'sec65_transaction':
                    play['tasks'][i] = dict(name=task['name'], tags=task['tags'], **{
                        'ansible.builtin.set_fact': {'sec65_transaction': {'stat': {'exists': False}}},
                    })
            save(site, [play])
            conf = root / 'k8s.conf'
            forwarding = repo / 'roles/prerequisites/tasks/forwarding.yml'
            text = forwarding.read_text()
            self.assertEqual((text.count('/etc/sysctl.d/k8s.conf'), text.count('  become: true\n')), (1, 2))
            forwarding.write_text(text.replace('/etc/sysctl.d/k8s.conf', str(conf)).replace('  become: true\n', ''))
            steps = []
            for role in ('prerequisites', 'containerd', 'kubernetes'):
                role_dir = repo / 'roles' / role
                path = role_dir / 'tasks/main.yml'
                tasks = load(path)
                for i, task in enumerate(tasks):
                    action, = (key for key in task if key.startswith(('ansible.builtin.', 'community.general.')))
                    args = task[action]
                    if role == 'prerequisites' and action == 'ansible.builtin.command' and 'sysctl' in str(args):
                        continue
                    if action == 'ansible.builtin.copy':
                        self.assertEqual(args['dest'], '/etc/modules-load.d/k8s.conf')
                    step = f'{role}/{action.split(".")[-1]}/{i}'
                    steps.append(step)
                    tasks[i] = {'name': task['name'], 'ansible.builtin.command': {'argv': ['sysctl', 'step', step]},
                                'changed_when': False}
                save(path, tasks)
                if (role_dir / 'handlers').exists():
                    shutil.rmtree(role_dir / 'handlers')

            cp, worker = 'fixture-cp', 'fixture-worker'
            groups = {'control_plane': cp, 'workers': worker}
            inventory = repo / 'inventory/fixture.yml'
            save(inventory, {'k8s_cluster': {'vars': {
                'ansible_become': False, 'ansible_python_interpreter': sys.executable,
            }, 'children': {group: {'hosts': {host: {'kube_node_private_ip': f'10.77.0.{i}'}}}
                            for i, (group, host) in enumerate(groups.items(), 10)}}})
            env = dict(os.environ, ANSIBLE_CONFIG=str(repo / 'ansible.cfg'), ANSIBLE_ROLES_PATH=str(repo / 'roles'),
                       ANSIBLE_NOCOLOR='1', ANSIBLE_STDOUT_CALLBACK='default', ANSIBLE_STRATEGY='free')
            state = root / 'state.json'
            log = root / 'calls.jsonl'
            forward_read = [[cp, '-n', FORWARD]]
            bridge_reads = [[cp, '-n', key] for key in BRIDGE]
            reread = bridge_reads + forward_read
            prerequisite = [[cp, 'step', step] for step in steps if step.startswith('prerequisites/')]
            runtime = [[cp, 'step', step] for step in steps if not step.startswith('prerequisites/')]

            def run(label, rc, calls, *, fault='', limit=cp, expected_changed=None, tag='prepare', extra=()):
                log.write_text('')
                argv = [ansible, '-i', str(inventory), str(site), '--tags', tag, *extra,
                        '-e', f'fixture_fault={fault}', '-e', 'kube_api_private_ip=10.77.0.10']
                if limit:
                    argv += ['--limit', limit]
                result = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=60, check=False)
                output = result.stdout + result.stderr
                self.assertEqual(result.returncode, rc, output)
                actual = [json.loads(line) for line in log.read_text().splitlines()]
                self.assertCountEqual(actual, calls, output)
                if limit:
                    self.assertEqual(actual, calls, output)
                if expected_changed is not None:
                    self.assertIn(f'changed={expected_changed}', output)
                self.assertEqual(json.loads(state.read_text())['vm.swappiness'], '37')
                print(f'{label}: ansible rc={rc}, writes={[call[-1] for call in actual if call[1] == "-w"]}', flush=True)

            def set_state(forward='1'):
                state.write_text(json.dumps(dict(zip(KEYS, ('0', '0', forward))) | {'vm.swappiness': '37'}))

            for label, value, fault in (('forward-zero', '0', ''), ('non-canonical', '01', ''),
                                        ('extra-line', '1\n', ''), ('read-error', '1', 'read-error')):
                set_state(value)
                before = state.read_bytes()
                run(label, 2, forward_read, fault=fault, expected_changed=0)
                self.assertEqual(state.read_bytes(), before)
            # Phase séparée : seule autorisée à activer le routage, et jamais sur un hôte qui porte un cluster.
            routing = dict(tag='enable-forwarding')
            set_state('0')
            run('forwarding refused over a cluster', 2, [], expected_changed=0,
                extra=('-e', '{"kube_existing_paths": ["/etc/kubernetes/kubelet.conf"]}'), **routing)
            self.assertFalse(conf.exists())
            run('forwarding enabled', 0, [*forward_read, [cp, '-w', f'{FORWARD}=1']], expected_changed=2, **routing)
            self.assertIn('net.ipv4.ip_forward                 = 1', conf.read_text())
            run('forwarding replay', 0, forward_read, expected_changed=0, **routing)
            conf.write_text('# politique existante\n')
            run('forwarding keeps an existing file', 0, forward_read, expected_changed=0, **routing)
            self.assertEqual(conf.read_text(), '# politique existante\n')

            set_state()
            run('multi-host rejected by site', 2, [], limit=None, expected_changed=0)
            run('active swap without fstab mutation', 2, forward_read, fault='swap', expected_changed=0)

            first = forward_read + prerequisite + bridge_reads
            writes = [[cp, '-w', f'{key}=1'] for key in BRIDGE]
            run('both bridge keys only', 0, first + writes + runtime + reread, expected_changed=1)
            run('replay', 0, first + runtime + reread, expected_changed=0)
            state.write_text(json.dumps(json.loads(state.read_text()) | {BRIDGE[1]: '0'}))
            run('one bridge key drifts', 0, first + writes[1:] + runtime + reread, expected_changed=1)
            set_state()
            run('write acknowledged but bridge drift remains', 2, first + writes + runtime + reread, fault='bridge-drift')
            set_state()
            run('forward drift after RPM/systemd', 2, first + writes + runtime + reread, fault='forward-drift')

            phase = repo / 'roles/common/tasks/phase.yml'
            guards = load(phase)
            scope = guards[0]['ansible.builtin.assert']['that']
            scope.remove('ansible_play_hosts_all | length == 1')  # Test the barrier without the earlier scope guard.
            save(phase, guards)
            set_state()
            run('multi-host preflight barrier', 2, forward_read + [[worker, '-n', FORWARD]],
                fault='second-host', limit=None, expected_changed=0)


if __name__ == '__main__':
    if os.geteuid() == 0:
        raise SystemExit('Utiliser un contrôleur non-root.')
    unittest.main(verbosity=2)
