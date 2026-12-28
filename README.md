> Repo parent : [kube-securepods](https://github.com/Deniz09OK/kube-securepods)

# kube-infra

Repo GitOps **infra** du projet Epitech "KUBE — Sailing through the Clouds" (equipe SecurePods). Provisioning du cluster Kubernetes (Ansible) et deploiement des outils de plateforme, synchronise par ArgoCD.

## Contenu

- Provisioning Ansible : rebuild sur hôtes vierges, ou démontage contrôlé puis rebuild sur les mêmes VM (cluster v1.30.14 ou v1.37.4)
- Traefik (Ingress), ArgoCD (GitOps), Headlamp (dashboard)
- VictoriaMetrics (monitoring) + Loki/Grafana Alloy (logging)
- Keycloak + dex (OIDC), RBAC, Sealed Secrets, ValidatingAdmissionPolicy
- cert-manager (HTTPS), registre d'images prive

## Repo lie

- [kube-app](https://github.com/Deniz09OK/kube-app) — repo GitOps de l'application

## Reconstruire le cluster

Une commande, depuis un poste Linux ou WSL (macOS non essayé). Elle démonte le cluster existant, puis reconstruit les trois nœuds avec `ansible/playbooks/site.yml`, installe Argo CD au SHA du dépôt local et vérifie le résultat. Sur des VM sans cluster, elle passe directement à la reconstruction.

**Elle détruit tout le contenu du cluster, sans sauvegarde.** Les VM, leurs disques et EFS sont conservés.

### Prérequis

- Python 3.9 ou plus, `git`, AWS CLI v2, `session-manager-plugin`. OpenSSL 3 pour la commande `kubeconfig`.
- Une session AWS ouverte (`aws sso login`) avec le droit `ssm:StartSession` sur les trois VM. Rien d'autre : ni `SendCommand`, ni tunnel, ni SSH.
- Un clone sans modification locale, placé sur un commit **déjà publié** sur GitHub : c'est ce commit qui est déployé.

Le profil AWS, la région, les instances et les IP sont dans [hosts.ini](./ansible/inventory/hosts.ini). `AWS_PROFILE` remplace le profil.

### Commandes

```bash
scripts/cluster.py controle        # lecture seule : état des VM et ce que ferait la reconstruction
scripts/cluster.py reconstruire    # demande de taper le nom du cluster, puis fait tout
scripts/cluster.py recette         # vérifie un cluster en service
scripts/cluster.py ping            # « ansible -m ping » sur chacune des trois VM, sans rien changer
scripts/cluster.py kubeconfig      # accès admin personnel de 24 h, dans ~/.kube/kube-securepods.conf
```

- Commencer par `controle`. Prévoir au moins 90 min avant 21h00 (Paris), heure d'arrêt automatique des VM : la commande prévient en dessous.
- Durée mesurée sur les VM : 14 min 08 s, ou 17 min 13 s avec `--remise-a-nu`. Ces mesures précèdent l'ajout de la phase EFS, qui passe deux fois sur chaque nœud.
- `reconstruire --remise-a-nu` retire aussi les paquets, les images et la configuration entre le démontage et la reconstruction, pour repartir [presque d'une VM vierge](./docs/SEC-65-cutover.md#remise-à-nu).
- `recette` ne détruit rien, mais crée puis supprime le namespace `sec65-test`. Elle rejoue `efs`, `control-plane` et `worker`, et échoue si une tâche change quelque chose.
- Sans terminal interactif, `--confirmer kube-securepods` remplace la question.
- S'il existe un PV, un PVC ou une clé Sealed Secrets, la commande refuse : suivre le parcours [avec données](./docs/SEC-65-avec-donnees.md).
- **Ce refus ne voit pas les données hors PV** : `emptyDir` est effacé, `hostPath` et les montages NFS ou EFS directs restent en place sans être sauvegardés. La commande liste ces volumes, hors `kube-system`, avant la confirmation. Elle ne voit pas ce qu'une application écrit ailleurs.
- `controle` teste aussi, sans rien modifier, si `--remise-a-nu` serait refusée par rpm. Dans ce cas, reconstruire sans cette option.

### Vérifier la connexion et Ansible

`scripts/cluster.py ping` ouvre une session SSM sur chaque VM, y lance `ansible <nœud> -m ping` et exige trois `pong`. Ce n'est pas un ping depuis le poste : Ansible tourne localement sur chaque VM, car nos droits AWS refusent `SendCommand` et le port-forwarding, dont Ansible aurait besoin pour se connecter à distance.

Pour reproduire la connexion depuis un autre poste, sans clé SSH :

1. Installer les [prérequis](#prérequis) et cloner ce dépôt.
2. Créer le profil AWS avec son propre compte : `aws configure sso --profile kubequest2`. Répondre :
   - adresse du portail SSO (`SSO start URL`) : voir le Step 3 du [guide d'équipe](https://epitechmsc2027.atlassian.net/wiki/spaces/KUBE/pages/190808065/Guide+VM+AWS+KubeQuest) ;
   - région SSO (`SSO region`) : `eu-west-3` ;
   - compte `kubequest2`, rôle `kubequest2-student` ;
   - région des VM (`Default client Region`) : `eu-central-1`.

   Garder le nom de profil `kubequest2`, celui de `hosts.ini`. Ensuite, à chaque session expirée : `aws sso login --profile kubequest2`.
3. Tester l'accès à une VM (identifiants dans [hosts.ini](./ansible/inventory/hosts.ini)), puis quitter avec `exit` :
   `aws ssm start-session --profile kubequest2 --region eu-central-1 --target i-0a7fdfcf2f4f55a8f`
4. Lancer `scripts/cluster.py ping`. Résultat attendu : `ANSIBLE : 3 pong sur 3`.

`Ansible absent` signifie que `reconstruire` n'a jamais tourné sur cette VM : c'est cette commande qui l'installe.

### Stockage EFS

Le rôle Ansible [efs](./ansible/roles/efs/tasks/main.yml) monte le système de fichiers partagé sur `/mnt/efs`, en TLS, sur les trois VM. Il installe `amazon-efs-utils` s'il manque et écrit la ligne `/etc/fstab` qui remonte EFS à chaque démarrage. L'identifiant et le point de montage sont dans [group_vars](./ansible/inventory/group_vars/k8s_cluster.yml).

- `reconstruire` lance cette phase sur chaque nœud avant tout démontage : si elle échoue, le cluster en service n'est pas touché.
- Sur une VM déjà montée, elle ne change rien. Elle ne démonte jamais et ne touche ni aux fichiers ni à leurs droits.
- Elle refuse, sans rien modifier, un montage d'une autre source ou sans TLS, une autre ligne `/etc/fstab` pour `/mnt/efs`, ou un dossier non monté qui contient des fichiers. Corriger la cause à la main, puis relancer.
- Si le montage échoue, le paquet, le dossier et la ligne `/etc/fstab` restent en place. Relancer la même commande reprend au montage.

### Si la commande s'arrête

Elle s'arrête au premier échec et ne relance jamais une action seule. Les journaux sont dans `.cluster/journaux/` (hors Git).

| Message | Que faire |
| --- | --- |
| `ARRÊT : …` (code 1) | Lire la cause affichée et la corriger. Si la reconstruction avait commencé : `reconstruire --reprendre`, avec le même commit et les mêmes options |
| `RÉSULTAT INCONNU` (code 70) | La session a été coupée et l'étape a pu continuer. Attendre, lancer `controle --reprendre`, puis `reconstruire --reprendre` s'il l'accepte |
| `FENÊTRE PASSÉE OU VM REDÉMARRÉE` | Le démontage avait commencé. `reconstruire --reprendre` ouvre une nouvelle heure pour la même campagne, si l'état des VM le permet. Il demande une confirmation propre à ce cas : `kube-securepods:nouvelle-fenetre` |
| `remise à nu interrompue` | `reconstruire --reprendre` la termine, dans la même liste de paquets et de fichiers |
| `état partiel` ou `démontage interrompu en cours d'action` | Aucune reprise automatique. Ne rien effacer, suivre [arrêt et reprise](./docs/SEC-65-cutover.md#4-arrêt-réconciliation-et-reprise) |

`--reprendre` ne démonte jamais un nœud déjà reconstruit.

### Kubeconfig

`scripts/cluster.py kubeconfig` crée un certificat nominatif valable 24 h. Il voyage chiffré dans la session SSM et n'est écrit que sur le poste, en `0600`, hors du dépôt. Le port 6443 est fermé depuis Internet : tant que l'équipe ne décide pas de l'ouvrir à une IP, ce fichier ne suffit pas depuis un poste. Utiliser alors `sudo kubectl --kubeconfig=/etc/kubernetes/admin.conf` dans une session SSM sur `kube-1`. Ne jamais copier `admin.conf`.

## Documentation

- [Parcours sans données](./docs/SEC-65-cutover.md) : ce que fait la commande, ses gardes, l'arrêt et la reprise.
- [Parcours avec données](./docs/SEC-65-avec-donnees.md) : sauvegardes prouvées avant de commencer.
- [Runbook SEC-65](./docs/SEC-65-findings.md) : versions, phases Ansible, Argo CD, certificat de l'API, restauration etcd.

Voir [AGENT.md](./AGENT.md) pour le detail complet et [CONTRIBUTING.md](./CONTRIBUTING.md) pour la convention de commits.
