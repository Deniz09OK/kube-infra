# Architecture et technologies

Cette page explique de quoi le cluster est fait et pourquoi. Pour agir, partir de l'[index du README](../README.md#je-veux).

## Vue d'ensemble

**Kubernetes** fait tourner des applications en conteneurs sur plusieurs machines et les relance quand elles tombent. L'ensemble de ces machines s'appelle un **cluster**, et chaque machine un **nœud**. Le plus petit objet lancé par Kubernetes est le **pod** : un ou plusieurs conteneurs qui partagent une adresse IP.

Notre cluster a trois nœuds, qui sont trois machines virtuelles (VM) AWS :

- `kube-1` est le **control plane** : il porte les composants qui pilotent le cluster. Il accepte aussi des applications.
- `kube-2` et `kube-3` sont des **workers** : ils ne font tourner que des applications et les agents du nœud.

Les noms du schéma sont expliqués [plus bas](#rôle-et-raison-de-chaque-technologie), et les mots de Kubernetes dans le [lexique](#petit-lexique).

```mermaid
flowchart TB
  poste["Poste de l'équipe<br/>scripts/cluster.py"]
  client["Navigateur ou curl"]
  github["GitHub<br/>Deniz09OK/kube-infra"]
  ssm["AWS SSM<br/>Session Manager"]
  efs[("Amazon EFS<br/>monté sur /mnt/efs")]

  subgraph cluster["Cluster kube-securepods, AWS eu-central-1"]
    subgraph kube1["kube-1, control plane, 10.0.0.98"]
      traefik["Traefik<br/>ports 80 et 443"]
      api["API Kubernetes<br/>port 6443"]
      etcd[("etcd")]
    end
    subgraph kube2["kube-2, worker, 10.0.0.212"]
      kubelet2["kubelet et containerd"]
    end
    subgraph kube3["kube-3, worker, 10.0.0.213"]
      kubelet3["kubelet et containerd"]
    end
    subgraph pods["Pods placés par Kubernetes, reliés par Calico"]
      argocd["Argo CD"]
      headlamp["Headlamp"]
      whoami["whoami, 2 pods"]
    end
  end

  poste -->|"session interactive"| ssm
  ssm --> kube1
  ssm --> kube2
  ssm --> kube3
  client -->|"HTTPS, 63.188.247.207"| traefik
  traefik --> whoami
  github -->|"lu par Argo CD"| argocd
  argocd -->|"applique base/"| api
  api <--> etcd
  kubelet2 --> api
  kubelet3 --> api
  kube1 ---|"NFS dans TLS"| efs
  kube2 ---|"NFS dans TLS"| efs
  kube3 ---|"NFS dans TLS"| efs
```

`kube-1` a aussi un kubelet et containerd, non dessinés. Il n'y a qu'un control plane et qu'un etcd : si `kube-1` s'arrête, l'API et l'accès HTTPS s'arrêtent aussi.

## Réseau et adresses

Une plage d'adresses est notée en CIDR : `192.168.0.0/16` désigne toutes les adresses en `192.168.x.x`.

| Élément | Valeur | Fixé dans |
| --- | --- | --- |
| `kube-1`, IP privée | `10.0.0.98` | [hosts.ini](../ansible/inventory/hosts.ini) |
| `kube-2`, IP privée | `10.0.0.212` | [hosts.ini](../ansible/inventory/hosts.ini) |
| `kube-3`, IP privée | `10.0.0.213` | [hosts.ini](../ansible/inventory/hosts.ini) |
| `kube-1`, IP publique stable (Elastic IP) | `63.188.247.207` | [cluster-domain.yaml](../base/cluster-domain.yaml) et [group_vars](../ansible/inventory/group_vars/k8s_cluster.yml) |
| API Kubernetes | `10.0.0.98:6443` | [group_vars](../ansible/inventory/group_vars/k8s_cluster.yml) |
| Réseau des pods | `192.168.0.0/16` | [group_vars](../ansible/inventory/group_vars/k8s_cluster.yml) |
| Noms publics | `<service>.63.188.247.207.sslip.io` | [cluster-domain.yaml](../base/cluster-domain.yaml), convention dans [hostnames.md](hostnames.md) |

Les IP publiques de `kube-2` et `kube-3` changent : ne jamais les utiliser.

Le **security group** est le pare-feu AWS devant les VM. Il n'est pas géré par ce dépôt. Relevé le 28/12/2026 : ports 80 et 443 ouverts à tous, tout le trafic ouvert entre les trois nœuds, rien d'autre. Les ports 22 (SSH) et 6443 (API) sont donc fermés depuis Internet.

## Chemin d'une requête HTTPS

Exemple avec `https://whoami.63.188.247.207.sslip.io`, le seul service exposé aujourd'hui :

1. **sslip.io**, un DNS public, traduit ce nom en `63.188.247.207`, l'IP qu'il contient.
2. Le security group laisse passer le port 443 jusqu'à `kube-1`.
3. **Traefik** reçoit la connexion. Son pod est fixé sur `kube-1`, dont il occupe les ports 80 et 443 (`hostPort`).
4. Traefik termine le TLS (le chiffrement de HTTPS) avec un certificat Let's Encrypt **staging**, c'est-à-dire de test. Un navigateur le signale comme non reconnu : c'est normal.
5. Traefik cherche l'**Ingress** du nom demandé. Un Ingress est la règle « ce nom va vers ce service » : [ingress.yaml](../base/whoami/ingress.yaml).
6. La requête part vers un des deux pods du **Service** `whoami`. Un Service est une adresse stable devant des pods qui changent. Si le pod est sur un autre nœud, le trafic passe par Calico.

`http://` sur le port 80 répond 404. C'est voulu : la redirection vers HTTPS n'est pas activée ([détail](../base/traefik/README.md#entrypoints)).

## Chemin d'un changement Git

Il y a deux chemins, selon ce qui change :

- **Le contenu du cluster** (`base/`) : commit publié, puis Argo CD, puis API Kubernetes. Argo CD est bloqué sur un commit précis et ne synchronise rien tout seul. **Un `git push` ou une fusion ne déploie donc rien.** Marche à suivre : [gitops.md](gitops.md#déployer-un-changement).
- **Les VM et le cluster lui-même** (`ansible/`, `scripts/`) : commit publié, puis `scripts/cluster.py`, puis session SSM. Chaque VM télécharge ce commit depuis GitHub, compare son empreinte au clone local, puis lance Ansible sur elle-même. Marche à suivre : [ansible.md](ansible.md).

## Rôle et raison de chaque technologie

« Choix d'équipe » : le dépôt donne l'alternative écartée ; la justification est dans le Journal de décisions Confluence.

### En place

| Technologie | Ce qu'elle fait | Pourquoi ici |
| --- | --- | --- |
| **AWS SSM Session Manager** | Ouvre un terminal sur une VM par l'API AWS | Ni port SSH ouvert, ni clé à partager. Seules les sessions interactives sont permises : nos droits AWS refusent `SendCommand` et le port-forwarding |
| **Ansible** | Amène une machine à l'état décrit dans des fichiers YAML | Refaire les VM à l'identique. Il tourne **sur chaque VM**, car une connexion à distance demanderait des droits refusés |
| **kubeadm** | Crée le control plane et y joint les workers | Lancé par les rôles Ansible `control_plane` et `workers` |
| **kubelet** | Agent de chaque nœud : lance les pods et surveille leur santé | Composant obligatoire d'un nœud |
| **containerd** | Moteur qui exécute les conteneurs, piloté par le kubelet | Fourni par les dépôts Amazon Linux |
| **etcd** | Base de données du cluster : tous les objets Kubernetes | Installé par kubeadm, un seul membre, sur le disque de `kube-1`. Aucune sauvegarde |
| **Calico** | Réseau entre pods, y compris d'un nœud à l'autre (plugin CNI) | Sans réseau de pods, un nœud ne devient pas `Ready` |
| **CoreDNS** | DNS interne : traduit le nom d'un Service en adresse | Installé par kubeadm |
| **Traefik** | Point d'entrée HTTP(S), lit les Ingress | Choix d'équipe, plutôt que Gateway API |
| **Argo CD** | Compare le cluster au dépôt Git et applique `base/` : c'est le **GitOps** | Choix d'équipe, plutôt que FluxCD |
| **Kustomize** et **Helm** | Assemblent les fichiers YAML. Helm installe un paquet tout fait (un **chart**), Kustomize assemble et modifie | Exécutés par Argo CD. Helm ne sert qu'à Traefik |
| **Headlamp** | Interface web en lecture pour voir le cluster | Choix d'équipe, plutôt que kubernetes-dashboard. Pas encore exposé |
| **whoami** | Petit service de test qui affiche la requête reçue | Prouve la chaîne HTTPS. Jetable |
| **Amazon EFS** | Disque réseau partagé par les trois VM (protocole NFS, dans un tunnel TLS) | Monté sur les VM. **Aucun pod ne l'utilise encore** : ni volume Kubernetes, ni pilote EFS dans le dépôt |

### Prévu, absent du dépôt

Choix notés dans [AGENT.md](../AGENT.md#prévu-non-installé), sans aucun fichier à ce jour : cert-manager, Sealed Secrets, Keycloak et connexion OIDC, VictoriaMetrics, Loki, Grafana Alloy, Grafana, ValidatingAdmissionPolicy, registre d'images privé.

Un pod `argocd-dex-server` tourne déjà : il est livré avec Argo CD, mais aucune connexion OIDC n'est configurée.

## Versions et fichier où chacune est fixée

Une version se change dans son fichier, jamais à la main sur une VM. Méthode : [ansible.md](ansible.md#modes-demploi) et [gitops.md](gitops.md).

| Composant | Version | Fixée dans |
| --- | --- | --- |
| Kubernetes (`kubeadm`, `kubelet`, `kubectl`) | 1.37.4, paquet `150500.1.1` | [group_vars](../ansible/inventory/group_vars/k8s_cluster.yml), `kube_version` et `kube_rpm_release` |
| `crictl` (paquet `cri-tools`) | 1.37.0 | [group_vars](../ansible/inventory/group_vars/k8s_cluster.yml), `cri_tools_rpm` |
| Image `pause` | 3.10.1 | [group_vars](../ansible/inventory/group_vars/k8s_cluster.yml), `containerd_pause_image` |
| Calico | v3.33.1 | [group_vars](../ansible/inventory/group_vars/k8s_cluster.yml), `calico_version` et `calico_manifest_checksum` |
| `ansible-core` | 2.22.1 | [requirements.txt](../ansible/requirements.txt) |
| Python d'Ansible | 3.13 | [cluster-noeud.sh](../scripts/cluster-noeud.sh), fonction `deposer` |
| Argo CD | v3.6.7 | [install.yaml](../base/argocd/install.yaml) |
| Traefik | v3.7.19, chart 42.4.1 | [kustomization.yaml](../base/traefik/kustomization.yaml) |
| Headlamp | v0.46.0 | [deployment.yaml](../base/headlamp/deployment.yaml) |
| whoami | v1.12.0 | [deployment.yaml](../base/whoami/deployment.yaml) |
| Système des VM | Amazon Linux 2023, ARM64 | Exigé par [identity.yml](../ansible/roles/common/tasks/identity.yml), non installé par le dépôt |

Versions **non figées**, relevées sur `kube-1` le 28/12/2026 :

| Composant | Version relevée | Choisie par |
| --- | --- | --- |
| containerd | 2.2.7 | Le dépôt Amazon Linux. [Le rôle](../ansible/roles/containerd/tasks/main.yml) exige seulement une version 2.x |
| `runc` | 1.3.6 | Dépendance de containerd |
| `kubernetes-cni` | 1.9.1 | Dépendance des paquets Kubernetes |
| `amazon-efs-utils` | 3.3.1 | Le dépôt Amazon Linux. [Le rôle](../ansible/roles/efs/tasks/main.yml) ne le met jamais à jour |
| etcd et CoreDNS | série 3.7 et v1.14.6 | kubeadm 1.37.4 |

## Petit lexique

| Mot | Sens |
| --- | --- |
| **Manifeste** | Fichier YAML qui décrit un objet Kubernetes |
| **Namespace** | Compartiment du cluster : chaque outil a le sien (`argocd`, `traefik`…) |
| **Deployment**, **DaemonSet** | Objets qui créent des pods : un nombre choisi de copies, ou une copie par nœud |
| **Secret** | Objet qui contient une valeur sensible. Il est encodé, pas chiffré : ne jamais le copier |
| **CRD** | Définition d'un nouveau type d'objet, ajoutée par un outil comme Argo CD ou Traefik |
| **PV et PVC** | Volume de stockage, et demande de volume faite par une application |
| **`emptyDir`, `hostPath`** | Dossier temporaire effacé avec le pod, et dossier du nœud prêté au pod |
| **Readiness probe** | Test répété qui dit si un pod peut recevoir du trafic |
| **Affinity, anti-affinity** | Règles qui rapprochent ou éloignent des pods |
| **OIDC** | Protocole de connexion unique : un seul compte pour plusieurs outils |
| **ACME** | Protocole d'obtention automatique d'un certificat, utilisé par Let's Encrypt |
| **SHA** | Identifiant d'un commit Git |

Mots propres à ce projet :

| Mot | Sens |
| --- | --- |
| **Recette** | Vérification finale du cluster : `scripts/cluster.py recette` |
| **Campagne** | Un démontage et la reconstruction qui le suit, avec un identifiant et une fenêtre d'une heure |
| **Reçu** | Preuve signée par une VM qu'elle est bien démontée, exigée par l'étape suivante |
| **Commit déposé** | Code présent sur les VM, utilisé par Ansible |
| **Commit déployé** | Commit épinglé dans Argo CD, donc le contenu du cluster |
| **NO-GO** | Ne pas continuer |
