# SEC-65 — Reconstruction sans données à conserver, sur les mêmes VM

> **Référence avancée.** À lire quand `reconstruire` s'arrête sur `état partiel` ou `démontage interrompu`, avant de modifier le code de démontage, ou pour comprendre ses contrôles. Pour une reconstruction normale, le [README](../README.md#reconstruire-le-cluster) suffit.

Parcours valable pour un cluster en **v1.30.14** (premier passage) ou en **v1.37.4** créé par ce `site.yml` (répétition). Une donnée à garder : [parcours avec données](SEC-65-avec-donnees.md).

**`scripts/cluster.py reconstruire` enchaîne toutes les étapes de ce document** ([README](../README.md#reconstruire-le-cluster)). Il explique ce qu'elle fait, ce qu'elle refuse et comment reprendre. La commande ne remplace pas l'accord du responsable du lab, ni la vérification des consommateurs externes et du caractère jetable des données (section 1).

**Ce document n'est pas une autorisation d'intervenir.** Le patch et ses tests isolés ne qualifient ni le lab ni sa disponibilité. Base du démontage rejouable : `acf8cb1c4571eef8f9d126e30b7f7f40eda7bcf0`, SHA de la bascule réelle. Examiner le SHA/digest effectivement livré. Garder les mêmes VM, IP, disques, OS et accès SSM. Aucune sauvegarde, aucun snapshot, aucun export etcd/PKI, aucune suppression de PV/PVC, aucune action sur un volume, aucun changement IAM/SG ou de réseau hôte. Si des données de l'ancien Kubernetes ou des clés du contrôleur Sealed Secrets doivent être conservées et ne sont pas déjà provisionnables par une source autorisée, **ce parcours ne s'applique pas**. Ne pas découvrir cela après l'arrêt.

## 1. Fenêtre, rôles et premier contrôle réel

- Le responsable du lab accepte la perte de l'ancien cluster et ouvre une fenêtre UTC d'au plus une heure pour le démontage, les preuves et `prepare` sur les trois hôtes. Le pilote de coupure exécute **une seule action à la fois**. Un second opérateur recoupe la cible, la preuve du poste précédent et la frontière etcd. Le propriétaire applicatif valide l'arrêt des producteurs, le caractère jetable de Kubernetes et l'innocuité des évictions avant tout changement. Ne jamais arrondir la fenêtre ni changer l'horloge pour passer un refus.
- Rattacher chaque IP privée à l'instance/session attendue. Recouper UUID DMI, boot, rôle, ancien nom/UID Node et IP interne dans l'ancienne API, support hôte de `/` (type et partition approuvés, pas uniquement le nom Linux) ; vérifier SSM dans les trois sessions locales. Qualifier les PV/PVC/access points/répertoires EFS, les EBS, les montages et alias dans les namespaces concernés et les consommateurs externes ; geler les écritures et empêcher la recréation de workloads. Maintenir le gel et le verrou d'exploitation jusqu'à la recette. Le playbook ne peut exclure un opérateur root concurrent ni un producteur externe.
- **Premier prérequis : la libération native de `kube-2`** (obtenue en réel depuis la v1.30.14, puis depuis la v1.37.4). Avec ancienne API, CNI et kubelet encore actifs, le propriétaire applicatif gèle Argo et autres producteurs puis libère uniquement les workloads approuvés (cordon/évictions normales, en respectant PDB et volumes). Qualifier séparément les DaemonSets et autres workloads tolérant le cordon : `drain --ignore-daemonsets` les laisse en place. Attendre la fin de la terminaison, du démontage naturel des volumes et du nettoyage CNI, puis la collecte des sandboxes **y compris NotReady**, et des conteneurs. Le playbook exige leur absence avant d'arrêter le kubelet. La commande met à 0 **tous** les Deployments et StatefulSets hors `kube-system` et exclut **tous** les DaemonSets : la confirmation au lancement vaut accord du propriétaire. Détail : [libération native](#libération-native-dun-nœud). Ne pas utiliser `--force`, `umount` forcé, purge CNI ou suppression d'un marqueur pour passer. Si cet état n'est pas réalisable sans toucher aux données protégées : **NO-GO**, arrêter sur `kube-2`.
- Avant d'engager les workers, qualifier aussi la possibilité d'atteindre sur `kube-1` le profil attendu pour la version du plan ([tableau](#profils-de-version)) : quatre pods statiques kubeadm en réseau hôte, un conteneur actif par sandbox, etcd TLS local et empilé, data-dir `/var/lib/etcd` sur la partition racine autorisée, pas de répertoire WAL déplacé ni de membre externe. Aucune tolérance automatique pour des restes CRI, un profil d'unité systemd non attendu, des fichiers supplémentaires ou des liens/montages protégés. Consigner ce qui doit rester inchangé en fin de fenêtre.

### Libération native d'un nœud

**Parcours sans données seulement.** Avec des données à conserver, `--delete-emptydir-data` et tout retrait `crictl` restent interdits tant que les sauvegardes ne sont pas vérifiées ([parcours avec données](SEC-65-avec-donnees.md#1-sauvegardes-avant-de-commencer)). Méthode utilisée lors de la bascule réelle, Argo CD gelé et Deployments applicatifs mis à 0 :

1. Depuis `kube-1`, pour le seul nœud visé : `cordon`, puis `drain --ignore-daemonsets --delete-emptydir-data`, sans `--force`.
2. Exclure ce nœud des DaemonSets (affinité `kubernetes.io/hostname` `NotIn`, stratégie `OnDelete` pour ne pas toucher les autres nœuds). Attendre qu'aucun pod ne lui soit affecté.
3. Sur le nœud visé, exiger qu'aucun conteneur ne tourne et qu'aucun sandbox ne soit `Ready`, puis retirer **seulement** les restes arrêtés avec `crictl rm` et `rmp`. Jamais `rm -f`, `rmp -f`, `rm -a` ni `rmp -a`. Terminé quand `crictl pods -q`, `crictl ps -aq` et `/var/lib/kubelet/pods` sont vides.

Ce sont les fonctions `liberer` et `vider_cri` de [cluster-noeud.sh](../scripts/cluster-noeud.sh).

Sur `kube-1` : même méthode, sans `drain` ; mettre `coredns` et `calico-kube-controllers` à 0. Il doit rester exactement les quatre pods statiques et leur conteneur actif. En v1.37.4, le faire **avant** les contrôles de la section 3 : les réseaux et jetons montés des autres pods les font refuser (`mountinfo invalide`, `chemin mountinfo non canonique`). L'API et etcd restent en service ; seul le démontage de `kube-1` vient en dernier.

## 2. Cible, plan et preuves

Dans les sessions **SSM Shell interactives autorisées**, à partir de `sudo -iu ec2-user`, préparer le checkout relu et l'environnement Ansible temporaire comme dans [les phases locales](SEC-65-findings.md#phases-locales-dans-les-sessions-ssm). Pas de `SendCommand`, tunnel, nouveau droit, `--check`, `--skip-tags`, `--start-at-task`, ni inventaire personnalisé. Le contrôleur Ansible et le Python système sont distincts. Aucune configuration AWS n'est requise par le playbook.

La commande crée **une fois** par campagne, sur chaque VM, une clé de signature dans `/var/lib/kube-sec65` (étape `cles`). Les clés privées restent exclusivement locales (root:root `0600`), jamais dans Ansible ni dans un transfert : seule la clé publique est relue. Elle construit ensuite le plan, identique sur chaque nœud, et le garde avec les reçus dans `/home/ec2-user/sec65/plan-<run_id>.json` et `recus-<run_id>.json`. Sous `sec65_old_lab` :

| Clé | Valeur à transmettre |
| --- | --- |
| `authorization` | `SEC-65:lab-disposable-no-backup` |
| `cluster_version` | Version du cluster **à démonter** : `1.30.14` ou `1.37.4`, rien d'autre. Refus si elle diffère du binaire `kubeadm`, du kubelet vu par l'API, de l'API ou de la série d'etcd (3.5 / 3.7) |
| `accepted_data_loss` | Absent dans ce parcours. Un PV, un PVC ou une clé Sealed Secrets trouvé entraîne un refus : passer au [parcours avec données](SEC-65-avec-donnees.md) |
| `maintenance` | `native-release-and-protected-host-paths-reviewed` (consigne l'accord, ne prouve pas le gel) |
| `run_id` | UUID de campagne nouveau, minuscules, identique sur les trois nœuds |
| `ca_file_sha256` | SHA-256 du **fichier** `/etc/kubernetes/pki/ca.crt` public de l'ancien kube-1 ; pas l'empreinte SPKI de join |
| `not_before`, `not_after` | Entiers epoch UTC ; intervalle strictement positif, ≤ 3600 s |
| `renews` | Absent au départ. Plan précédent de la même campagne, après une [nouvelle fenêtre](#fenêtre-passée-ou-vm-redémarrée) |
| `nodes` | Exactement `kube-1`, `kube-2`, `kube-3`. Pour chacun : `role` (`control-plane` ou `worker`), `uuid` (DMI, minuscules), `boot` (`/proc/sys/kernel/random/boot_id`), `root_dev` (`findmnt -no MAJ:MIN /` après qualification du support), `private_ip` (respectivement `10.0.0.98`, `10.0.0.212`, `10.0.0.213`), `kubelet_name` (ancien nom Kubernetes vérifié ; pas nécessairement le nom d'inventaire), `receipt_key` (base64 DER public obtenu dans **cette** session) |

Le hash canonique du plan lie chaque signature à la fenêtre, à la CA publique et aux identités/boots/clefs distincts. Une signature est une preuve seulement si la clé publique a été recueillie sur le bon hôte (la commande vérifie le nom de la VM à chaque session) et que le contrôle des comptes privilégiés est maintenu. Aucun nouveau secret partagé. Après chaque vérification, la commande ajoute aux reçus la partie base64 après `SEC65_RECEIPT:`. Aucun jeton Kubernetes ni contenu de kubeconfig dans ces fichiers. Ne pas remettre en circulation d'anciennes preuves.

## 3. Coupure : kube-2, kube-3, puis kube-1

Chaque ligne est une phase de `site.yml` (`--limit NŒUD --tags PHASE`) ou une étape de la commande, dans cet ordre :

1. `verify-data-control-plane` sur `kube-1`, déjà libéré : prouve l'absence de données et rend le reçu `kube-1-donnees`, exigé avant le premier worker en v1.37.4. Seuls des noms sont affichés, jamais une valeur. `teardown-control-plane` refait ce contrôle juste avant l'arrêt.
2. `preflight-teardown-control-plane`, puis `serie_etcd` : disposition de `kube-1` et série d'etcd (`3.7.` pour v1.37.4, `3.5.` pour v1.30.14). `teardown-control-plane` ne vérifie cette série qu'une fois les workers démontés : un écart découvert à ce moment serait trop tardif.
3. `teardown-worker` puis `verify-teardown-worker` sur `kube-2`, puis sur `kube-3` après sa libération.
4. `teardown-control-plane` puis `verify-teardown-control-plane` sur `kube-1`.

Un refus aux points 1 ou 2 : **NO-GO**. Aucun nœud n'est démonté, mais Argo CD reste gelé, les workloads à 0 et `kube-1`, `kube-2` libérés : corriger la cause, puis relancer `reconstruire`.

`teardown-worker` rend `SEC65_TEARDOWN_COMPLETE`, puis le contrôle indépendant rend le reçu. La phase atteste l'identité, le kubeconfig projeté et la CA publique de l'ancien worker, l'origine des chemins, le périmètre et le CRI vide ; elle arrête si nécessaire **ce kubelet seul**, puis exécute une seule fois `kubeadm reset phase cleanup-node` dans la version du plan (pas de tmp, ni de reset global, ni d'intervention etcd). Elle relit l'absence de résidus, masque kubelet de façon persistante, et journalise son achèvement. Le journal est créé exclusivement et synchronisé avant action. `verify-*` exige journal terminé, absence de marqueurs, CRI vide et masque persistant ; seul ce contrôle émet le reçu. Garder kubelet masqué, aucun `prepare`/join anticipé. Passer le reçu de `kube-2` à `kube-3`, puis libérer `kube-3` et exécuter les mêmes deux tags avec `--limit kube-3` dans sa session. `teardown-worker` de `kube-3` vérifie la preuve de `kube-2` avant toute écriture.

Sur `kube-1`, le tag `preflight-teardown-control-plane`, déjà passé avant `kube-2`, observe le placement local **sans** tester l'appartenance etcd et **sans** armer. Un succès de ce tag ne permet pas la coupure. La bascule irréversible exige les deux reçus et `kube-1` libéré de tous ses workloads **sauf** les quatre pods statiques.

Cette phase vérifie signatures, identité, sockets/PID CRI, listener etcd, chemins et montages. Elle interroge **seulement** `https://127.0.0.1:2379` en TLS vérifié depuis le conteneur etcd courant (`member list` et `endpoint status` en lecture). Le même ID doit être le seul membre votant, leader local, avec les URL attendues ; `--initial-cluster` seul ne prouve rien. Après journal durable et second contrôle, la phase arrête/masque kubelet, puis arrête et retire uniquement les quatre sandboxes statiques qualifiés, etcd en dernier. Les contrôles sont bornés et refusent les chemins non qualifiés ; ils ne sont pas atomiques avec les commandes système. Ne pas relâcher le gel.

**Rupture irréversible :** après confirmation du CRI vide, de la disparition des PID/listeners attendus et du bornage local, `IRREVERSIBLE_ETCD_DELETE` est synchronisé dans le journal **avant** le premier effacement du membre local. Le code retire uniquement les fichiers attribués à l'arbre `member/{snap,wal}` par descripteurs sur le support approuvé, puis les fichiers kubeadm et les entrées kubelet attribuables aux pods statiques. Aucun appel de retrait de membre, aucun `reset` global, aucune action de restauration. Dès le premier effacement, l'ancien état n'est plus récupérable par ce parcours ; ni réactivation kubelet ni retour à un SHA ne le recrée. Le succès suivi d'une vérification de `kube-1` donne le troisième reçu.

## 4. Arrêt, réconciliation et reprise

- Refus avant `BEGIN` : ne pas « réparer » l'hôte pour faire passer la garde. Relever le premier écart (cible, montage, workload, rôle, preuve, fenêtre) et confirmer dans la session d'origine que la phase n'a commencé aucune action. Une lecture ou une nouvelle tentative **explicitement autorisée**, après levée de l'écart et sans tentative précédente indéterminée, n'est pas un retry automatique.
- Erreur, timeout, interruption, réponse inattendue **après `BEGIN`** ou résultat inconnu : verrouiller la maintenance, **ne pas relancer**, ne pas démasquer, redémarrer, supprimer ou réécrire un témoin. Relire le journal `/var/lib/kube-sec65/teardown.log`, collecter seulement ses métadonnées et le code retour avec l'identité de session ; vérifier que l'ancien processus et tout job systemd/CRI sont terminés ; contrôler localement état unité, sandboxes, montages et arborescences. Le marqueur worker historique sous `/run` est secondaire et peut disparaître au reboot, pas le journal. Reboot ou plan différent ne réarme pas. Sans `COMPLETE` concordant, même si les chemins semblent vides, pas de signature ni de `prepare`, et pas d'adoption automatique du journal. Après `IRREVERSIBLE_ETCD_DELETE`, traiter l'ancien état comme perdu jusqu'à preuve contraire. La suite est une [décision humaine](#journal-ouvert-ou-unknown_or_partial) ; ne pas inventer un rollback.
- Avec `COMPLETE` concordant, répéter `verify-*` est sans danger si une sortie a été perdue. Un nouveau démontage est refusé. Les journaux, les clés locales et les preuves ne doivent pas être effacés ; la seule rotation admise est [l'archivage](#6-nouvelle-campagne-sur-les-mêmes-hôtes), une fois le nœud reconstruit.

Toujours commencer par `scripts/cluster.py controle --reprendre`, qui ne modifie rien :

| Constat | Suite |
| --- | --- |
| Dans la fenêtre, aucun redémarrage | `reconstruire --reprendre` |
| Fenêtre passée ou VM redémarrée, démontage fini ou partiel | [Nouvelle fenêtre](#fenêtre-passée-ou-vm-redémarrée) |
| Remise à nu interrompue | `reconstruire --reprendre` la termine ([détail](#remise-à-nu)) |
| `démontage interrompu en cours d'action` | [Décision humaine](#journal-ouvert-ou-unknown_or_partial), jamais de reprise automatique |
| `état partiel` | Une trace de cluster, un conteneur ou un runtime en panne est nommé. En chercher la cause ; ne pas effacer la trace pour passer |

### Fenêtre passée ou VM redémarrée

```bash
scripts/cluster.py controle --reprendre
scripts/cluster.py reconstruire --reprendre      # taper : kube-securepods:nouvelle-fenetre
```

Mêmes options `--accepter-perte` et même commit qu'au départ. Cela couvre deux cas :

- **Les trois nœuds sont démontés** : la suite est la remise à nu si elle est demandée, puis `prepare`.
- **Démontage partiel** (`kube-2` fini, `kube-3` ou `kube-1` encore en service) : le démontage continue sur les nœuds restants. Le contrôle des données est refait ; un PV, un PVC ou une clé Sealed Secrets non accepté entraîne un refus.

La commande relit les trois VM après la confirmation et s'arrête si leur état a changé. Elle ouvre ensuite une heure pour **la même campagne** : le nouveau plan contient l'ancien sous la clé `renews`. Chaque VM vérifie que seuls `not_before`, `not_after` et les `boot` diffèrent, et que son journal appartient à l'un des deux. Toutes les autres gardes restent. Les anciens reçus ne valent plus : chaque nœud démonté repasse `verify-teardown-*`, qui constate l'absence de marqueur et de conteneur avant de signer. Rien n'est effacé ni réécrit dans `/var/lib/kube-sec65`. On peut recommencer si cette fenêtre expire aussi.

- Après un redémarrage, un kubelet déjà activé par `prepare` se relance en boucle, faute de configuration. `prepare` l'arrête, dans ce seul cas. Si `controle` le voit actif à cet instant (`état partiel (kubelet actif)`), relancer `controle`.
- Si `kube-1` est déjà reconstruit, `prepare` était fini partout : il n'y a rien à renouveler, les workers sont joints avec la confirmation habituelle.
- Le numéro du disque racine (`root_dev`) n'est pas renouvelé. S'il change au redémarrage, la VM refuse (`support racine`) : décision du responsable, comme ci-dessous.

### Journal ouvert ou UNKNOWN_OR_PARTIAL

Le démontage de ce nœud a commencé sans preuve de fin. **Le responsable du lab décide**, une seconde personne relit le constat, et la décision est notée dans le ticket. Ne pas redémarrer la VM avant le constat.

Constater, sur la VM, sans rien modifier :

```bash
pgrep -af 'ansible-playbook|kubeadm|crictl|SEC-65 teardown'     # doit être vide : sinon attendre la fin
sudo cat /var/lib/kube-sec65/teardown.log                       # dernière action commencée
systemctl show -p Id,LoadState,ActiveState,MainPID kubelet.service containerd.service
C="sudo crictl -r unix:///run/containerd/containerd.sock -i unix:///run/containerd/containerd.sock"; $C pods; $C ps -a
sudo find /etc/kubernetes /var/lib/kubelet /var/lib/etcd /var/lib/cni/networks -ls
findmnt -o TARGET,SOURCE,FSTYPE; ls -l /run/kube-sec65*
```

Une commande en erreur n'est pas un constat vide.

- **A. Tout est effacé** : aucun fichier dans ces arborescences, aucun pod ni conteneur, kubelet inactif. Les dossiers vides sont admis, sauf `/var/lib/cni/networks`, `/var/lib/etcd/member` et `/etc/kubernetes/pki/etcd` : même vides, ils provoquent un refus. Les retirer avec `sudo rmdir`, qui échoue si le dossier n'est pas vide. Masquer kubelet s'il ne l'est pas (`sudo systemctl mask kubelet.service`), retirer `/run/kube-sec65-worker-teardown.pending` s'il existe, puis clore le journal. Ne rien y effacer, écrire le nom en ASCII :

  ```bash
  sudo cp -p /var/lib/kube-sec65/teardown.log /var/lib/kube-sec65/teardown.log.avant-reconciliation
  printf 'RECONCILED %s %s\nCOMPLETE\n' NOM_DU_RESPONSABLE "$(date -u +%FT%TZ)" | sudo tee -a /var/lib/kube-sec65/teardown.log
  ```

  Continuer avec `controle --reprendre`. Cette ligne ne remplace pas le contrôle : `verify-teardown-*` relit l'état et refuse s'il reste une trace.
- **B. Rien n'est effacé** : tous les fichiers du nœud sont présents et le journal ne contient ni `CLEANUP_WORKER`, ni `IRREVERSIBLE_ETCD_DELETE`. Remettre le nœud en service (`sudo systemctl unmask kubelet.service`, puis `start`), attendre qu'il soit `Ready`, puis mettre le journal de côté, sans le supprimer :

  ```bash
  sudo mv /var/lib/kube-sec65/teardown.log "/var/lib/kube-sec65/teardown.log.abandonne-$(date -u +%Y%m%dT%H%M%SZ)"
  ```

  Continuer avec `controle --reprendre`. S'il répond qu'aucune reconstruction n'a commencé, lancer `reconstruire` sans `--reprendre`.
- **C. Effacement incomplet**, ou doute : pas de commande toute faite. Le responsable choisit entre remplacer la VM et finir à la main, uniquement sur les fichiers listés par `find` et sans montage dessous. Avant tout `kubeadm reset`, vérifier qu'aucun montage ne reste sous `/var/lib/kubelet` : `findmnt -rno TARGET` ne doit afficher aucun chemin commençant par `/var/lib/kubelet`. Sur un worker, la commande de la phase est `kubeadm reset phase cleanup-node --cert-dir=/etc/kubernetes/pki --cri-socket=unix:///run/containerd/containerd.sock --cleanup-tmp-dir=false`. Sur `kube-1`, après `IRREVERSIBLE_ETCD_DELETE`, l'ancien cluster est perdu. Une fois tout effacé, revenir au cas A.

Un journal vide ou sans ligne `BEGIN` se traite de la même façon, y compris `wipe.log`.

## 5. Reconstruction et recette

Avec les **trois reçus** et dans la fenêtre du plan, sur les trois VM, un nœud à la fois : `enable-forwarding`, puis `prepare` deux fois ; le second passage doit rester à `changed=0`.

`enable-forwarding` ne tourne que sans cluster sur l'hôte. Elle règle `net.ipv4.ip_forward=1` et l'écrit dans `/etc/sysctl.d/k8s.conf` si ce fichier n'existe pas, pour que le routage survive à l'arrêt quotidien des VM. Un fichier existant n'est pas remplacé.

`prepare` refuse tout ancien marqueur Kubernetes et vérifie le journal et les trois signatures avant de démasquer ce seul service. `net.ipv4.ip_forward` doit déjà être exactement `1`, sans swap actif ; seules les deux clés bridge divergentes sont corrigées en mémoire (pas de rechargement sysctl global, pas d'édition fstab). Un containerd 2.x déjà installé est contrôlé et réutilisé — pas de mise à jour du runtime ; il n'est installé que si le paquet est absent. DNF ne reçoit que les trois pins Kubernetes ARM64 `0:1.37.4-150500.1.1.aarch64`, celui de `cri-tools` et leurs dépendances requises, pas de paquet optionnel ni d'upgrade OS. Contrôler le plan RPM approuvé (pas de modification induite de paquets hôte protégés ; bloquer si la transaction DNF réelle dévie). Un rejeu de `prepare` **avant init/join** peut reconverger un état de préparation connu dans la fenêtre, pas un démontage ni un `prepare` au-dessus d'un cluster. Toute divergence RPM/sysctl/CRI arrête la recette.

La commande enchaîne [`control-plane`, `join-token` et `worker`](SEC-65-findings.md#phases-locales-dans-les-sessions-ssm) : API prête et Calico local prêt avant de créer un jeton court à la fois, transfert autorisé et join du worker correspondant. La recette vérifie 3 nœuds `Ready` en `v1.37.4`, Calico `v3.33.1` et CoreDNS disponibles, DNS/flux entre nœuds, IP/volumes protégés et accès SSM inchangés. Ne réutiliser aucun kubeconfig de l'ancien cluster. Tester en lecture les volumes attendus et faire rouvrir les écritures par leur propriétaire, seulement après validation.

Puis [bootstrap Argo CD v3.6.7](SEC-65-findings.md#bootstrap-gitops-sans-prune), seulement avec une publication du SHA approuvée séparément : CRD, contrôleurs et `AppProject` prêts ; révision complète, préflight SSA exact, sync manuel sans prune, `kube-infra` `Synced`/`Healthy` au SHA attendu. Pas d'auto-sync ni de prune ajoutés dans cette procédure. Un succès offline ne vaut pas une répétition réelle.

## 6. Nouvelle campagne sur les mêmes hôtes

La commande archive la campagne précédente avant d'en ouvrir une nouvelle. Pour chaque nœud, elle retrouve sur la VM le plan dont l'empreinte figure dans le journal, puis lance `archive-campaign` : journal, clé et trace de remise à nu sont déplacés, intacts, dans `/var/lib/kube-sec65/archive/<run_id>/`.

- Ne pas effacer les fichiers `plan-*.json` de `/home/ec2-user/sec65` : sans le plan d'une campagne, son archivage est refusé.
- Refus si la campagne n'est pas `COMPLETE` ou si le nœud n'est pas reconstruit. Après une interruption, relancer `reconstruire` est sûr.
- Un `run_id` archivé est toujours refusé. Ne jamais changer de commit pendant une campagne : `--reprendre` le refuse.

## Remise à nu

`reconstruire --remise-a-nu` ajoute la phase `wipe-node` sur chaque nœud, entre le démontage prouvé des trois et `prepare`. Elle retire uniquement :

- les paquets `kubeadm`, `kubelet`, `kubectl`, `cri-tools`, `kubernetes-cni`, `containerd` et `runc` ;
- `/etc/kubernetes`, `/var/lib/kubelet`, `/var/lib/etcd`, `/etc/containerd`, `/var/lib/containerd` (images et conteneurs), `/run/containerd`, `/etc/cni`, `/opt/cni`, `/var/lib/cni`, `/var/lib/calico`, `/var/log/calico`, `/var/log/pods`, `/var/log/containers` ;
- le dépôt dnf `kubernetes` et sa clé, `/etc/modules-load.d/k8s.conf`, `/etc/sysctl.d/k8s.conf`, `/etc/sysconfig/kubelet`, la copie du manifeste Calico, le masque et les liens d'activation des deux services.

Elle refuse, avant toute action, si un conteneur ou une trace de cluster subsiste, si un montage se trouve dans ce périmètre, ou si un paquet hors liste dépend de ceux à retirer. Elle utilise `rpm -e`, qui ne retire jamais plus que la liste reçue, là où `dnf remove` étendrait la transaction. `controle` fait ce même test rpm à l'avance, sans root et sans rien modifier ; en cas de refus, reconstruire sans `--remise-a-nu`.

Interrompue, elle bloque `prepare` et se termine avec `reconstruire --reprendre`, même sans répéter `--remise-a-nu`. Elle refait ses contrôles, reprend les mêmes listes sur ce qui reste et complète son journal. Elle refuse si la première exécution tourne encore, si un conteneur vit toujours, si une trace de cluster est apparue ou si le journal vient d'une autre campagne. Le journal du démontage, lui, n'est jamais repris.

**Cela approche une VM vierge sans l'être.** Restent en place : les dépendances installées avec ces paquets, la clé GPG connue de rpm, le cache dnf, les modules noyau chargés, les sysctl actifs, les interfaces et règles réseau de Calico et kube-proxy, `/run/calico` (ces éléments en mémoire disparaissent au redémarrage), Ansible dans `/home/ec2-user/sec65` et les journaux de `/var/lib/kube-sec65`. EFS, l'agent SSM, `amazon-efs-utils`, le réseau et le noyau ne sont jamais touchés. Seule une instance neuve prouve le cas « VM vierge ».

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

`ANSIBLE_CONFIG="$PWD/ansible/ansible.cfg" ansible-playbook -i ansible/tests/inventory.yml --syntax-check ansible/playbooks/site.yml` puis `python3 ansible/tests/rebuild_teardown.py` et `python3 ansible/tests/cluster_command.py` depuis l'archive patchée. `cluster_errors.py` vérifie qu'une panne de l'API, du CRI ou de sudo n'est jamais lue comme un état vide. `cluster_command.py` lance la vraie commande contre trois fausses VM : vrai bash, vrai chiffrement, Kubernetes et Ansible simulés. `rebuild_teardown.py` lance le vrai `site.yml` et le code exact : namespace réseau isolé, UID non-root, répertoires scratch, transport et appels hôte/CRI doublés, backend de signature OpenSSL réel sur clés de test. Vérifier aussi les contrôles ciblés `teardown_worker.py`, `teardown_control_plane_preflight.py` et `prerequisites_sysctl.py`. Les doubles ne prouvent pas la libération effective des workloads, la forme réelle du patrimoine CRI/etcd sur AL2023 ARM64, DNF sur la VM, ou les recettes API/CNI/Argo.
