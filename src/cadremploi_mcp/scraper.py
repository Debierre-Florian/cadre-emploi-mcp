import asyncio
import logging
import random
import re
from urllib.parse import urlencode, urljoin, urlparse, parse_qs

from bs4 import BeautifulSoup
from curl_cffi.requests import AsyncSession

from .models import JobListing

logger = logging.getLogger(__name__)

BASE_URL = "https://www.cadremploi.fr"
SEARCH_URL = f"{BASE_URL}/emploi/liste_offres"

CONTRACT_TYPE_MAP = {
    "CDI": "CDI",
    "CDD": "CDD",
    "Freelance": "Freelance",
    "Stage": "Stage",
    "Alternance": "Alternance",
}

IMPERSONATE_OPTIONS = ["chrome110", "chrome116", "chrome120", "chrome124"]


class CadremploiScraper:
    """Scraper asynchrone pour les offres d'emploi Cadremploi.fr."""

    def __init__(self):
        self._impersonate = random.choice(IMPERSONATE_OPTIONS)
        self._session = AsyncSession(impersonate=self._impersonate)

    def _build_headers(self) -> dict:
        return {
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "Accept-Language": "fr-FR,fr;q=0.9,en-US;q=0.8,en;q=0.7",
            "Referer": BASE_URL,
            "DNT": "1",
            "Upgrade-Insecure-Requests": "1",
        }

    def _build_search_url(self, keywords: str, location: str, contract_type: str, page: int = 1) -> str:
        params = {"quoi": keywords, "ou": location}
        if contract_type != "all" and contract_type in CONTRACT_TYPE_MAP:
            params["type_contrat"] = CONTRACT_TYPE_MAP[contract_type]
        if page > 1:
            params["page"] = page
        return f"{SEARCH_URL}?{urlencode(params)}"

    async def _get_page(self, url: str) -> BeautifulSoup | None:
        """Télécharge une page avec retry sur 429/403."""
        try:
            response = await self._session.get(url, headers=self._build_headers(), timeout=15)
            if response.status_code in (429, 403):
                logger.warning(f"Statut {response.status_code}, attente 3s puis retry avec nouvelle empreinte...")
                await asyncio.sleep(3)
                self._impersonate = random.choice(IMPERSONATE_OPTIONS)
                self._session = AsyncSession(impersonate=self._impersonate)
                response = await self._session.get(url, headers=self._build_headers(), timeout=15)
            if response.status_code != 200:
                logger.warning(f"Statut HTTP inattendu : {response.status_code} pour {url}")
                return None
            return BeautifulSoup(response.text, "lxml")
        except Exception as e:
            logger.error(f"Erreur lors de la requête vers {url} : {e}")
            return None

    def _extract_job_cards(self, soup: BeautifulSoup) -> list:
        """
        Extrait les cards d'offres. Structure Cadremploi (Vue SSR) :
        div.job-posting-card contient titre, entreprise, lieu, contrat, salaire.
        """
        # Sélecteur principal observé sur Cadremploi
        cards = soup.find_all(class_=re.compile(r"^job-posting-card$"))
        if cards:
            logger.debug(f"Cards job-posting-card : {len(cards)}")
            return cards

        # Fallbacks si la structure change
        fallbacks = [
            "article.offer", "article.offer-item", "article.job-item",
            "div.offer-item", "div.job-item",
            "li.offer", "li.offer-item",
            "[data-testid='offer-card']", "[data-testid='job-card']",
            "article[class*='offer']", "article[class*='job']",
            "div[class*='offer-card']", "div[class*='job-card']",
        ]
        for selector in fallbacks:
            found = soup.select(selector)
            if found:
                logger.debug(f"Fallback '{selector}' : {len(found)} résultats")
                return found

        logger.warning("Aucune card d'offre trouvée dans le HTML.")
        return []

    def _parse_job_card(self, card) -> JobListing | None:
        """
        Parse une card Cadremploi. Structure observée :
          div.job-posting-card
            a.job-posting-card__link [href=/emploi/detail_offre?offreId=ID]
            span.company-name
            a.job-title → titre
            div.d-flex.flex-wrap.ga-2 > div.v-sheet (0:lieu, 1:contrat, 2:salaire)
            p.text-pale-grey-40 → date de publication
        """
        try:
            # --- URL et ID ---
            link = card.select_one("a.job-posting-card__link") or card.select_one("a.job-title") or card.select_one("a[href]")
            if not link:
                return None
            href = link.get("href", "")
            job_url = href if href.startswith("http") else urljoin(BASE_URL, href)

            # Extrait l'offreId depuis le query param
            qs = parse_qs(urlparse(href).query)
            job_id = qs.get("offreId", [None])[0]
            if not job_id:
                # Fallback : dernier segment de l'URL
                job_id = re.search(r"/([^/?#]+)/?$", href.split("?")[0])
                job_id = job_id.group(1) if job_id else href

            # --- Titre ---
            title_elem = card.select_one("a.job-title")
            title = title_elem.get_text(strip=True) if title_elem else ""
            if not title:
                return None

            # --- Entreprise ---
            company_elem = card.select_one("span.company-name")
            company = company_elem.get_text(strip=True) if company_elem else "Entreprise non précisée"

            # --- Lieu / Contrat / Salaire depuis les badges v-sheet ---
            location = "Non précisé"
            contract = "Non précisé"
            salary = "Non précisé"
            flex_wrap = card.select_one("div.d-flex.flex-wrap")
            if flex_wrap:
                sheets = flex_wrap.select("div.v-sheet")
                texts = [s.get_text(strip=True) for s in sheets]
                if len(texts) >= 1:
                    location = texts[0]
                if len(texts) >= 2:
                    contract = texts[1]
                if len(texts) >= 3:
                    salary = texts[2]

            # --- Date de publication ---
            date_elem = card.select_one("p.text-pale-grey-40")
            posted_at = date_elem.get_text(strip=True) if date_elem else ""

            # --- Badge (Nouveau, Urgence...) ---
            badge_elem = card.select_one("div.job-posting-offer-badge p")
            badge = badge_elem.get_text(strip=True) if badge_elem else ""
            if badge and posted_at:
                posted_at = f"{badge} · {posted_at}"
            elif badge:
                posted_at = badge

            return JobListing(
                id=str(job_id),
                title=title,
                company=company,
                location=location,
                posted_at=posted_at,
                contract_type=contract,
                salary=salary,
                experience="Non précisé",
                description_snippet="",
                url=job_url,
            )
        except Exception as e:
            logger.warning(f"Erreur parsing card : {e}")
            return None

    async def search(
        self,
        keywords: str,
        location: str = "France",
        contract_type: str = "all",
        limit: int = 10,
    ) -> list[JobListing]:
        """Recherche des offres sur Cadremploi. Gère la pagination si limit > 50."""
        results: list[JobListing] = []
        page = 1
        offers_per_page = 50  # Cadremploi affiche 50 offres par page

        while len(results) < limit:
            url = self._build_search_url(keywords, location, contract_type, page)
            logger.info(f"Requête page {page} : {url}")

            soup = await self._get_page(url)
            if soup is None:
                break

            cards = self._extract_job_cards(soup)
            if not cards:
                if page == 1:
                    logger.warning("Aucune offre trouvée sur la première page.")
                break

            for card in cards:
                if len(results) >= limit:
                    break
                job = self._parse_job_card(card)
                if job:
                    results.append(job)

            if len(cards) < offers_per_page:
                break

            page += 1
            await asyncio.sleep(random.uniform(0.5, 1.5))

        logger.info(f"Recherche terminée : {len(results)} offres trouvées.")
        return results

    async def get_job_details(self, job_url: str) -> dict:
        """Récupère les détails complets d'une offre Cadremploi."""
        soup = await self._get_page(job_url)
        if soup is None:
            return {"description": "Impossible de récupérer les détails.", "criteria": {}, "company_description": ""}

        # Description complète
        description = ""
        for selector in [".job-description", ".offer-description", "#job-description",
                          "[class*='description']", "section", "article"]:
            elem = soup.select_one(selector)
            if elem:
                text = elem.get_text(separator="\n", strip=True)
                if len(text) > 100:
                    description = text
                    break

        # Critères
        criteria = {}
        for parent_sel, child_sel in [(".criteria", "li"), (".job-criteria", "li"),
                                       (".offer-criteria", "li"), ("[class*='criteria']", "li"),
                                       (".details", "li")]:
            parent = soup.select_one(parent_sel)
            if parent:
                for item in parent.select(child_sel):
                    text = item.get_text(strip=True)
                    if ":" in text:
                        key, _, value = text.partition(":")
                        criteria[key.strip()] = value.strip()
                    else:
                        criteria[text] = ""
                break

        # Description entreprise
        company_description = ""
        for selector in [".company-description", ".about-company",
                          "[class*='company-desc']", "[class*='about-company']"]:
            elem = soup.select_one(selector)
            if elem:
                company_description = elem.get_text(separator="\n", strip=True)
                break

        return {
            "description": description or "Description non disponible.",
            "criteria": criteria,
            "company_description": company_description,
        }

    async def close(self):
        """Ferme la session HTTP."""
        await self._session.close()
