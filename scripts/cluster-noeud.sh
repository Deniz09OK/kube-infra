#!/bin/bash
# Étapes exécutées SUR une VM, dans une session SSM ouverte par cluster.py.
# cluster.py ajoute les variables publiques (NOEUD, SHA, DEPOT...) avant ce texte et le nom d'une fonction après.
# Les lignes « @CLE valeur » sont relues par cluster.py. Jamais de jeton, de clé privée ni de kubeconfig en clair ici.
# shellcheck disable=SC2153,SC2154,SC2317  # variables et fonctions appelées par cluster.py
set -euo pipefail
umask 077

D=/home/ec2-user/sec65
S=$D/src-$SHA
ETAT=/var/lib/kube-sec65
MARQUEURS='/etc/kubernetes/admin.conf /etc/kubernetes/super-admin.conf /etc/kubernetes/kubelet.conf
/etc/kubernetes/bootstrap-kubelet.conf /etc/kubernetes/manifests/kube-apiserver.yaml
/etc/kubernetes/manifests/kube-controller-manager.yaml /etc/kubernetes/manifests/kube-scheduler.yaml
/etc/kubernetes/manifests/etcd.yaml /etc/kubernetes/pki/ca.crt /etc/kubernetes/pki/ca.key /var/lib/etcd/member
/var/lib/kubelet/config.yaml /var/lib/kubelet/kubeadm-flags.env /var/lib/kubelet/pki/kubelet-client-current.pem
/var/lib/cni/networks'

