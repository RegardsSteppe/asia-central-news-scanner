from __future__ import annotations

import argparse
import os
import csv
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

try:
    from stop_words import get_stop_words
except ImportError:  # pragma: no cover - library not installed
    get_stop_words = None

import archive
from sources import SOURCES, PROFILE_GROUPS
from scoring import classify_article
from categorisation import agreger_categorisations, categoriser
from regles_editoriales import est_pertinent
from html_template import create_web_page
from synthesis import generate_synthesis

from text_utils import (
    article_date_timestamp,
    clean_title,
    parse_date,
    strip_boilerplate,
    strip_related_blocks,
)

from http_utils import fetch_url

from article_ingestion import (
    CACHE_TTL,
    HEADERS,
    REQUEST_TIMEOUT,
    build_article,
    diagnose_source_content,
    extract_body,
    extract_links_from_html,
    parse_rss,
)


# ============================================================
# CONFIGURATION
# ============================================================

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"

MEMORY_FILE = DATA_DIR / "memory.json"
OUTPUT_FILE = BASE_DIR / "index.html"
CSV_OUTPUT_FILE = BASE_DIR / "articles.csv"

# Budget d'articles enrichis (corps téléchargé) par run, en plus des
# créneaux prioritaires par source.
#
# Était 80. Le corps est la seule source d'information descriptive
# sérieuse (mesuré le 2026-09-14 : sans lui, 73% des articles qui
# portent un "traitement" ressortent vides), et le job n'a pas de
# timeout-minutes, donc 6 h par défaut sur GitHub Actions — le scan
# quotidien en consomme une fraction. Le facteur limitant est le
# réseau, pas le calcul : ENRICH_WORKERS téléchargements en parallèle.
ENRICH_LIMIT = max(
    0,
    int(os.getenv("SCANNER_ENRICH_LIMIT", "600")),
)

# Sources sur ces profils sont le cœur éditorial du projet (droits
# humains, liberté de la presse, investigation, médias internationaux
# indépendants dédiés à la région comme Al Jazeera/AP par pays) : on
# leur garantit des créneaux d'enrichissement dédiés par SOURCE,
# indépendants du classement par score-titre général. Sans ça, un
# article régional précis (ex : une condamnation nommément visée, ou
# une page Al Jazeera par pays qui ne produit que quelques articles/
# run) peut se faire noyer — soit par le volume d'une source
# généraliste hors de ce groupe, soit même par une AUTRE source de ce
# même groupe (ex : HRW déverse des centaines d'articles/run via son
# contournement Google News et écraserait un pool partagé) — et ne
# jamais recevoir son corps complet, donc rester sans date/plafonné à
# un score titre-seul pour toujours. La garantie est donc par source,
# pas par un pool commun au groupe.
PRIORITY_ENRICH_PROFILES = {
    "human_rights",
    "press_freedom",
    "investigative",
    "international_independent",
}
ENRICH_PER_SOURCE_LIMIT = max(
    0,
    int(os.getenv("SCANNER_ENRICH_PER_SOURCE_LIMIT", "15")),
)
VOCABULARY_LIMIT = 300
FETCH_WORKERS = max(
    1,
    int(os.getenv("SCANNER_FETCH_WORKERS", "6")),
)
ENRICH_WORKERS = max(
    1,
    int(os.getenv("SCANNER_ENRICH_WORKERS", "10")),
)
SKIP_PREVIOUSLY_SEEN = os.getenv(
    "SCANNER_SKIP_PREVIOUSLY_SEEN",
    "1",
).strip().lower() not in {"0", "false", "no"}
MAX_PERSISTED_SEEN_KEYS = max(
    100,
    int(os.getenv("SCANNER_MAX_PERSISTED_SEEN_KEYS", "5000")),
)

# Nom de source -> catégorie d'affichage (voir PROFILE_GROUPS dans
# sources.py). Sert uniquement à regrouper la table d'audit dans le
# HTML — n'influence jamais le scoring.
SOURCE_NAME_TO_GROUP = {
    source["name"]: PROFILE_GROUPS.get(source["profile"], "Autres")
    for source in SOURCES
}

# Rang des niveaux pour le tri final (A d'abord, E en dernier). Sert
# uniquement à ordonner l'affichage — le niveau lui-même vient de
# scoring.py et ne dépend que de la pertinence sémantique.
# F (pages de rubrique, voir scoring.decide_level) passe sous E :
# ce ne sont pas des articles faibles, ce ne sont pas des articles.
LEVEL_RANK = {"A": 5, "B": 4, "C": 3, "D": 2, "E": 1, "F": 0}


def final_sort_key(article: dict[str, Any]) -> tuple:
    """
    Clé de tri (utilisée avec reverse=True) : niveau (A > B > C > D > E)
    puis, à l'intérieur d'un même niveau, date décroissante — jamais le
    score brut. Le score/niveau mesure la pertinence sémantique (voir
    scoring.py) ; une fois qu'un article a atteint un niveau donné,
    c'est sa fraîcheur qui doit décider de son rang d'affichage, pas un
    écart de quelques points de score. Ça évite qu'un vieux rapport
    très pertinent (ex. republié via Google News) ne s'affiche devant
    un article frais équivalent au sein de la même section. Décidé
    avec l'utilisateur le 2026-09-11.
    """
    return (
        bool(article.get("relevant")),
        LEVEL_RANK.get(article.get("level", "E"), 0),
        article_date_timestamp(article),
    )

# Durée pendant laquelle une source scannée avec succès n'est pas
# re-scannée (mémoire par source, persistée dans memory.json). 2h par défaut.
SOURCE_MIN_INTERVAL_SECONDS = max(
    0,
    int(os.getenv("SCANNER_SOURCE_MIN_INTERVAL", str(2 * 3600))),
)

# Nombre maximal d'articles conservés par source dans le cache mémoire
# (pour ne pas faire grossir memory.json indéfiniment).
MAX_CACHED_ARTICLES_PER_SOURCE = max(
    10,
    int(os.getenv("SCANNER_MAX_CACHED_ARTICLES_PER_SOURCE", "250")),
)

# Cache du corps déjà extrait, par URL (memory["body_cache"]) : un
# article qui reste visible dans un flux plusieurs runs de suite (très
# fréquent) n'a pas besoin d'être retéléchargé et reparsé chaque fois —
# son contenu publié ne change quasiment jamais. Contrairement au
# cache HTTP de http_utils.py (http_cache.json, jamais persisté entre
# les runs GitHub Actions car gitignored — un cache mort en pratique),
# celui-ci vit dans memory.json, qui est bien recommité après chaque
# run. Tronqué et borné en nombre d'entrées pour ne pas faire exploser
# la taille du fichier. Décidé avec l'utilisateur le 2026-09-11 après
# avoir constaté que l'essentiel du temps de run restant (après le fix
# de perf sur le scoring) est maintenant du réseau (enrichment).
BODY_CACHE_TTL_SECONDS = max(
    0,
    int(os.getenv("SCANNER_BODY_CACHE_TTL", str(48 * 3600))),
)
BODY_CACHE_MAX_ENTRIES = max(
    0,
    int(os.getenv("SCANNER_BODY_CACHE_MAX_ENTRIES", "500")),
)
BODY_CACHE_MAX_CHARS = 8000

