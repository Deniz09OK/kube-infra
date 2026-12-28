#!/usr/bin/env python3
"""Offline guardrail tests. All kubectl calls go to a strict local double."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

import yaml


ROOT = Path(__file__).resolve().parents[1]
KUBECTL = '''import json, os, sys, time
from pathlib import Path
root = Path(os.environ['FIXTURE'])
assert sys.argv[1:] == ['--kubeconfig', str(root / 'empty'), '--context', 'fixture', 'apply',
    '--server-side', '--dry-run=server', '--field-manager=argocd-controller',
    '--force-conflicts=false', '--validate=strict', '--request-timeout=30s', '-f', '-']
data = sys.stdin.buffer.read()
with (root / 'calls').open('ab') as log:
    log.write(data + b'\\n')
name = json.loads(data)['metadata']['name']
if name == 'hang':
    (root / 'hung-pid').write_text(str(os.getpid()))
    time.sleep(60)
sys.exit(1 if name == 'conflict' else 0)
'''


def resource(kind, name, **metadata):
    return {'apiVersion': 'v1', 'kind': kind, 'metadata': {'name': name, **metadata}}


def guardrails():
    with TemporaryDirectory(prefix='sec65-ssa-') as name:
        tmp = Path(name)
        kubectl = tmp / 'kubectl'
        kubectl.write_text(f'#!{sys.executable}\n{KUBECTL}')
        kubectl.chmod(0o700)
        (tmp / 'empty').touch()
        env = dict(os.environ, PATH=str(tmp), FIXTURE=name, KUBECONFIG=str(tmp / 'empty'))
        first = resource('ConfigMap', 'first', namespace='test')
        second = resource('Service', 'second', namespace='test')
        conflict = resource('Deployment', 'conflict', namespace='test')

        def verify(label, payload, expected_calls, expected_rc, option=None, checksum=None, timeout=10):
            artifact = tmp / 'candidate.jsonl'
            lines = payload if isinstance(payload, list) else None
            data = b''.join(json.dumps(obj).encode() + b'\n' for obj in lines) if lines is not None else payload
            artifact.write_bytes(data)
            (tmp / 'calls').write_bytes(b'')
            cmd = [sys.executable, str(ROOT / 'scripts/sec65-ssa-preflight.py'), '--kubeconfig', str(tmp / 'empty'),
                   '--context', 'fixture', '--sha256', checksum or hashlib.sha256(data).hexdigest(), str(artifact)]
            if option:
                cmd.append(option)
            result = subprocess.run(cmd, env=env, capture_output=True, timeout=timeout, check=False)
            calls = (tmp / 'calls').read_bytes().splitlines()
            assert result.returncode == expected_rc and calls == data.splitlines()[:expected_calls], (label, result)
            print(f'{label}: rc={result.returncode}, appels={len(calls)}')
            return result

        verify('exact-objects', [first, second], 2, 0)
        verify('first-conflict-stops', [first, conflict, second], 2, 1)
        verify('changed-artifact', [first], 0, 1, checksum='0' * 64)
        verify('empty-artifact', [], 0, 1)
        verify('duplicate-json-key', b'{"kind":"ConfigMap","kind":"Application"}\n', 0, 1)
        verify('duplicate-object', [first, first], 0, 1)
        for kind in ('Application', 'ApplicationSet', 'List', 'ApplicationList'):
            verify(f'reject-{kind}', [first, resource(kind, 'excluded')], 0, 1, '--rollback')
        for key, value in (('helm.sh/hook', 'pre-install'), ('argocd.argoproj.io/hook', 'PreSync'),
                           ('argocd.argoproj.io/sync-options', 'Replace=true')):
            verify(f'reject-{value}', [first, resource('Deployment', 'excluded', annotations={key: value})], 0, 1)
        verify('rollback-no-controllers', [first, resource('Deployment', 'excluded', namespace='argocd')], 0, 1, '--rollback')
        hung = verify('kubectl-timeout-stops', [first, resource('Service', 'hang', namespace='test'), second], 2, 1, timeout=50)
        assert not hung.stdout and hung.stderr.decode().strip() == 'NO-GO : délai total kubectl dépassé sur Service/test/hang (40 s)', hung
        try:
            os.kill(int((tmp / 'hung-pid').read_text()), 0)
        except ProcessLookupError:
            pass
        else:
            raise AssertionError('kubectl bloqué encore vivant')


def rendered(paths):
    def load(path):
        return [obj for obj in yaml.safe_load_all(Path(path).read_text()) if obj]

    def rules(objs):
        roles = [obj for obj in objs if obj['kind'] == 'ClusterRole' and obj['metadata']['name'] == 'argocd-server']
        assert len(roles) == 1
        return roles[0]['rules']

    upstream = rules(load(ROOT / 'base/argocd/install.yaml'))
    removed = {'apiGroups': ['*'], 'resources': ['*/finalizers'], 'verbs': ['update']}
    assert upstream.count(removed) == 1
    for path in paths:
        objs = load(path)
        assert rules(objs) == [rule for rule in upstream if rule != removed]
        assert not {obj['kind'] for obj in objs} & {'Application', 'ApplicationSet', 'CronJob', 'Workflow'}
        print(f'{Path(path).name}: {len(objs)} objets ; bootstrap/RBAC vérifiés')


if __name__ == '__main__':
    guardrails()
    rendered(sys.argv[1:])