#!/usr/bin/env python3
"""Check the approved exact objects one at a time; never persist any of them."""

import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys


KUBECTL_TIMEOUT = 40  # Borne du processus entier, en plus du délai par requête.


def unique_mapping(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('clés JSON dupliquées')
        result[key] = value
    return result


def objects(payload, rollback=False):
    seen = set()
    lines = payload.splitlines()
    if not lines:
        raise ValueError('artefact vide')
    for number, line in enumerate(lines, 1):
        try:
            obj = json.loads(line, object_pairs_hook=unique_mapping)
            kind, api = obj['kind'], obj['apiVersion']
            metadata = obj['metadata']
            name, namespace = metadata['name'], metadata.get('namespace', '')
            if not all(isinstance(part, str) and part for part in (kind, api, name)) or not isinstance(namespace, str):
                raise ValueError('identité incomplète')
            if kind in ('Application', 'ApplicationSet') or kind.endswith('List'):
                raise ValueError('objet de pilotage ou liste interdits')
            annotations = metadata.get('annotations', {}) or {}
            if {'argocd.argoproj.io/hook', 'helm.sh/hook'} & annotations.keys():
                raise ValueError('hook interdit')
            options = annotations.get('argocd.argoproj.io/sync-options', '')
            if set(map(str.strip, options.split(','))) - {'', 'Prune=false', 'SkipDryRunOnMissingResource=true'}:
                raise ValueError("option d'application non autorisée")
            if rollback and namespace == 'argocd' and kind in (
                'Deployment', 'StatefulSet', 'DaemonSet', 'ReplicaSet', 'Pod', 'Job', 'CronJob',
            ):
                raise ValueError('redémarrage potentiel des contrôleurs interdit en repli')
            identity = (api.rsplit('/', 1)[0] if '/' in api else '', kind, namespace, name)
            if identity in seen:
                raise ValueError('objet dupliqué')
            seen.add(identity)
        except (KeyError, TypeError, AttributeError, ValueError) as error:
            raise ValueError(f'objet {number} : {type(error).__name__} (artefact refusé)') from error
        yield f'{kind}/{namespace or "_"}/{name}', line


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--kubeconfig', type=Path, required=True)
    parser.add_argument('--context', required=True)
    parser.add_argument('--sha256', required=True)
    parser.add_argument('--rollback', action='store_true')
    parser.add_argument('artifact', type=Path)
    args = parser.parse_args()
    try:
        if not args.context.strip() or not args.kubeconfig.is_file():
            raise ValueError('contexte explicite et fichier kubeconfig requis')
        payload = args.artifact.read_bytes()
        if hashlib.sha256(payload).hexdigest() != args.sha256:
            raise ValueError('empreinte SHA-256 divergente')
        checked = list(objects(payload, args.rollback))  # Inspecter tout avant le premier appel.
        for identity, line in checked:
            try:
                result = subprocess.run([
                    'kubectl', '--kubeconfig', str(args.kubeconfig), '--context', args.context, 'apply',
                    '--server-side', '--dry-run=server', '--field-manager=argocd-controller',
                    '--force-conflicts=false', '--validate=strict', '--request-timeout=30s', '-f', '-',
                ], input=line, stdout=subprocess.DEVNULL, check=False, timeout=KUBECTL_TIMEOUT)
            except subprocess.TimeoutExpired:
                sys.exit(f'NO-GO : délai total kubectl dépassé sur {identity} ({KUBECTL_TIMEOUT} s)')
            if result.returncode:
                sys.exit(f'NO-GO : premier refus SSA sur {identity} (kubectl rc={result.returncode})')
        print(f'PASS : {len(checked)} objets exacts, dry-run SSA serveur sans force.')
    except (OSError, ValueError) as error:
        sys.exit(f'NO-GO : {error}')


if __name__ == '__main__':
    main()