# Small, hand-picked list kept as a safety net in case the "stop-words"
# library is not installed or fails to load its corpus for some reason.
_FALLBACK_STOPWORDS = {
    "the",
    "and",
    "for",
    "with",
    "from",
    "that",
    "this",
    "are",
    "has",
    "have",
    "into",
    "about",
    "after",
    "before",
    "their",
    "they",
    "will",
    "you",
    "your",
    "how",
    "why",
    "what",
    "who",
    "что",
    "как",
    "для",
    "это",
    "после",
    "перед",
    "из",
    "в",
    "на",
    "и",
    "с",
    "по",
    "не",
    "к",
    "о",
    "les",
    "des",
    "une",
    "un",
    "le",
    "la",
    "du",
    "de",
    "et",
    "que",
    "qui",
    "pour",
    "dans",
    "sur",
    "avec",
    "pas",
    "plus",
    "son",
    "sa",
    "ses",
    "par",
    "au",
    "aux",
    "ce",
    "cette",
    "ces",
}

# Terms specific to this project's news-title vocabulary that generic
# stopword corpora don't cover.
_EXTRA_STOPWORDS = {
    "new",
    "central",
    "asia",
    "utc",

    # Mois russes : très fréquents dans les titres ("15 сентября"...)
    # mais sans aucun signal thématique.
    "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",

    # Farsi : quelques mots-outils/verbes fréquents absents du corpus
    # "persian" de la librairie stop-words (variantes d'écriture de
    # میشود/است, ou verbes auxiliaires très courants).
    "می‌شود", "میشود", "شود", "می‌کند", "کرد", "کند", "بود", "ادعای",
}


def _load_stopwords() -> set[str]:
    words: set[str] = set(_FALLBACK_STOPWORDS)

    if get_stop_words is not None:
        for language in ("en", "ru", "fa", "fr"):
            try:
                words |= set(get_stop_words(language))
            except Exception:
                continue

    return words | _EXTRA_STOPWORDS


STOPWORDS = _load_stopwords()


# ============================================================
# DÉDUPLICATION
# ============================================================

def canonical_article_key(
    article: dict[str, Any],
) -> str:

    url = article.get("url", "")

    if url:
        parsed = urlparse(url)

        key = (
            parsed.netloc.lower()
            + parsed.path.rstrip("/").lower()
        )

        # La query string est conservée (après nettoyage des paramètres
        # de tracking par normalize_url en amont) : certains sites
        # identifient l'article uniquement via un paramètre (?id=123),
        # et l'ignorer ferait passer des articles différents pour des
        # doublons.
        if parsed.query:
            key += "?" + parsed.query

        return key

    title = clean_title(
        article.get("title", "")
    ).lower()

    title = re.sub(
        r"[^\w\s]",
        " ",
        title,
    )

    title = re.sub(
        r"\s+",
        " ",
        title,
    )

    return title.strip()


def deduplicate(
    articles: list[dict[str, Any]],
) -> list[dict[str, Any]]:

    result = []
    seen = set()

    for article in articles:
        key = canonical_article_key(article)

        if not key:
            continue

        if key in seen:
            continue

        seen.add(key)
        result.append(article)

    return result


# ============================================================
# VOCABULAIRE DES TITRES
# ============================================================

def build_title_vocabulary(
    articles: list[dict[str, Any]],
    limit: int = VOCABULARY_LIMIT,
) -> list[dict[str, Any]]:

    counts: dict[str, int] = {}

    for article in articles:
        title = clean_title(
            article.get("title", "")
        ).lower()

        words = re.findall(
            r"[^\W\d_][\w'-]{2,}",
            title,
            flags=re.UNICODE,
        )

        for word in words:
            word = word.strip("-'")

            if not word:
                continue

            if word in STOPWORDS:
                continue

            counts[word] = (
                counts.get(word, 0) + 1
            )

    vocabulary = [
        {
            "word": word,
            "count": count,
        }
        for word, count in counts.items()
    ]

    vocabulary.sort(
        key=lambda item: (
            -item["count"],
            item["word"],
        )
    )

    return vocabulary[:limit]


# ============================================================
# MÉMOIRE OPTIONNELLE
# ============================================================

def safe_load_memory() -> dict[str, Any]:
    if not MEMORY_FILE.exists():
        return {}

    try:
        with MEMORY_FILE.open(
            "r",
            encoding="utf-8",
        ) as handle:
            data = json.load(handle)

        if isinstance(data, dict):
            return data

    except Exception as exc:
        # memory.json illisible = on repart d'une mémoire vide, ce qui
        # est récupérable. Mais le signaler : sans ce message, une
        # corruption se traduit juste par un scan anormalement lent et
        # un corpus qui repart de zéro, sans cause visible.
        print(f"WARNING | MEMORY | illisible, mémoire vide: {type(exc).__name__}: {exc}")

    return {}


def safe_save_memory(
    memory: dict[str, Any],
) -> None:

    try:
        MEMORY_FILE.parent.mkdir(parents=True, exist_ok=True)
        with MEMORY_FILE.open(
            "w",
            encoding="utf-8",
        ) as handle:
            json.dump(
                memory,
                handle,
                ensure_ascii=False,
                indent=2,
            )

    except Exception as exc:
        # Non fatal (le scan du jour est déjà publié), mais jamais
        # silencieux : sans mémoire sauvegardée, le cache par source et
        # la taille de corpus de référence sont perdus au run suivant.
        print(f"WARNING | MEMORY | sauvegarde échouée: {type(exc).__name__}: {exc}")


def show_memory() -> dict[str, Any]:
    memory = safe_load_memory()

    if not memory:
        print(
            "MEMORY | vide — ignorée"
        )
    else:
        print(
            f"MEMORY | {len(memory)} éléments"
        )

    return memory


def load_seen_keys(memory: dict[str, Any]) -> set[str]:
    seen = memory.get("seen_article_keys", [])
    if not isinstance(seen, list):
        return set()
    return {
        key
        for key in seen
        if isinstance(key, str) and key
    }


def update_seen_keys(
    memory: dict[str, Any],
    seen_keys: set[str],
) -> None:
    """Met à jour memory['seen_article_keys'] en mémoire (pas d'I/O)."""
    existing = memory.get("seen_article_keys", [])
    if not isinstance(existing, list):
        existing = []

    ordered = [
        key
        for key in existing
        if isinstance(key, str) and key
    ]
    ordered.extend(sorted(seen_keys))
    deduped = list(dict.fromkeys(ordered))
    memory["seen_article_keys"] = deduped[-MAX_PERSISTED_SEEN_KEYS:]


# ============================================================
# MÉMOIRE PAR SOURCE (éviter de re-scanner une source trop souvent)
# ============================================================

