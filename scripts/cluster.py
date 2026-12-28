#!/usr/bin/env python3
"""Reconstruit le cluster depuis un poste, avec une seule commande (SEC-12).

  scripts/cluster.py controle        lecture seule : état des trois VM et ce que ferait une reconstruction
  scripts/cluster.py reconstruire    démonte si un cluster existe, puis reconstruit jusqu'à la recette
  scripts/cluster.py recette         contrôle le cluster en service
  scripts/cluster.py ping            lance « ansible <nœud> -m ping » sur chacune des trois VM
  scripts/cluster.py kubeconfig      dépose sur le poste un accès admin nominatif de 24 h

Ce fichier enchaîne les étapes. Le travail est fait sur les VM par ansible/playbooks/site.yml et
scripts/cluster-noeud.sh, dans des sessions SSM interactives. Documentation : README.md.
"""
import argparse
import base64
from dataclasses import dataclass
from datetime import datetime, timedelta
import getpass
import hashlib
import io
import json
import os
from pathlib import Path
import pty
import re
import select
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from zoneinfo import ZoneInfo

RACINE = Path(__file__).resolve().parents[1]
JOURNAUX = RACINE / '.cluster' / 'journaux'
ORDRE = ('kube-2', 'kube-3', 'kube-1')  # Démontage et préparation : le control plane en dernier.
WORKERS = ORDRE[:2]
RENOUVELER = ':nouvelle-fenetre'  # Ajouté au nom du cluster dans la confirmation.
RUNBOOK = 'docs/SEC-65-cutover.md#4-arrêt-réconciliation-et-reprise'
MARQUEURS_CP = {
    '/etc/kubernetes/admin.conf', '/etc/kubernetes/kubelet.conf', '/etc/kubernetes/manifests/kube-apiserver.yaml',
    '/etc/kubernetes/manifests/kube-controller-manager.yaml', '/etc/kubernetes/manifests/kube-scheduler.yaml',
    '/etc/kubernetes/manifests/etcd.yaml', '/etc/kubernetes/pki/ca.crt', '/var/lib/etcd/member', '/var/lib/kubelet/config.yaml'}
MARQUEURS_WORKER = {
    '/etc/kubernetes/kubelet.conf', '/etc/kubernetes/pki/ca.crt', '/var/lib/kubelet/config.yaml',
    '/var/lib/kubelet/kubeadm-flags.env', '/var/lib/kubelet/pki/kubelet-client-current.pem'}
SONDE = ('BOOT', 'EPOCH', 'KUBELET', 'UNITE', 'CONTENEURS', 'RPM', 'DOSSIER', 'CLE', 'JOURNAL', 'NU', 'SONDE')  # Toujours rendues.
# Aucun secret n'est censé sortir des VM ; ce filtre protège les journaux si une commande en affichait un.
SECRETS = (
    (re.compile(r'-----BEGIN ([A-Z ]*PRIVATE KEY|CMS)-----.*?-----END \1-----', re.S), r'[\1 masqué]'),
    (re.compile(r'\b[a-z0-9]{6}\.[a-z0-9]{16}\b'), '[jeton masqué]'),
    (re.compile(r'((?:client-key-data|password|token)"?\s*[:=]\s*)\S+', re.I), r'\1[masqué]'),
)


class Refus(Exception):
    """Rien n'a été lancé, ou une étape a répondu par un échec net."""


class Inconnu(Exception):
    """Session coupée : l'étape a pu continuer sur la VM."""


def masquer(texte):
    for motif, remplacement in SECRETS:
        texte = motif.sub(remplacement, texte)
    return texte


# ------------------------------------------------------------------ configuration versionnée

def git(*args):
    return subprocess.run(['git', '-C', str(RACINE), *args], check=True, capture_output=True).stdout


def valeur(fichier, cle):
    trouve = re.search(rf'^\s*{cle}:\s*"?([^"\s#]+)', (RACINE / fichier).read_text(), re.M)
    if not trouve:
        raise Refus(f'{cle} introuvable dans {fichier}')
    return trouve[1]


