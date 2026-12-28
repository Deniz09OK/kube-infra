#!/usr/bin/env python3
"""Exécute scripts/cluster.py de bout en bout contre trois fausses VM (cluster_vm.py), sans réseau ni AWS."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from zoneinfo import ZoneInfo

ICI = Path(__file__).resolve().parent
RACINE = ICI.parents[1]
NOEUDS = ('kube-1', 'kube-2', 'kube-3')
OUTILS = ('aws', 'session-manager-plugin', 'sudo', 'systemctl', 'crictl', 'kubectl', 'curl', 'bash', 'python3.13', 'ansible', 'ansible-playbook',
          'hostname', 'ss', 'ctr', 'findmnt', 'pgrep', 'pip', 'kubeadm', 'sleep', 'date', 'rpm')
JETON, SECRET, SESSION = 'abcdef.0123456789abcdef', 'motdepasse-tres-secret', 'session-argocd-secrete'
OUI = ('--confirmer', 'kube-securepods')
NOUVELLE = ('--confirmer', 'kube-securepods:nouvelle-fenetre')
DEMONTAGE = ['verify-data-control-plane', 'preflight-teardown-control-plane', 'teardown-worker', 'verify-teardown-worker',
             'teardown-worker', 'verify-teardown-worker', 'teardown-control-plane', 'verify-teardown-control-plane']
PREPARATION = ['enable-forwarding', 'prepare', 'prepare'] * 3
CONSTRUCTION = ['control-plane', 'join-token', 'worker', 'join-token', 'worker']
RECETTE = ['efs', 'efs', 'efs', 'control-plane', 'worker', 'worker']
PREUVES = ['verify-teardown-worker', 'verify-teardown-worker', 'verify-teardown-control-plane']


def sh(*args, **options):
    return subprocess.run(args, check=True, capture_output=True, **options).stdout


def modele(base):
    """Dépôt Git propre au SHA testé, archive « publiée » et CA, communs à tous les scénarios."""
    depot = base / 'depot'
    shutil.copytree(RACINE, depot, ignore=shutil.ignore_patterns('.git', '.cluster', '__pycache__'))
    env = dict(os.environ, GIT_AUTHOR_NAME='t', GIT_AUTHOR_EMAIL='t@t', GIT_COMMITTER_NAME='t', GIT_COMMITTER_EMAIL='t@t')
    for args in (('init', '-q'), ('add', '-A'), ('commit', '-q', '-m', 'essai')):
        sh('git', '-C', str(depot), *args, env=env)
    sha = sh('git', '-C', str(depot), 'rev-parse', 'HEAD').decode().strip()
    (base / 'code.tar.gz').write_bytes(sh('git', '-C', str(depot), 'archive', '--format=tar.gz', '--prefix=kube-infra/', sha))
    sh('openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-subj', '/CN=kubernetes', '-keyout', str(base / 'ca.key'),
       '-out', str(base / 'ca.crt'))
    cle = sh('openssl', 'x509', '-in', str(base / 'ca.crt'), '-noout', '-pubkey')
    der = sh('openssl', 'pkey', '-pubin', '-outform', 'DER', input=cle)
    return sha, sh('openssl', 'dgst', '-sha256', '-r', input=der).decode()[:64]


class Labo:
    def __init__(self, base, nom, sha, empreinte, cluster=True, campagne=False):
        self.nom, self.d = nom, base / nom
        self.d.mkdir()
        self.depot = self.d / 'depot'
        shutil.copytree(base / 'depot', self.depot, symlinks=True)
        for f in ('code.tar.gz', 'ca.crt'):
            shutil.copy(base / f, self.d / f)
        (self.d / 'bin').mkdir()
        for outil in OUTILS:
            p = self.d / 'bin' / outil
            p.write_text('#!/usr/bin/python3\n' + (ICI / 'cluster_vm.py').read_text().split('\n', 1)[1])
            p.chmod(0o755)
        spec = importlib.util.spec_from_file_location('vm_' + nom.replace('-', '_'), ICI / 'cluster_vm.py')
        self.vm = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.vm)
        self.vm.R = self.d
        etat = {'noeuds': {}, 'zero': False, 'pv': '', 'pvc': '', 'cle': '', 'argocd': cluster, 'app': None, 'jetons': [], 'sha': sha,
                'publie': True, 'motdepasse': SECRET, 'session': SESSION, 'jeton': JETON, 'empreinte_ca': empreinte, 'faute': None}
        for i, n in enumerate(NOEUDS):
            v = self.d / n
            for r in ('etc', 'var/lib', 'run', 'home/ec2-user', 'shm'):
                (v / r).mkdir(parents=True)
            shutil.copytree('/etc/alternatives', v / 'etc/alternatives', symlinks=True)
            (v / 'etc/ssl').mkdir()
            shutil.copy('/etc/ssl/openssl.cnf', v / 'etc/ssl/openssl.cnf')
            for fichier in ('passwd', 'group'):  # ec2-user est ici le seul utilisateur de l'espace de noms.
                (v / 'etc' / fichier).write_text('root:x:0:0::/:/bin/sh\nec2-user:x:0:0::/home/ec2-user:/bin/sh\n' if fichier == 'passwd'
                                                  else 'root:x:0:\nec2-user:x:0:\n')
            (v / 'uuid').write_text(f'EC2A000{i}-0000-0000-0000-000000000000\n')
            (v / 'boot').write_text(f'b000000{i}-0000-0000-0000-000000000000\n')
            etat['noeuds'][n] = {'kubelet': 'inactive', 'unite': 'not-found', 'containerd': 'inactive', 'pods': 0, 'restes': 0, 'pret': False}
            if cluster:
                self.vm.installer(n, etat)
            if campagne:
                self.campagne(v, n)
        if cluster:
            etat['app'] = {'metadata': {'name': 'kube-infra'}, 'spec': {'source': {'targetRevision': 'ancien'}}, 'status': {}}
        self.vm.ecrire(etat)

    def campagne(self, v, n):
        """Campagne précédente terminée, avec le nom de fichier de plan utilisé avant cette commande."""
        plan = {'run_id': 'a0000000-0000-0000-0000-000000000000', 'nodes': {n: {'private_ip': ip} for n, ip in self.vm.IPS.items()}}
        (v / 'home/ec2-user/sec65').mkdir()
        (v / 'home/ec2-user/sec65/plan-sec65.json').write_text(json.dumps({'sec65_old_lab': plan}))
        canon = json.dumps(plan, sort_keys=True, separators=(',', ':')).encode()
        (v / 'var/lib/kube-sec65').mkdir(mode=0o700)
        (v / 'var/lib/kube-sec65/attest.key').write_text('ancienne clé')
        for journal in ('teardown.log', 'wipe.log'):  # Elle avait aussi remis les nœuds à nu.
            (v / 'var/lib/kube-sec65' / journal).write_text(f'BEGIN {self.vm.hashlib.sha256(canon).hexdigest()} {n}\nCOMPLETE\n')

    def restes(self, noeud):
        return [p for d in ('run', 'shm') for p in (self.d / noeud / d).iterdir() if p.name != 'mount']  # Créé par mount.

    def regler(self, **valeurs):
        self.vm.ecrire(self.vm.lire() | valeurs)

    def noeud(self, nom, **valeurs):
        etat = self.vm.lire()
        etat['noeuds'][nom] |= valeurs
        self.vm.ecrire(etat)

    def redemarrer(self, nom, boot):
        """Un kubelet activé par prepare mais sans configuration échoue et se relance en boucle."""
        (self.d / nom / 'boot').write_text(f'c000000{boot}-0000-0000-0000-000000000000\n')
        n = self.vm.lire()['noeuds'][nom]
        if n['unite'] == 'loaded' and n['kubelet'] == 'inactive':
            self.noeud(nom, kubelet='activating')

    def traces(self):
        """Journaux et clés de campagne des trois VM."""
        return {f: f.read_bytes() for n in NOEUDS for f in (self.d / n / 'var/lib/kube-sec65').glob('*') if f.is_file()}

    def lancer(self, *args, rc=0, contient=(), entree=subprocess.DEVNULL):
        env = {'PATH': f'{self.d / "bin"}:{os.environ["PATH"]}', 'FIXTURE': str(self.d), 'HOME': str(self.d), 'USER': 'etudiant',
               'LANG': 'C.UTF-8', 'TERM': 'dumb'}
        fait = subprocess.run([sys.executable, str(self.depot / 'scripts/cluster.py'), *args], env=env, stdin=entree, text=True,
                              capture_output=True, timeout=900)
        sortie = fait.stdout + fait.stderr
        self.exiger(fait.returncode == rc, f'rc={fait.returncode}, attendu {rc}', sortie)
        for texte in contient:
            self.exiger(texte in sortie, f'texte absent : {texte}', sortie)
        journaux = '\n'.join(p.read_text() for p in (self.depot / '.cluster').rglob('*.log'))
        for secret in (JETON, SECRET, SESSION, 'PRIVATE KEY', 'BEGIN CMS'):
            self.exiger(secret not in sortie and secret not in journaux, f'secret visible : {secret}', sortie)
        print(f'{self.nom} : {" ".join(args)} -> rc={rc}', flush=True)
        return sortie

    def exiger(self, ok, message, sortie=''):
        if not ok:
            raise AssertionError(f'{self.nom} : {message}\n{sortie[-6000:]}')

    def appels(self):
        """Phases Ansible jouées et mutations, puis remise à zéro du relevé."""
        f = self.d / 'appels.jsonl'
        lus = [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []
        f.unlink(missing_ok=True)
        self.exiger(not any(s in json.dumps(lus) for s in (JETON, SECRET, SESSION)), 'secret dans un argument')
        return lus

    def phases(self):
        return [a[3] for a in self.appels() if a[2] == 'phase']

    def intact(self):
        """Rien d'autre que la sonde n'a tourné."""
        lus = self.appels()
        self.exiger(all(a[2:] == ['etape', 'sonde'] for a in lus), f'action inattendue : {lus}')

    def attendu(self, *listes, reconstruire=True):
        """Phases jouées depuis le dernier relevé. « reconstruire » commence toujours par EFS sur les trois nœuds."""
        voulu, lu = sum(listes, ['efs'] * 3 if reconstruire else []), self.phases()
        self.exiger(lu == voulu, f'phases {lu}\nattendu {voulu}')


def succes(labo):
    x = labo(campagne=True)
    x.lancer('ping', rc=1, contient=['Ansible absent de kube-1'])
    x.lancer('controle', contient=['démontera ce cluster'])
    x.exiger([a[3] for a in x.appels()] == ['ping_ansible', 'sonde', 'sonde', 'sonde'], 'action inattendue')
    x.lancer('reconstruire', *OUI, contient=['RECETTE RÉUSSIE', 'À DÉMONTER, sans retour possible : kube-1, kube-2, kube-3'])
    x.attendu(['archive-campaign'] * 3, DEMONTAGE, PREPARATION, CONSTRUCTION, RECETTE)
    x.exiger(x.vm.lire()['jetons'] == [], 'jeton non révoqué')
    for n in NOEUDS:
        x.exiger((x.d / n / 'var/lib/kube-sec65/archive/a0000000-0000-0000-0000-000000000000/teardown.log').is_file(), 'archive absente')
        restes = x.restes(n)
        x.exiger(not restes, f'fichiers temporaires restants : {restes}')
    x.lancer('recette', contient=['RECETTE RÉUSSIE'])
    x.attendu(RECETTE, reconstruire=False)
    x.lancer('ping', contient=['kube-1  ping_ansible', 'kube-2  ping_ansible', 'kube-3  ping_ansible', '3 pong sur 3'])
    x.exiger(not any(x.restes(n) for n in NOEUDS), 'ping laisse des fichiers temporaires')
    x.regler(ping='aucun')
    x.lancer('ping', rc=1, contient=['kube-1, ping Ansible : réponse incomplète'])
    x.appels()
    x.lancer('kubeconfig', contient=['0600', 'https://63.188.247.207:6443'])
    f = x.d / '.kube/kube-securepods.conf'
    x.exiger(f.stat().st_mode & 0o777 == 0o600 and 'server: https://63.188.247.207:6443' in f.read_text() and SECRET in f.read_text(),
             'kubeconfig non conforme')
    x.lancer('kubeconfig', '--fichier', str(x.depot / 'k.conf'), rc=1, contient=['hors du dépôt'])
    x.regler(derive=True)
    x.lancer('recette', rc=1, contient=['1 changement(s) au second passage'])


def remise_a_nu(labo):
    x = labo(campagne=True)
    x.lancer('reconstruire', '--remise-a-nu', *OUI, contient=['Remise à nu : kube-1, kube-2, kube-3', 'RECETTE RÉUSSIE'])
    x.attendu(['archive-campaign'] * 3, DEMONTAGE, ['wipe-node'] * 3, PREPARATION, CONSTRUCTION, RECETTE)


def vierge(labo):
    x = labo(cluster=False)
    x.lancer('controle', contient=['aucun cluster constaté'])
    x.lancer('reconstruire', '--remise-a-nu', *OUI, rc=1, contient=['exige un démontage prouvé'])
    x.intact()
    x.regler(faute=['kube-3', 'worker', 'avant'])
    x.lancer('reconstruire', *OUI, rc=1, contient=['À DÉMONTER, sans retour possible : rien', 'panne simulée'])
    x.attendu(PREPARATION, CONSTRUCTION[:-1])
    x.lancer('reconstruire', *OUI, rc=1, contient=['--reprendre'])
    x.intact()
    x.lancer('reconstruire', '--reprendre', *OUI, contient=['RECETTE RÉUSSIE'])
    x.attendu(['enable-forwarding', 'prepare', 'prepare', 'control-plane', 'join-token', 'worker'], RECETTE)


def refus(labo):
    x = labo()
    x.lancer('reconstruire', rc=1, contient=['Confirmation absente'])
    x.lancer('reconstruire', '--confirmer', 'autre', rc=1, contient=['Confirmation incorrecte'])
    x.lancer('reconstruire', '--reprendre', *OUI, rc=1, contient=['Aucune reconstruction commencée'])
    for reglage, message in ((dict(pv='pv-efs 8Gi RWX\n'), 'pv/pv-efs'), (dict(pvc='app mysql Bound\n'), 'pvc/app/mysql'),
                             (dict(cle='sealed-secrets-keyx7k2p'), 'sealed-secrets-key/kube-system/sealed-secrets-keyx7k2p'),
                             (dict(publie=False), 'le publier d\'abord'), (dict(occupe=True), 'déjà en cours')):
        avant = x.vm.lire()
        x.regler(**reglage)
        x.lancer('reconstruire', *OUI, rc=1, contient=[message])
        x.vm.ecrire(avant)
    # Une panne n'est jamais lue comme un état vide.
    x.regler(panne_api=True)
    x.lancer('controle', rc=1, contient=['kube-1, sonde : rc='])
    x.regler(panne_api=False)
    x.noeud('kube-2', panne_cri=True)
    x.lancer('controle', rc=1, contient=['kube-2, sonde : rc='])
    x.noeud('kube-2', panne_cri=False, containerd='failed')
    x.lancer('controle', rc=1, contient=['kube-2 : état partiel', 'conteneurs non lus'])
    x.noeud('kube-2', containerd='active')
    # Remise à nu impossible : dit par controle, avant tout démontage.
    x.noeud('kube-1', dependant=True)
    x.regler(local=True)
    x.lancer('controle', contient=['--remise-a-nu serait refusée : kube-1', 'docker-25.0.8', 'demo/web-0 hostPath /srv/donnees',
                                   'demo/web-0 emptyDir tmp'])
    for commande in (('controle',), ('reconstruire', *OUI)):
        x.lancer(*commande, '--remise-a-nu', rc=1, contient=['Remise à nu impossible : kube-1', 'docker-25.0.8'])
    x.noeud('kube-1', dependant=False)
    x.regler(local=False)
    x.intact()
    x.regler(hote='ip-10-9-9-9')
    x.lancer('reconstruire', *OUI, rc=70, contient=['mauvais hôte', 'rien n\'a été exécuté'])
    x.regler(hote=None)
    (x.depot / 'README.md').write_text('modifié')
    x.lancer('reconstruire', *OUI, rc=1, contient=['modifications non commitées'])
    sh('git', '-C', str(x.depot), 'checkout', '-q', 'README.md')
    marqueur = x.d / 'kube-2/etc/kubernetes/kubelet.conf'
    marqueur.unlink()
    x.lancer('reconstruire', *OUI, rc=1, contient=['kube-2 : état partiel', 'Aucun nettoyage automatique'])
    x.intact()
    (x.d / 'kube-2/etc/kubernetes').rename(x.d / 'ailleurs')
    etat = x.vm.lire()
    x.vm.vider('kube-2', etat)
    x.vm.ecrire(etat)
    x.lancer('reconstruire', *OUI, rc=1, contient=['Une partie seulement des nœuds'])
    x.intact()


def reprise_demontage(labo):
    """Échec net avant une action, puis reprise ; perte acceptée transmise dans le plan."""
    x = labo()
    perte = ('--accepter-perte', 'pv/pv-efs')
    x.regler(pv='pv-efs 8Gi RWX\n', faute=['kube-3', 'teardown-worker', 'avant'])
    x.lancer('reconstruire', *perte, *OUI, rc=1, contient=['panne simulée'])
    x.attendu(DEMONTAGE[:4])
    x.lancer('reconstruire', *OUI, rc=1, contient=['pv/pv-efs'])
    x.lancer('controle', '--reprendre', *perte, contient=['continuera la reconstruction'])
    x.intact()
    x.lancer('reconstruire', '--reprendre', *perte, *OUI, contient=['À DÉMONTER, sans retour possible : kube-1, kube-3', 'RECETTE RÉUSSIE'])
    # Le reçu de kube-2 n'était que sur le poste : le contrôle de kube-2 le redonne.
    x.attendu(['verify-teardown-worker'], DEMONTAGE[:2], DEMONTAGE[4:], PREPARATION, CONSTRUCTION, RECETTE)


def coupure_demontage(labo):
    """Session perdue pendant un effacement : code 70, puis plus rien d'automatique."""
    x = labo()
    x.regler(faute=['kube-2', 'teardown-worker', 'coupure'])
    x.lancer('reconstruire', *OUI, rc=70, contient=['RÉSULTAT INCONNU', 'Ne pas relancer à l\'aveugle'])
    x.appels()
    for option in ((), ('--reprendre',)):
        x.lancer('reconstruire', *option, *OUI, rc=1, contient=['kube-2 : démontage interrompu', 'docs/SEC-65-cutover.md'])
    x.regler(decalage=4000)  # Une nouvelle fenêtre n'ouvre pas ce cas.
    x.lancer('reconstruire', '--reprendre', *NOUVELLE, rc=1, contient=['kube-2 : démontage interrompu'])
    x.intact()
    # Cas B du runbook : rien n'était effacé, le responsable met le journal de côté et la campagne repart de zéro.
    journal = x.d / 'kube-2/var/lib/kube-sec65/teardown.log'
    journal.rename(journal.with_name('teardown.log.abandonne-20261228T200000Z'))
    x.lancer('controle', contient=['démontera ce cluster'])
    x.intact()


