import asyncio
import json
import logging
import os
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

# Chrome 136 — empreinte TLS récente + Client Hints que Cloudflare vérifie
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
    "Accept-Language": "fr-FR,fr;q=0.9,en-US;q=0.8,en;q=0.7",
    "Accept-Encoding": "gzip, deflate, br, zstd",
    "Upgrade-Insecure-Requests": "1",
    "sec-ch-ua": '"Chromium";v="136", "Google Chrome";v="136", "Not.A/Brand";v="99"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "sec-fetch-dest": "document",
    "sec-fetch-mode": "navigate",
    "sec-fetch-site": "none",
    "sec-fetch-user": "?1",
}

# Proxy optionnel (ex: ScraperAPI, BrightData) pour contourner le blocage IP cloud
# Format : http://user:pass@proxy.host:port  ou  http://apikey@proxy.host:port
_PROXY = os.environ.get("SCRAPER_PROXY", "")


class CadremploiScraper:
    """Scraper asynchrone pour les offres d'emploi Cadremploi.fr."""

    def __init__(self):
        proxy_kwargs = {"proxy": _PROXY} if _PROXY else {}
        self._session = AsyncSession(impersonate="chrome136", **proxy_kwargs)
        self._warmed_up = False
        self._warmup_lock = asyncio.Lock()
        if _PROXY:
            logger.info(f"Proxy actif : {_PROXY.split('@')[-1]}")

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

    async def _get_page_raw(self, url: str, referer: str = BASE_URL):
        """Retourne (response, soup) bruts sans lever d'exception."""
        await self._ensure_warmed_up()
        headers = {**HEADERS, "Referer": referer,
                   "sec-fetch-site": "none" if referer == BASE_URL else "same-origin"}
        try:
            response = await self._session.get(url, headers=headers, timeout=20)
            if response.status_code in (429, 403):
                logger.warning(f"HTTP {response.status_code} sur {url} — retry dans 3s...")
                await asyncio.sleep(3)
                self._warmed_up = False
                await self._ensure_warmed_up()
                response = await self._session.get(url, headers=headers, timeout=20)
            return response
        except Exception as e:
            logger.error(f"Erreur requête {url} : {e}")
            return None

    async def _get_page(self, url: str, referer: str = BASE_URL) -> BeautifulSoup | None:
        """Télécharge une page et retourne le BeautifulSoup parsé."""
        response = await self._get_page_raw(url, referer)
        if response is None or response.status_code != 200:
            if response is not None:
                logger.warning(f"HTTP {response.status_code} inattendu pour {url}")
            return None
        return BeautifulSoup(response.text, "lxml")

    async def _get_page_with_status(self, url: str, referer: str = BASE_URL):
        """Comme _get_page mais retourne aussi le status code."""
        response = await self._get_page_raw(url, referer)
        if response is None:
            return None, None
        if response.status_code != 200:
            return None, response.status_code
        return BeautifulSoup(response.text, "lxml"), 200

    # -------------------------------------------------------------------------
    # Parsing via le payload SSR Nuxt (__NUXT_DATA__) — méthode principale
    # Cadremploi est une app Nuxt qui embarque toutes les données d'offres dans
    # un script JSON au chargement, indépendamment du rendu client.
    # Plus fiable que les sélecteurs CSS qui peuvent changer.
    # -------------------------------------------------------------------------

    @staticmethod
    def _resolve_nuxt(data: list, idx, depth: int = 0):
        """Résout une référence dans le tableau aplati du payload Nuxt."""
        if depth > 12 or not isinstance(idx, int) or idx < 0 or idx >= len(data):
            return idx
        val = data[idx]
        if isinstance(val, list):
            # Marqueurs comme ['ShallowReactive', 1] ou ['Ref', 42]
            if len(val) == 2 and isinstance(val[0], str) and isinstance(val[1], int):
                return CadremploiScraper._resolve_nuxt(data, val[1], depth + 1)
            return [CadremploiScraper._resolve_nuxt(data, i, depth + 1) for i in val]
        elif isinstance(val, dict):
            return {
                k: CadremploiScraper._resolve_nuxt(data, v, depth + 1)
                for k, v in val.items()
            }
        return val

    def _parse_nuxt_jobs(self, soup: BeautifulSoup) -> list[JobListing]:
        """Extrait les offres depuis le payload SSR Nuxt embarqué dans la page."""
        sc = soup.find("script", id="__NUXT_DATA__")
        if not sc or not sc.string:
            logger.debug("Pas de __NUXT_DATA__ dans la page.")
            return []

        try:
            raw = json.loads(sc.string)
        except json.JSONDecodeError as e:
            logger.warning(f"JSON invalide dans __NUXT_DATA__ : {e}")
            return []

        resolve = lambda idx: self._resolve_nuxt(raw, idx)

        try:
            # data[1] = root state {data: 2, ...}
            # data[2] = ShallowReactive marker → data[3]
            # data[3] = stores dict {'jobs-list': 4, ...}
            # data[4] = jobs-list store {jobPostingsExpanded: N, ...}
            root = raw[1]
            stores_marker = raw[root["data"]]
            stores = raw[stores_marker[1]]
            jobs_store = raw[stores["jobs-list"]]
            job_indices = raw[jobs_store["jobPostingsExpanded"]]
        except (KeyError, TypeError, IndexError, ValueError) as e:
            logger.warning(f"Structure __NUXT_DATA__ inattendue : {e}")
            return []

        jobs: list[JobListing] = []
        for idx in job_indices:
            try:
                raw_job = resolve(idx)
                if not isinstance(raw_job, dict):
                    continue

                title = raw_job.get("title", "")
                if not title or not isinstance(title, str):
                    continue

                url_path = raw_job.get("url", "")
                job_url = url_path if str(url_path).startswith("http") else f"{BASE_URL}{url_path}"

                company_raw = raw_job.get("company") or {}
                company = (
                    company_raw.get("name", "Entreprise non précisée")
                    if isinstance(company_raw, dict)
                    else str(company_raw)
                ) or "Entreprise non précisée"

                snippet_html = raw_job.get("snippet", "") or ""
                snippet = BeautifulSoup(snippet_html, "lxml").get_text(strip=True) if snippet_html else ""

                badges = raw_job.get("offerBadges") or []
                badge_labels = [b["label"] for b in badges if isinstance(b, dict) and b.get("label")]
                date_str = raw_job.get("date", "") or ""
                if badge_labels:
                    date_str = f"{', '.join(badge_labels)} · {date_str}" if date_str else ", ".join(badge_labels)

                jobs.append(JobListing(
                    id=str(raw_job.get("id", idx)),
                    title=title,
                    company=company,
                    location=str(raw_job.get("location", "") or "Non précisé"),
                    posted_at=date_str,
                    contract_type=str(raw_job.get("contract", "") or "Non précisé"),
                    salary=str(raw_job.get("salary", "") or "Non précisé"),
                    experience="Non précisé",
                    description_snippet=snippet[:300],
                    url=job_url,
                ))
            except Exception as e:
                logger.debug(f"Erreur parsing job Nuxt idx={idx} : {e}")

        logger.info(f"Nuxt data : {len(jobs)} offres extraites.")
        return jobs

    # -------------------------------------------------------------------------
    # Parsing HTML fallback (sélecteurs CSS)
    # Utilisé uniquement si __NUXT_DATA__ n'est pas disponible.
    # -------------------------------------------------------------------------

    def _extract_job_cards(self, soup: BeautifulSoup) -> list:
        cards = soup.find_all(class_="job-posting-card")
        if cards:
            return cards
        for selector in ["article.offer", "article.job-item", "div.offer-item", "[data-testid='offer-card']"]:
            found = soup.select(selector)
            if found:
                logger.debug(f"Fallback HTML '{selector}' : {len(found)} résultats")
                return found
        logger.warning("Aucune card HTML trouvée (ni Nuxt data, ni sélecteurs CSS).")
        return []

    def _parse_job_card(self, card) -> JobListing | None:
        try:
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

            title_elem = card.select_one("a.job-title")
            title = title_elem.get_text(strip=True) if title_elem else ""
            if not title:
                return None

            company_elem = card.select_one("span.company-name")
            company = company_elem.get_text(strip=True) if company_elem else "Entreprise non précisée"

            location = contract = salary = "Non précisé"
            flex_wrap = card.select_one("div.d-flex.flex-wrap")
            if flex_wrap:
                texts = [s.get_text(strip=True) for s in flex_wrap.select("div.v-sheet")]
                if texts:
                    location = texts[0]
                if len(texts) >= 2:
                    contract = texts[1]
                if len(texts) >= 3:
                    salary = texts[2]

            date_elem = card.select_one("p.text-pale-grey-40")
            posted_at = date_elem.get_text(strip=True) if date_elem else ""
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
            logger.warning(f"Erreur parsing card HTML : {e}")
            return None

    # -------------------------------------------------------------------------
    # Recherche principale
    # -------------------------------------------------------------------------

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

            # Méthode 1 : payload Nuxt SSR (données structurées, stables)
            page_jobs = self._parse_nuxt_jobs(soup)

            # Méthode 2 : sélecteurs CSS (fallback)
            if not page_jobs:
                logger.info("Nuxt data vide, tentative parsing HTML...")
                cards = self._extract_job_cards(soup)
                page_jobs = [j for c in cards if (j := self._parse_job_card(c))]

            if not page_jobs:
                if page == 1:
                    logger.warning("Aucune offre trouvée sur la première page (Nuxt + HTML).")
                break

            for job in page_jobs:
                if len(results) >= limit:
                    break
                results.append(job)

            if len(page_jobs) < offers_per_page:
                break

            page += 1
            await asyncio.sleep(0.5)

        logger.info(f"Recherche terminée : {len(results)} offres.")
        return results

    async def get_job_details(self, job_url: str) -> dict:
        """Récupère les détails complets d'une offre Cadremploi."""
        await asyncio.sleep(1)
        soup, status_code = await self._get_page_with_status(job_url, referer=SEARCH_URL)

        if soup is None:
            if status_code:
                desc = (
                    f"Cadremploi a retourné une erreur HTTP {status_code}.\n"
                    f"Essayez d'ouvrir directement : {job_url}"
                )
            else:
                desc = f"Impossible de joindre Cadremploi.\nLien direct : {job_url}"
            return {"description": desc, "criteria": {}, "company_description": ""}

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
                if current_h2 and any(
                    kw in current_h2.lower()
                    for kw in ["publi", "entreprise", "cabinet", "société", "recruteur", "qui a"]
                ):
                    company_description = text
                elif current_h2:
                    description_parts.append(f"### {current_h2}\n{text}")
                else:
                    description_parts.append(text)
                current_h2 = ""

        description = "\n\n".join(description_parts)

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

    async def diagnose(self) -> dict:
        """Diagnostic : retourne ce que Cadremploi renvoie depuis ce serveur."""
        test_url = f"{SEARCH_URL}?{urlencode({'quoi': 'manager', 'ou': 'France'})}"
        response = await self._get_page_raw(test_url, referer=BASE_URL)
        if response is None:
            return {"error": "Connexion impossible à Cadremploi", "url": test_url}

        html = response.text
        soup = BeautifulSoup(html, "lxml")
        title = soup.title.string.strip() if soup.title else "(no title)"
        has_nuxt = bool(soup.find("script", id="__NUXT_DATA__"))
        nuxt_size = len(soup.find("script", id="__NUXT_DATA__").string or "") if has_nuxt else 0
        job_cards = len(soup.find_all(class_="job-posting-card"))
        nuxt_jobs = len(self._parse_nuxt_jobs(soup)) if has_nuxt else 0

        return {
            "url": test_url,
            "http_status": response.status_code,
            "page_title": title,
            "has_nuxt_data": has_nuxt,
            "nuxt_data_size_bytes": nuxt_size,
            "job_posting_cards_html": job_cards,
            "jobs_from_nuxt": nuxt_jobs,
            "response_size_bytes": len(html),
            "proxy_active": bool(_PROXY),
            "impersonate": "chrome136",
            "html_preview": html[:500].replace("\n", " "),
        }

    async def close(self) -> None:
        """Ferme la session HTTP."""
        await self._session.close()
