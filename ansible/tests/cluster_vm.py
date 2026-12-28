#!/usr/bin/env python3
"""Fausses VM pour cluster_command.py : ce fichier remplace aws, sudo, kubectl, crictl, ansible-playbook...

« aws » ouvre un vrai bash dans un espace de noms privé où /etc, /var/lib, /run, /home et /dev/shm sont des
répertoires de test. Le vrai cluster-noeud.sh s'y exécute donc sans toucher la machine. openssl et jq sont réels.
"""
import base64
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import signal
import subprocess
import sys
import time

NOM = Path(sys.argv[0]).name
ARGS = sys.argv[1:]
R = Path(os.environ.get('FIXTURE', '/mnt'))
IPS = {'kube-1': '10.0.0.98', 'kube-2': '10.0.0.212', 'kube-3': '10.0.0.213'}
INSTANCES = {'i-0a7fdfcf2f4f55a8f': 'kube-1', 'i-0509546af0846e566': 'kube-2', 'i-0c9362c7a33c83bc0': 'kube-3'}
CP = ['etc/kubernetes/admin.conf', 'etc/kubernetes/kubelet.conf', 'etc/kubernetes/manifests/kube-apiserver.yaml',
      'etc/kubernetes/manifests/kube-controller-manager.yaml', 'etc/kubernetes/manifests/kube-scheduler.yaml',
      'etc/kubernetes/manifests/etcd.yaml', 'etc/kubernetes/pki/ca.crt', 'var/lib/etcd/member', 'var/lib/kubelet/config.yaml']
WORKER = ['etc/kubernetes/kubelet.conf', 'etc/kubernetes/pki/ca.crt', 'var/lib/kubelet/config.yaml',
          'var/lib/kubelet/kubeadm-flags.env', 'var/lib/kubelet/pki/kubelet-client-current.pem']
N = os.environ.get('NOEUD_TEST', '')


def lire():
    return json.loads((R / 'etat.json').read_text())


def ecrire(etat):
    (R / 'etat.json').write_text(json.dumps(etat))


def verrou():
    """Un double à la fois : dans un tube, deux kubectl tournent ensemble."""
    global VERROU
    VERROU = (R / 'verrou').open('w')
    fcntl.flock(VERROU, fcntl.LOCK_EX)


def lister(noms):
    print('\n'.join(noms), end='\n' if noms else '')


def noter(*quoi):
    with (R / 'appels.jsonl').open('a') as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.write(json.dumps([N, NOM, *quoi]) + '\n')


def inconnu():
    sys.exit(f'Appel hors scénario : {NOM} {ARGS}')


def installer(noeud, etat):
    """Pose les marqueurs d'un nœud en service."""
    for chemin in CP if noeud == 'kube-1' else WORKER:
        p = R / noeud / chemin
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes((R / 'ca.crt').read_bytes() if p.name == 'ca.crt' else b'x')
    pods = R / noeud / 'var/lib/kubelet/pods'
    pods.mkdir(exist_ok=True)
    for i in range(6 if noeud == 'kube-1' else 3):
        (pods / str(i)).mkdir(exist_ok=True)
    etat['noeuds'][noeud] = {'kubelet': 'active', 'unite': 'loaded', 'containerd': 'active', 'pods': 6 if noeud == 'kube-1' else 3,
                             'restes': 1, 'pret': True, 'paquets': True, 'efs': etat['noeuds'].get(noeud, {}).get('efs', True)}


def vider(noeud, etat):
    for chemin in ('etc/kubernetes', 'var/lib/kubelet', 'var/lib/etcd'):
        subprocess.run(['rm', '-r', '-f', str(R / noeud / chemin)], check=True)
    etat['noeuds'][noeud] |= {'kubelet': 'inactive', 'unite': 'masked', 'pods': 0, 'restes': 0, 'pret': False}