def reprises_construction(labo):
    """Coupures successives à la préparation, au transfert du jeton puis dans Argo CD."""
    x = labo()
    x.regler(faute=['kube-3', 'prepare', 'coupure'])
    x.lancer('reconstruire', *OUI, rc=70)
    x.attendu(DEMONTAGE, PREPARATION[:4])
    x.regler(faute=['kube-2', 'deposer_jeton', 'coupure'])
    x.lancer('reconstruire', '--reprendre', *OUI, rc=70)
    x.attendu(PREPARATION, CONSTRUCTION[:2])
    x.exiger(x.restes('kube-2') and not x.restes('kube-1'), 'transfert interrompu attendu')
    x.regler(faute=['kube-1', 'argocd_synchroniser', 'coupure'], bavard=True)  # join-token affiche le jeton : il doit être masqué.
    x.lancer('reconstruire', '--reprendre', *OUI, rc=70)
    x.attendu(PREPARATION[:6], CONSTRUCTION)  # kube-1 est déjà construit.
    for reste in ('run/kube-sec65-gitops.a1B2c3', 'shm/kube-sec65-ansible.a1B2c3'):  # Laissés par un arrêt brutal.
        (x.d / 'kube-1' / reste).mkdir(mode=0o700)
        (x.d / 'kube-1' / reste / 'contenu').write_text(SESSION)
    inconnu = x.d / 'kube-1/run/kube-sec65-autre'
    inconnu.write_text('')
    x.lancer('reconstruire', '--reprendre', *OUI, rc=1, contient=['À examiner à la main : /run/kube-sec65-autre'])
    x.appels()
    inconnu.unlink()
    x.lancer('reconstruire', '--reprendre', *OUI, contient=['À DÉMONTER, sans retour possible : rien', 'RECETTE RÉUSSIE'])
    x.attendu(['control-plane'], RECETTE)


