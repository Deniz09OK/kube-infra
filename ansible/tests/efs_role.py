#!/usr/bin/env python3
"""Joue la vraie phase « efs » de site.yml sur de fausses VM, sans root, réseau ni AWS.

Chaque cas a son espace de noms : /etc/fstab, /mnt, /run et /usr/sbin y sont privés. mount, findmnt et fstab sont réels.
Sont simulés : rpm, dnf, systemctl et mount.efs, qui monte un tmpfs et écrit le même fichier d'état que le vrai.
"""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

import yaml

ANSIBLE = Path(__file__).resolve().parents[1]
FS, EFS = 'fs-0fe9415c83871fcf3', Path('/mnt/efs')
LIGNE = f'{FS}:/ /mnt/efs efs _netdev,tls 0 0'  # Relevée sur les trois VM le 28/12/2026.
BASE = '#\nUUID=1b-2c / xfs defaults,noatime 1 1\nUUID=3D-4E /boot/efi vfat defaults,noatime,uid=0 0 2\n'
DOUBLE = r'''
import json, os, subprocess, sys
from pathlib import Path
R, nom, args = Path(ROOT), Path(sys.argv[0]).name, sys.argv[1:]
regle = json.loads((R / 'regle.json').read_text())
if nom == 'findmnt':  # Le vrai findmnt ; seul le tmpfs de mount.efs est présenté comme un montage NFS.
    lu = subprocess.run(['/usr/bin/findmnt', *args], text=True, capture_output=True)
    if lu.returncode == 0:
        vu = json.loads(lu.stdout)
        for m in vu['filesystems']:
            assert m['fstype'] == 'tmpfs'
            m.update(fstype='nfs4', options=m['options'] + ',vers=4.1,port=%s,addr=127.0.0.1' % regle.get('port', 20449))
        lu.stdout = json.dumps(vu)
    print(lu.stdout, end=''); print(lu.stderr, end='', file=sys.stderr); sys.exit(lu.returncode)
with (R / 'appels').open('a') as f:
    print(nom, *args, file=f)
if nom == 'rpm':
    assert args == ['-q', 'amazon-efs-utils']
    sys.exit(0 if (R / 'paquet').exists() else 1)
elif nom == 'dnf':
    (R / 'paquet').touch()
elif nom == 'systemctl':
    assert args == ['daemon-reload'], args  # Jamais start, restart ni stop.
elif nom == 'mount.efs':
    source, cible, _, options = args
    assert (R / 'paquet').exists() and cible == '/mnt/efs' and {'_netdev', 'tls'} <= set(options.split(',')), args
    if regle.get('mount') == 'echec':
        sys.exit('Failed to resolve "%s.efs.eu-central-1.amazonaws.com"' % source.split(':')[0])
    subprocess.run(['/usr/bin/mount', '-t', 'tmpfs', regle.get('source', '127.0.0.1:/'), cible], check=True)
    etat = Path('/run/efs') / ('%s.mnt.efs.20449' % regle.get('fs', source.split(':')[0]))
    etat.parent.mkdir(exist_ok=True)
    etat.write_text(json.dumps({'pid': 1, 'cmd': regle.get('cmd', ['/usr/sbin/efs-proxy', '/run/efs/stunnel-config.x', '--tls'])}))
else:
    sys.exit('Appel hors scénario : %s %s' % (nom, args))
'''


def lancer(r, quoi, rc=0, change=0, contient='', appels=()):
    """Une exécution de la phase : code retour, nombre de changements, message et outils appelés."""
    (r / 'appels').write_text('')
    fait = subprocess.run(
        [os.environ['PLAYBOOK'], '-i', str(r / 'ansible/inventory/hosts.ini'), str(r / 'ansible/playbooks/site.yml'), '--limit', 'kube-1',
         '--tags', 'efs', '-e', f'ansible_become=false ansible_python_interpreter={sys.executable}'],
        text=True, capture_output=True, timeout=120)
    sortie = fait.stdout + fait.stderr
    lu = re.search(r'^kube-1\s*: ok=\d+\s+changed=(\d+)', sortie, re.M)
    vus = [x for x in (r / 'appels').read_text().splitlines() if x != 'rpm -q amazon-efs-utils']
    ok = (fait.returncode == rc and lu and int(lu[1]) == change and [v.split()[0] for v in vus] == list(appels)
          and contient in re.sub(r'\s+', ' ', sortie))
    print(f'{"ok   " if ok else "ECHEC"} {r.name} [{quoi}] rc={fait.returncode} changed={lu and lu[1]} appels={vus}', flush=True)
    if not ok:
        sys.exit(f'attendu rc={rc} changed={change} appels={list(appels)} texte={contient!r}\n{sortie[-5000:]}')


