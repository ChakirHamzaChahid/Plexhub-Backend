# Guide d'intégration Client — API Métadonnées Locales & Consolidées (`/api/meta/*`)

Document de référence pour **PlexHubTV / FlexHubTV** (client Android TV) afin de consommer le scraper local et consolidé du Backend (`Plexhub Backend`).

## Changelog

- **v2 (`apiVersion: 2`, 2026-12-06 — Plan B1→B12)** : tous les changements sont strictement additifs (aucun champ existant retiré ni renommé).
  - **B1** : score de confiance déterministe (`confidence`, `yearDelta`, `titleSimilarity`, `typeMatched`, `candidatesCount`) dans `/lookup`, `/resolve` et `/detail`.
  - **B2** : `/lookup` (et `/resolve`) acceptent `tvdbId`, `malId`, `anilistId`, `originalTitle`, `altTitles` avec ordre de résolution ID → titre et repli automatique si un ID est inconnu.
  - **B3** : nouveaux endpoints `GET /api/meta/seasons/{imdbId}` et `GET /api/meta/seasons/{imdbId}/{seasonNumber}` (cache serveur 14 j).
  - **B4** : nouvel endpoint `POST /api/meta/resolve/batch` (max 50 items, erreurs isolées, concurrence bornée, rate limit = 1 par item).
  - **B5** : classifications normalisées (`certFr`, `certUs` sur échelles fermées, `certFrRaw`/`certUsRaw` pour les valeurs non mappables, `minAge` consolidé).
  - **B6** : file de préchargement asynchrone `tmdb_details` déclenchée par `/lookup` (`detailsPending: true`), bornée et sous quotas TMDb.
  - **B7** : distribution structurée `cast` (max 30, trié par `order`) et `crew` (Director/Writer/Screenplay/Story/Creator) dans `/resolve` et `/detail`.
  - **B8** : tableau `genreList: list[str]` en complément de la chaîne `genres`.
  - **B9** : cache HTTP `ETag`, `Cache-Control: private, max-age=…` et `304 Not Modified` sur `/detail`, `/status` et `/seasons`.
  - **B10** : `features` par fonctionnalité et `apiVersion: 2` dans `GET /api/meta/status`.
  - **B11** : `trailers` et `collection` dans `/resolve` et `/detail`.
  - **B12** : paramètre `wait=short` sur `/resolve` et `/detail` (réponse immédiate avec `partial: true` + remplissage du cache en tâche de fond).
- **v1** : `/lookup`, `/resolve`, `/detail`, `/episodes/{imdbId}`, `/status`, `/proxy/*`, `/sync`.

---

## 1. Authentification & Base URL

- **Base URL** : `BuildConfig.AI_BACKEND_URL` (ex. `https://plexhub.plexhubtv.uk/` ou `http://192.168.0.175:8070/`)
- **Header requis** : `X-API-Key: <AI_API_KEY>` (la même clé déjà utilisée par l'app pour `/api/ai/*` et l'appairage TV).
- Aucune authentification supplémentaire n'est requise pour `/api/meta/lookup`, `/api/meta/resolve`, `/api/meta/resolve/batch`, `/api/meta/detail`, `/api/meta/seasons/*`, `/api/meta/episodes/{imdbId}`, `/api/meta/status` et `/api/meta/proxy/*`.
- Seul `POST /api/meta/sync` est réservé à l'opérateur (clé maître).

### Activation & codes d'erreur