def fenetre(labo):
    """Trois nœuds démontés, puis fenêtre passée et VM redémarrée : même campagne, nouvelle heure, confirmation propre."""
    x = labo()
    x.regler(faute=['kube-2', 'prepare', 'avant'])
    x.lancer('reconstruire', *OUI, rc=1)
    x.appels()
    traces = x.traces()
    x.redemarrer('kube-2', 1)
    x.regler(decalage=4000)
    x.lancer('controle', '--reprendre', contient=['FENÊTRE PASSÉE OU VM REDÉMARRÉE', 'kube-securepods:nouvelle-fenetre'])
    x.lancer('reconstruire', '--reprendre', *OUI, rc=1, contient=['Confirmation incorrecte, attendu : kube-securepods:nouvelle-fenetre'])
    x.lancer('reconstruire', '--reprendre', rc=1, contient=['Confirmation absente'])
    x.lancer('reconstruire', *NOUVELLE, rc=1, contient=['--reprendre'])

    # L'état est constaté : trois journaux terminés ne suffisent pas.
    marqueur = x.d / 'kube-3/etc/kubernetes/kubelet.conf'
    marqueur.parent.mkdir(exist_ok=True)
    marqueur.write_text('x')
    x.lancer('reconstruire', '--reprendre', *NOUVELLE, rc=1, contient=['kube-3 : état partiel', '/etc/kubernetes/kubelet.conf'])
    marqueur.unlink()
    x.noeud('kube-1', pods=1)
    x.lancer('reconstruire', '--reprendre', *NOUVELLE, rc=1, contient=['kube-1 : état partiel', 'conteneurs présents'])
    x.noeud('kube-1', pods=0, containerd='failed')
    x.lancer('reconstruire', '--reprendre', *NOUVELLE, rc=1, contient=['kube-1 : état partiel', 'conteneurs non lus'])
    x.noeud('kube-1', containerd='inactive', shim=True)
    x.lancer('reconstruire', '--reprendre', *NOUVELLE, rc=1, contient=['kube-1 : état partiel', 'conteneurs non lus'])
    x.noeud('kube-1', containerd='active', shim=False)

    # Un nœud d'une autre campagne, ou de la même campagne avec un autre plan.
    journal = x.d / 'kube-3/var/lib/kube-sec65/teardown.log'
    fichier, = (x.d / 'kube-3/home/ec2-user/sec65').glob('plan-*.json')
    vrai = json.loads(fichier.read_text())['sec65_old_lab']
    for autre, message in ((vrai | {'run_id': 'a0000000-0000-0000-0000-000000000000'}, 'campagnes différentes'),
                           (vrai | {'ca_file_sha256': '0' * 64}, 'pas le même plan de campagne')):
        canon = json.dumps(autre, sort_keys=True, separators=(',', ':')).encode()
        fichier.write_text(json.dumps({'sec65_old_lab': autre}))
        journal.write_text(f'BEGIN {x.vm.hashlib.sha256(canon).hexdigest()} kube-3\nCOMPLETE\n')
        x.lancer('reconstruire', '--reprendre', *NOUVELLE, rc=1, contient=[message])
    fichier.write_text(json.dumps({'sec65_old_lab': vrai}))
    journal.write_bytes(traces[journal])
    x.intact()

    # Coupure pendant prepare : kubelet démasqué, préparation non finie. Deuxième redémarrage, deuxième fenêtre.
    x.regler(faute=['kube-3', 'prepare', 'coupure'])
    x.lancer('reconstruire', '--reprendre', *NOUVELLE, rc=70, contient=['nouvelle fenêtre d\'une heure'])
    x.attendu(PREUVES, PREPARATION[:4])
    x.redemarrer('kube-2', 2)
    x.redemarrer('kube-3', 3)
    x.regler(decalage=8000)
    x.lancer('reconstruire', '--reprendre', *NOUVELLE, contient=['À DÉMONTER, sans retour possible : rien', 'RECETTE RÉUSSIE'])
    x.attendu(PREUVES, PREPARATION, CONSTRUCTION, RECETTE)
    x.exiger(x.traces() == traces, 'journal ou clé de campagne modifié')

    # La campagne renouvelée s'archive comme une autre.
    x.regler(faute=['kube-2', 'teardown-worker', 'avant'])
    x.lancer('reconstruire', *OUI, rc=1, contient=['panne simulée'])
    x.attendu(['archive-campaign'] * 3, DEMONTAGE[:2])


