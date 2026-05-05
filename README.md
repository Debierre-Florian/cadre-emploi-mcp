# Cadremploi MCP

Serveur MCP (Model Context Protocol) pour rechercher des offres d'emploi cadre sur [Cadremploi.fr](https://www.cadremploi.fr), sans authentification.

## Fonctionnalités

- **`search_jobs`** — Recherche par mots-clés, localisation et type de contrat
- **`get_job_details`** — Détails complets d'une offre (description, critères, entreprise)
- **`search_and_analyze`** — Recherche avec scoring de correspondance par rapport à un profil

## Installation

### Prérequis

- Python 3.11+
- [uv](https://docs.astral.sh/uv/)

### Démarrage local

```bash
# Installer les dépendances
uv sync

# Lancer le serveur
uv run python -m cadremploi_mcp.server
```

Le serveur écoute sur `http://localhost:8000/mcp`.

### Variables d'environnement

```bash
cp .env.example .env
# Modifier PORT si nécessaire (défaut : 8000)
```

## Tests

### Lister les outils disponibles

```bash
curl -X POST http://localhost:8000/mcp \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}'
```

### Rechercher des offres

```bash
curl -X POST http://localhost:8000/mcp \
  -H "Content-Type: application/json" \
  -d '{
    "jsonrpc":"2.0","id":2,
    "method":"tools/call",
    "params":{
      "name":"search_jobs",
      "arguments":{"keywords":"directeur transport","location":"Paris","limit":5}
    }
  }'
```

## Déploiement sur Render

Le fichier `render.yaml` est préconfiguré. Il suffit de connecter le dépôt à Render.

## Structure

```
src/cadremploi_mcp/
├── __init__.py
├── server.py    # Serveur MCP FastMCP avec les 3 outils
├── scraper.py   # Scraper httpx + BeautifulSoup avec fallbacks
└── models.py    # Dataclass JobListing
```

## Notes

- Scraping des pages publiques uniquement, sans authentification
- Rotation automatique du User-Agent à chaque requête
- Gestion du rate-limiting (429) avec retry automatique
- Délai aléatoire entre les pages (0.5–1.5s)
- Sélecteurs CSS multiples en fallback si Cadremploi change sa structure
