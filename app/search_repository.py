"""Lecture en seule lecture des annonces candidates dans Neon."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import re
from threading import Lock
from time import monotonic
from typing import Any

import psycopg
from psycopg.rows import dict_row

from app.config import Settings, get_settings
from app.database import DatabaseNotConfiguredError
from app.market_stats import publication_time
from app.search_engine import SearchCandidate
from app.text_features import extract_document_status, extract_proximity_details, extract_viability

_CANDIDATE_CACHE_TTL_SECONDS = 300.0
_candidate_cache: dict[
    tuple[str, int | None, int | None, int | None],
    tuple[float, tuple[SearchCandidate, ...]],
] = {}
_candidate_cache_lock = Lock()
_neighborhood_cache: dict[
    str, tuple[float, tuple[SearchCandidate, ...]]
] = {}


def clear_candidate_cache() -> None:
    """Vide le cache local des annonces, notamment après un rafraîchissement."""

    with _candidate_cache_lock:
        _candidate_cache.clear()
        _neighborhood_cache.clear()


def _candidate_cache_key(
    database_url: str,
    max_age_days: int | None,
    pool_limit: int | None,
    publication_days: int | None = None,
) -> tuple[str, int | None, int | None, int | None]:
    database_key = hashlib.sha256(database_url.encode("utf-8")).hexdigest()
    return database_key, max_age_days, pool_limit, publication_days




def _optional_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _optional_float(value: Any) -> float | None:
    if value is None:
        return None
    return float(value)


_PER_HECTARE_RE = re.compile(
    r"(?i)(?:/|par)\s*(?:hectare|ha)\b"
    r"|\bl['’]?(?:hectare|ha)\b"
    r"|\bprix\s+(?:de\s+|du\s+)?(?:l['’])?(?:hectare|ha)\b"
)
_PER_SQUARE_METRE_RE = re.compile(
    r"(?i)(?:/|par)\s*(?:m[²2]|metres?\s+carres?)\b"
)
_MINIMUM_HECTARES_RE = re.compile(
    r"(?i)(?:bloc\s+(?:minimum\s+)?de|lot\s+(?:minimum\s+)?de"
    r"|minimum(?:\s+de)?|a\s+partir\s+de|tranche\s+de)\s*"
    r"(\d+(?:[.,]\d+)?)\s*(?:hectares?|ha)\b"
)


def _effective_price_and_area(
    text: str,
    price_fcfa: float | None,
    area_m2: float | None,
) -> tuple[float | None, float | None, str | None]:
    """Convertit un tarif unitaire en ticket et surface réellement achetables."""

    if price_fcfa is None:
        return price_fcfa, area_m2, None

    if _PER_HECTARE_RE.search(text):
        minimum_match = _MINIMUM_HECTARES_RE.search(text)
        hectares = (
            float(minimum_match.group(1).replace(",", "."))
            if minimum_match
            else 1.0
        )
        purchasable_area = hectares * 10_000
        if area_m2 is not None:
            purchasable_area = min(area_m2, purchasable_area)
        return (
            price_fcfa * hectares,
            purchasable_area,
            (
                f"Prix calculé pour le lot minimum de {hectares:g} hectare(s)"
                if minimum_match
                else "Prix et superficie présentés pour 1 hectare"
            ),
        )

    if _PER_SQUARE_METRE_RE.search(text) and area_m2 is not None:
        return (
            price_fcfa * area_m2,
            area_m2,
            "Prix total calculé à partir du tarif au m²",
        )

    return price_fcfa, area_m2, None


def _candidate_from_row(
    row: dict[str, Any],
    *,
    now: datetime,
    preserve_raw_neighborhood: bool = False,
) -> SearchCandidate:
    """Construit un candidat depuis Neon et extrait les critères décrits dans le texte.

    Quartier, type, prix et superficie restent issus des colonnes structurées.
    Les équipements, proximités et documents sont aussi détectés dans l'annonce,
    car leurs formulations varient souvent d'un vendeur à l'autre.
    """
    text = (
        _optional_text(row.get("texte_nettoye"))
        or _optional_text(row.get("resume_court"))
        or ""
    )
    collected_at = row.get("premiere_collecte")
    if collected_at is not None and collected_at.tzinfo is None:
        collected_at = collected_at.replace(tzinfo=timezone.utc)
    age_days = (
        max(0.0, (now - collected_at).total_seconds() / 86_400)
        if collected_at is not None
        else None
    )

    raw_type = (
        _optional_text(row.get("type_bien_normalise"))
        or _optional_text(row.get("type_bien"))
    )
    property_type = raw_type.casefold() if raw_type else None

    return SearchCandidate(
        identifier=str(row["id"]),
        text=text,
        property_type=property_type,
        neighborhood=_optional_text(row.get("quartier_zone")),
        price_fcfa=_optional_float(row.get("prix_fcfa")),
        area_m2=_optional_float(row.get("superficie_m2")),
        proximity=extract_proximity_details(text),
        viability=extract_viability(text),
        document_status=(
            lambda status: None if status == "non_precise" else status
        )(extract_document_status(row.get("statut_document"), text)),
        age_days=age_days,
        url=_optional_text(row.get("url")),
        publication_label=_optional_text(row.get("date_publication")),
        collected_at=collected_at.isoformat() if collected_at else None,
        contact=_optional_text(row.get("contacts_whatsapp")),
        pricing_note=None,
        is_featured=bool(row.get("is_featured")),
        featured_priority=int(row.get("featured_priority") or 0),
    )


_ALLOWED_PROPERTY_TYPES = frozenset({"terrain", "parcelle", "maison"})
def _is_prepared_candidate(candidate: SearchCandidate) -> bool:
    """Applique les règles validées de la base finale avant le classement."""

    return (
        candidate.neighborhood is not None
        and candidate.property_type in _ALLOWED_PROPERTY_TYPES
        and not (
            candidate.price_fcfa is None
            and candidate.area_m2 is None
        )
    )



def load_market_candidates(
    settings: Settings | None = None,
    *,
    now: datetime | None = None,
    publication_days: int | None = 60,
) -> list[SearchCandidate]:
    """Charge les annonces pour les statistiques sans filtre géographique strict.

    La recherche utilisateur garde sa normalisation stricte. Les statistiques
    doivent en revanche refléter la base après les exclusions métier, sans
    supprimer une annonce uniquement parce que son quartier est une variante
    orthographique non encore normalisée.
    """

    current_settings = settings or get_settings()
    if current_settings.database_url is None:
        raise DatabaseNotConfiguredError(
            "DATABASE_URL n'est pas configurée dans l'environnement."
        )

    current_time = now or datetime.now(timezone.utc)
    database_url = current_settings.database_url.get_secret_value()

    with psycopg.connect(
        database_url,
        row_factory=dict_row,
    ) as connection:
        with connection.transaction():
            connection.execute("SET TRANSACTION READ ONLY")
            rows = connection.execute(
                """
                SELECT
                    id::text AS id,
                    url,
                    date_publication,
                    type_bien,
                    type_bien_normalise,
                    quartier_zone,
                    superficie_m2,
                    prix_fcfa,
                    resume_court,
                    texte_nettoye
                FROM public.annonces a
                WHERE COALESCE(
                      NULLIF(LOWER(TRIM(type_bien_normalise)), ''),
                      NULLIF(LOWER(TRIM(type_bien)), ''),
                      ''
                  ) IN ('terrain', 'parcelle', 'maison')
                  AND NOT (prix_fcfa IS NULL AND superficie_m2 IS NULL)
                """
            ).fetchall()

    start = (
        current_time - timedelta(days=publication_days)
        if publication_days is not None
        else None
    )
    candidates: list[SearchCandidate] = []
    for row in rows:
        published = publication_time(_optional_text(row.get("date_publication")))
        if published is None or published > current_time:
            continue
        if start is not None and published < start:
            continue

        raw_type = (
            _optional_text(row.get("type_bien_normalise"))
            or _optional_text(row.get("type_bien"))
        )
        property_type = raw_type.casefold() if raw_type else None
        if property_type not in _ALLOWED_PROPERTY_TYPES:
            continue

        price = _optional_float(row.get("prix_fcfa"))
        area = _optional_float(row.get("superficie_m2"))
        if price is None and area is None:
            continue

        text = (
            _optional_text(row.get("texte_nettoye"))
            or _optional_text(row.get("resume_court"))
            or ""
        )
        candidates.append(
            SearchCandidate(
                identifier=str(row["id"]),
                text=text,
                property_type=property_type,
                neighborhood=_optional_text(row.get("quartier_zone")),
                price_fcfa=price,
                area_m2=area,
                url=_optional_text(row.get("url")),
                publication_label=_optional_text(row.get("date_publication")),
            )
        )

    return candidates


def load_recent_candidates(
    max_age_days: int | None = None,
    settings: Settings | None = None,
    *,
    now: datetime | None = None,
    pool_limit: int | None = 2_000,
    publication_days: int | None = None,
) -> list[SearchCandidate]:
    """Charge les annonces admissibles sans modifier Neon."""

    current_settings = settings or get_settings()
    if current_settings.database_url is None:
        raise DatabaseNotConfiguredError(
            "DATABASE_URL n'est pas configurée dans l'environnement."
        )

    current_time = now or datetime.now(timezone.utc)
    database_url = current_settings.database_url.get_secret_value()
    cache_enabled = settings is None and now is None
    cache_key = _candidate_cache_key(
        database_url,
        max_age_days,
        pool_limit,
        publication_days,
    )

    if cache_enabled:
        with _candidate_cache_lock:
            cached = _candidate_cache.get(cache_key)
            if (
                cached is not None
                and monotonic() - cached[0] < _CANDIDATE_CACHE_TTL_SECONDS
            ):
                return list(cached[1])

    with psycopg.connect(
        database_url,
        row_factory=dict_row,
    ) as connection:
        with connection.transaction():
            connection.execute("SET TRANSACTION READ ONLY")
            age_clause = (
                "premiere_collecte >= CURRENT_TIMESTAMP - "
                "(%s * INTERVAL '1 day') AND "
                if max_age_days is not None
                else ""
            )
            limit_clause = "LIMIT %s" if pool_limit is not None else ""
            parameters = ((max_age_days,) if max_age_days is not None else ()) + ((pool_limit,) if pool_limit is not None else ())
            rows = connection.execute(
                f"""
                WITH active AS (
                    SELECT a.id::text AS id, a.url, a.date_publication, a.type_bien,
                           a.type_bien_normalise, a.quartier_zone, a.superficie_m2,
                           a.prix_fcfa, a.statut_document, a.contacts_whatsapp,
                           a.resume_court, a.texte_nettoye, a.premiere_collecte,
                           COALESCE(f.is_featured, FALSE) AS is_featured,
                           COALESCE(f.featured_priority, 0) AS featured_priority
                    FROM public.annonces a
                 LEFT JOIN public.admin_announcement_flags f ON f.announcement_id = a.id::text
                    WHERE COALESCE(f.is_trashed, FALSE) = FALSE
                    UNION ALL
                    SELECT a.id::text, a.url, a.date_publication, NULL::text,
                           a.type_bien_normalise, a.quartier_zone, a.superficie_m2,
                           a.prix_fcfa, a.statut_document, a.contacts_whatsapp,
                           a.resume_court, a.texte_nettoye, a.premiere_collecte,
                           COALESCE(f.is_featured, FALSE), COALESCE(f.featured_priority, 0)
                    FROM public.admin_added_annonces a
                    LEFT JOIN public.admin_announcement_flags f ON f.announcement_id = a.id::text
                    WHERE COALESCE(f.is_trashed, FALSE) = FALSE
                )
                SELECT * FROM active
                WHERE {age_clause}
                      COALESCE(
                      NULLIF(LOWER(TRIM(type_bien_normalise)), ''),
                      NULLIF(LOWER(TRIM(type_bien)), ''),
                      ''
                  ) IN ('terrain', 'parcelle', 'maison')
                  AND NOT (prix_fcfa IS NULL AND superficie_m2 IS NULL)
                ORDER BY is_featured DESC, featured_priority DESC, premiere_collecte DESC NULLS LAST, id
                {limit_clause}
                """,
                parameters,
            ).fetchall()

    # Écarter les dates absentes, anciennes ou futures avant l'analyse du texte.
    # Aucun LIMIT : les statistiques restent complètes sur leur période.
    if publication_days is not None:
        start = current_time - timedelta(days=publication_days)
        rows = [row for row in rows
                if (published := publication_time(_optional_text(row.get("date_publication")))) is not None
                and start <= published <= current_time]

    candidates = [
        _candidate_from_row(dict(row), now=current_time)
        for row in rows
    ]
    prepared = [
        candidate
        for candidate in candidates
        if _is_prepared_candidate(candidate)
    ]

    if cache_enabled:
        with _candidate_cache_lock:
            if len(_candidate_cache) >= 8:
                _candidate_cache.clear()
            _candidate_cache[cache_key] = (
                monotonic(),
                tuple(prepared),
            )

    return prepared


def load_neighborhood_candidates(
    settings: Settings | None = None,
    *,
    now: datetime | None = None,
) -> list[SearchCandidate]:
    """Charge tout l'historique utile aux graphiques de quartiers.

    Le chargement reste léger : seuls les champs nécessaires au quartier,
    au type de bien et à la date sont lus. Les formats de date acceptés sont
    ceux pris en charge par publication_time (ISO et timestamps Unix).
    """

    current_settings = settings or get_settings()
    if current_settings.database_url is None:
        raise DatabaseNotConfiguredError(
            "DATABASE_URL n'est pas configurée dans l'environnement."
        )

    current_time = now or datetime.now(timezone.utc)
    database_url = current_settings.database_url.get_secret_value()
    cache_enabled = settings is None and now is None
    cache_key = hashlib.sha256(database_url.encode("utf-8")).hexdigest()

    if cache_enabled:
        with _candidate_cache_lock:
            cached = _neighborhood_cache.get(cache_key)
            if (
                cached is not None
                and monotonic() - cached[0] < _CANDIDATE_CACHE_TTL_SECONDS
            ):
                return list(cached[1])

    with psycopg.connect(
        database_url,
        row_factory=dict_row,
        connect_timeout=10,
    ) as connection:
        with connection.transaction():
            connection.execute("SET TRANSACTION READ ONLY")
            connection.execute("SET LOCAL statement_timeout = '30s'")
            rows = connection.execute(
                """
                SELECT
                    id::text AS id,
                    url,
                    date_publication,
                    type_bien,
                    type_bien_normalise,
                    quartier_zone,
                    resume_court,
                    texte_nettoye
                FROM public.annonces a
                WHERE COALESCE(
                      NULLIF(LOWER(TRIM(type_bien_normalise)), ''),
                      NULLIF(LOWER(TRIM(type_bien)), ''),
                      ''
                  ) IN ('terrain', 'parcelle', 'maison')
                  AND NOT (prix_fcfa IS NULL AND superficie_m2 IS NULL)
                """
            ).fetchall()

    prepared: list[SearchCandidate] = []
    for row in rows:
        published = publication_time(
            _optional_text(row.get("date_publication"))
        )
        if published is None or published > current_time:
            continue

        text = (
            _optional_text(row.get("texte_nettoye"))
            or _optional_text(row.get("resume_court"))
            or ""
        )
        canonical_neighborhood = _optional_text(row.get("quartier_zone"))
        if canonical_neighborhood is None:
            continue

        raw_type = (
            _optional_text(row.get("type_bien_normalise"))
            or _optional_text(row.get("type_bien"))
        )
        property_type = raw_type.casefold() if raw_type else None
        if property_type not in _ALLOWED_PROPERTY_TYPES:
            continue

        prepared.append(
            SearchCandidate(
                identifier=str(row["id"]),
                text=text,
                property_type=property_type,
                neighborhood=canonical_neighborhood,
                url=_optional_text(row.get("url")),
                publication_label=_optional_text(row.get("date_publication")),
            )
        )

    if cache_enabled:
        with _candidate_cache_lock:
            _neighborhood_cache.clear()
            _neighborhood_cache[cache_key] = (
                monotonic(),
                tuple(prepared),
            )

    return prepared
