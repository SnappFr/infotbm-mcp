# infotbm-mcp

![Python](https://img.shields.io/badge/Python-3.12+-blue?logo=python&logoColor=white)
![FastMCP](https://img.shields.io/badge/FastMCP-2.0-orange)
![Bases](https://img.shields.io/badge/SQLite%20%7C%20PostgreSQL%20%7C%20MySQL-lightgrey?logo=databricks&logoColor=white)
![Licence](https://img.shields.io/badge/Licence-MIT-green)
![uv](https://img.shields.io/badge/g%C3%A9r%C3%A9%20avec-uv-purple)

Un serveur MCP (Model Context Protocol) qui donne à un LLM l'accès au réseau
TBM de Bordeaux Métropole : tram, bus et les navettes fluviales BatCub. De
quoi demander le prochain départ à un arrêt, parcourir les horaires d'une
ligne ou savoir où se trouve un véhicule, en langage naturel, sans connaître
le moindre identifiant GTFS.

Projet perso, construit avec [FastMCP](https://gofastmcp.com), Python 3.12+,
géré avec [uv](https://docs.astral.sh/uv/).

## 🚀 Fonctionnalités

| Fonctionnalité | Description |
| --- | --- |
| 🔎 Recherche d'arrêt par nom | Par nom, par code ou par position GPS, aucun identifiant GTFS requis |
| 🏠 Recherche d'adresse ou de lieu | Une adresse, un musée, un hôpital : les coordonnées et les arrêts autour |
| 🕐 Départs temps réel | Données SIRI-Lite en direct, fusionnées sur tous les quais d'un arrêt |
| 📅 Horaires théoriques | Premier et dernier départ pour n'importe quelle date couverte par le flux |
| 🧭 Recherche de trajet | Horaire théorique, départ ou arrivée souhaitée, zéro à trois correspondances et marche estimée configurable |
| 🚋 Exploration des lignes | Toutes les lignes, et tous les arrêts desservis, sens par sens |
| 📍 Position des véhicules | Où se trouve un tram, un bus ou un bateau maintenant, éventuellement près d'un arrêt |
| ⚠️ Perturbations | Les alertes en cours, publiées par ligne, filtrables par arrêt |
| 🚲 Stations V³ (VCub) | Vélos disponibles (classiques/électriques) et bornes libres, autour d'un arrêt ou d'une position |
| 🅿️ Parcs relais (P+R) | Places libres et capacité des parcs relais, ou des parkings payants ordinaires |
| 🩺 Santé des flux | Fraîcheur de chaque source amont et du cache local, en un appel |
| 💡 Prompts métier | Cinq prompts prêts à l'emploi, du « prochain départ » au « dernier tram pour rentrer » |
| 🗄️ Cache multi-bases | SQLite par défaut, PostgreSQL et MySQL supportés |
| 🔓 Zéro configuration | Livré avec une clé d'API publique, fonctionne tel quel |

## ⚡ Démarrage rapide

Il n'y a pas de paquet sur PyPI : le dépôt se clone, ou l'image Docker se
lance directement.

```bash
git clone https://github.com/SnappFr/infotbm-mcp.git
cd infotbm-mcp
uv sync
claude mcp add infotbm -- uv --directory "$PWD" run infotbm-mcp
```

Ou, sans rien cloner, via l'image Docker publiée (voir la section
Installation plus bas pour le détail et le transport HTTP) :

```bash
docker run -p 8000:8000 -v infotbm-cache:/data obeoneorg/infotbm-mcp:latest
```

C'est toute l'installation : pas de clé à demander, pas de base à
provisionner. Il ne reste qu'à demander à votre assistant « quand passe le
prochain tram à Quinconces ? ». La première question qui a besoin des
horaires construit le cache GTFS local, une trentaine de secondes, une seule
fois.

---

## 🔧 Outils

Douze outils MCP, qui conservent une réponse en texte lisible et ajoutent un
résultat structuré : données, état des sources, dates d'observation et de
récupération, et motif de repli quand il existe. Une source indisponible
n'est donc plus confondue avec une réponse vide valide.

| Outil | Paramètres | Description |
| --- | --- | --- |
| `find_stop` | `query`, `latitude`, `longitude`, `radius_m`, `limit` | Trouver un arrêt par nom ou par code, ou lister les arrêts proches d'une position ; chaque résultat liste les lignes qui le desservent |
| `find_place` | `query`, `radius_m`, `limit` | Situer une adresse ou un lieu (« 12 rue Sainte-Catherine », « Cité du Vin ») et lister les arrêts desservis autour ; plusieurs candidats sont proposés en cas d'homonymie |
| `next_departures` | `stop`, `line`, `direction`, `limit` | Prochains départs temps réel à un arrêt ; quand rien n'est en direct, repli sur un tableau des départs encore à venir (horaire théorique, marqués « scheduled only », avec les retards GTFS-RT connus) ; suivi d'une section « Alerts » compacte quand une perturbation touche cet arrêt |
| `list_lines` | `mode` | Toutes les lignes, groupées par mode (`tram`, `bus`, `boat`) |
| `line_stops` | `line`, `direction` | Les arrêts desservis par une ligne, dans l'ordre, sens par sens |
| `timetable` | `stop`, `service_date`, `line`, `direction`, `limit` | Horaire théorique à un arrêt pour une date donnée (par défaut le jour de service en cours, qui reste hier avant 4h du matin), avec premier et dernier départ |
| `plan_trip` | `origin`, `destination`, `departure_time`, `arrival_time`, `service_date`, `limit`, `min_transfer_seconds`, `max_walk_meters`, `walking_speed_mps`, `max_transfers` | Trajets théoriques avec zéro à trois correspondances, départ ou arrivée souhaitée, marche estimée et alertes sur les lignes empruntées ; départ et arrivée souhaités sont mutuellement exclusifs |
| `vehicle_positions` | `line`, `near_stop` | Position actuelle des véhicules, filtrable par ligne ou par proximité |
| `service_alerts` | `line`, `stop` | Les perturbations en cours sur le réseau ; `stop` restreint aux lignes qui desservent cet arrêt (et à toute alerte qui nomme l'arrêt directement) |
| `bike_stations` | `near`, `latitude`, `longitude`, `radius_m`, `limit` | Stations V³ (VCub) : vélos disponibles (classiques/électriques) et bornes libres ; nécessite `BM_API_TOKEN` |
| `park_and_ride` | `near`, `latitude`, `longitude`, `radius_m`, `limit`, `include_paid_parking` | Occupation des parcs relais (P+R) : places libres, capacité, statut ; nécessite `BM_API_TOKEN` |
| `feed_status` | aucun | Fraîcheur de chaque source et état du cache local |

Commencez par `find_stop` quand l'utilisateur nomme un arrêt, ou par
`find_place` s'il donne une adresse ou un lieu : les identifiants renvoyés
sont exactement ce qu'attendent les autres outils. Un
nom d'arrêt comme « Quinconces » couvre plusieurs quais ; le serveur le
résout vers le groupe de quais qu'un voyageur a réellement en tête, et les
interroge tous d'un coup. La résolution tolère accents et casse, donc
« Begles » retrouve « Bègles » sans avoir à taper l'accent.
Un nom partiel correspondant à plusieurs lieux renvoie des alternatives
avec leurs identifiants ; le serveur ne choisit plus le lieu le plus court
à écrire.

Le service GTFS tourne après minuit : les derniers trams de la nuit sont
listés sous la date de service de la veille. Sans `service_date` explicite,
`timetable` affiche donc encore hier avant 4h du matin plutôt que de montrer
une journée qui vient à peine de commencer.

`plan_trip` garde une correspondance maximum par défaut. `max_transfers`
autorise explicitement zéro à trois changements. Le battement
`min_transfer_seconds` (120 s par défaut) s'ajoute à la marche estimée entre
quais. `max_walk_meters=0` désactive la marche vers un arrêt indépendant,
mais permet les quais d'une même station dans une limite de 250 m ; une
valeur positive définit la limite pour toutes les marches. L'estimation
multiplie la distance géographique par 1,3 et utilise
`walking_speed_mps=1.4` m/s par défaut. Elle ne connaît ni passages piétons,
ni obstacles, ni cheminements accessibles.

`arrival_time` fixe une heure d'arrivée souhaitée et privilégie le départ
le plus tardif compatible ; il ne peut pas être combiné avec
`departure_time`. Sans l'un ni l'autre, la recherche part de maintenant.
Une heure avant 4h du matin désigne la nuit qui suit la date de service.
La recherche est plafonnée en durée et en nombre de candidats ; les
plafonds, les états des sources et les réglages d'exploitation sont décrits
dans [Reliability and operations](docs/reliability-and-operations.md).
Les alertes des lignes empruntées sont affichées, mais les horaires restent
théoriques : une alerte ne confirme pas à elle seule l'annulation d'une
course, et `next_departures` reste utile avant de partir.

Quand SIRI-Lite ne répond rien pour un arrêt (feed temps réel silencieux ou
en panne), `next_departures` ne renvoie pas une page vide : il calcule un
tableau des départs encore à venir à partir de l'horaire théorique, complété
par les retards GTFS-RT quand ce flux les connaît. Ces lignes sont marquées
« scheduled only » quand aucun retard n'a pu leur être associé.

## 💡 Prompts

Cinq prompts MCP regroupent les outils autour des questions que les gens se
posent vraiment. Ce sont des gabarits en texte brut, donc un client peut en
récupérer un instantanément, avant même que le cache GTFS ait été construit.

| Prompt | Arguments | Répond à |
| --- | --- | --- |
| `departures_brief` | `stop`, `line`, `direction` | « Qu'est-ce qui part de Quinconces dans les prochaines minutes ? » |
| `last_service` | `stop`, `direction`, `line`, `service_date` | « Est-ce que je peux encore rentrer, et à quelle heure part le dernier ? » |
| `line_status` | `line` | « Est-ce que le tram B roule normalement en ce moment ? » |
| `around_here` | `latitude`, `longitude`, `radius_m` | « Qu'est-ce que je peux attraper d'où je suis ? » |
| `plan_route` | `origin`, `destination` | « Comment je vais de A à B ? » |

`plan_route` s'appuie sur `plan_trip`, avec une correspondance maximum par
défaut. Le prompt demande au modèle de vérifier le premier départ en temps
réel, et d'admettre quand les données ne donnent aucun trajet.

---

## 📡 Sources de données

Les données du réseau viennent de Keolis/Mecatran (`bdx.mecatran.com`),
officielles et publiées sous Licence Ouverte :

| Source | Format | Contenu |
| --- | --- | --- |
| GTFS statique | ZIP, ~19,5 Mo | 202 lignes, 7 403 arrêts, 50 822 courses, 2 027 349 passages, régénéré chaque jour |
| GTFS-RT | Protobuf | Position des véhicules, retards, perturbations |
| SIRI-Lite 2.0 | XML/JSON | Prochains départs par arrêt |

La clé d'API Mecatran est publique
(`opendata-bordeaux-metropole-flux-gtfs-rt`) et livrée comme valeur par
défaut, d'où le zéro configuration. Une bizarrerie à connaître : le même
identifiant est envoyé en tant que `apiKey` sur les endpoints GTFS et en
tant que `AccountKey` sur les endpoints SIRI. C'est une vraie incohérence
entre les deux services, pas un bug d'ici.

`find_place` interroge le
[géocodeur de la Géoplateforme](https://geoservices.ign.fr/documentation/services/services-geoplateforme/geocodage)
de l'IGN (`data.geopf.fr`), sans clé. **Le texte recherché, qui peut être une
adresse personnelle, est donc envoyé à l'IGN.** Le serveur ne l'écrit pas dans
ses journaux et ne garde la réponse en mémoire que dix minutes. Aucun autre
outil n'utilise ce service.

Des sources optionnelles, toutes sur la même API XtraData de Bordeaux
Métropole (`data.bordeaux-metropole.fr`) et gardées par la même clé
personnelle `BM_API_TOKEN`, à demander sur
[data.bordeaux-metropole.fr/opendata/key](https://data.bordeaux-metropole.fr/opendata/key) :

- le SAEIV, qui enrichit les positions de véhicules avec le retard en
  secondes et l'accessibilité PMR ;
- `CI_VCUB_P`, les stations V³ (VCub), pour `bike_stations` ;
- `ST_PARK_P`, les parkings et parcs relais, pour `park_and_ride`.

Sans cette clé, tout le reste fonctionne à l'identique ; `bike_stations` et
`park_and_ride` répondent alors une phrase expliquant comment l'activer,
plutôt qu'une réponse vide.

Le cache GTFS se construit à la demande, au premier appel d'outil qui en a
besoin (une trentaine de secondes), jamais au démarrage. Les rafraîchissements
coûtent peu : le serveur compare l'ETag amont avec une requête `HEAD`
plutôt que de retélécharger le flux. L'endpoint Mecatran répond toujours
`200 OK` et ignore `If-None-Match`, donc un `GET` conditionnel n'est pas une
option. Le remplacement est transactionnel : un import invalide garde le
dernier jeu de données valide. Un rafraîchissement avec cache disponible
travaille en arrière-plan ; les erreurs d'import déclenchent un délai de
reprise progressif plutôt qu'un nouveau téléchargement à chaque question.

### Limites connues

- Pas de calcul d'itinéraire exhaustif : `plan_trip` utilise l'horaire
  théorique, trois correspondances maximum et des plafonds de recherche.
  La marche est estimée à partir des coordonnées, sans `transfers.txt` ni
  données de cheminement ou garantie d'accessibilité.
- Les perturbations sont publiées par ligne, jamais par arrêt.
- Le taux de remplissage des véhicules n'est jamais remonté par le flux.
- `park_and_ride` distingue P+R et parking payant ordinaire par le champ
  `ta_type`/`np_pr` de `ST_PARK_P`, faute de booléen dédié dans la couche.
- `find_place` est fiable sur les adresses, moins sur les lieux : « CHU
  Pellegrin » trouve le parking de l'hôpital. Les distances aux arrêts sont à
  vol d'oiseau.

---

## 📦 Installation

```bash
git clone https://github.com/SnappFr/infotbm-mcp.git
cd infotbm-mcp
uv sync
```

Les pilotes PostgreSQL et MySQL sont des extras optionnels, utiles seulement
si vous pointez `DATABASE_URL` vers l'un d'eux :

```bash
uv sync --extra postgres --extra mysql
```

### Le déclarer dans Claude Code

```bash
claude mcp add infotbm -- uv --directory /chemin/vers/infotbm-mcp run infotbm-mcp
```

Remplacez `/chemin/vers/infotbm-mcp` par le chemin du dépôt. Claude Code
démarre alors le serveur en stdio à la demande. N'importe quel autre client
MCP fonctionne pareil : la commande à lancer est
`uv --directory <dépôt> run infotbm-mcp`.

### Transport HTTP

Par défaut le serveur parle stdio, lancé à la demande par le client MCP.
Pour le partager entre plusieurs clients ou plusieurs instances (typiquement
avec PostgreSQL ou MySQL comme cache commun), lancez-le en HTTP à la place :

```bash
uv run infotbm-mcp --transport http --host 0.0.0.0 --port 8000
```

Les mêmes réglages se lisent aussi dans `INFOTBM_TRANSPORT`, `INFOTBM_HOST`
et `INFOTBM_PORT` ; un drapeau passé en ligne de commande prend le pas sur la
variable d'environnement correspondante, jamais l'inverse.

Dès que `--host` sort de la boucle locale (`0.0.0.0`, une IP publique...),
définissez `INFOTBM_HTTP_TOKEN` : chaque requête sur l'endpoint MCP doit alors
porter `Authorization: Bearer <token>`, sans quoi elle reçoit une réponse
`401`. Sans ce jeton, un serveur ainsi exposé démarre quand même, mais avec un
avertissement dans les logs : n'importe qui pouvant router vers cet hôte et ce
port utiliserait le serveur (et donc les flux amont) sans restriction.
L'endpoint `GET /health` reste volontairement accessible sans jeton, pour une
sonde de vivacité : il répond `200` avec `{"status": "ok", "version": ...}`
sans toucher au cache GTFS ni au réseau.
`GET /ready` est également public et inspecte la disponibilité locale sans
appel amont : `200` si un jeu GTFS est disponible et sa période connue n'est
pas expirée, `503` sinon. Avant le premier appel qui initialise le cache,
la sonde renvoie `503`. `GET /metrics`
renvoie des compteurs JSON, protégés par le même jeton lorsque celui-ci est
configuré. Le détail des sondes et des protections figure dans
[Reliability and operations](docs/reliability-and-operations.md).

### Déploiement Docker

Une image publiée est prête à l'emploi pour ce même transport HTTP :

```bash
docker run -p 8000:8000 -e INFOTBM_HTTP_TOKEN=... -v infotbm-cache:/data obeoneorg/infotbm-mcp:latest
```

`latest` suit `main` ; une version figée suit les tags `vX.Y.Z` du projet et
existe en trois précisions, `1.2.3`, `1.2` et `1`. La même image est aussi
publiée sur `ghcr.io/snappfr/infotbm-mcp` (mêmes tags), pour qui préfère GHCR à
Docker Hub. Pour un client MCP en stdio plutôt qu'en HTTP, la même image
fonctionne en remplaçant l'entrée du conteneur :

```bash
docker run -i obeoneorg/infotbm-mcp:latest --transport stdio
```

Le `Dockerfile` fixe par défaut `INFOTBM_TRANSPORT=http`, `INFOTBM_HOST=0.0.0.0`
et `INFOTBM_CACHE_DIR=/data` (à monter en volume pour garder l'archive GTFS et
le cache SQLite d'un redémarrage à l'autre) ; le conteneur tourne sous un
utilisateur non root et expose `HEALTHCHECK` sur `/health`. Les autres
variables du tableau ci-dessous (`DATABASE_URL`, `BM_API_TOKEN`,
`INFOTBM_HTTP_TOKEN`...) se passent pareil, en `-e`. Cela inclut
`INFOTBM_GTFS_RETRY_SECONDS`, `INFOTBM_UPSTREAM_CONCURRENCY`,
`INFOTBM_HTTP_RATE_LIMIT` et `INFOTBM_TRUSTED_PROXIES`. L'image embarque déjà
les pilotes PostgreSQL et MySQL : un `DATABASE_URL` vers l'un d'eux suffit,
sans reconstruire. Le health check suit
`INFOTBM_PORT`. L'image et l'exemple public Compose activent une limite de
120 requêtes par minute et par client ; le serveur lancé hors conteneur
laisse cette limite désactivée par défaut.

Pour construire l'image soi-même plutôt que d'utiliser celle déjà publiée :

```bash
docker build -t infotbm-mcp .
docker run -p 8000:8000 -e INFOTBM_HTTP_TOKEN=... -v infotbm-cache:/data infotbm-mcp
```

La version du paquet vient du tag git (`hatch-vcs`, voir AGENTS.md) : un
`docker build .` sans tag accessible retombe sur `0.0.0`, et un pipeline de
release peut passer le vrai numéro avec `--build-arg VERSION=1.2.3`.
`compose.yaml` fournit un exemple complet (volume nommé, health check,
`INFOTBM_HTTP_TOKEN` lu depuis l'environnement de l'hôte) :

```bash
INFOTBM_HTTP_TOKEN=$(openssl rand -hex 32) docker compose up --build
```

## ⚙️ Configuration

Toute la configuration passe par des variables d'environnement, lues dans
`src/infotbm_mcp/config.py`.

| Variable | Défaut | Description |
| --- | --- | --- |
| `TBM_API_KEY` | clé Mecatran publique | À surcharger seulement si Keolis fait tourner la clé partagée |
| `BM_API_TOKEN` | non définie | Clé XtraData personnelle : active l'enrichissement SAEIV (retard, PMR) ainsi que `bike_stations` et `park_and_ride` |
| `DATABASE_URL` | SQLite dans `INFOTBM_CACHE_DIR` | URL SQLAlchemy : SQLite, PostgreSQL ou MySQL |
| `INFOTBM_CACHE_DIR` | `$XDG_CACHE_HOME/infotbm-mcp` (ou `~/.cache/infotbm-mcp`) | Dossier de l'archive GTFS téléchargée et du fichier SQLite par défaut |
| `INFOTBM_VEHICLES_TTL` | `15` | Durée de cache, en secondes, d'une réponse de positions GTFS-RT |
| `INFOTBM_ALERTS_TTL` | `30` | Durée de cache, en secondes, d'une réponse de perturbations GTFS-RT |
| `INFOTBM_HTTP_TIMEOUT` | `30` | Timeout par requête, en secondes, pour tous les appels amont |
| `INFOTBM_GTFS_CHECK_INTERVAL` | `3600` | Intervalle minimal, en secondes, entre deux vérifications de fraîcheur du flux GTFS statique (`0` = à chaque appel d'outil) |
| `INFOTBM_GTFS_RETRY_SECONDS` | `60` | Délai initial après un échec de rafraîchissement ; progression exponentielle, variation aléatoire de ±10 % et plafond final 900 s |
| `INFOTBM_UPSTREAM_CONCURRENCY` | `8` | Nombre maximum de requêtes HTTP asynchrones amont simultanées par processus ; ne couvre pas le téléchargement GTFS synchrone |
| `INFOTBM_HTTP_RATE_LIMIT` | `0` | Requêtes par minute et par client en HTTP (`0` désactive) ; limite globale par processus égale à dix fois cette valeur ; sondes exclues |
| `INFOTBM_TRUSTED_PROXIES` | vide | CIDR de proxies séparés par des virgules autorisés à fournir `X-Forwarded-For` ; vide signifie que seul le pair réseau compte |
| `INFOTBM_LOG_LEVEL` | `INFO` | Niveau de log, affiché en couleur sur stderr |
| `INFOTBM_TRANSPORT` | `stdio` | Transport MCP au démarrage : `stdio` ou `http` (voir Transport HTTP ci-dessus) |
| `INFOTBM_HOST` | `127.0.0.1` | Interface d'écoute du transport HTTP, ignorée en stdio |
| `INFOTBM_PORT` | `8000` | Port d'écoute du transport HTTP, ignoré en stdio |
| `INFOTBM_HTTP_TOKEN` | non définie | Jeton `Bearer` exigé en HTTP, métriques comprises (`/health` et `/ready` restent publics) ; ignoré en stdio |

Temps d'import mesurés sur le flux complet, un processus par backend :

| Backend | Temps d'import | Taille de la base |
| --- | --- | --- |
| SQLite | 15,8 s | 330 Mo |
| PostgreSQL | 42,6 s | 345 Mo |
| MySQL | 37,1 s | 452 Mo |

Une fois le cache construit, les requêtes d'horaires répondent entre 25 et
54 ms selon le moteur.

## 💬 Exemples de questions

Une fois branché sur un assistant, tout ceci marche en français comme en
anglais :

- « Quand passe le prochain tram à Quinconces ? »
- « What time does the last bus 11 towards Pessac run on Sunday? »
- « Où est le tram B en ce moment ? »
- « Y a-t-il des perturbations sur la ligne C ? »
- « Liste les arrêts de la ligne A dans les deux sens. »
- « Comment aller de Quinconces à Mériadeck vers 8h30 ? »
- « Is the TBM feed up to date right now? »

---

## 🛠️ Commandes

| Commande | Ce qu'elle fait |
| --- | --- |
| `uv sync` | Installe, dépendances de dev comprises |
| `uv run infotbm-mcp` | Lance le serveur en stdio |
| `uv run pytest` | Suite complète, hors ligne, SQLite seul |
| `uv run pytest tests/test_loader.py -q` | Un seul fichier |
| `uv run pytest -k lock -q` | Un seul test, par son nom |
| `uv run pytest -m db -q` | Tests multi-backends (conteneurs requis) |
| `uv run ruff check .` | Lint (E, F, I, UP, B, D : docstrings obligatoires) |

## 🧪 Tests

La suite tourne entièrement hors ligne. Elle construit un petit jeu de
données GTFS synthétique directement contre le schéma et bouchonne toutes
les sources HTTP, donc rien ne télécharge les 19,5 Mo du vrai flux :

```bash
uv run pytest
```

Les tests marqués `db` rejouent ce même jeu de données sur PostgreSQL et
MySQL, pour attraper ce qui ne casse que sur un seul moteur. Les deux
tournent sur tmpfs, il n'y a donc rien à nettoyer derrière :

```bash
docker compose -f compose.test.yaml up -d --wait
uv run pytest -m db -q
docker compose -f compose.test.yaml down -v
```

Ils sont ignorés automatiquement, backend par backend, quand le conteneur est
injoignable ou que le pilote n'est pas installé. Un `uv run pytest` reste
donc vert sans rien lancer.

---

## 🏗️ Architecture

```mermaid
flowchart TB
    User[Client LLM / MCP] --> Server[Serveur FastMCP<br/>12 outils, 5 prompts]

    subgraph Resolution
        Server --> Resolve[resolve.py<br/>nom vers groupe de quais]
    end

    subgraph "Sources (bdx.mecatran.com)"
        GTFSStatic[GTFS statique ZIP<br/>quotidien]
        GTFSRT[GTFS-RT<br/>protobuf]
        SIRI[SIRI-Lite 2.0<br/>prochains départs]
    end

    IGN[Géocodeur IGN<br/>data.geopf.fr]

    subgraph "Optionnel (BM_API_TOKEN)"
        SAEIV[SAEIV XtraData<br/>data.bordeaux-metropole.fr]
        VCUB[CI_VCUB_P<br/>stations V³]
        PARK[ST_PARK_P<br/>parkings / P+R]
    end

    Resolve --> Cache[(SQLite / PostgreSQL / MySQL<br/>cache GTFS construit à la demande)]
    GTFSStatic -->|import| Cache
    Server --> GTFSRT
    Server --> SIRI
    Server --> IGN
    Server --> SAEIV
    Server --> VCUB
    Server --> PARK
    SAEIV -.->|retard, PMR| Server
```

## 📝 Licence

MIT, voir [LICENSE](LICENSE).

Réalisé par Grégoire Compagnon (obeone)