def fenetre_joindre(labo):
    """Fenêtre passée alors que kube-1 est reconstruit : les workers, déjà préparés, sont seulement joints."""
    x = labo()
    x.regler(faute=['kube-3', 'worker', 'avant'])
    x.lancer('reconstruire', *OUI, rc=1)
    x.appels()
    x.redemarrer('kube-3', 1)
    x.regler(decalage=4000)
    x.lancer('reconstruire', '--reprendre', *OUI, contient=['À DÉMONTER, sans retour possible : rien', 'RECETTE RÉUSSIE'])
    x.attendu(['control-plane', 'join-token', 'worker'], RECETTE)
    # Cluster reconstruit dont kube-1 a disparu : les workers en service ne sont pas des nœuds démontés.
    etat = x.vm.lire()
    x.vm.vider('kube-1', etat)
    x.vm.ecrire(etat)
    x.lancer('reconstruire', '--reprendre', *NOUVELLE, rc=1, contient=['Nouvelle fenêtre impossible'])
    x.intact()


def fenetre_partielle(labo):
    """kube-2 démonté, kube-3 et kube-1 en service, fenêtre passée et kube-1 redémarré."""
    x = labo()
    x.regler(faute=['kube-3', 'teardown-worker', 'avant'])
    x.lancer('reconstruire', *OUI, rc=1)
    x.appels()
    x.redemarrer('kube-1', 1)
    x.regler(decalage=4000, pv='pv-efs 8Gi RWX\n')
    x.lancer('reconstruire', '--reprendre', *NOUVELLE, rc=1, contient=['Données présentes : pv/pv-efs'])
    x.regler(pv='')
    x.lancer('reconstruire', '--reprendre', *OUI, rc=1, contient=['À DÉMONTER, sans retour possible : kube-1, kube-3', 'nouvelle-fenetre'])
    x.intact()
    x.regler(faute=['kube-1', 'teardown-control-plane', 'avant'])
    x.lancer('reconstruire', '--reprendre', *NOUVELLE, rc=1, contient=['panne simulée'])
    x.attendu(['verify-teardown-worker'], DEMONTAGE[:2], DEMONTAGE[4:6])
    # kube-3 est fini sous le plan renouvelé, kube-2 sous le premier.
    x.regler(decalage=8000)
    x.lancer('reconstruire', '--reprendre', *NOUVELLE, contient=['À DÉMONTER, sans retour possible : kube-1\n', 'RECETTE RÉUSSIE'])
    x.attendu(PREUVES[:2], DEMONTAGE[:2], DEMONTAGE[6:], PREPARATION, CONSTRUCTION, RECETTE)


