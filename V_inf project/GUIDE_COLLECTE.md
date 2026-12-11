# Guide de collecte : panel d'ouverture des stations de ski (skiinfo.fr)

## 0. Avant le lancement (obligatoire)

- [ ] **CGU / mentions légales de skiinfo.fr lues** (clauses sur l'extraction automatisée et la réutilisation des données). En cas de doute, on en parle avant de lancer.
- [ ] **Enseignant(e) prévenu(e)** : site, fréquence (2 passages par jour, environ 35 pages par passage, 4 à 6 s entre deux requêtes), durée prévue.
- [ ] `CONTACT_EMAIL` renseigné en haut de `skiinfo_common.py` (adresse lue par le groupe pendant toute la collecte).
- [ ] Dépendances : `py -m pip install requests beautifulsoup4 tzdata` (ajoutez `pandas pyarrow` pour le format Parquet).
- [ ] Une seule machine désignée pour la collecte (voir §3), réglée sur le fuseau de Paris.

Règles appliquées par le code (ne pas les modifier) : robots.txt vérifié à chaque passage ; aucune URL avec paramètres ; User-Agent par défaut de `requests` avec l'en-tête `From` ; une requête à la fois, pause de 4 à 6 s ; 3 essais au maximum, et seulement pour une erreur réseau ou 5xx ; **disjoncteur** sur 403, 429, 400 répété, captcha ou message anti-robot. Aucune IP ni aucun cookie n'est enregistré.

## 1. Ordre de lancement

```powershell
cd "C:\Users\...\Projet d'analyse de data\V_inf project"
py build_cohort.py               # 1. cohorte figée (~40 requêtes, ~4 min) -> cohort_frozen.csv
py build_cohort.py --altitudes   # 2. OPTIONNEL, une seule fois : altitudes (~765 requêtes, ~1 h 05)
py collect.py --run-id TEST_1    # 3. un passage d'essai, à lire attentivement
py daily_check.py                # 4. contrôle
powershell -ExecutionPolicy Bypass -File .\planifier_taches.ps1   # 5. planification
```

Après l'étape 1, lisez la fin du journal : nombre de stations par pays et par zone, groupes **TRONQUÉS** éventuels, couverture d'`alpes-du-nord` par les sous-régions de secours, stations du sitemap absentes. Envoyez-moi ce résumé avant de planifier.

L'étape 2 (altitudes) est un passage unique sur environ 765 pages. Lancez-la à un moment calme, jamais en même temps qu'une collecte (un verrou l'empêche de toute façon). Si elle est interrompue, la relancer reprend là où elle s'était arrêtée.

Le passage `TEST_1` reste dans la base. Excluez-le à l'analyse (`run_id` ne commençant pas par une date) ou supprimez `data/panel.sqlite` puis relancez `build_cohort.py` avant la vraie collecte.

## 2. Comment un passage fonctionne

- `run_id` = `AAAA-MM-JJ_AM` (avant 13 h) ou `AAAA-MM-JJ_PM`. Relancer `py collect.py` pendant le même créneau **reprend** le passage : les pages déjà réussies sont ignorées et il n'y a pas de doublon (clé `station_id + run_id`). Un passage déjà `COMPLETE` n'est jamais refait.
- Chaque station de la cohorte a **une ligne par passage**. En cas d'échec, toutes les mesures sont NULL et `fetch_status` indique la raison :

  | `fetch_status` | Signification |
  |---|---|
  | `OK` | mesure valide |
  | `HTTP_xxx` / `NETWORK_ERROR` | la page région n'a pas pu être lue |
  | `PARSE_FAIL` | page lue mais JSON introuvable (structure du site changée ?) ; HTML dans `raw/fail/` |
  | `BLOCKED` | disjoncteur déclenché pendant le passage |
  | `NOT_FETCHED` | page non lue (passage interrompu) |
  | `MISSING` | page lue mais station absente (troncature, retrait du site) |

- Une nouvelle station apparue dans le périmètre est ajoutée avec `cohort = ADDED_<run_id>`. Aucune station n'est jamais supprimée.
- Si un groupe d'état dépasse 100 stations sur une page (`alpes-du-nord` en pleine saison), les sous-régions `savoie`, `hautes-savoie` et `isere` sont lues en plus, automatiquement.

## 3. Planification (Planificateur de tâches Windows)

`planifier_taches.ps1` crée deux tâches :

- `SkiPanel_Collecte` : 08:00 et 17:00 ;
- `SkiPanel_Verification` : 20:30.

Les deux tâches ont les mêmes réglages : rattrapage si l'heure est manquée, réveil de la veille, fonctionnement sur batterie, 1 h maximum, pas de doublon.

Conditions pour que ça tourne :

1. **L'ordinateur est allumé ou en veille**, pas éteint. La session reste ouverte (l'écran verrouillé suffit).
2. **Les minuteurs de réveil sont autorisés** : Panneau de configuration > Options d'alimentation > Modifier les paramètres du mode > Paramètres avancés > Veille > *Autoriser les minuteurs de réveil* = Activer.
3. **Fuseau horaire Paris** : le script l'affiche au lancement.
4. Si l'heure de 08:00 est manquée (PC éteint), la tâche tourne au réveil. Le `run_id` suit alors l'heure réelle (AM avant 13 h, PM après). L'heure exacte est toujours dans `scraped_at_utc`.

Vérification : ouvrez le Planificateur de tâches (`taskschd.msc`) > Bibliothèque. La colonne « Résultat de la dernière exécution » vaut `0x0` si tout va bien, `0x1` pour un passage partiel, `0x3` ou `0x4` si le disjoncteur est actif.

Alternative sans script : Planificateur > Créer une tâche > Déclencheurs : quotidien 08:00 et 17:00 > Action : *Démarrer un programme* = chemin de `python.exe`, *Arguments* = `collect.py`, *Commencer dans* = dossier du projet > Paramètres : cocher « Exécuter la tâche dès que possible si un démarrage planifié est manqué ».

## 4. Routine quotidienne (5 minutes, une personne désignée par jour)

1. Lire `logs/daily_check_AAAA-MM-JJ.log`, ou lancer `py daily_check.py`. Il affiche :
   - les passages des 3 derniers jours, avec statut et taux de succès (alerte en dessous de 95 %) ;
   - les créneaux manquants ;
   - les pages tronquées, les `PARSE_FAIL`, les incohérences `openFlag` / groupe ;
   - l'espace disque, la taille de la base et la taille de `raw/`.
2. `logs/runs_summary.csv` : une ligne par passage, pratique pour suivre la tendance.
3. **Si `data/STOP_DISJONCTEUR.txt` existe** :
   - plus rien ne tourne, et c'est voulu ;
   - lire le message et le HTML dans `raw/blocked/`, puis prévenir le groupe ;
   - ne supprimer le fichier qu'après avoir compris la cause. Si c'est un vrai blocage, arrêter la collecte et en parler à l'enseignant(e).
   - **Aucun contournement**.
4. **Si un `PARSE_FAIL` apparaît** : le site a probablement changé de structure. Garder les fichiers de `raw/fail/` : on corrigera le parseur, on augmentera `PARSER_VERSION`, et le HTML conservé permettra de retraiter les passages.

## 5. Sauvegardes

- `daily_check.py` copie chaque jour la base dans `backups/panel_AAAA-MM-JJ.sqlite`, avec un contrôle d'intégrité, et garde les 14 dernières copies.
- **Copie hors de la machine** : `py daily_check.py --copie-vers "D:\sauvegardes_ski"` (clé USB) ou un dossier OneDrive. Vous pouvez ajouter cet argument dans la tâche `SkiPanel_Verification`. Au minimum, faites une copie manuelle par semaine sur un autre support.
- Le HTML brut est conservé, compressé, seulement pour : les échecs (`raw/fail/`), les blocages (`raw/blocked/`) et un échantillon complet par semaine (`raw/weekly/AAAA-Www/`, environ 5 Mo par semaine).

## 6. Fichiers

| Fichier | Rôle |
|---|---|
| `skiinfo_common.py` | configuration, politesse HTTP, robots.txt, parsing, schéma SQLite |
| `build_cohort.py` | cohorte figée → `cohort_frozen.csv` + table `stations` |
| `collect.py` | un passage |
| `daily_check.py` | contrôle + sauvegarde |
| `export_panel.py` | export CSV / Parquet (`exports/`) |
| `derive_events.py` | événements d'ouverture et de fermeture (`exports/`) |
| `regions_alpes.csv` | les 32 pages région, avec la colonne `zone` (alpin / bordure) |
| `data/panel.sqlite` | tables `stations`, `runs`, `snapshots`, `page_fetches`, `requests_log`, `meta` |

## 7. Variables principales (`snapshots`)

| Variable | Contenu |
|---|---|
| `etat_brut` | intitulé affiché par le site |
| `etat_norm` | `OPEN`, `OPEN_WEEKEND`, `CLOSED`, `CLOSED_TEMP`, `CLOSED_PERMANENT`, `NOT_REPORTED`, `UNKNOWN` |
| `open_flag` | code `openFlag` du site |
| `flag_coherent` | 1 si `open_flag` correspond au groupe |
| `groups_all` | tous les groupes où la station apparaît |
| `lifts_open` / `lifts_total`, `runs_open` / `runs_total`, `km_open` / `km_total` | `lifts_open` NULL = « -/9 » (inconnu) ; 0 = « 0/9 » |
| `runs_open_pct` | NULL si `runs_open` est inconnu (le site affiche 0 % dans ce cas) |
| `snow_base_cm`, `snow_mid_cm`, `snow_summit_cm` | hauteurs de neige |
| `snow_24h_cm`, `snow_48h_cm`, `snow_72h_cm` | neige récente |
| `forecast_snow_3d_cm` | somme des 3 jours de prévision à partir du jour de la mesure |
| `opening_date`, `closing_date` | dates prévues, au format ISO, avec l'année incluse (pas d'ambiguïté de saison) |
| `updated_at_raw`, `report_age_days` | ancienneté du bulletin |
| `temp_base_min` / `temp_base_max`, `temp_mid_*`, `temp_summit_*` | températures du jour |
| `wind`, `weather_type` | vent et type de temps |
| `surface_type` | code du site, à décoder |
| `raw_json` | objet complet du site, pour retrouver un champ oublié |
| `stations.zone` | **variable de contrôle** alpin / bordure (préalpes : fribourg, vaud, lac-leman, region-de-bern, haute-autriche, basse-autriche, ligurie ; modifiable dans `regions_alpes.csv` avant `build_cohort.py`) |