def _serialize_cached_article(
    article: dict[str, Any],
) -> dict[str, Any]:
    """Version compacte et JSON-sérialisable d'un article, pour le cache
    par source. On ne garde jamais le corps complet (trop volumineux)."""
    date = article.get("date")
    return {
        "source": article.get("source", ""),
        "source_label": article.get("source_label", ""),
        "title": article.get("title", ""),
        "summary": article.get("summary", ""),
        "url": article.get("url", ""),
        "date": date.isoformat() if hasattr(date, "isoformat") else date,
    }


def _deserialize_cached_article(
    cached: dict[str, Any],
) -> dict[str, Any]:
    article = dict(cached)
    article["date"] = parse_date(article.get("date"))
    article["body"] = ""
    return article


def load_source_cache(
    memory: dict[str, Any],
) -> dict[str, dict[str, Any]]:
    sources = memory.get("sources")
    return sources if isinstance(sources, dict) else {}


def get_fresh_cached_articles(
    source_cache: dict[str, dict[str, Any]],
    name: str,
    now: float,
) -> list[dict[str, Any]] | None:
    """
    Retourne les articles en cache pour une source si elle a été
    scannée avec succès il y a moins de SOURCE_MIN_INTERVAL_SECONDS,
    sinon None (il faut re-scanner).
    """
    entry = source_cache.get(name)
    if not isinstance(entry, dict) or not entry.get("ok"):
        return None

    scanned_at = parse_date(entry.get("last_scanned_at"))
    if not scanned_at:
        return None

    if now - scanned_at.timestamp() >= SOURCE_MIN_INTERVAL_SECONDS:
        return None

    cached_articles = entry.get("articles", [])
    if not isinstance(cached_articles, list):
        return []

    return [
        _deserialize_cached_article(item)
        for item in cached_articles
        if isinstance(item, dict)
    ]


def update_source_cache(
    memory: dict[str, Any],
    name: str,
    ok: bool,
    articles: list[dict[str, Any]],
) -> None:
    sources = memory.get("sources")
    if not isinstance(sources, dict):
        sources = {}
        memory["sources"] = sources

    sources[name] = {
        "last_scanned_at": datetime.now(timezone.utc).isoformat(),
        "ok": ok,
        "articles": [
            _serialize_cached_article(article)
            for article in articles[:MAX_CACHED_ARTICLES_PER_SOURCE]
        ],
    }


# ============================================================
# CACHE DES CORPS ENRICHIS (éviter de re-télécharger un article déjà vu)
# ============================================================

def load_body_cache(memory: dict[str, Any]) -> dict[str, dict[str, Any]]:
    cache = memory.get("body_cache")
    return cache if isinstance(cache, dict) else {}


def get_cached_body(
    body_cache: dict[str, dict[str, Any]],
    url: str,
    now: float,
) -> tuple[str, Any] | None:
    """
    Retourne (body, date) si un corps déjà extrait est en cache pour
    cette URL et pas encore périmé (BODY_CACHE_TTL_SECONDS), sinon
    None (il faut le (re)télécharger).
    """
    entry = body_cache.get(url)
    if not isinstance(entry, dict):
        return None

    fetched_at = parse_date(entry.get("fetched_at"))
    if not fetched_at:
        return None

    if now - fetched_at.timestamp() >= BODY_CACHE_TTL_SECONDS:
        return None

    body = entry.get("body")
    if not isinstance(body, str) or not body:
        return None

    return body, parse_date(entry.get("date"))


def update_body_cache(
    memory: dict[str, Any],
    entries: dict[str, tuple[str, Any]],
) -> None:
    """
    Ajoute/rafraîchit en mémoire les corps nouvellement téléchargés
    (pas d'I/O ici). Borné à BODY_CACHE_MAX_ENTRIES : au-delà, les
    entrées les plus anciennes (par date de récupération) sont
    écartées plutôt que de laisser memory.json grossir sans limite.
    """
    cache = memory.get("body_cache")
    if not isinstance(cache, dict):
        cache = {}
        memory["body_cache"] = cache

    now_iso = datetime.now(timezone.utc).isoformat()

    for url, (body, date) in entries.items():
        if not url or not body:
            continue

        cache[url] = {
            "body": body[:BODY_CACHE_MAX_CHARS],
            "date": date.isoformat() if hasattr(date, "isoformat") else date,
            "fetched_at": now_iso,
        }

    if len(cache) > BODY_CACHE_MAX_ENTRIES:
        ordered = sorted(
            cache.items(),
            key=lambda item: item[1].get("fetched_at", ""),
            reverse=True,
        )
        memory["body_cache"] = dict(ordered[:BODY_CACHE_MAX_ENTRIES])


def compute_seen_keys(
    memory: dict[str, Any],
    force_refresh: bool,
) -> set[str]:
    """
    Détermine les clés d'articles à traiter comme "déjà vues" pour ce
    run. force_refresh (--scan) signifie repartir de zéro : le filtre
    seen_article_keys est alors désactivé, sinon un "re-scan forcé"
    continuerait à écarter silencieusement tout ce qui a déjà été
    traité lors d'un run précédent.
    """
    if not SKIP_PREVIOUSLY_SEEN or force_refresh:
        return set()
    return load_seen_keys(memory)


def timed_call(label: str, func: Any, *args: Any, **kwargs: Any) -> Any:
    started = time.perf_counter()
    result = func(*args, **kwargs)
    elapsed = time.perf_counter() - started
    print(f"PERF | {label} | {elapsed:.2f}s")
    return result


def _apply_categorisation(article: dict[str, Any]) -> None:
    """
    Calcule categorisation.py/regles_editoriales.py en plus de
    classify_article() (scoring.py) — un signal indépendant, purement
    informationnel pour l'instant : aucune constante de
    regles_editoriales.py n'est encore configurée (tout est à None,
    voir ce module), donc categorisation_pertinent vaut toujours True
    aujourd'hui. N'affecte jamais score/level/theme/relevant, qui
    restent entièrement décidés par classify_article().
    """
    categorisation = categoriser(article)
    pertinent, reason = est_pertinent(categorisation)
    article["categorisation"] = categorisation
    article["categorisation_pertinent"] = pertinent
    article["categorisation_reason"] = reason


# ============================================================
# ENRICHISSEMENT
# ============================================================