class Config:
    def __init__(self):
        self.noeuds, variables, section = {}, {}, ''
        for ligne in (RACINE / 'ansible/inventory/hosts.ini').read_text().splitlines():
            mots = shlex.split(ligne, comments=True)
            if not mots:
                continue
            if mots[0].startswith('['):
                section = mots[0].strip('[]')
            elif section in ('control_plane', 'workers'):
                self.noeuds[mots[0]] = dict(m.split('=', 1) for m in mots[1:])
            elif section == 'k8s_cluster:vars':
                variables.update(m.split('=', 1) for m in mots)
        if set(self.noeuds) != set(ORDRE):
            raise Refus('hosts.ini doit décrire exactement kube-1, kube-2 et kube-3')
        self.cluster, self.region = variables['cluster_name'], variables['aws_region']
        self.profil = os.environ.get('AWS_PROFILE') or variables['aws_profile']
        groupe = 'ansible/inventory/group_vars/k8s_cluster.yml'
        self.version, self.ip_publique = valeur(groupe, 'kube_version'), valeur(groupe, 'kube_api_public_san')
        self.domaine = valeur('base/cluster-domain.yaml', 'suffix')
        self.depot = valeur('base/argocd/applications.yaml', 'repoURL').removeprefix('https://github.com/').removesuffix('.git')
        self.sha = git('rev-parse', 'HEAD').decode().strip()

    def ip(self, nom):
        return self.noeuds[nom]['kube_node_private_ip']

    def manifeste(self):
        """Empreinte de tous les fichiers du commit, comparée sur chaque VM au code téléchargé."""
        with tarfile.open(fileobj=io.BytesIO(git('archive', '--format=tar', self.sha))) as tar:
            fichiers = sorted((m.name.encode(), tar.extractfile(m).read()) for m in tar if m.isfile())
        lignes = b''.join(hashlib.sha256(data).hexdigest().encode() + b'  ' + nom + b'\n' for nom, data in fichiers)
        return hashlib.sha256(lignes).hexdigest()


# ------------------------------------------------------------------ transport : session SSM interactive

ANSI = re.compile(rb'\x1b\[[0-9;?]*[A-Za-z]|\r')


def session(cfg, nom, script, limite):
    """Exécute un script bash sur la VM et rend (code retour, sortie). Toute coupure lève Inconnu."""
    fin = time.time() + limite
    pid, fd = pty.fork()
    if pid == 0:
        try:
            os.execvp('aws', ['aws', 'ssm', 'start-session', '--profile', cfg.profil, '--region', cfg.region,
                              '--target', cfg.noeuds[nom]['aws_instance_id']])
        except OSError:
            os._exit(127)
    recu = b''

    def coupure(raison):
        texte = re.sub(r'SessionId: \S+', 'SessionId: [masqué]', ANSI.sub(b'', recu).decode(errors='replace'))
        return Inconnu(f'{raison}\n{masquer(texte)[-1500:]}')

    def jusqua(motif):
        nonlocal recu
        while True:
            propre = ANSI.sub(b'', recu)
            trouve = re.search(motif, propre, re.S)
            if trouve:
                recu = propre[trouve.end():]
                return trouve
            reste = fin - time.time()
            if reste <= 0:
                raise coupure('délai dépassé')
            if select.select([fd], [], [], min(reste, 5))[0]:
                try:
                    data = os.read(fd, 65536)
                except OSError:
                    data = b''
                if not data:
                    raise coupure('session fermée')
                recu += data

    def envoyer(ligne):
        try:
            os.write(fd, ligne.encode() + b'\n')
        except OSError:
            raise coupure('session fermée') from None

    try:
        marque = uuid.uuid4().hex[:12]
        jusqua(rb'sh-[\d.]+\$ $')
        envoyer("unset HISTFILE; stty -echo; PS1=''; PS2=''; bind 'set enable-bracketed-paste off' 2>/dev/null; echo H''_$(hostname -s)_H")
        hote = jusqua(rb'H_(\S+?)_H')[1].decode()
        if hote != 'ip-' + cfg.ip(nom).replace('.', '-'):
            raise coupure(f'mauvais hôte : {hote} au lieu de {nom}, rien n\'a été exécuté')
        # Envoi par blocs courts (limite d'une ligne de terminal), puis contrôle SHA-256 avant exécution.
        bloc = base64.b64encode(script.encode()).decode()
        envoyer(f"d=$(mktemp -d /tmp/cluster.XXXXXX); : > $d/b; echo R''DY{marque}")
        jusqua(f'RDY{marque}'.encode())
        for n, debut in enumerate(range(0, len(bloc), 900)):
            envoyer(f"printf %s '{bloc[debut:debut + 900]}' >> $d/b; echo K''{marque}_{n}_")
            jusqua(f'K{marque}_{n}_'.encode())
        envoyer(f"base64 -d $d/b > $d/s; echo S''{marque}_$(sha256sum < $d/s | cut -c1-64)_")
        if jusqua(f'S{marque}_([0-9a-f]{{64}})_'.encode())[1].decode() != hashlib.sha256(script.encode()).hexdigest():
            raise coupure('script altéré pendant le transfert, rien n\'a été exécuté')
        envoyer(f"echo B''{marque}; bash $d/s </dev/null; r=$?; rm -rf \"$d\"; echo; echo E''{marque}_${{r}}_")
        fini = jusqua(f'B{marque}\n(.*)\nE{marque}_(\\d+)_'.encode())
        envoyer('exit')
        return int(fini[2]), fini[1].decode(errors='replace')
    finally:
        os.close(fd)  # Ferme la session : aws reçoit SIGHUP.
        for _ in range(50):
            if os.waitpid(pid, os.WNOHANG)[0]:
                break
            time.sleep(0.1)
        else:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)


# ------------------------------------------------------------------ étapes

def lignee(plan):
    """Le plan, puis ceux dont il a renouvelé la fenêtre."""
    while plan:
        yield plan
        plan = plan.get('renews')