## 8. Checklist des pièges méthodologiques

- [ ] **Censure à gauche** : les stations déjà ouvertes au premier passage (environ 25 % aujourd'hui) n'ont pas de date d'ouverture observée. `left_censored = 1` ; il faut les exclure des modèles de durée avant ouverture, ou les traiter à part.
- [ ] **Censure à droite** : collecte terminée mi-janvier. Les stations jamais vues ouvertes ont `surv_event = 0`, et `surv_time_days` est une borne inférieure. Les fermetures en cours à la fin ont `right_censored = 1`.
- [ ] **Censure par intervalle** : avec 2 passages par jour, une ouverture se situe entre `first_open_lower_utc` et `first_open_upper_utc`. Ne pas sur-interpréter des écarts de moins d'une demi-journée.
- [ ] **Manquant ≠ fermé** : `fetch_status != 'OK'`, `NOT_REPORTED` et `lifts_open` NULL sont des valeurs manquantes. `derive_events.py` ne les compte jamais comme des fermetures.
- [ ] **Zéros du site** : la neige récente (`snow_24h_cm`…) vaut souvent 0 pour des stations fermées dont le bulletin est ancien. Croiser avec `report_age_days` avant de lire « 0 = pas de neige ».
- [ ] **Bulletins périmés** : certaines stations n'ont pas mis à jour leur bulletin depuis la saison passée (Abondance : avril 2026). Un état « Fermée » peut refléter l'absence de mise à jour plutôt qu'une décision. Contrôler `report_age_days` dans tous les modèles.
- [ ] **Retard de mise à jour** : une station peut ouvrir le samedi et n'être affichée « Ouverte » que le lundi. L'écart mesuré = vrai écart + délai de déclaration.
- [ ] **« Ouvert le weekend »** : en semaine, ce n'est pas une fermeture. `OPEN_WEEKEND` est compté comme ouvert ; faites une analyse de sensibilité en le traitant à part.
- [ ] **Dates annoncées révisées** : `planned_open_first` diffère de `planned_open_last`. Le choix de la référence change l'écart (`delay_vs_first_days` vs `delay_vs_last_days`). La révision est elle-même un résultat (`n_revisions_planned`).
- [ ] **Changement de structure du site** : `PARSE_FAIL`, chute du nombre de stations, `flag_coherent = 0`. Le parseur est versionné (`parser_version`), le HTML est conservé et on peut retraiter.
- [ ] **Changement de définition de « ouvert »** : surveiller `flag_coherent` et la composition des groupes. Une hausse brutale du nombre d'ouvertures un même jour, toutes régions confondues, signale un changement du site plutôt qu'un vrai phénomène.
- [ ] **Stations disparues ou ajoutées** : `fetch_status = 'MISSING'` répété (disparue) ; `cohort LIKE 'ADDED_%'` (ajoutée en cours de route, à exclure des analyses sur cohorte fixe).
- [ ] **Troncature à 100** : vérifier `page_fetches.truncated`. Une troncature sans sous-région de secours produit des `MISSING` non aléatoires (les stations en fin d'ordre alphabétique).
- [ ] **Hétérogénéité de périmètre** : `zone = bordure` regroupe des petites stations de basse altitude ; à mettre en contrôle ou en analyse séparée. Les données de skiinfo dépendent de ce que chaque station déclare (sélection).
- [ ] **Météo** : `temp_*` est la météo du jour au moment du passage (prévision ou observation selon le site), pas une mesure officielle. Pour l'interprétation, préférer des moyennes sur plusieurs passages.
- [ ] **Vacances scolaires** : à ajouter à l'analyse depuis le calendrier officiel de chaque pays ou zone (pas de scraping nécessaire). Variable `scrape_date` pour la jointure.

## 9. Analyse

```powershell
py export_panel.py --sans-json       # exports/panel_AAAA-MM-JJ.csv (ou --parquet)
py derive_events.py                  # exports/events_stations.csv + exports/closure_spells.csv
```