def enrich_articles(
    articles: list[dict[str, Any]],
    force_refresh: bool = False,
    memory: dict[str, Any] | None = None,
    corps_archives: dict[str, str] | None = None,
) -> None:
    """
    Donne son corps complet à un maximum d'articles : depuis l'archive
    quand il y est déjà, par téléchargement sinon.

    `corps_archives` associe une clé d'archive au corps qui y est
    stocké. Il sert deux fois, et les deux comptent.

    D'abord il REND ce corps à l'article, qui est alors rescoré et
    recatégorisé avec. Sans ça, un article encore affiché par sa source
    repartait sur titre + résumé alors que son texte dormait dans
    l'archive : merge_with_archive garde le scoring frais des articles
    vus aujourd'hui, donc ce scoring appauvri écrasait ce que
    l'archive savait. Le défaut restait invisible tant que l'archive
    n'avait que 167 corps ; il aurait dégradé presque tout le site dès
    le premier remplissage en masse (fetch_all_bodies.py --archive).

    Ensuite il les ÉCARTE du budget de téléchargement. La sélection par
    score reconduisait sinon les mêmes têtes de classement d'un run à
    l'autre — servies par le cache, donc gratuites mais inutiles —
    pendant que le reste du corpus n'était jamais couvert. C'est
    pourquoi 167 articles sur 7795 avaient un corps.
    """
    corps_archives = corps_archives or {}

    candidats = []
    servis_par_archive = 0

    for article in articles:
        corps = corps_archives.get(canonical_article_key(article))

        if not corps:
            candidats.append(article)
            continue

        article["body"] = corps
        classify_article(article)
        _apply_categorisation(article)
        servis_par_archive += 1

    if servis_par_archive:
        print(
            f"ENRICH | {servis_par_archive} articles notés et catégorisés "
            f"avec leur corps archivé (aucun téléchargement)"
        )

    ranked = sorted(
        candidats,
        key=lambda article: (
            article.get("score", 0),
            article_date_timestamp(article),
        ),
        reverse=True,
    )

    source_by_name = {
        source.get("name"): source
        for source in SOURCES
    }

    # Créneaux garantis, PAR SOURCE, pour les profils prioritaires (voir
    # PRIORITY_ENRICH_PROFILES) : une garantie par groupe de profil ne
    # suffit pas, une source à fort volume (ex : HRW via son
    # contournement Google News) pourrait à elle seule remplir un pool
    # partagé et écraser des sources sœurs plus modestes (Al Jazeera
    # par pays, HRF...). Chaque source garde donc ses propres créneaux.
    priority_by_source: dict[str, list[dict[str, Any]]] = {}
    for article in ranked:  # déjà restreint aux candidats sans corps
        profile = source_by_name.get(article.get("source"), {}).get("profile")
        if profile not in PRIORITY_ENRICH_PROFILES:
            continue
        priority_by_source.setdefault(article.get("source"), []).append(article)

    priority_selected = [
        article
        for group in priority_by_source.values()
        for article in group[:ENRICH_PER_SOURCE_LIMIT]
    ]

    selected_ids = set()
    selected: list[dict[str, Any]] = []

    for article in priority_selected + ranked[:ENRICH_LIMIT]:
        if id(article) in selected_ids:
            continue
        selected_ids.add(id(article))
        selected.append(article)

    print(
        f"ENRICH | {len(selected)} articles avec body complet"
    )

    # Un article déjà enrichi dans un run récent (BODY_CACHE_TTL_SECONDS)
    # n'a pas besoin d'être retéléchargé : son corps est mis en cache
    # par URL dans memory.json (voir update_body_cache/get_cached_body).
    # --force-refresh ignore ce cache comme il ignore déjà le cache HTTP.
    body_cache = (
        load_body_cache(memory)
        if memory is not None and not force_refresh
        else {}
    )
    now = time.time()

    to_fetch: list[dict[str, Any]] = []
    cache_hits = 0

    for article in selected:
        cached = get_cached_body(body_cache, article.get("url", ""), now)
        if cached is None:
            to_fetch.append(article)
            continue

        cache_hits += 1
        body, published_date = cached
        article["body"] = body
        if not article.get("date") and published_date:
            article["date"] = published_date
        classify_article(article)
        _apply_categorisation(article)

    if cache_hits:
        print(
            f"ENRICH | {cache_hits}/{len(selected)} déjà en cache "
            f"(pas de retéléchargement)"
        )

    def _enrich_article(article: dict[str, Any]) -> tuple[str, Any]:
        return extract_body(
            article["url"],
            source_by_name.get(article.get("source"), {}),
            force_refresh=force_refresh,
            expected_title=article.get("title", ""),
        )

    newly_fetched: dict[str, tuple[str, Any]] = {}

    done = 0
    with ThreadPoolExecutor(
        max_workers=min(ENRICH_WORKERS, len(to_fetch) or 1)
    ) as executor:
        futures = {
            executor.submit(_enrich_article, article): article
            for article in to_fetch
        }

        for future in as_completed(futures):
            article = futures[future]
            try:
                body, published_date = future.result()
            except Exception as exc:
                print(
                    f"WARNING | {article.get('source')} | ENRICH ERROR | {exc}"
                )
                body, published_date = "", None

            # La date de l'article (page de listing / flux RSS) fait parfois
            # défaut : on la complète avec celle trouvée sur la page elle-même.
            if not article.get("date") and published_date:
                article["date"] = published_date

            if body:
                article["body"] = body
                url = article.get("url", "")
                if url:
                    newly_fetched[url] = (body, article.get("date"))

            classify_article(article)
            _apply_categorisation(article)

            done += 1
            if done % 10 == 0:
                print(
                    f"ENRICH | {done}/{len(to_fetch)}"
                )

    if memory is not None and newly_fetched:
        update_body_cache(memory, newly_fetched)


# ============================================================
# STATISTIQUES
# ============================================================

def build_stats(
    articles: list[dict[str, Any]],
    sources_successful: int = 0,
    sources_total: int = 0,
) -> dict[str, Any]:

    scores = [
        float(article.get("score", 0) or 0)
        for article in articles
    ]

    levels = {
        "A": 0,
        "B": 0,
        "C": 0,
        "D": 0,
        "E": 0,
        "F": 0,
    }

    relevant = 0

    for article in articles:
        level = article.get(
            "level",
            "E",
        )

        if level in levels:
            levels[level] += 1

        if article.get("relevant"):
            relevant += 1

    average = (
        sum(scores) / len(scores)
        if scores
        else 0
    )

    relevance_rate = (
        (relevant / len(articles)) * 100
        if articles
        else 0
    )

    return {
        "analyzed": len(articles),
        "retained": relevant,
        "avg_score": round(
            average,
            1,
        ),
        "level_a": levels["A"],
        "level_b": levels["B"],
        "level_c": levels["C"],
        "level_d": levels["D"],
        "level_e": levels["E"],
        "level_f": levels["F"],
        "sources_successful": sources_successful,
        "sources_total": sources_total,
        "relevance_rate": round(
            relevance_rate,
            1,
        ),
    }


# ============================================================
# AUDIT
# ============================================================

def build_audit(
    articles: list[dict[str, Any]],
) -> list[dict[str, Any]]:

    audit = []

    for article in articles:
        source = article.get(
            "source",
            "",
        )
        audit.append(
            {
                "title": article.get(
                    "title",
                    "",
                ),
                "source": source,
                "category": SOURCE_NAME_TO_GROUP.get(
                    source,
                    "Autres",
                ),
                "url": article.get(
                    "url",
                    "",
                ),
                "date": article.get(
                    "date",
                ),
                "theme": article.get(
                    "theme",
                    "",
                ),
                "score": article.get(
                    "score",
                    0,
                ),
                "level": article.get(
                    "level",
                    "E",
                ),
                "relevant": article.get(
                    "relevant",
                    False,
                ),
                "signals": article.get(
                    "signals",
                    {},
                ),
                "categorisation": article.get(
                    "categorisation",
                ),
                "categorisation_pertinent": article.get(
                    "categorisation_pertinent",
                ),
                "categorisation_reason": article.get(
                    "categorisation_reason",
                    "",
                ),
            }
        )

    return audit


