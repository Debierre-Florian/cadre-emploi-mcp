import asyncio
import logging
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

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xhtml+xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "fr-FR,fr;q=0.9,en-US;q=0.8,en;q=0.7",
    "Accept-Encoding": "gzip, deflate, br",
    "Upgrade-Insecure-Requests": "1",
    "Connection": "keep-alive",
}


class CadremploiScraper:
    """Scraper asynchrone pour les offres d'emploi Cadremploi.fr."""

    def __init__(self):
        self._session = AsyncSession(impersonate="chrome124")
        self._warmed_up = False
        self._warmup_lock = asyncio.Lock()

    async def warmup(self) -> None:
        """Visite la page d'accueil pour initialiser les cookies de session."""
        try:
            await self._session.get(BASE_URL, headers=HEADERS, timeout=15)
            self._warmed_up = True
            logger.info("Warm-up Cadremploi réussi.")
        except Exception as e:
            logger.warning(f"Warm-up Cadremploi échoué : {e}")

    async def _ensure_warmed_up(self) -> None:
        if not self._warmed_up:
            async with self._warmup_lock:
                if not self._warmed_up:
                    await self.warmup()

    def _build_search_url(self, keywords: str, location: str, contract_type: str, page: int = 1) -> str:
        params = {"quoi": keywords, "ou": location}
        if contract_type != "all" and contract_type in CONTRACT_TYPE_MAP:
            params["type_contrat"] = CONTRACT_TYPE_MAP[contract_type]
        if page > 1:
            params["page"] = page
        return f"{SEARCH_URL}?{urlencode(params)}"

    async def _get_page(self, url: str, referer: str = BASE_URL) -> BeautifulSoup | None:
        """Télécharge une page et retourne le BeautifulSoup parsé."""
        await self._ensure_warmed_up()
        headers = {**HEADERS, "Referer": referer}
        try:
            response = await self._session.get(url, headers=headers, timeout=15)

            if response.status_code in (429, 403):
                logger.warning(
                    f"HTTP {response.status_code} sur {url} — warmup et retry dans 3s..."
                )
                await asyncio.sleep(3)
                self._warmed_up = False
                await self._ensure_warmed_up()
                response = await self._session.get(url, headers=headers, timeout=15)

            if response.status_code != 200:
                logger.warning(f"HTTP {response.status_code} inattendu pour {url}")
                return None

            return BeautifulSoup(response.text, "lxml")
        except Exception as e:
            logger.error(f"Erreur requête {url} : {e}")
            return None

    async def _get_page_with_status(self, url: str, referer: str = BASE_URL):
        """Comme _get_page mais retourne aussi le status code pour les messages d'erreur."""
        await self._ensure_warmed_up()
        headers = {**HEADERS, "Referer": referer}
        try:
            response = await self._session.get(url, headers=headers, timeout=15)

            if response.status_code in (429, 403):
                await asyncio.sleep(3)
                self._warmed_up = False
                await self._ensure_warmed_up()
                response = await self._session.get(url, headers=headers, timeout=15)

            if response.status_code != 200:
                return None, response.status_code

            return BeautifulSoup(response.text, "lxml"), 200
        except Exception as e:
            logger.error(f"Erreur requête {url} : {e}")
            return None, None

    def _extract_job_cards(self, soup: BeautifulSoup) -> list:
        cards = soup.find_all(class_="job-posting-card")
        if cards:
            logger.debug(f"job-posting-card : {len(cards)} offres trouvées")
            return cards

        # Fallbacks si Cadremploi change sa structure
        for selector in [
            "article.offer", "article.job-item",
            "div.offer-item", "[data-testid='offer-card']",
        ]:
            found = soup.select(selector)
            if found:
                logger.debug(f"Fallback '{selector}' : {len(found)} résultats")
                return found

        logger.warning("Aucune card d'offre trouvée dans le HTML.")
        return []

    def _parse_job_card(self, card) -> JobListing | None:
        try:
            # URL et ID
            link = (
                card.select_one("a.job-posting-card__link")
                or card.select_one("a.job-title")
                or card.select_one("a[href]")
            )
            if not link:
                return None
            href = link.get("href", "")
            job_url = href if href.startswith("http") else urljoin(BASE_URL, href)

            qs = parse_qs(urlparse(href).query)
            job_id = qs.get("offreId", [None])[0]
            if not job_id:
                m = re.search(r"/([^/?#]+)/?$", href.split("?")[0])
                job_id = m.group(1) if m else href

            # Titre
            title_elem = card.select_one("a.job-title")
            title = title_elem.get_text(strip=True) if title_elem else ""
            if not title:
                return None

            # Entreprise
            company_elem = card.select_one("span.company-name")
            company = company_elem.get_text(strip=True) if company_elem else "Entreprise non précisée"

            # Lieu / Contrat / Salaire via les badges v-sheet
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

            # Date de publication
            date_elem = card.select_one("p.text-pale-grey-40")
            posted_at = date_elem.get_text(strip=True) if date_elem else ""

            # Badge (Nouveau, Urgence...)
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
        offers_per_page = 50

        while len(results) < limit:
            url = self._build_search_url(keywords, location, contract_type, page)
            logger.info(f"Recherche page {page} : {url}")

            soup = await self._get_page(url, referer=BASE_URL)
            if soup is None:
                break

            cards = self._extract_job_cards(soup)
            if not cards:
                if page == 1:
                    logger.warning("Aucune offre sur la première page.")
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
            await asyncio.sleep(0.5)

        logger.info(f"Recherche terminée : {len(results)} offres.")
        return results

    async def get_job_details(self, job_url: str) -> dict:
        """Récupère les détails complets d'une offre Cadremploi."""
        await asyncio.sleep(1)

        soup, status_code = await self._get_page_with_status(
            job_url, referer=SEARCH_URL
        )

        if soup is None:
            if status_code:
                desc = (
                    f"Cadremploi a retourné une erreur HTTP {status_code} "
                    f"lors de la récupération de l'offre.\n"
                    f"Essayez d'ouvrir directement : {job_url}"
                )
            else:
                desc = f"Impossible de joindre Cadremploi pour cette offre.\nLien direct : {job_url}"
            return {"description": desc, "criteria": {}, "company_description": ""}

        # Description : blocs collapsible-text en ordre document
        # On parcourt tous les éléments pour associer h2 → collapsible-text
        description_parts = []
        company_description = ""
        current_h2 = ""

        main = soup.find("main") or soup.find("body")
        for elem in (main or soup).find_all(True):
            if elem.name == "h2":
                current_h2 = elem.get_text(strip=True)
            elif elem.name == "div" and "collapsible-text" in (elem.get("class") or []):
                text = elem.get_text(separator="\n", strip=True)
                if not text:
                    continue
                # Détecte le bloc entreprise/cabinet
                if current_h2 and any(
                    kw in current_h2.lower()
                    for kw in ["publi", "entreprise", "cabinet", "société", "recruteur", "qui a"]
                ):
                    company_description = text
                elif current_h2:
                    description_parts.append(f"### {current_h2}\n{text}")
                else:
                    description_parts.append(text)
                current_h2 = ""  # Consomme le h2 courant

        description = "\n\n".join(description_parts)

        # Critères via les info-items de la sidebar
        criteria = {}
        for item in soup.find_all(class_="info-item"):
            label_elem = item.select_one(".info-label")
            value_elem = item.select_one(".info-value")
            if label_elem:
                label = label_elem.get_text(strip=True)
                value = value_elem.get_text(strip=True) if value_elem else ""
                if label:
                    criteria[label] = value

        return {
            "description": description or "Description non disponible.",
            "criteria": criteria,
            "company_description": company_description,
        }

    async def close(self) -> None:
        """Ferme la session HTTP."""
        await self._session.close()