def extraire(motif, sortie, quoi, options=0):
    trouve = re.search(motif, sortie, options)
    if not trouve:
        raise Refus(f'{quoi} : réponse incomplète de la VM')
    return trouve


def b64(objet):
    texte = objet if isinstance(objet, str) else json.dumps(objet)
    return base64.b64encode(texte.encode()).decode()


class Cluster:
    def __init__(self, cfg):
        self.cfg, self.plan, self.recus = cfg, None, {}
        self.noeud_sh = (RACINE / 'scripts/cluster-noeud.sh').read_text()
        JOURNAUX.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.dossier = Path(tempfile.mkdtemp(prefix=time.strftime('%Y%m%d-%H%M%S-'), dir=JOURNAUX))
        self.numero = 0

    def etape(self, nom, appel, limite=300, **variables):
        """Une fonction de cluster-noeud.sh sur une VM. Arrêt au premier échec, sans relance."""
        libelle = ' '.join(appel)
        print(f'{time.strftime("%H:%M:%S")}  {nom}  {libelle} ... ', end='', flush=True)
        variables = {'NOEUD': nom, 'SHA': self.cfg.sha, 'DEPOT': self.cfg.depot, 'PLAN': '', 'RECUS': '', 'RUN_ID': '',
                     'EMPREINTE_CA': '', **variables}
        script = '\n'.join([*(f'{cle}={shlex.quote(v)}' for cle, v in variables.items()), self.noeud_sh, shlex.join(appel), ''])
        self.numero += 1
        journal = self.dossier / f'{self.numero:03d}-{nom}-{appel[-1] if appel[0] == "phase" else appel[0]}.log'
        debut = time.time()
        try:
            code, sortie = session(self.cfg, nom, script, limite)
        except Inconnu as erreur:
            journal.write_text(f'RÉSULTAT INCONNU : {erreur}\n')
            print('RÉSULTAT INCONNU', flush=True)
            raise Inconnu(f'{nom}, {libelle} : {erreur}') from None
        journal.write_text(f'{masquer(sortie)}\nrc={code}\n')
        print(f'{"ok" if code == 0 else f"ÉCHEC rc={code}"} ({time.time() - debut:.0f} s)', flush=True)
        if code:
            raise Refus(f'{nom}, {libelle} : rc={code}\n{masquer(sortie)[-2500:].strip()}\n\nJournal : {journal}')
        return sortie

    def phase(self, nom, tag, plan=None, **variables):
        """Une phase de site.yml. Rend le nombre de tâches « changed »."""
        plan = None if tag == 'efs' else plan or self.plan  # EFS ne dépend d'aucune campagne.
        if plan:
            variables |= {'PLAN': b64({'sec65_old_lab': plan}), 'RECUS': b64({'sec65_worker_receipts': self.recus}),
                          'RUN_ID': plan['run_id']}
        sortie = self.etape(nom, ['phase', tag], 1200, **variables)
        recu = re.search(r'SEC65_RECEIPT:([A-Za-z0-9+/]{86}==)', sortie)
        if recu:
            self.recus['kube-1-donnees' if tag == 'verify-data-control-plane' else nom] = recu[1]
        bilan = re.search(rf'^{nom}\s*: ok=\d+\s+changed=(\d+)', sortie, re.M)
        if not bilan:
            raise Refus(f'{nom}, {tag} : bilan Ansible absent')
        return int(bilan[1])

    def sans_changement(self, nom, tag):
        """Second passage : tout « changed » est un défaut d'idempotence ou une dérive."""
        if change := self.phase(nom, tag):
            raise Refus(f'{nom}, {tag} : {change} changement(s) au second passage, 0 attendu')

    # -------------------------------------------------------------- constat

    def sonder(self):
        etats = {}
        for nom in sorted(ORDRE):
            sortie = self.etape(nom, ['sonde'], 120)
            lu = {}
            for cle, val in re.findall(r'^@([A-Z]+) (.*)$', sortie, re.M):
                lu.setdefault(cle, []).append(val.strip())
            manque = [cle for cle in SONDE if not lu.get(cle, [''])[0]]
            if manque:
                raise Refus(f'{nom} : sonde incomplète ({", ".join(manque)}), état inconnu')
            etats[nom] = Etat(nom, lu)
        return etats

    # -------------------------------------------------------------- démontage

    def nouveau_plan(self, etats, accord):
        noms = dict(ligne.split() for ligne in etats['kube-1'].tous('NOM'))
        noeuds, heures, ca = {}, [], set()
        for nom in sorted(ORDRE):
            lu = dict(re.findall(r'^@([A-Z]+) (\S+)\s*$', self.etape(nom, ['cles']), re.M))
            if not {'PUB', 'BOOT', 'UUID', 'RACINE', 'CA', 'EPOCH'} <= set(lu):
                raise Refus(f'{nom}, cles : réponse incomplète de la VM')
            ip = self.cfg.ip(nom)
            if ip not in noms:
                raise Refus(f'{nom} ({ip}) absent de l\'API du cluster à démonter')
            noeuds[nom] = {'role': 'worker' if nom in WORKERS else 'control-plane', 'uuid': lu['UUID'], 'boot': lu['BOOT'],
                           'root_dev': lu['RACINE'], 'private_ip': ip, 'kubelet_name': noms[ip], 'receipt_key': lu['PUB']}
            heures.append(int(lu['EPOCH']))
            ca.add(lu['CA'])
        if len(ca) != 1 or len({e.un('VERSION') for e in etats.values()}) != 1:
            raise Refus('les trois nœuds n\'ont pas la même CA ou la même version')
        self.plan = {'authorization': 'SEC-65:lab-disposable-no-backup', 'cluster_version': etats['kube-1'].un('VERSION').lstrip('v'),
                     'maintenance': 'native-release-and-protected-host-paths-reviewed', 'run_id': str(uuid.uuid4()),
                     'ca_file_sha256': ca.pop(), 'not_before': min(heures), 'not_after': min(heures) + 3600, 'nodes': noeuds}
        if accord:
            self.plan['accepted_data_loss'] = accord
        self.recus = {}
        print(f'Campagne {self.plan["run_id"]}, fenêtre d\'une heure.')

    def renouveler(self, etats):
        """Même campagne, nouvelle heure et boots actuels. Le plan précédent reste dedans : chaque VM vérifie que rien
        d'autre ne change. Les reçus repartent de zéro, donc chaque nœud démonté est de nouveau contrôlé."""
        debut = min(int(e.un('EPOCH')) for e in etats.values())
        noeuds = {n: {**v, 'boot': etats[n].un('BOOT')} for n, v in self.plan['nodes'].items()}
        self.plan = {**self.plan, 'renews': self.plan, 'not_before': debut, 'not_after': debut + 3600, 'nodes': noeuds}
        self.recus = {}
        print(f'Campagne {self.plan["run_id"]}, nouvelle fenêtre d\'une heure.')

    def liberer(self, nom, exclus, pods):
        noms = {n: self.plan['nodes'][n]['kubelet_name'] for n in ORDRE}
        self.etape('kube-1', ['liberer', json.dumps([noms[n] for n in exclus])], 600, NOM=noms[nom], NOEUD_VISE=nom)
        self.etape(nom, ['vider_cri', str(pods)])

    def demonter(self, restants):
        """kube-2, kube-3, puis kube-1. Tous les contrôles possibles passent avant le premier effacement."""
        self.etape('kube-1', ['geler_argocd'])
        if 'kube-2' in restants:
            self.liberer('kube-2', ['kube-2'], 0)
        self.liberer('kube-1', ['kube-1', 'kube-2'], 4)
        self.phase('kube-1', 'verify-data-control-plane')
        self.phase('kube-1', 'preflight-teardown-control-plane')
        self.etape('kube-1', ['serie_etcd', self.plan['cluster_version']])
        for nom in (n for n in WORKERS if n in restants):
            if nom == 'kube-3':
                self.liberer('kube-3', list(ORDRE), 0)
            self.phase(nom, 'teardown-worker')
            self.phase(nom, 'verify-teardown-worker')
        self.phase('kube-1', 'teardown-control-plane')
        self.phase('kube-1', 'verify-teardown-control-plane')

    # -------------------------------------------------------------- construction

    def preparer(self, nom):
        self.phase(nom, 'enable-forwarding')
        self.phase(nom, 'prepare')
        self.sans_changement(nom, 'prepare')

    def joindre(self, nom):
        """Clé éphémère sur le worker, jeton de 10 min sur kube-1 : seule l'enveloppe chiffrée transite."""
        certificat = extraire(r'-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----\n', self.etape(nom, ['paire']),
                              f'{nom}, paire', re.S)[0]
        self.phase('kube-1', 'join-token')
        sortie = self.etape('kube-1', ['enveloppe'], CERTIFICAT=b64(certificat))
        enveloppe = extraire(r'-----BEGIN CMS-----.*?-----END CMS-----\n', sortie, 'kube-1, enveloppe', re.S)[0]
        ca = extraire(r'^@CA ([0-9a-f]{64})\s*$', sortie, 'kube-1, empreinte de la CA', re.M)[1]
        self.etape(nom, ['deposer_jeton'], ENVELOPPE=b64(enveloppe))
        self.phase(nom, 'worker', EMPREINTE_CA=ca)

    def construire(self, vides, remise_a_nu, prepares):
        for nom in (n for n in ORDRE if n in vides and n in remise_a_nu):
            self.phase(nom, 'wipe-node')
        for nom in (n for n in ORDRE if n in vides and n not in prepares):
            self.preparer(nom)
        self.phase('kube-1', 'control-plane')
        for nom in (n for n in WORKERS if n in vides):
            self.joindre(nom)
        self.etape('kube-1', ['argocd_installer'], 1500)
        self.etape('kube-1', ['argocd_synchroniser'], 1200)
        self.etape('kube-1', ['revoquer'])
        self.recette()

    def recette(self):
        self.plan = None  # Les phases de vérification n'en ont pas besoin.
        adresses = json.dumps({n: self.cfg.ip(n) for n in ORDRE})
        self.etape('kube-1', ['recette_cluster'], 1200, VERSION=self.cfg.version, ADRESSES=adresses)
        for nom in sorted(ORDRE):
            self.etape(nom, ['recette_hote'], DOMAINE=self.cfg.domaine)
            self.sans_changement(nom, 'efs')  # La phase exige le bon système de fichiers, TLS et la ligne fstab.
        self.etape('kube-1', ['recette_reseau'], 900)
        self.sans_changement('kube-1', 'control-plane')
        for nom in WORKERS:
            self.sans_changement(nom, 'worker')
        print('RECETTE RÉUSSIE : 3 nœuds Ready, Argo CD à jour, réseau vérifié, EFS monté en TLS, second passage sans changement.')


