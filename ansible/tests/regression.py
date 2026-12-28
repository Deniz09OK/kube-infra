#!/usr/bin/env python3
"""Run the Ansible guards locally (unprivileged), with strict command doubles."""

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory


HERE = Path(__file__).resolve().parent
PLAN = '10.77.0.10'
CP_MARKERS = [
    '/etc/kubernetes/admin.conf', '/etc/kubernetes/kubelet.conf',
    '/etc/kubernetes/manifests/kube-apiserver.yaml', '/etc/kubernetes/manifests/kube-controller-manager.yaml',
    '/etc/kubernetes/manifests/kube-scheduler.yaml', '/etc/kubernetes/manifests/etcd.yaml',
    '/etc/kubernetes/pki/ca.crt', '/var/lib/etcd/member', '/var/lib/kubelet/config.yaml',
]
CASES = [
    ('prepare', 'prepare', '', None),
    ('too-many-nodes', 'prepare', 'many', 'ansible_play_hosts_all | length == 1'),
    ('no-tag', '', '', 'ansible_run_tags[0] in'),
    ('extra-tag', 'control-plane,join-token', '', 'ansible_run_tags | length == 1'),
    ('wrong-phase', 'join-token', 'wrong-role', 'inventory_hostname in groups.control_plane'),
    ('check', 'prepare', 'check', 'not ansible_check_mode'),
    ('skip-tags', 'prepare', 'skip', 'ansible_skip_tags | length == 0'),
    ('wrong-os', 'prepare', 'wrong-os', 'distribution =='),
    ('wrong-ip', 'prepare', 'wrong-ip', 'in ansible_facts.all_ipv4_addresses'),
    ('wrong-cri-endpoint', 'control-plane', 'wrong-socket', 'kube_cri_socket =='),
    ('prepare-with-state', 'prepare', 'local-partial', 'État Kubernetes présent'),
    ('init-with-partial-state', 'control-plane', 'local-partial', 'Control plane absent ou partiel'),
    ('issue-on-blank-node', 'join-token', 'blank', 'Control plane absent ou partiel'),
    ('issue-after-interrupted-init', 'join-token', 'init-interrupted', 'configmap/cluster-info'),
    ('issue-without-calico', 'join-token', 'calico-missing', 'Exiger le DaemonSet Calico'),
    ('issue-with-empty-calico', 'join-token', 'calico-empty', 'Attendre exclusivement le pod CNI Ready'),
    ('issue-with-unready-calico', 'join-token', 'calico-unready', 'Attendre exclusivement le pod CNI Ready'),
    ('issue-with-wrong-local-cni', 'join-token', 'calico-wrong-local-image', 'Attendre exclusivement le pod CNI Ready'),
    ('issue-with-wrong-local-init', 'join-token', 'calico-wrong-local-init', 'Attendre exclusivement le pod CNI Ready'),
    ('issue-with-wrong-calico-owner', 'join-token', 'calico-wrong-owner', 'Attendre exclusivement le pod CNI Ready'),
    ('issue-with-old-calico', 'join-token', 'calico-drift', 'Version déclarée de Calico divergente'),
    ('issue-with-drifted-calico-template', 'join-token', 'calico-template-init-drift', 'Version déclarée de Calico divergente'),
    ('issue-with-stale-calico', 'join-token', 'calico-unobserved', 'Exiger le DaemonSet Calico'),
    ('issue-with-unverified-calico-source', 'join-token', 'calico-bad-checksum', 'Télécharger le manifeste Calico épinglé'),
    ('issue-before-taint-policy', 'join-token', 'taint', 'Le taint du control plane diverge'),
    ('issue-with-noexecute', 'join-token', 'taint-noexecute', 'Le taint du control plane diverge'),
    ('resume-calico-and-taint', 'control-plane', 'calico-missing', None),
    ('resume-already-converged', 'control-plane', '', None),
    ('resume-calico-diff-error', 'control-plane', 'calico-diff-error', 'Comparer Calico au cluster'),
    ('resume-restricted-add', 'control-plane', 'taint-absent', None),
    ('resume-restricted-replace', 'control-plane', 'taint-noexecute', None),
    ('resume-restricted-cleanup', 'control-plane', 'taint-mixed', None),
    ('verify-taint-after-write', 'control-plane', 'taint-write-ignored', 'Le taint du control plane diverge'),
    ('resume-without-public-san', 'control-plane', 'san-missing', 'Vérifier le SAN public dans le certificat existant'),
    ('issue-gated', 'join-token', '', 'Générer un jeton à durée de vie'),
    ('worker-invalid-ca', 'worker', 'bad-ca', 'Fournir kube_discovery_ca_hash'),
    ('worker-malformed-size', 'worker', 'bad-size', 'stat.size in'),
    ('worker-reject-link', 'worker', 'symlink', 'stat.isreg'),
    ('worker-reject-hardlink', 'worker', 'hardlink', 'stat.nlink == 1'),
    ('worker-reject-dir', 'worker', 'directory', 'stat.isreg'),
    *[(f'init-{fault}', 'control-plane', fault, 'Exiger exactement les RPM' if fault.startswith('rpm') else 'CRI') for fault in (
        'rpm-drift', 'rpm-arch', 'rpm-release', 'rpm-epoch', 'rpm-absent', 'rpm-duplicate',
        'cri-service', 'cri-config', 'cri-unreachable', 'cri-not-ready', 'cri-malformed', 'cri-cgroup', 'cri-images',
    )],
    ('worker-wrong-rpm', 'worker', 'rpm-drift', 'Exiger exactement les RPM'),
    ('worker-cri-unreachable', 'worker', 'cri-unreachable', 'Interroger le runtime CRI'),
    ('worker-tcp-refused', 'worker', 'tcp-refused', 'Timeout when waiting for 127.0.0.1:'),
    ('worker-malformed-token', 'worker', 'bad-format', 'Valider le format du jeton sans l\'afficher'),
    ('worker-config-validation-failed', 'worker', 'bad-config', 'Écrire la configuration sensible et la valider'),
]


