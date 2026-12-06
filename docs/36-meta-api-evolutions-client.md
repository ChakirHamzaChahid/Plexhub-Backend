# 36 — Évolutions de `/api/meta/*` demandées par l'app FlexHubTV

> Rédigé le 2026-12-06 côté app. Spec de départ : `docs/35-client-meta-local-api.md`. Tous les changements sont additifs (champs optionnels, aucun retrait).

# PLAN B — Backend PlexHub (à transmettre)

## B.0 Contexte pour l'équipe backend

L'app Android TV FlexHubTV va consommer `/api/meta/lookup`, `/resolve`, `/detail` et `/status`. Elle le fera de trois façons :
1. **Passe en lot après chaque synchro** d'une source : `lookup` par paquets de 250 à 500 éléments, films et séries seulement.
2. **Scrapper** individuel et de masse : `resolve`, et `lookup` pour le pré-tri en masse.
3. **Fiche Détail et bouton « Actualiser »** : `resolve` et `detail`.

L'app applique des règles strictes. Elle n'écrase jamais un titre. Elle n'applique automatiquement un match que s'il est fiable. Elle ne relâche jamais une classification d'âge. Les changements ci-dessous servent à rendre ces règles fiables, puis à couvrir des cas que l'API ne couvre pas encore.

Fichiers concernés côté backend :
- `app/api/meta.py` (modèles Pydantic et routes)
- `app/services/meta_lookup_service.py`, `meta_consolidator_service.py`, `meta_sync_service.py`
- `app/config.py`, `app/models/database.py`, `app/utils/rate_limit.py`, `app/utils/metrics.py`
- `tests/test_meta_local.py`, `docs/35-client-meta-local-api.md`

Avant d'éditer, lire les pièges `.claude/skills/pitfalls/references/scrape-enrichment.md` et `api-auth.md` du dépôt backend.

**Ordre de livraison** : B1 → B2 → B5 → B6 → B4 → B3 → B7 → B8 à B12. **B1 et B2 sont attendus en premier** : l'app code sa règle de confiance dessus.

## B1 🔴 Score de confiance dans `/lookup` et `/resolve`

Problème : `matchMethod` ne suffit pas. Un `title_year` peut être juste ou faux, selon l'écart de titre et le type.

Contrat. Champs ajoutés à `MetaLookupItemOut`, et au bloc de match de la réponse `resolve` :
```python
confidence: Optional[float] = None      # 0.0–1.0, déterministe et documenté
yearDelta: Optional[int] = None         # |année demandée − année trouvée|, None si l'une manque
titleSimilarity: Optional[float] = None # 0.0–1.0 (titre normalisé, meilleur entre primaryTitle et akas)
typeMatched: Optional[bool] = None      # type demandé == type trouvé (None si non demandé)
candidatesCount: Optional[int] = None   # nb de candidats ex aequo avant départage (ambiguïté)
```

Barème indicatif, à documenter dans la doc 35 :
- `id` vaut 1.0.
- `title_year` avec le même type, `yearDelta` de 0 et une similarité ≥ 0,95 vaut ≥ 0,9.
- `aka_year` vaut −0,05.
- Chaque année d'écart coûte −0,15.
- Un type différent plafonne le score à 0,4.
- Si `candidatesCount` > 1, le score est plafonné à 0,6.

Tests :
- un match par id donne 1.0 ;
- un homonyme avec une année différente fait baisser le score ;
- un type inversé plafonne le score ;
- deux candidats ex aequo plafonnent le score à 0,6.

## B2 🔴 `/lookup` accepte plus d'identifiants et de titres

Problème : Jellyfin fournit souvent `tvdbId` seul, les animés fournissent `malId` ou `anilistId`, et Plex fournit le titre original. Aujourd'hui `MetaLookupItemIn` n'accepte que `imdbId`, `tmdbId`, `title`, `year` et `type`.