class Etat:
    """Ce que la sonde a constaté sur une VM."""

    def __init__(self, nom, lu):
        self.nom, self.lu = nom, lu
        marqueurs = set(self.tous('MARQUEUR'))
        requis = MARQUEURS_WORKER if nom in WORKERS else MARQUEURS_CP
        interdits = {'/etc/kubernetes/bootstrap-kubelet.conf'} | (MARQUEURS_CP - MARQUEURS_WORKER if nom in WORKERS else set())
        actif = self.un('KUBELET') == 'active'
        self.traces = [*sorted(marqueurs), *(['kubelet actif'] if actif else []), *(f'port {p}' for p in self.tous('PORT')),
                       *({'0': [], 'inconnu': ['conteneurs non lus : containerd en panne']}.get(
                           self.un('CONTENEURS'), ['conteneurs présents']))]
        self.forme = ('vide' if not self.traces else
                      'cluster' if actif and requis <= marqueurs and not marqueurs & interdits
                      and self.un('CONTENEURS') != 'inconnu' else 'partiel')
        self.journal, self.nu = self.un('JOURNAL'), self.un('NU')
        self.plan = json.loads(base64.b64decode(self.un('PLAN'))) if 'PLAN' in lu else None
        self.recus = json.loads(base64.b64decode(self.un('RECUS'))) if 'RECUS' in lu else {}

    def tous(self, cle):
        return self.lu.get(cle, [])

    def un(self, cle, defaut=''):
        return self.lu.get(cle, [defaut])[0]

    def __str__(self):
        return (f'{self.nom} : {self.forme}, version {self.un("VERSION", "aucune")}, démontage {self.journal}, remise à nu {self.nu}'
                + (f'\n         traces : {", ".join(self.traces)}' if self.forme == 'partiel' else ''))


