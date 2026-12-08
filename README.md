# Veille emploi

Collecte automatique d'offres (API France Travail, ProfilCulture, HelloWork) toutes les 2 heures via GitHub Actions.

- `collect.py` : collecte, filtre et score les offres (bibliothèque standard Python, rien à installer).
- `config.json` : mots-clés, départements, pages à lire, pondérations, salaire plancher. C'est le seul fichier à modifier pour ajuster la veille.
- `data/seen.json` : offres déjà vues (date de première détection).
- `docs/` : résultats publiés par GitHub Pages — `index.html` (tableau), `offres.json`, `feed.xml` (flux RSS).

Secrets requis (Settings → Secrets and variables → Actions) : `FT_CLIENT_ID`, `FT_CLIENT_SECRET`, et `NTFY_TOPIC` pour les notifications téléphone (application ntfy).

Lancer à la main : onglet Actions → « Collecte des offres » → Run workflow.
