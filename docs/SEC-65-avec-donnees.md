# SEC-65 — Reconstruction avec données à conserver

À suivre dès que le cluster porte MySQL, Keycloak, Sealed Secrets, VictoriaMetrics ou un volume EFS. Sinon : [parcours sans données](SEC-65-cutover.md). Ce document n'autorise aucune intervention ; aucune sauvegarde ni restauration n'a été testée dans SEC-65.

## Ce que le démontage détruit

- **Détruit** : tous les objets Kubernetes (etcd), donc les PV, PVC, Secrets et clés Sealed Secrets ; la PKI du cluster ; `/var/lib/kubelet`.
- **Jamais touché** : `/mnt/efs`, les fichiers EFS et leurs access points. Les fichiers restent, mais plus aucun PV ne les désigne.
- **Refus par défaut** : le playbook s'arrête s'il trouve un PV, un PVC ou une clé de contrôleur Sealed Secrets absent de l'accord du plan. Il n'affiche que des noms. Il ne voit ni les données hors PV (`hostPath`, `emptyDir`, NFS ou EFS monté sans PV), que la commande liste seulement, ni la qualité d'une sauvegarde.

## 1. Sauvegardes, avant de commencer

Chaque ligne exige une date, une empreinte, un stockage hors cluster et une **restauration essayée dans un environnement isolé**. Une seule ligne manquante : **NO-GO**.

| Donnée | Sauvegarde requise |
| --- | --- |
| MySQL | Dump cohérent (SEC-40), relu après import isolé |
| Keycloak | Dump de sa base et export des realms |
| Sealed Secrets | Toutes les clés du contrôleur, y compris les anciennes, chiffrées hors cluster ; déchiffrement d'un `SealedSecret` vérifié |
| VictoriaMetrics | Snapshot copié hors du volume, ou perte de l'historique acceptée par écrit |
| EFS | Point de récupération pris écritures gelées ; liste des file systems, access points, chemins, UID/GID |
| PV / PVC | Manifestes, `reclaimPolicy`, `volumeHandle` et `claimRef` |
| etcd et PKI | Seulement pour pouvoir remonter l'ancien cluster : snapshot validé par `etcdutl snapshot status`, PKI et clés de chiffrement, chiffrés hors cluster |

Ne supprimer aucun PVC pour « faire passer » la garde : avec `reclaimPolicy: Delete`, cela peut supprimer la donnée.

## 2. Accord dans le plan

Une fois les restaurations prouvées, inscrire dans `sec65_old_lab` le nom exact de chaque objet dont la destruction **dans Kubernetes** est acceptée :

```json
"accepted_data_loss": [
  "pv/pv-efs",
  "pvc/app/mysql",
  "sealed-secrets-key/kube-system/sealed-secrets-keyx7k2p"
]
```

Avec la commande : `scripts/cluster.py reconstruire --accepter-perte pv/pv-efs --accepter-perte pvc/app/mysql …`, un nom exact par option, à répéter avec `--reprendre`.

L'accord fait partie du plan signé. Un objet créé ensuite n'est pas couvert : refus, puis nouveau plan. La valeur `authorization` reste celle du plan : elle rappelle que l'outil ne sauvegarde rien lui-même.

## 3. Démontage et reconstruction

1. Geler les écritures et Argo CD, arrêter les workloads normalement et attendre le démontage des volumes sur les trois nœuds.
2. Lancer `reconstruire` avec ces options. Elle suit les étapes 2 à 5 du [parcours sans données](SEC-65-cutover.md#2-cible-plan-et-preuves), `verify-data-control-plane` d'abord. **Elle installe aussi Argo CD et les applications de `base`** : si l'une d'elles écrit dans les données à restaurer, la retirer du commit déployé et la remettre après le point 3.
3. Après la recette du cluster et **avant** de démarrer les applications : restaurer les clés Sealed Secrets avant leur contrôleur, recréer les PV sur les mêmes `volumeHandle`, puis restaurer les dumps si nécessaire.
4. Vérifier en lecture (déchiffrement, comptes Keycloak, tables, métriques) avant de rouvrir les écritures.

Remonter l'ancien cluster depuis etcd est une procédure distincte : [barrière de restauration](SEC-65-findings.md#restauration-etcd--barrière-avant-démarrage-des-contrôleurs).
