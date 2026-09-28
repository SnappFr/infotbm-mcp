# Ouverture au public : état des lieux

Peut-on ouvrir le transport HTTP au grand public ? Évaluation rédigée le
2026-09-27 sur `main` au commit `c3b4146`. Les références fichier:ligne
pointent vers ce commit ; revérifie-les avant d'agir, le code aura bougé.

**Verdict : pas encore.** Rien ne bloque sur le plan juridique. Quatre défauts
de code et un problème de clé bloquent, plus deux questions auxquelles seuls
les producteurs de données peuvent répondre.

## 1. Conditions et limites des API amont (action requise)

### Mecatran : GTFS, GTFS-RT, SIRI-Lite

- Les trois flux appartiennent à un seul jeu de données de
  transport.data.gouv.fr,
  [Réseau urbain et scolaire TBM](https://transport.data.gouv.fr/datasets/offres-de-services-bus-tram-et-scolaire-au-format-gtfs-gtfs-rt-siri-lite-1),
  publié par Bordeaux Métropole sous **Licence Ouverte v1.0**.
- Ressources : GTFS [83024](https://transport.data.gouv.fr/resources/83024),
  GTFS-RT trip updates [83025](https://transport.data.gouv.fr/resources/83025),
  positions des véhicules [83026](https://transport.data.gouv.fr/resources/83026),
  alertes [83027](https://transport.data.gouv.fr/resources/83027), SIRI-Lite
  stop-monitoring [83031](https://transport.data.gouv.fr/resources/83031),
  documentation SIRI-Lite du producteur [83034](https://transport.data.gouv.fr/resources/83034).
- La clé partagée est `opendata-bordeaux-metropole-flux-gtfs-rt`, celle que
  publie la ressource 83025. Aucune limite de débit ni aucun quota n'est
  publié pour elle, ni sur transport.data.gouv.fr ni chez Mecatran.
- Mecatran renvoie la question au réseau : « check with your agency regarding
  terms of service (rate limiting, key transferability) »
  ([guide développeur Urbiplan](https://pub.mecatran.com/docs/urbiplan_dev_guide_en.html)).
- La licence autorise la redistribution par un service tiers. Rien sur la
  page du jeu de données ni dans les
  [obligations des utilisateurs du PAN](https://doc.transport.data.gouv.fr/le-point-d-acces-national/cadre-juridique/obligations-des-utilisateurs-de-donnees)
  ne l'interdit.
- Contact producteur : Keolis Bordeaux Métropole Mobilités (KB2M, SIREN
  908286636), exploitant du réseau et éditeur d'infotbm.com
  ([décision ART 2024-073](https://www.legifrance.gouv.fr/jorf/id/JORFTEXT000050716324)).
  Pas d'adresse directe trouvée : passer par le formulaire de contact du jeu
  de données sur transport.data.gouv.fr.

**Action :** demander à KB2M une clé dédiée et son plafond avant l'ouverture.

### XtraData de Bordeaux Métropole (`BM_API_TOKEN`)

- Les clés s'obtiennent sur demande manuelle
  ([demande de clé](https://opendata.bordeaux-metropole.fr/pages/demande-cle/)).
  Aucun quota chiffré, et aucune CGU disant si une clé personnelle peut
  servir un service public.
- Couches utilisées : `SV_LIGNE_A`, `SV_VEHIC_P` (enrichissement SAEIV),
  `CI_VCUB_P`, `ST_PARK_P`.

**Action :** ne pas exposer une clé personnelle derrière une instance
publique.

### Sources sans clé

- Vélos : GBFS sur transport.data.gouv.fr,
  [station-le-velo-en-temps-reel-1](https://transport.data.gouv.fr/datasets/station-le-velo-en-temps-reel-1),
  et l'export GBFS de
  [ci_vcub_p](https://opendata.bordeaux-metropole.fr/explore/dataset/ci_vcub_p/)
  (rafraîchi toutes les 2 min 30 s).
- Parkings et P+R :
  [st_park_p](https://opendata.bordeaux-metropole.fr/explore/dataset/st_park_p/)
  via l'API Opendatasoft anonyme. Opendatasoft applique un quota journalier
  propre à chaque portail, annoncé dans les en-têtes `X-RateLimit-*`, et
  répond 429 une fois épuisé
  ([doc API Opendatasoft](https://help.opendatasoft.com/apis/ods-search-v1/)) ;
  la valeur configurée pour ce portail n'est pas publiée.
- Véhicules : aucun équivalent ouvert de `SV_VEHIC_P` confirmé. Les positions
  GTFS-RT couvrent l'essentiel.

**Action :** en mode public, basculer `bike_stations` et `park_and_ride` sur
ces sources et désactiver l'enrichissement SAEIV.

### Mots-clés de recherche utilisés

| Mots-clés | Résultat |
| --- | --- |
| `transport.data.gouv.fr TBM Bordeaux GTFS Keolis dataset` | pages du jeu de données et des ressources |
| `transport.data.gouv.fr TBM Bordeaux SIRI Lite dataset` | Licence Ouverte v1.0, ressources SIRI-Lite |
| `bdx.mecatran.com API key rate limit terms of use` | pas de limite côté Mecatran, renvoi vers le réseau |
| `data.bordeaux-metropole.fr XtraData API clé quotas conditions utilisation` | formulaire de demande, aucun chiffre |
| `opendata.bordeaux-metropole.fr ci_vcub_p licence` | ODbL, export GBFS |
| `transport.data.gouv.fr GBFS VCub Bordeaux vélo libre-service` | jeu GBFS sans clé |
| `opendatasoft API anonymous rate limit quota` | quota journalier par portail, pas de chiffre pour Bordeaux |
| `TBM marque INPI Bordeaux Métropole Keolis dépôt marque` | registre des entreprises seulement, registre des marques non interrogé |

## 2. Licences des données (action requise)

| Données | Licence | Obligation |
| --- | --- | --- |
| GTFS, GTFS-RT, SIRI-Lite (réseau TBM) | [Licence Ouverte v1.0](https://www.etalab.gouv.fr/licence-ouverte-open-licence/) | citer la source et la date de dernière mise à jour ; pas de partage à l'identique |
| Vélos, parkings, SAEIV (Bordeaux Métropole) | [ODbL 1.0](https://opendatacommons.org/licenses/odbl/1_0/) | attribution et mention de la licence ; partage à l'identique seulement si une base dérivée est republiée, pas pour des réponses relayées en temps réel |

Le README cite la Licence Ouverte (`README.md:124-125`) sans version ni date,
et ne mentionne pas l'ODbL. Attribution proposée, pour le README et la sortie
de `feed_status` :

> Données TBM (horaires, temps réel) : Bordeaux Métropole / Keolis Bordeaux
> Métropole Mobilités, via transport.data.gouv.fr, Licence Ouverte v1.0.
> Mise à jour : <feed_meta.imported_at>.
>
> Données vélos et parkings : Bordeaux Métropole, licence ODbL 1.0,
> opendata.bordeaux-metropole.fr.

## 3. Charge envoyée à l'amont (acceptable, deux trous)

Les caches sont indexés par requête et fusionnent les requêtes identiques
simultanées (`cache.py:103-113`) : la charge croît avec le nombre de quais
distincts interrogés, pas avec le nombre d'utilisateurs.

| Outil | Cache froid | Cache chaud |
| --- | --- | --- |
| `next_departures` | jusqu'à 9 : 1 à 6 SIRI stop-monitoring (un par quai, `DEFAULT_GROUP_SIZE`), lines-discovery, alertes, trip updates si SIRI ne renvoie rien | 0 |
| `vehicle_positions` | 1 GTFS-RT ; avec une clé, plus `SV_LIGNE_A` et `SV_VEHIC_P` | 1 par appel avec une clé (`SV_VEHIC_P` sans cache) |
| `service_alerts` | 1 | 0 |
| `bike_stations`, `park_and_ride` | 1 couche XtraData | 0 |
| `feed_status` | 3 GTFS-RT, 1 SIRI check-status | 1 par appel (check-status sans cache) |
| `find_stop`, `list_lines`, `line_stops`, `timetable`, `plan_trip` | 0 | 0 |

En plus, `get_engine()` envoie un HEAD par `INFOTBM_GTFS_CHECK_INTERVAL`
(toutes les 60 s tant que la fraîcheur n'est pas vérifiée), et un
téléchargement complet si la base est vide.

| Cache | TTL | Échecs mis en cache |
| --- | --- | --- |
| SIRI stop-monitoring | 15 s (`siri.py:40`) | non |
| SIRI lines-discovery | 3600 s | non |
| GTFS-RT véhicules, trip updates | 15 s (`config.py:90`) | non |
| GTFS-RT alertes | 30 s (`config.py:91`) | non |
| XtraData vélos, parkings | 60 s | oui, `[]` pendant 60 s |
| SAEIV `SV_LIGNE_A` | 3600 s | non |

Tous les caches vivent dans le processus, sans limite de taille, et ne sont
pas partagés entre instances.

Estimation pour N utilisateurs appelant chacun `next_departures` une fois par
minute sur des arrêts distincts (2 quais par arrêt en moyenne, 6 au pire) :

| N | Requêtes amont |
| --- | --- |
| 10 | environ 22/min |
| 100 | environ 200/min (3,4/s) |
| 1000 | environ 2000/min (33/s), 100/s au pire |

Sur un seul arrêt très fréquenté, la charge plafonne à environ 26/min, quel
que soit N.

**Action :** mettre en cache 15 à 30 s le check-status SIRI de `feed_status`
(`siri.py:377`) et `SV_VEHIC_P` (`saeiv.py:251`).

## 4. Durcissement du serveur

### Bloquants

1. **Aucune limite de débit.** Rien dans `src/` n'en ajoute. fastmcp 4.0.5
   fournit `RateLimitingMiddleware`, mais sans `get_client_id` il n'utilise
   qu'un seul compteur global.
   Correctif : limites par IP au reverse proxy (`RateLimit` de Traefik ou
   `limit_req` de nginx), plus ce middleware indexé sur l'IP cliente tirée de
   `X-Forwarded-For`. C'est la limite interne qui protège le quota amont, que
   le proxy ne voit pas.
2. **Les paramètres texte n'ont pas de longueur maximale** (`query`, `stop`,
   `origin`, `destination`, `near`, `near_stop`, `line`, `direction`). Ils
   alimentent un scan `LIKE '%…%'` (`resolve.py:248`) et un terme préfixe
   FTS5 par mot (`search.py:277`) ; un argument de 1 Mo devient des milliers
   de termes.
   Correctif : `Field(max_length=100)` sur chaque paramètre texte.
3. **Les URL amont, clé comprise, sont renvoyées au client.**
   `str(httpx.HTTPStatusError)` contient l'URL complète avec `apiKey` ou
   `AccountKey`. Elle est enveloppée à `siri.py:210` et `gtfs_rt.py:141`,
   puis renvoyée telle quelle à `server.py:1192`, `server.py:1340` et dans
   `feed_status`. `loader.py:146` logue aussi l'URL du HEAD. Sans conséquence
   avec la clé publique actuelle, une fuite dès qu'une clé dédiée est
   configurée via `TBM_API_KEY`.
   Correctif : construire les messages d'erreur à partir du code HTTP et de
   l'endpoint seulement, loguer sans la query string, et passer
   `FastMCP(..., mask_error_details=True)`.
4. **Un import raté retélécharge le flux de 19,5 Mo à chaque appel.** Quand
   `_check_feed` lève une exception, `_next_check_at` n'est jamais posé
   (`server.py:384` contre `server.py:397`).
   Correctif : poser un délai de reprise (environ 5 min) dans un
   `try/finally`, avec un test de non-régression.

### À corriger

- **Authentification.** Un seul jeton partagé, impossible à révoquer par
  utilisateur. `hmac.compare_digest` sur des `str` lève `TypeError` sur un
  en-tête non ASCII, d'où une 500 (`server.py:180`) ; comparer des octets.
  Pour une instance publique, préférer un accès anonyme derrière une limite
  de débit ; passer au `JWTVerifier` de fastmcp ou à un fournisseur OAuth
  seulement s'il faut un jour identifier les appelants.
  `StaticTokenVerifier` est documenté comme inadapté à la production.
- **`_engine_lock` est tenu pendant le HEAD** (jusqu'à 30 s) et pendant un
  import complet (`server.py:376`), ce qui bloque tous les outils, temps réel
  compris. Vérifier l'échéance avant de prendre le verrou.
- **L'import n'est pas atomique.** Le `DELETE` est commité avant les
  insertions (`loader.py:332-335`) : les autres instances sur un Postgres
  partagé servent des tables vides pendant ce temps. Charger dans des tables
  fantômes puis basculer, ou tout faire dans une transaction.
- **SQLite tourne sans WAL ni `busy_timeout`.** Suffisant pour une instance ;
  au-delà, utiliser le backend Postgres déjà supporté.
- **Observabilité.** `/health` ne teste que la vivacité, c'est voulu. Il
  manque un `/ready` qui vérifie `feed_meta.imported_at`, un chronométrage
  par outil, et des compteurs d'appels amont et de hits de cache. Le
  `HEALTHCHECK` du Dockerfile code le port 8000 en dur (`Dockerfile:75-76`)
  et casse si `INFOTBM_PORT` change.

### Déjà correct

- `plan_trip` est borné : fenêtre de recherche de 2 h, au plus un report au
  lendemain.
- `limit`, `radius_m` et `direction` ont des bornes numériques.
- Le SQL passe par Core ou des `text()` paramétrés, `normalize_name` retire
  `%`, `_` et les opérateurs FTS, et aucune URL n'est construite à partir
  d'une saisie utilisateur : ni injection, ni SSRF.
- Aucun argument d'outil ne peut déclencher un import hors du calendrier de
  `get_engine`.
- L'image tourne en non-root (uid 10001) avec un volume `/data`.

## 5. Nom (action requise)

infotbm.com est le site officiel de TBM, édité par KB2M (décision ART
ci-dessus). Un service public nommé « infotbm » passera pour officiel. Le
dépôt de la marque « TBM » n'a pas été vérifié dans le registre des marques
de l'INPI.

**Action :** donner à l'endpoint public un nom neutre (par exemple
`bordeaux-transit-mcp`) et indiquer qu'il n'est pas affilié à TBM ni à
Keolis. Renommer le paquet PyPI serait un changement cassant et n'est pas
nécessaire pour ça.

## Checklist go/no-go

Bloquants, dans l'ordre :

1. Retirer URL et clés des messages d'erreur et des logs ; activer
   `mask_error_details`.
2. Délai de reprise après un import raté.
3. `max_length` sur chaque paramètre texte.
4. Limite de débit par IP, au proxy et dans le processus.
5. Ne plus utiliser la clé XtraData personnelle en mode public ; servir vélos
   et parkings depuis les sources GBFS et Opendatasoft sans clé.

Avant ou juste après l'ouverture :

6. Demander à KB2M une clé dédiée et un plafond documenté.
7. Attribution Licence Ouverte v1.0 et ODbL dans le README et `feed_status`.
8. Nom public neutre et mention de non-affiliation.
9. Vérification de fraîcheur non bloquante et import atomique (obligatoire
   avant de lancer plusieurs instances).
10. `/ready`, métriques, caches pour `feed_status` et `SV_VEHIC_P`.

## Questions ouvertes

- Limite réelle de la clé Mecatran partagée.
- Une clé XtraData personnelle peut-elle servir un service public ?
- Quota Opendatasoft anonyme sur opendata.bordeaux-metropole.fr.
- Statut INPI de la marque « TBM » et éventuelle clause d'usage de la marque
  dans les mentions légales d'infotbm.com.
