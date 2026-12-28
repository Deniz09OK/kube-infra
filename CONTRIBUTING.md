# CONTRIBUTING.md — proposer une modification

Règles communes aux dépôts du projet « KUBE — Sailing through the Clouds » (équipe SecurePods) pour les commits, et propres à `kube-infra` pour les tests.

## Du ticket à la fusion

1. Partir de `main` à jour et créer une branche. **Exception actuelle** : tant que `feat/SEC-65-k8s-137-rebuild` n'est pas fusionnée, `main` contient l'ancienne version ; partir alors de cette branche. **Ne jamais pousser directement sur `main`.**

   ```bash
   git switch main && git pull
   git switch -c feat/SEC-XX-sujet-court
   ```

   Le début reprend le type du commit : `feat/`, `fix/`, `docs/`…
2. Modifier. Pour trouver le bon fichier : [Ansible](./docs/ansible.md#modes-demploi) ou [GitOps](./docs/gitops.md).
3. Lancer les [tests](#tests-à-passer-avant-une-pr).
4. Commiter selon la [convention](#convention-de-commits), puis publier la branche.
5. Ouvrir une PR vers `main`. Y écrire : le ticket, ce qui change, les tests lancés avec leur résultat, et ce qui n'a pas été testé.
6. Un autre membre de l'équipe relit avant la fusion.

**Fusionner ne déploie rien.** Le cluster reste sur le commit épinglé jusqu'à un [déploiement explicite](./docs/gitops.md#déployer-un-changement).

## Tests à passer avant une PR

Toujours les cinq [contrôles rapides](./docs/ansible.md#tests), quelques secondes au total. Puis, selon les fichiers modifiés :

| Fichiers modifiés | Tests à ajouter |
| --- | --- |
| `scripts/cluster.py`, `scripts/cluster-noeud.sh` | `cluster_errors.py`, `cluster_command.py` |
| `ansible/playbooks/site.yml`, `ansible/roles/common/` | `regression.py`, `prerequisites_sysctl.py`, `cluster_command.py`, `rebuild_teardown.py` |
| `ansible/roles/efs/`, variables `efs_*` | `efs_role.py`, `cluster_command.py` |
| `ansible/roles/prerequisites/`, `containerd/`, `kubernetes/` | `prerequisites_sysctl.py`, `containerd_state.py`, `offline.yml` |
| `ansible/roles/control_plane/`, `workers/`, variables `calico_*` | `regression.py`, `cluster_command.py`, `offline.yml` |
| Scripts de démontage (`teardown-*.py`, `rebuild-teardown.py`) | `teardown_worker.py`, `teardown_control_plane_preflight.py`, `rebuild_teardown.py` |
| `ansible/inventory/`, autres variables (versions de Kubernetes, IP, instances) | Tous |
| `base/`, `scripts/sec65-ssa-preflight.py` | [Rendu](./docs/gitops.md#vérifier-un-changement-avant-de-le-déployer) et `test-sec65-gitops.py` |
| Documentation seule | Vérifier les liens, et que chaque commande citée existe |

Commandes complètes, ce que chaque test prouve et sa durée : [ansible.md](./docs/ansible.md#tests).

Avant de publier, relire `git diff` : aucun secret, jeton, kubeconfig ni clé.

## Convention de commits

```
<type>(SEC-XX): <description courte>
```

- `<type>` : toujours en anglais (norme Conventional Commits), voir le tableau ci-dessous
- `SEC-XX` : le numéro du ticket Jira concerné (ex. `SEC-14`) — **obligatoire**, permet de tracer chaque commit jusqu'au ticket
- `<description courte>` : en français, au présent, sans majuscule en début, sans point final

### Types autorisés

| Type | Utilisation |
|---|---|
| `feat` | nouvelle fonctionnalité / nouveau manifest / nouvel outil déployé |
| `fix` | correction d'un bug ou d'une config cassée |
| `docs` | documentation uniquement (README, AGENT.md, Confluence lié, etc.) |
| `chore` | tâche d'entretien, config, dépendances |
| `refactor` | réorganisation sans changement de comportement |
| `test` | ajout ou correction de tests |
| `ci` | pipeline CI/CD |

### Exemples

```
feat(SEC-21): ajoute l'ingress controller traefik
fix(SEC-34): corrige le mapping groupe oidc vers rolebinding
docs(SEC-5): ajoute agent.md et claude.md
chore(SEC-12): met à jour la version du rôle ansible
feat(SEC-40): ajoute le cronjob de dump mysql
refactor(SEC-18): réorganise les overlays kustomize staging/prod
```

### Règle

- **Un commit = un ticket Jira.** Si un changement touche plusieurs tickets, faire plusieurs commits distincts plutôt qu'un seul commit avec plusieurs scopes.
- Si un commit ne correspond à aucun ticket (ex. correction triviale, typo), utiliser `chore(divers): <description>` à défaut, mais rester exceptionnel — privilégier la création d'un ticket si le travail est notable.

### Pas de co-authorship IA

Si un outil d'IA (Claude, Copilot, ChatGPT, etc.) a aidé à écrire du code ou de la doc, **ne pas** ajouter de ligne `Co-Authored-By: <IA>` ni de signature du type « Generated with <IA> » dans le message de commit. L'auteur du commit reste la personne qui a relu et validé le changement, quel que soit l'outil utilisé pour le produire.