def aws():
    options = dict(zip(ARGS[2::2], ARGS[3::2]))
    assert ARGS[:2] == ['ssm', 'start-session'] and options['--region'] == 'eu-central-1' and options['--profile'], ARGS
    noeud = INSTANCES[options['--target']]
    v = f'/mnt/{noeud}'  # Visible après le premier montage.
    os.environ.update(NOEUD_TEST=noeud, FIXTURE='/mnt', PATH='/mnt/bin:/usr/bin:/bin', HOME='/')
    montages = ' && '.join(
        [f'mount --bind {R} /mnt', *(f'mount --bind {v}/{d} /{d}' for d in ('etc', 'var/lib', 'run', 'home')),
         f'mount --bind {v}/shm /dev/shm', f'mount --bind {v}/boot /proc/sys/kernel/random/boot_id',
         f'mount --bind {v}/uuid /sys/class/dmi/id/product_uuid'])
    print('\nStarting session with SessionId: essai-0123456789\n', flush=True)
    os.execvp('unshare', ['unshare', '--user', '--map-root-user', '--mount', 'bash', '-c',
                          f'{montages} && cd / && PS1="sh-5.2$ " exec /usr/bin/bash --norc --noprofile -i'])


def sudo():
    args = list(ARGS)
    while args and args[0].startswith('-'):
        args = args[2:] if args[0] == '-u' else args[1:]
    os.execvp(args[0], args)


def systemctl():
    n = lire()['noeuds'][N]
    unite = ARGS[-1]
    if ARGS[0] == 'show':
        cle = 'kubelet' if unite == 'kubelet.service' else 'containerd'
        return print({'ActiveState': n[cle], 'LoadState': n['unite'] if cle == 'kubelet' else
                      'loaded' if n.get('paquets') else 'not-found'}[ARGS[2]])
    if ARGS[0] in ('is-active', 'is-enabled'):
        return sys.exit(0 if n['kubelet'] == n['containerd'] == 'active' else 3)
    inconnu()


def crictl():
    etat = lire()
    n, op = etat['noeuds'][N], ARGS[4:]
    if op in (['pods', '-q', '--state', 'ready'], ['ps', '-q']):
        ids = ['a'] * n['pods']
    elif op in (['ps', '-aq', '--state', 'exited'], ['pods', '-q', '--state', 'notready']):
        ids = ['reste'] * n['restes']
    elif op in (['pods', '-q'], ['ps', '-aq']):
        ids = ['a'] * (n['pods'] + n['restes'])
    elif op == ['ps', '-q', '--name', '^etcd$']:
        ids = ['etcd']
    elif op[:2] == ['exec', 'etcd']:
        return print(json.dumps([{'Status': {'version': etat.get('etcd', '3.7.0')}}]))
    elif op == ['rm', 'reste']:
        return None
    elif op == ['rmp', 'reste']:
        noter('retire-reste')
        n['restes'] = 0
        return ecrire(etat)
    else:
        inconnu()
    lister(ids)


def options(args):
    """Sépare les options globales de kubectl, le namespace et le reste."""
    reste, ns, i = [], '', 0
    while i < len(args):
        a = args[i]
        if a == '-n' and 'exec' not in reste:
            ns, i = args[i + 1], i + 2
            continue
        if not a.startswith(('--kubeconfig', '--cache-dir', '--request-timeout')):
            reste.append(a)
        i += 1
    return ns, reste


def objets(etat):
    pods = [{'metadata': {'name': f'{n}-{i}', 'namespace': 'kube-system',
                          'ownerReferences': [{'kind': 'ReplicaSet' if i > 4 and not etat['zero'] else 'DaemonSet'}]},
             'spec': {'nodeName': n}, 'status': {'phase': 'Running', 'podIP': '192.168.0.1', 'containerStatuses': [{'ready': True}]}}
            for n, v in etat['noeuds'].items() if v['pret'] for i in range(v['pods'])]
    noeuds = [{'metadata': {'name': n}, 'spec': {}, 'status': {
        'nodeInfo': {'kubeletVersion': 'v1.37.4'}, 'conditions': [{'type': 'Ready', 'status': 'True'}],
        'addresses': [{'type': 'InternalIP', 'address': IPS[n]}]}} for n, v in etat['noeuds'].items() if v['pret']]
    return pods, noeuds