def photo():
    """Tout ce que la phase n'a pas le droit de toucher : montage (et son numéro), fstab, contenu et droits."""
    montages = [x for x in Path('/proc/self/mountinfo').read_text().splitlines() if ' /mnt/' in x]
    fichiers = [(str(p), p.lstat().st_mode, p.lstat().st_mtime_ns, p.lstat().st_uid) for p in [EFS, *sorted(EFS.rglob('*'))]
                if p.exists()]
    return montages, Path('/etc/fstab').read_bytes(), Path('/etc/fstab').stat().st_mtime_ns, fichiers


def dedans(r, cas):
    """Dans l'espace de noms du cas."""
    regler = lambda **regle: (r / 'regle.json').write_text(json.dumps(regle))
    fstab = lambda *lignes: Path('/etc/fstab').write_text(BASE + ''.join(x + '\n' for x in lignes))

    def monter(**regle):
        """Montage déjà en place avant la phase, avec un contenu."""
        (r / 'paquet').touch()
        EFS.mkdir(exist_ok=True)
        regler(**regle)
        subprocess.run(['/usr/sbin/mount.efs', f'{FS}:/', '/mnt/efs', '-o', '_netdev,tls'], check=True)
        (EFS / 'partage').mkdir(mode=0o2770)
        (EFS / 'partage/donnees').write_text('à garder')
        (EFS / 'partage/donnees').chmod(0o604)

    def refuse(quoi, contient):
        avant = photo()
        lancer(r, quoi, rc=2, contient=contient)
        assert photo() == avant, f'{quoi} : état modifié'

    regler()
    fstab()
    tout = ('dnf', 'systemctl', 'mount.efs')
    if cas == 'deja-montee':
        fstab(LIGNE)
        monter()
        avant = photo()
        lancer(r, 'état relevé sur les VM')
        lancer(r, 'second passage')
        monte = json.loads(next(Path('/run/efs').iterdir()).read_text())
        next(Path('/run/efs').iterdir()).write_text(json.dumps(monte | {'cmd': ['/usr/bin/stunnel', '/run/efs/stunnel-config.x']}))
        lancer(r, 'amazon-efs-utils 1.x, tunnel stunnel')
        assert photo() == avant, 'montage, fstab ou contenu modifié'
    elif cas == 'vierge':
        lancer(r, 'ni paquet, ni dossier, ni montage', change=4, appels=tout)
        assert Path('/etc/fstab').read_text() == f'{BASE}{LIGNE}\n' and EFS.is_mount()
        avant = photo()
        lancer(r, 'second passage')
        assert photo() == avant, 'second passage : état modifié'
        subprocess.run(['/usr/bin/umount', '/mnt/efs'], check=True)  # Par le test, comme un arrêt de la VM.
        lancer(r, 'fstab et dossier en place, montage absent', change=1, appels=('mount.efs',))
    elif cas == 'fstab-absent':
        monter()
        montage = photo()[0], photo()[3]
        lancer(r, 'montée à la main, absente de fstab', change=1, appels=('systemctl',))
        assert (photo()[0], photo()[3]) == montage and Path('/etc/fstab').read_text() == f'{BASE}{LIGNE}\n'
    elif cas == 'autre-source':
        fstab(LIGNE)
        for quoi, regle in (('NFS direct, sans tunnel', dict(source='10.0.0.50:/')), ('sous-dossier', dict(source='127.0.0.1:/app')),
                            ('autre système de fichiers', dict(fs='fs-00000000000000000')),
                            ('tunnel sans TLS', dict(cmd=['/usr/sbin/efs-proxy', '/run/efs/stunnel-config.x'])),
                            ('port inconnu de mount.efs', dict(port=20999))):
            shutil.rmtree('/run/efs', ignore_errors=True)
            monter(**regle)
            refuse(quoi, f"/mnt/efs n'est pas {FS} monté en TLS")
            subprocess.run(['/usr/bin/umount', '/mnt/efs'], check=True)
        shutil.rmtree('/run/efs')
        monter()
        subprocess.run(['/usr/bin/mount', '-t', 'tmpfs', 'autre', '/mnt/efs'], check=True)
        refuse('second montage par-dessus', 'monté en TLS')
    elif cas == 'fstab-different':
        for quoi, lignes in (('sans tls', [f'{FS}:/ /mnt/efs efs _netdev 0 0']), ('autre système', ['fs-1:/ /mnt/efs efs _netdev,tls 0 0']),
                             ('ligne en double', [LIGNE, LIGNE]), ('barre finale', [f'{FS}:/ /mnt/efs/ efs _netdev,tls 0 0']),
                             ('tabulations', [LIGNE.replace(' ', '\t')])):
            fstab(*lignes)
            refuse(quoi, 'fstab a une autre ligne pour /mnt/efs')
        fstab('# ' + LIGNE, f'{FS}:/ /mnt/efs-2 efs _netdev,tls 0 0')
        lancer(r, 'commentaire et point de montage voisin ignorés', change=4, appels=tout)
    elif cas == 'dossier-non-vide':
        EFS.mkdir()
        (EFS / '.cache').write_text('x')
        refuse('fichier caché', "n'est pas un dossier vide")
        (EFS / '.cache').rename('/mnt/ailleurs')
        EFS.rmdir()
        Path('/mnt/cible').mkdir()
        EFS.symlink_to('/mnt/cible')
        refuse('lien', "n'est pas un dossier vide")
        EFS.unlink()
        EFS.mkdir(mode=0o700)
        lancer(r, 'dossier vide existant', change=3, appels=tout)
        assert EFS.is_mount()
    elif cas == 'echec-montage':
        regler(mount='echec')
        lancer(r, 'mount.efs en échec', rc=2, change=3, contient='Failed to resolve', appels=tout)
        assert not EFS.is_mount()
        lancer(r, 'toujours en échec', rc=2, contient='Failed to resolve', appels=('mount.efs',))
        regler(cmd=['/usr/sbin/efs-proxy', 'x'])
        lancer(r, 'monté sans TLS', rc=2, change=1, contient='monté en TLS', appels=('mount.efs',))
        subprocess.run(['/usr/bin/umount', '/mnt/efs'], check=True)
        regler()
        lancer(r, 'panne réparée', change=1, appels=('mount.efs',))


