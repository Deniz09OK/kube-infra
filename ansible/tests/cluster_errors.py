#!/usr/bin/env python3
"""Une panne de l'API, du CRI ou de sudo n'est jamais lue comme « rien », « absent » ou « arrêté » (cluster-noeud.sh).

Chaque contrôle est joué trois fois avec de faux kubectl, crictl... : en panne (refus exigé), vide (accepté) et occupé (refus).
Un autre script peut être donné en argument, pour comparer deux versions.
"""
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

SCRIPT = Path(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).resolve().parents[2] / 'scripts/cluster-noeud.sh').resolve()
# LU : ce que répond l'outil interrogé. PANNE : les outils en échec. Toute mutation est notée.
DOUBLES = r'''
NOEUD=kube-1 SHA=x DEPOT=x NOM=n
source "$SCRIPT"
sudo() {
  case " $PANNE " in *" $1 "* | *" sudo "*) echo "panne simulée de $1" >&2; return 1 ;; esac
  case $1 in
    kubectl) case "$*" in *' delete '* | *' scale '* | *' patch '* | *' apply '*) echo "MUTATION $*" >&2; return 0 ;; esac ;;
    crictl | ctr | ls | find) ;;
    *) return 1 ;;
  esac
  [ -z "$LU" ] || printf '%b\n' "$LU"
}
systemctl() {
  case " $PANNE " in *' systemctl '*) return 1 ;; esac
  case "$*" in *LoadState*) echo loaded ;; *) echo "$RUNTIME" ;; esac
}
pgrep() { case " $PANNE " in *' pgrep '*) return 3 ;; esac; [ -n "$SHIM" ]; }
attendre() { shift 2; "$@"; }
'''
CONTROLES = (  # défaut, appel, outil en panne, réponse « occupé »
    ('R1', 'revoquer', 'kubectl', 'secret/bootstrap-token-abcdef'),
    ('R1', 'sans_jeton', 'kubectl', 'secret/bootstrap-token-abcdef'),
    ('R2', 'geler_argocd', 'kubectl', None),
    ('R2', 'sans_controleur', 'kubectl', 'pod/argocd-application-controller-0'),
    ('R3', 'pods_restants 0', 'kubectl', 'pod/a'),
    ('R3', 'cri_actifs 0', 'crictl', 'a'),
    ('R3', 'cri_total 0', 'crictl', 'a'),
    ('R3', 'cri_total 0', 'ls', 'a'),
    ('R3', 'sans_reste', 'find', '/run/kube-sec65.token'),
    ('R3', 'vider_cri 0', 'crictl', 'a'),
)
echecs = 0


def jouer(defaut, quoi, appel, panne='', lu='', runtime='active', shim='', voulu=True, contient='', interdit='\0'):
    """voulu : l'appel doit-il réussir ?"""
    global echecs
    fait = subprocess.run(['bash', '-c', f'{DOUBLES}\n( set -euo pipefail; {appel} )'], text=True, capture_output=True, timeout=60,
                          env={'PATH': '/usr/bin:/bin', 'LC_ALL': 'C.UTF-8', 'SCRIPT': str(SCRIPT), 'PANNE': panne, 'LU': lu,
                               'RUNTIME': runtime, 'SHIM': shim})
    sortie = fait.stdout + fait.stderr
    ok = (fait.returncode == 0) == voulu and contient in sortie and interdit not in sortie
    echecs += not ok
    print(f'{"ok   " if ok else "ECHEC"} {defaut} {appel} [{quoi}] rc={fait.returncode} {" | ".join(sortie.split(chr(10)))[:150]}')


def restes(reprise):
    """R4 : vrais fichiers dans un espace de noms privé, où /run et /dev/shm sont neufs."""
    global echecs
    with TemporaryDirectory(prefix='restes-') as nom:
        passwd = Path(nom, 'passwd')
        passwd.write_text('root:x:0:0::/:/bin/sh\nec2-user:x:0:0::/:/bin/sh\n')
        fait = subprocess.run(
            ['unshare', '--user', '--map-root-user', '--mount', 'bash', '-c', f'''
mount -t tmpfs none /run && mount -t tmpfs none /dev/shm && mount --bind {passwd} /etc/passwd || exit 99
NOEUD=kube-1 SHA=x DEPOT=x; source "$SCRIPT"; sudo() {{ "$@"; }}; set +e; umask 077
mkdir -m 0700 /run/kube-sec65-transfer.abcdef /run/kube-sec65-gitops.abcdef /dev/shm/kube-sec65-ansible.abcdef
echo session >/run/kube-sec65-gitops.abcdef/entete; {reprise}
( nettoyer_transfert ); echo "rc=$? restes=[$(ls /run /dev/shm | grep kube)]"'''],
            text=True, capture_output=True, timeout=60, env={'PATH': '/usr/bin:/bin', 'LC_ALL': 'C.UTF-8', 'SCRIPT': str(SCRIPT)})
    sortie = fait.stdout + fait.stderr
    attendu = ('À examiner à la main', 'inconnu', 'rc=1') if reprise else ('rc=0 restes=[]',)
    ok = all(texte in sortie for texte in attendu)
    echecs += not ok
    print(f'{"ok   " if ok else "ECHEC"} R4 nettoyer_transfert [{"reste inconnu nommé" if reprise else "restes connus"}] {sortie.strip()}')


for defaut, appel, outil, occupe in CONTROLES:
    jouer(defaut, f'{outil} en panne', appel, panne=outil, voulu=False, interdit='MUTATION')
    jouer(defaut, 'vide', appel)
    if occupe:
        jouer(defaut, 'occupé', appel, lu=occupe, voulu=False)
jouer('R2', 'kubectl en panne', 'argocd_installer', panne='kubectl', voulu=False, interdit='MUTATION')
jouer('R3', 'sudo en panne', 'sonde', panne='sudo', voulu=False, interdit='@SONDE')
jouer('R3', 'systemctl en panne', 'sonde', panne='systemctl', voulu=False, interdit='@SONDE')
for quoi, options, attendu in (
        ('ctr en panne', dict(panne='ctr', voulu=False, interdit='@CONTENEURS 0'), ''),
        ('vide', {}, '@CONTENEURS 0'), ('occupé', dict(lu='a\\nb'), '@CONTENEURS 2'),
        ('containerd en échec', dict(runtime='failed'), '@CONTENEURS inconnu'),
        ('containerd arrêté', dict(runtime='inactive'), '@CONTENEURS 0'),
        ('containerd arrêté, conteneur vivant', dict(runtime='inactive', shim='x'), '@CONTENEURS inconnu'),
        ('pgrep en panne', dict(runtime='inactive', panne='pgrep', voulu=False, interdit='@CONTENEURS 0'), '')):
    jouer('R3', quoi, 'sonde_conteneurs', contient=attendu, **options)
restes('')
restes('echo >/run/kube-sec65-inconnu')
if echecs:
    sys.exit(f'{echecs} contrôle(s) en échec.')
print('Aucune panne lue comme un état vide.')
