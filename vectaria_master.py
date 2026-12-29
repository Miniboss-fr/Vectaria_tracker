import argparse
import csv
import glob
import logging
import os
import random
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone, timedelta

import requests

from scan_store import scanner_skins_quotidien, charger_json, sauvegarder_json
from tracker_common import configure_logging, create_http_session, ensure_csv_schema


API_BASE = "https://" + "api.vectaria.io/v2"
POKI_API_URL = "https://realtime.poki.com/estimate/metrics"
POKI_GAME_ID = "e00d1cab-5c0c-46e5-8f15-e409e1215622"
MODES_OFFICIELS = {"peaceful": "PVP_PVE", "survival": "PVP", "creative": "Creative"}
DECOUVERTES_PAR_CYCLE = 6
INTERVALLE_CIBLE_MIN = 20
MALUS_DEPASSEMENT_MIN = 5
HEURE_SCAN_SKINS = (0, 5)

CSV_DETAIL_SERVEURS = "vectaria_full_stats.csv"
CSV_SYNTHESE_20M = "vectaria_synthese_20m.csv"
FICHIER_HISTORIQUE_CUSTOM = "custom_history.json"
FICHIER_CACHE = "known_servers.json"
FICHIER_ETAT = "tracker_state.json"
TAILLE_MAX_DETAIL_OCTETS = 20 * 1024 * 1024
MAX_POINTS_HISTORIQUE_CUSTOM = 672
JOURS_HISTORIQUE_CUSTOM = 7
INTERVALLE_HISTORIQUE_CUSTOM = timedelta(minutes=15)
TROU_MAX_HISTORIQUE_CUSTOM = timedelta(minutes=30)
EPOCH_UTC = datetime(1970, 1, 1, tzinfo=timezone.utc)
DETAIL_HEADERS = [
    "timestamp_utc", "type", "mode_ou_tags", "noeud_physique", "id",
    "nom_serveur", "createur_ou_uri", "joueurs_actifs", "capacite",
    "vues_cumulees", "horloge_serveur",
]

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Content-Type": "application/json",
    "Origin": "https://vectaria.io",
    "Referer": "https://vectaria.io",
}

SESSION = create_http_session(HEADERS)
POKI_SESSION = requests.Session()
POKI_SESSION.headers.update({
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
})
LOGGER = logging.getLogger("vectaria_tracker")
SYNTH_HEADERS = [
    "date_locale", "heure_locale", "timestamp_utc", "total_joueurs",
    "joueurs_officiels", "joueurs_custom", "peaceful_j", "survival_j",
    "creative_j", "instances_officielles", "noeuds_physiques",
    "capacite_totale", "taux_remplissage_pct", "vues_cumulees_custom",
    "sessions_custom_delta", "taux_remplissage_officiels_pct",
    "taux_remplissage_custom_pct",
    "poki_realtime_users",
]


def interroger_poki():
    try:
        response = POKI_SESSION.get(
            POKI_API_URL,
            params={"game_ids": POKI_GAME_ID},
            timeout=8,
        )
        response.raise_for_status()
        data = response.json()
        users = data.get("users") if isinstance(data, dict) else None
        value = users.get(POKI_GAME_ID) if isinstance(users, dict) else None
        if isinstance(value, int) and not isinstance(value, bool):
            return value
        LOGGER.warning("Réponse Poki sans valeur entière pour le jeu %s.", POKI_GAME_ID)
    except (requests.RequestException, ValueError, TypeError, AttributeError) as error:
        LOGGER.warning("Échec temporaire de lecture de l'audience Poki : %s", error)
    return ""


def extraire_noeud(uri):
    if uri.startswith("gs-guests-") and "." in uri:
        return uri.split(".")[0].replace("gs-guests-", "")
    return "INCONNU"


def est_refus_ou_timeout(error):
    if isinstance(error, requests.Timeout):
        return True
    if not isinstance(error, requests.ConnectionError):
        return False
    message = str(error).lower()
    return (
        "connection refused" in message
        or "actively refused" in message
        or "winerror 10061" in message
        or ("connexion" in message and "refus" in message)
    )


