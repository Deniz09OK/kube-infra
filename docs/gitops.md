# GitOps : déployer avec Argo CD

Le **GitOps** consiste à décrire le cluster dans Git et à laisser un outil l'appliquer. Ici, cet outil est **Argo CD**, et il lit le dossier `base/`. Vue d'ensemble : [architecture.md](architecture.md#chemin-dun-changement-git). Mots inconnus : [lexique](architecture.md#petit-lexique).

## Ce qu'il faut savoir d'abord

- Une **Application** est l'objet Argo CD qui relie un dépôt Git à un cluster. Il y en a une seule en service : `kube-infra`, définie dans [applications.yaml](../base/argocd/applications.yaml).
- Elle est **épinglée à un SHA**, l'identifiant complet d'un commit. Le fichier contient `SEC65_CANDIDATE_SHA`, remplacé par le vrai SHA au déploiement.
- Elle n'a **pas de synchronisation automatique**. Pousser ou fusionner ne déploie rien.
- Une synchronisation se fait **sans `prune`** : ce qui disparaît de Git n'est pas supprimé du cluster.
- L'Application n'est pas dans `base/` : une synchronisation ne peut donc pas modifier sa propre révision.

| État affiché | Sens |
| --- | --- |
| `Synced` | Le cluster correspond au commit épinglé |
| `OutOfSync` | Le cluster et ce commit diffèrent |
| `Healthy` | Les objets fonctionnent |

Lire l'état et le SHA déployé, sur `kube-1` ([ouvrir une session](exploitation.md#se-connecter-à-une-vm)) :

```bash
sudo kubectl --kubeconfig=/etc/kubernetes/admin.conf -n argocd get application kube-infra \
  -o 'jsonpath={.spec.source.targetRevision}{" "}{.status.sync.status}{" "}{.status.health.status}{"\n"}'
```

## Vérifier un changement avant de le déployer

**Rendre** `base/`, c'est assembler ses fichiers pour obtenir les objets exacts que recevra le cluster. Toujours rendre `base/` en entier pour juger un changement : un sous-dossier seul garde le texte `CLUSTER_DOMAIN`. Ces commandes utilisent l'image d'Argo CD, donc les mêmes versions de Kustomize et de Helm que le cluster. Il faut Docker et Internet. Le dépôt est monté en lecture seule et copié dans le conteneur, car Helm doit pouvoir y écrire.

```bash
rendre() {
  docker run --rm -v "$PWD:/work:ro" --entrypoint sh quay.io/argoproj/argocd:v3.6.7 -c \
    'cp -r /work/base /tmp/base && kustomize build --enable-helm --helm-kube-version 1.37.4 "/tmp/$1"' sh "$1"
}
rendre base/argocd > /tmp/argocd.yaml
rendre base > /tmp/base.yaml
python3 scripts/test-sec65-gitops.py /tmp/argocd.yaml /tmp/base.yaml
```

Résultat au commit `ab6f80b` : 61 et 106 objets, code retour 0. Le script vérifie les droits d'Argo CD et refuse les types `Application`, `ApplicationSet`, `CronJob` et `Workflow` dans le rendu. Pour voir ce qui va changer, refaire le rendu de `base` sur le commit déployé et comparer les deux fichiers avec `diff`.

## Déployer un changement

Le commit doit être publié sur `Deniz09OK/kube-infra`. Une branche suffit.

### Voie 1 : reconstruire le cluster

`scripts/cluster.py reconstruire` installe Argo CD et déploie le commit local ([README](../README.md#reconstruire-le-cluster)). C'est la voie **testée de bout en bout**. Elle détruit le contenu du cluster : à réserver au cas où il n'y a aucune donnée à garder.

### Voie 2 : changer de SHA sur le cluster en service

**À lire avant.** Chaque étape a déjà servi sur les VM, et l'enchaînement passe contre les fausses VM des tests, mais **il n'a jamais été joué tel quel sur le vrai cluster**. Le seul changement de SHA fait sans reconstruire, le 28/12/2026, portait sur un rendu identique : 106 objets inchangés. Premier essai : à deux, hors démonstration, après lecture de la [barrière avant synchronisation](SEC-65-findings.md#barrière-avant-la-synchronisation-manuelle).

Conditions : entre le commit déployé et le nouveau, rien ne change dans `ansible/` ni `scripts/`, sauf un changement d'EFS déjà appliqué par la phase `efs` seule (sinon voie 1, car `recette` rejoue des phases Ansible et peut modifier le cluster), aucune reconstruction interrompue, aucune modification manuelle en cours sur le cluster, et mot de passe initial d'Argo CD encore valide ([pourquoi](exploitation.md#mot-de-passe-dargo-cd)).

1. Comparer les rendus de l'ancien et du nouveau commit, comme ci-dessus. Faire relire la différence. La commande de l'étape 4 ne la montre pas.
2. [Déposer le commit sur les trois VM](ansible.md#déposer-un-commit-sur-les-trois-vm) et noter le SHA affiché.
3. Dans une session sur `kube-1`, épingler l'Application à ce SHA. Cela ne déploie encore rien :

   ```bash
   SHA=...   # le SHA complet affiché à l'étape 2
   sudo sed "s/SEC65_CANDIDATE_SHA/$SHA/" "/home/ec2-user/sec65/src-$SHA/base/argocd/applications.yaml" |
     sudo kubectl --kubeconfig=/etc/kubernetes/admin.conf apply --server-side -f -
   ```

4. Sur le poste, depuis le même clone, lancer la synchronisation. Elle crée d'abord les namespaces et les CRD qui manquent, teste tous les objets sans les écrire, puis synchronise sans `prune` et attend `Synced` et `Healthy` :

   ```bash
   python3 - <<'PY'
   import sys
   sys.path.insert(0, 'scripts')
   from cluster import Cluster, Config
   Cluster(Config()).etape('kube-1', ['argocd_synchroniser'], 1200)
   PY
   ```

5. Lancer `scripts/cluster.py recette` depuis le même commit.

**Si le test préalable refuse** (`NO-GO`), rien n'a été synchronisé, sauf les namespaces et les CRD nouveaux, déjà créés. Corriger la cause. Ne jamais ajouter `--force-conflicts`.

**Pour revenir en arrière** : annuler le changement par un nouveau commit (`git revert`), le publier et déployer ce nouveau SHA. Si le changement avait ajouté des objets, cela ne suffit pas : ils restent dans le cluster et l'étape 4 échoue ([retirer un composant](#ajouter-un-composant-dans-base)). Ne jamais réépingler un ancien SHA : certains contiennent des Applications avec suppression automatique ([détail](SEC-65-findings.md#arrêt-et-retour-arrière)).

## Suivre `main` après la fusion

Fusionner la PR ne change rien sur le cluster : il reste sur le commit épinglé. Ne pas supprimer la branche avant d'avoir déployé un commit de `main`, car Argo CD doit pouvoir relire le commit épinglé. Préférer un « merge commit » : le commit épinglé entre alors dans l'historique de `main`. Avec « squash » ou « rebase », il n'y entre pas, et seule la branche garantit qu'il reste lisible.

**Avec le code actuel.** Se placer sur `main` à jour, puis suivre une des deux voies ci-dessus. Le cluster est alors épinglé au dernier commit de `main`, à refaire à chaque changement.

**Pour un suivi automatique de `main`.** C'est un changement de code, qui demande une revue. Les fichiers à modifier ensemble :

| Fichier | Ce qui suppose un SHA fixe et aucun automatisme |
| --- | --- |
| [applications.yaml](../base/argocd/applications.yaml) | `targetRevision` et `syncPolicy` |
| [cluster-noeud.sh](../scripts/cluster-noeud.sh) | `argocd_installer`, `argocd_synchroniser` (contrôles `prete` et `a_jour`) et `app_conforme` dans la recette |
| [cluster_vm.py](../ansible/tests/cluster_vm.py) | La fausse API utilisée par les tests |

Modifier seulement l'Application ferait échouer `recette`. Décider aussi si `prune` est activé : il supprime du cluster ce qui disparaît de Git.

## Ajouter un composant dans `base/`

1. Créer `base/<nom>/` sur le modèle de [base/whoami](../base/whoami/kustomization.yaml) : `namespace.yaml`, les objets, puis `kustomization.yaml` qui les liste. Pour un chart Helm, prendre modèle sur [base/traefik](../base/traefik/kustomization.yaml).
2. Ajouter `<nom>/` aux `resources` de [base/kustomization.yaml](../base/kustomization.yaml). Sans cette ligne, rien n'est déployé.
3. Fixer une version d'image précise, compatible **ARM64**, et des limites CPU et mémoire.
4. Pour l'exposer, écrire le nom d'hôte `<service>.CLUSTER_DOMAIN` ([convention](hostnames.md#ecrire-un-ingress-dans-base)).
5. [Vérifier le rendu](#vérifier-un-changement-avant-de-le-déployer), ouvrir la PR ([CONTRIBUTING](../CONTRIBUTING.md)), puis [déployer](#déployer-un-changement).
6. Mettre à jour les tableaux de [architecture.md](architecture.md#rôle-et-raison-de-chaque-technologie).

À savoir avant de choisir un composant :

- Le contrôle avant synchronisation refuse les **hooks** Helm ou Argo CD (tâches lancées avant ou après une installation) et toute option de synchronisation autre que `Prune=false` et `SkipDryRunOnMissingResource=true`. Beaucoup de charts en contiennent : le vérifier dans le rendu.
- **Aucun secret dans Git.** Sealed Secrets, l'outil prévu pour cela, n'est pas installé.
- Dès qu'un composant crée un volume (PV ou PVC), `reconstruire` refuse de détruire le cluster sans accord explicite : [parcours avec données](SEC-65-avec-donnees.md).

**Retirer un composant.** Enlever sa ligne ne suffit pas : sans `prune`, ses objets restent et l'Application ne redevient pas `Synced`, donc l'étape 4 échoue. Aujourd'hui, seule une reconstruction donne un cluster sans ce composant. Pour whoami ou Headlamp, retirer aussi leur contrôle dans [cluster-noeud.sh](../scripts/cluster-noeud.sh) (`recette_hote`, `recette_cluster`), sinon `recette` échoue.

## État de kube-app

[kube-app](https://github.com/Deniz09OK/kube-app) doit contenir l'application métier. **Elle n'est pas déployée.**

- Au 28/12/2026, la branche `main` de ce dépôt ne contient que quatre fichiers de documentation. Le dossier `helm` attendu par Argo CD n'existe pas.
- [application-kube-app.yaml](../base/argocd/application-kube-app.yaml) est prête, mais aucun fichier ne la charge. Ne pas la créer avant l'arrivée de ce chart.
- Le projet Argo CD `kube-app` existe déjà dans [appproject.yaml](../base/argocd/appproject.yaml). Il limite l'application à trois namespaces et à une liste de types d'objets.
- `reconstruire` ne recrée que `kube-infra`. Le jour où `kube-app` sera créée, il faudra l'ajouter à la commande : `argocd_installer` refuse aujourd'hui toute autre Application.