# ------------------------------------------------------------------ décision

def decider(etats, reprendre):
    """Rend 'complet', 'vierge' ou 'reprise', d'après ce qui est constaté. Tout le reste est refusé."""
    for e in etats.values():
        if e.tous('OCCUPE'):
            raise Refus(f'{e.nom} : une exécution est déjà en cours. Attendre sa fin, puis relancer « controle ».')
        if e.journal == 'ouvert' or e.nu == 'ouvert' and e.journal != 'termine':
            raise Refus(f'{e.nom} : démontage interrompu en cours d\'action. Ne rien relancer, suivre {RUNBOOK}')
        if e.forme == 'partiel':
            raise Refus(f'{e.nom} : état partiel, ni cluster complet ni VM sans cluster ({", ".join(e.traces)}). '
                        f'Aucun nettoyage automatique, suivre {RUNBOOK}')
        if e.forme == 'cluster' and e.nom == 'kube-1' and not e.tous('API'):
            raise Refus('kube-1 : API non lue, présence de données inconnue')
        if e.journal == 'termine' and not e.plan:
            raise Refus(f'{e.nom} : plan de la campagne précédente introuvable sur la VM')
        if e.nu == 'ouvert' and (e.forme != 'vide' or not reprendre):
            raise Refus(f'{e.nom} : remise à nu interrompue. ' + (
                'La terminer avec « reconstruire --reprendre ».' if e.forme == 'vide' else f'Un cluster est présent, suivre {RUNBOOK}'))
        if e.tous('RESTE') and not reprendre and e.journal == 'termine':
            raise Refus(f'{e.nom} : fichiers d\'une exécution précédente ({", ".join(e.tous("RESTE"))}). Utiliser --reprendre.')
    formes = {e.forme for e in etats.values()}
    sans_journal = {e.journal for e in etats.values()} == {'absent'}
    if formes == {'vide'} and sans_journal:
        if any(e.un('DOSSIER') == 'oui' for e in etats.values()):
            raise Refus('VM sans cluster, mais /var/lib/kube-sec65 existe sans journal de démontage : origine inconnue, '
                        f'suivre {RUNBOOK}')
        return 'vierge'
    if formes == {'cluster'} and (not reprendre or 'absent' in {e.journal for e in etats.values()}):
        if reprendre:
            raise Refus('Aucune reconstruction commencée. Lancer « reconstruire » sans --reprendre.')
        return 'complet'
    if not reprendre:
        raise Refus('Une partie seulement des nœuds porte un cluster. Si une reconstruction a été interrompue : '
                    'reconstruire --reprendre.')
    if len({e.plan['run_id'] for e in etats.values() if e.plan}) > 1:
        raise Refus(f'Les nœuds viennent de campagnes différentes, suivre {RUNBOOK}')
    if not sans_journal:
        if any(e.forme == 'vide' and e.journal == 'absent' for e in etats.values()):
            raise Refus(f'Un nœud est vide sans preuve de démontage, suivre {RUNBOOK}')
        if {e.journal for e in etats.values() if e.forme == 'cluster'} == {'absent', 'termine'}:
            raise Refus(f'Des nœuds sont reconstruits et d\'autres encore à démonter, suivre {RUNBOOK}')
    return 'reprise'


