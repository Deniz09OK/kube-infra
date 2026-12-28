# whoami — service de test HTTPS (SEC-21)

Service **jetable** qui valide la chaine complete avant d'exposer les vrais services : DNS sslip.io -> port 80/443 de kube-1 -> Traefik -> TLS -> pod. Une fois la validation consignee dans SEC-21, il se retire (voir plus bas).

| Fichier | Role |
|---|---|
| `namespace.yaml` | Namespace dedie `whoami` |
| `deployment.yaml` | `traefik/whoami` v1.12.0, 2 replicas repartis sur des noeuds differents, non-root |
| `service.yaml` | Service ClusterIP |
| `ingress.yaml` | `https://whoami.<IP>.sslip.io`, entrypoint `websecure` uniquement |
| `../traefik/values-acme-staging.yaml` | Resolver ACME Let's Encrypt **staging** de Traefik |

## Choix

- **Certificat Let's Encrypt staging**, obtenu par le resolver ACME integre a Traefik (challenge HTTP-01 sur le port 80). Il valide le meme chemin que cert-manager empruntera en SEC-22. Les navigateurs ne reconnaissent pas l'autorite staging : `curl` demande `-k`.
- **HTTPS uniquement** : `http://whoami...` renvoie la 404 de Traefik.
- **Seul `/` est expose** (`pathType: Exact`). whoami accepte `POST /health`, qui change l'etat des probes, et `/data?size=N`, qui renvoie une reponse de taille arbitraire.
- **Pas de bloc `spec.tls`** : Traefik deduit le domaine de la regle Host (voir [docs/hostnames.md](../../docs/hostnames.md)).

## Validation

Depuis un poste **hors du VPC** :

```bash
# Issuer "(STAGING) Let's Encrypt", HTTP/2 200
curl -vk https://whoami.63.188.247.207.sslip.io
```

Depuis le cluster :

```bash
kubectl -n whoami get pods -o wide     # 2 pods Running, sur 2 noeuds
kubectl -n whoami get ingress          # ADDRESS kube-1
kubectl -n argocd get application kube-infra   # Synced / Healthy
kubectl -n traefik logs deploy/traefik | grep '"RouterName":"whoami-'   # requete routee
kubectl -n traefik logs deploy/traefik | grep -E 'acme|lego'            # en cas de probleme de certificat
```

Si `curl` affiche l'issuer `TRAEFIK DEFAULT CERT`, le challenge n'est pas termine ou a echoue : voir les logs ACME. Le port 80 de kube-1 doit etre joignable depuis Internet.

## Retrait (apres validation, et avant SEC-22)

1. Retirer la ligne `whoami/` (et son commentaire) de `base/kustomization.yaml`. ArgoCD ne supprime pas le namespace tout seul (pas de `prune`) : voir [retirer un composant](../../docs/gitops.md#ajouter-un-composant-dans-base).
2. Retirer `additionalValuesFiles` de `base/traefik/kustomization.yaml`. **Obligatoire avant cert-manager** : tant que ce resolver existe, Traefik intercepte `/.well-known/acme-challenge/` et repond 404 aux challenges HTTP-01 des autres solvers.

Le dossier peut rester dans le repo : il n'est plus deploye. SEC-22 peut le reactiver pour tester cert-manager, en remplacant l'annotation `router.tls.certresolver` par `cert-manager.io/cluster-issuer` et un bloc `spec.tls`.

Les access logs et le status des Ingress, dans `base/traefik/values.yaml`, sont a conserver.
