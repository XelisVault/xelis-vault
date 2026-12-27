# Relayer un retrait V6.2.1 sur le mainnet

## Sans serveur

1. Sur [le mixer](https://www.xelisvault.xyz/mixer), le détenteur ouvre **Withdraw**, déchiffre sa note localement, vérifie le destinataire et le montant net, puis choisit **Export signed proof for an operator**.
2. Transmettre uniquement le JSON signé à l’opérateur choisi. Garder le fichier privé .xv62 et son mot de passe séparément. Toute personne ayant le JSON peut le soumettre et voir le destinataire. Une preuve déjà diffusée peut encore être exécutée.
3. L’opérateur ouvre **Run a relay**, importe le JSON et clique sur **Verify proof**. Vérifier le destinataire, la récompense et le coût potentiel. Connecter par XSWD un portefeuille mainnet approvisionné, distinct du destinataire, puis choisir **Submit as operator** et vérifier la demande du portefeuille.
4. Le contrat rémunère la première exécution éligible réussie. Une soumission concurrente perdante peut coûter des frais. Vérifier le résultat sur la chaîne avant toute nouvelle tentative. Un identifiant de transaction seul ne confirme pas le paiement.

Le retrait direct reste possible avec un portefeuille XSWD qui paie les frais. Le portefeuille émetteur est public. Les conditions de délai et de taille du groupe restent applicables. Lire les [risques](DEMARRAGE.md) avant tout dépôt.

## Migrer un fournisseur automatique

Sur la machine opératrice, arrêter l’ancien service et récupérer la branche main à jour du dépôt xelis-vault. Garder le tunnel HTTPS existant si son adresse et son contrôle sont confirmés. Un changement du site seul ne met pas à jour le processus distant.

Depuis la racine du dépôt, utiliser Python 3.12, un nœud mainnet synchronisé et un portefeuille dédié aux frais, distinct de l’administrateur. Activer l’authentification RPC en local et injecter RELAYER_RPC_USER et RELAYER_RPC_PASS depuis le gestionnaire de secrets. Adapter les ports aux services locaux.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r releases/mixer-v6.2/requirements.txt
. releases/mixer-v6.2/mainnet.env
export DAEMON_URLS=http://127.0.0.1:8080/json_rpc
export RELAYER_RPC_URL=http://127.0.0.1:18083/json_rpc
export BIND_HOST=127.0.0.1 BIND_PORT=8765
export ALLOWED_ORIGIN=https://www.xelisvault.xyz
python scripts/mixer_relayer.py
```

Le profil 6.2 vérifie le module et la version 6.2.1 au démarrage. Conserver ces variables dans la configuration du service après redémarrage. Ne jamais exposer le RPC du portefeuille, la phrase de récupération ou les identifiants.

Dans un autre terminal, contrôler localement la réponse avec `curl -fsS http://127.0.0.1:8765/health`. Le site exige le contrat de mainnet.env, le réseau mainnet, le statut ok, le mode de secours inactif, un portefeuille en ligne à 40 hauteurs topologiques au plus du nœud et au moins 0,30 XEL de réserve. Ce seuil du site ne garantit aucun bénéfice.

Limiter le proxy HTTPS à GET /health et POST /relay, avec limitation du débit et sans journalisation des preuves. La réponse de santé du service contient l’adresse et le solde de l’opérateur. Utiliser uniquement un portefeuille dédié.

Si l’URL change, configurer MIXER_RELAYER_URL côté serveur sur Vercel, ou MIXER_RELAYER_URLS pour une liste de quatre URL HTTPS au maximum, séparées par des virgules. La liste est prioritaire. Redéployer après tout changement de variable. Vérifier [l’état du site](https://www.xelisvault.xyz/api/mixer/relayer) et attendre online=true. Une seule destination est utilisée par défaut. La diffusion à plusieurs opérateurs exige le choix explicite de l’utilisateur.
