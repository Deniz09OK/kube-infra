# Ansible : comprendre et modifier la construction du cluster

Les noms de technologies (SSM, kubeadm, Calico…) sont expliqués dans [architecture.md](architecture.md#rôle-et-raison-de-chaque-technologie).

**Ansible** lit des fichiers YAML qui décrivent l'état voulu d'une machine, et ne change que ce qui diffère. Un même passage peut donc être rejoué : le second doit afficher `changed=0`. On dit qu'il est **idempotent**.

Vocabulaire utilisé ici :

- **Tâche** : une action, comme « installer ce paquet ».
- **Rôle** : un dossier de tâches sur un même sujet.
- **Playbook** : le fichier qui enchaîne les rôles. Il n'y en a qu'un, [site.yml](../ansible/playbooks/site.yml).
- **Phase** : une partie de `site.yml`, choisie par son étiquette (**tag**). Une exécution lance **une phase sur un nœud**, jamais plus.
- **Inventaire** : la liste des machines, [hosts.ini](../ansible/inventory/hosts.ini).

## Comment Ansible est lancé

Ansible ne tourne pas sur le poste. [cluster.py](../scripts/cluster.py) ouvre une session SSM sur une VM et y exécute une fonction de [cluster-noeud.sh](../scripts/cluster-noeud.sh). La fonction `deposer` télécharge le commit depuis GitHub, compare son empreinte au clone local et installe Ansible dans `/home/ec2-user/sec65`. La fonction `phase` lance ensuite `ansible-playbook` sur la VM elle-même.

Trois conséquences :

- Un changement doit être **commité et publié** pour agir sur les VM. Une branche suffit.
- Le clone local doit être propre et placé sur ce commit.
- Une phase refuse de tourner si le code déposé sur la VM n'est pas ce commit.

### Déposer un commit sur les trois VM

**Déposer** un commit, c'est copier son code sur les VM. Cela installe aussi Ansible s'il manque. Le cluster n'est pas touché : rien n'est déployé.

`reconstruire` le fait toute seule. Le faire à la main sert à [jouer la phase `efs` seule](#jouer-la-phase-efs-seule), à [déployer sans reconstruire](gitops.md#voie-2--changer-de-sha-sur-le-cluster-en-service) ou à remettre le bon commit après un essai. Depuis un clone propre, placé sur un commit publié :

```bash
python3 - <<'PY'
import sys
sys.path.insert(0, 'scripts')
from cluster import Cluster, Config, ORDRE
c = Cluster(Config())
print('SHA', c.cfg.sha)
for nom in sorted(ORDRE):
    c.etape(nom, ['deposer'], 900, MANIFESTE=c.cfg.manifeste())
PY
```

Ne pas le faire pendant une reconstruction interrompue : elle doit reprendre avec son propre commit.

## Arborescence

```text
ansible/
├── ansible.cfg             réglages d'Ansible
├── requirements.txt        version d'Ansible et de ses dépendances, avec empreintes
├── inventory/
│   ├── hosts.ini           nœuds, IP privées, instances AWS, profil et région
│   └── group_vars/
│       └── k8s_cluster.yml versions, réseau, EFS
├── playbooks/site.yml      les phases
├── roles/                  les rôles ci-dessous
└── tests/                  tests sans VM ni AWS
scripts/
├── cluster.py              la commande, sur le poste : enchaîne les étapes
└── cluster-noeud.sh        les étapes, exécutées sur une VM
```

## Rôles

| Rôle | Ce qu'il fait |
| --- | --- |
| [common](../ansible/roles/common/tasks/phase.yml) | Contrôles partagés : phase demandée, identité de la VM, paquets, containerd, santé du nœud. Contient aussi le démontage contrôlé et la remise à nu |
| [efs](../ansible/roles/efs/tasks/main.yml) | Monte le disque partagé EFS, ou vérifie son montage |
| [prerequisites](../ansible/roles/prerequisites/tasks/main.yml) | Modules noyau et réglages réseau exigés par Kubernetes |
| [containerd](../ansible/roles/containerd/tasks/main.yml) | Installe containerd s'il manque et pose sa configuration |
| [kubernetes](../ansible/roles/kubernetes/tasks/main.yml) | Dépôt de paquets signé, puis `kubeadm`, `kubelet`, `kubectl` et `crictl` aux versions exactes |
| [control_plane](../ansible/roles/control_plane/tasks/main.yml) | Crée le cluster sur `kube-1`, installe Calico, produit les jetons de join |
| [workers](../ansible/roles/workers/tasks/main.yml) | Joint `kube-2` et `kube-3`, ou vérifie qu'ils sont sains |

## Phases de `site.yml`

La liste des phases admises est dans [phase.yml](../ansible/roles/common/tasks/phase.yml).

| Phase | Nœuds | Ce qu'elle fait |
| --- | --- | --- |
| `efs` | les trois | Rôle `efs`. Marche avec ou sans cluster |
| `enable-forwarding` | les trois | Active le routage IPv4, seulement sans cluster sur la VM |
| `prepare` | les trois | Rôles `prerequisites`, `containerd` et `kubernetes`. Refuse une VM qui porte déjà un cluster |
| `control-plane` | `kube-1` | Crée le cluster, ou vérifie et corrige Calico s'il existe déjà |
| `join-token` | `kube-1` | Crée un jeton de 10 minutes pour faire entrer un worker |
| `worker` | `kube-2`, `kube-3` | Joint le worker, ou le vérifie |
| `verify-data-control-plane` | `kube-1` | Prouve qu'il n'y a pas de donnée à perdre |
| `preflight-teardown-control-plane` | `kube-1` | Vérifie que `kube-1` pourra être démonté |
| `teardown-worker`, puis `verify-teardown-worker` | `kube-2`, `kube-3` | Démonte le worker, puis le prouve |
| `teardown-control-plane`, puis `verify-teardown-control-plane` | `kube-1` | Efface etcd et le control plane, puis le prouve. **Irréversible** |
| `archive-campaign` | les trois | Range les journaux de la reconstruction précédente |
| `wipe-node` | les trois | Retire aussi paquets, images et configuration (`--remise-a-nu`) |

Les phases de démontage ne se lancent pas à la main : elles exigent un plan et des preuves signées ([détail](SEC-65-cutover.md)).

## Ordre exécuté par `reconstruire`

Cas d'un cluster en service, sans option. Durées relevées au commit `ab6f80b`, 14 min 59 s au total.

| Étape | Nœuds, dans l'ordre | Durée |
| --- | --- | --- |
| 1. Contrôle en lecture seule, puis confirmation | `kube-1`, `kube-2`, `kube-3` | 1 min 37 pour les étapes 1 à 4 |
| 2. Dépôt du code et d'Ansible | `kube-1`, `kube-2`, `kube-3` | |
| 3. Phase `efs` | `kube-2`, `kube-3`, `kube-1` | |
| 4. `archive-campaign`, puis clés de la nouvelle campagne | `kube-1`, `kube-2`, `kube-3` | |
| 5. Arrêt d'Argo CD, libération de `kube-2` puis `kube-1`, contrôles, démontage | `kube-2`, `kube-3`, `kube-1` | 2 min 19 |
| 6. `enable-forwarding`, puis `prepare` deux fois | `kube-2`, `kube-3`, `kube-1` | 3 min 03 |
| 7. `control-plane` | `kube-1` | 52 s |
| 8. `join-token` sur `kube-1`, transfert chiffré, puis `worker` | `kube-2`, `kube-3` | 2 min 00 |
| 9. Argo CD : installation, synchronisation, puis révocation des jetons | `kube-1` | 2 min 35 |
| 10. Recette, avec un second passage de `efs`, `control-plane` et `worker` | les trois | 2 min 33 |

Avec `--remise-a-nu`, la phase `wipe-node` passe sur les trois nœuds entre les étapes 5 et 6. Sur des VM sans cluster, les étapes 4 et 5 n'ont pas lieu.

**Limite connue de l'étape 3** : `reconstruire` s'arrête si `efs` échoue ou refuse, mais **pas si `efs` modifie une VM**. La commande continue alors vers le démontage. Pour exiger zéro changement, [jouer la phase `efs` seule](#jouer-la-phase-efs-seule) avant.

## Variables

Presque tout se règle dans deux fichiers.

[group_vars/k8s_cluster.yml](../ansible/inventory/group_vars/k8s_cluster.yml) :

| Variable | Rôle |
| --- | --- |
| `kube_version`, `kube_rpm_release` | Version exacte des paquets Kubernetes |
| `cri_tools_rpm` | Version de `crictl` |
| `containerd_pause_image` | Image `pause`, qui tient le réseau de chaque pod |
| `calico_version`, `calico_manifest_checksum` | Version de Calico et empreinte de son manifeste |
| `kube_api_private_ip` | IP privée de l'API, celle de `kube-1` |
| `kube_api_public_san` | IP publique inscrite dans le certificat de l'API. N'ouvre aucun port |
| `pod_network_cidr` | Réseau des pods |
| `kube_control_plane_allow_workloads` | `true` : `kube-1` accepte des applications |
| `efs_file_system_id`, `efs_mount_point` | Disque EFS et dossier de montage |

Ne pas changer `ansible_connection`, `kube_cri_socket` ni `kube_bootstrap_token_file` : le code exige leur valeur actuelle.

[hosts.ini](../ansible/inventory/hosts.ini) : IP privée et instance AWS de chaque nœud, nom du cluster, région et profil AWS.

## Stockage EFS

Le rôle monte le disque sur `/mnt/efs`, en TLS, sur les trois VM. Il installe `amazon-efs-utils` s'il manque et écrit la ligne `/etc/fstab` qui remonte EFS à chaque démarrage.

- `reconstruire` lance cette phase sur chaque nœud avant tout démontage : si elle échoue, le cluster en service n'est pas touché.
- Sur une VM déjà montée, elle ne change rien. Elle ne démonte jamais et ne touche ni aux fichiers ni à leurs droits.
- Elle refuse, sans rien modifier, un montage d'une autre source ou sans TLS, une autre ligne `/etc/fstab` pour `/mnt/efs`, ou un dossier non monté qui contient des fichiers. Corriger la cause à la main, puis relancer.
- Si le montage échoue, le paquet, le dossier et la ligne `/etc/fstab` restent en place. Relancer la même commande reprend au montage.
- **Non testé sur une vraie VM** : le premier montage par le rôle. EFS était déjà monté, le rôle l'a seulement vérifié. L'installation depuis zéro est couverte par `efs_role.py`, avec un faux EFS.

### Jouer la phase `efs` seule

[Déposer d'abord le commit](#déposer-un-commit-sur-les-trois-vm), puis, depuis le même clone :

```bash
python3 - <<'PY'
import sys
sys.path.insert(0, 'scripts')
from cluster import Cluster, Config, ORDRE
c = Cluster(Config())
for nom in sorted(ORDRE):
    c.sans_changement(nom, 'efs')
print('efs : changed=0 sur les trois VM')
PY
```

Cette commande ne touche pas au cluster. Un script équivalent a donné `changed=0` sur les trois VM le 28/12/2026.

Elle s'arrête à la première VM que le rôle modifie, avec le message « changement(s) au second passage ». Lire alors le journal indiqué. Si le changement était voulu, relancer jusqu'à obtenir `changed=0` partout : les VM suivantes n'ont pas encore été traitées.

## Modes d'emploi

La démarche est toujours la même :

1. Créer une branche ([CONTRIBUTING](../CONTRIBUTING.md)).
2. Modifier les fichiers indiqués ci-dessous.
3. Lancer les tests : [lesquels, selon les fichiers modifiés](../CONTRIBUTING.md#tests-à-passer-avant-une-pr), et [comment](#tests).
4. Commiter, publier la branche, ouvrir la PR.
5. Lancer `scripts/cluster.py controle`, puis `reconstruire` ([README](../README.md#reconstruire-le-cluster)).

**Faits en réel sur les VM** : le passage de Kubernetes 1.30.14 à 1.37.4 par reconstruction, et l'ajout de l'IP publique au certificat de l'API. **Les autres changements n'ont pas été essayés** : les listes de fichiers viennent de la lecture du code.

### Changer la version de Kubernetes

Il n'y a pas de mise à jour sur place : `prepare` refuse une VM qui porte un cluster. Changer de version, c'est reconstruire.

**Le piège : le démontage n'accepte que deux versions, 1.30.14 et 1.37.4.** Il connaît la liste exacte des fichiers que chacune écrit, son **profil**. Un cluster dans une autre version se construirait, mais `reconstruire` refuserait ensuite de le démonter, après avoir déjà arrêté Argo CD et les applications. Or un profil se relève sur un nœud qui tourne dans cette version. D'où deux temps :

1. **Construire** : première partie du tableau, tests, puis `reconstruire`.
2. **Relever le profil aussitôt**, avant toute autre reconstruction : seconde partie du tableau, dans une seconde PR.

Pour le relevé, partir des fichiers de `ansible/tests/releves/` : type, mode, propriétaire, liens et nom de chaque fichier de `/var/lib/kubelet`. Points comparés entre les deux versions connues : [profils de version](SEC-65-cutover.md#profils-de-version). Si aucun profil ne peut être relevé, ne pas changer de version : l'équipe perdrait la reconstruction en une commande.

| Temps | Fichier | À changer |
| --- | --- | --- |
| 1 | [group_vars](../ansible/inventory/group_vars/k8s_cluster.yml) | `kube_version`, `kube_rpm_release`, et si besoin `cri_tools_rpm` et `containerd_pause_image` |
| 1 | [rôle kubernetes](../ansible/roles/kubernetes/tasks/main.yml) | Empreinte de la clé du dépôt, si elle change avec la version mineure |
| 1 | [cri.yml](../ansible/roles/common/tasks/cri.yml) et [control_plane](../ansible/roles/control_plane/tasks/main.yml) | Textes qui citent v1.37.4 |
| 1 | [fixture_cli.py](../ansible/tests/fixture_cli.py), [cluster_vm.py](../ansible/tests/cluster_vm.py) | Versions attendues par les tests |
| 1 | `docs/` et les README de `base/` | Option `--helm-kube-version` des commandes de rendu |
| 2 | [teardown-worker.py](../ansible/roles/workers/files/teardown-worker.py) | `VERSIONS` : fichiers propres à la version et série d'etcd |
| 2 | [cluster-noeud.sh](../scripts/cluster-noeud.sh) | `serie_etcd` : série d'etcd attendue |
| 2 | [teardown_worker.py](../ansible/tests/teardown_worker.py), [rebuild_teardown.py](../ansible/tests/rebuild_teardown.py), `ansible/tests/releves/` | Cas de test et relevés de la nouvelle version |

Vérifier aussi que Calico et Argo CD acceptent la nouvelle version. Un retour à une version plus ancienne demande `--remise-a-nu`, car l'installation refuse de rétrograder un paquet.

### Changer la version de Calico

1. Dans [group_vars](../ansible/inventory/group_vars/k8s_cluster.yml), changer `calico_version`.
2. Calculer l'empreinte du nouveau manifeste et la mettre dans `calico_manifest_checksum`, après `sha256:` :

   ```bash
   curl -fsSL https://raw.githubusercontent.com/projectcalico/calico/VERSION/manifests/calico.yaml | sha256sum
   ```

3. Mettre à jour les images attendues dans [regression.py](../ansible/tests/regression.py).

La phase `control-plane` compare Calico au cluster et l'applique en cas d'écart. Elle exige l'image `quay.io/calico/node` à cette version, puis attend le pod de `kube-1`, pas ceux des workers. Pour un changement de version, préférer une reconstruction, dont la recette vérifie le réseau entre tous les nœuds.

### Changer la version d'Argo CD

1. Remplacer [install.yaml](../base/argocd/install.yaml) par le manifeste officiel. L'adresse est en tête de [kustomization.yaml](../base/argocd/kustomization.yaml) : y changer aussi la version. Ne jamais modifier `install.yaml` à la main : les réglages locaux sont dans les fichiers `patch-*.yaml`.
2. [Rendre `base/argocd` et `base`](gitops.md#vérifier-un-changement-avant-de-le-déployer) avec l'image de la **nouvelle** version. [patch-server-finalizers.yaml](../base/argocd/patch-server-finalizers.yaml) vise une règle par sa position : si elle a bougé, le rendu échoue. C'est voulu, corriger la position après lecture.
3. Relire les points propres à la v3.6.7 dans le [runbook](SEC-65-findings.md#barrière-avant-la-synchronisation-manuelle), dont le nom `argocd-controller`.
4. Remplacer `v3.6.7` dans `docs/` et dans [base/traefik/README.md](../base/traefik/README.md).

Déploiement : [gitops.md](gitops.md#déployer-un-changement).

### Changer une IP ou une instance

| Ce qui change | Fichiers |
| --- | --- |
| Instance AWS d'un nœud | `aws_instance_id` dans [hosts.ini](../ansible/inventory/hosts.ini), l'exemple du [README](../README.md#première-connexion), et [cluster_vm.py](../ansible/tests/cluster_vm.py) |
| IP privée de `kube-2` ou `kube-3` | `kube_node_private_ip` dans [hosts.ini](../ansible/inventory/hosts.ini), et les tests |
| IP privée de `kube-1` | Idem, plus `kube_api_private_ip` dans [group_vars](../ansible/inventory/group_vars/k8s_cluster.yml). Les deux doivent être égales |
| IP publique de `kube-1` | [Procédure dédiée](hostnames.md#changer-dip-ou-passer-a-nipio) : nom de domaine et certificat de l'API |

Tests qui contiennent ces valeurs : `cluster_vm.py`, `cluster_command.py`, `efs_role.py`, `rebuild_teardown.py`, `teardown_control_plane_preflight.py` et `teardown_worker.py`.

- Les noms `kube-1`, `kube-2` et `kube-3`, et leur nombre, sont écrits dans le code. Ne pas les renommer ; ajouter un nœud est un vrai développement.
- **Remplacer une seule VM n'est pas prévu.** `reconstruire` refuse un mélange de nœuds avec et sans cluster.
- **Trois VM neuves** suivent le parcours « sans cluster », **non testé sur des instances neuves**. Le plus proche essai est `--remise-a-nu`, réussi au commit `a7f95ac`.

### Changer l'EFS

1. Modifier `efs_file_system_id` ou `efs_mount_point` dans [group_vars](../ansible/inventory/group_vars/k8s_cluster.yml).
2. Reporter la valeur dans [efs_role.py](../ansible/tests/efs_role.py). Pour le dossier de montage, changer aussi la fonction `recette_hote` de [cluster-noeud.sh](../scripts/cluster-noeud.sh).
3. Sur les VM actuelles, le rôle **refusera** : il ne remplace jamais un montage existant. L'ancien montage et sa ligne `/etc/fstab` sont à retirer à la main sur chaque VM, après avoir vérifié que rien ne l'utilise et que les données sont sauvegardées. Aucune procédure testée n'existe : le faire à deux.
4. [Jouer la phase `efs` seule](#jouer-la-phase-efs-seule), jusqu'à `changed=0` sur les trois VM. Puis [déployer ce commit](gitops.md#déployer-un-changement) : `recette` échoue tant qu'Argo CD est épinglé à l'ancien.

Le security group et les droits AWS du nouvel EFS ne sont pas gérés par ce dépôt.

### Ajouter une tâche

1. La mettre dans le rôle qui correspond au sujet, dans `tasks/main.yml` ou un fichier qu'il importe.
2. La rendre idempotente : `prepare`, `efs`, `control-plane` et `worker` sont rejouées et doivent finir à `changed=0`. Une commande qui ne fait que lire porte `changed_when: false`.
3. Si elle manipule un secret, ajouter `no_log: true`.
4. Une nouvelle commande dans le rôle `control_plane` ou `workers` doit être ajoutée à [fixture_cli.py](../ansible/tests/fixture_cli.py) : ce faux outil refuse tout appel inconnu.

### Ajouter une phase

1. Ajouter son nom à la liste de [phase.yml](../ansible/roles/common/tasks/phase.yml), avec une limite au control plane ou aux workers si besoin.
2. Dans [site.yml](../ansible/playbooks/site.yml), ajouter la tâche avec `tags: [never, ma-phase]`, sur le modèle de `efs`. Si la phase doit marcher avec ou sans cluster, ajouter son nom à `sec65_transition_phases`.
3. L'appeler dans [cluster.py](../scripts/cluster.py) : `construire` pour la construction, `recette` pour la vérification, `reconstruire` pour une étape avant démontage. `self.phase` lance la phase, `self.sans_changement` exige en plus `changed=0`.
4. Mettre à jour les listes de phases attendues dans [cluster_command.py](../ansible/tests/cluster_command.py) et la fausse VM [cluster_vm.py](../ansible/tests/cluster_vm.py).
5. Écrire son test, sur le modèle de [efs_role.py](../ansible/tests/efs_role.py), et l'ajouter au tableau de [CONTRIBUTING](../CONTRIBUTING.md#tests-à-passer-avant-une-pr).

## Tests

Aucun ne touche aux VM ni à AWS. À lancer depuis la racine du dépôt, sous Linux. Installer les outils hors du dépôt, une seule fois :

```bash
python3 -m venv ~/venv-kube-infra
~/venv-kube-infra/bin/pip install ansible-core==2.22.1 yamllint
```

C'est la version d'Ansible des VM, essayée ici avec Python 3.13. Ne pas utiliser `ansible/requirements.txt` sur un poste : ses empreintes sont celles des VM ARM64. `shellcheck` s'installe avec les paquets du système. Puis, dans chaque terminal :

```bash
export PATH="$HOME/venv-kube-infra/bin:$PATH" ANSIBLE_CONFIG="$PWD/ansible/ansible.cfg"
```

**Contrôles rapides**, à lancer à chaque changement, environ 1 s chacun :

```bash
ansible-playbook -i ansible/tests/inventory.yml --syntax-check ansible/playbooks/site.yml
ansible-inventory -i ansible/inventory/hosts.ini --graph
yamllint -d '{extends: default, rules: {line-length: disable}}' ansible/playbooks/site.yml ansible/roles ansible/inventory/group_vars
bash -n scripts/cluster-noeud.sh
shellcheck scripts/cluster-noeud.sh
```

**Tests de comportement.** Durées relevées le 28/12/2026 ; elles varient avec la machine.

| Commande | Ce que cela prouve | Durée |
| --- | --- | --- |
| `python3 ansible/tests/cluster_errors.py` | Une panne de l'API ou de containerd n'est jamais lue comme « rien à signaler » | 1 à 2 s |
| `python3 ansible/tests/containerd_state.py` | Le contrôle de la configuration containerd chargée | moins de 1 s |
| `python3 ansible/tests/teardown_worker.py` | Le démontage d'un worker et ses refus | 1 à 2 s |
| `python3 scripts/test-sec65-gitops.py` | Le contrôle avant synchronisation Argo CD. Avec deux rendus en argument, vérifie aussi leur contenu | 48 s |
| `python3 ansible/tests/efs_role.py` | Le rôle `efs` : VM vierge, déjà montée, refus et panne | 1 min 30 à 2 min 30 |
| `unshare --user --map-current-user --net python3 ansible/tests/teardown_control_plane_preflight.py` | Les contrôles avant démontage de `kube-1` | 1 min 30 à 2 min |
| `unshare --user --map-current-user --net python3 ansible/tests/prerequisites_sysctl.py` | La phase `prepare` et ses réglages réseau | 3 min à 3 min 30 |
| `python3 ansible/tests/regression.py` | Les refus et reprises de `control-plane`, `join-token` et `worker` | 4 min 30 à 6 min |
| `python3 ansible/tests/cluster_command.py` | La commande complète contre trois fausses VM, avec coupures et reprises | 8 à 10 min |
| `python3 ansible/tests/rebuild_teardown.py` | Le démontage, l'archivage et la remise à nu, avec le vrai `site.yml` | 18 à 20 min |
| `ansible-playbook -i localhost, ansible/tests/offline.yml` | Les fichiers donnés à `kubeadm` et containerd, avec les vrais programmes. Demande `kubeadm` 1.37.4 et `containerd` | 12 s |

`unshare` isole le test du réseau. Lancer les tests longs un par un : `regression.py` a déjà échoué par dépassement de délai sur une machine chargée.

**Ce qu'ils ne prouvent pas** : une vraie session SSM, un vrai montage EFS, l'installation des paquets sur ARM64, ni le comportement du cluster. Seules `reconstruire` et `recette` sur les VM le prouvent.
