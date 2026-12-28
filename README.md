> Dépôt parent : [kube-securepods](https://github.com/Deniz09OK/kube-securepods)

# kube-infra

Ce dépôt construit et configure le cluster Kubernetes de l'équipe SecurePods, pour le projet Epitech « KUBE — Sailing through the Clouds ». Il contient deux choses :

- `ansible/` et `scripts/` : de quoi construire le cluster sur trois machines virtuelles AWS, avec une seule commande ;
- `base/` : les outils installés dans le cluster, déployés depuis Git par Argo CD.

L'application métier est dans un autre dépôt, [kube-app](https://github.com/Deniz09OK/kube-app). Nouveau sur le projet ? Lire d'abord [l'architecture](./docs/architecture.md) : elle explique chaque technologie et se termine par un [lexique](./docs/architecture.md#petit-lexique).

## État réel

Au 28 décembre 2026 :

| En place et vérifié | Prévu, absent du dépôt |
| --- | --- |
| Cluster Kubernetes 1.37.4 à trois nœuds, réseau Calico | HTTPS avec un certificat reconnu (cert-manager) |
| Reconstruction en une commande, avec reprise après coupure | Gestion des secrets (Sealed Secrets) |
| Disque réseau partagé (Amazon EFS) monté sur les trois VM | Utilisation d'EFS par les applications |
| Argo CD (déploie depuis Git), Traefik (entrée HTTPS), Headlamp (tableau de bord, accès interne seulement) | Connexion unique (Keycloak, OIDC) |
| whoami, service de test exposé en HTTPS avec un certificat de test | Métriques et journaux (VictoriaMetrics, Loki, Grafana Alloy, Grafana) |
| | ValidatingAdmissionPolicy, registre d'images privé, déploiement de kube-app |

Ce qui est prouvé, ticket par ticket, et ce qui ne l'est pas : [suivi de l'epic SEC-1](./docs/SEC-1-tickets.md).

## Je veux…

| Je veux… | Page |
| --- | --- |
| comprendre le projet et les technologies | [Architecture](./docs/architecture.md) |
| me connecter pour la première fois | [Première connexion](#première-connexion) |
| démarrer les VM, vérifier le cluster, utiliser `kubectl` | [Exploitation](./docs/exploitation.md) |
| trouver le mot de passe d'Argo CD | [Exploitation](./docs/exploitation.md#mot-de-passe-dargo-cd) |
| comprendre une erreur | [Dépannage](./docs/exploitation.md#dépannage-par-symptôme) |
| reconstruire le cluster | [Reconstruire](#reconstruire-le-cluster) |
| changer une version, une IP, l'EFS, ou ajouter une tâche Ansible | [Ansible](./docs/ansible.md#modes-demploi) |
| lancer les tests | [Tests](./docs/ansible.md#tests) |
| déployer un changement, ajouter un outil dans le cluster | [GitOps](./docs/gitops.md) |
| choisir le nom public d'un service | [Noms d'hôtes](./docs/hostnames.md) |
| proposer une modification | [CONTRIBUTING](./CONTRIBUTING.md) |
| savoir ce qui est prouvé pour chaque ticket | [Tickets SEC-1](./docs/SEC-1-tickets.md) |
| reconstruire en gardant des données | [Parcours avec données](./docs/SEC-65-avec-donnees.md) |
| reprendre une reconstruction bloquée | [Référence avancée : démontage et reprise](./docs/SEC-65-cutover.md) |
| lancer une phase à la main, réémettre le certificat de l'API | [Référence avancée : runbook](./docs/SEC-65-findings.md) |

## Démarrage rapide

### Prérequis

- Un poste Linux ou WSL (macOS non essayé).
- Python 3.9 ou plus, `git`, AWS CLI v2, `session-manager-plugin`. OpenSSL 3 pour la commande `kubeconfig`.
- Un accès AWS avec le droit `ssm:StartSession` sur les trois VM. C'est le seul que la commande utilise : ni `SendCommand`, ni tunnel, ni SSH. Démarrer les VM demande un droit de plus, à voir avec le [guide d'équipe](https://epitechmsc2027.atlassian.net/wiki/spaces/KUBE/pages/190808065/Guide+VM+AWS+KubeQuest).

**SSM Session Manager** est le service AWS qui ouvre un terminal sur une VM sans SSH ni clé. Tout passe par lui.

Le profil AWS, la région, les instances et les IP sont dans [hosts.ini](./ansible/inventory/hosts.ini). La variable `AWS_PROFILE` remplace le profil.

### Première connexion

1. Installer les prérequis et cloner ce dépôt. Tant que la branche `feat/SEC-65-k8s-137-rebuild` n'est pas fusionnée dans `main`, se placer dessus : `git switch feat/SEC-65-k8s-137-rebuild`. `main` contient encore l'ancienne version.
2. Créer le profil AWS avec son propre compte : `aws configure sso --profile kubequest2`. Répondre :
   - adresse du portail SSO (`SSO start URL`) : voir le Step 3 du [guide d'équipe](https://epitechmsc2027.atlassian.net/wiki/spaces/KUBE/pages/190808065/Guide+VM+AWS+KubeQuest) ;
   - région SSO (`SSO region`) : `eu-west-3` ;
   - compte `kubequest2`, rôle `kubequest2-student` ;
   - région des VM (`Default client Region`) : `eu-central-1`.

   Garder le nom de profil `kubequest2`, celui de `hosts.ini`. Ensuite, à chaque session expirée : `aws sso login --profile kubequest2`.
3. Vérifier que les VM sont [démarrées](./docs/exploitation.md#démarrer-les-vm) : elles s'arrêtent chaque jour à 21h00 (Paris).
4. Tester l'accès à `kube-1`, puis quitter avec `exit` :
   `aws ssm start-session --profile kubequest2 --region eu-central-1 --target i-0a7fdfcf2f4f55a8f`
5. Lancer `scripts/cluster.py ping`. Résultat attendu : `ANSIBLE : 3 pong sur 3`.

Ce parcours n'a pas encore été essayé par un autre membre de l'équipe : signaler tout écart dans SEC-11.

`ping` ouvre une session SSM sur chaque VM et y lance `ansible <nœud> -m ping`. Ce n'est pas un ping depuis le poste : Ansible tourne localement sur chaque VM, car nos droits AWS refusent `SendCommand` et le port-forwarding, dont il aurait besoin pour se connecter à distance.

## Reconstruire le cluster

Une commande, depuis le poste. Elle démonte le cluster existant, reconstruit les trois nœuds, installe Argo CD au commit du dépôt local et vérifie le résultat. Sur des VM sans cluster, elle passe directement à la reconstruction. Étape par étape : [ordre exécuté](./docs/ansible.md#ordre-exécuté-par-reconstruire).

**Elle détruit tout le contenu du cluster, sans sauvegarde.** Les VM, leurs disques et EFS sont conservés.

Il faut un clone sans modification locale, placé sur un commit **déjà publié** sur GitHub : c'est ce commit qui est déployé.

```bash
scripts/cluster.py controle        # lecture seule : état des VM et ce que ferait la reconstruction
scripts/cluster.py reconstruire    # demande de taper le nom du cluster, puis fait tout
scripts/cluster.py recette         # vérifie un cluster en service
scripts/cluster.py ping            # « ansible -m ping » sur chacune des trois VM, sans rien changer
scripts/cluster.py kubeconfig      # accès admin personnel de 24 h, dans ~/.kube/kube-securepods.conf
```

- Commencer par `controle`. Prévoir au moins 90 min avant 21h00 (Paris), heure d'arrêt automatique des VM : la commande prévient en dessous.
- Durée mesurée sur les VM au commit `ab6f80b` : **14 min 59 s**. Avec `--remise-a-nu` : 17 min 13 s, mesurée au commit `a7f95ac`, avant l'ajout de la phase EFS.
- `reconstruire --remise-a-nu` retire aussi les paquets, les images et la configuration entre le démontage et la reconstruction, pour repartir [presque d'une VM vierge](./docs/SEC-65-cutover.md#remise-à-nu).
- **`reconstruire` ne s'arrête pas si le rôle EFS modifie une VM**, seulement s'il échoue ou refuse. Pour l'exiger, [jouer cette phase seule](./docs/ansible.md#jouer-la-phase-efs-seule) avant.
- `recette` ne détruit rien, mais crée puis supprime le namespace `sec65-test`. Elle rejoue `efs`, `control-plane` et `worker`, et échoue si une tâche change quelque chose. La lancer depuis le [commit déployé](./docs/exploitation.md#vérifier-le-cluster).
- Sans terminal interactif, `--confirmer kube-securepods` remplace la question.
- S'il existe un PV, un PVC (volumes Kubernetes) ou une clé Sealed Secrets, la commande refuse : suivre le parcours [avec données](./docs/SEC-65-avec-donnees.md).
- **Ce refus ne voit pas les données hors PV** : `emptyDir` est effacé, `hostPath` et les montages NFS ou EFS directs restent en place sans être sauvegardés. La commande liste ces volumes, hors `kube-system`, avant la confirmation. Elle ne voit pas ce qu'une application écrit ailleurs.
- `controle` teste aussi, sans rien modifier, si `--remise-a-nu` serait refusée par rpm. Dans ce cas, reconstruire sans cette option.

Si la commande s'arrête, ne rien effacer : [que faire selon le message](./docs/exploitation.md#si-reconstruire-sarrête).