def remise_a_nu_coupee(labo):
    """Remise à nu coupée dans la fenêtre, puis après : terminée dans la même liste, jamais contournée."""
    x = labo()
    x.regler(faute=['kube-3', 'wipe-node', 'coupure'])
    x.lancer('reconstruire', '--remise-a-nu', *OUI, rc=70)
    x.attendu(DEMONTAGE, ['wipe-node'])
    x.lancer('reconstruire', *OUI, rc=1, contient=['kube-3 : remise à nu interrompue', '--reprendre'])
    x.noeud('kube-3', shim=True)
    x.lancer('reconstruire', '--reprendre', *OUI, rc=1, contient=['kube-3 : état partiel'])
    x.noeud('kube-3', shim=False)
    x.intact()
    x.regler(faute=['kube-1', 'wipe-node', 'coupure'])
    x.lancer('reconstruire', '--reprendre', '--remise-a-nu', *OUI, rc=70, contient=['Remise à nu : kube-1, kube-3 (à terminer)'])
    x.attendu(['wipe-node'])
    x.redemarrer('kube-1', 1)
    x.regler(decalage=4000)
    x.lancer('reconstruire', '--reprendre', *NOUVELLE, contient=['Remise à nu : kube-1 (à terminer)', 'RECETTE RÉUSSIE'])
    x.attendu(PREUVES, ['wipe-node'], PREPARATION, CONSTRUCTION, RECETTE)


