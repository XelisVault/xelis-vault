# PrivacyMixer V6.2.1 — Guide de déploiement

La V6.2.1 est déployée sur le [mainnet XELIS](https://explorer.xelis.io/?tab=contract#contract=1ad2e6be4e99cbfa5fceb116c3cc68b2902954a26d78c0ac47f6b15e5b4fd37d) à la hauteur topologique 10 675 118. Pour ce contrat, charger `source releases/mixer-v6.2/mainnet.env` depuis la racine du dépôt et ignorer les commandes de déploiement. Configurer séparément le nœud et le portefeuille locaux. Voir le [guide des relais manuels et automatiques](RELAIS.md). La validation sur testnet public et l’audit indépendant restent à effectuer.

Cette version est compilée pour XELIS 1.25.0. Elle ne contient aucune seed et ne modifie pas le site. Les notes V6.1 restent séparées.

Les quatre montants acceptés sont **1, 10, 100 et 1 000 XEL**, dans cet ordre pour les indices 0 à 3. Saisir `1000` sans espace dans la commande de dépôt. Conserver le client V6.2.0 pour ses notes. La V6.2.1 refuse cet ancien format car les indices ont changé.

## Avant tout dépôt

- Utiliser un nouveau portefeuille de déploiement. La clé de ce portefeuille donne le pouvoir de déplacer toute la réserve après un délai public. Ne jamais utiliser un portefeuille dont la phrase a été partagée.
- Tester avec plusieurs portefeuilles sur le testnet public et faire examiner le contrat avant la mise en service. Les tests devnet ne constituent pas un audit.
- Garder le RPC du portefeuille sur la boucle locale avec authentification. Ne pas mettre les identifiants dans un dépôt Git.
- Prévenir les utilisateurs du pouvoir de secours, des frais de 0,30 %, du délai de 120 hauteurs topologiques et de la sortie tardive pour les petits pools. Un anneau d'une seule note révèle le dépôt. Le contrat ne garantit pas l'anonymat.

## Commandes

Depuis le dossier extrait, installer Python 3.12 et démarrer un nœud local et un portefeuille local sur le même réseau. Fournir RELAYER_RPC_USER et RELAYER_RPC_PASS via le gestionnaire de secrets local. Ces paramètres sont les identifiants RPC, jamais les mots de récupération.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r releases/mixer-v6.2/requirements.txt
export DAEMON_URLS=http://127.0.0.1:8080/json_rpc
export RELAYER_RPC_URL=http://127.0.0.1:8081/json_rpc
export MIXER_NETWORK=testnet
python scripts/mixer62.py --network "$MIXER_NETWORK" deploy
```

Adapter les ports aux services utilisés. Sans `--send`, la commande présente l'opération sans la signer ni la simuler. Pour déployer sur le réseau choisi, une fois les vérifications faites, exécuter la commande suivante. Elle débite les coûts du déploiement et les frais réseau.

```sh
python scripts/mixer62.py --network "$MIXER_NETWORK" --send deploy
```

Attendre la finalité puis renseigner MIXER_CONTRACT avec l'identifiant vérifié. Pour le mainnet, basculer le nœud et le portefeuille sur mainnet et définir MIXER_NETWORK=mainnet. Avant la signature, définir `MIXER_DEPLOYER` avec l’adresse publique du nouveau portefeuille administrateur. Le client vérifie cette adresse, le réseau et la synchronisation du portefeuille. Ce contrôle ne vérifie pas la confidentialité de la clé ni la fraîcheur du nœud. Ne jamais activer le site avant d'avoir vérifié les retraits sur le contrat concerné.

## Mise à niveau

Déployer séparément le nouveau contrat et vérifier son identifiant et son module. Basculer MIXER_CONTRACT pour les nouveaux dépôts et démarrer un relais dédié avec MIXER_VERSION=6.2. Conserver l'ancien client et son relais pour les anciennes notes. Pour un déploiement de la même version, la commande de retrait retrouve le contrat initial dans le fichier chiffré. Une évolution incompatible nécessite de conserver les deux versions du client.

La commande `retire_deposits` ferme définitivement les dépôts de l'ancien contrat sans déplacer les fonds. Les retraits suivent toujours les règles de ce contrat. Ne pas utiliser le secours pour une mise à niveau normale.

## Secours

La commande `schedule_rescue DESTINATION MONTANT_ATOMIQUE` ferme définitivement les dépôts et permet les sorties immédiates, y compris à une seule note. Elle enregistre publiquement le montant et la destination. Le délai avant `emergency_rescue` est de 17 280 hauteurs topologiques, soit environ 24 heures à 5 secondes par hauteur. La durée réelle peut varier.

La commande `cancel_rescue` annule seulement le transfert prévu. Elle ne réouvre pas le contrat. En cas de déficit, les retraits restent bloqués sans consommation des notes. La commande `restore_reserve MONTANT_ATOMIQUE` doit rétablir exactement le capital manquant. Seul un apport effectif de fonds permet cette remise en réserve. Le relais refuse le mode d'urgence. Le retrait direct est disponible si la réserve est complète.

Voir README.md pour toutes les commandes et les limites du protocole.