def interroger_serveur_officiel(uri, info):
    reponse_recue = False
    try:
        response = SESSION.get(
            f"https://{uri}?t={int(time.time() * 1000)}",
            timeout=(15, 15),
        )
        reponse_recue = True
        if not response.ok:
            LOGGER.warning("Réponse HTTP %s du serveur officiel %s", response.status_code, uri)
            return uri, None, response.status_code in (404, 410), False, True
        data = response.json()
        if data.get("shuttingDown") is True:
            return uri, None, True, False, True
        return uri, {
            "online": int(data.get("online", 0)),
            "limit": int(data.get("limit", 0)),
            "instanceId": data.get("instanceId", ""),
            "serverTime": data.get("ping", ""),
            "mode": info.get("mode", "unknown"),
            "serverName": info.get("serverName") or data.get("instanceId") or uri,
            "noeud": extraire_noeud(uri),
        }, False, False, True
    except (requests.ConnectionError, requests.Timeout) as error:
        LOGGER.warning("Échec temporaire de lecture du serveur officiel %s : %s", uri, error)
        return uri, None, False, est_refus_ou_timeout(error), reponse_recue
    except (requests.RequestException, ValueError, TypeError, AttributeError) as error:
        LOGGER.warning("Échec temporaire de lecture du serveur officiel %s : %s", uri, error)
        return uri, None, False, False, reponse_recue


def lire_derniere_valeur_synthese(colonne):
    if not os.path.isfile(CSV_SYNTHESE_20M):
        return None
    valeur = None
    with open(CSV_SYNTHESE_20M, "r", newline="", encoding="utf-8") as file:
        for ligne in csv.DictReader(file):
            valeur = ligne.get(colonne)
    try:
        return int(valeur) if valeur not in (None, "") else None
    except ValueError:
        LOGGER.warning("Valeur précédente invalide pour %s : %r", colonne, valeur)
        return None


def parser_timestamp_utc(value):
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment.astimezone(timezone.utc)


def date_timestamp(value):
    moment = parser_timestamp_utc(value)
    if moment is not None:
        return moment.strftime("%Y-%m-%d")
    return "inconnue"


def faire_pivoter_csv_detail():
    if not os.path.isfile(CSV_DETAIL_SERVEURS):
        return
    if os.path.getsize(CSV_DETAIL_SERVEURS) < TAILLE_MAX_DETAIL_OCTETS:
        return

    premier_timestamp = ""
    dernier_timestamp = ""
    with open(CSV_DETAIL_SERVEURS, "r", newline="", encoding="utf-8-sig") as file:
        for row in csv.DictReader(file):
            timestamp = row.get("timestamp_utc", "")
            if timestamp:
                if not premier_timestamp:
                    premier_timestamp = timestamp
                dernier_timestamp = timestamp

    debut = date_timestamp(premier_timestamp)
    fin = date_timestamp(dernier_timestamp)
    base = f"vectaria_full_stats_{debut}_au_{fin}"
    archive_path = os.path.join(os.path.dirname(os.path.abspath(CSV_DETAIL_SERVEURS)), f"{base}.csv")
    suffix = 1
    while os.path.exists(archive_path):
        archive_path = os.path.join(
            os.path.dirname(os.path.abspath(CSV_DETAIL_SERVEURS)),
            f"{base}_{suffix}.csv",
        )
        suffix += 1

    os.rename(CSV_DETAIL_SERVEURS, archive_path)
    with open(CSV_DETAIL_SERVEURS, "w", newline="", encoding="utf-8") as file:
        csv.writer(file).writerow(DETAIL_HEADERS)
    LOGGER.info("Rotation du CSV détaillé : %s", archive_path)