Contrat. Champs ajoutés à `MetaLookupItemIn`, tous optionnels :
```python
tvdbId: Optional[int] = Field(default=None, ge=1)
malId: Optional[int] = Field(default=None, ge=1)
anilistId: Optional[int] = Field(default=None, ge=1)
originalTitle: Optional[str] = Field(default=None, max_length=300)
altTitles: Optional[list[str]] = Field(default=None, max_length=10)  # chaque ≤ 300
```

Ordre de résolution : `imdbId` → `tmdbId` → `tvdbId` → `malId` → `anilistId`, ce qui donne `matchMethod="id"`. On passe ensuite à `title` + `year`, puis `originalTitle` + `year`, puis `altTitles` + `year` (`aka_year`), puis les variantes sans année. Un id inconnu ne doit pas faire échouer l'item : on retombe sur le titre. La limite de 500 éléments par requête ne change pas.

Tests :
- résolution par tvdbId seul ;
- résolution par malId seul ;
- `originalTitle` utilisé quand `title`, localisé, ne matche pas ;
- un id inexistant retombe sur le titre ;
- un item sans aucun champ exploitable renvoie `matched=false` sans 422 pour tout le lot.

## B5 🟠 Classification normalisée

Problème : `certification`, `certFr` et `certUs` sont des chaînes libres. L'app doit pouvoir les convertir de façon fiable vers sa garde Enfant (13+/16+).

Contrat :
- `certFr` prend une valeur **fermée** : `"TP"`, `"10"`, `"12"`, `"16"`, `"18"`, ou `None`. On mappe en entrée `U`, `Tous publics`, `0` vers `TP` et `-12` vers `12`. Une valeur non mappable devient `None` et la valeur brute part dans un nouveau champ `certFrRaw: Optional[str]`.
- `certUs` prend une valeur **fermée** : `G`, `PG`, `PG-13`, `R`, `NC-17`, `TV-Y`, `TV-Y7`, `TV-G`, `TV-PG`, `TV-14`, `TV-MA`, ou `None`, avec un champ `certUsRaw` sur le même principe.
- Nouveau champ `minAge: Optional[int]`, l'âge minimum consolidé, avec la règle de priorité `certFr` > `certUs` > `certification`, plus `isAdult=true` qui donne 18. La règle est documentée.
- La doc 35 dit de quel pays vient `certification` et dans quel ordre elle est choisie.

Tests :
- tableau de mapping avec un cas par valeur ;
- une valeur inconnue donne `None` avec `certFrRaw` rempli ;
- `isAdult` donne `minAge=18`.

## B6 🟠 Meilleure couverture de `tmdb_details`

Problème : environ 12,4k lignes seulement. `certFr` et `tmdbRating` sont donc rares au `lookup`, et la passe de l'app comble peu de classifications.

Proposition, au choix du backend :
- (a) au `lookup`, mettre en file d'attente en tâche de fond les `tmdbId` matchés sans `tmdb_details` ; la réponse reste immédiate et le prochain lookup est enrichi ;
- (b) précharger plus large lors de la synchro des dumps.

Le débit doit rester sous les quotas TMDb grâce au rate limit existant, et un compteur doit être ajouté dans `metrics.py`.

Contrat : aucun nouveau champ, sauf `detailsPending: Optional[bool]` dans `MetaLookupItemOut` pour dire « enrichissement en cours, réessayer plus tard ».

Tests :
- un lookup sur un tmdbId absent met une tâche en file sans ralentir la réponse ;
- un deuxième lookup après l'exécution de la tâche renvoie `certFr`.

## B4 🟠 `resolve` en lot

Problème : en scraping de masse (« Préparer et réviser »), l'app fait N appels `resolve`.

Contrat :
```
POST /api/meta/resolve/batch
body: { "items": [MetaResolveRequest sans refresh], max 50 }, "refresh": false }
200: { "results": [ { "index": int, "ok": bool, "error": Optional[str], "data": <même schéma que /resolve> } ] }
```
Les erreurs sont isolées par item : un échec ne fait pas échouer le lot. Le délai de 4 s par fournisseur s'applique en parallèle (borné, par exemple 8 en concurrence). Le rate limit compte 1 par item.

