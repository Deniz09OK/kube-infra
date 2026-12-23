# SEC-65 — Reconstruction et reprise

Ce runbook n'autorise ni destruction, ni publication, ni changement IAM/SG. Confirmer fenêtre, inventaire et cible avant toute exécution. Les procédures sur AWS/Kubernetes ci-dessous n'ont pas été exécutées lors de la validation locale.

## Versions et préflight

- Base Git auditée `356902ba58bc39b728c1149685d82437297ffbc4` ; ancienne référence installée SEC-12 `08220bc7164f3497711fcce9d17fa45237b035d8`, pas l'état observé du lab. L'inventaire reprend ses IP privées : les confirmer sur chaque VM. Vérifier compte/région/instance, clé de CA, CIDR VPC/pods/services non chevauchants et flux déjà approuvés (API privée TCP/6443, CNI/DNS, dépôts et registres, EFS). SAN public seulement si IP stable explicitement prévue (`kube_api_public_san`), sans changer l'endpoint de join ni ouvrir le réseau.
- Amazon Linux 2023 ARM64, `ec2-user`, `dnf`. kubeadm/kubelet/kubectl `1.37.4-150500.1.1.aarch64` ; dépôt `v1.37` avec clé épinglée et GPG pour métadonnées et RPM. Arrêter en cas de signature ou de version invalide ; pas de contournement GPG ni downgrade.
- `containerd` 2.x, TOML v3, `SystemdCgroup=true`. **Le sandbox CRI SEC-65 est `pause:3.10.1` ; kubeadm v1.37.4 référence `pause:3.10.2`**. Les deux images ARM64 existent ; l'écart n'est ni supprimé ni ignoré. Si kubeadm bloque, ne pas modifier les pins sans décision explicite.
- Calico v3.33.1 (base v3.31.0, installé historiquement v3.28.0), manifeste vérifié par SHA-256, CIDR pods `192.168.0.0/16`. Argo CD v3.6.7 (base v3.5.6), manifeste amont local. Vérifier aussi les versions réellement en service.
- [SEC-65](https://epitechmsc2027.atlassian.net/browse/SEC-65), [SEC-12](https://epitechmsc2027.atlassian.net/browse/SEC-12), [SEC-40](https://epitechmsc2027.atlassian.net/browse/SEC-40) et espace Confluence KUBE (Architecture, AWS, GitOps, Sécurité).

## Garde-fous et sauvegardes avant intervention

1. Geler les écritures métier et la réconciliation automatique. Un second cluster ne doit pas écrire sur les mêmes données EFS. Garder l'ancien cluster et ses supports intacts. Aucune commande automatique de reset ou de destruction.
2. **EFS / données métier** : inventorier file systems, access points, répertoires, PV/PVC, politiques `Retain`, UID/GID. Disposer d'un point de récupération EFS cohérent avec les écritures et du dump métier si applicable (SEC-40). Vérifier statut, date, intégrité, restauration isolée et lecture. etcd ne sauvegarde pas EFS. Ne pas supprimer de volume ou rebinder en écriture avant validation.
3. **Sealed Secrets** : sauvegarder hors cluster, chiffrées, les clés du contrôleur (toutes les générations requises, pas seulement la partie publique) et relever leur namespace/paramètres. Tester la restauration dans un environnement isolé sans divulger les valeurs. Restaurer les clés avant le démarrage du contrôleur et la réconciliation des `SealedSecret`.
4. **etcd / PKI** : pour pouvoir conserver le cluster, avoir un snapshot cohérent validé avec `etcdutl snapshot status`, une capture chiffrée des PKI (`/etc/kubernetes/pki`), des manifests statiques, des kubeconfigs autorisés et du matériel de chiffrement des secrets, si utilisé. Vérifier dates, intégrité, accès et restauration isolée aux versions etcd/Kubernetes appropriées. Ne jamais utiliser un même état avec deux serveurs actifs. Sans preuve de récupération : **NO-GO**.

## Phases locales dans les sessions SSM

Ouvrir une session **interactive SSM Session Manager autorisée** par nœud, puis `sudo -iu ec2-user`. Pas de `SendCommand`, tunnel SSH ou nouvelle permission. Déposer par le circuit approuvé le checkout du SHA candidat et Ansible/`community.general` (voir `ansible/requirements.yml`). Prévoir le Python compatible avec le contrôleur Ansible et le Python système AL2023 avec `python3-dnf`. Sans `set -x`, callback de débogage ni conservation des temporaires Ansible. Une exécution à la fois sur un nœud, sans `--check`/`--skip-tags`. À la racine du checkout sur chaque VM :

```bash
export ANSIBLE_CONFIG="$PWD/ansible/ansible.cfg"
export ANSIBLE_LOCAL_TEMP="$(mktemp -d /dev/shm/kube-sec65-ansible.XXXXXX)"
export ANSIBLE_REMOTE_TEMP="$ANSIBLE_LOCAL_TEMP/remote"
ansible-playbook ansible/playbooks/site.yml --limit NOM_DU_NOEUD --tags prepare
```

- Faire `prepare` sur les trois VM **neuves** : la préparation refuse un OS/arch/utilisateur/IP inattendus ou des traces Kubernetes. Aucun upgrade in-place. Sur `kube-1`, lancer `--limit kube-1 --tags control-plane` : init + Calico sur état vierge ; contrôle seulement sur état existant. Vérifier API `readyz`, CNI et nœud `Ready` avec l'IP/version attendues.
- Pour chaque worker vierge, vérifier sur le control plane que son nom/IP ne sont pas déjà utilisés. Préparer le transfert ci-dessous puis lancer `--limit kube-1 --tags join-token` **une fois par worker** : TTL 10 min, `/run/kube-sec65.token` root:root 0600. Lire séparément l'empreinte publique de la CA sur `kube-1` :

```bash
set -o pipefail
sudo openssl x509 -in /etc/kubernetes/pki/ca.crt -noout -pubkey \
  | openssl pkey -pubin -outform DER | openssl dgst -sha256 -r
```

### Transfert du jeton sans clair dans SSM

Utiliser un canal confidentiel approuvé ou les sessions SSM existantes avec **OpenSSL CMS**. Le jeton, la clé privée et les kubeconfigs ne doivent jamais être affichés, collés dans SSM/chat/historique, ni passés en variable d'environnement/argument. SSM ne transporte ici que le certificat public et l'enveloppe chiffrée. Les commandes de transfert s'exécutent dans des sous-shells root (`sudo -i`) ; sur chaque VM, `umask 077`, `mktemp -d /run/kube-sec65-transfer.XXXXXX`, puis `cd` dans le répertoire privé affiché.

1. Sur le worker authentifié, créer la paire éphémère. Transférer **seulement** `worker.crt` (PEM public) à `kube-1`.

   ```bash
   openssl req -x509 -newkey rsa:3072 -noenc -sha256 -days 1 -subj /CN=sec65-join \
     -keyout worker.key -out worker.crt
   openssl x509 -in worker.crt -noout -sha256 -fingerprint
   ```

2. Sur `kube-1`, déposer le certificat dans son répertoire privé. Comparer son empreinte à celle affichée directement dans la session du worker ; arrêter si différente ou non vérifiée. Après génération du jeton, transférer **uniquement** `worker-envelope.pem` vers le répertoire privé du worker.

   ```bash
   openssl cms -encrypt -binary -aes-256-gcm -outform PEM -recip worker.crt \
     -keyopt rsa_padding_mode:oaep -keyopt rsa_oaep_md:sha256 \
     -in /run/kube-sec65.token -out worker-envelope.pem
   ```

3. Sur le worker, déchiffrer sans écraser un fichier existant ; attendre `root:root 600`. En cas d'erreur, ne pas lancer le join. Retirer le fichier du jeton sur `kube-1` après livraison, et les fichiers de transfert (dont la clé privée éphémère) après usage.

   ```bash
   test ! -e /run/kube-sec65.token &&
     openssl cms -decrypt -binary -inform PEM -recip worker.crt -inkey worker.key \
       -in worker-envelope.pem -out decrypted.token &&
     mv -n -- decrypted.token /run/kube-sec65.token &&
     test ! -e decrypted.token && stat -c '%U:%G %a' /run/kube-sec65.token
   ```

4. De retour en `ec2-user`, exécuter `ansible-playbook ansible/playbooks/site.yml --limit kube-2 --tags worker -e kube_discovery_ca_hash=sha256:EMPREINTE_PUBLIQUE_VERIFIEE`. Répéter avec un jeton et une enveloppe distincts pour `kube-3`. kubeadm reçoit un fichier de configuration temporaire, pas le jeton en argument. Le fichier et le jeton sont supprimés après la tentative ; si le playbook s'arrête avant le join, retirer également tout jeton non consommé. Ne jamais laisser de clés ou jetons en attente. Sur worker existant, la phase vérifie et ne réinitialise pas.

Contrôler trois nœuds `Ready` (`kubectl get nodes -o wide`), IP privées, Calico/CoreDNS, flux inter-nœuds et DNS, logs de pull, cgroups et volumes. Avec état partiel, conserver journaux, manifests et données ; diagnostiquer depuis la session locale, vérifier le snapshot et traiter le blocage sous procédure approuvée. Ne pas réinitialiser automatiquement. Redacter toute valeur sensible des diagnostics, en particulier de kubeadm.

## Bootstrap GitOps, sans prune

Dépend d'une **publication distincte et approuvée**, non effectuée dans SEC-65 local. Le SHA complet doit être celui revu et lisible par le repo-server au dépôt approuvé. Ne pas utiliser `HEAD`. Confirmer le contexte kubectl. Les commandes supposent un cluster neuf ou **aucune Application préexistante active** : une reprise depuis etcd contenant des Applications automatiques exige de neutraliser ces automatismes avant de démarrer Argo CD.

```bash
kubectl apply --server-side -k base/argocd &&
  kubectl wait --for=condition=Established --timeout=120s \
    crd/applications.argoproj.io crd/applicationsets.argoproj.io crd/appprojects.argoproj.io &&
  kubectl -n argocd rollout status deployment/argocd-repo-server --timeout=180s &&
  kubectl -n argocd rollout status statefulset/argocd-application-controller --timeout=180s &&
  kubectl apply --server-side -f base/argocd/appproject.yaml
```

Puis instancier uniquement `kube-infra` après le contrôle Git (le SHA public est la seule substitution). L'Application est hors de `base` : une synchro ne pourra pas rétablir sa propre révision ou sa politique.

```bash
set -o pipefail
test -z "$(git status --porcelain)" &&
  candidate_sha=$(git rev-parse --verify HEAD) &&
  [[ "$candidate_sha" =~ ^[0-9a-f]{40}$ && "$candidate_sha" == "$SHA_APPROUVE_PUBLIE" ]] &&
  sed "s/SEC65_CANDIDATE_SHA/$candidate_sha/" base/argocd/applications.yaml |
    kubectl apply --server-side -f -
```

Vérifier `.spec.source.targetRevision`, l'absence de `.spec.syncPolicy.automated`, le rendu `--enable-helm` et le diff Argo CD. Faire un sync **manuel sans prune**, vérifier `.status.sync.revision`, `Synced`/`Healthy`, Ingress et workloads. Arrêter en cas de conflits SSA plutôt que de les forcer. Ne pas amorcer `kube-app` : son chemin `helm` n'est pas livré côté application. Réactiver les automatismes seulement après revue et accord distincts.

## Arrêt et retour arrière

- Stop si API/nœuds/CNI instables, version ou SHA divergent, état partiel, sauvegarde non vérifiée ou diff Argo inattendu. Geler les écritures, contrôler les opérations Argo en cours. Ne tailler aucune CRD, namespace, PV/PVC ; ne pas remplacer le stockage etcd/EFS en place.
- GitOps seul : comparer la révision actuelle au dernier SHA **opérationnel** vérifié ; avec approbation, retour de révision sans auto-sync/prune et revue des CRD/schémas/diff avant sync manuel. Pas de downgrade à l'aveugle.
- Cluster : revenir de préférence à l'ancien cluster intact, réseaux/données mis en cohérence sous maintenance. Sinon, séparer nouveau départ GitOps et restauration de l'ancien cluster. Restaurer etcd sur des supports isolés avec la PKI et le matériel de chiffrement compatibles, hors portée des anciens membres actifs. Restaurer les clés Sealed Secrets, vérifier déchiffrement et lecture EFS isolés ; restaurer EFS/dumps vers un chemin ou file system séparé si nécessaire. Ne rouvrir accès et écritures qu'après recette et accord. Aucune restauration n'a été validée localement.

## Validation hors cluster reproductible

Avec les outils de confiance (`kubeadm` et kubectl v1.37.4, Ansible, containerd et Helm) :

```bash
export ANSIBLE_CONFIG="$PWD/ansible/ansible.cfg"
ansible-playbook --syntax-check ansible/playbooks/site.yml
ansible-inventory -i ansible/inventory/hosts.ini --graph
ansible-playbook -i localhost, ansible/tests/offline.yml
kubeadm config images list --kubernetes-version v1.37.4
work=$(mktemp -d)
cp -a base "$work/base"
export HELM_CACHE_HOME="$work/helm/cache" HELM_CONFIG_HOME="$work/helm/config" HELM_DATA_HOME="$work/helm/data"
kubectl kustomize "$work/base/argocd" > "$work/argocd.yaml"
kubectl kustomize --enable-helm --helm-kube-version 1.37.4 "$work/base" > "$work/base.yaml"
```

Un rendu, une signature RPM de métadonnées ou un manifeste multiarch ne prouvent ni DNF/CRI sur AL2023 ARM64, ni le cycle init/join, ni un apply Kubernetes/Argo, ni les sauvegardes/restaurations. Ces critères nécessitent une recette autorisée.