def arrondir_creneau_custom(moment, vers_le_haut=False):
    secondes = int((moment - EPOCH_UTC).total_seconds())
    largeur = int(INTERVALLE_HISTORIQUE_CUSTOM.total_seconds())
    if vers_le_haut:
        secondes = ((secondes + largeur - 1) // largeur) * largeur
    else:
        secondes = ((secondes + largeur // 2) // largeur) * largeur
    return EPOCH_UTC + timedelta(seconds=secondes)


def fichiers_csv_detail_chronologiques():
    dossier = os.path.dirname(os.path.abspath(CSV_DETAIL_SERVEURS))
    chemins = glob.glob(os.path.join(dossier, "vectaria_full_stats*.csv"))

    def premier_timestamp(chemin):
        with open(chemin, "r", newline="", encoding="utf-8-sig") as file:
            for row in csv.DictReader(file):
                moment = parser_timestamp_utc(row.get("timestamp_utc"))
                if moment is not None:
                    return moment
        return datetime.max.replace(tzinfo=timezone.utc)

    return sorted(chemins, key=lambda chemin: (premier_timestamp(chemin), chemin.casefold()))


def construire_historique_custom_initial(maintenant=None):
    maintenant = maintenant or datetime.now(timezone.utc)
    cutoff = maintenant - timedelta(days=JOURS_HISTORIQUE_CUSTOM)
    debut_creneaux = arrondir_creneau_custom(cutoff, vers_le_haut=True)
    fin_creneaux = arrondir_creneau_custom(maintenant)
    snapshots = {}
    capacities = {}

    for chemin in fichiers_csv_detail_chronologiques():
        with open(chemin, "r", newline="", encoding="utf-8-sig") as file:
            for row in csv.DictReader(file):
                moment = parser_timestamp_utc(row.get("timestamp_utc"))
                if moment is None or moment < cutoff or moment > maintenant:
                    continue
                snapshot = snapshots.setdefault(moment, {})
                if (row.get("type") or "").lower() != "custom":
                    continue
                name = row.get("nom_serveur") or row.get("id")
                if not name:
                    continue
                try:
                    players = int(row.get("joueurs_actifs") or 0)
                except (TypeError, ValueError):
                    players = None
                try:
                    capacity = int(row.get("capacite") or 0)
                except (TypeError, ValueError):
                    capacity = None
                snapshot[name] = players
                if capacity is not None and capacity > 0:
                    capacities[name] = max(capacities.get(name, 0), capacity)

    if not snapshots:
        return {"timestamps": [], "servers": {}}

    slot_snapshots = {}
    slot_distances = {}
    for moment, snapshot in sorted(snapshots.items()):
        slot = arrondir_creneau_custom(moment)
        if slot < debut_creneaux or slot > fin_creneaux:
            continue
        distance = abs((moment - slot).total_seconds())
        if slot not in slot_snapshots or distance < slot_distances[slot]:
            slot_snapshots[slot] = snapshot
            slot_distances[slot] = distance
    if not slot_snapshots:
        return {"timestamps": [], "servers": {}}

    debut = min(slot_snapshots)
    fin = max(slot_snapshots)
    nombre_creneaux = int(
        (fin - debut).total_seconds()
        / INTERVALLE_HISTORIQUE_CUSTOM.total_seconds()
    ) + 1
    if nombre_creneaux > MAX_POINTS_HISTORIQUE_CUSTOM:
        debut = fin - INTERVALLE_HISTORIQUE_CUSTOM * (MAX_POINTS_HISTORIQUE_CUSTOM - 1)
        nombre_creneaux = MAX_POINTS_HISTORIQUE_CUSTOM
    timestamps = [
        (debut + INTERVALLE_HISTORIQUE_CUSTOM * index).isoformat()
        for index in range(nombre_creneaux)
    ]
    server_names = {
        name
        for snapshot in slot_snapshots.values()
        for name in snapshot
    }
    servers = {
        name: {
            "players": [
                slot_snapshots.get(debut + INTERVALLE_HISTORIQUE_CUSTOM * index, {}).get(name)
                for index in range(nombre_creneaux)
            ],
            "capacity": capacities.get(name),
        }
        for name in server_names
    }
    return {"timestamps": timestamps, "servers": servers}


def historique_custom_valide(history):
    if not isinstance(history, dict):
        return False
    timestamps = history.get("timestamps")
    servers = history.get("servers")
    if (
        not isinstance(timestamps, list)
        or not isinstance(servers, dict)
        or any(not isinstance(timestamp, str) for timestamp in timestamps)
    ):
        return False
    for server in servers.values():
        if (
            not isinstance(server, dict)
            or not isinstance(server.get("players"), list)
            or len(server["players"]) != len(timestamps)
            or (
                server.get("capacity") is not None
                and (
                    not isinstance(server["capacity"], (int, float))
                    or isinstance(server["capacity"], bool)
                )
            )
            or any(
                value is not None and (
                    not isinstance(value, (int, float)) or isinstance(value, bool)
                )
                for value in server["players"]
            )
        ):
            return False
    return True


def historique_custom_a_reconstruire(history):
    if not historique_custom_valide(history):
        return True
    timestamps = history["timestamps"]
    if not timestamps:
        return False
    instants = [parser_timestamp_utc(timestamp) for timestamp in timestamps]
    if any(moment is None for moment in instants):
        return True
    largeur = INTERVALLE_HISTORIQUE_CUSTOM
    for index, moment in enumerate(instants):
        if timestamps[index] != moment.isoformat():
            return True
        if int((moment - EPOCH_UTC).total_seconds()) % int(largeur.total_seconds()):
            return True
        if index:
            ecart = moment - instants[index - 1]
            if ecart > TROU_MAX_HISTORIQUE_CUSTOM or ecart != largeur:
                return True
    return False


def charger_historique_custom():
    if not os.path.isfile(FICHIER_HISTORIQUE_CUSTOM):
        history = construire_historique_custom_initial()
        sauvegarder_json(FICHIER_HISTORIQUE_CUSTOM, history)
        return history
    history = charger_json(FICHIER_HISTORIQUE_CUSTOM, {})
    if historique_custom_a_reconstruire(history):
        LOGGER.warning(
            "Historique custom invalide ou avec des créneaux manquants; "
            "reconstruction depuis les CSV détaillés des 7 derniers jours."
        )
        history = construire_historique_custom_initial()
        sauvegarder_json(FICHIER_HISTORIQUE_CUSTOM, history)
    return history


def mettre_a_jour_historique_custom(history, timestamp_utc, lignes):
    moment_actuel = parser_timestamp_utc(timestamp_utc)
    if moment_actuel is None:
        raise ValueError(f"Timestamp invalide pour l'historique custom : {timestamp_utc!r}")
    if not history["timestamps"] or historique_custom_a_reconstruire(history):
        history = construire_historique_custom_initial(maintenant=moment_actuel)
        sauvegarder_json(FICHIER_HISTORIQUE_CUSTOM, history)
        return

    timestamps = history["timestamps"]
    servers = history["servers"]
    dernier = parser_timestamp_utc(timestamps[-1])
    slot_actuel = arrondir_creneau_custom(moment_actuel)
    if slot_actuel < dernier or slot_actuel - dernier > TROU_MAX_HISTORIQUE_CUSTOM:
        history = construire_historique_custom_initial(maintenant=moment_actuel)
        sauvegarder_json(FICHIER_HISTORIQUE_CUSTOM, history)
        return

    while dernier < slot_actuel:
        dernier += INTERVALLE_HISTORIQUE_CUSTOM
        timestamps.append(dernier.isoformat())
        for server in servers.values():
            server["players"].append(None)
    index = timestamps.index(slot_actuel.isoformat())
    for server in servers.values():
        server["players"][index] = None

    for row in lignes:
        if row[1] != "custom":
            continue
        name = row[5] or row[4]
        if not name:
            continue
        try:
            players = int(row[7])
        except (TypeError, ValueError):
            players = None
        try:
            capacity = int(row[8])
        except (TypeError, ValueError):
            capacity = None
        if name not in servers:
            servers[name] = {"players": [None] * len(timestamps), "capacity": None}
        servers[name]["players"][index] = players
        if capacity is not None and capacity > 0:
            prior_capacity = servers[name].get("capacity")
            servers[name]["capacity"] = max(prior_capacity or 0, capacity)

    cutoff = moment_actuel - timedelta(days=JOURS_HISTORIQUE_CUSTOM)
    indices_conserves = [
        index for index, value in enumerate(timestamps)
        if parser_timestamp_utc(value) >= cutoff
    ]
    timestamps[:] = [timestamps[index] for index in indices_conserves]
    for server in servers.values():
        server["players"][:] = [server["players"][index] for index in indices_conserves]
    excess = len(timestamps) - MAX_POINTS_HISTORIQUE_CUSTOM
    if excess > 0:
        del timestamps[:excess]
        for server in servers.values():
            del server["players"][:excess]
    history["servers"] = {
        name: server
        for name, server in servers.items()
        if any(value is not None for value in server["players"])
    }
    sauvegarder_json(FICHIER_HISTORIQUE_CUSTOM, history)


def collecter_serveurs():
    configure_logging()
    debut = time.perf_counter()
    maintenant_utc = datetime.now(timezone.utc)
    maintenant_loc = datetime.now()
    timestamp_utc = maintenant_utc.isoformat()
    LOGGER.info("Relevé serveurs et joueurs.")
    poki_realtime_users = interroger_poki()

    lignes = []
    cache_officiels = charger_json(FICHIER_CACHE, {})
    if not isinstance(cache_officiels, dict):
        LOGGER.warning("Cache des serveurs invalide; utilisation d'un cache vide.")
        cache_officiels = {}
    else:
        cache_officiels = {
            uri: info for uri, info in cache_officiels.items()
            if isinstance(uri, str) and isinstance(info, dict)
        }
        for info in cache_officiels.values():
            compteur = info.get("echecs_consecutifs", 0)
            try:
                compteur = int(compteur)
            except (TypeError, ValueError):
                LOGGER.warning(
                    "Compteur echecs_consecutifs invalide dans le cache (%r); remise à zéro.",
                    compteur,
                )
                compteur = 0
            if compteur < 0:
                LOGGER.warning(
                    "Compteur echecs_consecutifs négatif dans le cache (%r); remise à zéro.",
                    compteur,
                )
                compteur = 0
            info["echecs_consecutifs"] = compteur
    vues_custom_totales = None

    try:
        response = SESSION.get(f"{API_BASE}/games", timeout=(15, 15))
        response.raise_for_status()
        serveurs_custom = response.json()
        if not isinstance(serveurs_custom, list):
            raise ValueError("La réponse /games doit être une liste.")
        if any(not isinstance(serveur, dict) for serveur in serveurs_custom):
            raise ValueError("Chaque élément /games doit être un objet.")
        vues_custom_totales = 0
        for serveur in serveurs_custom:
            stats = serveur.get("serverStats", {})
            owner = serveur.get("owner") or {}
            vues = int(serveur.get("viewsCount", 0))
            vues_custom_totales += vues
            lignes.append([
                timestamp_utc, "custom", ",".join(serveur.get("tags", [])), "CUSTOM",
                serveur.get("shortId"), serveur.get("name"), owner.get("nickname", ""),
                int(stats.get("playersCount", 0)), int(stats.get("playersCapacity", 0)),
                vues, "",
            ])
    except (requests.RequestException, ValueError, TypeError, AttributeError) as error:
        vues_custom_totales = None
        LOGGER.warning(
            "Échec de collecte de /games; poursuite avec les serveurs officiels en cache : %s",
            error,
        )

    nouveaux_ajoutes = 0
    for nom_mode, api_mode in MODES_OFFICIELS.items():
        exclus = [
            info["serverName"] for info in cache_officiels.values()
            if info.get("mode") == nom_mode and info.get("serverName")
        ]
        doublons = 0
        for _ in range(DECOUVERTES_PAR_CYCLE):
            try:
                corps = {"mode": api_mode}
                if exclus:
                    corps["excludeServers"] = exclus[-5:]
                response = SESSION.post(
                    f"{API_BASE}/games/getGuestServer",
                    json=corps,
                    timeout=(15, 15),
                )
                response.raise_for_status()
                data = response.json()
                uri = data.get("uri")
                server_name = data.get("serverName", "")
                if server_name and server_name not in exclus:
                    exclus.append(server_name)
                if uri and uri not in cache_officiels:
                    cache_officiels[uri] = {
                        "mode": nom_mode,
                        "serverName": server_name,
                        "echecs_consecutifs": 0,
                    }
                    nouveaux_ajoutes += 1
                    doublons = 0
                else:
                    doublons += 1
                    if doublons >= 2:
                        break
            except (requests.RequestException, ValueError, TypeError, AttributeError) as error:
                LOGGER.warning("Échec de découverte de serveurs %s : %s", nom_mode, error)
                break
            finally:
                time.sleep(random.uniform(1.5, 3.5))

    uris_a_supprimer = []
    noeuds_actifs = set()
    stats_modes = {"peaceful": [0, 0], "survival": [0, 0], "creative": [0, 0]}

    with ThreadPoolExecutor(max_workers=15) as pool:
        futures = [
            pool.submit(interroger_serveur_officiel, uri, info)
            for uri, info in list(cache_officiels.items())
        ]
        for future in as_completed(futures):
            uri, result, serveur_ferme, echec_reseau, reponse_recue = future.result()
            info = cache_officiels[uri]
            if echec_reseau:
                info["echecs_consecutifs"] += 1
                if info["echecs_consecutifs"] >= 3:
                    uris_a_supprimer.append(uri)
                continue
            if reponse_recue:
                info["echecs_consecutifs"] = 0
            if result is None:
                if serveur_ferme:
                    uris_a_supprimer.append(uri)
                continue
            mode = result["mode"]
            if mode in stats_modes:
                stats_modes[mode][0] += result["online"]
                stats_modes[mode][1] += 1
            noeuds_actifs.add(result["noeud"])
            lignes.append([
                timestamp_utc, "official", mode, result["noeud"],
                result["instanceId"] or result["serverName"], result["serverName"], uri,
                result["online"], result["limit"], "", result["serverTime"],
            ])

    for uri in uris_a_supprimer:
        cache_officiels.pop(uri, None)
    sauvegarder_json(FICHIER_CACHE, cache_officiels)

    historique_custom = charger_historique_custom()
    faire_pivoter_csv_detail()
    existe_detail = os.path.isfile(CSV_DETAIL_SERVEURS)
    with open(CSV_DETAIL_SERVEURS, mode="a", newline="", encoding="utf-8") as file:
        writer = csv.writer(file)
        if not existe_detail or os.path.getsize(CSV_DETAIL_SERVEURS) == 0:
            writer.writerow(DETAIL_HEADERS)
        writer.writerows(lignes)
    mettre_a_jour_historique_custom(historique_custom, timestamp_utc, lignes)

    nb_custom = sum(int(ligne[7]) for ligne in lignes if ligne[1] == "custom")
    cap_custom = sum(int(ligne[8]) for ligne in lignes if ligne[1] == "custom")
    nb_off = sum(int(ligne[7]) for ligne in lignes if ligne[1] == "official")
    cap_off = sum(int(ligne[8]) for ligne in lignes if ligne[1] == "official")
    total_joueurs = nb_custom + nb_off
    total_cap = cap_custom + cap_off
    taux_remplissage = round(total_joueurs / total_cap * 100, 1) if total_cap > 0 else 0.0
    taux_officiels = round(nb_off / cap_off * 100, 1) if cap_off > 0 else 0.0
    taux_custom = round(nb_custom / cap_custom * 100, 1) if cap_custom > 0 else 0.0

    ensure_csv_schema(CSV_SYNTHESE_20M, SYNTH_HEADERS)
    existe_synth = os.path.isfile(CSV_SYNTHESE_20M)
    vues_precedentes = lire_derniere_valeur_synthese("vues_cumulees_custom")
    sessions_custom_delta = (
        vues_custom_totales - vues_precedentes
        if vues_custom_totales is not None and vues_precedentes is not None
        else ""
    )
    with open(CSV_SYNTHESE_20M, mode="a", newline="", encoding="utf-8") as file:
        writer = csv.writer(file)
        if not existe_synth:
            writer.writerow(SYNTH_HEADERS)
        writer.writerow([
            maintenant_loc.strftime("%Y-%m-%d"), maintenant_loc.strftime("%H:%M:%S"),
            timestamp_utc, total_joueurs, nb_off, nb_custom,
            stats_modes["peaceful"][0], stats_modes["survival"][0], stats_modes["creative"][0],
            sum(values[1] for values in stats_modes.values()), len(noeuds_actifs),
            total_cap, taux_remplissage,
            vues_custom_totales if vues_custom_totales is not None else "",
            sessions_custom_delta, taux_officiels, taux_custom,
            poki_realtime_users,
        ])

    duree_sec = time.perf_counter() - debut
    resume = " | ".join(
        f"{mode}: {values[0]}j ({values[1]} inst.)"
        for mode, values in stats_modes.items()
    )
    LOGGER.info(
        "Terminé en %.1fs (+%s nouv. / -%s purgés) | %s nœuds",
        duree_sec, nouveaux_ajoutes, len(uris_a_supprimer), len(noeuds_actifs),
    )
    LOGGER.info(
        "Officiels : %sj [%s] | Custom : %sj | TOTAL : %sj (%.1f%% plein)",
        nb_off, resume, nb_custom, total_joueurs, taux_remplissage,
    )
    return duree_sec


def verifier_et_lancer_skins():
    configure_logging()
    maintenant = datetime.now(timezone.utc)
    aujourd_hui = maintenant.strftime("%Y-%m-%d")
    etat = charger_json(FICHIER_ETAT, {})
    if not isinstance(etat, dict):
        LOGGER.warning("État du tracker invalide; réinitialisation de l'état quotidien.")
        etat = {}
    if (
        (maintenant.hour, maintenant.minute) >= HEURE_SCAN_SKINS
        and etat.get("dernier_scan_skins") != aujourd_hui
    ):
        if scanner_skins_quotidien():
            etat["dernier_scan_skins"] = aujourd_hui
            sauvegarder_json(FICHIER_ETAT, etat)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Collecte les métriques Vectaria.")
    parser.add_argument(
        "--once",
        action="store_true",
        help="Effectuer un seul relevé, vérifier le scan quotidien, puis quitter.",
    )
    args = parser.parse_args(argv)

    configure_logging()
    LOGGER.info(
        "Démarrage Vectaria Master (cycle : %s min | skins : quotidien après 00h05 UTC).",
        INTERVALLE_CIBLE_MIN,
    )
    if args.once:
        collecter_serveurs()
        verifier_et_lancer_skins()
        LOGGER.info("Exécution unique terminée.")
        return 0

    try:
        while True:
            duree_sec = collecter_serveurs()
            debut_skins = time.perf_counter()
            verifier_et_lancer_skins()
            duree_totale_sec = duree_sec + (time.perf_counter() - debut_skins)
            duree_totale_min = duree_totale_sec / 60.0

            if duree_totale_min > INTERVALLE_CIBLE_MIN:
                delai_sec = duree_totale_sec + (MALUS_DEPASSEMENT_MIN * 60)
                raison = f"cycle > {INTERVALLE_CIBLE_MIN} min (+{MALUS_DEPASSEMENT_MIN} min)"
            else:
                delai_sec = max(10, (INTERVALLE_CIBLE_MIN * 60) - duree_totale_sec)
                raison = f"cycle standard {INTERVALLE_CIBLE_MIN} min"

            prochain = (datetime.now() + timedelta(seconds=delai_sec)).strftime("%H:%M:%S")
            LOGGER.info(
                "Prochain relevé à %s (attente : %.1f min — %s)",
                prochain, delai_sec / 60, raison,
            )
            time.sleep(delai_sec)
    except KeyboardInterrupt:
        LOGGER.info("Arrêt propre de Vectaria Master.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
