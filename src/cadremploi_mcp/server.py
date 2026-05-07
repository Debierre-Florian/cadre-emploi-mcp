import logging
import os
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from .scoring import JobScorer
from .scraper import CadremploiScraper

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger(__name__)

_port = int(os.environ.get("PORT", os.environ.get("FASTMCP_PORT", 8000)))

_scraper: CadremploiScraper | None = None

# Cache du health check : évite de spammer Cadremploi à chaque ping Render (toutes les ~10s)
_health_cache: dict = {"status": None, "ts": 0.0}
_HEALTH_TTL = 300  # secondes (5 min)


@asynccontextmanager
async def _lifespan(app: FastMCP):
    """Initialise le scraper avec warm-up au démarrage, le ferme à l'arrêt."""
    global _scraper
    _scraper = CadremploiScraper()
    await _scraper.warmup()
    logger.info("Scraper Cadremploi prêt.")
    yield
    if _scraper:
        await _scraper.close()
        _scraper = None


async def _get_scraper() -> CadremploiScraper:
    """Retourne le scraper global, l'initialise lazily si besoin (ex: tests)."""
    global _scraper
    if _scraper is None:
        _scraper = CadremploiScraper()
        await _scraper.warmup()
    return _scraper


mcp = FastMCP(
    name="Cadremploi Search",
    instructions="""
    Tu peux rechercher des offres d'emploi cadre sur Cadremploi.fr,
    le site de référence pour les postes de management et d'encadrement en France.
    Utilise search_jobs pour trouver des offres par mots-clés et localisation.
    Les résultats proviennent des pages publiques de Cadremploi, sans connexion requise.
    Présente toujours les résultats de façon structurée et lisible.
    Ce site est particulièrement adapté pour les profils expérimentés, cadres,
    managers et directeurs.
    """,
    lifespan=_lifespan,
    host="0.0.0.0",
    port=_port,
)


@mcp.custom_route("/health", methods=["GET"])
async def health_check(request: Request) -> Response:
    """Vérifie que le serveur est opérationnel.

    La connectivité Cadremploi est testée au plus une fois par 5 minutes
    pour éviter le rate-limiting lors des pings fréquents de Render.
    """
    global _health_cache
    now = time.monotonic()
    timestamp = datetime.now(timezone.utc).isoformat()

    # Réponse rapide si le cache est encore frais
    if _health_cache["status"] is not None and (now - _health_cache["ts"]) < _HEALTH_TTL:
        cached = _health_cache["status"]
        cached["timestamp"] = timestamp
        cached["cached"] = True
        code = 200 if cached.get("cadremploi_reachable") else 503
        return JSONResponse(cached, status_code=code)

    try:
        scraper = await _get_scraper()
        jobs = await scraper.search("manager", "France", "all", limit=3)
        payload = {
            "status": "ok",
            "cadremploi_reachable": True,
            "results_count": len(jobs),
            "timestamp": timestamp,
            "cached": False,
        }
        _health_cache = {"status": payload.copy(), "ts": now}
        return JSONResponse(payload)
    except Exception as e:
        logger.error(f"Health check failed : {e}")
        payload = {
            "status": "error",
            "cadremploi_reachable": False,
            "error": str(e),
            "timestamp": timestamp,
            "cached": False,
        }
        _health_cache = {"status": payload.copy(), "ts": now}
        return JSONResponse(payload, status_code=503)


@mcp.custom_route("/debug/scrape", methods=["GET"])
async def debug_scrape(request: Request) -> Response:
    """Diagnostic : montre exactement ce que Cadremploi retourne depuis ce serveur.
    Utile pour diagnostiquer les blocages IP/Cloudflare en production (Render, etc.).
    """
    try:
        scraper = await _get_scraper()
        info = await scraper.diagnose()
        return JSONResponse(info)
    except Exception as e:
        logger.error(f"Debug scrape error: {e}")
        return JSONResponse({"error": str(e)}, status_code=500)


@mcp.tool()
async def search_jobs(
    keywords: str,
    location: str = "France",
    contract_type: str = "all",
    limit: int = 10,
) -> str:
    """
    Recherche des offres d'emploi cadre sur Cadremploi.fr.

    Args:
        keywords: Mots-clés (ex: "responsable transport", "directeur logistique")
        location: Localisation (ex: "Paris", "Lyon", "Île-de-France", "France")
        contract_type: Type de contrat - "all", "CDI", "CDD", "Freelance", "Stage", "Alternance"
        limit: Nombre de résultats (1-25, défaut: 10)

    Returns:
        Liste formatée des offres trouvées
    """
    limit = max(1, min(limit, 25))
    scraper = await _get_scraper()
    try:
        jobs = await scraper.search(
            keywords=keywords,
            location=location,
            contract_type=contract_type,
            limit=limit,
        )
        if not jobs:
            return (
                "Cadremploi n'a pas retourné de résultats pour ces critères.\n"
                "Essayez des mots-clés différents ou une zone géographique plus large."
            )

        lines = [
            f"## Offres trouvées sur Cadremploi ({len(jobs)} résultats)",
            f"**Recherche** : {keywords} | **Lieu** : {location} | **Contrat** : {contract_type}",
            "",
        ]
        for i, job in enumerate(jobs, 1):
            lines.append(f"---\n**Offre {i}**")
            lines.append(job.to_markdown())
            lines.append("")

        return "\n".join(lines)
    except Exception as e:
        logger.error(f"Erreur dans search_jobs : {e}")
        return (
            f"Une erreur est survenue lors de la recherche sur Cadremploi : {e}\n"
            "Veuillez réessayer dans quelques instants."
        )