- **Opt-in** : `META_LOCAL_ENABLED=false` par défaut. Tant qu'il n'est pas passé à `true`, **toutes** les routes `/api/meta/*` répondent **503** (fail-closed, même convention que `/dav`) après l'authentification (sans clé → 401), et aucun job de synchro n'est planifié. L'app doit traiter un 503 comme « Backend sans base locale » et retomber sur son flux TMDb/OMDb direct.
- **429** : limite par clé API, fenêtre glissante de 60 s (`META_RATE_LIMIT_PER_MINUTE`, défaut 300, `<= 0` désactive). En-tête `Retry-After` (secondes). Sur `/resolve/batch`, le rate limit compte **1 par item**. Le proxy OMDb renvoie aussi 429 quand le **budget OMDb quotidien partagé** (`OMDB_DAILY_LIMIT`) est épuisé ; les réponses en cache ne le consomment pas.
- **422** : `imdbId` doit respecter `^tt\d{5,10}$` (`/resolve`, `/detail`, `/seasons/*`, `/episodes/{imdbId}`, `/proxy/omdb`) ; l'id Fanart.tv doit être numérique ou un `imdbId` (`/proxy/fanart/{type}/{id}`). Rejet avant tout appel externe. (`/lookup` reste tolérant : `imdb://tt…` ou chiffres seuls sont normalisés, sans appel externe.)
- **409** : `POST /api/meta/sync` alors qu'une synchro (manuelle ou planifiée) tourne déjà.
- **304 Not Modified** (B9) : si `If-None-Match` correspond à l'`ETag` courant sur `GET /detail`, `GET /status`, `GET /seasons/{imdbId}` ou `GET /seasons/{imdbId}/{seasonNumber}`.

---

## 2. Vue d'ensemble des endpoints

