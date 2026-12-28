# AGENT.md — kube-infra

Contexte et règles pour toute personne, ou tout outil d'IA, qui modifie ce dépôt. Présentation générale : [README](./README.md).

## Contexte

Dépôt GitOps **infra** du projet Epitech « KUBE — Sailing through the Clouds » (équipe SecurePods). Il construit le cluster Kubernetes et déploie les outils de plateforme. L'application métier vit dans `kube-app`. Documentation d'ensemble : dépôt parent `kube-securepods`.

## Ce qui est vrai aujourd'hui

- Trois VM AWS Amazon Linux 2023 ARM64 : `kube-1` (control plane, accepte aussi des applications, IP publique stable), `kube-2` et `kube-3` (workers, IP publique changeante, IP privée stable).
- **Accès** : sessions **interactives** AWS SSM seulement. Ni SSH, ni `SendCommand`, ni port-forwarding : nos droits les refusent. Ne pas proposer le plugin de connexion `aws_ssm` ni un tunnel.
- **Ansible tourne localement sur chaque VM**, dans une session ouverte par `scripts/cluster.py`. Une phase et un nœud à la fois.
- **Argo CD est épinglé à un SHA**, sans synchronisation automatique ni `prune`. Un push ou une fusion ne déploie rien.
- **EFS** est monté sur les VM en TLS. Aucun volume Kubernetes ne l'utilise encore.
- **Exposition** : Traefik occupe les ports 80 et 443 de `kube-1`, noms en `sslip.io`. Pas de load balancer.
- Les VM s'arrêtent à 21h00 (Paris) et se démarrent à la main.

## Où sont les choses

| Dossier | Contenu |
| --- | --- |
| `ansible/` | Playbook unique `playbooks/site.yml`, rôles, inventaire, tests |
| `scripts/` | `cluster.py` (sur le poste), `cluster-noeud.sh` (sur les VM), contrôle avant synchronisation Argo CD |
| `base/` | Ce qu'Argo CD déploie, assemblé par Kustomize : `argocd`, `headlamp`, `traefik`, `whoami` |
| `docs/` | Documentation, voir l'[index](./README.md#je-veux) |

Il n'y a ni `manifests/`, ni `charts/`, ni overlays.

## Commandes

- État des VM, sans rien changer : `scripts/cluster.py controle`
- Contrôles à lancer à chaque changement : [CONTRIBUTING](./CONTRIBUTING.md#tests-à-passer-avant-une-pr)
- Quel fichier modifier, quel test lancer : [ansible.md](./docs/ansible.md#modes-demploi) et [gitops.md](./docs/gitops.md)

`scripts/cluster.py reconstruire` **détruit le cluster**. Ne jamais la lancer sans l'accord explicite du responsable du lab.

## Règles

- Tout passe par Ansible ou Argo CD : pas de réglage manuel non versionné sur une VM ou dans le cluster.
- Aucun secret, jeton, kubeconfig ou clé dans Git, dans un ticket ou dans un journal. Sealed Secrets est l'outil prévu, il n'est pas installé.
- Toute version ajoutée est fixée dans un fichier ([liste, et exceptions actuelles](./docs/architecture.md#versions-et-fichier-où-chacune-est-fixée)). Images compatibles ARM64.
- Une tâche Ansible doit donner `changed=0` au second passage.
- Ne pas contourner un refus : pas de `--force-conflicts`, pas d'effacement de traces pour faire passer un contrôle.
- Ne pas modifier `base/argocd/install.yaml` à la main : c'est le manifeste officiel.
- Écrire « non testé » quand c'est le cas.
- Un changement de comportement met à jour la page concernée dans la même PR.
- Commits, branches et PR : [CONTRIBUTING](./CONTRIBUTING.md).

## Décisions techniques

Détail et justification dans le Journal de décisions Confluence. Toute nouvelle décision structurante y est ajoutée **avant** d'être codée ici.

### En place

| Besoin | Choix | Alternative écartée |
|---|---|---|
| Ingress | Traefik | Gateway API |
| Dashboard | Headlamp | kubernetes-dashboard |
| Opérateur GitOps | Argo CD | FluxCD |

### Prévu, non installé

Aucun fichier de ce dépôt n'installe ces outils :

| Besoin | Choix | Alternative écartée |
|---|---|---|
| Monitoring | VictoriaMetrics | kube-prometheus |
| Logging et visualisation | Loki, Grafana Alloy et Grafana | (Loki et Alloy imposés) |
| Secrets | Sealed Secrets | External Secrets |
| Identité | Keycloak et dex, OIDC pour Grafana, Headlamp, Argo CD, `kubectl` **et l'API Kubernetes** | — |
| Droits | Groupes OIDC reliés à des `Role` et `RoleBinding` | — |
| Contrôle d'admission | ValidatingAdmissionPolicy (CEL) | (imposé) |
| Certificats HTTPS | cert-manager et Let's Encrypt, sur tous les noms exposés | — |
| Images | Registre privé et authentifié | — |
| Volumes | PersistentVolumes sur Amazon EFS | — |

## Points d'attention pour la soutenance

- Démontrer le démontage et la reconstruction complète avec Ansible. Compter 15 min, et finir loin de 21h00.
- Démontrer un déploiement progressif avec une panne injectée (readiness probe en échec), pour prouver qu'aucun trafic ne va vers un pod non prêt.
- Affinity et anti-affinity doivent répartir les réplicas sur plusieurs nœuds. Exemple existant : `base/whoami/deployment.yaml`.

## Bonus (optionnels, sans ticket)

kube-rbac-proxy pour la multi-tenancy Prometheus/Loki, évaluation de la sécurité des artefacts Helm, RBAC fin, durcissement NetworkPolicy, images Docker allégées, déploiement zero-downtime, documentation de mise à niveau du cluster.