@mcp.tool()
async def get_job_details(job_url: str) -> str:
    """
    Récupère les détails complets d'une offre Cadremploi.

    Args:
        job_url: URL complète de l'offre (ex: https://www.cadremploi.fr/emploi/detail_offre?offreId=...)

    Returns:
        Description complète, critères et informations entreprise
    """
    if "cadremploi.fr" not in job_url:
        return "L'URL fournie ne semble pas être une offre Cadremploi valide."

    scraper = await _get_scraper()
    try:
        details = await scraper.get_job_details(job_url)

        lines = ["## Détails de l'offre", f"🔗 {job_url}", ""]

        description = details.get("description", "")
        if description:
            lines += ["### Description du poste", description, ""]

        criteria = details.get("criteria", {})
        if criteria:
            lines.append("### Critères")
            for key, value in criteria.items():
                if value:
                    lines.append(f"- **{key}** : {value}")
                else:
                    lines.append(f"- {key}")
            lines.append("")

        company_desc = details.get("company_description", "")
        if company_desc:
            lines += ["### L'entreprise", company_desc, ""]

        if not description and not criteria and not company_desc:
            return (
                "Impossible de récupérer les détails de cette offre.\n"
                f"Lien direct : {job_url}"
            )

        return "\n".join(lines)
    except Exception as e:
        logger.error(f"Erreur dans get_job_details : {e}")
        return (
            f"Erreur lors de la récupération des détails : {e}\n"
            f"Essayez d'ouvrir directement : {job_url}"
        )


_scorer = JobScorer()  # singleton — réutilise la clé API et le client async


@mcp.tool()
async def search_and_analyze(
    keywords: str,
    location: str = "France",
    contract_type: str = "all",
    user_profile: str = "",
) -> str:
    """
    Recherche des offres Cadremploi et les classe par correspondance sémantique
    avec un profil candidat (scoring via Claude).

    Args:
        keywords: Mots-clés de recherche
        location: Localisation
        contract_type: Type de contrat
        user_profile: Profil/CV — séniorité, compétences, secteur, contraintes géo.
                      Ex: "20 ans d'expérience transport routier, ex-directeur
                      exploitation, maîtrise TMS et réglementation sociale,
                      région parisienne"

    Returns:
        Offres triées par score décroissant, avec points forts et points de
        vigilance pour chaque offre (si user_profile fourni et clé API dispo).
    """
    scraper = await _get_scraper()
    try:
        jobs = await scraper.search(
            keywords=keywords,
            location=location,
            contract_type=contract_type,
            limit=10,
        )
        if not jobs:
            return (
                "Cadremploi n'a pas retourné de résultats pour ces critères.\n"
                "Essayez des mots-clés différents ou une zone géographique plus large."
            )

        # Scoring sémantique en parallèle si profil fourni
        scores: list[dict | None] = [None] * len(jobs)
        scoring_active = bool(user_profile) and _scorer.available
        if scoring_active:
            logger.info(f"Scoring de {len(jobs)} offres via Claude {_scorer.__class__.__name__}...")
            scores = await _scorer.score_all(user_profile, jobs)

        # Tri par score décroissant (offres non scorées en queue)
        indexed = list(zip(jobs, scores))
        if scoring_active:
            indexed.sort(key=lambda p: (p[1] or {}).get("score", -1), reverse=True)

        lines = [
            f"## Analyse des offres Cadremploi ({len(jobs)} résultats)",
            f"**Recherche** : {keywords} | **Lieu** : {location} | **Contrat** : {contract_type}",
            "",
        ]
        if user_profile:
            lines.append(f"**Profil analysé** : {user_profile}")
            if scoring_active:
                lines.append(
                    "\n> Scores et analyses générés par Claude Haiku 4.5 (analyse sémantique)."
                )
            elif user_profile and not _scorer.available:
                lines.append(
                    "\n> ⚠️ Scoring sémantique indisponible : `ANTHROPIC_API_KEY` n'est pas "
                    "configurée sur le serveur. Les offres sont retournées sans scoring."
                )
            lines.append("")

        for i, (job, score) in enumerate(indexed, 1):
            lines.append(f"---\n**Offre {i}**")
            lines.append(job.to_markdown())

            if score and isinstance(score, dict) and "score" in score:
                lines.append(f"\n🎯 **Score de correspondance** : {score['score']}/100")
                pts = score.get("points_forts") or []
                if pts:
                    lines.append("\n**✅ Points forts :**")
                    for p in pts:
                        lines.append(f"- {p}")
                vig = score.get("vigilance") or []
                if vig:
                    lines.append("\n**⚠️ Points de vigilance :**")
                    for v in vig:
                        lines.append(f"- {v}")
            elif scoring_active:
                lines.append("\n🎯 *Scoring échoué pour cette offre.*")

            lines.append("")

        return "\n".join(lines)
    except Exception as e:
        logger.error(f"Erreur dans search_and_analyze : {e}")
        return f"Erreur lors de la recherche et analyse : {e}"


def main():
    logger.info(f"Démarrage du serveur MCP Cadremploi sur {mcp.settings.host}:{mcp.settings.port}...")
    mcp.run(transport="streamable-http")


if __name__ == "__main__":
    main()