k() { sudo kubectl --kubeconfig=/etc/kubernetes/admin.conf --cache-dir=/dev/null "$@"; }
cri() { sudo crictl -r unix:///run/containerd/containerd.sock -i unix:///run/containerd/containerd.sock "$@"; }

# attendre <essais> <pause> <commande...> : attend un état en lecture seule, ne relance aucune action.
attendre() {
  local n=$1 pause=$2 i; shift 2
  for ((i = 0; i < n; i++)); do "$@" && return 0; sleep "$pause"; done
  echo "attente dépassée : $*"; return 1
}

# Une commande en échec n'est jamais lue comme « zéro », « absent » ou « arrêté » : sa sortie passe d'abord par une
# variable, avec son code retour. « $(commande) » dans un test, un echo ou une boucle for perdrait ce code.

# lignes <commande...> : nombre de lignes affichées, ou échec si la commande échoue.
lignes() {
  local sortie
  sortie=$("$@") || return 1
  if [ -z "$sortie" ]; then echo 0; else wc -l <<<"$sortie"; fi
}
# nombre <n> <commande...> : vrai si la commande réussit et affiche exactement n lignes.
nombre() {
  local lu voulu=$1; shift
  lu=$(lignes "$@") || return 1
  [ "$lu" = "$voulu" ]
}
# present <objet> : 0 présent, 1 absent. Arrête l'étape si l'API ne répond pas.
present() {
  local lu
  lu=$(k get "$@" --ignore-not-found -o name) || { echo "API illisible : présence de $* inconnue."; exit 1; }
  [ -n "$lu" ]
}
# tourne <options de pgrep...> : 0 trouvé, 1 aucun processus. Arrête l'étape si pgrep échoue.
tourne() {
  local rc=0
  pgrep "$@" >/dev/null || rc=$?
  if ((rc > 1)); then echo "pgrep en échec (rc=$rc)."; exit 1; fi
  return "$rc"
}
JETONS=(-n kube-system get secrets --field-selector type=bootstrap.kubernetes.io/token -o name)

# ---------------------------------------------------------------- lecture seule

sonde() {
  local lu marqueurs
  lu=$(cat /proc/sys/kernel/random/boot_id); echo "@BOOT $lu"
  lu=$(date +%s); echo "@EPOCH $lu"
  # shellcheck disable=SC2016,SC2086  # développé par le shell root ; un argument par chemin
  marqueurs=$(sudo sh -c 'for m; do if [ -e "$m" ] || [ -L "$m" ]; then echo "@MARQUEUR $m"; fi; done' sh $MARQUEURS)
  echo "$marqueurs"
  lu=$(systemctl show -p ActiveState --value kubelet.service); echo "@KUBELET $lu"
  lu=$(systemctl show -p LoadState --value kubelet.service); echo "@UNITE $lu"
  if command -v kubeadm >/dev/null; then lu=$(kubeadm version -o short); echo "@VERSION $lu"; fi
  sudo ss -ltnH | awk '{print $4}' | sed -nE 's/.*:(6443|2379|2380|10250)$/@PORT \1/p' | sort -u
  sonde_conteneurs
  sudo find /run /dev/shm -maxdepth 1 -name 'kube-sec65*' -printf '@RESTE %p\n'
  # Une phase dont la session est coupée peut continuer : Ansible, kubeadm, la transaction SEC-65 ou rpm.
  if tourne -f 'ansible-playbook|kubeadm (init|join|reset)|SEC-65 teardown transaction|rpm -e '; then echo '@OCCUPE oui'; fi
  if sudo test -L "$D/src"; then lu=$(sudo readlink "$D/src"); echo "@SRC $lu"; fi
  sonde_campagne
  sonde_paquets
  if [[ $marqueurs == *' /etc/kubernetes/admin.conf'* ]]; then sonde_api; fi
  if [ "$NOEUD" = kube-1 ]; then
    if curl -fsSIL --max-time 20 -o /dev/null "https://codeload.github.com/$DEPOT/tar.gz/$SHA"; then echo '@PUBLIE oui'; fi
  fi
  echo '@SONDE finie'
}

# @CONTENEURS <n>, ou « inconnu » : seul un runtime actif, absent, ou arrêté sans aucun shim permet de conclure.
sonde_conteneurs() {
  local etat unite n
  etat=$(systemctl show -p ActiveState --value containerd.service)
  unite=$(systemctl show -p LoadState --value containerd.service)
  if [ "$etat" = active ]; then
    n=$(lignes sudo ctr -n k8s.io containers ls -q)
    echo "@CONTENEURS $n"
  elif [ "$unite" != not-found ] && [ "$etat" != inactive ]; then echo '@CONTENEURS inconnu'
  elif tourne -x containerd-shim; then echo '@CONTENEURS inconnu'
  else echo '@CONTENEURS 0'; fi
}

# Une remise à nu serait-elle refusée par rpm ? « --test » sans root : rien n'est écrit. La vraie phase refait ce test.
sonde_paquets() {
  local tous nom sortie noms=()
  if ! command -v rpm >/dev/null; then echo '@RPM inconnu, rpm introuvable'; return; fi
  tous=$(rpm -qa --qf '%{NAME}\n')
  for nom in kubeadm kubelet kubectl cri-tools kubernetes-cni containerd runc; do
    if grep -qx "$nom" <<<"$tous"; then noms+=("$nom"); fi
  done
  if ((${#noms[@]} == 0)); then echo '@RPM ok'
  elif sortie=$(LC_ALL=C rpm -e --test "${noms[@]}" 2>&1); then echo '@RPM ok'
  else echo "@RPM refus, $(tr '\n\t' '  ' <<<"$sortie")"; fi
}

# Journaux de campagne et plan qui leur correspond (le plan et les reçus sont publics).
sonde_campagne() {
  sudo python3 -I - "$ETAT" "$D" "$NOEUD" <<'PY'
import base64, glob, hashlib, json, os, sys
etat, depot, noeud = sys.argv[1:]
def lire(nom):
    try:
        return open(os.path.join(etat, nom), encoding='ascii').read()
    except FileNotFoundError:
        return None
print('@DOSSIER', 'oui' if os.path.isdir(etat) else 'non')
print('@CLE', 'oui' if os.path.exists(etat + '/attest.key') else 'non')
for cle, nom in (('@JOURNAL', 'teardown.log'), ('@NU', 'wipe.log')):
    texte = lire(nom)
    fini = texte is not None and texte.endswith('\n') and texte.splitlines()[-1] == 'COMPLETE'
    print(cle, 'absent' if texte is None else 'termine' if fini else 'ouvert')
entete = (lire('teardown.log') or '').split('\n')[0]
b64 = lambda v: base64.b64encode(json.dumps(v).encode()).decode()
def lignee(plan):  # Le plan, puis ceux dont il renouvelle la fenêtre.
    while plan:
        yield plan
        plan = plan.get('renews')
def empreinte(plan):
    return hashlib.sha256(json.dumps(plan, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode()).hexdigest()
for nom in sorted(glob.glob(depot + '/plan-*.json')):
    try:
        plan = json.load(open(nom))['sec65_old_lab']
    except (ValueError, KeyError):
        continue
    if entete in ['BEGIN %s %s' % (empreinte(p), noeud) for p in lignee(plan)]:
        print('@PLAN', b64(plan))
        recus = depot + '/recus-%s.json' % plan['run_id']
        if os.path.exists(recus):
            print('@RECUS', b64(json.load(open(recus))['sec65_worker_receipts']))
        break
PY
}

# Noms seulement : la sortie tabulaire de kubectl ne rapatrie pas les valeurs des Secrets.
sonde_api() {
  local pv pvc cles
  pv=$(k --request-timeout=8s get pv --no-headers)
  pvc=$(k --request-timeout=8s get pvc -A --no-headers)
  cles=$(k --request-timeout=8s get secrets -A --show-labels --no-headers)
  awk 'NF {print "@DONNEE pv/" $1}' <<<"$pv"
  awk 'NF {print "@DONNEE pvc/" $1 "/" $2}' <<<"$pvc"
  awk '$2 ~ /^sealed-secrets-key/ || $NF ~ /sealedsecrets.bitnami.com\/sealed-secrets-key=/ {print "@DONNEE sealed-secrets-key/" $1 "/" $2}' <<<"$cles"
  # Ce que l'inventaire ci-dessus ne protège pas. Le JSON des pods reste sur la VM, seuls des noms et chemins sortent.
  k --request-timeout=8s get pods -A -o json | python3 -I -c '
import json, sys
for p in json.load(sys.stdin)["items"]:
    if p["metadata"]["namespace"] == "kube-system":
        continue
    for v in p["spec"].get("volumes", []):
        for sorte in {"hostPath", "emptyDir", "nfs"} & set(v):
            print("@LOCAL %s/%s %s %s" % (p["metadata"]["namespace"], p["metadata"]["name"], sorte, (v[sorte] or {}).get("path", v["name"])))'
  k --request-timeout=8s get nodes -o 'jsonpath={range .items[*]}{"@NOM "}{.status.addresses[?(@.type=="InternalIP")].address}{" "}{.metadata.name}{"\n"}{end}'
  echo '@API lue'
}

# ---------------------------------------------------------------- dépôt du code et d'Ansible

deposer() {
  local manque=()
  command -v jq >/dev/null || manque+=(jq)
  command -v python3.13 >/dev/null || manque+=(python3.13)
  if ((${#manque[@]})); then sudo dnf install -y -q --setopt=install_weak_deps=False "${manque[@]}"; fi
  sudo install -d -o ec2-user -g ec2-user -m 0700 "$D"
  sudo -u ec2-user -H bash -s -- "$D" "$SHA" "$MANIFESTE" "$DEPOT" <<'FIN'
set -euo pipefail; umask 077; D=$1 SHA=$2 MANIFESTE=$3 DEPOT=$4; cd "$D"
neuf=$(mktemp -d "$D/extrait.XXXXXX"); trap 'rm -rf "$neuf"' EXIT
curl -fsSL "https://codeload.github.com/$DEPOT/tar.gz/$SHA" | tar -xz --strip-components=1 -C "$neuf"
lu=$(cd "$neuf" && find . -type f -printf '%P\0' | LC_ALL=C sort -z | LC_ALL=C xargs -0 sha256sum | sha256sum | cut -c1-64)
[ "$lu" = "$MANIFESTE" ] || { echo "Le code téléchargé diffère du dépôt local au même SHA."; exit 1; }
rm -rf "src-$SHA"; mv "$neuf" "src-$SHA"; ln -sfn "src-$SHA" src
# Un environnement par liste de paquets : le témoin « complet » n'existe qu'après une installation entière.
venv=venv-$(sha256sum "src/ansible/requirements.txt" | cut -c1-12)
if ! [ -e "$venv/complet" ]; then
  rm -rf "$venv"; python3.13 -m venv "$venv"
  "$venv/bin/pip" install -q --disable-pip-version-check --require-hashes --only-binary=:all: -r src/ansible/requirements.txt
  touch "$venv/complet"
fi
ln -sfn "$venv" venv-actif
cd src; ANSIBLE_CONFIG=$PWD/ansible/ansible.cfg "$D/venv-actif/bin/ansible-playbook" --syntax-check ansible/playbooks/site.yml
FIN
}

# phase <tag> : une phase de site.yml, en ec2-user, avec le plan et les reçus s'il y en a.
phase() {
  sudo -u ec2-user -H bash -s -- "$D" "$SHA" "$NOEUD" "$1" "$PLAN" "$RECUS" "$RUN_ID" "$EMPREINTE_CA" <<'FIN'
set -euo pipefail; umask 077; D=$1 SHA=$2 NOEUD=$3 TAG=$4 PLAN=$5 RECUS=$6 RUN_ID=$7 CA=$8
[ "$(readlink "$D/src")" = "src-$SHA" ] || { echo "Le code déposé sur $NOEUD n'est pas $SHA."; exit 1; }
cd "$D/src"; args=()
if [ -n "$PLAN" ]; then
  # Les reçus sont liés au plan : jamais d'anciens reçus à côté d'un plan renouvelé, ni de fichier à moitié écrit.
  rm -f "$D/recus-$RUN_ID.json"
  base64 -d <<<"$PLAN" > "$D/.plan"; mv "$D/.plan" "$D/plan-$RUN_ID.json"
  base64 -d <<<"$RECUS" > "$D/.recus"; mv "$D/.recus" "$D/recus-$RUN_ID.json"
  args=(-e "@$D/plan-$RUN_ID.json" -e "@$D/recus-$RUN_ID.json")
fi
if [ -n "$CA" ]; then args+=(-e "kube_discovery_ca_hash=sha256:$CA"); fi
export ANSIBLE_CONFIG=$PWD/ansible/ansible.cfg ANSIBLE_NOCOLOR=1 PYTHONWARNINGS=ignore
ANSIBLE_LOCAL_TEMP=$(mktemp -d /dev/shm/kube-sec65-ansible.XXXXXX); trap 'rm -rf "$ANSIBLE_LOCAL_TEMP"' EXIT
export ANSIBLE_LOCAL_TEMP ANSIBLE_REMOTE_TEMP=$ANSIBLE_LOCAL_TEMP/remote; mkdir -m 0700 "$ANSIBLE_REMOTE_TEMP"
"$D/venv-actif/bin/ansible-playbook" ansible/playbooks/site.yml --limit "$NOEUD" --tags "$TAG" "${args[@]}" 2>&1
FIN
}

# Ansible tourne sur la VM et se teste lui-même : ce n'est pas un ping depuis le poste. Lit l'inventaire déposé, sans exiger
# le SHA local, pour que tout membre de l'équipe puisse le lancer.
ping_ansible() {
  sudo -u ec2-user -H bash -s -- "$D" "$NOEUD" <<'FIN'
set -euo pipefail; umask 077; D=$1 NOEUD=$2
[ -x "$D/venv-actif/bin/ansible" ] || { echo "Ansible absent de $NOEUD : « reconstruire » l'installe."; exit 1; }
cd "$D/src"; export ANSIBLE_CONFIG=$PWD/ansible/ansible.cfg ANSIBLE_NOCOLOR=1 PYTHONWARNINGS=ignore
ANSIBLE_LOCAL_TEMP=$(mktemp -d /dev/shm/kube-sec65-ansible.XXXXXX); trap 'rm -rf "$ANSIBLE_LOCAL_TEMP"' EXIT
export ANSIBLE_LOCAL_TEMP ANSIBLE_REMOTE_TEMP=$ANSIBLE_LOCAL_TEMP/remote; mkdir -m 0700 "$ANSIBLE_REMOTE_TEMP"
"$D/venv-actif/bin/ansible" "$NOEUD" -m ping 2>&1
FIN
}

# Clé de signature de la campagne (créée une fois, reste sur la VM) et identité publique de l'hôte.
cles() {
  local pub boot uuid racine ca heure
  sudo test ! -e "$ETAT/teardown.log"
  sudo test -d "$ETAT" || sudo mkdir -m 0700 "$ETAT"
  sudo test -e "$ETAT/attest.key" ||
    sudo sh -c "umask 077; set -C; /usr/bin/openssl genpkey -algorithm ED25519 > $ETAT/attest.key"
  pub=$(sudo /usr/bin/openssl pkey -in "$ETAT/attest.key" -pubout -outform DER | base64 -w0)
  boot=$(cat /proc/sys/kernel/random/boot_id)
  uuid=$(sudo cat /sys/class/dmi/id/product_uuid | tr A-F a-f)
  racine=$(findmnt -no MAJ:MIN / | tr -d ' ')
  ca=$(sudo sha256sum /etc/kubernetes/pki/ca.crt | cut -c1-64)
  heure=$(date +%s)
  printf '@%s %s\n' PUB "$pub" BOOT "$boot" UUID "$uuid" RACINE "$racine" CA "$ca" EPOCH "$heure"
}

# ---------------------------------------------------------------- libération native de l'ancien cluster

geler_argocd() {
  local app apps
  if ! present crd applications.argoproj.io; then echo 'Argo CD absent.'; return; fi
  k -n argocd scale statefulset/argocd-application-controller deployment/argocd-applicationset-controller --replicas=0
  attendre 40 3 sans_controleur
  apps=$(k -n argocd get applications.argoproj.io -o name)
  for app in $apps; do
    k -n argocd patch "$app" --type=merge -p '{"metadata":{"finalizers":null}}'
    k -n argocd delete "$app" --cascade=orphan --timeout=30s
  done
  k get applications.argoproj.io,applicationsets.argoproj.io -A -o json | jq -e '.items | length == 0'
}
sans_controleur() {
  local pods
  pods=$(k -n argocd get pods -o name) || return 1
  ! grep -E 'application-controller|applicationset-controller' <<<"$pods"
}

# liberer <nœuds exclus des DaemonSets, en JSON> : cordon, drain (workers), puis retrait des DaemonSets.
liberer() {
  local ns type nom lu reste=0 patch
  # L'exclusion des DaemonSets repose sur ce label.
  lu=$(k get node "$NOM" -o 'jsonpath={.metadata.labels.kubernetes\.io/hostname}')
  [ "$lu" = "$NOM" ]
  k get deployments,statefulsets -A -o json |
    jq -r '.items[] | select(.metadata.namespace != "kube-system") | [.metadata.namespace, .kind, .metadata.name] | @tsv' |
    while read -r ns type nom; do k -n "$ns" scale "$type/$nom" --replicas=0 </dev/null; done
  k cordon "$NOM"
  if [ "$NOEUD_VISE" = kube-1 ]; then
    k -n kube-system scale deployment coredns calico-kube-controllers --replicas=0
    attendre 40 3 sans_replicaset
    reste=4  # Les quatre pods statiques.
  else
    k drain "$NOM" --ignore-daemonsets --delete-emptydir-data --timeout=180s
  fi
  patch=$(jq -nc --argjson n "$1" '{spec: {updateStrategy: {type: "OnDelete", rollingUpdate: null}, template: {spec: {affinity:
    {nodeAffinity: {requiredDuringSchedulingIgnoredDuringExecution: {nodeSelectorTerms: [{matchExpressions:
    [{key: "kubernetes.io/hostname", operator: "NotIn", values: $n}]}]}}}}}}}')
  k get daemonsets -A -o json | jq -r '.items[] | [.metadata.namespace, .metadata.name] | @tsv' |
    while read -r ns nom; do k -n "$ns" patch daemonset "$nom" --type=merge -p "$patch" </dev/null; done
  attendre 60 3 pods_restants "$reste"
}
sans_replicaset() { k get pods -A -o json | jq -e '[.items[] | select(.metadata.ownerReferences[0].kind == "ReplicaSet")] | length == 0' >/dev/null; }
pods_restants() { nombre "$1" k get pods -A --field-selector "spec.nodeName=$NOM" -o name; }

# vider_cri <n> : exige n pods actifs (0 worker, 4 kube-1), puis retire seulement les restes arrêtés, sans force.
vider_cri() {
  attendre 30 2 cri_actifs "$1"
  # Le kubelet peut retirer le même reste au même moment : seul l'état final, exigé ensuite, fait foi.
  local reste restes
  restes=$(cri ps -aq --state exited)
  for reste in $restes; do cri rm "$reste" || true; done
  restes=$(cri pods -q --state notready)
  for reste in $restes; do cri rmp "$reste" || true; done
  attendre 40 2 cri_total "$1"
}
cri_actifs() { nombre "$1" cri pods -q --state ready && nombre "$1" cri ps -q; }
cri_total() { nombre "$1" cri pods -q && nombre "$1" cri ps -aq && nombre "$1" sudo ls -A /var/lib/kubelet/pods; }

# teardown-control-plane ne contrôle la série d'etcd qu'une fois les workers partis : la vérifier avant.
serie_etcd() {
  local pki=/etc/kubernetes/pki/etcd vu voulu id
  case $1 in 1.37.4) voulu=3.7. ;; 1.30.14) voulu=3.5. ;; *) echo "version $1 non prise en charge"; return 1 ;; esac
  id=$(cri ps -q --name '^etcd$')
  vu=$(cri exec "$id" etcdctl --endpoints=https://127.0.0.1:2379 --cacert=$pki/ca.crt \
    --cert=$pki/healthcheck-client.crt --key=$pki/healthcheck-client.key endpoint status -w json | jq -r '.[].Status.version')
  echo "etcd $vu, attendu $voulu*"
  [ "$(wc -l <<<"$vu")" = 1 ] && [[ $vu == "$voulu"* ]]
}

# ---------------------------------------------------------------- join : le jeton ne voyage que chiffré

paire() {
  sudo sh -c 'set -eu; umask 077; d=$(mktemp -d /run/kube-sec65-transfer.XXXXXX); cd "$d"
    openssl req -x509 -newkey rsa:3072 -noenc -sha256 -days 1 -subj /CN=sec65-join -keyout worker.key -out worker.crt 2>/dev/null
    cat worker.crt'
}

# Le jeton quitte kube-1 dans une enveloppe que seul le worker ouvre ; le fichier en clair est retiré dans tous les cas.
enveloppe() {
  sudo sh -s -- "$CERTIFICAT" <<'FIN'
set -eu; umask 077; d=$(mktemp -d /run/kube-sec65-transfer.XXXXXX); trap 'rm -rf "$d" /run/kube-sec65.token' EXIT
printf %s "$1" | base64 -d > "$d/worker.crt"
openssl cms -encrypt -binary -aes-256-gcm -outform PEM -recip "$d/worker.crt" -keyopt rsa_padding_mode:oaep -keyopt rsa_oaep_md:sha256 \
  -in /run/kube-sec65.token -out "$d/enveloppe.pem"
cat "$d/enveloppe.pem"
FIN
  local ca
  ca=$(sudo openssl x509 -in /etc/kubernetes/pki/ca.crt -noout -pubkey | openssl pkey -pubin -outform DER | openssl dgst -sha256 -r | cut -c1-64)
  echo "@CA $ca"
}

deposer_jeton() {
  sudo sh -s -- "$ENVELOPPE" <<'FIN'
set -eu; umask 077; enveloppe=$1; set -- /run/kube-sec65-transfer.*; [ $# = 1 ]; cd "$1"; test ! -e /run/kube-sec65.token
printf %s "$enveloppe" | base64 -d > enveloppe.pem
openssl cms -decrypt -binary -inform PEM -recip worker.crt -inkey worker.key -in enveloppe.pem -out clair
mv -n -- clair /run/kube-sec65.token; test ! -e clair
stat -c '%U:%G %a' /run/kube-sec65.token
cd /; rm -rf "$1"
FIN
}

# Reprise : retire uniquement nos fichiers temporaires, au nom, au propriétaire et aux droits attendus, sans lien.
# Tout le reste, dont une config de join oubliée, est nommé et reste à examiner.
nettoyer_transfert() {
  sudo sh -s <<'FIN'
set -eu
for p in /run/kube-sec65-join-* /run/kube-sec65-init.yml; do
  if [ -e "$p" ] || [ -L "$p" ]; then echo "À examiner à la main : $p"; exit 1; fi
done
# transfer : clé de join ; gitops : session Argo CD ; ansible : dossier temporaire d'une phase coupée.
find /run -maxdepth 1 \( -name 'kube-sec65-transfer.??????' -o -name 'kube-sec65-gitops.??????' \) -type d -user root -perm 0700 -exec rm -rf {} +
find /dev/shm -maxdepth 1 -name 'kube-sec65-ansible.??????' -type d -user ec2-user -perm 0700 -exec rm -rf {} +
find /run -maxdepth 1 -name kube-sec65.token -type f -user root -perm 0600 -links 1 -delete
restes=$(find /run /dev/shm -maxdepth 1 -name 'kube-sec65*')
if [ -n "$restes" ]; then echo "À examiner à la main : $restes"; exit 1; fi
FIN
}

revoquer() {
  local s jetons
  jetons=$(k "${JETONS[@]}")
  for s in $jetons; do
    k -n kube-system delete "$s" >/dev/null; echo 'un jeton de join révoqué'
  done
  sans_jeton
}

# ---------------------------------------------------------------- Argo CD, épinglé au SHA, sans prune

argocd_installer() {
  local apps
  if present crd applications.argoproj.io; then
    apps=$(k get applications.argoproj.io -A -o json | jq -r '.items[] | .metadata.name + "@" + .spec.source.targetRevision')
    [ -z "$apps" ] || [ "$apps" = "kube-infra@$SHA" ] || { echo "Applications inattendues : $apps"; return 1; }
  fi
  k apply --server-side --field-manager=argocd-controller -k "$S/base/argocd"
  k wait --for=condition=Established --timeout=120s \
    crd/applications.argoproj.io crd/applicationsets.argoproj.io crd/appprojects.argoproj.io
  k -n argocd rollout status deployment/argocd-repo-server --timeout=300s
  k -n argocd rollout status statefulset/argocd-application-controller --timeout=300s
  k -n argocd rollout status deployment/argocd-server --timeout=300s
  k apply --server-side --field-manager=argocd-controller -f "$S/base/argocd/appproject.yaml"
  sudo sed "s/SEC65_CANDIDATE_SHA/$SHA/" "$S/base/argocd/applications.yaml" | k apply --server-side -f -
  attendre 60 5 app_comparee
}
app_comparee() {
  case $(k -n argocd get application kube-infra -o 'jsonpath={.status.sync.status}') in Synced | OutOfSync) ;; *) return 1 ;; esac
}

argocd_synchroniser() {
  sudo bash -s -- "$SHA" "$S" "$DEPOT" <<'FIN'
set -euo pipefail; umask 077; SHA=$1 S=$2 DEPOT=$3
export KUBECONFIG=/etc/kubernetes/admin.conf
W=$(mktemp -d /run/kube-sec65-gitops.XXXXXX); trap 'rm -rf "$W"' EXIT; cd "$W"
app() { kubectl -n argocd get application kube-infra -o json; }
prete() {
  app | jq -e --arg sha "$SHA" --arg depot "https://github.com/$DEPOT.git" '.spec.project == "kube-infra" and .spec.sources == null and
    .spec.source == {targetRevision: $sha, path: "base", repoURL: $depot} and
    .spec.destination == {server: "https://kubernetes.default.svc", namespace: "argocd"} and .spec.syncPolicy.automated == null and
    (.spec.syncPolicy.syncOptions | sort) == ["ClientSideApplyMigration=false", "CreateNamespace=true", "ServerSideApply=true"] and
    .operation == null and .metadata.deletionTimestamp == null and
    (.status.operationState.phase | . != "Running" and . != "Terminating")' >/dev/null
}
a_jour() {
  app | jq -e --arg sha "$SHA" '.status.sync.status == "Synced" and .status.sync.revision == $sha and
    .status.health.status == "Healthy"' >/dev/null
}
prete || { echo "L'Application kube-infra n'est pas dans l'état attendu."; exit 1; }
if a_jour; then echo "kube-infra déjà Synced et Healthy à $SHA."; exit 0; fi

# Mot de passe et jeton de session : fichiers root 0600 sur tmpfs, jamais en argument ni affichés.
# Argo CD garde son certificat autosigné dans argocd-secret : lu par l'API Kubernetes, il authentifie le serveur.
ip=$(kubectl -n argocd get service argocd-server -o 'jsonpath={.spec.clusterIP}')
kubectl -n argocd get secret argocd-secret -o json | jq -er '.data["tls.crt"] | @base64d' > argocd.crt
api=https://argocd-server.argocd.svc/api/v1
argo() { curl -sSf --cacert argocd.crt --connect-to "argocd-server.argocd.svc:443:$ip:443" "$@"; }
kubectl -n argocd get secret argocd-initial-admin-secret -o json |
  jq '{username: "admin", password: (.data.password | @base64d)}' > login
argo "$api/session" -H 'Content-Type: application/json' -d @login | jq -r '"Authorization: Bearer " + .token' > entete
rm -f login

# Contrôle SSA sans force de tous les objets rendus par Argo CD à ce SHA.
argo -H @entete "$api/applications/kube-infra/manifests?revision=$SHA" | jq -c '.manifests[] | fromjson' > candidat.jsonl
jq -c 'select(.kind == "Namespace" or .kind == "CustomResourceDefinition")' candidat.jsonl | while read -r objet; do
  nom=$(jq -r '(.kind | ascii_downcase) + "/" + .metadata.name' <<<"$objet")
  vu=$(kubectl get "$nom" --ignore-not-found -o name </dev/null)
  [ -n "$vu" ] || kubectl apply --server-side --field-manager=argocd-controller -f - <<<"$objet"
done
kubectl wait --for=condition=Established --timeout=60s crd --all >/dev/null
python3 "$S/scripts/sec65-ssa-preflight.py" --kubeconfig "$KUBECONFIG" --context kubernetes-admin@kubernetes \
  --sha256 "$(sha256sum < candidat.jsonl | cut -c1-64)" candidat.jsonl
prete || { echo "L'Application a changé pendant le contrôle."; exit 1; }

argo -H @entete -H 'Content-Type: application/json' -X POST "$api/applications/kube-infra/sync" \
  -d "{\"revision\":\"$SHA\",\"prune\":false,\"dryRun\":false}" >/dev/null
rm -f entete
for _ in $(seq 100); do
  if a_jour; then echo "kube-infra Synced et Healthy à $SHA."; exit 0; fi
  case $(app | jq -r '.status.operationState.phase') in Failed | Error) break ;; esac
  sleep 5
done
app | jq '{sync: .status.sync.status, sante: .status.health.status, operation: .status.operationState.phase, message: .status.operationState.message}'
exit 1
FIN
}