def kubectl():
    ns, a = options(ARGS)
    etat = lire()
    if etat.get('panne_api') or not (R / 'kube-1/etc/kubernetes/admin.conf').exists():
        sys.exit('API absente')
    pods, noeuds = objets(etat)
    ligne = ' '.join(a)
    liste = lambda items: print(json.dumps({'items': items}))
    change = lambda *quoi: noter('mutation', *quoi)
    app = etat['app']
    if ligne == 'get pv --no-headers':
        print(etat['pv'], end='')
    elif ligne == 'get pvc -A --no-headers':
        print(etat['pvc'], end='')
    elif ligne == 'get secrets -A --show-labels --no-headers':
        print('kube-system   ' + (etat['cle'] or 'autre') + '   Opaque   1   3d   <none>')
    elif ligne.startswith('get nodes -o jsonpath'):
        print(''.join(f'@NOM {IPS[n["metadata"]["name"]]} {n["metadata"]["name"]}\n' for n in noeuds), end='')
    elif ligne == 'get nodes -o json':
        liste(noeuds)
    elif a[:2] == ['get', 'node'] and 'hostname' in ligne:
        print(a[2], end='')
    elif ligne == 'get crd applications.argoproj.io --ignore-not-found -o name':
        print('crd/applications.argoproj.io' if etat['argocd'] else '', end='')
    elif a[0] == 'scale':
        etat['zero'] = etat['zero'] or 'coredns' in a
        change(ligne)
    elif ligne == 'get pods -o name' and ns == 'argocd':
        print('pod/argocd-server')
    elif ligne == 'get applications.argoproj.io -o name':
        lister(['application.argoproj.io/kube-infra'] if app else [])
    elif a[0] == 'patch' and a[1].startswith('application'):
        change(ligne)
    elif a[0] == 'delete' and a[1].startswith('application'):
        assert '--cascade=orphan' in a
        etat['app'] = None
        change(ligne)
    elif ligne in ('get applications.argoproj.io,applicationsets.argoproj.io -A -o json', 'get applications.argoproj.io -A -o json'):
        liste([app] if app else [])
    elif ligne == 'get application kube-infra -o json':
        print(json.dumps(app))
    elif ligne == 'get application kube-infra -o jsonpath={.status.sync.status}':
        print(app['status']['sync']['status'], end='')
    elif ligne == 'get deployments,statefulsets -A -o json':
        liste([{'kind': 'Deployment', 'metadata': {'namespace': s, 'name': m}} for s, m in (('whoami', 'whoami'), ('kube-system', 'coredns'))])
    elif ligne == 'get daemonsets -A -o json':
        liste([{'metadata': {'namespace': 'kube-system', 'name': m}} for m in ('calico-node', 'kube-proxy')])
    elif a[0] in ('cordon', 'drain'):
        change(ligne)
    elif a[:2] == ['patch', 'daemonset']:
        exclus = json.loads(a[-1])['spec']['template']['spec']['affinity']['nodeAffinity'][
            'requiredDuringSchedulingIgnoredDuringExecution']['nodeSelectorTerms'][0]['matchExpressions'][0]['values']
        for n in exclus:
            garde = 4 if n == 'kube-1' else 0
            if etat['noeuds'][n]['pret']:
                etat['noeuds'][n]['pods'] = garde
                for p in sorted((R / n / 'var/lib/kubelet/pods').iterdir())[garde:]:
                    p.rmdir()
        change(ligne[:40], exclus)
    elif a[:2] == ['get', 'pods'] and '--field-selector' in a:
        lister(['pod/' + p['metadata']['name'] for p in pods if 'spec.nodeName=' + p['spec']['nodeName'] in a])
    elif ligne == 'get pods -A -o json' or (ligne == 'get pods -o json' and ns == 'sec65-test'):
        if etat.get('local'):
            pods.append({'metadata': {'name': 'web-0', 'namespace': 'demo', 'ownerReferences': [{'kind': 'StatefulSet'}]}, 'spec': {
                'nodeName': 'kube-2', 'containers': [{'env': [{'name': 'MDP', 'value': etat['motdepasse']}]}],
                'volumes': [{'name': 'd', 'hostPath': {'path': '/srv/donnees'}}, {'name': 'tmp', 'emptyDir': {}}]},
                'status': {'phase': 'Running', 'containerStatuses': [{'ready': True}]}})
        liste(pods if ns != 'sec65-test' else [p for p in pods if p['metadata']['name'].endswith('-0')])
    elif a[:2] == ['get', 'secrets'] and 'type=bootstrap.kubernetes.io/token' in a:
        lister(['secret/' + s for s in etat['jetons']])
    elif a[0] == 'delete' and a[1].startswith('secret/bootstrap-token-'):
        etat['jetons'].remove(a[1].removeprefix('secret/'))
        change('delete bootstrap-token')
    elif a[:2] == ['apply', '--server-side'] or ligne == 'apply -f -':
        entree = sys.stdin.read() if a[-1] == '-' else ''
        if '-k' in a:
            etat['argocd'] = True
        if 'kind: Application' in entree:
            import yaml
            etat['app'] = yaml.safe_load(entree) | {'operation': None, 'status': {'sync': {'status': 'OutOfSync'}, 'health': {'status': 'Missing'}}}
        change('apply', ligne[-60:])
    elif a[0] == 'delete' and ligne.startswith('delete namespace sec65-test'):
        change(ligne)
    elif a[:2] == ['get', 'namespace'] or a[:2] == ['get', 'namespace/whoami']:
        pass
    elif a[0] in ('wait', 'rollout') or a[0] == 'exec':
        pass
    elif a[:3] == ['get', 'service', 'argocd-server'] or a[:3] == ['get', 'service', 'headlamp']:
        print('10.96.0.9', end='')
    elif ligne == 'get secret argocd-initial-admin-secret -o json':
        print(json.dumps({'data': {'password': base64.b64encode(etat['motdepasse'].encode()).decode()}}))
    elif ligne == 'get secret argocd-secret -o json':
        print(json.dumps({'data': {'tls.crt': base64.b64encode(b'certificat').decode()}}))
    elif '--dry-run=server' in a:
        assert '--force-conflicts=false' in a
        sys.stdin.read()
    elif ligne.startswith('get configmap kubeadm-config'):
        print('apiVersion: kubeadm.k8s.io/v1beta4\nkind: ClusterConfiguration')
    else:
        inconnu()
    ecrire(etat)


