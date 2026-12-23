#!/usr/bin/env python3
"""Strict command double: no network, services, packages or kubeconfig access."""

import json
import os
from pathlib import Path
import sys


name = Path(sys.argv[0]).name
args = sys.argv[1:]
root = Path(os.environ['FIXTURE_DIR'])
fault = os.environ.get('FIXTURE_FAULT', '')
if name == 'python3' and args[:1] == ['-c'] and 'os.unlink(path)' in args[1]:
    require_path = Path(args[2])
    if require_path != root / 'worker-token':
        sys.exit('Nettoyage hors fixture')
    os.execv(sys.executable, [sys.executable, *args])
with (root / 'calls.jsonl').open('a') as log:
    print(json.dumps([name, *args] if name != 'python3' else [name, 'runtime-state']), file=log)


def require(condition):
    if not condition:
        sys.exit(f'Appel hors scénario : {name} {args!r}')


def kubectl():
    require(args[0] in ('--kubeconfig=/etc/kubernetes/admin.conf',))
    argv = args[1:]
    if argv[:1] == ['--request-timeout=8s']:
        argv = argv[1:]
    kube_system = ['-n', 'kube-system']
    ds = 'daemonset/calico-node'
    if argv == ['get', '--raw=/readyz']:
        print('ok')
    elif argv in (['-n', 'kube-public', 'get', 'configmap/cluster-info'],
                  kube_system + ['get', 'deployment/coredns'],
                  kube_system + ['get', 'daemonset/kube-proxy']):
        require(fault != 'init-interrupted')
    elif argv[:3] == ['apply', '--server-side', '-f']:
        manifest = Path(argv[3])
        require(manifest.parent == root and manifest.read_text() == 'fixture Calico\n')
        (root / 'calico-applied').touch()
        print('serverside-applied')
    elif argv == kube_system + ['get', ds, '-o', 'json']:
        require(fault != 'calico-missing' or (root / 'calico-applied').exists())
        image = 'quay.io/calico/node:v3.33.1'
        if fault == 'calico-drift':
            image = image.replace('3.33.1', '3.31.0')
        status = {'observedGeneration': 1 if fault == 'calico-unobserved' else 2}
        print(json.dumps({
            'metadata': {'generation': 2, 'uid': 'fixture-calico'}, 'status': status,
            'spec': {'replicas': 1, 'template': {'spec': {'containers': [
                {'name': 'calico-node', 'image': image},
            ]}}},
        }))
    elif argv == kube_system + ['get', 'pods', '-l', 'k8s-app=calico-node', '--field-selector', 'spec.nodeName=fixture-cp', '-o', 'json']:
        image = 'quay.io/calico/node:' + ('v3.31.0' if fault == 'calico-wrong-local-image' else 'v3.33.1')
        pod = {
            'metadata': {'ownerReferences': [{'kind': 'DaemonSet', 'uid': 'fixture-calico', 'controller': True}]},
            'spec': {'nodeName': 'fixture-cp', 'containers': [{'name': 'calico-node', 'image': image}],
                     'initContainers': [{'image': f'quay.io/calico/{image}:v3.33.1'} for image in (
                         'calico', 'third-party-cni-plugins', 'calico', 'node',
                     )]},
            'status': {'conditions': [{'type': 'Ready', 'status': 'False' if fault == 'calico-unready' else 'True'}]},
        }
        print(json.dumps({'items': [] if fault == 'calico-empty' else [pod]}))
    elif argv[:3] == ['config', 'view', '--minify']:
        require(len(argv) == 4 and argv[3].startswith('-o=jsonpath='))
        print('https://10.77.0.10:6443')
    elif argv[:3] == ['get', 'node', 'fixture-cp']:
        if argv[3:] == ['-o', 'json']:
            has_taint = fault in ('taint', 'calico-missing', 'taint-write-ignored') and not (root / 'taint-removed').exists()
            taints = [{'key': 'node-role.kubernetes.io/control-plane', 'effect': 'NoSchedule'}] if has_taint else []
            print(json.dumps({'spec': {'taints': taints}}))
        else:
            require(len(argv) == 4 and argv[3].startswith('-o=jsonpath='))
            print('v1.37.4 10.77.0.10 True')
    elif argv == ['taint', 'node', 'fixture-cp', 'node-role.kubernetes.io/control-plane-']:
        if fault != 'taint-write-ignored':
            (root / 'taint-removed').touch()
    else:
        require(False)


if name == 'python3':
    require(args[:1] == ['-c'] and 'def unit_property' in args[1] and len(args) == 2)
    require('sandbox = "registry.k8s.io/pause:3.10.1"' in sys.stdin.read())
    if fault in ('cri-service', 'cri-config'):
        sys.exit('CRI FAIL : configuration ou service non conforme')
elif name == 'rpm':
    require(args[:3] == ['-q', '--queryformat', r'%{EPOCHNUM}:%{VERSION}-%{RELEASE}.%{ARCH}\n'])
    require(args[3:] in (['kubeadm'], ['kubelet'], ['kubectl']))
    if fault == 'rpm-absent' and args[-1] == 'kubeadm':
        sys.exit(1)
    versions = {
        'rpm-drift': '0:1.37.5-150500.1.1.aarch64',
        'rpm-arch': '0:1.37.4-150500.1.1.x86_64',
        'rpm-release': '0:1.37.4-150500.1.2.aarch64',
        'rpm-epoch': '1:1.37.4-150500.1.1.aarch64',
        'rpm-duplicate': '0:1.37.4-150500.1.1.aarch64\n0:1.37.4-150500.1.1.aarch64',
    }
    planned = '0:1.37.4-150500.1.1.aarch64'
    print(versions.get(fault, planned) if args[-1] == 'kubectl' else planned)
elif name == 'crictl':
    socket = 'unix:///run/containerd/containerd.sock'
    require(args[:6] == ['--runtime-endpoint', socket, '--image-endpoint', socket, '--timeout', '8s'])
    if args[6:] == ['info']:
        if fault == 'cri-unreachable':
            sys.exit(1)
        if fault == 'cri-malformed':
            print('invalid JSON')
        else:
            print(json.dumps({
                'status': {'conditions': [
                    {'type': 'RuntimeReady', 'status': fault != 'cri-not-ready'},
                    {'type': 'NetworkReady', 'status': False},
                ]},
                'config': {'containerd': {'defaultRuntimeName': 'runc', 'runtimes': {
                    'runc': {'options': {'SystemdCgroup': fault != 'cri-cgroup'}},
                }}},
            }))
    else:
        require(args[6:] == ['imagefsinfo'])
        if fault == 'cri-images':
            sys.exit(1)
        print('{}')
elif name == 'kubectl':
    kubectl()
elif name == 'systemctl':
    require(args == ['is-active', '--quiet', 'kubelet'])
elif name == 'kubeadm':
    if args[:2] == ['token', 'create']:
        require(args == ['token', 'create', '--kubeconfig', '/etc/kubernetes/admin.conf', '--ttl', '10m'])
        # Stop at the issue boundary; no token value, no root-owned file, no API.
        (root / 'issue-gate-reached').touch()
    else:
        require(fault == 'bad-config' and len(args) == 4 and args[:3] == ['config', 'validate', '--config'])
    sys.exit(73)
else:
    require(False)