Tests :
- l'ordre des résultats est conservé ;
- un item invalide donne `ok=false` et les autres passent ;
- au-delà de 50 items, réponse 422.

## B3 🟠 Saisons et épisodes

Problème : le backend ne fournit ni affiches de saison ni synopsis d'épisode, et `/episodes` est vide par défaut. Sans clé TMDB, l'app ne peut pas actualiser une série complètement.

Contrat :
```
GET /api/meta/seasons/{imdbId}?tmdbId=&lang=fr
200: { "seasons": [ { "seasonNumber", "name", "overview", "posterUrl", "airDate", "episodeCount" } ] }
GET /api/meta/seasons/{imdbId}/{seasonNumber}?lang=fr
200: { "episodes": [ { "episodeNumber", "name", "overview", "stillUrl", "airDate", "runtime", "rating" } ] }
```
La source est TMDb tv seasons, avec cache serveur (TTL long). Si l'imdbId est inconnu, réponse 404. Si la fonctionnalité est coupée, réponse 503, que l'app traite comme un repli silencieux.

Tests :
- une série connue rend ses saisons triées ;
- une saison inexistante renvoie 404 ;
- un deuxième appel est servi depuis le cache.

## B7 🟠 Distribution structurée dans `/resolve` et `/detail`

Contrat. On ajoute, sans retirer les chaînes existantes :
```python
cast: Optional[list[{ name: str, character: Optional[str], tmdbPersonId: Optional[int], profileUrl: Optional[str], order: Optional[int] }]]  # max 30
crew: Optional[list[{ name: str, job: str, department: Optional[str], tmdbPersonId: Optional[int], profileUrl: Optional[str] }]]           # réalisateur, scénariste, créateur
```
Test : `cast` est trié par `order` ; les chaînes historiques sont inchangées.

## B8 🟢 `genres` en tableau

On ajoute `genreList: Optional[list[str]]` et on garde la chaîne actuelle.

## B9 🟢 Cache HTTP

Ajouter `ETag` et `Cache-Control: private, max-age=…` sur `/detail`, `/status` et `/seasons`, et répondre `304` à `If-None-Match`.

## B10 🟢 `/status` par fonctionnalité

On ajoute à `MetaStatusResponse` :
```python
features: Optional[dict[str, bool]] = None  # {"episodes", "seasons", "jikan", "omdbProxy", "resolveBatch", "detailsPrefetch"}
apiVersion: Optional[int] = None            # incrémenté à chaque ajout de contrat (ce plan : 2)
```
L'app s'en sert pour masquer ce qui est coupé et pour détecter B1 à B7 sans essayer à l'aveugle.

## B11 🟢 Bandes-annonces et collections

Dans `/resolve` et `/detail`, on ajoute :
- `trailers: Optional[list[{site, key, name, type, lang}]]`
- `collection: Optional[{tmdbId, name, posterUrl}]`

## B12 🟢 `resolve?wait=short`

Avec `wait=short`, `/resolve` répond tout de suite à partir du cache et des données locales, avec `partial: true` si des fournisseurs sont encore en cours, et complète le cache en tâche de fond. Le paramètre par défaut reste le comportement actuel.

## B.Z Definition of Done backend

- Les tests de chaque item sont dans `tests/test_meta_local.py`, et toute la suite est verte.
- La doc `docs/35-client-meta-local-api.md` est à jour (contrats, barème B1, mapping B5, `apiVersion`), avec un changelog en tête.
- Aucun champ existant n'est retiré ou renommé, et aucun code de réponse existant ne change.
- Les métriques `metrics.py` couvrent les nouveaux endpoints et la file B6.
- Une fois livré, l'équipe indique à l'app la valeur de `apiVersion` et les `features` actives.