def avertir_heure(epoch):
    ici = datetime.fromtimestamp(epoch, ZoneInfo('Europe/Paris'))
    arret = ici.replace(hour=21, minute=0, second=0, microsecond=0)
    reste = (arret if ici < arret else arret + timedelta(days=1)) - ici
    if reste < timedelta(minutes=90):
        print(f'ATTENTION : arrêt automatique des VM à 21h00 (Paris), dans {reste.seconds // 60} min. '
              'Un démontage coupé par cet arrêt ne se reprend pas tout seul.')


@dataclass
class Suite:
    """Ce que « reconstruire » fera, d'après les états constatés."""
    vides: set
    a_demonter: set
    prepares: set    # Vides, mais la préparation est finie : à joindre seulement.
    nus: set         # À remettre à nu si --remise-a-nu.
    a_terminer: set  # Remise à nu commencée puis coupée : toujours terminée.
    renouveler: bool


def prevoir(c, etats, mode, args):
    """Choisit le plan de la campagne et ce qui reste à faire. Lecture seule."""
    vides = {n for n, e in etats.items() if e.forme == 'vide'}
    a_demonter = {n for n, e in etats.items() if e.forme == 'cluster' and (mode == 'complet' or e.journal == 'absent')}
    plans = [e.plan for e in etats.values() if e.plan]
    c.plan, c.recus = None, {}
    if mode == 'reprise' and not plans:
        a_demonter = set()  # Départ de VM vierges : un nœud déjà construit est gardé.
    elif mode == 'reprise':
        c.plan = max(plans, key=lambda p: len(list(lignee(p))))
        if any(p not in lignee(c.plan) for p in plans):
            raise Refus(f'Les nœuds n\'ont pas le même plan de campagne, suivre {RUNBOOK}')
        for e in etats.values():
            if e.plan == c.plan:  # Un reçu ne vaut que pour le plan qu'il signe.
                c.recus |= e.recus
        if any(e.un('SRC') != f'src-{c.cfg.sha}' for e in etats.values()):
            raise Refus('La campagne a commencé avec un autre SHA : se replacer dessus (git switch --detach SHA).')
        if sorted(c.plan.get('accepted_data_loss', [])) != sorted(args.accepter_perte):
            raise Refus('Reprendre avec les mêmes options --accepter-perte.')
    perime = bool(c.plan) and any(int(e.un('EPOCH')) >= c.plan['not_after'] or e.un('BOOT') != c.plan['nodes'][n]['boot']
                                  for n, e in etats.items())
    # kube-1 n'est construit qu'après la fin de « prepare » sur les trois nœuds. Un kubelet démasqué ne le prouve pas.
    prepares = vides if perime and etats['kube-1'].forme == 'cluster' and 'kube-1' not in a_demonter else set()
    if args.remise_a_nu and mode == 'vierge':
        raise Refus('Aucun cluster démonté par cette commande : la remise à nu exige un démontage prouvé.')
    # La trace d'une remise à nu précédente est archivée avec sa campagne : un nœud à démonter est toujours concerné.
    nus = a_demonter | {n for n in vides if etats[n].nu != 'termine' and etats[n].un('UNITE') == 'masked'}
    a_terminer = {n for n in vides if etats[n].nu == 'ouvert'}
    refus_rpm = [f'{n} ({etats[n].un("RPM")})' for n in sorted(nus - a_terminer) if etats[n].un('RPM') != 'ok']
    if refus_rpm and args.remise_a_nu:
        raise Refus(f'Remise à nu impossible : {" ; ".join(refus_rpm)}. Rien n\'a été touché. Reconstruire sans --remise-a-nu.')
    if refus_rpm:
        print(f'À savoir : --remise-a-nu serait refusée : {" ; ".join(refus_rpm)}')
    renouveler = perime and bool(a_demonter or vides - prepares)
    if renouveler and vides | a_demonter != set(ORDRE):
        raise Refus('Nouvelle fenêtre impossible : des nœuds sont déjà reconstruits alors que kube-1 est vide, '
                    f'suivre {RUNBOOK}')
    return Suite(vides, a_demonter, prepares, nus, a_terminer, renouveler)