def curl():
    url = next(a for a in ARGS if a.startswith('http'))
    etat = lire()
    if '/api/v1' in url:  # Aucun appel Argo CD sans vérifier son certificat.
        assert Path(ARGS[ARGS.index('--cacert') + 1]).read_text().strip() == 'certificat' and not {'-k', '-skf'} & set(ARGS)
        assert url.startswith('https://argocd-server.argocd.svc/') and 'argocd-server.argocd.svc:443:10.96.0.9:443' in ARGS
    if 'codeload' in url:
        if etat['publie'] is False or not url.endswith(etat['sha']):
            sys.exit(22)
        if '-fsSIL' not in ARGS:
            sys.stdout.buffer.write((R / 'code.tar.gz').read_bytes())
    elif url.endswith('/session'):
        assert json.loads(Path('login').read_text())['password'] == etat['motdepasse']
        print(json.dumps({'token': etat['session']}))
    elif '/manifests?revision=' in url:
        assert etat['session'] in Path('entete').read_text()
        print(json.dumps({'manifests': [json.dumps({'apiVersion': 'v1', 'kind': 'Namespace', 'metadata': {'name': 'whoami'}})]}))
    elif url.endswith('/sync'):
        assert '"prune":false' in ' '.join(ARGS)
        noter('mutation', 'sync')
        etat['app']['status'] = {'sync': {'status': 'Synced', 'revision': etat['sha']}, 'health': {'status': 'Healthy'},
                                 'operationState': {'phase': 'Succeeded'}}
        ecrire(etat)
    elif not ('whoami.' in url or url.endswith(':4466/')):
        inconnu()


def venv():
    assert ARGS[:2] == ['-m', 'venv'], ARGS
    (Path(ARGS[2]) / 'bin').mkdir(parents=True)
    for outil in ('pip', 'ansible', 'ansible-playbook'):
        (Path(ARGS[2]) / 'bin' / outil).symlink_to('/mnt/bin/' + outil)