def efs(labo):
    """EFS passe avant tout démontage : un refus ou une coupure laisse le cluster en service, sans campagne ouverte."""
    x = labo()
    for sorte, rc, message in (('avant', 1, 'kube-3, phase efs : rc=2'), ('coupure', 70, 'RÉSULTAT INCONNU')):
        x.regler(faute=['kube-3', 'efs', sorte])
        x.lancer('reconstruire', *OUI, rc=rc, contient=[message])
        lus = x.appels()
        x.exiger([a[3] for a in lus if a[2] == 'phase'] == ['efs'] and not any(a[2] == 'mutation' for a in lus), f'action inattendue : {lus}')
        x.exiger(not x.traces(), 'campagne ouverte')
        x.lancer('controle', contient=['démontera ce cluster'])
        x.intact()
    x.lancer('reconstruire', *OUI, contient=['RECETTE RÉUSSIE'])
    x.attendu(DEMONTAGE, PREPARATION, CONSTRUCTION, RECETTE)
    x.noeud('kube-2', efs=False)
    x.lancer('recette', rc=1, contient=['kube-2, efs : 4 changement(s) au second passage'])


def heure():
    import contextlib
    import io
    spec = importlib.util.spec_from_file_location('cluster', RACINE / 'scripts/cluster.py')
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    for h, mn, averti in ((19, 29, False), (19, 31, True), (20, 59, True), (21, 1, False), (9, 0, False)):
        s = io.StringIO()
        with contextlib.redirect_stdout(s):
            m.avertir_heure(datetime(2026, 12, 28, h, mn, tzinfo=ZoneInfo('Europe/Paris')).timestamp())
        assert ('21h00' in s.getvalue()) == averti, (h, mn, s.getvalue())
    print('heure : avertissement seulement dans les 90 min avant 21h00', flush=True)


def main():
    if os.geteuid() == 0:
        sys.exit('Lancer ce test sans être root.')
    heure()
    choix = [s for s in (succes, remise_a_nu, vierge, refus, reprise_demontage, coupure_demontage, reprises_construction, fenetre,
                         fenetre_joindre, fenetre_partielle, remise_a_nu_coupee, efs)
             if not sys.argv[1:] or s.__name__ in sys.argv[1:]]
    with TemporaryDirectory(prefix='cluster-') as nom, ThreadPoolExecutor(4) as pool:
        base = Path(nom)
        sha, empreinte = modele(base)

        def jouer(scenario):
            debut = time.time()
            scenario(lambda **o: Labo(base, scenario.__name__, sha, empreinte, **o))
            print(f'{scenario.__name__} : OK ({time.time() - debut:.0f} s)', flush=True)

        list(pool.map(jouer, choix))
    print(f'{len(choix)} scénarios vérifiés.')


if __name__ == '__main__':
    main()