# ---------------------------------------------------------------- recette

# verifier <libellé> <commande...> : note chaque contrôle, sans s'arrêter au premier.
ECHECS=0
verifier() {
  local quoi=$1; shift
  if "$@" >/dev/null 2>&1; then echo "OK    $quoi"; else echo "ECHEC $quoi"; ECHECS=$((ECHECS + 1)); fi
}

recette_cluster() {
  local d
  verifier "3 nœuds Ready en v$VERSION aux bonnes IP" noeuds_conformes
  for d in daemonset/calico-node deployment/calico-kube-controllers deployment/coredns daemonset/kube-proxy; do
    verifier "$d disponible" k -n kube-system rollout status "$d" --timeout=180s
  done
  verifier 'tous les pods prêts' attendre 24 5 pods_prets
  verifier "Argo CD : kube-infra Synced et Healthy à $SHA, sans auto-sync" app_conforme
  verifier 'aucun jeton de join valide' sans_jeton
  verifier 'Headlamp répond en interne' headlamp_repond
  [ "$ECHECS" = 0 ]
}
noeuds_conformes() {
  k get nodes -o json | jq -e --argjson ip "$ADRESSES" --arg v "v$VERSION" '[.items[] | select(
    .status.nodeInfo.kubeletVersion == $v and any(.status.conditions[]; .type == "Ready" and .status == "True") and (.spec.unschedulable | not)) |
    {(.metadata.name): (.status.addresses[] | select(.type == "InternalIP").address)}] | add == $ip'
}
pods_prets() {
  k get pods -A -o json | jq -e '.items | length > 0 and all(.status.phase == "Succeeded" or
    (.status.phase == "Running" and all(.status.containerStatuses[]; .ready)))'
}
app_conforme() {
  k -n argocd get application kube-infra -o json | jq -e --arg sha "$SHA" '.spec.source.targetRevision == $sha and .spec.syncPolicy.automated == null and
    .status.sync.status == "Synced" and .status.sync.revision == $sha and .status.health.status == "Healthy"'
}
sans_jeton() { nombre 0 k "${JETONS[@]}"; }
headlamp_repond() { curl -fsS -m 10 "http://$(k -n headlamp get service headlamp -o 'jsonpath={.spec.clusterIP}'):4466/"; }

