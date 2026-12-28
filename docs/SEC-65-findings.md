# SEC-65 — Reconstruction et reprise

> **Référence avancée.** À lire pour lancer une phase Ansible à la main, réémettre le certificat de l'API, synchroniser Argo CD sur un cluster existant ou restaurer etcd. Pour le reste, commencer par [l'architecture](architecture.md), [Ansible](ansible.md) ou [l'exploitation](exploitation.md).

Ce runbook n'autorise ni destruction, ni publication, ni changement IAM/SG. Confirmer fenêtre, inventaire et cible avant toute exécution. Les procédures sur AWS/Kubernetes ci-dessous n'ont pas été exécutées lors de la validation locale.

Choisir le parcours avant d'ouvrir ce document, qui ne décrit que les phases communes :

| Situation | Parcours | Sauvegarde |
| --- | --- | --- |
| Aucune donnée à conserver (aujourd'hui) | [Sans données](SEC-65-cutover.md) | Aucune, et aucun retour arrière |
| MySQL, Keycloak, Sealed Secrets, VictoriaMetrics ou EFS à conserver | [Avec données](SEC-65-avec-donnees.md) | Obligatoire et restaurée à blanc avant de commencer |

`scripts/cluster.py` enchaîne ces phases, aussi sur des hôtes vierges ([README](../README.md#reconstruire-le-cluster)).

## Versions et préflight

- Base Git auditée `356902ba58bc39b728c1149685d82437297ffbc4` ; ancienne référence installée SEC-12 `08220bc7164f3497711fcce9d17fa45237b035d8`, pas l'état observé du lab. L'inventaire reprend ses IP privées : les confirmer sur chaque VM. Vérifier compte/région/instance, clé de CA, CIDR VPC/pods/services non chevauchants et flux déjà approuvés (API privée TCP/6443, CNI/DNS, dépôts et registres, EFS). SAN public seulement si IP stable explicitement prévue (`kube_api_public_san`, renseigné avec l'Elastic IP de kube-1), sans changer l'endpoint de join ni ouvrir le réseau.
- Amazon Linux 2023 ARM64, `ec2-user`, `dnf`. kubeadm/kubelet/kubectl `0:1.37.4-150500.1.1.aarch64` et `cri-tools` `1.37.0-150500.1.1`, demandé explicitement car aucun de ces RPM n'en dépend ; dépôt `v1.37` avec clé épinglée et GPG pour métadonnées et RPM. L'epoch, la version, la release, l'architecture et l'unicité de chacun des trois RPM sont relus avant init/join. Arrêter en cas de signature ou de version invalide ; pas de contournement GPG ni downgrade.
- `containerd` 2.x, TOML v3, `SystemdCgroup=true`. Après préparation puis avant init/join, vérifier en lecture seule le PID actif de `containerd.service`, sa commande, la configuration exacte sans imports antérieure au démarrage et le socket d'écoute de ce même PID. Ce contrôle couvre `pinned_images.sandbox`, absent de la réponse CRI Status de containerd 2.x. `crictl` interroge le service CRI v1 et le service images sur `unix:///run/containerd/containerd.sock` : `RuntimeReady` et cgroups systemd du runtime actif obligatoires ; `NetworkReady` peut attendre Calico. Le moindre écart bloque la phase sans relancer le runtime. **Le sandbox CRI SEC-65 est `pause:3.10.1` ; kubeadm v1.37.4 référence `pause:3.10.2`**. Le contrôle affiche cet écart sans neutraliser les vérifications kubeadm et sans afficher ses sorties sensibles. Si kubeadm bloque, ne pas modifier les pins sans décision explicite.
- Calico v3.33.1 (base v3.31.0, installé historiquement v3.28.0), manifeste vérifié par SHA-256, CIDR pods `192.168.0.0/16`. Argo CD v3.6.7 (base v3.5.6), manifeste amont local. Vérifier aussi les versions réellement en service.
- [SEC-65](https://epitechmsc2027.atlassian.net/browse/SEC-65), [SEC-12](https://epitechmsc2027.atlassian.net/browse/SEC-12), [SEC-40](https://epitechmsc2027.atlassian.net/browse/SEC-40) et espace Confluence KUBE (Architecture, AWS, GitOps, Sécurité).

## Avant toute intervention

Geler les écritures métier et la réconciliation automatique ; deux clusters ne doivent jamais écrire sur les mêmes données EFS, ni deux serveurs démarrer sur le même état etcd. Les sauvegardes sont définies uniquement dans le [parcours avec données](SEC-65-avec-donnees.md#1-sauvegardes-avant-de-commencer) ; le [parcours sans données](SEC-65-cutover.md) n'en fait aucune.

## Phases locales dans les sessions SSM

Ouvrir une session **interactive SSM Session Manager autorisée** par nœud, puis `sudo -iu ec2-user`. Pas de `SendCommand`, tunnel SSH ou nouvelle permission. L'étape `deposer` de la commande télécharge le SHA, compare tous ses fichiers au clone local et installe `ansible-core` dans un environnement Python 3.13 séparé, aux empreintes de `ansible/requirements.txt`. Le Python système AL2023 garde `python3-dnf`. Sans `set -x`, callback de débogage ni conservation des temporaires Ansible. Une exécution à la fois sur un nœud, sans `--check`, `--skip-tags` ni `--start-at-task`. Pour lancer une seule phase à la main, dans `/home/ec2-user/sec65/src` :

```bash
export ANSIBLE_CONFIG="$PWD/ansible/ansible.cfg"
export ANSIBLE_LOCAL_TEMP="$(mktemp -d /dev/shm/kube-sec65-ansible.XXXXXX)"
# À créer ici : sinon un module exécuté en root le crée en root:0700 et join-token échoue (UNREACHABLE).
export ANSIBLE_REMOTE_TEMP="$ANSIBLE_LOCAL_TEMP/remote"
mkdir -m 0700 "$ANSIBLE_REMOTE_TEMP"
../venv-actif/bin/ansible-playbook ansible/playbooks/site.yml --limit NOM_DU_NOEUD --tags prepare
```

- `efs` monte EFS ou vérifie son montage, avec ou sans cluster sur l'hôte et sans plan de campagne ([détail](ansible.md#stockage-efs)). C'est la seule phase qui écrit dans `/etc/fstab`.
- Faire `prepare` sur les trois VM vierges, ou avec les trois preuves du [démontage SEC-65](SEC-65-cutover.md#5-reconstruction-et-recette). La préparation refuse un OS/arch/utilisateur/IP inattendus ou des traces Kubernetes. Pas d'upgrade in-place, pas de swap actif ni modification fstab ; `ip_forward=1` doit déjà être effectif : la phase `enable-forwarding` le règle sur un hôte sans cluster. Sur `kube-1`, lancer `--limit kube-1 --tags control-plane` : init uniquement sur état vierge, avec un jeton initial déjà expiré (phase kubeadm nécessaire pour RBAC et `cluster-info`). Après un init réussi ou une interruption au stade Calico/taint, cette même phase converge Calico et la politique de taint, sans reset ni nouveau `kubeadm init`. Des marqueurs locaux ou un nœud `Ready` seuls ne suffisent pas : il faut l'API prête, les objets de fin d'init, la génération observée du DaemonSet Calico et son pod CNI local `Ready`, aux images épinglées ; le taint final est relu. N'attendre ni les pods des workers ni les services du cluster entier à cette étape. Si l'init kubeadm lui-même est incomplet, arrêter et diagnostiquer ; ne pas effacer de marqueurs pour forcer un init.
- Pour chaque worker vierge, vérifier sur le control plane que son nom/IP ne sont pas déjà utilisés. Préparer le transfert ci-dessous puis lancer `--limit kube-1 --tags join-token` **une fois par worker** ; cette phase vérifie la convergence sans réparer Calico ni modifier de taint. Elle garde le manifeste Calico épinglé dans `/usr/local/share/kube-infra/calico.yaml`, vérifie son empreinte à chaque passage et ne le télécharge que s'il manque ou diffère. Il sert à comparer les init containers du template et du pod local ; si la source est indisponible ou divergente, aucun jeton n'est créé. Seulement après preuve, elle crée un jeton TTL 10 min, `/run/kube-sec65.token` root:root 0600. L'empreinte publique de la CA est lue séparément sur `kube-1`.
- `control-plane` n'applique Calico que si `kubectl diff --server-side` montre un écart. Un second passage sans écart donne `changed=0` ; un conflit de propriété arrête la phase.

### Transfert du jeton sans clair dans SSM

Utiliser un canal confidentiel approuvé ou les sessions SSM existantes avec **OpenSSL CMS**. Le jeton, la clé privée et les kubeconfigs ne doivent jamais être affichés, collés dans SSM/chat/historique, ni passés en variable d'environnement/argument. SSM ne transporte ici que le certificat public et l'enveloppe chiffrée. La commande le fait pour chaque worker, avec un jeton et une paire distincts :

1. `paire`, sur le worker : clé RSA éphémère dans un répertoire root `0700` de `/run`. Seul le certificat public sort.
2. `join-token` puis `enveloppe`, sur `kube-1` : le jeton est chiffré en CMS (AES-256-GCM, OAEP) pour ce certificat, puis le fichier en clair est retiré, même en cas d'échec.
3. `deposer_jeton`, sur le worker : déchiffrement sans écraser un fichier existant, dépôt en `root:root 600`, puis suppression de la clé éphémère.
4. `worker` avec l'empreinte de la CA. kubeadm reçoit un fichier de configuration temporaire, pas le jeton en argument. Une fois validés le fichier ordinaire unique, root:root 0600 sous `/run`, sans lien, et son contenu, le nettoyage couvre aussi les échecs CA/RPM/CRI/TCP avant le join. Ne pas supprimer automatiquement un objet rejeté.

**Après interruption SSM** : `--reprendre` retire les fichiers temporaires reconnus (transfert, session Argo CD, dossier Ansible ; propriétaire et droits attendus, sans lien), nomme tout autre reste, révoque les jetons restants et refuse une configuration `kube-sec65-join-*` oubliée. Dans ce dernier cas, confirmer que l'exécution précédente est terminée. Sans lire le contenu ni suivre de lien, inventorier le jeton `/run/kube-sec65.token`, les configs `/run/kube-sec65-join-*`, les temporaires Ansible de la session dans `/dev/shm` et les enveloppes/clés de transfert aux deux extrémités. Retirer seulement les fichiers et répertoires privés identifiés et autorisés ; traiter toute entrée rejetée, ambiguë ou liée hors du playbook. Faire expirer ou révoquer le jeton précédent par son ID (jamais sa valeur complète). Vérifier sur le control plane le nom et l'IP du worker. Ne délivrer un nouveau jeton que si le worker est vierge et le nom/IP libres ; avec un join achevé, vérifier l'état sans nouveau jeton. Avec état partiel/ambigu, arrêter sans reset, conserver journaux et données, diagnostiquer sous procédure approuvée. Redacter toute valeur sensible, en particulier dans les sorties kubeadm.

**Promotion après les joins**, avant GitOps : contrôler trois nœuds `Ready` (`kubectl get nodes -o wide`) aux IP/versions prévues ; exiger `kubectl -n kube-system rollout status --timeout=180s` pour `daemonset/calico-node`, `deployment/calico-kube-controllers` et `deployment/coredns` (une commande par objet). Vérifier un pod `calico-node` v3.33.1 prêt par nœud, le contrôleur `quay.io/calico/calico:v3.33.1` disponible, les flux inter-nœuds, le DNS, les pulls, les cgroups et les volumes. Pas de promotion si l'un de ces contrôles échoue.

## Réémettre le certificat de l'API si son SAN change

`kubeadm init` lit `kube_api_public_san` à la création du cluster. Sur un cluster existant, la phase `control-plane` vérifie ce SAN mais ne régénère rien : elle échoue tant que le certificat ne le contient pas. Le réémettre alors sur `kube-1`, dans la session et l'environnement des [phases locales](#phases-locales-dans-les-sessions-ssm). L'API est indisponible quelques dizaines de secondes. La CA et les autres certificats ne changent pas.

1. Rendre la configuration depuis le gabarit du dépôt :

   ```bash
   ansible kube-1 -b -m ansible.builtin.template -a "src=$PWD/ansible/roles/control_plane/templates/kubeadm-init.yml.j2 \
     dest=/run/kube-sec65-init.yml mode=0600 validate='kubeadm config validate --config %s'"
   ```

2. En root (`sudo -i`), mettre l'ancienne paire de côté, car kubeadm réutilise un certificat présent. Réémettre, contrôler, puis relancer le seul conteneur `kube-apiserver` (le kubelet le recrée) :

   ```bash
   umask 077; pki=/etc/kubernetes/pki; old=/run/kube-sec65-san
   mkdir "$old" && mv "$pki"/apiserver.{crt,key} "$old"/ &&
     kubeadm init phase certs apiserver --config /run/kube-sec65-init.yml &&
     openssl verify -CAfile "$pki/ca.crt" "$pki/apiserver.crt" &&
     openssl x509 -in "$pki/apiserver.crt" -noout -ext subjectAltName &&
     crictl stop "$(crictl ps -q --name '^kube-apiserver$')"
   kubectl --kubeconfig=/etc/kubernetes/admin.conf get --raw=/readyz   # à répéter jusqu'à « ok »
   ```

3. En cas d'échec, remettre les deux fichiers de `$old` dans `$pki` et relancer le même conteneur. Après succès, supprimer `$old` (il contient une clé privée) et `/run/kube-sec65-init.yml`, puis relancer la phase `control-plane` : elle doit réussir.

La ConfigMap `kubeadm-config` garde l'ancienne liste `certSANs` : cette procédure ne la modifie pas.

## Bootstrap GitOps, sans prune

Dépend d'une **publication distincte et approuvée**, non effectuée dans SEC-65 local. Le SHA complet doit être celui revu et lisible par le repo-server au dépôt approuvé. Ne pas utiliser `HEAD` comme révision GitOps. Confirmer les contextes kubectl et Argo CD. Les commandes supposent un cluster neuf ou l'isolement et la neutralisation vérifiés [avant tout redémarrage depuis etcd](#restauration-etcd--barrière-avant-démarrage-des-contrôleurs). Ne pas supposer que l'absence d'auto-sync dans le modèle ci-dessous neutralise les objets d'un snapshot.

Le patch Kustomize retire uniquement `update */finalizers` du `ClusterRole argocd-server`. [L'ajout amont #26009](https://github.com/argoproj/argo-cd/pull/26009) couvre `blockOwnerDeletion` lors de la création d'un Job depuis un CronJob, via [`OwnerReferencesPermissionEnforcement`](https://kubernetes.io/docs/reference/access-authn-authz/admission-controllers/#ownerreferencespermissionenforcement). Ni le bootstrap ni `base` ne rendent de CronJob/Workflow ni d'action serveur exigeant ce droit : aucun endpoint `/finalizers` n'est ajouté. Le fait que l'AppProject autorise le type `CronJob` ne déploie pas de CronJob. Les contrôleurs et leurs rôles distincts ne sont pas modifiés. Toute extension de ce flux exige une revue et un droit borné au propriétaire requis.

Le bootstrap utilise dès le départ le field manager d'Argo CD (`argocd-controller`). Avec celui de `kubectl`, le préflight refuse les Deployments : `env[].valueFrom.fieldRef` est atomique et complété par `apiVersion: v1` côté serveur, d'où un conflit SSA entre deux gestionnaires sur une configuration pourtant identique. Ne pas résoudre ce conflit par la force.

```bash
kubectl apply --server-side --field-manager=argocd-controller -k base/argocd &&
  kubectl wait --for=condition=Established --timeout=120s \
    crd/applications.argoproj.io crd/applicationsets.argoproj.io crd/appprojects.argoproj.io &&
  kubectl -n argocd rollout status deployment/argocd-repo-server --timeout=180s &&
  kubectl -n argocd rollout status statefulset/argocd-application-controller --timeout=180s &&
  kubectl apply --server-side --field-manager=argocd-controller -f base/argocd/appproject.yaml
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

### Barrière avant la synchronisation manuelle

`argocd_installer` et `argocd_synchroniser` font cette section sans intervention : Application épinglée au SHA, rendu du repo-server à ce SHA, préflight SSA de tous les objets, puis sync sans prune. Le candidat est ce rendu ; il était identique aux 106 `targetState` lors de la répétition du 28/12/2026, mais la commande ne refait pas cette comparaison. Le diff n'est donc pas relu par une personne : sur un cluster neuf, il n'y a rien à préserver. Sur un cluster **existant**, suivre les points ci-dessous.

**Ne pas confondre les deux commandes.** `kubectl apply --server-side` n'a pas `--force-conflicts` par défaut. Au contraire, [Argo CD v3.6.7 avec `ServerSideApply=true`](https://argo-cd.readthedocs.io/en/release-3.6/user-guide/sync-options/#server-side-apply) force les conflits pendant le sync, même sans `argocd app sync --force`. Le garder pour les grosses CRD ; désactiver la migration client-side pour ne pas modifier la propriété des champs avant l'application SSA. Ni un diff Argo ni un dry-run *Argo* ne prouvent l'absence de conflits d'ownership.

1. Confirmer Argo CD v3.6.7, geler les autres écritures sur les objets ciblés (y compris les autres Applications et opérations manuelles), vérifier projet, source unique `base`, dépôt, contexte/destination, SHA complet, absence d'auto-sync et d'opération en cours. Examiner le diff Argo après rafraîchissement et le rendu du repo-server au même SHA (`argocd app manifests kube-infra --revision "$candidate_sha" --source git`). Vérifier l'état désiré via [les ressources gérées de l'Application, `items[].targetState`](https://github.com/argoproj/argo-cd/blob/v3.6.7/server/application/application.proto) ; recouper le nombre et l'identité des objets avec le rendu. Tester **exactement** la cible soumise par Argo (namespace, labels/annotation de suivi, sans statut ni champs ou mutations serveur non soumis), pas le rendu local brut ni les objets live. Inspecter aussi les Secrets sans exposer leurs valeurs : pas d'Application/ApplicationSet, de hooks ni d'option qui change le mode d'application. Si impossible de déterminer l'intégralité des objets effectivement soumis : **NO-GO**.
2. Figer les objets effectifs relus dans `candidat-ssa.jsonl` (un objet JSON complet par ligne) dans un répertoire privé (`umask 077`), consigner SHA Git, empreinte du fichier, contexte et diff approuvés. Avant le test, les namespaces et APIs cibles doivent exister : si nécessaire, les préparer séparément via des objets inspectés et une approbation explicite. Un dry-run de `Namespace` ou de CRD ne crée pas la dépendance pour les requêtes suivantes. Ne pas écarter des objets pour « passer » le préflight.

   ```bash
   # Seulement sur le contexte autorisé, avec l'artefact complet revu.
   set -o pipefail
   [[ "$candidate_sha" =~ ^[0-9a-f]{40}$ && "$candidate_sha" == "$SHA_APPROUVE_PUBLIE" ]] &&
     kubectl --kubeconfig "$kubeconfig_autorise" --context "$contexte_autorise" \
       -n argocd get applications.argoproj.io kube-infra -o json |
       jq -e --arg sha "$candidate_sha" '
         .spec.project == "kube-infra" and .spec.sources == null and
         .spec.source == {targetRevision: $sha, path: "base", repoURL: "https://github.com/Deniz09OK/kube-infra.git"} and
         .spec.destination == {server: "https://kubernetes.default.svc", namespace: "argocd"} and
         .spec.syncPolicy.automated == null and
         (.spec.syncPolicy.syncOptions | sort) == ["ClientSideApplyMigration=false", "CreateNamespace=true", "ServerSideApply=true"] and
         .operation == null and .metadata.deletionTimestamp == null and
         (.status.operationState.phase != "Running" and .status.operationState.phase != "Terminating")' >/dev/null &&
     python3 scripts/sec65-ssa-preflight.py --kubeconfig "$kubeconfig_autorise" \
       --context "$contexte_autorise" --sha256 "$SHA256_ARTEFACT_APPROUVE" candidat-ssa.jsonl
   ```

3. Exiger `rc=0` pour **tout** le dry-run avec le [field manager v3.6.7](https://github.com/argoproj/argo-cd/blob/v3.6.7/common/common.go) du sync. Tout conflit, API absente, erreur de rendu/validation, objet omis, dérive depuis le contrôle ou impossibilité de maintenir le gel est **NO-GO** ; résoudre et reprendre le contrôle complet, jamais avec `--force-conflicts`. Le dry-run ne verrouille rien et n'est pas atomique avec le sync ; juste avant le sync, recontrôler l'identité de l'Application, le SHA/rendu et le gel. Sur accord seulement : `argocd app sync kube-infra --revision "$candidate_sha"` **sans prune**. Vérifier `.status.sync.revision`, `Synced`/`Healthy`, Ingress et workloads. Ne pas amorcer `kube-app` : son chemin `helm` n'est pas livré côté application. La réactivation d'automatismes exige revue et accord distincts.

## Arrêt et retour arrière

- Stop si API/nœuds/CNI instables, version ou SHA divergent, état partiel, sauvegarde non vérifiée ou diff Argo inattendu. Geler les écritures, contrôler les opérations Argo en cours. Ne tailler aucune CRD, namespace, PV/PVC ; ne pas remplacer le stockage etcd/EFS en place.
- GitOps seul : **ne jamais changer `targetRevision` pour synchroniser directement un SHA historique brut**. Notamment `08220bc7164f3497711fcce9d17fa45237b035d8` contient des Applications `HEAD` avec `prune` et `selfHeal`. Geler les contrôleurs Argo et tous les producteurs (autres contrôleurs, pipelines, tâches planifiées), confirmer l'absence d'opérations en cours ou en attente ; si le gel/la preuve est impossible, **NO-GO**. Utiliser le dernier état opérationnel vérifié seulement comme référence : rendre hors cluster à partir du SHA et des dépendances épinglées. Construire un artefact JSONL contenant uniquement les objets approuvés, sans aucun `Application` ni `ApplicationSet` (pas de wrapper `List`), hook, workload de contrôle ni autre producteur. Vérifier le fichier final objet par objet (GVK, namespace, nom, schémas/CRD, données et diff), puis figer et approuver son empreinte. Exécuter le même préflight avec `--rollback` sur ce fichier. Garder le gel ; après approbation, revérifier empreinte et contexte, puis appliquer manuellement **exactement** ces objets, un par un en SSA `--field-manager=argocd-controller`, sans force ni prune ; arrêter au premier refus. Jamais le répertoire ou le SHA historique. Si un repli doit ensuite repasser sous GitOps, publier et reviewer un **nouveau** SHA assaini ; pas de downgrade à l'aveugle.
- Cluster (parcours avec données seulement ; après un démontage sans données, il n'existe aucun retour à l'ancien cluster) : revenir de préférence à l'ancien cluster s'il est encore intact, réseaux/données mis en cohérence sous maintenance. Sinon, séparer nouveau départ GitOps et restauration de l'ancien cluster. Restaurer etcd sur des supports isolés avec la PKI et le matériel de chiffrement compatibles, hors portée des anciens membres actifs. Appliquer la barrière ci-dessous. Restaurer les clés Sealed Secrets, vérifier déchiffrement et lecture EFS isolés ; restaurer EFS/dumps vers un chemin ou file system séparé si nécessaire. Ne rouvrir accès et écritures qu'après recette et accord. Aucune restauration n'a été validée localement.

### Restauration etcd : barrière avant démarrage des contrôleurs

1. Restaurer dans une zone isolée avec accès à l'API réservé au poste de reprise. Tous les kubelets et workloads restaurés restent arrêtés, y compris les Pods Argo déjà affectés à des nœuds : `scale=0` ou absence de réseau Git ne suffit pas à empêcher une opération reprise depuis le cache. Démarrer seulement etcd et l'API par un mode de récupération isolé qui ne démarre aucun Pod du snapshot. Prouver cette isolation avant d'ouvrir l'API ; si ce mode n'a pas été répété et validé, **NO-GO**.
2. Via cette API, inventorier **tous** les namespaces : Applications, ApplicationSets, opérations demandées/en cours, objets en suppression, contrôleurs Argo et leurs Pods, ainsi que tout autre processus susceptible de recréer les objets GitOps. Bloquer les sources de réconciliation. Pour ce chemin de reprise, archiver les objets de pilotage de manière protégée puis retirer **uniquement** les Applications/ApplicationSets historiques via une procédure d'orphelinage revue : traiter les finalizers Argo de suppression en cascade hors ligne avec les contrôleurs arrêtés, préserver les ressources enfants, vérifier la fin effective de la suppression des parents. Si une procédure sans cascade est impossible ou qu'un état/finalizer ne peut pas être expliqué : **NO-GO**. Ne pas effacer de CRD comme raccourci.
3. Garder l'isolement et les producteurs désactivés pendant la relecture. Exiger l'absence de tout objet de pilotage historique (donc y compris `.operation` ou auto-sync restaurés) **avant** d'autoriser démarrage de l'application-controller, de l'ApplicationSet controller et des autres producteurs. Avec les deux CRD établies, le contrôle suivant doit retourner `true` et `rc=0` ; toute erreur d'accès/découverte ou retour non vide est **NO-GO** :

   ```bash
   set -o pipefail
   kubectl get applications.argoproj.io,applicationsets.argoproj.io --all-namespaces -o json |
     jq -e '(.items | type == "array") and (.items | length == 0)'
   ```

   Vérifier par inventaire la préservation des workloads, CRD et volumes. Ne lever ensuite le blocage que pour l'installation examinée et l'Application candidate épinglée sans automatisme ; ne jamais réappliquer les Applications archivées.

## Validation hors cluster reproductible

Avec les outils de confiance (`kubeadm` et kubectl v1.37.4, Ansible, containerd et Helm) :

```bash
export ANSIBLE_CONFIG="$PWD/ansible/ansible.cfg"
ansible-playbook -i ansible/tests/inventory.yml --syntax-check ansible/playbooks/site.yml
ansible-inventory -i ansible/inventory/hosts.ini --graph
ansible-playbook -i localhost, ansible/tests/offline.yml
python3 ansible/tests/regression.py
python3 ansible/tests/containerd_state.py
python3 ansible/tests/cluster_command.py
python3 ansible/tests/cluster_errors.py
kubeadm config images list --kubernetes-version v1.37.4
# Utiliser les binaires Kustomize et Helm de l'image Argo CD v3.6.7 dans le PATH.
work=$(mktemp -d)
for path in argocd base; do
  cp -a base "$work/$path-src"
  source="$work/$path-src"
  if [ "$path" = argocd ]; then source="$source/argocd"; fi
  HELM_CACHE_HOME="$work/$path-cache" HELM_CONFIG_HOME="$work/$path-config" HELM_DATA_HOME="$work/$path-data" \
    kustomize build --enable-helm --helm-kube-version 1.37.4 "$source" > "$work/$path.yaml" || break
done
python3 scripts/test-sec65-gitops.py "$work/argocd.yaml" "$work/base.yaml"
```

Un rendu, une signature RPM de métadonnées ou un manifeste multiarch ne prouvent ni DNF/CRI sur AL2023 ARM64, ni le cycle init/join, ni un apply Kubernetes/Argo, ni les sauvegardes/restaurations. Ces critères nécessitent une recette autorisée.
