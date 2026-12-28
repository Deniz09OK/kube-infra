# SEC-65 — Reconstruction sans données à conserver, sur les mêmes VM

Parcours valable pour un cluster en **v1.30.14** (premier passage) ou en **v1.37.4** créé par ce `site.yml` (répétition). Une donnée à garder : [parcours avec données](SEC-65-avec-donnees.md).

**Ce document n'est pas une autorisation d'intervenir.** Le patch et ses tests isolés ne qualifient ni le lab ni sa disponibilité. Base du démontage rejouable : `acf8cb1c4571eef8f9d126e30b7f7f40eda7bcf0`, SHA de la bascule réelle. Examiner le SHA/digest effectivement livré. Garder les mêmes VM, IP, disques, OS et accès SSM. Aucune sauvegarde, aucun snapshot, aucun export etcd/PKI, aucune suppression de PV/PVC, aucune action sur un volume, aucun changement IAM/SG ou de réseau hôte. Si des données de l'ancien Kubernetes ou des clés du contrôleur Sealed Secrets doivent être conservées et ne sont pas déjà provisionnables par une source autorisée, **ce parcours ne s'applique pas**. Ne pas découvrir cela après l'arrêt.

## 1. Fenêtre, rôles et premier contrôle réel

- Le responsable du lab accepte la perte de l'ancien cluster et ouvre une fenêtre UTC d'au plus une heure pour le démontage, les preuves et `prepare` sur les trois hôtes. Le pilote de coupure exécute **une seule action à la fois**. Un second opérateur recoupe la cible, la preuve du poste précédent et la frontière etcd. Le propriétaire applicatif valide l'arrêt des producteurs, le caractère jetable de Kubernetes et l'innocuité des évictions avant tout changement. Ne jamais arrondir la fenêtre ni changer l'horloge pour passer un refus.
- Rattacher chaque IP privée à l'instance/session attendue. Recouper UUID DMI, boot, rôle, ancien nom/UID Node et IP interne dans l'ancienne API, support hôte de `/` (type et partition approuvés, pas uniquement le nom Linux) ; vérifier SSM dans les trois sessions locales. Qualifier les PV/PVC/access points/répertoires EFS, les EBS, les montages et alias dans les namespaces concernés et les consommateurs externes ; geler les écritures et empêcher la recréation de workloads. Maintenir le gel et le verrou d'exploitation jusqu'à la recette. Le playbook ne peut exclure un opérateur root concurrent ni un producteur externe.
- **Premier prérequis : la libération native de `kube-2`** (obtenue en réel depuis la v1.30.14, puis depuis la v1.37.4). Avec ancienne API, CNI et kubelet encore actifs, le propriétaire applicatif gèle Argo et autres producteurs puis libère uniquement les workloads approuvés (cordon/évictions normales, en respectant PDB et volumes). Qualifier séparément les DaemonSets et autres workloads tolérant le cordon : `drain --ignore-daemonsets` les laisse en place. Attendre la fin de la terminaison, du démontage naturel des volumes et du nettoyage CNI, puis la collecte des sandboxes **y compris NotReady**, et des conteneurs. Le playbook exige leur absence avant d'arrêter le kubelet ; il ne choisit pas quels workloads ou DaemonSets supprimer à la place du propriétaire. Commandes : [libération native](#libération-native-dun-nœud). Ne pas utiliser `--force`, `umount` forcé, purge CNI ou suppression d'un marqueur pour passer. Si cet état n'est pas réalisable sans toucher aux données protégées : **NO-GO**, arrêter sur `kube-2`.
- Avant d'engager les workers, qualifier aussi la possibilité d'atteindre sur `kube-1` le profil attendu pour la version du plan ([tableau](#profils-de-version)) : quatre pods statiques kubeadm en réseau hôte, un conteneur actif par sandbox, etcd TLS local et empilé, data-dir `/var/lib/etcd` sur la partition racine autorisée, pas de répertoire WAL déplacé ni de membre externe. Aucune tolérance automatique pour des restes CRI, un profil d'unité systemd non attendu, des fichiers supplémentaires ou des liens/montages protégés. Consigner ce qui doit rester inchangé en fin de fenêtre.

### Libération native d'un nœud

**Parcours sans données seulement.** Avec des données à conserver, `--delete-emptydir-data` et tout retrait `crictl` restent interdits tant que les sauvegardes ne sont pas vérifiées ([parcours avec données](SEC-65-avec-donnees.md#1-sauvegardes-avant-de-commencer)). Méthode utilisée lors de la bascule réelle, Argo CD gelé et Deployments applicatifs mis à 0 :

1. Depuis `kube-1`, pour le seul nœud visé :

   ```bash
   kubectl cordon "$ancien_nom"
   kubectl drain "$ancien_nom" --ignore-daemonsets --delete-emptydir-data --timeout=180s
   ```

2. Exclure ce nœud des DaemonSets `calico-node` et `kube-proxy` (affinité `kubernetes.io/hostname` `NotIn`, stratégie `OnDelete` pour ne pas toucher les autres nœuds). Attendre qu'aucun pod ne lui soit affecté.
3. Dans la session du nœud visé, exiger qu'aucun conteneur ne tourne et qu'aucun sandbox ne soit `Ready`, puis retirer **seulement** les restes arrêtés :

   ```bash
   sudo crictl ps -aq --state exited | xargs -r -n1 sudo crictl rm
   sudo crictl pods -q --state notready | xargs -r -n1 sudo crictl rmp
   ```

   Jamais `rm -f`, `rmp -f`, `rm -a` ni `rmp -a`. Terminé quand `crictl pods -q`, `crictl ps -aq` et `/var/lib/kubelet/pods` sont vides.

Sur `kube-1` : même méthode, sans `drain` ; mettre `coredns` et `calico-kube-controllers` à 0. Il doit rester exactement les quatre pods statiques et leur conteneur actif. En v1.37.4, le faire **avant** les contrôles de la section 3 : les réseaux et jetons montés des autres pods les font refuser (`mountinfo invalide`, `chemin mountinfo non canonique`). L'API et etcd restent en service ; seul le démontage de `kube-1` vient en dernier.

## 2. Cible, plan et preuves

Dans les sessions **SSM Shell interactives autorisées**, à partir de `sudo -iu ec2-user`, préparer le checkout relu et l'environnement Ansible temporaire comme dans [les phases locales](SEC-65-findings.md#phases-locales-dans-les-sessions-ssm). Pas de `SendCommand`, tunnel, nouveau droit, `--check`, `--skip-tags`, `--start-at-task`, ni inventaire personnalisé. Le contrôleur Ansible et le Python système sont distincts. Aucune configuration AWS n'est requise par le playbook.

Avant les coupures, dans chacune des trois sessions confirmées, l'opérateur crée **une fois** le répertoire de transaction vierge et une clé de signature dédiée à cette campagne. N'exécuter ces commandes que si le répertoire est absent et le serveur qualifié ; s'il existe, ne pas le modifier. Il ne contient pas de sauvegarde. Exemple en shell `ec2-user` avec `sudo` déjà autorisé :

```bash
sudo mkdir -m 0700 /var/lib/kube-sec65 &&
  sudo sh -c 'umask 077; set -C; /usr/bin/openssl genpkey -algorithm ED25519 > /var/lib/kube-sec65/attest.key'
```

Les clés privées restent exclusivement locales (root:root `0600`), jamais dans Ansible ni dans un transfert. Relever **uniquement la clé publique**, puis la faire vérifier par le témoin dans la session source :

```bash
set -o pipefail
sudo /usr/bin/openssl pkey -in /var/lib/kube-sec65/attest.key -pubout -outform DER | base64 -w0
printf '\n'
```

Créer hors Git un `plan-sec65.json` identique sur chaque nœud. Sous `sec65_old_lab`, renseigner :

| Clé | Valeur à transmettre |
| --- | --- |
| `authorization` | `SEC-65:lab-disposable-no-backup` |
| `cluster_version` | Version du cluster **à démonter** : `1.30.14` ou `1.37.4`, rien d'autre. Refus si elle diffère du binaire `kubeadm`, du kubelet vu par l'API, de l'API ou de la série d'etcd (3.5 / 3.7) |
| `accepted_data_loss` | Absent dans ce parcours. Un PV, un PVC ou une clé Sealed Secrets trouvé entraîne un refus : passer au [parcours avec données](SEC-65-avec-donnees.md) |
| `maintenance` | `native-release-and-protected-host-paths-reviewed` (consigne l'accord, ne prouve pas le gel) |
| `run_id` | UUID de campagne nouveau, minuscules, identique sur les trois nœuds |
| `ca_file_sha256` | SHA-256 du **fichier** `/etc/kubernetes/pki/ca.crt` public de l'ancien kube-1 ; pas l'empreinte SPKI de join |
| `not_before`, `not_after` | Entiers epoch UTC ; intervalle strictement positif, ≤ 3600 s |
| `nodes` | Exactement `kube-1`, `kube-2`, `kube-3`. Pour chacun : `role` (`control-plane` ou `worker`), `uuid` (DMI, minuscules), `boot` (`/proc/sys/kernel/random/boot_id`), `root_dev` (`findmnt -no MAJ:MIN /` après qualification du support), `private_ip` (respectivement `10.0.0.98`, `10.0.0.212`, `10.0.0.213`), `kubelet_name` (ancien nom Kubernetes vérifié ; pas nécessairement le nom d'inventaire), `receipt_key` (base64 DER public obtenu dans **cette** session) |

Le hash canonique du plan lie chaque signature à la fenêtre, à la CA publique et aux identités/boots/clefs distincts. Le témoin rapproche le plan des trois sessions vérifiées et vérifie le digest du checkout ; une signature est une preuve seulement si la clé publique a été recueillie sur le bon hôte et que le contrôle des comptes privilégiés est maintenu. Aucun nouveau secret partagé. `recus-sec65.json`, séparé du plan, contient `{"sec65_worker_receipts": {}}` au départ. Après chaque vérification, enregistrer sous le nom d'inventaire **la partie base64 après** `SEC65_RECEIPT:`. Aucun jeton Kubernetes ni contenu de kubeconfig : seuls le plan et ces reçus sont transférés par le circuit approuvé. Ne pas remettre en circulation d'anciennes preuves.

## 3. Coupure : kube-2, kube-3, puis kube-1

**D'abord, sur `kube-1`, prouver l'absence de données.** Obligatoire avant le premier worker d'un cluster v1.37.4 ; conseillé en v1.30.14, dont l'enchaînement reste inchangé. Lecture seule, `kube-1` déjà libéré :

```bash
ansible-playbook ansible/playbooks/site.yml --limit kube-1 --tags verify-data-control-plane -e @plan-sec65.json -e @recus-sec65.json
```

Enregistrer le reçu sous le nom `kube-1-donnees`. Seuls des noms sont affichés, jamais une valeur. Pour les deux versions, `teardown-control-plane` refait ce contrôle juste avant l'arrêt.

**Puis, toujours avant `kube-2`, contrôler la disposition de `kube-1` et la série d'etcd.** `teardown-control-plane` ne vérifie cette série qu'une fois les workers démontés : un écart découvert à ce moment serait trop tardif. Lecture seule, `kube-1` déjà libéré :

```bash
ansible-playbook ansible/playbooks/site.yml --limit kube-1 --tags preflight-teardown-control-plane -e @plan-sec65.json
pki=/etc/kubernetes/pki/etcd
sudo crictl exec "$(sudo crictl ps -q --name '^etcd$')" etcdctl --endpoints=https://127.0.0.1:2379 \
  --cacert=$pki/ca.crt --cert=$pki/healthcheck-client.crt --key=$pki/healthcheck-client.key \
  endpoint status -w json | jq -r '.[].Status.version'
```

Attendre `SEC65_KUBE1_LOCAL_LAYOUT_ONLY` et une seule version, de la série du plan (`3.7.` pour v1.37.4, `3.5.` pour v1.30.14). Sinon : **NO-GO**, ne pas toucher `kube-2`.

Sur `kube-2`, après sa libération native vérifiée, une seule phase à la fois :

```bash
ansible-playbook ansible/playbooks/site.yml --limit kube-2 --tags teardown-worker -e @plan-sec65.json -e @recus-sec65.json
ansible-playbook ansible/playbooks/site.yml --limit kube-2 --tags verify-teardown-worker -e @plan-sec65.json -e @recus-sec65.json
```

Attendre `SEC65_TEARDOWN_COMPLETE` puis le reçu du test indépendant. La phase atteste l'identité, le kubeconfig projeté et la CA publique de l'ancien worker, l'origine des chemins, le périmètre et le CRI vide ; elle arrête si nécessaire **ce kubelet seul**, puis exécute une seule fois `kubeadm reset phase cleanup-node` dans la version du plan (pas de tmp, ni de reset global, ni d'intervention etcd). Elle relit l'absence de résidus, masque kubelet de façon persistante, et journalise son achèvement. Le journal est créé exclusivement et synchronisé avant action. `verify-*` exige journal terminé, absence de marqueurs, CRI vide et masque persistant ; seul ce contrôle émet le reçu. Garder kubelet masqué, aucun `prepare`/join anticipé. Passer le reçu de `kube-2` à `kube-3`, puis libérer `kube-3` et exécuter les mêmes deux tags avec `--limit kube-3` dans sa session. `teardown-worker` de `kube-3` vérifie la preuve de `kube-2` avant toute écriture.

Sur `kube-1`, le tag `preflight-teardown-control-plane`, déjà passé avant `kube-2`, observe le placement local **sans** tester l'appartenance etcd et **sans** armer. Un succès de ce tag ne permet pas la coupure. Après les deux reçus, et une fois libérés tous les workloads de `kube-1` **sauf** les quatre pods statiques, le pilote et le témoin valident la bascule irréversible avant de lancer :

```bash
ansible-playbook ansible/playbooks/site.yml --limit kube-1 --tags teardown-control-plane -e @plan-sec65.json -e @recus-sec65.json
ansible-playbook ansible/playbooks/site.yml --limit kube-1 --tags verify-teardown-control-plane -e @plan-sec65.json -e @recus-sec65.json
```

Cette phase vérifie signatures, identité, sockets/PID CRI, listener etcd, chemins et montages. Elle interroge **seulement** `https://127.0.0.1:2379` en TLS vérifié depuis le conteneur etcd courant (`member list` et `endpoint status` en lecture). Le même ID doit être le seul membre votant, leader local, avec les URL attendues ; `--initial-cluster` seul ne prouve rien. Après journal durable et second contrôle, la phase arrête/masque kubelet, puis arrête et retire uniquement les quatre sandboxes statiques qualifiés, etcd en dernier. Les contrôles sont bornés et refusent les chemins non qualifiés ; ils ne sont pas atomiques avec les commandes système. Ne pas relâcher le gel.

**Rupture irréversible :** après confirmation du CRI vide, de la disparition des PID/listeners attendus et du bornage local, `IRREVERSIBLE_ETCD_DELETE` est synchronisé dans le journal **avant** le premier effacement du membre local. Le code retire uniquement les fichiers attribués à l'arbre `member/{snap,wal}` par descripteurs sur le support approuvé, puis les fichiers kubeadm et les entrées kubelet attribuables aux pods statiques. Aucun appel de retrait de membre, aucun `reset` global, aucune action de restauration. Dès le premier effacement, l'ancien état n'est plus récupérable par ce parcours ; ni réactivation kubelet ni retour à un SHA ne le recrée. Le succès suivi d'une vérification de `kube-1` donne le troisième reçu.

## 4. Arrêt, réconciliation et reprise

- Refus avant `BEGIN` : ne pas « réparer » l'hôte pour faire passer la garde. Relever le premier écart (cible, montage, workload, rôle, preuve, fenêtre) et confirmer dans la session d'origine que la phase n'a commencé aucune action. Une lecture ou une nouvelle tentative **explicitement autorisée**, après levée de l'écart et sans tentative précédente indéterminée, n'est pas un retry automatique.
- Erreur, timeout, interruption, réponse inattendue **après `BEGIN`** ou résultat inconnu : verrouiller la maintenance, **ne pas relancer**, ne pas démasquer, redémarrer, supprimer ou réécrire un témoin. Relire le journal `/var/lib/kube-sec65/teardown.log`, collecter seulement ses métadonnées et le code retour avec l'identité de session ; vérifier que l'ancien processus et tout job systemd/CRI sont terminés ; contrôler localement état unité, sandboxes, montages et arborescences. Le marqueur worker historique sous `/run` est secondaire et peut disparaître au reboot, pas le journal. Reboot ou plan différent ne réarme pas. Sans `COMPLETE` concordant, même si les chemins semblent vides, pas de signature ni de `prepare`, et pas d'adoption automatique du journal. Après `IRREVERSIBLE_ETCD_DELETE`, traiter l'ancien état comme perdu jusqu'à preuve contraire. Toute décision de reprise ou de récupération de l'infrastructure est une procédure distincte, approuvée et revue ; ne pas inventer un rollback.
- Avec `COMPLETE` concordant dans le même boot et dans la fenêtre, répéter uniquement `verify-*` avant le début de `prepare`, si une sortie a été perdue. Un nouveau démontage est refusé. Ne jamais créer un nouveau plan pour contourner un délai ou un journal. Les journaux, les clés locales et les preuves ne doivent pas être effacés ; la seule rotation admise est [l'archivage](#6-nouvelle-campagne-sur-les-mêmes-hôtes), une fois le nœud reconstruit.

## 5. Reconstruction et recette

Avec les **trois reçus** et la même fenêtre, `prepare` sur les trois sessions, un nœud à la fois :

```bash
ansible-playbook ansible/playbooks/site.yml --limit "$noeud" --tags prepare -e @plan-sec65.json -e @recus-sec65.json
```

Renseigner `noeud` avec le seul alias correspondant à la session. `prepare` refuse tout ancien marqueur Kubernetes et vérifie le journal et les trois signatures avant de démasquer ce seul service. `net.ipv4.ip_forward` doit déjà être exactement `1`, sans swap actif ; seules les deux clés bridge divergentes sont corrigées en mémoire (pas de rechargement sysctl global, pas d'édition fstab). Dans cette reconstruction sur les mêmes VM, containerd 2.x installé est contrôlé et réutilisé — pas de mise à jour du runtime. DNF ne reçoit que les trois pins Kubernetes ARM64 `0:1.37.4-150500.1.1.aarch64` et leurs dépendances requises, pas de paquet optionnel ni d'upgrade OS. Contrôler le plan RPM approuvé (pas de modification induite de paquets hôte protégés ; bloquer si la transaction DNF réelle dévie). Un rejeu de `prepare` **avant init/join** peut reconverger un état de préparation connu dans la fenêtre, pas un démontage ni un `prepare` au-dessus d'un cluster. Toute divergence RPM/sysctl/CRI arrête la recette.

Enchaîner [les phases locales `control-plane`, `join-token`, `worker`](SEC-65-findings.md#phases-locales-dans-les-sessions-ssm) : API prête et Calico local prêt avant de créer un jeton court à la fois, transfert autorisé et join du worker correspondant. Vérifier 3 nœuds `Ready` en `v1.37.4`, Calico `v3.33.1` et CoreDNS disponibles, DNS/flux entre nœuds, IP/volumes protégés et accès SSM inchangés. Ne réutiliser aucun kubeconfig de l'ancien cluster. Tester en lecture les volumes attendus et faire rouvrir les écritures par leur propriétaire, seulement après validation.

Puis [bootstrap Argo CD v3.6.7](SEC-65-findings.md#bootstrap-gitops-sans-prune), seulement avec une publication du SHA approuvée séparément : CRD, contrôleurs et `AppProject` prêts ; révision complète, préflight SSA exact, sync manuel sans prune, `kube-infra` `Synced`/`Healthy` au SHA attendu. Pas d'auto-sync ni de prune ajoutés dans cette procédure. Pour rejouer la démo, suivre la section 6. Un succès offline ne vaut pas une répétition réelle.

## 6. Nouvelle campagne sur les mêmes hôtes

Conserver le plan de chaque campagne (il ne contient aucun secret) : son empreinte dans le journal est la seule preuve acceptée pour archiver. Une fois les trois nœuds reconstruits et recettés, dans chaque session, avec le plan de la campagne **terminée** :

```bash
ansible-playbook ansible/playbooks/site.yml --limit "$noeud" --tags archive-campaign -e @plan-precedent.json
```

Attendre `SEC65_CAMPAIGN_ARCHIVED` : journal et clé sont déplacés, intacts, dans `/var/lib/kube-sec65/archive/<run_id>/`. Refus si la campagne n'est pas `COMPLETE`, si le plan n'est pas le sien ou si le nœud n'est pas reconstruit. Après une interruption, relancer la même commande est sûr.

Créer ensuite une nouvelle clé sur chaque nœud (le répertoire existe déjà) :

```bash
sudo sh -c 'umask 077; set -C; /usr/bin/openssl genpkey -algorithm ED25519 > /var/lib/kube-sec65/attest.key'
```

Puis reprendre à la section 1 avec un nouveau plan : nouveau `run_id`, nouvelles clés publiques, nouvelle empreinte de CA, boots relus, `cluster_version` `1.37.4`, et un fichier de reçus vide. Un `run_id` archivé est toujours refusé. Ne jamais changer de checkout pendant une campagne.

## Profils de version

v1.30.14 : profil corrigé pendant la bascule réelle, jusqu'à ce qu'elle passe. v1.37.4 : fichiers relevés sur les trois nœuds reconstruits, codes d'arrêt relevés sur `kube-1` (scheduler 0, controller-manager 2, API 137, etcd 0), puis démontage réel des trois nœuds réussi le 28/12/2026.

| Point | v1.30.14 | v1.37.4 | Traitement |
| --- | --- | --- | --- |
| Images | Selon kubeadm | Selon kubeadm | Aucun nom d'image supposé ; versions lues par l'API et etcd |
| Manifests et PKI | 4 manifests, mêmes noms | Identiques | Liste commune |
| etcd | 3.5.15, options `--experimental-*` | 3.7.0, `--feature-gates` | Mêmes fichiers et même JSON `etcdctl` ; série vérifiée |
| `/var/lib/kubelet` | Liste commune, avec `checkpoints` et `plugins` | En plus : `image_manager/`, `allocated_pods_state`, `actuated_pods_state`, `dra_manager_state`, `pods-api/` | Liste fermée ; `dra_health_state` (écrit seulement avec un pilote DRA, absent des VM) est refusé |
| Arrêt du kubelet | — | Laisse le socket `pods-api` en place sur les VM ; les sources permettent son retrait | Les deux cas sont acceptés ; seule la date de ce répertoire peut changer |
| Pods statiques | UID de 32 hexadécimaux | Identique, autre algorithme | Même contrôle : dossier `plugins` et tous les journaux de terminaison en mode 0666 acceptés, aucun autre fichier |
| `/var/lib/cni/networks` | Laissé vide par Calico | Identique | Retiré s'il est vide ; un bail restant entraîne un refus |
| `/var/lib/cni/results`, `/etc/cni/net.d` | Hors périmètre | Présents (caches `cni-loopback-*` et `k8s-pod-network-*`, configuration Calico) | Jamais touchés |
| Fichiers des autres pods | — | `pods/<uid>/…` tant que le pod existe | Refus : le nœud n'est pas libéré |

Les relevés v1.37.4 utilisés par les tests sont dans `ansible/tests/releves/`.

## Preuves hors lab reproductibles

`ANSIBLE_CONFIG="$PWD/ansible/ansible.cfg" ansible-playbook -i ansible/tests/inventory.yml --syntax-check ansible/playbooks/site.yml` puis `python3 ansible/tests/rebuild_teardown.py` depuis l'archive patchée. Cette fixture lance le vrai `site.yml` et le code exact : namespace réseau isolé, UID non-root, répertoires scratch, transport et appels hôte/CRI doublés, backend de signature OpenSSL réel sur clés de test. Vérifier aussi les contrôles ciblés `teardown_worker.py`, `teardown_control_plane_preflight.py` et `prerequisites_sysctl.py`. Les doubles ne prouvent pas la libération effective des workloads, la forme réelle du patrimoine CRI/etcd sur AL2023 ARM64, DNF sur la VM, ou les recettes API/CNI/Argo.