| Endpoint | Méthode | Cache HTTP | Usage côté PlexHubTV |
|---|---|---|---|
| `/api/meta/lookup` | `POST` | — | **À l'ajout / synchro d'une source** (lots jusqu'à 500 titres) : récupère IDs, score de confiance (B1), `isAdult`, `certFr`/`certUs`/`minAge` (B5), notes IMDb/TMDb/TVmaze sans aucun appel externe bloquant (préchargement `tmdb_details` en fond, B6). |
| `/api/meta/resolve` | `POST` | — | **Écran Détail / Scrapper** : agrège tous les scrapers (IMDb + TMDb + OMDb + TVDB + Fanart.tv + TVmaze + MAL/Jikan + AniList) avec notes, synopsis, `cast`/`crew`, `trailers`, `collection`. Supporte `?wait=short` (B12). |
| `/api/meta/resolve/batch` | `POST` | — | **Scraping de masse** (max 50 items, concurrence bornée, erreurs isolées par item, rate limit = 1/item). |
| `/api/meta/detail` | `GET` | `ETag`, `max-age=3600` (`no-cache` si `partial`/`refresh`) | Alias `GET` de `/api/meta/resolve`. |
| `/api/meta/seasons/{imdbId}` | `GET` | `ETag`, `max-age=86400` | Saisons TMDb triées d'une série (cache serveur 14 j). `404` si inconnue, `503` si coupé. |
| `/api/meta/seasons/{imdbId}/{seasonNumber}` | `GET` | `ETag`, `max-age=86400` | Épisodes TMDb triés d'une saison (cache serveur 14 j). `404` si inexistante, `503` si coupé. |
| `/api/meta/episodes/{imdbId}` | `GET` | — | Liste des épisodes (saison/numéro/`tconst`) d'une série depuis `imdb_episodes`. |
| `/api/meta/status` | `GET` | `ETag`, `max-age=60` | État et fraîcheur des dumps locaux, `features` actives et `apiVersion` (2). |
| `/api/meta/proxy/*` | `GET` | — | Accès direct aux réponses brutes mises en cache (OMDb, TVDB, Fanart.tv, TVmaze, Jikan, AniList). |

---

## 3. `POST /api/meta/lookup` (Batch import / protection Enfant)

### Requête (B2)
```json
{
  "items": [
    {
      "imdbId": "tt0816692",
      "tmdbId": null,
      "tvdbId": null,
      "malId": null,
      "anilistId": null,
      "title": "Interstellar",
      "originalTitle": "Interstellar",
      "altTitles": ["Interstellaire"],
      "year": 2014,
      "type": "movie"
    }
  ]
}
```
Contraintes : `items` entre `1` et `500` éléments ; `type` = `"movie"` ou `"show"` (optionnel) ; `altTitles` max 10 éléments de ≤ 300 caractères. Un item sans aucun champ exploitable (`{}`) renvoie `matched: false` sans faire échouer le lot (pas de 422).

**Ordre de résolution (B2)** :
1. IDs : `imdbId` → `tmdbId` → `tvdbId` → `malId` → `anilistId` (`matchMethod="id"`). Un ID inconnu ne fait pas échouer l'item : la résolution retombe sur l'ID suivant puis sur le titre.
2. Titres avec année : `title` + `year` → `originalTitle` + `year` → `altTitles` + `year` (`aka_year`).
3. Titres sans année : `title` → `originalTitle` → `altTitles` (`aka`).

### Réponse (`200 OK`)
```json
{
  "results": [
    {
      "index": 0,
      "matched": true,
      "matchMethod": "id",
      "confidence": 1.0,
      "yearDelta": 0,
      "titleSimilarity": 1.0,
      "typeMatched": true,
      "candidatesCount": 1,
      "imdbId": "tt0816692",
      "tmdbId": 157336,
      "tvdbId": null,
      "tvmazeId": null,
      "malId": null,
      "anilistId": null,
      "kitsuId": null,
      "anidbId": null,
      "title": "Interstellar",
      "localizedTitle": "Interstellar",
      "year": 2014,
      "rating": 8.7,
      "votes": 2100000,
      "tmdbRating": 8.4,
      "tmdbVotes": 35000,
      "isAdult": false,
      "certification": "10",
      "certFr": "10",
      "certFrRaw": null,
      "certUs": "PG-13",
      "certUsRaw": null,
      "minAge": 10,
      "genreList": ["Aventure", "Drame", "Science-Fiction"],
      "detailsPending": null,
      "sources": {
        "imdbId": "imdb_local",
        "tmdbId": "tmdb_export",
        "rating": "imdb_local",
        "tmdbRating": "tmdb_detail",
        "isAdult": "imdb_local",
        "certFr": "tmdb_detail",
        "certUs": "tmdb_detail",
        "certification": "tmdb_detail"
      }
    }
  ]
}
```

### Barème de confiance déterministe (B1)
Présent dans `/lookup`, `/resolve` et `/detail` :
- `confidence` (`0.0`–`1.0`, `null` si `matched=false`) :
  - `matchMethod == "id"` : **1.0** (plafonné à `0.4` si `typeMatched == false`).
  - Match par titre : base `0.55 + 0.40 * titleSimilarity` (ex. `title_year`, même type, `yearDelta=0`, `titleSimilarity >= 0.95` → **≥ 0.93**).
  - `aka_year` ou `aka` : **−0.05**.
  - Chaque année d'écart (`yearDelta = |year_demandée - year_trouvée|`) : **−0.15** (`−0.10` si année demandée mais absente du candidat).
  - Sans année demandée (`title` / `aka`) : **−0.15**.
  - Type inversé (`typeMatched == false`) : **plafonné à 0.4**.
  - Candidats ex æquo (`candidatesCount > 1`) : **plafonné à 0.6**.
- `titleSimilarity` : meilleure similarité `SequenceMatcher` (0.0–1.0) entre les titres normalisés demandés (`title`, `originalTitle`, `altTitles`) et ceux du candidat (`primaryTitle`, `originalTitle`, `localizedTitle`, `aka`).

### Classifications normalisées & `minAge` (B5)
- **`certFr`** (échelle fermée) : `"TP"`, `"10"`, `"12"`, `"16"`, `"18"` ou `null`.
  - Mapping : `U`, `Tous publics`, `Tout public`, `ALL`, `0`, `0+` → `"TP"` ; `-10`/`10+` → `"10"` ; `-12`/`12+` → `"12"` ; `-16`/`16+` → `"16"` ; `-18`/`18+`/`X`/`XXX` → `"18"`.
  - Toute valeur non mappable produit `certFr: null` et conserve la chaîne brute dans **`certFrRaw`**.
- **`certUs`** (échelle fermée) : `"G"`, `"PG"`, `"PG-13"`, `"R"`, `"NC-17"`, `"TV-Y"`, `"TV-Y7"`, `"TV-G"`, `"TV-PG"`, `"TV-14"`, `"TV-MA"` ou `null` (ex. `TV-Y7-FV` → `"TV-Y7"`).
  - Toute valeur non mappable produit `certUs: null` et conserve la chaîne brute dans **`certUsRaw`**.
- **`certification`** : choisie par priorité **`certFr` (FR, source TMDb) → `certUs` (US, source TMDb) → `Rated` (OMDb sur `/resolve` & `/detail`) → valeur brute**.
- **`minAge`** (`int` ou `null`) : priorité **`isAdult == true` (toujours `18`) → `certFr` → `certUs` → `certification`**.
  - Équivalences : `TP`/`G`/`TV-Y`/`TV-G` = `0`, `TV-Y7` = `7`, `10`/`PG`/`TV-PG` = `10`, `12` = `12`, `PG-13` = `13`, `TV-14` = `14`, `16` = `16`, `R`/`TV-MA` = `17`, `18`/`NC-17` = `18`.

### Préchargement asynchrone `tmdb_details` (B6)
Quand un item matché a un `tmdbId` sans ligne locale `tmdb_details` (et que `TMDB_API_KEY` + `META_DETAILS_PREFETCH_ENABLED=true` sont actifs), `/lookup` répond immédiatement avec `detailsPending: true` et met `(media_type, tmdb_id)` dans une file bornée dédupliquée qui appelle TMDb en tâche de fond sous quota (`META_DETAILS_PREFETCH_INTERVAL_S`). Un lookup ultérieur renvoie `certFr`, `certUs`, `minAge`, `tmdbRating` et `detailsPending: null`.

---

## 4. `POST /api/meta/resolve`, `POST /api/meta/resolve/batch` & `GET /api/meta/detail`

### Requête (`POST /api/meta/resolve` ou `GET /api/meta/detail`)
Accepte `imdbId`, `tmdbId`, `tvdbId`, `tvmazeId`, `malId`, `anilistId`, `title`, `originalTitle`, `altTitles` (POST), `year`, `type`, `refresh` (défaut `false`), et **`wait`** (`"full"` par défaut ou **`"short"`**, B12).

Avec **`wait=short`** (query `?wait=short` ou champ JSON) : répond immédiatement à partir du cache local et des dumps (`meta_local.db` + `meta_provider_cache`), avec **`partial: true`** si au moins un fournisseur configuré n'était pas en cache, et déclenche le remplissage complet du cache en tâche de fond.

### Réponse (`200 OK`)
En plus des champs v1 (tous conservés tels quels : `matchMethod`, `matched`, `type`, `ids`, `title`, `originalTitle`, `localizedTitle`, `year`, `overview`, `genres`, `runtimeMinutes`, `director`, `actors`, `posterUrl`, `backdropUrl`, `logoUrl`, `isAdult`, `certFr`, `certUs`, `certification`, `ratings`, `sources`), la réponse inclut :
- **B1** : `confidence`, `yearDelta`, `titleSimilarity`, `typeMatched`, `candidatesCount`
- **B5** : `certFrRaw`, `certUsRaw`, `minAge`
- **B7** :
  - `cast`: `[{ "name", "character", "tmdbPersonId", "profileUrl", "order" }]` (max 30, trié par `order`)
    (aussi rempli pour les titres déjà présents dans `tmdb_details` : les extras TMDb sont récupérés à la demande, ou par le préchargement B6 ; en `wait=short`, ils arrivent au rafraîchissement suivant avec `partial: true`)
  - `crew`: `[{ "name", "job", "department", "tmdbPersonId", "profileUrl" }]` (Director, Writer, Screenplay, Story, Creator)
- **B8** : `genreList: ["Action", "Science-Fiction"]`
- **B11** :
  - `trailers`: `[{ "site", "key", "name", "type", "lang" }]`
  - `collection`: `{ "tmdbId", "name", "posterUrl" }` (films uniquement, sinon `null`)
- **B12** : `partial: bool`

### `POST /api/meta/resolve/batch` (B4)
```json
{
  "items": [
    { "imdbId": "tt0133093", "type": "movie" },
    { "title": "Breaking Bad", "year": 2008, "type": "show" }
  ],
  "refresh": false
}
```
Réponse (`200 OK`) :
```json
{
  "results": [
    { "index": 0, "ok": true, "error": null, "data": { "...": "même schéma que /resolve" } },
    { "index": 1, "ok": true, "error": null, "data": { "...": "même schéma que /resolve" } }
  ]
}
```
- Max **50 items** (`> 50` ou `0` → `422`).
- Ordre conservé (`index` 0..N-1). Un item invalide renvoie `ok: false`, `error: "..."`, `data: null` sans bloquer les autres.
- Exécution parallèle bornée (`META_RESOLVE_BATCH_CONCURRENCY`, défaut 8). Le rate limit compte **1 par item**.

---

## 5. Saisons, Épisodes & Status

### `GET /api/meta/seasons/{imdbId}` (B3 + B9)
Paramètres : `tmdbId` (optionnel), `lang` (défaut `fr`, format `xx` ou `xx-XX`, sinon `422`).
```json
{
  "seasons": [
    {
      "seasonNumber": 1,
      "name": "Saison 1",
      "overview": "...",
      "posterUrl": "https://image.tmdb.org/t/p/w500/...",
      "airDate": "2008-01-20",
      "episodeCount": 7
    }
  ]
}
```

### `GET /api/meta/seasons/{imdbId}/{seasonNumber}` (B3 + B9)
Paramètres : `tmdbId` (optionnel), `lang` (défaut `fr`, format `xx` ou `xx-XX`, sinon `422`).
```json
{
  "episodes": [
    {
      "episodeNumber": 1,
      "name": "Pilot",
      "overview": "...",
      "stillUrl": "https://image.tmdb.org/t/p/w500/...",
      "airDate": "2008-01-20",
      "runtime": 58,
      "rating": 8.9
    }
  ]
}
```
Retourne `404` si la série ou la saison est inconnue, `503` si `META_SEASONS_ENABLED=false` ou `TMDB_API_KEY` absente. Cache serveur 14 j + `ETag` / `Cache-Control: private, max-age=86400`.

### `GET /api/meta/status` (B9 + B10)
```json
{
  "enabled": true,
  "apiVersion": 2,
  "features": {
    "episodes": false,
    "seasons": true,
    "jikan": false,
    "omdbProxy": true,
    "resolveBatch": true,
    "detailsPrefetch": true
  },
  "sources": [
    { "source": "imdb_basics", "state": "idle", "lastUpdatedAt": 1796548000000, "fileDate": "2026-12-06", "rowCount": 2150000, "error": null }
  ]
}
```

### `GET /api/meta/episodes/{imdbId}`
Renvoie les épisodes connus dans `imdb_episodes` (actif uniquement si `META_IMDB_INCLUDE_EPISODES=true`).

### Proxies directs avec cache
- `GET /api/meta/proxy/omdb?imdbId=tt0133093` (ou `?title=...&year=...`)
- `GET /api/meta/proxy/tvdb/{movie|show}/{tvdbId}`
- `GET /api/meta/proxy/fanart/{movie|show}/{tmdbOrTvdbId}`
- `GET /api/meta/proxy/tvmaze/{tvmazeId}`
- `GET /api/meta/proxy/jikan/{malId}`
- `GET /api/meta/proxy/anilist/{anilistId}`

---

## 6. Stratégie recommandée pour PlexHubTV / FlexHubTV

1. **Détection de capacités** : lire `GET /api/meta/status` (avec `If-None-Match`) pour vérifier `apiVersion >= 2` et les `features` actives.
2. **Passe en lot après synchro** : appeler `POST /api/meta/lookup` par paquets de 250–500 titres avec tous les IDs disponibles (`imdbId`, `tmdbId`, `tvdbId`, `malId`, `anilistId`) et `originalTitle`/`altTitles`. N'appliquer automatiquement que si `confidence >= 0.9` (ou règle métier stricte). Utiliser `minAge` et `isAdult` pour la garde Enfant.
3. **Scraping de masse** : utiliser `POST /api/meta/resolve/batch` (paquets ≤ 50).
4. **Fiche Détail** : appeler `GET /api/meta/detail?wait=short` (avec `ETag`), puis rafraîchir si `partial == true` ; charger les saisons/épisodes via `GET /api/meta/seasons/{imdbId}` quand `features.seasons == true`.