def confirmer(attendu, option):
    if option is None:
        if not sys.stdin.isatty():
            raise Refus(f'Confirmation absente : ajouter --confirmer {attendu}')
        option = input(f'Taper {attendu} pour continuer : ').strip()
    if option != attendu:
        raise Refus(f'Confirmation incorrecte, attendu : {attendu}')


def constater(c, args):
    """Sonde les trois VM et décide. Toute erreur de lecture est un refus."""
    etats = c.sonder()
    print(*etats.values(), sep='\n')
    if not etats['kube-1'].tous('PUBLIE'):
        raise Refus(f'Le SHA {c.cfg.sha} n\'est pas téléchargeable depuis github.com/{c.cfg.depot} : le publier d\'abord.')
    donnees = sorted(set(etats['kube-1'].tous('DONNEE')) - set(args.accepter_perte))
    if donnees:
        raise Refus(f'Données présentes : {", ".join(donnees)}. La reconstruction les détruirait. '
                    'Suivre docs/SEC-65-avec-donnees.md.')
    mode = decider(etats, args.reprendre)
    return etats, mode, prevoir(c, etats, mode, args)


def controler(c, args):
    """Partie en lecture seule, commune à « controle » et « reconstruire »."""
    cfg = c.cfg
    for outil in ('aws', 'session-manager-plugin'):
        if not shutil.which(outil):
            raise Refus(f'{outil} introuvable sur ce poste (prérequis : README.md)')
    print(f'Cluster {cfg.cluster}, profil AWS {cfg.profil}, région {cfg.region}\nSHA {cfg.sha}')
    if git('status', '--porcelain').strip():
        raise Refus('Le dépôt local contient des modifications non commitées : le code exécuté doit être celui du SHA.')
    etats, mode, suite = constater(c, args)
    avertir_heure(int(etats['kube-1'].un('EPOCH')))
    if suite.a_demonter and etats['kube-1'].tous('LOCAL'):
        print('Stockage hors PV, que rien ne protège (emptyDir est effacé ; hostPath et nfs restent, sans être sauvegardés) :',
              *sorted(etats['kube-1'].tous('LOCAL')), sep='\n  ')
    if suite.renouveler:
        print(f'FENÊTRE PASSÉE OU VM REDÉMARRÉE depuis le début de la campagne {c.plan["run_id"]}. Une nouvelle heure sera ouverte '
              'pour la même campagne, après un nouveau contrôle de chaque nœud démonté. Journaux et clés sont gardés.\n'
              f'Confirmation propre à ce cas : {cfg.cluster}{RENOUVELER}')
    return etats, mode, suite


# ------------------------------------------------------------------ commandes

def controle(c, args):
    _, mode, _ = controler(c, args)
    print({'complet': 'Prêt : « reconstruire » démontera ce cluster puis le reconstruira.',
           'vierge': 'Prêt : aucun cluster constaté, « reconstruire » passera directement à la préparation.',
           'reprise': 'Prêt : « reconstruire --reprendre » continuera la reconstruction interrompue.'}[mode])


def reconstruire(c, args):
    etats, mode, suite = controler(c, args)
    nus = suite.a_terminer | (suite.nus if args.remise_a_nu else set())
    print('À DÉMONTER, sans retour possible : ' + (', '.join(sorted(suite.a_demonter)) or 'rien'))
    print('Remise à nu : ' + (', '.join(n + ' (à terminer)' * (n in suite.a_terminer) for n in sorted(nus)) or
                              ('déjà faite' if args.remise_a_nu else 'non demandée')))
    confirmer(c.cfg.cluster + RENOUVELER * suite.renouveler, args.confirmer)

    manifeste = c.cfg.manifeste()
    for nom in sorted(ORDRE):
        c.etape(nom, ['deposer'], 900, MANIFESTE=manifeste)
    for nom in (n for n in sorted(ORDRE) if mode == 'reprise' or etats[n].tous('RESTE')):
        c.etape(nom, ['nettoyer_transfert'])
    for nom in ORDRE:  # Avant tout démontage : un refus d'EFS laisse le cluster en service. Rejoué à chaque reprise.
        c.phase(nom, 'efs')
    if mode == 'complet':
        for nom in (n for n in sorted(ORDRE) if etats[n].journal == 'termine'):
            c.recus = etats[nom].recus
            c.phase(nom, 'archive-campaign', plan=etats[nom].plan)
        c.nouveau_plan(etats, args.accepter_perte)
    elif suite.renouveler:
        # L'état a pu changer depuis la question : il est relu, et doit mener à la même décision.
        etats, _, relu = constater(c, args)
        if relu != suite:
            raise Refus('L\'état des VM a changé depuis la confirmation. Relancer « controle --reprendre ».')
        c.renouveler(etats)
    if mode == 'reprise' and 'kube-1' not in suite.vides | suite.a_demonter:
        c.etape('kube-1', ['revoquer'])
    if c.plan and (suite.a_demonter or suite.vides - suite.prepares):
        # Reçu perdu avec la session, ou fenêtre renouvelée : chaque nœud démonté est contrôlé et redonne sa preuve.
        for nom in (n for n in ORDRE if n in suite.vides and n not in c.recus):
            c.phase(nom, 'verify-teardown-' + ('worker' if nom in WORKERS else 'control-plane'))
    if suite.a_demonter:
        c.demonter(suite.a_demonter)
    c.construire(suite.vides | suite.a_demonter, nus, suite.prepares)


