"""Scoring sémantique des offres d'emploi via Claude Haiku 4.5.

Pour chaque offre récupérée par le scraper, on appelle l'API Anthropic en
parallèle (asyncio.gather) avec un tool use pour garantir une sortie JSON
structurée (score 0-100 + 3 points forts + 2 points de vigilance).

Le system prompt et le profil candidat sont mis en cache (prompt caching
ephemeral, TTL 5 min) — chaque appel ultérieur avec le même profil bénéficie
de cache reads à 10% du tarif standard.
"""

import asyncio
import logging
import os

from anthropic import APIError, AsyncAnthropic

from .models import JobListing

logger = logging.getLogger(__name__)

MODEL_ID = "claude-haiku-4-5-20251001"

SCORING_TOOL = {
    "name": "score_match",
    "description": "Évalue la correspondance entre un profil candidat et une offre d'emploi cadre.",
    "input_schema": {
        "type": "object",
        "properties": {
            "score": {
                "type": "integer",
                "minimum": 0,
                "maximum": 100,
                "description": "Score global de correspondance (0 = aucune, 100 = match parfait).",
            },
            "points_forts": {
                "type": "array",
                "items": {"type": "string"},
                "minItems": 3,
                "maxItems": 3,
                "description": "Trois forces concrètes du profil pour ce poste précis.",
            },
            "vigilance": {
                "type": "array",
                "items": {"type": "string"},
                "minItems": 2,
                "maxItems": 2,
                "description": "Deux points d'attention : écarts de compétences, séniorité, géographie, etc.",
            },
        },
        "required": ["score", "points_forts", "vigilance"],
    },
}

SYSTEM_PROMPT = """Tu évalues la correspondance entre un profil candidat et des offres d'emploi cadre françaises.

Pour chaque offre, tu dois donner :
- Un score de 0 à 100 reflétant l'adéquation réelle (séniorité, secteur, compétences techniques, géographie, type de contrat).
- 3 points forts concrets et spécifiques au poste (pas de généralités).
- 2 points de vigilance : écarts de compétences, manques d'expérience, contraintes géographiques, type de contrat, etc.

Sois honnête et sélectif :
- Score < 30 : profil pas du tout aligné (mauvais secteur, mauvaise séniorité, etc.)
- Score 30-60 : correspondance partielle (manques importants)
- Score 60-80 : bonne correspondance avec quelques ajustements
- Score > 80 : très bon match

Tu DOIS répondre via l'outil score_match — pas de texte libre."""


def _format_job(job: JobListing) -> str:
    parts = [
        f"Titre : {job.title}",
        f"Entreprise : {job.company}",
        f"Lieu : {job.location}",
        f"Contrat : {job.contract_type}",
    ]
    if job.salary and job.salary != "Non précisé":
        parts.append(f"Salaire : {job.salary}")
    if job.description_snippet:
        parts.append(f"Description : {job.description_snippet}")
    return "\n".join(parts)


class JobScorer:
    """Wrapper autour de l'API Anthropic pour scorer les offres en parallèle."""

    def __init__(self, api_key: str | None = None):
        self.api_key = api_key or os.environ.get("ANTHROPIC_API_KEY")
        self._client: AsyncAnthropic | None = None
        if self.api_key:
            self._client = AsyncAnthropic(api_key=self.api_key)

    @property
    def available(self) -> bool:
        return self._client is not None

    async def _score_one(self, user_profile: str, job: JobListing) -> dict | None:
        if not self._client:
            return None
        try:
            msg = await self._client.messages.create(
                model=MODEL_ID,
                max_tokens=512,
                system=[
                    {
                        "type": "text",
                        "text": SYSTEM_PROMPT,
                        "cache_control": {"type": "ephemeral"},
                    },
                    {
                        "type": "text",
                        "text": f"Profil candidat à évaluer :\n{user_profile}",
                        "cache_control": {"type": "ephemeral"},
                    },
                ],
                tools=[SCORING_TOOL],
                tool_choice={"type": "tool", "name": "score_match"},
                messages=[
                    {"role": "user", "content": f"Offre à analyser :\n{_format_job(job)}"}
                ],
            )
            for block in msg.content:
                if block.type == "tool_use" and block.name == "score_match":
                    return dict(block.input)
            logger.warning(f"Pas de tool_use dans la réponse pour offre {job.id}")
            return None
        except APIError as e:
            logger.error(f"Anthropic API error pour offre {job.id} : {e}")
            return None
        except Exception as e:
            logger.error(f"Scoring error pour offre {job.id} : {e}")
            return None

    async def score_all(
        self, user_profile: str, jobs: list[JobListing]
    ) -> list[dict | None]:
        """Score N offres en parallèle. Retourne une liste alignée avec jobs."""
        if not self._client:
            return [None] * len(jobs)
        return await asyncio.gather(*[self._score_one(user_profile, j) for j in jobs])