def ansible():
    if '--syntax-check' in ARGS:
        return
    etat = lire()
    n = etat['noeuds'][N]
    tag, limite = ARGS[ARGS.index('--tags') + 1], ARGS[ARGS.index('--limit') + 1]
    assert limite == N and Path(ARGS[0]).read_text()
    extra = {}
    for i, a in enumerate(ARGS):
        if a == '-e':
            v = ARGS[i + 1]
            extra |= json.loads(Path(v[1:]).read_text()) if v[0] == '@' else dict([v.split('=', 1)])
    plan, recus = extra.get('sec65_old_lab'), extra.get('sec65_worker_receipts', {})
    etatdir, journal, nu = Path('/var/lib/kube-sec65'), Path('/var/lib/kube-sec65/teardown.log'), Path('/var/lib/kube-sec65/wipe.log')
    vrai = runpy.run_path('ansible/roles/common/files/rebuild-teardown.py') if plan else {}
    entetes = ['BEGIN %s %s\n' % (vrai['digest'](p), N) for p in vrai['lineage'](plan)] if plan else ['']
    entete = entetes[0]

    def signature(noeud, sorte):
        """Un reçu vaut pour un nœud, une étape et ce plan exact, comme la vraie signature."""
        return base64.b64encode(hashlib.sha512((noeud + sorte + entete[:70]).encode()).digest()).decode()

    marqueurs = [c for c in CP + WORKER if (Path('/') / c).exists()]
    faute = etat['faute'] if etat['faute'] and etat['faute'][:2] == [N, tag] else None

    def fin(change, texte=''):
        noter('phase', tag, change)
        ecrire(etat)
        print(f'{texte}\nPLAY RECAP ***\n{N}                     : ok=9    changed={change}    unreachable=0    failed=0')
        sys.exit(0)

    def exiger(ok, message):
        if not ok:
            print(f'SEC65 REFUS : {message}\n{N}                     : ok=1    changed=0    unreachable=0    failed=1')
            sys.exit(2)

    if faute and faute[2] == 'avant':  # Échec net avant toute action.
        etat['faute'] = None
        ecrire(etat)
        exiger(False, 'panne simulée')
    if faute and faute[2] == 'coupure':  # Session coupée au milieu : le journal reste ouvert.
        etat['faute'] = None
        ecrire(etat)
        if tag.startswith('teardown'):
            journal.write_text(entete + 'STOP_KUBELET\n')
        if tag == 'wipe-node':
            nu.write_text(entete + 'STOP_CONTAINERD\n')
            n['containerd'] = 'inactive'
        if tag == 'prepare':  # Kubelet démasqué, puis plus rien.
            n['unite'] = 'loaded'
        ecrire(etat)
        os.kill(etat['pid_session'], signal.SIGKILL)
        sys.exit(1)
    def termine(fichier):
        return fichier.exists() and fichier.read_text().startswith(tuple(entetes)) and fichier.read_text().endswith('\nCOMPLETE\n')

    fini = termine(journal)
    if plan and tag not in ('archive-campaign', 'enable-forwarding', 'control-plane', 'join-token', 'worker'):
        exiger(plan['not_before'] <= time.time() + etat.get('decalage', 0) < plan['not_after'], 'hors fenêtre SEC-65')
        exiger(plan['nodes'][N]['boot'] == Path('/proc/sys/kernel/random/boot_id').read_text().strip(), 'VM, boot ou support différent')
        exiger(all(recu == signature(*(('kube-1', 'donnees') if de == 'kube-1-donnees' else (de, 'demonte')))
                   for de, recu in recus.items()), 'signature invalide')
    avant = {'kube-2': [], 'kube-3': ['kube-2'], 'kube-1': ['kube-2', 'kube-3']}[N]
    if tag == 'efs':  # La vraie phase est jouée par efs_role.py.
        exiger(not extra, 'EFS ne dépend d\'aucune campagne')
        premier = not n.get('efs')
        n['efs'] = True
        fin(4 if premier else 0)
    if tag == 'enable-forwarding':
        exiger(not marqueurs, 'cluster présent')
        premier = not n.get('routage')
        n['routage'] = True
        fin(int(premier))
    if tag == 'prepare':
        exiger(not marqueurs and n.get('routage'), 'cluster présent ou routage absent')
        if etatdir.exists():
            exiger(fini and set(IPS) <= set(recus) and (not nu.exists() or termine(nu)), 'preuve manquante')
            exiger(n['kubelet'] == 'inactive' or 'renews' in plan, 'kubelet inattendu avant préparation')
        premier = n['unite'] != 'loaded' or not n.get('prepare') or n['kubelet'] != 'inactive'
        n |= {'unite': 'loaded', 'containerd': 'active', 'kubelet': 'inactive', 'paquets': True, 'prepare': True}
        fin(5 if premier else 0)
    if tag == 'control-plane':
        if not marqueurs:
            exiger(n['unite'] == 'loaded' and n.get('prepare'), 'non préparé')
            etat |= {'argocd': False, 'app': None, 'jetons': [], 'zero': False, 'pv': '', 'pvc': '', 'cle': ''}
            installer(N, etat)
            fin(4)
        fin(1 if etat.get('derive') else 0)
    if tag == 'join-token':
        exiger(not Path('/run/kube-sec65.token').exists(), 'jeton précédent présent')
        Path('/run/kube-sec65.token').write_text(etat['jeton'] + '\n')
        Path('/run/kube-sec65.token').chmod(0o600)
        etat['jetons'].append('bootstrap-token-' + etat['jeton'][:6])
        fin(1, etat['jeton'] if etat.get('bavard') else '')
    if tag == 'worker':
        if marqueurs:
            exiger('kube_discovery_ca_hash' not in extra, 'join inattendu')
            fin(0)
        jeton = Path('/run/kube-sec65.token')
        exiger(n['unite'] == 'loaded' and n.get('prepare') and jeton.read_text().strip() == etat['jeton'] and jeton.stat().st_mode & 0o777 == 0o600
               and extra['kube_discovery_ca_hash'] == 'sha256:' + etat['empreinte_ca'], 'jeton ou CA non conforme')
        jeton.unlink()
        installer(N, etat)
        fin(5)
    exiger(plan and plan['nodes'][N]['private_ip'] == IPS[N], 'plan absent')
    recu = 'SEC65_RECEIPT:' + signature(N, 'donnees' if tag == 'verify-data-control-plane' else 'demonte')
    if tag == 'archive-campaign':
        exiger(fini and marqueurs, 'campagne non terminée')
        cible = etatdir / 'archive' / plan['run_id']
        cible.mkdir(parents=True)
        for f in (etatdir / 'attest.key', nu, journal):
            if f.exists():
                f.rename(cible / f.name)
        fin(1)
    if tag in ('verify-data-control-plane', 'preflight-teardown-control-plane'):
        exiger(not journal.exists() and n['pods'] == 4 and n['restes'] == 0, 'kube-1 non libéré')
        fin(0, recu if tag.startswith('verify') else '')
    if tag in ('teardown-worker', 'teardown-control-plane'):
        exiger(not journal.exists() and set(avant) <= set(recus) and marqueurs, 'preuve manquante ou journal présent')
        exiger((etatdir / 'attest.key').exists() and n['restes'] == 0 and n['pods'] == (4 if N == 'kube-1' else 0), 'non libéré')
        exiger(N == 'kube-1' or 'kube-1-donnees' in recus, 'preuve manquante : kube-1-donnees')
        journal.write_text(entete + 'COMPLETE\n')
        vider(N, etat)
        fin(1, 'SEC65_TEARDOWN_COMPLETE')
    if tag.startswith('verify-teardown-'):
        exiger(fini and (n['unite'] == 'masked' or nu.exists() or n['unite'] == 'loaded' and 'renews' in plan), 'démontage non terminé')
        fin(0, recu)
    if tag == 'wipe-node':
        exiger(fini and set(IPS) <= set(recus) and n['unite'] == 'masked' and not termine(nu), 'démontage non prouvé')
        nu.write_text((nu.read_text() + 'RESUME\n' if nu.exists() else entete) + 'COMPLETE\n')
        n |= {'unite': 'not-found', 'containerd': 'inactive', 'paquets': False}
        fin(1, 'SEC65_NODE_WIPED')
    inconnu()