def run(case, root, bin_dir, ansible, port):
    label, phase, fault, error = case
    tmp = root / label
    tmp.mkdir()
    manifest = tmp / 'calico-fixture'
    manifest.write_text(json.dumps({
        'apiVersion': 'apps/v1', 'kind': 'DaemonSet', 'metadata': {'namespace': 'kube-system', 'name': 'calico-node'},
        'spec': {'template': {'spec': {
            'containers': [{'name': 'calico-node', 'image': 'quay.io/calico/node:v3.33.1'}],
            'initContainers': [{'name': name, 'image': f'quay.io/calico/{image}:v3.33.1'} for name, image in (
                ('upgrade-ipam', 'calico'), ('cni-plugins', 'third-party-cni-plugins'),
                ('install-cni', 'calico'), ('ebpf-bootstrap', 'node'),
            )],
        }}},
    }))
    token = tmp / 'worker-token'
    target = tmp / 'do-not-delete'
    target.write_text('protected fixture\n')
    target.chmod(0o600)
    worker = phase == 'worker' or fault == 'wrong-role'
    host = 'fixture-worker' if worker else 'fixture-cp'
    node_ip = '10.77.0.11' if worker else PLAN
    groups = {
        'control_plane': {'hosts': {'fixture-cp': {'kube_node_private_ip': PLAN}}},
        'workers': {'hosts': {'fixture-worker': {'kube_node_private_ip': '10.77.0.11'}}},
    }
    inventory = tmp / 'inventory.yml'  # JSON also parses as YAML here.
    inventory.write_text(json.dumps({'all': {'children': groups}}))
    if phase == 'worker':
        if fault == 'symlink':
            token.symlink_to(target)
        elif fault == 'hardlink':
            os.link(target, token)
        elif fault == 'directory':
            token.mkdir(mode=0o700)
            (token / 'keep').touch()
        else:
            contents = {'bad-size': 'x', 'bad-format': 'not-a-token-file-value!'}
            token.write_text(contents.get(fault, 'abcdef.0123456789abcdef') + '\n')
            token.chmod(0o600)
    existing = []
    if fault == 'local-partial':
        existing = CP_MARKERS[:1]
    elif phase in ('control-plane', 'join-token') and fault not in ('blank', 'wrong-socket') and not fault.startswith(('rpm-', 'cri-')):
        existing = CP_MARKERS
    variables = tmp / 'vars.json'
    variables.write_text(json.dumps({
        'ansible_python_interpreter': sys.executable,
        'fixture_facts': {
            'distribution': 'Debian' if fault == 'wrong-os' else 'Amazon',
            'distribution_major_version': '2023', 'architecture': 'aarch64', 'user_id': 'ec2-user',
            'all_ipv4_addresses': ['192.0.2.10' if fault == 'wrong-ip' else node_ip],
        },
        'kube_api_private_ip': PLAN, 'kube_api_public_san': '192.0.2.20', 'kube_existing_paths': existing, 'kube_gate_retry_delay': 0,
        'kube_cri_socket': 'unix:///run/wrong.sock' if fault == 'wrong-socket' else 'unix:///run/containerd/containerd.sock',
        'kube_discovery_ca_hash': 'invalid' if fault == 'bad-ca' else 'sha256:' + 'a' * 64,
        'calico_manifest_url': manifest.as_uri(), 'calico_manifest_path': str(tmp / 'share/calico.yaml'),
        'calico_manifest_checksum': 'sha256:' + ('0' * 64 if fault == 'calico-bad-checksum' else sha256(manifest.read_bytes()).hexdigest()),
        'kube_control_plane_allow_workloads': fault not in ('taint-absent', 'taint-noexecute', 'taint-mixed'),
        'fixture_token': str(token), 'fixture_tmpdir': str(tmp), 'fixture_port': port,
    }))
    env = dict(os.environ, ANSIBLE_CONFIG=str(HERE.parent / 'ansible.cfg'), ANSIBLE_NOCOLOR='1',
               ANSIBLE_LOCAL_TEMP=str(tmp / 'ansible'), ANSIBLE_REMOTE_TEMP=str(tmp / 'remote'),
               ANSIBLE_KEEP_REMOTE_FILES='0', ANSIBLE_ROLES_PATH=str(HERE.parent / 'roles'),
               ANSIBLE_STDOUT_CALLBACK='default', ANSIBLE_DEBUG='0', KUBECONFIG=str(tmp / 'empty-kubeconfig'),
               FIXTURE_DIR=str(tmp), FIXTURE_FAULT=fault, PATH=f'{bin_dir}{os.pathsep}{os.environ["PATH"]}')
    (tmp / 'empty-kubeconfig').touch()
    cmd = [ansible, '-i', str(inventory), str(HERE / 'regression.yml'), '-e', f'@{variables}']
    if fault != 'many':
        cmd += ['--limit', host]
    if phase:
        cmd += ['--tags', phase]
    if fault == 'check':
        cmd.append('--check')
    if fault == 'skip':
        cmd += ['--skip-tags', 'worker']
    result = subprocess.run(cmd, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=100, check=False)
    call_log = tmp / 'calls.jsonl'
    calls = [json.loads(line) for line in call_log.read_text().splitlines()] if call_log.exists() else []
    mutations = [call for call in calls if set(call) & {'apply', 'taint', 'create', 'join', 'init'}]

    def prove(condition, message):
        if not condition:
            raise AssertionError(f'{label}: {message}\n{result.stdout}')

    expected_rc = 2 if error else 0
    prove(result.returncode == expected_rc and (not error or error in result.stdout), f'attendu rc={expected_rc}: {error}')
    if fault == 'calico-bad-checksum':
        prove(not (tmp / 'share/calico.yaml').exists(), 'manifeste non conforme jamais conservé')
    if fault == 'calico-template-init-drift':
        prove(any('daemonset/calico-node' in c for c in calls) and not any('pods' in c for c in calls),
              'template refusé avant toute attente de pod, même si le pod local est sain')
    if label == 'issue-gated':
        prove((tmp / 'issue-gate-reached').is_file() and len(mutations) == 1 and mutations[-1][0] == 'kubeadm', 'frontière du jeton')
    elif (label.startswith('resume-') and fault not in ('san-missing', 'calico-diff-error')) or label == 'verify-taint-after-write':
        converged = label == 'resume-already-converged'
        prove((tmp / 'calico-applied').is_file() != converged, 'Calico appliqué seulement en cas d\'écart')
        prove(len(mutations) == (0 if converged else 2) and sum('taint' in call for call in mutations) == (not converged),
              'reprise du taint sans nouveau init ni jeton')
        if converged:
            # Le premier passage dépose le manifeste épinglé ; le second ne doit plus rien changer.
            again = subprocess.run(cmd, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=100, check=False)
            prove(again.returncode == 0 and ' changed=0 ' in again.stdout, f'second passage : {again.stdout}')
            print(f'{label} (second passage): rc=0, changed=0', flush=True)
        prove((tmp / 'taint-removed').exists() == (label == 'resume-calico-and-taint'), 'preuve du taint')
        if label.startswith('resume-restricted-'):
            write = mutations[1]
            prove(calls.index(write) > next(i for i, c in enumerate(calls) if 'pods' in c)
                  and calls.index(write) > next(i for i, c in enumerate(calls) if any(s.startswith('-o=jsonpath=') for s in c))
                  and 'node' in calls[calls.index(write) + 1], 'CNI et nœud vérifiés avant écriture, puis relecture')
            state = (tmp / 'taints.json').read_text()
            prove(json.loads(state) == [
                {'key': 'example.org/dedicated', 'value': 'system', 'effect': 'NoExecute'},
                {'key': 'node-role.kubernetes.io/control-plane', 'effect': 'NoSchedule'},
            ], 'NoSchedule seul pour la clé control plane, autre taint inchangé')
            call_log.unlink()
            replay = subprocess.run(cmd, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=100, check=False)
            replay_calls = [json.loads(line) for line in call_log.read_text().splitlines()]
            prove(replay.returncode == 0 and ' changed=0 ' in replay.stdout
                  and not any(set(c) & {'apply', 'taint', 'init', 'create'} for c in replay_calls)
                  and (tmp / 'taints.json').read_text() == state,
                  f'replay sans écriture de taint, init ni jeton\n{replay.stdout}')
            print(f'{label} (replay): rc={replay.returncode}, aucune écriture de taint', flush=True)
    else:
        prove(not mutations, f'phase bloquée ou lecture seule, appels mutateurs inattendus : {mutations}')
    if phase == 'worker':
        safe_to_delete = fault not in ('symlink', 'hardlink', 'directory', 'bad-size', 'bad-format')
        prove(os.path.lexists(token) != safe_to_delete, 'nettoyage seulement du fichier pris en charge')
        prove(target.read_text() == 'protected fixture\n', 'cible du lien préservée')
        if fault == 'directory':
            prove((token / 'keep').exists(), 'répertoire non supprimé récursivement')
        prove(not any(value in result.stdout for value in ('not-a-token-file-value!', 'abcdef.0123456789abcdef')),
              'pas de contenu du jeton dans la sortie')
        if fault == 'bad-config':
            prove(calls[-1][:3] == ['kubeadm', 'config', 'validate'] and not list(tmp.glob('kube-sec65-join-*')),
                  'la configuration temporaire est nettoyée après échec du validateur')
    if fault.startswith('rpm-'):
        prove([c[-1] for c in calls if c[0] == 'rpm'] == ['kubeadm', 'kubelet', 'kubectl']
              and not any(c[0] == 'crictl' for c in calls), 'trois RPM contrôlés, refus avant CRI et mutation')
    if fault in ('cri-service', 'cri-config'):
        prove(not any(c[0] == 'crictl' for c in calls), 'pas de poursuite après échec service/config')
    elif fault.startswith('cri-') and fault != 'cri-images':
        prove(len(calls) == 5 and calls[-1][-1] == 'info', 'pas de poursuite après échec CRI')
    print(f'{label}: rc={result.returncode} attendu', flush=True)


