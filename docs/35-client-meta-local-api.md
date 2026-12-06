# Guide d'intégration Client — API Métadonnées Locales & Consolidées (`/api/meta/*`)

Document de référence pour **PlexHubTV** (client Android TV) afin de consommer le scraper local et consolidé du Backend (`Plexhub Backend`).

---

## 1. Authentification & Base URL

- **Base URL** : `BuildConfig.AI_BACKEND_URL` (ex. `https://plexhub.plexhubtv.uk/` ou `http://192.168.0.175:8070/`)
- **Header requis** : `X-API-Key: <AI_API_KEY>` (la même clé déjà utilisée par l'app pour `/api/ai/*` et l'appairage TV).
- Aucune authentification supplémentaire n'est requise pour `/api/meta/lookup`, `/api/meta/resolve`, `/api/meta/detail`, `/api/meta/episodes/{imdbId}`, `/api/meta/status` et `/api/meta/proxy/*`.
- Seul `POST /api/meta/sync` est réservé à l'opérateur (clé maître).

### Activation & codes d'erreur

- **Opt-in** : `META_LOCAL_ENABLED=false` par défaut. Tant qu'il n'est pas passé à `true`, **toutes** les routes `/api/meta/*` répondent **503** (fail-closed, même convention que `/dav`) après l'authentification (sans clé → 401), et aucun job de synchro n'est planifié. L'app doit traiter un 503 comme « Backend sans base locale » et retomber sur son flux TMDb/OMDb direct.
- **429** : limite par clé API, fenêtre glissante de 60 s (`META_RATE_LIMIT_PER_MINUTE`, défaut 300, `<= 0` désactive). En-tête `Retry-After` (secondes). Le proxy OMDb renvoie aussi 429 quand le **budget OMDb quotidien partagé** (`OMDB_DAILY_LIMIT`, le même compteur que l'enrichissement) est épuisé ; les réponses en cache ne le consomment pas.
- **422** : `imdbId` doit respecter `^tt\d{5,10}$` (`/resolve`, `/detail`, `/episodes/{imdbId}`, `/proxy/omdb`) ; l'id Fanart.tv doit être numérique ou un `imdbId` (`/proxy/fanart/{type}/{id}`). Rejet avant tout appel externe. (`/lookup` reste tolérant : `imdb://tt…` ou chiffres seuls sont normalisés, sans appel externe.)
- **409** : `POST /api/meta/sync` alors qu'une synchro (manuelle ou planifiée) tourne déjà.

---

## 2. Vue d'ensemble des endpoints

| Endpoint | Méthode | Usage côté PlexHubTV |
|---|---|---|
| `/api/meta/lookup` | `POST` | **À l'ajout / synchro d'une source** (lots jusqu'à 500 titres) : récupère IDs, `isAdult`, notes IMDb/TMDb/TVmaze, `certFr`/`certUs` sans aucun appel externe. |
| `/api/meta/resolve` | `POST` | **Écran Détail d'un média** : agrège tous les scrapers (IMDb + TMDb + OMDb + TVDB + Fanart.tv + TVmaze + MAL/Jikan + AniList) avec toutes les notes et synopsis priorisé (TMDb d'abord). |
| `/api/meta/detail` | `GET` | Alias `GET` de `/api/meta/resolve` (mêmes paramètres en query string). |
| `/api/meta/episodes/{imdbId}` | `GET` | Liste des épisodes (saison/numéro/`tconst`) d'une série depuis `imdb_episodes`. |
| `/api/meta/status` | `GET` | État et fraîcheur des dumps locaux (`imdb_*`, `tmdb_*`, `anime_offline`, `tvmaze`). |
| `/api/meta/proxy/*` | `GET` | Accès direct aux réponses brutes mises en cache (OMDb, TVDB, Fanart.tv, TVmaze, Jikan, AniList). |

---

## 3. `POST /api/meta/lookup` (Batch import / protection Enfant)

Idéal lors de l'ajout d'un compte Xtream, Plex ou Jellyfin : envoyer les titres par paquets de **100 à 500** pour poser immédiatement `imdbId`, `tmdbId`, `tvdbId`, `malId`/`anilistId`, `isAdult`, `certFr`/`certUs` et les notes.

### Requête
```json
{
  "items": [
    {
      "imdbId": "tt0816692",
      "tmdbId": null,
      "title": "Interstellar",
      "year": 2014,
      "type": "movie"
    },
    {
      "title": "Frieren",
      "year": 2023,
      "type": "show"
    }
  ]
}
```
Contraintes : `items` entre `1` et `500` éléments ; `type` = `"movie"` ou `"show"` (optionnel).

### Réponse (`200 OK`)
```json
{
  "results": [
    {
      "index": 0,
      "matched": true,
      "matchMethod": "id",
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
      "certUs": "PG-13",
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

### Règles côté PlexHubTV
- **`results[i]`** correspond 1-pour-1 à **`items[i]`** (`index == i`).
- **Protection profil Enfant** : si `isAdult == true`, bloquer/masquer sur les profils Enfant dès l'import (sans attendre le scraping TMDb individuel). Utiliser aussi `certFr` / `certUs` si disponibles.
- **Note affichée** : `rating` contient la note IMDb (ou repli TMDb/TVmaze si IMDb absent) ; `tmdbRating` contient la note TMDb quand la fiche TMDb locale est présente.
- **`matchMethod`** (nouveau, `null` si `matched == false`) indique la fiabilité de la correspondance : `"id"` (un `imdbId`/`tmdbId` a été envoyé), `"title_year"` (titre principal + année), `"title"` (titre principal seul), `"aka_year"` (titre alternatif/localisé `imdb_akas` + année), `"aka"` (titre alternatif seul, le moins sûr). PlexHubTV peut ignorer les IDs/notes d'un résultat `"title"` ou `"aka"` pour les titres ambigus. Champ additif : un client qui l'ignore reste compatible.
- **IDs anime (`malId`, `anilistId`, `kitsuId`, `anidbId`)** : ils ne sont rattachés que si le titre est un anime plausible — le **type** (`movie` vs `show`) et l'**année** (±1 an dès que l'année est connue) doivent correspondre dans l'anime-offline-database (ex. *One Piece* 2023 live-action et *Death Note* 2017 film Netflix ne reçoivent plus les IDs des animes de 1999/2006) ; et si la fiche TMDb locale a des genres sans « Animation »/« Anime », aucun ID anime n'est renvoyé (ex. *Dune* 2021 ne reçoit plus les IDs de *Suna no Wakusei*).

---

## 4. `POST /api/meta/resolve` & `GET /api/meta/detail` (Fiche consolidée complète)

Utilisé pour récupérer **l'ensemble des informations consolidées d'un média** en interrogeant tous les scrapers disponibles (base locale + caches TMDb/OMDb/TVDB/Fanart/TVmaze/Jikan/AniList).

### Requête (`POST /api/meta/resolve`)
```json
{
  "imdbId": "tt0133093",
  "tmdbId": 603,
  "tvdbId": null,
  "tvmazeId": null,
  "malId": null,
  "anilistId": null,
  "title": "The Matrix",
  "year": 1999,
  "type": "movie",
  "refresh": false
}
```
Équivalent `GET` :
`GET /api/meta/detail?imdbId=tt0133093&type=movie`

### Réponse (`200 OK`)
```json
{
  "matched": true,
  "type": "movie",
  "ids": {
    "imdbId": "tt0133093",
    "tmdbId": 603,
    "tvdbId": null,
    "tvmazeId": null,
    "malId": null,
    "anilistId": null,
    "kitsuId": null,
    "anidbId": null
  },
  "title": "Matrix",
  "originalTitle": "The Matrix",
  "localizedTitle": "Matrix",
  "year": 1999,
  "overview": "Programmeur anonyme dans un service administratif...",
  "genres": "Action, Science-Fiction",
  "runtimeMinutes": 136,
  "director": "Lana Wachowski, Lilly Wachowski",
  "actors": "Keanu Reeves, Laurence Fishburne",
  "posterUrl": "https://image.tmdb.org/t/p/w500/...",
  "backdropUrl": "https://image.tmdb.org/t/p/w1280/...",
  "logoUrl": "https://assets.fanart.tv/...",
  "isAdult": false,
  "certFr": "12",
  "certUs": "R",
  "certification": "12",
  "ratings": {
    "imdb": { "score": 8.7, "votes": 2000000, "scale": 10 },
    "tmdb": { "score": 8.2, "votes": 25000, "scale": 10 },
    "rottenTomatoes": { "score": 83, "scale": 100 },
    "metacritic": { "score": 73, "scale": 100 },
    "tvmaze": { "score": 8.5, "scale": 10 },
    "mal": { "score": 9.31, "votes": 500000, "scale": 10 },
    "anilist": { "score": 91, "scale": 100 }
  },
  "sources": {
    "overview": "tmdb_detail",
    "posterUrl": "tmdb_detail",
    "backdropUrl": "tmdb_detail",
    "logoUrl": "fanart_proxy",
    "certFr": "tmdb_detail"
  }
}
```

> Les clés de `ratings` ne sont présentes que lorsque le fournisseur correspondant a retourné une note.  
> `overview` suit la priorité : **TMDb** (si non vide) → **TVDB** → **OMDb** → **TVmaze** → **AniList** → **Jikan/MAL**.  
> `matchMethod` (même sémantique que pour `/lookup`) figure en tête de la réponse.

**Latence bornée** : les fournisseurs externes (OMDb, TVDB, Fanart.tv, TVmaze, AniList) sont interrogés **en parallèle**, chacun avec un budget de `META_DETAIL_PROVIDER_TIMEOUT_S` secondes (4 s par défaut). Un fournisseur lent ou en panne est simplement absent de la réponse (ses notes/synopsis manquent) au lieu de bloquer l'écran. **Jikan (MyAnimeList)** est **désactivé par défaut** (`META_JIKAN_ENABLED=false`, retourne `503` sur `/proxy/jikan/{malId}` et n'est pas interrogé par `/detail` — AniList couvre déjà les animes sans latence). Un second appel (cache chaud) complète généralement la fiche.

**Garde anime** : si la fiche TMDb récupérée a des genres sans « Animation »/« Anime », les IDs MAL/AniList/Kitsu/AniDB déduits de l'anime-offline-database sont retirés et Jikan/AniList ne sont pas appelés (les IDs envoyés explicitement par le client sont conservés).

---

## 5. Autres endpoints utiles

### `GET /api/meta/episodes/{imdbId}`
Renvoie les épisodes connus dans `imdb_episodes`. Le dump IMDb des épisodes n'est importé que si `META_IMDB_INCLUDE_EPISODES=true` (défaut `false` : la source `imdb_episodes` apparaît alors en `state: "disabled"` dans `/api/meta/status` et la liste est vide) :
```json
{
  "imdbId": "tt0903747",
  "episodes": [
    {
      "imdbId": "tt0959621",
      "seasonNumber": 1,
      "episodeNumber": 1,
      "title": "Pilot",
      "rating": 9.0,
      "votes": 45000
    }
  ]
}
```

### `GET /api/meta/status`
Permet de vérifier la fraîcheur des bases locales (utile dans l'écran Diagnostics / Settings de l'app) :
```json
{
  "enabled": true,
  "sources": [
    { "source": "imdb_basics", "state": "idle", "lastUpdatedAt": 1796548000000, "fileDate": "2026-12-06", "rowCount": 2150000, "error": null },
    { "source": "imdb_ratings", "state": "idle", "lastUpdatedAt": 1796548100000, "fileDate": "2026-12-06", "rowCount": 1480000, "error": null },
    { "source": "imdb_episodes", "state": "idle", "lastUpdatedAt": 1796548200000, "fileDate": "2026-12-06", "rowCount": 8500000, "error": null },
    { "source": "imdb_akas", "state": "idle", "lastUpdatedAt": 1796548300000, "fileDate": "2026-12-06", "rowCount": 4200000, "error": null },
    { "source": "tmdb_movies", "state": "idle", "lastUpdatedAt": 1796548400000, "fileDate": "2026-12-06", "rowCount": 980000, "error": null },
    { "source": "tmdb_tv", "state": "idle", "lastUpdatedAt": 1796548450000, "fileDate": "2026-12-06", "rowCount": 190000, "error": null },
    { "source": "tmdb_details", "state": "idle", "lastUpdatedAt": 1796548500000, "fileDate": "2026-12-06", "rowCount": 12400, "error": null },
    { "source": "anime_offline", "state": "idle", "lastUpdatedAt": 1796548600000, "fileDate": "2026-12-06", "rowCount": 38000, "error": null },
    { "source": "tvmaze", "state": "idle", "lastUpdatedAt": 1796548700000, "fileDate": "2026-12-06", "rowCount": 80000, "error": null }
  ]
}
```

### Proxies directs avec cache
- `GET /api/meta/proxy/omdb?imdbId=tt0133093` (ou `?title=...&year=...`)
- `GET /api/meta/proxy/tvdb/{movie|show}/{tvdbId}`
- `GET /api/meta/proxy/fanart/{movie|show}/{tmdbOrTvdbId}`
- `GET /api/meta/proxy/tvmaze/{tvmazeId}`
- `GET /api/meta/proxy/jikan/{malId}`
- `GET /api/meta/proxy/anilist/{anilistId}`

---

## 6. Stratégie recommandée pour PlexHubTV

1. **Mode Play (sans Backend configuré)** : garder le flux TMDb/OMDb direct actuel intact (`AI_BACKEND_URL` vide → fallback transparent).
2. **À l'ajout / synchro d'une source** : appeler `POST /api/meta/lookup` par lots de 250–500 titres pour remplir `imdbId`, `tmdbId`, `isAdult`, `certFr`/`certUs`, `rating` et `malId`/`anilistId`.
3. **À l'ouverture d'une fiche média** : si `AI_BACKEND_URL` est configuré, appeler `GET /api/meta/detail` (ou `POST /api/meta/resolve`) pour récupérer toutes les notes (`ratings.*`), le synopsis consolidé (`overview`) et les artworks (`posterUrl`, `backdropUrl`, `logoUrl`).
