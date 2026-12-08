# Ouverture au public : état des lieux

Évaluation initiale du 2026-09-27 sur `main` au commit `c3b4146`, avec mise
à jour technique du 2026-10-11. Les sections externes ci-dessous conservent
la recherche historique : licences, quotas, droits de partage des clés et
marques n'ont pas été revérifiés pendant cette mise à jour.

**État actuel :** les défauts techniques identifiés ont des corrections et
des tests de non-régression dans cette branche. Cela ne valide ni une mise
en production ni l'ouverture au public : les questions de clés, quotas et
attribution restent ouvertes. Les contrôles réels des bases et du déploiement
doivent être consignés dans le résultat de vérification de la livraison.

Les références fichier:ligne des sections historiques désignent l'ancien
commit. Pour le comportement actuel, voir
[Reliability and operations](reliability-and-operations.md).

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

L'évaluation initiale signalait une attribution incomplète dans le README
et proposait le texte suivant pour le README et la sortie de `feed_status`.
Les obligations et la présentation finale restent à revalider :

> Données TBM (horaires, temps réel) : Bordeaux Métropole / Keolis Bordeaux
> Métropole Mobilités, via transport.data.gouv.fr, Licence Ouverte v1.0.
> Mise à jour : <feed_meta.imported_at>.
>
> Données vélos et parkings : Bordeaux Métropole, licence ODbL 1.0,
> opendata.bordeaux-metropole.fr.

## 3. Current upstream cost controls

Identical requests still coalesce by cache key. SIRI check-status and SAEIV
vehicle retrieval now have caches, closing the two uncached paths identified
in the historical review. Retained success/failure entries are bounded,
failures use short negative caching, and cached results retain their actual
retrieval timestamp. Bike and parking outages carry unavailable quality rather
than a normal cached empty result.

The default asynchronous source HTTP concurrency limit is eight per process.
GTFS HEAD/download work is separate and limited by the process refresh task
and database build lock. HTTP rate limits are optional in the server and set
to 120 requests per minute per client in the public Compose example, with a
global process budget ten times larger. Neither per-process limits nor cache
coalescing establish permission to use a shared upstream key at that rate.
Actual deployment-wide load and upstream quotas remain to be measured and
confirmed. See [Reliability and operations](reliability-and-operations.md).

## 4. Technical corrections in this branch

| Historical finding | Implemented behavior | Evidence to retain at delivery |
| --- | --- | --- |
| Credential URLs leaked in errors and logs | Sanitized source errors, HTTP log filtering and masked framework errors | Synthetic-credential error/log regressions |
| Invalid non-ASCII bearer returned 500 | Byte comparison rejects invalid credentials with 401 | HTTP authentication regressions |
| Failed refresh retried every call | Exponential backoff with jitter and a recorded deadline | Deterministic runtime retry tests |
| Valid reads waited behind refresh | One background task, warm-cache reads continue | Delayed-refresh runtime tests |
| Import exposed deleted or partial tables | Required-member validation and transactional replacement | Rollback and concurrent-reader backend tests |
| SQLite lacked WAL/busy timeout | Engine configuration enables both | Schema tests |
| Text arguments had no bounds | Text, time/date and coordinate bounds at tool inputs | In-memory MCP validation tests |
| No rate or shared upstream budget | Optional per-client/global HTTP limits and source GET concurrency budget | HTTP limit/proxy and concurrency tests |
| Missing readiness/metrics and fixed health port | Local `/ready`, JSON `/metrics`, port-aware Docker health check | HTTP/deployment tests and container build |
| Backend support could pass through skipped tests | Required PostgreSQL/MySQL CI job | Successful required-backend run, not optional skips |

Source quality is exposed in ordinary MCP text and structured results; local
availability is not confused with fresh realtime observations. Journey planning
adds configurable walking/transfer estimates, arrival deadlines and up to
three changes while retaining explicit search budgets. Partial stop names
return physical alternatives when ambiguous.

These changes do not provide per-user authentication, distributed quotas,
production performance evidence or accessible routing. `/health` and `/ready`
remain public; `/metrics` requires the configured token. Configure trusted
proxy CIDRs explicitly before honoring forwarded client addresses. The image
still runs as a non-root user with persistent cache storage.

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

Implemented code, with delivery verification tracked separately:

- [x] Sanitize source errors/logs and mask framework errors.
- [x] Record failed-refresh backoff and preserve warm-cache availability.
- [x] Publish GTFS replacements transactionally and retain valid data on failure.
- [x] Bound tool arguments, retained caches and asynchronous upstream work.
- [x] Add optional HTTP per-client/global limits and trusted-proxy handling.
- [x] Add local readiness, JSON metrics and port-aware health checks.
- [x] Cache SIRI check-status and SAEIV vehicle requests.
- [x] Require PostgreSQL/MySQL services in the dedicated CI job.

Still required for a public deployment:

- [ ] Record successful integration, required-backend and container verification
  for the final branch; do not count optional database skips as validation.
- [ ] Review and enable limits for the actual proxy and deployment topology.
- [ ] Obtain an upstream credential policy and documented quota; a dedicated
  Mecatran key and confirmed XtraData public-service permission remain open.
- [ ] Decide whether to disable XtraData or implement GBFS/anonymous parking
  alternatives. Those alternative adapters have not been implemented here.
- [ ] Revalidate attribution, licence obligations and update-date presentation.
- [ ] State in the privacy notice that `find_place` sends what the user typed,
  possibly a home address, to IGN (`data.geopf.fr`).
- [ ] Choose public branding and check non-affiliation/trademark requirements.
- [ ] Measure full-feed performance and deployment-wide upstream traffic.

## Questions ouvertes

- Limite réelle de la clé Mecatran partagée.
- Une clé XtraData personnelle peut-elle servir un service public ?
- Quota Opendatasoft anonyme sur opendata.bordeaux-metropole.fr.
- Statut INPI de la marque « TBM » et éventuelle clause d'usage de la marque
  dans les mentions légales d'infotbm.com.