def main():
    ansible = shutil.which('ansible-playbook')
    if not ansible or os.geteuid() == 0:
        sys.exit('Utiliser Ansible et un compte local non root.')
    # Aucun RPM Kubernetes 1.37 ne tire cri-tools : sur une VM nue, crictl manque s'il n'est pas demandé.
    role = (HERE.parent / 'roles/kubernetes/tasks/main.yml').read_text()
    if '- "cri-tools-{{ cri_tools_rpm }}.aarch64"' not in role:
        sys.exit('cri-tools doit être installé explicitement')
    with TemporaryDirectory(prefix='sec65-regression-') as name:
        root = Path(name)
        bin_dir = root / 'bin'
        bin_dir.mkdir()
        for command in ('rpm', 'crictl', 'kubectl', 'systemctl', 'kubeadm', 'openssl', 'python3'):
            fake = bin_dir / command
            body = (HERE / 'fixture_cli.py').read_text().split('\n', 1)[1]
            fake.write_text(f'#!{sys.executable}\n{body}')
            fake.chmod(0o700)
        with socket.socket() as refused, socket.socket() as listening, ThreadPoolExecutor(max_workers=4) as pool:
            refused.bind(('127.0.0.1', 0))
            listening.bind(('127.0.0.1', 0))
            listening.listen()

            def execute(case):
                port = listening.getsockname()[1] if case[2] in ('bad-config', 'bad-format') else refused.getsockname()[1]
                run(case, root, bin_dir, ansible, port)

            list(pool.map(execute, CASES))
    print(f'{len(CASES)} scénarios vérifiés.')


if __name__ == '__main__':
    main()
