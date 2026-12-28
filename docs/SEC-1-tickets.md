# Suivi des tickets de l'epic SEC-1

État au 28/12/2026, sur le commit `ab6f80b3cc9cc6a9e33af22f7b3f99686a9a6803`, déployé et testé sur les trois VM. Les textes entre guillemets reprennent Jira. **Les comparer au ticket avant de le clore.**

« Prouvé » veut dire constaté sur les trois VM. Les commandes se lancent depuis un clone placé sur le [commit déployé](exploitation.md#vérifier-le-cluster) ; celles notées « sur `kube-1` » ou « sur une VM », dans une [session SSM](exploitation.md#se-connecter-à-une-vm).

## SEC-11 : accès Ansible aux VM

| Critère | Fichiers | Commande pour le vérifier | État et limite |
| --- | --- | --- | --- |
| « `ansible all -m ping` répond `pong` » sur les trois VM | [cluster.py](../scripts/cluster.py), fonction `ping` ; [cluster-noeud.sh](../scripts/cluster-noeud.sh), fonction `ping_ansible` | `scripts/cluster.py ping` | Prouvé, **avec un écart** : un ping lancé sur chaque VM, pas depuis le poste. Nos droits AWS ne le permettent pas |
| Aucun SSH public | Aucun : le security group est hors du dépôt | Lire les règles du security group dans la console AWS | Prouvé par lecture des règles : 80 et 443 seulement |
| Aucune clé dans le dépôt | [.gitignore](../.gitignore) | Scan avec gitleaks | Prouvé, aucune alerte |
| Reproductible par un autre membre | [README](../README.md#première-connexion) | Suivre la page depuis un autre poste | **Documenté, pas essayé** |

## SEC-12 : playbooks de reconstruction

| Critère | Fichiers | Commande pour le vérifier | État et limite |
| --- | --- | --- | --- |
| « Teardown puis rebuild complet réussi sans intervention manuelle » | [cluster.py](../scripts/cluster.py), [site.yml](../ansible/playbooks/site.yml) | `scripts/cluster.py reconstruire` (**détruit le cluster**) | Prouvé, 14 min 59 s |
| « Relancer une 2e fois ne produit aucun changement » | Rôles de [site.yml](../ansible/playbooks/site.yml) | `scripts/cluster.py recette` | Prouvé pour `efs`, `prepare`, `control-plane` et `worker`. `prepare` est rejouée pendant `reconstruire`, car elle refuse un nœud déjà joint |
| « Transforment 3 VMs vierges en cluster » | Les mêmes | `scripts/cluster.py reconstruire --remise-a-nu` (**détruit le cluster**) | Prouvé au commit `a7f95ac` sur des VM remises à nu. **Non testé sur une instance neuve** |
| Kubeconfig récupéré de façon sécurisée | [cluster.py](../scripts/cluster.py), fonction `kubeconfig` | `scripts/cluster.py kubeconfig` | Prouvé au commit `a7f95ac`. **Usage depuis un poste non testé** : port 6443 fermé |
| Aucun secret dans Git | [.gitignore](../.gitignore) | Scan avec gitleaks | Prouvé |

## SEC-13 : EFS sur les nœuds

| Critère | Fichiers | Commande pour le vérifier | État et limite |
| --- | --- | --- | --- |
| « Rôle Ansible `efs` dans kube-infra » | [roles/efs](../ansible/roles/efs/tasks/main.yml) | `python3 ansible/tests/efs_role.py` | Prouvé. **Limite** : `reconstruire` ne s'arrête pas si ce rôle modifie une VM ([contournement](ansible.md#jouer-la-phase-efs-seule)) |
| « Montage réalisé par Ansible (aucune étape manuelle) » | Les mêmes | La même | **Partiel** : jamais exécuté sur une VM sans EFS, seulement hors VM avec un faux EFS |
| TLS et `/etc/fstab` | [vars du rôle](../ansible/roles/efs/vars/main.yml), [montage.yml](../ansible/roles/efs/tasks/montage.yml) | `scripts/cluster.py recette` | Prouvé |
| Fichier partagé entre nœuds | Aucun | Écrire un petit fichier dans `/mnt/efs` sur `kube-1`, le lire sur les deux autres, puis supprimer **ce seul fichier** | Prouvé à la main. `recette` ne le vérifie pas |
| « Survit à un reboot » | [vars du rôle](../ansible/roles/efs/vars/main.yml) | Après un redémarrage, sur une VM : `findmnt -t nfs4 /mnt/efs` | Prouvé pour un redémarrage. **Non testé après un arrêt EC2 complet** |

## SEC-65 : cluster en Kubernetes 1.37

| Critère | Fichiers | Commande pour le vérifier | État et limite |
| --- | --- | --- | --- |
| Reconstruction rejouable avec `site.yml` | [site.yml](../ansible/playbooks/site.yml) | Voir SEC-12 | Prouvé, mêmes limites |
| 3 nœuds `Ready` en 1.37.4 | [group_vars](../ansible/inventory/group_vars/k8s_cluster.yml) | `scripts/cluster.py recette` | Prouvé |
| Calico, CoreDNS, DNS et trafic entre nœuds | [control_plane](../ansible/roles/control_plane/tasks/main.yml) | `scripts/cluster.py recette` | Prouvé, 18 contrôles réseau sur 18 |
| Argo CD 3.6.7, `kube-infra` `Synced` et `Healthy` | [base/argocd](../base/argocd/kustomization.yaml) | `scripts/cluster.py recette` | Prouvé, sans synchronisation automatique. Connexion à l'interface non testée |
| Traefik, Headlamp et whoami en service | [base](../base/kustomization.yaml) | `scripts/cluster.py recette` | Prouvé. Connexion à Headlamp non testée |
| whoami en HTTPS | [ingress.yaml](../base/whoami/ingress.yaml) | `curl -vk https://whoami.63.188.247.207.sslip.io` | Prouvé depuis l'extérieur, avec un certificat de **test** |
| IP publique dans le certificat de l'API | [kubeadm-init.yml.j2](../ansible/roles/control_plane/templates/kubeadm-init.yml.j2) | Sur `kube-1` : `sudo openssl x509 -in /etc/kubernetes/pki/apiserver.crt -noout -checkip 63.188.247.207` | Prouvé. Accès par cette IP non testé : port 6443 fermé |
| Aucun jeton résiduel | [cluster-noeud.sh](../scripts/cluster-noeud.sh), fonctions `revoquer` et `sans_reste` | `scripts/cluster.py recette` | Prouvé |

## Ce qui n'est pas testé

- Le cluster et EFS après un arrêt EC2 complet, comme celui de 21h00.
- Trois instances neuves, et donc le premier montage EFS par le rôle.
- La première connexion par un membre de l'équipe qui ne l'a jamais faite, et macOS.
- Le kubeconfig et l'API depuis un poste : le port 6443 est fermé.
- La connexion à l'interface d'Argo CD et de Headlamp, et le changement du mot de passe d'Argo CD.
- Le [déploiement sans reconstruction](gitops.md#voie-2--changer-de-sha-sur-le-cluster-en-service) joué en entier sur le vrai cluster.
- L'usage d'EFS depuis un pod, et toute sauvegarde ou restauration.

## Ce qui reste à faire

- Arrêter `reconstruire` quand la phase `efs` change quelque chose.
- Jouer les tests manquants ci-dessus.
- Décider de l'ouverture éventuelle du port 6443 à une IP.
