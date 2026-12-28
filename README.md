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

## Documentation

Reconstruire le cluster (SEC-65), choisir **un** parcours :

- [sans données](./docs/SEC-65-cutover.md) : rien à conserver, aucune sauvegarde ; situation actuelle et répétition de la soutenance ;
- [avec données](./docs/SEC-65-avec-donnees.md) : sauvegardes prouvées avant de commencer.

Phases communes (sessions SSM, init/join, bootstrap GitOps sans prune, restauration etcd) : [runbook SEC-65](./docs/SEC-65-findings.md).

Voir [AGENT.md](./AGENT.md) pour le detail complet et [CONTRIBUTING.md](./CONTRIBUTING.md) pour la convention de commits.