def recette(c, _):
    c.recette()


def ping(c, _):
    """« ansible <nœud> -m ping » lancé sur chaque VM. Ansible rend 0 même sans hôte trouvé : seul « pong » compte."""
    for nom in sorted(ORDRE):
        extraire(rf'^{nom} \| SUCCESS => \{{.*?"ping": "pong"', c.etape(nom, ['ping_ansible'], 120), f'{nom}, ping Ansible', re.M | re.S)
    print('ANSIBLE : 3 pong sur 3, chacun lancé sur sa propre VM.')


def kubeconfig(c, args):
    cible = Path(args.fichier or f'~/.kube/{c.cfg.cluster}.conf').expanduser().resolve()
    if RACINE in cible.parents:
        raise Refus('Le kubeconfig doit rester hors du dépôt.')
    if not re.fullmatch(r'[a-z0-9][a-z0-9.-]{0,40}', args.utilisateur):
        raise Refus('--utilisateur : minuscules, chiffres, points et tirets seulement.')
    with tempfile.TemporaryDirectory(prefix='kubeconfig-') as prive:  # Créé en 0700.
        cle, crt = f'{prive}/cle.pem', f'{prive}/poste.crt'
        subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:3072', '-nodes', '-sha256', '-days', '1', '-subj', '/CN=poste',
                        '-keyout', cle, '-out', crt], check=True, capture_output=True)
        sortie = c.etape('kube-1', ['kubeconfig'], CERTIFICAT=b64(Path(crt).read_text()), UTILISATEUR=args.utilisateur)
        enveloppe = re.search(r'-----BEGIN CMS-----.*?-----END CMS-----\n', sortie, re.S)
        if not enveloppe:
            raise Refus('Enveloppe chiffrée absente de la réponse.')
        clair = subprocess.run(['openssl', 'cms', '-decrypt', '-binary', '-inform', 'PEM', '-recip', crt, '-inkey', cle],
                               input=enveloppe[0].encode(), check=True, capture_output=True).stdout.decode()
    prive_api, publique = f'https://{c.cfg.ip("kube-1")}:6443', f'https://{c.cfg.ip_publique}:6443'
    if clair.count(prive_api) != 1:
        raise Refus('Kubeconfig inattendu : adresse de l\'API absente.')
    cible.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, provisoire = tempfile.mkstemp(dir=cible.parent)  # Créé en 0600.
    with os.fdopen(fd, 'w') as fichier:
        fichier.write(clair.replace(prive_api, publique))
    os.replace(provisoire, cible)
    print(f'{cible} (0600), utilisateur {args.utilisateur}, valable 24 h, API {publique}.\n'
          'Le port 6443 est fermé depuis Internet : sans ouverture décidée à part, utiliser kubectl dans une session SSM sur kube-1.')


def main():
    parseur = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commandes = parseur.add_subparsers(required=True, metavar='commande')
    for fonction, aide in ((controle, 'lecture seule'), (reconstruire, 'démonte si besoin, puis reconstruit'),
                           (recette, 'contrôle le cluster en service'), (ping, 'lance « ansible -m ping » sur chaque VM'),
                           (kubeconfig, 'accès admin nominatif de 24 h')):
        p = commandes.add_parser(fonction.__name__, help=aide)
        p.set_defaults(fonction=fonction)
        if fonction in (controle, reconstruire):
            p.add_argument('--reprendre', action='store_true', help='continuer une reconstruction interrompue')
            p.add_argument('--remise-a-nu', action='store_true', help='après démontage, retirer aussi paquets, images et configuration')
            p.add_argument('--accepter-perte', action='append', default=[], metavar='NOM',
                           help='objet dont la perte est acceptée, sauvegarde vérifiée (docs/SEC-65-avec-donnees.md)')
        if fonction is reconstruire:
            p.add_argument('--confirmer', metavar='CLUSTER', help='nom du cluster, à la place de la question')
        if fonction is kubeconfig:
            p.add_argument('--fichier', help='défaut : ~/.kube/<cluster>.conf')
            p.add_argument('--utilisateur', default=getpass.getuser().lower(), help='nom inscrit dans le certificat')
    args = parseur.parse_args()
    os.umask(0o077)
    try:
        args.fonction(Cluster(Config()), args)
    except Refus as erreur:
        sys.exit(f'\nARRÊT : {erreur}')
    except (Inconnu, KeyboardInterrupt) as erreur:
        print(f'\nARRÊT, RÉSULTAT INCONNU : {erreur or "interruption au clavier"}\n'
              'L\'étape a pu continuer sur la VM. Ne pas relancer à l\'aveugle : « controle --reprendre » d\'abord.', file=sys.stderr)
        sys.exit(70)


if __name__ == '__main__':
    main()