CAS = ('deja-montee', 'vierge', 'fstab-absent', 'autre-source', 'fstab-different', 'dossier-non-vide', 'echec-montage')


def preparer(base, cas):
    r = base / cas
    for d in ('bin', 'sbin', 'etc', 'etc-w', 'mnt', 'run'):
        (r / d).mkdir(parents=True)
    (r / 'etc/fstab').touch()  # Masque celui de la machine, qui n'est ni lu ni modifié.
    shutil.copytree(ANSIBLE, r / 'ansible', ignore=shutil.ignore_patterns('tests', '__pycache__'))
    for outil in ('bin/rpm', 'bin/dnf', 'bin/systemctl', 'bin/findmnt', 'sbin/mount.efs'):
        (r / outil).write_text(f'#!{sys.executable}\nROOT = {str(r)!r}\n{DOUBLE}')
        (r / outil).chmod(0o755)
    # Seules substitutions : les facts d'une VM Amazon Linux et l'appel au module dnf, dont les arguments sont vérifiés.
    site = r / 'ansible/playbooks/site.yml'
    jeu, = yaml.safe_load(site.read_text())
    for i, tache in enumerate(jeu['pre_tasks']):
        if 'ansible.builtin.setup' in tache:
            jeu['pre_tasks'][i] = {'name': tache['name'], 'tags': tache['tags'], 'ansible.builtin.set_fact': {'ansible_facts': {
                'distribution': 'Amazon', 'distribution_major_version': '2023', 'architecture': 'aarch64', 'user_id': 'ec2-user',
                'all_ipv4_addresses': ['10.0.0.98']}}}
    site.write_text(yaml.safe_dump([jeu], sort_keys=False))
    role = r / 'ansible/roles/efs/tasks/main.yml'
    taches = yaml.safe_load(role.read_text())
    tache, = (t for t in taches if 'ansible.builtin.dnf' in t)
    assert tache.pop('ansible.builtin.dnf') == {'name': 'amazon-efs-utils', 'state': 'present', 'install_weak_deps': False}
    tache['ansible.builtin.command'] = {'argv': ['dnf', 'install', 'amazon-efs-utils']}
    role.write_text(yaml.safe_dump(taches, sort_keys=False))
    return r


def jouer(base, cas):
    r = preparer(base, cas)
    env = dict(os.environ, PATH=f'{r / "bin"}:{os.environ["PATH"]}', PLAYBOOK=shutil.which('ansible-playbook'), ANSIBLE_NOCOLOR='1',
               ANSIBLE_CONFIG=str(r / 'ansible/ansible.cfg'), ANSIBLE_HOME=str(r / 'home'), PYTHONDONTWRITEBYTECODE='1')
    montages = (f'mount -t overlay o -o lowerdir=/etc,upperdir={r}/etc,workdir={r}/etc-w /etc && '
                f'mount -t overlay o -o lowerdir={r}/sbin:/usr/sbin /usr/sbin && mount --bind {r}/mnt /mnt && mount --bind {r}/run /run')
    fait = subprocess.run(['unshare', '--user', '--map-root-user', '--mount', 'bash', '-c', f'{montages} && exec "$@"', 'bash', sys.executable,
                           __file__, '--dedans', str(r), cas], env=env, text=True, capture_output=True, timeout=900)
    print(fait.stdout + fait.stderr, end='', flush=True)
    return fait.returncode


def main():
    if sys.argv[1:2] == ['--dedans']:
        return dedans(Path(sys.argv[2]), sys.argv[3])
    if os.geteuid() == 0:
        sys.exit('Lancer ce test sans être root.')
    with TemporaryDirectory(prefix='efs-') as nom, ThreadPoolExecutor(4) as pool:
        codes = list(pool.map(lambda cas: jouer(Path(nom), cas), CAS))
    if any(codes):
        sys.exit(f'Cas en échec : {[c for c, rc in zip(CAS, codes) if rc]}')
    print(f'{len(CAS)} cas vérifiés.')


if __name__ == '__main__':
    main()