def keywords_used(article: dict[str, Any]) -> list[str]:
    """Return the distinct keyword matches recorded by the scorer."""
    result: list[str] = []
    seen: set[str] = set()

    for value in (article.get("signals") or {}).values():
        if not isinstance(value, list):
            continue

        for keyword in value:
            if not isinstance(keyword, str) or keyword in seen:
                continue
            seen.add(keyword)
            result.append(keyword)

    return result


def build_csv_rows(
    articles: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Build flat rows containing article data and scoring details."""
    score_fields = (
        "geography_score",
        "target_score",
        "repression_score",
        "rights_score",
        "journalism_score",
        "geopolitical_score",
    )
    rows = []

    for article in articles:
        date = article.get("date")
        signals = article.get("signals") or {}
        source = article.get("source", "")
        row: dict[str, Any] = {
            "date": date.isoformat() if hasattr(date, "isoformat") else date or "",
            "source": source,
            "category": SOURCE_NAME_TO_GROUP.get(source, "Autres"),
            "title": article.get("title", ""),
            "url": article.get("url", ""),
            "summary": article.get("summary", ""),
            "score": article.get("score", 0),
            "level": article.get("level", "E"),
            "priority": article.get("priority", ""),
            "relevant": article.get("relevant", False),
            "theme": article.get("theme", ""),
            "keywords": "; ".join(keywords_used(article)),
            "reasons": "; ".join(article.get("reasons") or []),
        }
        row.update(
            {
                field: signals.get(field, 0)
                for field in score_fields
            }
        )

        # categorisation.py/regles_editoriales.py : signal indépendant
        # de scoring.py (voir _apply_categorisation) — n'affecte jamais
        # les colonnes ci-dessus. categorisation_pertinent vaut
        # toujours True tant qu'aucune constante de
        # regles_editoriales.py n'est configurée.
        categorisation = article.get("categorisation") or {}
        row.update({
            "categorisation_geo": ", ".join(categorisation.get("geo") or []),
            "categorisation_geo_role": categorisation.get("geo_role", ""),
            "categorisation_acteur": ", ".join(categorisation.get("acteur") or []),
            "categorisation_traitement": ", ".join(categorisation.get("traitement") or []),
            "categorisation_relation_acteur_traitement": categorisation.get(
                "relation_acteur_traitement", False
            ),
            "categorisation_type": categorisation.get("type", ""),
            "categorisation_age_jours": categorisation.get("age_jours"),
            "categorisation_source_specialisee": categorisation.get(
                "source_specialisee", False
            ),
            "categorisation_pertinent": article.get("categorisation_pertinent", False),
            "categorisation_reason": article.get("categorisation_reason", ""),
        })

        rows.append(row)

    return rows


def export_csv(articles: list[dict[str, Any]]) -> None:
    """Write the complete scan, including scores and matched keywords."""
    rows = build_csv_rows(articles)
    fieldnames = [
        "date",
        "source",
        "category",
        "title",
        "url",
        "summary",
        "score",
        "level",
        "priority",
        "relevant",
        "theme",
        "keywords",
        "reasons",
        "geography_score",
        "target_score",
        "repression_score",
        "rights_score",
        "journalism_score",
        "geopolitical_score",
        "categorisation_geo",
        "categorisation_geo_role",
        "categorisation_acteur",
        "categorisation_traitement",
        "categorisation_relation_acteur_traitement",
        "categorisation_type",
        "categorisation_age_jours",
        "categorisation_source_specialisee",
        "categorisation_pertinent",
        "categorisation_reason",
    ]

    with CSV_OUTPUT_FILE.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)

    print(f"CSV | {CSV_OUTPUT_FILE.name} créé | {len(rows)} articles")


# ============================================================
# SCAN
# ============================================================

def collect_articles(
    force_refresh: bool = False,
    seen_keys: set[str] | None = None,
    memory: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], int, int, int]:
    """
    Parcourt toutes les sources configurées, récupère leur contenu
    et en extrait les articles bruts (non dédupliqués, non scorés).

    Une source scannée avec succès il y a moins de
    SOURCE_MIN_INTERVAL_SECONDS n'est pas re-téléchargée : ses derniers
    articles connus (mémorisés dans memory.json) sont réutilisés tels quels.

    Retourne (articles, sources_successful, sources_total, skipped_previously_seen).
    """

    sources_total = len(SOURCES)
    preload_seen = seen_keys or set()
    source_cache = load_source_cache(memory) if memory is not None else {}
    now = time.time()

    def _fetch_and_parse(
        url: str,
        source: dict[str, Any],
        as_rss: bool,
    ) -> tuple[list[dict[str, Any]], float, float]:
        fetch_started = time.perf_counter()
        content = fetch_url(
            url,
            headers=HEADERS,
            request_timeout=REQUEST_TIMEOUT,
            cache_ttl=CACHE_TTL,
            force_refresh=force_refresh,
        )
        fetch_elapsed = time.perf_counter() - fetch_started
        diagnose_source_content(source, content, url)

        parse_started = time.perf_counter()
        if as_rss:
            articles = parse_rss(content, source, feed_url=url)
        else:
            articles = extract_links_from_html(content, url, source)
        parse_elapsed = time.perf_counter() - parse_started

        return articles, fetch_elapsed, parse_elapsed

    def _collect_one(
        source_index: int,
        source: dict[str, Any],
    ) -> dict[str, Any]:
        name = source.get(
            "name",
            "Unknown",
        )

        # Type "page" : les URLs à suivre sont listées dans sources.py
        # (champ "pages"), sans page de liste à télécharger. Seul moyen
        # de cibler une page précise d'un site dont les liens n'ont pas
        # de titre exploitable (Amandiers : « En savoir plus »).
        if str(source.get("type", "")).lower() == "page":
            pages = [
                page for page in (source.get("pages") or [])
                if page.get("url")
            ]
            return {
                "index": source_index,
                "name": name,
                "ok": bool(pages),
                "articles": [
                    build_article(
                        source=source,
                        title=page.get("title", ""),
                        summary="",
                        url=page["url"],
                        published=page.get("date"),
                    )
                    for page in pages
                ],
                "error": "" if pages else "aucune page listée",
                "fetch_time": 0.0,
                "parse_time": 0.0,
                "total_time": 0.0,
                "from_cache": False,
            }

        if not force_refresh:
            cached_articles = get_fresh_cached_articles(
                source_cache,
                name,
                now,
            )
            if cached_articles is not None:
                return {
                    "index": source_index,
                    "name": name,
                    "ok": True,
                    "articles": cached_articles,
                    "error": "",
                    "fetch_time": 0.0,
                    "parse_time": 0.0,
                    "total_time": 0.0,
                    "from_cache": True,
                }

        source_type = str(
            source.get(
                "type",
                "rss",
            )
        ).lower()
        is_rss = source_type in {"rss", "feed", "atom"}

        feeds = [feed for feed in (source.get("feeds") or []) if feed]
        primary_url = source.get("url", "")
        fallback_urls = [
            fallback for fallback in (source.get("fallbacks") or []) if fallback
        ]

        source_started = time.perf_counter()
        articles: list[dict[str, Any]] = []
        fetch_elapsed_total = 0.0
        parse_elapsed_total = 0.0
        errors: list[str] = []
        fetched_ok = 0

        if is_rss and feeds:
            # Une source RSS peut être répartie sur plusieurs flux
            # thématiques : on les agrège tous plutôt que de n'en
            # garder qu'un seul.
            for feed_url in feeds:
                try:
                    feed_articles, fetch_elapsed, parse_elapsed = _fetch_and_parse(
                        feed_url, source, as_rss=True
                    )
                    articles.extend(feed_articles)
                    fetch_elapsed_total += fetch_elapsed
                    parse_elapsed_total += parse_elapsed
                    fetched_ok += 1
                except Exception as exc:
                    errors.append(f"{feed_url}: {exc}")

            if fetched_ok == 0:
                # Tous les flux ont échoué : dernier recours sur l'URL
                # principale / les fallbacks, traités comme une page HTML.
                for candidate in ([primary_url] if primary_url else []) + fallback_urls:
                    try:
                        candidate_articles, fetch_elapsed, parse_elapsed = _fetch_and_parse(
                            candidate, source, as_rss=False
                        )
                        articles.extend(candidate_articles)
                        fetch_elapsed_total += fetch_elapsed
                        parse_elapsed_total += parse_elapsed
                        fetched_ok += 1
                        break
                    except Exception as exc:
                        errors.append(f"{candidate}: {exc}")
        else:
            candidates = ([primary_url] if primary_url else []) + fallback_urls

            if not candidates:
                return {
                    "index": source_index,
                    "name": name,
                    "ok": False,
                    "articles": [],
                    "error": "URL absente",
                    "fetch_time": 0.0,
                    "parse_time": 0.0,
                    "total_time": 0.0,
                    "from_cache": False,
                }

            for candidate in candidates:
                try:
                    candidate_articles, fetch_elapsed, parse_elapsed = _fetch_and_parse(
                        candidate, source, as_rss=is_rss
                    )
                    articles.extend(candidate_articles)
                    fetch_elapsed_total += fetch_elapsed
                    parse_elapsed_total += parse_elapsed
                    fetched_ok += 1
                    break
                except Exception as exc:
                    errors.append(f"{candidate}: {exc}")

        if fetched_ok == 0:
            return {
                "index": source_index,
                "name": name,
                "ok": False,
                "articles": [],
                "error": "; ".join(errors) or "erreur inconnue",
                "fetch_time": 0.0,
                "parse_time": 0.0,
                "total_time": 0.0,
                "from_cache": False,
            }

        return {
            "index": source_index,
            "name": name,
            "ok": True,
            "articles": articles,
            "error": "; ".join(errors),
            "fetch_time": fetch_elapsed_total,
            "parse_time": parse_elapsed_total,
            "total_time": time.perf_counter() - source_started,
            "from_cache": False,
        }

    results: list[dict[str, Any]] = []
    with ThreadPoolExecutor(
        max_workers=min(FETCH_WORKERS, sources_total or 1)
    ) as executor:
        futures = [
            executor.submit(_collect_one, index, source)
            for index, source in enumerate(SOURCES)
        ]

        for future in as_completed(futures):
            results.append(future.result())

    all_articles: list[dict[str, Any]] = []
    sources_successful = 0
    sources_from_cache = 0
    skipped_previously_seen = 0
    run_seen: set[str] = set()
    for result in sorted(results, key=lambda item: item["index"]):
        name = result["name"]
        from_cache = result.get("from_cache", False)

        if not result["ok"]:
            print(
                f"WARNING | {name} | ERROR | {result['error']}"
            )
            if memory is not None:
                update_source_cache(memory, name, ok=False, articles=[])
            continue

        if result["error"]:
            # Succès partiel (ex. certains flux RSS ont échoué) : on
            # continue avec ce qui a pu être récupéré, mais on le signale.
            print(
                f"WARNING | {name} | PARTIEL | {result['error']}"
            )

        sources_successful += 1
        if from_cache:
            sources_from_cache += 1

        articles = result["articles"]
        accepted = 0
        for article in articles:
            key = canonical_article_key(article)
            if not key:
                continue
            if key in run_seen:
                continue
            # Les articles servis depuis le cache par-source ne sont PAS
            # filtrés par seen_article_keys : ce cache existe pour éviter
            # de re-télécharger une source, pas pour l'exclure du rapport
            # du jour — sinon une source "fraîche" (< SOURCE_MIN_INTERVAL)
            # ne contribuerait jamais rien, puisque ses articles ont par
            # définition déjà été vus lors du scan qui a rempli le cache.
            if not from_cache and key in preload_seen:
                skipped_previously_seen += 1
                continue
            run_seen.add(key)
            all_articles.append(article)
            accepted += 1

        if not from_cache and memory is not None:
            update_source_cache(memory, name, ok=True, articles=articles)

        cache_note = " (cache, pas re-scannée)" if from_cache else ""
        print(
            f"SOURCE | {name} | {accepted}/{len(articles)} articles{cache_note} | "
            f"fetch={result['fetch_time']:.2f}s parse={result['parse_time']:.2f}s total={result['total_time']:.2f}s"
        )

    if sources_from_cache:
        print(
            f"CACHE | {sources_from_cache} source(s) non re-scannée(s) "
            f"(< {SOURCE_MIN_INTERVAL_SECONDS // 60} min)"
        )

    return all_articles, sources_successful, sources_total, skipped_previously_seen


def score_first_pass(
    articles: list[dict[str, Any]],
) -> None:
    """
    Premier passage de scoring sur titre + résumé uniquement
    (avant enrichissement du corps de l'article).
    """

    print(
        "SCORING | première passe title + summary"
    )

    for article in articles:
        article["body"] = ""
        classify_article(article)
        _apply_categorisation(article)


def export_html(
    articles: list[dict[str, Any]],
    audit: list[dict[str, Any]],
    stats: dict[str, Any],
    vocabulary: list[dict[str, Any]],
    synthesis: str = "",
) -> None:
    """
    Génère et écrit index.html. Toute erreur est journalisée puis
    relancée pour que le workflow GitHub ne masque pas le problème.
    """

    print(
        "HTML | génération de index.html"
    )

    # Agrégé sur l'AUDIT et non sur les articles retenus : le tableau
    # de bord des catégories décrit tout ce qui a été scanné, alors que
    # "articles" ne contient que les niveaux A/B/C. Le mesurer sur les
    # seuls retenus gonflerait chaque taux de couverture, puisqu'un
    # article est justement retenu parce qu'on a su le décrire.
    categorisations = [
        entry["categorisation"]
        for entry in audit
        if entry.get("categorisation")
    ]

    cat_stats = (
        agreger_categorisations(categorisations) if categorisations else None
    )

    try:
        html_output = create_web_page(
            articles=articles,
            audit=audit,
            stats=stats,
            title_words=vocabulary,
            synthesis=synthesis,
            cat_stats=cat_stats,
        )

        if not isinstance(
            html_output,
            str,
        ):
            raise TypeError(
                "create_web_page() n'a pas retourné une chaîne HTML"
            )

        OUTPUT_FILE.write_text(
            html_output,
            encoding="utf-8",
        )

        if OUTPUT_FILE.exists():
            size = OUTPUT_FILE.stat().st_size

            print(
                f"HTML | index.html créé | {size} octets"
            )
        else:
            print(
                "ERROR | index.html n'a pas été créé"
            )

    except Exception as exc:
        print(
            f"ERROR | HTML | {type(exc).__name__}: {exc}"
        )

        raise


class CorpusCollapseError(RuntimeError):
    """Le corpus du jour s'est effondré par rapport au run précédent."""


# Part minimale du corpus précédent en dessous de laquelle on refuse de
# publier. Le site est intégralement régénéré à chaque run : un run qui
# ne ramène qu'une fraction des articles écrase la version complète
# publiée la veille, sans rien signaler. Arrivé pour de vrai le
# 2026-09-13 (2086 articles publiés à la place de 6706, run "réussi",
# vert dans GitHub Actions, découvert parce que l'utilisateur a compté
# les articles sur le site).
CORPUS_COLLAPSE_RATIO = max(
    0.0,
    min(1.0, float(os.getenv("SCANNER_CORPUS_COLLAPSE_RATIO", "0.5"))),
)

# Échappatoire quand la chute est légitime et assumée (panne durable
# d'un gros fournisseur, coupe volontaire de sources...).
ALLOW_CORPUS_DROP = os.getenv(
    "SCANNER_ALLOW_CORPUS_DROP",
    "0",
).strip().lower() in {"1", "true", "yes"}


# Référence du garde-fou : le nombre d'articles COLLECTÉS au dernier run
# publié, avant fusion avec l'archive. L'ancienne clé "last_corpus_size"
# enregistrait la taille APRÈS fusion (16134 au run #182 du 2026-09-27,
# pour 6703 collectés) et la comparait à une collecte brute : seuil à
# 8067, inatteignable, onze scans planifiés bloqués du 28/09 au 08/10.
# Nouvelle clé plutôt que correction de valeur : l'ancienne est fausse
# et ignorée, le premier run après correctif repart sans référence.
CORPUS_SIZE_KEY = "last_collected_size"
_LEGACY_CORPUS_SIZE_KEY = "last_corpus_size"


def record_collected_size(memory: dict[str, Any], collected: int) -> None:
    """Enregistre la référence du garde-fou (à appeler après publication)."""
    memory[CORPUS_SIZE_KEY] = collected
    memory.pop(_LEGACY_CORPUS_SIZE_KEY, None)


def check_corpus_not_collapsed(
    count: int,
    memory: dict[str, Any],
) -> None:
    """
    Refuse de publier un corpus effondré, AVANT toute écriture de
    index.html/articles.csv.

    Ne se déclenche jamais au premier run (aucune référence), ni quand
    le corpus grandit. Contourné par SCANNER_ALLOW_CORPUS_DROP=1.
    """
    previous = memory.get(CORPUS_SIZE_KEY)

    if not isinstance(previous, int) or previous <= 0:
        return

    minimum = int(previous * CORPUS_COLLAPSE_RATIO)

    if count >= minimum:
        return

    message = (
        f"corpus effondré : {count} articles contre {previous} au run "
        f"précédent (seuil : {minimum}). Rien n'a été publié — le site "
        f"garde sa version complète."
    )

    if ALLOW_CORPUS_DROP:
        print(f"WARNING | {message} | ignoré (SCANNER_ALLOW_CORPUS_DROP=1)")
        return

    raise CorpusCollapseError(message)


def merge_with_archive(
    scanned_articles: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """
    Intègre le scan du jour dans l'archive et renvoie TOUT l'historique,
    prêt à publier.

    Les articles vus aujourd'hui gardent leur scoring frais (corps
    téléchargé compris) ; ceux que plus aucune source n'affiche sont
    rescorés depuis l'archive avec les règles du jour. Enrichir un
    mot-clé profite donc rétroactivement à tout l'historique, sans rien
    re-télécharger.

    Le scoring frais n'est jamais remplacé par un rescore d'archive :
    un article enrichi aujourd'hui ne doit pas perdre la profondeur
    qu'il vient d'obtenir si, pour une raison ou une autre, son entrée
    d'archive porte un corps plus court.
    """
    archive_entries = archive.load_archive()
    state = archive.load_state()

    scanned = [
        (canonical_article_key(article), article)
        for article in scanned_articles
    ]
    vus_maintenant = {key for key, _ in scanned if key}

    nouvelles = archive.merge_scanned(archive_entries, state, scanned)
    archive.append_entries(nouvelles)

    # Les corps téléchargés ce run pour des articles DÉJÀ archivés :
    # merge_scanned n'écrit que les nouveautés, donc sans cette étape
    # leur texte serait jeté et retéléchargé à chaque run (constaté le
    # 2026-09-14 : 914 corps récupérés, 18 conservés).
    #
    # C'est la seule opération qui réécrit l'archive en entier, d'où le
    # garde-fou : pas un seul corps ajouté, pas de réécriture, et le
    # coût git reste proportionnel aux nouveautés comme le reste du
    # temps.
    corps_ajoutes = archive.backfill_bodies(archive_entries, scanned)
    dates_ajoutees = archive.backfill_dates(archive_entries, scanned)

    # Rattrapage des corps archivés avant que l'extraction ne retire
    # les blocs "articles recommandés" : ils ne seront jamais
    # retéléchargés, donc sans cette passe ils resteraient pollués
    # indéfiniment. Idempotent, donc nul dès le run suivant.
    corps_nettoyes = archive.nettoyer_corps(archive_entries)

    # Même raisonnement pour les titres : un titre archivé n'est
    # jamais réécrit par un scan ultérieur (voir merge_scanned), donc
    # les 12 titres The Diplomat déjà pollués par une signature/chapô
    # collés resteraient faux pour toujours sans ce rattrapage.
    titres_nettoyes = archive.nettoyer_titres(archive_entries)

    if corps_ajoutes or dates_ajoutees or corps_nettoyes or titres_nettoyes:
        archive.rewrite_archive(archive_entries.values())

    print(
        f"ARCHIVE | {corps_ajoutes} corps et {dates_ajoutees} dates "
        f"ajoutés à des entrées existantes, {corps_nettoyes} corps et "
        f"{titres_nettoyes} titres nettoyés"
    )

    archive.save_state(state)

    scan_date = state.get("dernier_scan", "")
    for article in scanned_articles:
        article["derniere_vue"] = scan_date
        article["dernier_scan"] = scan_date

    historiques = []
    for article in archive.iter_articles(archive_entries, state):
        if article.get("archive_key") in vus_maintenant:
            continue
        article["date"] = parse_date(article.get("date"))
        classify_article(article)
        _apply_categorisation(article)
        historiques.append(article)

    print(
        f"ARCHIVE | {len(archive_entries)} articles au total | "
        f"{len(nouvelles)} nouveaux | "
        f"{len(historiques)} rescorés depuis l'historique"
    )

    return scanned_articles + historiques


def run_scan(
    force_refresh: bool = False,
) -> list[dict[str, Any]]:
    started_total = time.perf_counter()
    memory = show_memory()
    seen_keys = compute_seen_keys(memory, force_refresh)

    print(
        f"SOURCES | {len(SOURCES)} sources actives"
    )
    print(
        f"PERF | CONFIG | fetch_workers={FETCH_WORKERS} enrich_workers={ENRICH_WORKERS} timeout={REQUEST_TIMEOUT}s retries={os.getenv('SCANNER_HTTP_MAX_ATTEMPTS', '3')}"
    )

    all_articles, sources_successful, sources_total, skipped_previously_seen = timed_call(
        "fetch+parse",
        collect_articles,
        force_refresh=force_refresh,
        seen_keys=seen_keys,
        memory=memory,
    )

    print(
        f"COLLECT | {len(all_articles)} articles avant déduplication"
    )
    if skipped_previously_seen:
        print(
            f"DEDUP | {skipped_previously_seen} articles déjà traités ignorés"
        )

    all_articles = timed_call(
        "deduplicate",
        deduplicate,
        all_articles
    )

    print(
        f"COLLECT | {len(all_articles)} articles récupérés"
    )

    print(
        f"DEDUP | {len(all_articles)} articles uniques"
    )

    # Vérifié ici, avant tout travail coûteux et surtout avant la
    # moindre écriture de index.html/articles.csv.
    collected_count = len(all_articles)
    check_corpus_not_collapsed(collected_count, memory)

    # --------------------------------------------------------
    # Première passe : titre + résumé uniquement
    # --------------------------------------------------------

    timed_call(
        "score-first-pass",
        score_first_pass,
        all_articles,
    )

    # --------------------------------------------------------
    # Vocabulaire
    # --------------------------------------------------------

    vocabulary = timed_call(
        "vocabulary",
        build_title_vocabulary,
        all_articles,
    )

    print(
        f"VOCABULARY | {len(vocabulary)} mots de titres"
    )

    # --------------------------------------------------------
    # Deuxième passe : body sur les meilleurs
    # --------------------------------------------------------

    # Les corps DÉJÀ dans l'archive. Ils sont rendus aux articles du
    # scan avant notation (voir enrich_articles), et écartent ces
    # articles du budget réseau. Relu ici plutôt que passé depuis
    # merge_with_archive, qui ne tourne qu'après l'enrichissement.
    # Nettoyés à la lecture, pas seulement au rattrapage de fin de
    # run : celui-ci ne s'exécute qu'APRÈS le scoring, et sans ce
    # passage le premier run servirait encore des corps pollués aux
    # articles qu'il classe.
    corps_archives = {
        cle: strip_boilerplate(
            strip_related_blocks(entree["body"]), entree.get("source")
        )
        for cle, entree in archive.load_archive().items()
        if entree.get("body")
    }

    print(
        f"ENRICH | {len(corps_archives)} corps disponibles dans l'archive"
    )

    timed_call(
        "enrichment",
        enrich_articles,
        all_articles,
        force_refresh=force_refresh,
        memory=memory,
        corps_archives=corps_archives,
    )

    # --------------------------------------------------------
    # Archive : ajouter les nouveaux, ressortir l'historique
    # --------------------------------------------------------

    all_articles = timed_call(
        "archive",
        merge_with_archive,
        all_articles,
    )

    # --------------------------------------------------------
    # Tri final
    # --------------------------------------------------------

    timed_call(
        "sort-final",
        all_articles.sort,
        key=final_sort_key,
        reverse=True,
    )

    # --------------------------------------------------------
    # Stats
    # --------------------------------------------------------

    stats = timed_call(
        "build-stats",
        build_stats,
        all_articles,
        sources_successful=sources_successful,
        sources_total=sources_total,
    )

    audit = timed_call(
        "build-audit",
        build_audit,
        all_articles
    )

    print(
        "STATS | "
        f"analyzed={stats['analyzed']} | "
        f"retained={stats['retained']} | "
        f"avg={stats['avg_score']}/100"
    )

    print(
        "LEVELS | "
        f"A={stats['level_a']} "
        f"B={stats['level_b']} "
        f"C={stats['level_c']} "
        f"D={stats['level_d']} "
        f"E={stats['level_e']}"
    )

    # --------------------------------------------------------
    # Synthèse (LLM local, niveau A uniquement)
    # --------------------------------------------------------

    level_a_articles = [
        article
        for article in all_articles
        if article.get("level") == "A"
    ]

    synthesis_text = timed_call(
        "synthesis",
        generate_synthesis,
        level_a_articles,
    )

    print(
        "SYNTHESIS | "
        + (
            f"{len(synthesis_text)} caractères générés"
            if synthesis_text
            else "vide (aucun article A ou échec de génération)"
        )
    )

    # --------------------------------------------------------
    # Génération HTML
    # --------------------------------------------------------

    timed_call(
        "export-html",
        export_html,
        all_articles,
        audit,
        stats,
        vocabulary,
        synthesis_text,
    )
    timed_call(
        "export-csv",
        export_csv,
        all_articles,
    )

    if SKIP_PREVIOUSLY_SEEN:
        update_seen_keys(
            memory,
            {
                canonical_article_key(article)
                for article in all_articles
                if canonical_article_key(article)
            },
        )
        print("MEMORY | seen_article_keys mis à jour")

    # Enregistré seulement maintenant : une taille de référence ne vaut
    # que si le corpus correspondant a bien été publié. collected_count
    # et non len(all_articles), qui inclut désormais toute l'archive.
    record_collected_size(memory, collected_count)

    # Toujours persisté, y compris quand SKIP_PREVIOUSLY_SEEN est
    # désactivé : le cache par source (fraîcheur des sources) en dépend.
    safe_save_memory(memory)
    print("MEMORY | memory.json sauvegardée")

    print(
        f"PERF | total-runtime | {time.perf_counter() - started_total:.2f}s"
    )

    return all_articles


# ============================================================
# CLI
# ============================================================

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Central Asia News Scanner"
    )

    parser.add_argument(
        "--scan",
        action="store_true",
        help="Force une nouvelle récupération des sources.",
    )

    args = parser.parse_args()

    try:
        articles = run_scan(
            force_refresh=args.scan
        )

        selected = [
            article
            for article in articles
            if article.get("relevant")
        ]

        print(
            f"SCAN | terminé | "
            f"{len(selected)} articles sélectionnés"
        )

    except Exception as exc:
        print(
            f"SCAN | erreur fatale | "
            f"{type(exc).__name__}: {exc}"
        )

        raise


if __name__ == "__main__":
    main()
