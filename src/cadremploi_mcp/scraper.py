import asyncio
import json
import logging
import os
import re
from urllib.parse import urljoin

from bs4 import BeautifulSoup
from curl_cffi.requests import AsyncSession

from .models import JobListing

logger = logging.getLogger(__name__)

BASE_URL = "https://www.cadremploi.fr"
SEARCH_URL = f"{BASE_URL}/emploi/liste_offres"

# Endpoint JSON interne utilisé par le frontend Nuxt après hydratation.
# Accepte {keywords, location, contractTypes, page} et retourne {jobPostings, total}.
# Ne passe pas par Cloudflare HTML — fonctionne depuis les IPs datacenter (Render).
JOBS_LIST_API = f"{BASE_URL}/emploi/api/jobs_list"
DETAIL_URL = f"{BASE_URL}/emploi/detail_offre"

# Correspondance des valeurs MCP → valeurs Cadremploi pour contractTypes
CONTRACT_TYPE_MAP = {
    "CDI": "CDI",
    "CDD": "CDD",
    "Freelance": "Freelance",
    "Stage": "Stage",
    "Alternance": "Alternance",
}

HEADERS_HTML = {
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

HEADERS_JSON = {
    **HEADERS_HTML,
    "Accept": "application/json, text/plain, */*",
    "Content-Type": "application/json",
    "sec-fetch-dest": "empty",
    "sec-fetch-mode": "cors",
    "sec-fetch-site": "same-origin",
}

_PROXY = os.environ.get("SCRAPER_PROXY", "")


class CadremploiScraper:
    """Scraper asynchrone pour les offres d'emploi Cadremploi.fr.

    Stratégie :
    1. Appel POST /emploi/api/jobs_list (API JSON interne Nuxt) — principale.
       Requiert une session initialisée (cookies) mais ne passe pas par Cloudflare.
    2. Fallback : parsing du payload __NUXT_DATA__ dans le HTML SSR.
    3. Fallback CSS : sélecteurs job-posting-card si __NUXT_DATA__ absent.
    """

    def __init__(self):
        proxy_kwargs = {"proxy": _PROXY} if _PROXY else {}
        self._session = AsyncSession(impersonate="chrome136", **proxy_kwargs)
        self._warmed_up = False
        self._warmup_lock = asyncio.Lock()
        if _PROXY:
            logger.info(f"Proxy actif : {_PROXY.split('@')[-1]}")

    async def warmup(self) -> None:
        """Visite la page d'accueil + liste_offres pour initialiser les cookies."""
        try:
            await self._session.get(BASE_URL, headers=HEADERS_HTML, timeout=15)
            await self._session.get(
                f"{SEARCH_URL}?quoi=manager&ou=France",
                headers=HEADERS_HTML, timeout=15,
            )
            self._warmed_up = True
            logger.info("Warm-up Cadremploi réussi.")
        except Exception as e:
            logger.warning(f"Warm-up Cadremploi échoué : {e}")

    async def _ensure_warmed_up(self) -> None:
        if not self._warmed_up:
            async with self._warmup_lock:
                if not self._warmed_up:
                    await self.warmup()

    # -------------------------------------------------------------------------
    # Méthode principale : API JSON POST
    # -------------------------------------------------------------------------

    def _build_api_payload(
        self, keywords: str, location: str, contract_type: str, page: int
    ) -> dict:
        payload: dict = {"keywords": keywords, "location": location, "page": page}
        if contract_type != "all" and contract_type in CONTRACT_TYPE_MAP:
            payload["contractTypes"] = [CONTRACT_TYPE_MAP[contract_type]]
        return payload

    def _job_from_api(self, raw: dict) -> JobListing | None:
        """Convertit un objet de l'API JSON en JobListing."""
        try:
            title = raw.get("title", "")
            if not title or not isinstance(title, str):
                return None

            job_id = str(raw.get("id", ""))
            url_path = raw.get("url", "")
            job_url = url_path if str(url_path).startswith("http") else f"{BASE_URL}{url_path}"

            company_raw = raw.get("company") or {}
            company = (
                company_raw.get("name", "Entreprise non précisée")
                if isinstance(company_raw, dict)
                else str(company_raw)
            ) or "Entreprise non précisée"

            snippet_html = raw.get("snippet", "") or ""
            snippet = BeautifulSoup(snippet_html, "lxml").get_text(strip=True) if snippet_html else ""

            salary_raw = raw.get("salary", "") or ""
            salary = str(salary_raw) if salary_raw and salary_raw != "?" else "Non précisé"

            return JobListing(
                id=job_id,
                title=title,
                company=company,
                location=str(raw.get("location", "") or "Non précisé"),
                posted_at=str(raw.get("date", "") or ""),
                contract_type=str(raw.get("contract", "") or "Non précisé"),
                salary=salary,
                experience="Non précisé",
                description_snippet=snippet[:300],
                url=job_url,
            )
        except Exception as e:
            logger.debug(f"Erreur parsing job API : {e}")
            return None

    async def _search_via_api(
        self, keywords: str, location: str, contract_type: str, limit: int
    ) -> tuple[list[JobListing], bool]:
        """Recherche via l'API JSON interne.

        Returns:
            (jobs, api_ok) — api_ok=True si l'API a répondu correctement
            (même si 0 offres trouvées), False seulement si erreur réseau/HTTP.
        """
        await self._ensure_warmed_up()
        results: list[JobListing] = []
        page = 1
        per_page = 25
        api_responded = False

        while len(results) < limit:
            payload = self._build_api_payload(keywords, location, contract_type, page)
            logger.info(f"POST jobs_list page={page} payload={json.dumps(payload, ensure_ascii=False)}")
            try:
                response = await self._session.post(
                    JOBS_LIST_API,
                    headers={**HEADERS_JSON, "Referer": SEARCH_URL},
                    json=payload,
                    timeout=20,
                )
                if response.status_code != 200:
                    logger.warning(f"API jobs_list HTTP {response.status_code} — pas de fallback HTML")
                    return results, api_responded
                data = response.json()
                api_responded = True
            except Exception as e:
                logger.error(f"Erreur API jobs_list : {e}")
                return results, api_responded

            total = data.get("total", 0)
            jobs_raw = data.get("jobPostings", [])
            logger.info(f"API jobs_list page={page} : total={total}, returned={len(jobs_raw)}")

            if not jobs_raw:
                break

            for raw_job in jobs_raw:
                if len(results) >= limit:
                    break
                job = self._job_from_api(raw_job)
                if job:
                    results.append(job)

            if len(jobs_raw) < per_page:
                break

            page += 1
            await asyncio.sleep(0.3)

        logger.info(f"API search terminée : {len(results)} offres.")
        return results, api_responded

    # -------------------------------------------------------------------------
    # Fallback 1 : payload SSR Nuxt (__NUXT_DATA__)
    # -------------------------------------------------------------------------

    @staticmethod
    def _resolve_nuxt(data: list, idx, depth: int = 0):
        if depth > 12 or not isinstance(idx, int) or idx < 0 or idx >= len(data):
            return idx
        val = data[idx]
        if isinstance(val, list):
            if len(val) == 2 and isinstance(val[0], str) and isinstance(val[1], int):
                return CadremploiScraper._resolve_nuxt(data, val[1], depth + 1)
            return [CadremploiScraper._resolve_nuxt(data, i, depth + 1) for i in val]
        elif isinstance(val, dict):
            return {k: CadremploiScraper._resolve_nuxt(data, v, depth + 1) for k, v in val.items()}
        return val

    def _parse_nuxt_jobs(self, soup: BeautifulSoup) -> list[JobListing]:
        sc = soup.find("script", id="__NUXT_DATA__")
        if not sc or not sc.string:
            return []
        try:
            raw = json.loads(sc.string)
        except json.JSONDecodeError:
            return []

        resolve = lambda idx: self._resolve_nuxt(raw, idx)
        try:
            root = raw[1]
            stores_marker = raw[root["data"]]
            stores = raw[stores_marker[1]]
            jobs_store = raw[stores["jobs-list"]]
            job_indices = raw[jobs_store["jobPostingsExpanded"]]
        except (KeyError, TypeError, IndexError):
            return []

        jobs: list[JobListing] = []
        for idx in job_indices:
            try:
                raw_job = resolve(idx)
                if not isinstance(raw_job, dict):
                    continue
                job = self._job_from_api(raw_job)
                if job:
                    jobs.append(job)
            except Exception:
                continue

        logger.info(f"Nuxt data fallback : {len(jobs)} offres.")
        return jobs

    # -------------------------------------------------------------------------
    # Fallback 2 : sélecteurs CSS
    # -------------------------------------------------------------------------

    def _parse_html_jobs(self, soup: BeautifulSoup) -> list[JobListing]:
        from urllib.parse import parse_qs, urlparse

        cards = soup.find_all(class_="job-posting-card")
        if not cards:
            for sel in ["article.offer", "article.job-item", "div.offer-item"]:
                cards = soup.select(sel)
                if cards:
                    break
        if not cards:
            return []

        jobs: list[JobListing] = []
        for card in cards:
            try:
                link = (
                    card.select_one("a.job-posting-card__link")
                    or card.select_one("a.job-title")
                    or card.select_one("a[href]")
                )
                if not link:
                    continue
                href = link.get("href", "")
                job_url = href if href.startswith("http") else f"{BASE_URL}{href}"
                qs = parse_qs(urlparse(href).query)
                job_id = qs.get("offreId", [None])[0] or href

                title_elem = card.select_one("a.job-title")
                title = title_elem.get_text(strip=True) if title_elem else ""
                if not title:
                    continue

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
                if badge_elem:
                    badge = badge_elem.get_text(strip=True)
                    posted_at = f"{badge} · {posted_at}" if posted_at else badge

                jobs.append(JobListing(
                    id=str(job_id), title=title, company=company,
                    location=location, posted_at=posted_at,
                    contract_type=contract, salary=salary,
                    experience="Non précisé", description_snippet="",
                    url=job_url,
                ))
            except Exception:
                continue

        logger.info(f"CSS fallback : {len(jobs)} offres.")
        return jobs

    # -------------------------------------------------------------------------
    # Page HTML helper
    # -------------------------------------------------------------------------

    async def _get_page_raw(self, url: str, referer: str = BASE_URL):
        await self._ensure_warmed_up()
        headers = {**HEADERS_HTML, "Referer": referer,
                   "sec-fetch-site": "none" if referer == BASE_URL else "same-origin"}
        try:
            response = await self._session.get(url, headers=headers, timeout=20)
            if response.status_code in (429, 403):
                logger.warning(f"HTTP {response.status_code} sur {url} — retry 3s...")
                await asyncio.sleep(3)
                self._warmed_up = False
                await self._ensure_warmed_up()
                response = await self._session.get(url, headers=headers, timeout=20)
            return response
        except Exception as e:
            logger.error(f"Erreur requête {url} : {e}")
            return None

    async def _get_page(self, url: str, referer: str = BASE_URL) -> BeautifulSoup | None:
        response = await self._get_page_raw(url, referer)
        if response is None or response.status_code != 200:
            if response is not None:
                logger.warning(f"HTTP {response.status_code} pour {url}")
            return None
        return BeautifulSoup(response.text, "lxml")

    async def _get_page_with_status(self, url: str, referer: str = BASE_URL):
        response = await self._get_page_raw(url, referer)
        if response is None:
            return None, None
        if response.status_code != 200:
            return None, response.status_code
        return BeautifulSoup(response.text, "lxml"), 200

    # -------------------------------------------------------------------------
    # Point d'entrée public
    # -------------------------------------------------------------------------

    async def search(
        self,
        keywords: str,
        location: str = "France",
        contract_type: str = "all",
        limit: int = 10,
    ) -> list[JobListing]:
        """Recherche des offres.

        L'API JSON est la source unique de vérité. Le fallback HTML/SSR n'est
        utilisé QUE si l'API est indisponible (erreur réseau ou HTTP non-200).
        Si l'API répond avec 0 offres, on retourne 0 — pas de fallback, sinon
        on retournerait les offres promotionnelles du SSR (toujours les mêmes,
        indépendantes de la requête).
        """
        results, api_responded = await self._search_via_api(keywords, location, contract_type, limit)

        if api_responded:
            # L'API a répondu (même avec 0 résultats) → résultat fiable
            return results[:limit]

        # Fallback uniquement si l'API a échoué (réseau / 500 / etc.)
        logger.warning("API jobs_list indisponible, fallback SSR + CSS...")
        from urllib.parse import urlencode
        params = {"quoi": keywords, "ou": location}
        if contract_type != "all" and contract_type in CONTRACT_TYPE_MAP:
            params["typeContrat"] = CONTRACT_TYPE_MAP[contract_type]
        url = f"{SEARCH_URL}?{urlencode(params)}"

        soup = await self._get_page(url, referer=BASE_URL)
        if soup is None:
            return []

        jobs = self._parse_nuxt_jobs(soup) or self._parse_html_jobs(soup)
        return jobs[:limit]

    async def get_job_details(self, job_url: str) -> dict:
        """Récupère les détails complets d'une offre Cadremploi."""
        await asyncio.sleep(1)
        soup, status_code = await self._get_page_with_status(job_url, referer=SEARCH_URL)

        if soup is None:
            msg = (
                f"Cadremploi a retourné une erreur HTTP {status_code}.\n"
                f"Essayez d'ouvrir directement : {job_url}"
                if status_code
                else f"Impossible de joindre Cadremploi.\nLien direct : {job_url}"
            )
            return {"description": msg, "criteria": {}, "company_description": ""}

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
        """Diagnostic complet : teste l'API JSON et la page HTML SSR."""
        result = {"proxy_active": bool(_PROXY), "impersonate": "chrome136"}

        # Test API JSON
        try:
            payload = {"keywords": "manager", "location": "France"}
            r = await self._session.post(
                JOBS_LIST_API,
                headers={**HEADERS_JSON, "Referer": SEARCH_URL},
                json=payload,
                timeout=15,
            )
            result["api_status"] = r.status_code
            if r.status_code == 200:
                d = r.json()
                jobs = d.get("jobPostings", [])
                result["api_total"] = d.get("total", 0)
                result["api_jobs_returned"] = len(jobs)
                result["api_first_title"] = jobs[0].get("title", "") if jobs else ""
        except Exception as e:
            result["api_error"] = str(e)

        # Test page HTML SSR
        test_url = f"{SEARCH_URL}?quoi=manager&ou=France"
        response = await self._get_page_raw(test_url, referer=BASE_URL)
        if response is None:
            result["html_error"] = "Connexion impossible"
        else:
            html = response.text
            soup = BeautifulSoup(html, "lxml")
            result["html_status"] = response.status_code
            result["html_title"] = soup.title.string.strip() if soup.title else ""
            result["has_nuxt_data"] = bool(soup.find("script", id="__NUXT_DATA__"))
            result["job_posting_cards"] = len(soup.find_all(class_="job-posting-card"))
            result["html_preview"] = html[:300].replace("\n", " ")

        return result

    async def close(self) -> None:
        await self._session.close()