def bash():
    """Le script d'étape : applique les pannes de session, puis laisse le vrai bash l'exécuter."""
    if len(ARGS) == 1 and ARGS[0].startswith('/tmp/cluster.'):
        etat = lire()
        fonction = Path(ARGS[0]).read_text().rstrip().split('\n')[-1].split()[0]
        noter('etape', fonction)
        etat['pid_session'] = os.getppid()
        if etat['faute'] and etat['faute'][:2] == [N, fonction]:
            sorte, etat['faute'] = etat['faute'][2], None
            ecrire(etat)
            if sorte == 'coupure':
                os.kill(os.getppid(), signal.SIGKILL)
            sys.exit(1)
        ecrire(etat)
    os.execv('/usr/bin/bash', ['bash', *ARGS])


def divers():
    n = lire()['noeuds'].get(N, {})
    if NOM == 'hostname':
        print(lire().get('hote') or 'ip-' + IPS[N].replace('.', '-'))
    elif NOM == 'ss':
        ports = {'kube-1': (6443, 2379, 2380, 10250)}.get(N, (10250,)) if n['kubelet'] == 'active' else ()
        print('\n'.join(f'LISTEN 0 4096 *:{p} *:*' for p in (22, *ports)))
    elif NOM == 'ctr':
        if n.get('panne_cri'):
            sys.exit('ctr: connexion refusée')
        print('x\n' * n['pods'], end='')
    elif NOM == 'date':
        assert ARGS == ['+%s'], ARGS
        print(int(time.time()) + lire().get('decalage', 0))
    elif NOM == 'rpm':
        noms = ['kubeadm', 'kubelet', 'kubectl', 'cri-tools', 'kubernetes-cni', 'containerd', 'runc'] if n.get('paquets') else []
        if ARGS[0] == '-qa':
            return lister(['bash', *noms])
        assert ARGS == ['-e', '--test', *noms], ARGS  # Jamais un vrai retrait.
        if n.get('dependant'):
            sys.exit('error: Failed dependencies:\n\tcontainerd is needed by (installed) docker-25.0.8-1.aarch64')
    elif NOM == 'findmnt':
        print('259:1' if 'MAJ:MIN' in ARGS else '/mnt/efs')
    elif NOM == 'pgrep':
        if ARGS[0] == '-x':
            sys.exit(0 if n.get('shim') else 1)
        sys.exit(0 if lire().get('occupe') else 1)
    elif NOM == 'sleep':
        pass  # Les attentes de cluster-noeud.sh ne servent à rien ici.
    elif NOM == 'pip':
        assert '--require-hashes' in ARGS
    elif NOM == 'ansible':  # Réponses relevées avec ansible-core 2.22.1. Sans hôte trouvé, il rend 0 lui aussi.
        assert ARGS == [N, '-m', 'ping'] and Path(os.environ['ANSIBLE_CONFIG']).is_file(), ARGS
        print({'pong': N + ' | SUCCESS => {\n    "changed": false,\n    "ping": "pong"\n}',
               'aucun': '[WARNING]: No hosts matched, nothing to do'}[lire().get('ping', 'pong')])
    elif NOM == 'kubeadm':
        if ARGS[:2] == ['kubeconfig', 'user']:
            assert '--validity-period' in ARGS
            print(f'server: https://10.0.0.98:6443\nclient-key-data: {lire()["motdepasse"]}')
        elif n.get('paquets'):  # Sinon rien : ce double reste dans le PATH quand kubeadm n'est pas installé.
            print('v1.37.4')


if __name__ == '__main__':
    if NOM in ('crictl', 'kubectl', 'curl', 'ansible-playbook'):
        verrou()
    {'aws': aws, 'sudo': sudo, 'systemctl': systemctl, 'crictl': crictl, 'kubectl': kubectl, 'curl': curl, 'bash': bash,
     'python3.13': venv, 'ansible-playbook': ansible}.get(NOM, divers)()