recette_hote() {
  verifier 'aucun jeton, clé ni fichier de transfert dans /run et /dev/shm' sans_reste
  verifier 'EFS monté sur /mnt/efs' findmnt -t nfs4 /mnt/efs
  verifier 'agent SSM, containerd et kubelet actifs' systemctl is-active amazon-ssm-agent containerd kubelet
  verifier 'kubelet et containerd activés au démarrage' systemctl is-enabled kubelet containerd
  verifier 'whoami répond en HTTPS par son nom public' curl -fsSk -m 15 "https://whoami.$DOMAINE/"
  [ "$ECHECS" = 0 ]
}
sans_reste() { nombre 0 sudo find /run /dev/shm -maxdepth 1 -name 'kube-sec65*'; }

dans() { k -n sec65-test exec "$pod" -c sonde -- "$@" </dev/null; }

# DNS, Service et trafic pod à pod entre les trois nœuds, dans un namespace temporaire.
recette_reseau() {
  local ns=sec65-test pod noeud ip vers
  if present namespace $ns; then echo "Le namespace $ns existe déjà."; return 1; fi
  trap 'k delete namespace sec65-test --timeout=120s' EXIT
  k apply -f - <<'YML'
apiVersion: v1
kind: Namespace
metadata: {name: sec65-test}
---
apiVersion: apps/v1
kind: DaemonSet
metadata: {name: web, namespace: sec65-test}
spec:
  selector: {matchLabels: {app: web}}
  template:
    metadata: {labels: {app: web}}
    spec:
      containers:
        - {name: web, image: "traefik/whoami:v1.12.0", args: ["-port=8080"], ports: [{containerPort: 8080}]}
        - {name: sonde, image: "busybox:1.37", command: [sleep, "3600"]}
---
apiVersion: v1
kind: Service
metadata: {name: web, namespace: sec65-test}
spec: {selector: {app: web}, ports: [{port: 80, targetPort: 8080}]}
YML
  k -n $ns rollout status daemonset/web --timeout=180s
  local pods; pods=$(k -n $ns get pods -o json | jq -r '.items[] | [.metadata.name, .spec.nodeName, .status.podIP] | @tsv')
  while read -r pod noeud _; do
    verifier "$noeud : DNS du cluster" dans nslookup -type=a kubernetes.default.svc.cluster.local
    verifier "$noeud : DNS externe" dans nslookup -type=a github.com
    verifier "$noeud : Service" dans wget -qO- -T5 http://web.$ns/
    while read -r _ vers ip; do
      verifier "$noeud -> $vers : pod à pod" dans wget -qO- -T5 "http://$ip:8080/"
    done <<<"$pods"
  done <<<"$pods"
  [ "$ECHECS" = 0 ]
}

# ---------------------------------------------------------------- kubeconfig nominatif de 24 h, chiffré pour le poste

kubeconfig() {
  sudo bash -s -- "$CERTIFICAT" "$UTILISATEUR" <<'FIN'
set -euo pipefail; umask 077; d=$(mktemp -d /run/kube-sec65-transfer.XXXXXX); trap 'rm -rf "$d"' EXIT
base64 -d <<<"$1" > "$d/poste.crt"
kubectl --kubeconfig=/etc/kubernetes/admin.conf -n kube-system get configmap kubeadm-config -o 'jsonpath={.data.ClusterConfiguration}' > "$d/config.yaml"
kubeadm kubeconfig user --config "$d/config.yaml" --client-name "$2" --org kubeadm:cluster-admins --validity-period 24h > "$d/clair" 2> /dev/null
openssl cms -encrypt -binary -aes-256-gcm -outform PEM -recip "$d/poste.crt" -keyopt rsa_padding_mode:oaep -keyopt rsa_oaep_md:sha256 \
  -in "$d/clair" -out "$d/enveloppe.pem"
cat "$d/enveloppe.pem"
FIN
}
