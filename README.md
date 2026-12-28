> Repo parent : [kube-securepods](https://github.com/Deniz09OK/kube-securepods)

# kube-infra

Repo GitOps **infra** du projet Epitech "KUBE — Sailing through the Clouds" (equipe SecurePods). Provisioning du cluster Kubernetes (Ansible) et deploiement des outils de plateforme, synchronise par ArgoCD.

## Contenu

- Provisioning Ansible : rebuild sur hôtes vierges ou [démontage contrôlé du lab SEC-65](./docs/SEC-65-cutover.md)
- Traefik (Ingress), ArgoCD (GitOps), Headlamp (dashboard)
- VictoriaMetrics (monitoring) + Loki/Grafana Alloy (logging)
- Keycloak + dex (OIDC), RBAC, Sealed Secrets, ValidatingAdmissionPolicy
- cert-manager (HTTPS), registre d'images prive

## Repo lie

- [kube-app](https://github.com/Deniz09OK/kube-app) — repo GitOps de l'application

## Documentation

Voir le [runbook de reconstruction SEC-65](./docs/SEC-65-findings.md) pour le provisionnement SSM local, le bootstrap GitOps sans prune et les garde-fous de restauration.

Voir [AGENT.md](./AGENT.md) pour le detail complet et [CONTRIBUTING.md](./CONTRIBUTING.md) pour la convention de commits.
