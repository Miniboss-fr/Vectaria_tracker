import csv
import json
import logging
import os
import time
from collections import Counter
from datetime import datetime

import requests

from tracker_common import configure_logging, create_http_session, ensure_csv_schema


API_BASE = "https://" + "api.vectaria.io/v2"
CSV_STORE_DAILY = "vectaria_store_daily.csv"
JSON_STORE_LATEST = "vectaria_store_latest.json"
LEGACY_JSON_STORE = "vectaria_store.json"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Origin": "https://vectaria.io",
    "Referer": "https://vectaria.io",
}

SESSION = create_http_session(HEADERS)
LOGGER = logging.getLogger("vectaria_tracker")
STORE_HEADERS = [
    "date_locale", "total_skins", "nouveaux_skins_24h",
    "createurs_uniques", "skins_2d_body", "skins_3d_glb", "prix_moyen",
    "gratuit_0", "standard_1_50", "prestige_plus_50", "top_createur_du_jour",
]


def charger_json(chemin, defaut):
    if os.path.isfile(chemin):
        try:
            with open(chemin, "r", encoding="utf-8") as file:
                return json.load(file)
        except (OSError, json.JSONDecodeError) as error:
            LOGGER.warning("Impossible de lire %s : %s", chemin, error)
    return defaut


def sauvegarder_json(chemin, contenu):
    temporaire = chemin + ".tmp"
    with open(temporaire, "w", encoding="utf-8") as file:
        json.dump(contenu, file, indent=2, ensure_ascii=False)
    os.replace(temporaire, chemin)


def scanner_skins_quotidien():
    logger = configure_logging()
    maintenant_loc = datetime.now()
    logger.info("Lancement du bilan quotidien des skins.")
    tous_les_skins = []
    skip = 0
    limit = 500

    try:
        while True:
            response = SESSION.get(
                f"{API_BASE}/store",
                params={"limit": limit, "skip": skip},
                timeout=(15, 15),
            )
            response.raise_for_status()
            lot = response.json()
            if not isinstance(lot, list):
                raise ValueError("La réponse boutique doit être une liste.")
            if any(not isinstance(skin, dict) for skin in lot):
                raise ValueError("Chaque élément boutique doit être un objet.")
            if not lot:
                break
            tous_les_skins.extend(lot)
            skip += len(lot)
            if len(lot) < limit:
                break
            time.sleep(0.5)
    except (requests.RequestException, ValueError) as error:
        logger.exception("Échec du scan boutique; les données précédentes sont conservées : %s", error)
        return False

    cache_precedent = JSON_STORE_LATEST
    if not os.path.isfile(cache_precedent):
        cache_precedent = LEGACY_JSON_STORE
    anciens_skins = charger_json(cache_precedent, [])
    baseline_disponible = (
        os.path.isfile(cache_precedent) and isinstance(anciens_skins, list)
    )
    if not isinstance(anciens_skins, list) or any(
        not isinstance(skin, dict) for skin in anciens_skins
    ):
        logger.warning("Le cache boutique %s est invalide; aucun delta fiable.", cache_precedent)
        anciens_skins = []
        baseline_disponible = False
    anciens_ids = {skin.get("_id") for skin in anciens_skins if skin.get("_id")}
    nouveaux_skins = (
        [
            skin for skin in tous_les_skins
            if skin.get("_id") and skin.get("_id") not in anciens_ids
        ]
        if baseline_disponible
        else []
    )

    createurs = Counter(
        (skin.get("creator") or {}).get("nickname", "Inconnu")
        for skin in tous_les_skins
    )
    prix = [
        skin["price"] for skin in tous_les_skins
        if isinstance(skin.get("price"), (int, float))
    ]
    prix_moyen = round(sum(prix) / len(prix), 2) if prix else 0
    nb_3d = sum(1 for skin in tous_les_skins if skin.get("modelUrl"))
    nb_2d = len(tous_les_skins) - nb_3d

    prix_nouveaux = [
        skin["price"] for skin in nouveaux_skins
        if isinstance(skin.get("price"), (int, float))
    ]
    gratuit_0 = sum(1 for price in prix_nouveaux if price == 0)
    standard_1_50 = sum(1 for price in prix_nouveaux if 0 < price <= 50)
    prestige_plus_50 = sum(1 for price in prix_nouveaux if price > 50)
    createurs_nouveaux = Counter(
        (skin.get("creator") or {}).get("nickname", "Inconnu")
        for skin in nouveaux_skins
    )
    top_createur_du_jour = (
        createurs_nouveaux.most_common(1)[0][0] if createurs_nouveaux else ""
    )

    sauvegarder_json(JSON_STORE_LATEST, tous_les_skins)

    ensure_csv_schema(CSV_STORE_DAILY, STORE_HEADERS)
    existe_store = os.path.isfile(CSV_STORE_DAILY)
    with open(CSV_STORE_DAILY, mode="a", newline="", encoding="utf-8") as file:
        writer = csv.writer(file)
        if not existe_store:
            writer.writerow(STORE_HEADERS)
        writer.writerow([
            maintenant_loc.strftime("%Y-%m-%d"),
            len(tous_les_skins),
            len(nouveaux_skins),
            len(createurs),
            nb_2d,
            nb_3d,
            prix_moyen,
            gratuit_0,
            standard_1_50,
            prestige_plus_50,
            top_createur_du_jour,
        ])

    logger.info(
        "Boutique : %s skins (+%s en 24h) | %s créateurs | 2D: %s / 3D: %s",
        len(tous_les_skins),
        len(nouveaux_skins),
        len(createurs),
        nb_2d,
        nb_3d,
    )
    return True


if __name__ == "__main__":
    scanner_skins_quotidien()
