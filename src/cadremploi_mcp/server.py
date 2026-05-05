import logging
import os

from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP

from .scraper import CadremploiScraper

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger(__name__)

# host et port configurables via PORT (Render) ou FASTMCP_PORT
_port = int(os.environ.get("PORT", os.environ.get("FASTMCP_PORT", 8000)))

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
    host="0.0.0.0",
    port=_port,
)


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
    scraper = CadremploiScraper()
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
    finally:
        await scraper.close()


@mcp.tool()
async def get_job_details(job_url: str) -> str:
    """
    Récupère les détails complets d'une offre Cadremploi.

    Args:
        job_url: URL complète de l'offre (ex: https://www.cadremploi.fr/emploi/offre/...)

    Returns:
        Description complète, critères et informations entreprise
    """
    if "cadremploi.fr" not in job_url:
        return "L'URL fournie ne semble pas être une offre Cadremploi valide."

    scraper = CadremploiScraper()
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
                "La page a peut-être changé de structure ou l'offre n'est plus disponible."
            )

        return "\n".join(lines)
    except Exception as e:
        logger.error(f"Erreur dans get_job_details : {e}")
        return f"Erreur lors de la récupération des détails : {e}"
    finally:
        await scraper.close()


@mcp.tool()
async def search_and_analyze(
    keywords: str,
    location: str = "France",
    contract_type: str = "all",
    user_profile: str = "",
) -> str:
    """
    Recherche des offres Cadremploi et analyse la correspondance avec un profil.

    Args:
        keywords: Mots-clés de recherche
        location: Localisation
        contract_type: Type de contrat
        user_profile: Description du profil/CV pour scorer la correspondance.
                      Ex: "20 ans d'expérience transport routier, ex-directeur exploitation,
                           maîtrise TMS et réglementation sociale, région parisienne"

    Returns:
        Offres avec score de correspondance si profil fourni
    """
    scraper = CadremploiScraper()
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

        lines = [
            f"## Analyse des offres Cadremploi ({len(jobs)} résultats)",
            f"**Recherche** : {keywords} | **Lieu** : {location} | **Contrat** : {contract_type}",
            "",
        ]

        if user_profile:
            lines += [
                f"**Profil analysé** : {user_profile}",
                "",
                "> Les scores de correspondance sont calculés sur la base des mots-clés "
                "communs entre le profil et chaque offre. Une analyse plus fine nécessite "
                "de consulter les détails de chaque offre.",
                "",
            ]
            profile_keywords = set(user_profile.lower().split())

        for i, job in enumerate(jobs, 1):
            lines.append(f"---\n**Offre {i}**")
            lines.append(job.to_markdown())

            if user_profile:
                # Score simple basé sur les mots-clés communs
                job_text = f"{job.title} {job.company} {job.description_snippet}".lower()
                job_words = set(job_text.split())
                common = profile_keywords & job_words
                # Mots fonctionnels à exclure du scoring
                stop_words = {"de", "la", "le", "les", "du", "des", "en", "et", "ou", "un", "une", "à", "au", "aux"}
                meaningful_common = common - stop_words
                score = min(100, len(meaningful_common) * 10)
                lines.append(f"\n🎯 **Score de correspondance** : {score}% ({len(meaningful_common)} mots-clés en commun)")

            lines.append("")

        return "\n".join(lines)
    except Exception as e:
        logger.error(f"Erreur dans search_and_analyze : {e}")
        return f"Erreur lors de la recherche et analyse : {e}"
    finally:
        await scraper.close()


def main():
    logger.info(f"Démarrage du serveur MCP Cadremploi sur {mcp.settings.host}:{mcp.settings.port}...")
    mcp.run(transport="streamable-http")


if __name__ == "__main__":
    main()
