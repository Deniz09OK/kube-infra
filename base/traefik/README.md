# Traefik — Ingress Controller (SEC-19)

Point d'entree HTTP(S) unique du cluster. Il est installe depuis le chart officiel `traefik/traefik` **42.4.1** (Traefik **v3.7.19**), que kustomize rend via `helmCharts`. ArgoCD le synchronise ensuite avec le reste de `base/` (application `kube-infra`).

## Fichiers

| Fichier | Role |
|---|---|
| `kustomization.yaml` | Namespace `traefik` et inflation du chart (CRD incluses) |
| `values.yaml` | Configuration du chart (exposition, entrypoints, ressources, labels, securite) |
| `values-acme-staging.yaml` | **Temporaire (SEC-21)** : resolver Let's Encrypt staging, a retirer avant cert-manager (voir [base/whoami](../whoami/README.md)) |
| `namespace.yaml` | Namespace `traefik` labellise |
| `middleware-redirect-https.yaml` | Middleware `redirect-https` (HTTP -> HTTPS), a activer route par route |

## Exposition

Le lab n'a pas de LoadBalancer cloud : la seule IP publique stable est celle de kube-1.

- **Pod epingle sur kube-1** (`nodeSelector node-role.kubernetes.io/control-plane`) avec **hostPort 80/443**, soit `http(s)://<IP publique kube-1>` sans port exotique. C'est aussi ce qu'il faut a Let's Encrypt (HTTP-01 sur le port 80).
- **Service NodePort** : `30080` (web) et `30443` (websecure), pour l'acces intra-VPC et le debug.
- **Un seul replica** : un seul pod peut tenir les hostPorts sur kube-1. Le rolling update se fait donc en `maxSurge: 0` / `maxUnavailable: 1`. Une mise a jour de Traefik implique une coupure de quelques secondes ; l'application metier n'est pas concernee.
- **Security Group (gere par le lab, hors GitOps)** : `kubequest2-group-26-sg` autorise deja en entree TCP **80** et **443** depuis `0.0.0.0/0`, ainsi que tout le trafic entre les noeuds du groupe (verifie le 2026-11-23). La plage NodePort n'est pas ouverte depuis Internet, d'ou le hostPort.

## Entrypoints

| Entrypoint | Port conteneur | Expose | Usage |
|---|---|---|---|
| `web` | 8000 | hostPort 80 / NodePort 30080 | HTTP |
| `websecure` | 8443 | hostPort 443 / NodePort 30443 | HTTPS (TLS actif) |
| `traefik` | 8080 | non | ping, API, dashboard |
| `metrics` | 9100 | non | metriques Prometheus (pour VictoriaMetrics) |

**Redirection HTTP -> HTTPS (prevue, non active)** : elle reste desactivee tant que cert-manager n'est pas en place, afin de garder la 404 attendue sur `http://` et de ne pas bloquer les challenges ACME. Deux options :

- **par route** : annotation `traefik.ingress.kubernetes.io/router.middlewares: traefik-redirect-https@kubernetescrd` sur l'Ingress ;
- **globale** : decommenter `ports.web.http.redirections` dans `values.yaml`, avec `allowACMEByPass: true`.

## Logs et status des Ingress

- **Access logs** : une ligne JSON par requete routee sur stdout (`kubectl -n traefik logs deploy/traefik`), sans les en-tetes.
- **Status des Ingress** : Traefik publie `kube-1` comme adresse (`ingressEndpoint.hostname`). Un Service NodePort n'a pas d'adresse a recopier, et sans status ArgoCD laisserait chaque Ingress en `Progressing`.

## Dashboard

Le dashboard est actif mais **non expose** : pas d'IngressRoute, et l'entrypoint `traefik` est absent du Service. La commande ci-dessous n'ecoute que sur la machine ou elle est lancee ; sur `kube-1`, elle ne rend pas le dashboard accessible depuis un poste ([acces reels](../../docs/exploitation.md#accès-depuis-lextérieur)) :

```bash
kubectl -n traefik port-forward deploy/traefik 8080:8080
# http://localhost:8080/dashboard/
```

## Pre-requis ArgoCD (`--enable-helm`)

Le rendu de `helmCharts` exige `kustomize.buildOptions: --enable-helm` dans `argocd-cm` (voir `base/argocd/patch-argocd-cm.yaml`).

- **Nouveau cluster** : `scripts/cluster.py reconstruire` installe `base/argocd`, qui inclut deja l'option.
- **Cluster existant** : il faut appliquer l'option **une fois a la main**, avec le nom de gestionnaire d'Argo CD (`argocd-controller`, sinon conflit : voir le [runbook](../../docs/SEC-65-findings.md#bootstrap-gitops-sans-prune)). Sinon ArgoCD ne peut plus generer les manifests de `kube-infra`, et donc pas non plus le patch qui l'active :

  ```bash
  kubectl apply --server-side --field-manager=argocd-controller -k base/argocd
  ```

## Verification (criteres d'acceptation)

```bash
kubectl -n traefik get pods -o wide        # Running, sur kube-1
kubectl -n argocd get application kube-infra   # Synced / Healthy
curl -i http://<IP publique kube-1>        # 404 page not found (repondu par Traefik)
```

Rendu local avec les binaires de l'image Argo CD SEC-65 ; `base/traefik` seul ne fait pas les remplacements de `base` :

```bash
docker run --rm -v "$PWD:/work:ro" --entrypoint sh quay.io/argoproj/argocd:v3.6.7 -c \
  'cp -r /work/base /tmp/base && kustomize build --enable-helm --helm-kube-version 1.37.4 /tmp/base/traefik'
```
