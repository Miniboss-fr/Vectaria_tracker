import argparse
import csv
import json
import statistics
import threading
import webbrowser
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse


WORKSPACE = Path(__file__).resolve().parent
OUTPUT_FILE = WORKSPACE / "dashboard.html"


def read_csv(filename, required_columns):
    path = WORKSPACE / filename
    if not path.is_file():
        raise FileNotFoundError(f"CSV requis introuvable : {path}")
    with path.open("r", newline="", encoding="utf-8-sig") as file:
        reader = csv.DictReader(file)
        headers = set(reader.fieldnames or [])
        missing = sorted(set(required_columns) - headers)
        if missing:
            raise ValueError(f"{filename} ne contient pas les colonnes : {', '.join(missing)}")
        return list(reader)


def load_custom_history():
    path = WORKSPACE / "custom_history.json"
    if not path.is_file():
        return {"timestamps": [], "servers": {}}
    try:
        with path.open("r", encoding="utf-8") as file:
            history = json.load(file)
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f"Historique des serveurs custom invalide : {path}") from error
    timestamps = history.get("timestamps") if isinstance(history, dict) else None
    servers = history.get("servers") if isinstance(history, dict) else None
    if (
        not isinstance(timestamps, list)
        or not isinstance(servers, dict)
        or any(not isinstance(timestamp, str) for timestamp in timestamps)
    ):
        raise ValueError(f"Structure incorrecte dans l'historique custom : {path}")
    for name, server in servers.items():
        if (
            not isinstance(name, str)
            or not isinstance(server, dict)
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
                value is not None
                and (not isinstance(value, (int, float)) or isinstance(value, bool))
                for value in server["players"]
            )
        ):
            raise ValueError(f"Série de joueurs incorrecte dans l'historique custom : {name}")
    return history


def as_number(row, field):
    value = row.get(field)
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def load_store_cache():
    for filename in ("vectaria_store_latest.json", "vectaria_store.json"):
        path = WORKSPACE / filename
        if not path.is_file():
            continue
        with path.open("r", encoding="utf-8") as file:
            try:
                skins = json.load(file)
            except json.JSONDecodeError as error:
                raise ValueError(f"Cache boutique JSON invalide : {path}") from error
        if not isinstance(skins, list) or any(not isinstance(skin, dict) for skin in skins):
            raise ValueError(f"Le cache boutique doit contenir une liste d'objets : {path}")
        return skins
    return []


def parse_skin_created_at(skin):
    value = skin.get("createdAt")
    if not isinstance(value, str) or not value:
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def build_store_insights(skins, daily_rows, now=None):
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now = now.astimezone(timezone.utc)
    recent_cutoff = now - timedelta(days=30)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

    creator_names = {}
    recent_creators = set()
    recent_creator_skin_counts = Counter()
    recent_creator_latest_skins = {}
    month_creators = Counter()
    recent_skins = []
    historical_creators = set()
    catalog_price_counts = Counter()
    for skin in skins:
        creator = skin.get("creator")
        if not isinstance(creator, dict):
            creator = {}
        creator_id = creator.get("_id") or creator.get("nickname")
        creator_name = creator.get("nickname") or "Unknown"
        if creator_id:
            historical_creators.add(str(creator_id))
            creator_names[str(creator_id)] = creator_name

        price = skin.get("price")
        if isinstance(price, (int, float)) and not isinstance(price, bool):
            if price == 0:
                catalog_price_counts["free"] += 1
            elif 0 < price <= 50:
                catalog_price_counts["accessible"] += 1
            elif price > 50:
                catalog_price_counts["prestige"] += 1

        created_at = parse_skin_created_at(skin)
        if created_at is None or created_at > now:
            continue
        if created_at >= recent_cutoff:
            recent_skins.append(skin)
            if creator_id:
                creator_key = str(creator_id)
                recent_creators.add(creator_key)
                recent_creator_skin_counts[creator_key] += 1
                previous = recent_creator_latest_skins.get(creator_key)
                if previous is None or created_at > previous["created_at"]:
                    preview_url = skin.get("previewUrl")
                    recent_creator_latest_skins[creator_key] = {
                        "created_at": created_at,
                        "skin_name": str(skin.get("name") or "Untitled skin"),
                        "preview_url": preview_url if isinstance(preview_url, str) else "",
                    }
        if created_at >= month_start and creator_id:
            month_creators[str(creator_id)] += 1

    recent_prices = [
        float(skin["price"])
        for skin in recent_skins
        if isinstance(skin.get("price"), (int, float))
        and not isinstance(skin.get("price"), bool)
    ]
    recent_3d = sum(
        1
        for skin in recent_skins
        if isinstance(skin.get("modelUrl"), str)
        and urlparse(skin["modelUrl"]).path.lower().endswith(".glb")
    )
    latest_daily = max(
        daily_rows,
        key=lambda row: row.get("date_locale", ""),
        default={},
    )
    historical_creator_count = as_number(latest_daily, "createurs_uniques")
    if historical_creator_count is None:
        historical_creator_count = len(historical_creators) if skins else None
    active_creators_3plus = sum(
        1 for count in recent_creator_skin_counts.values() if count >= 3
    )
    active_creators_3plus_pct = (
        active_creators_3plus / len(recent_creators) * 100
        if recent_creators else None
    )
    priced_catalog_count = sum(catalog_price_counts.values())
    top_creator_id = (
        month_creators.most_common(1)[0][0] if month_creators else None
    )
    ranked_creators = sorted(
        recent_creator_skin_counts.items(),
        key=lambda item: (
            -item[1],
            creator_names.get(item[0], "").casefold(),
        ),
    )[:10]
    top_creators = []
    for creator_id, count in ranked_creators:
        latest_skin = recent_creator_latest_skins.get(creator_id, {})
        top_creators.append({
            "name": creator_names.get(creator_id, "Unknown creator"),
            "skins": count,
            "latest_skin_name": latest_skin.get("skin_name", ""),
            "preview_url": latest_skin.get("preview_url", ""),
        })

    return {
        "active_creators_30d": len(recent_creators) if skins else None,
        "historical_creators": historical_creator_count,
        "active_creators_3plus_count": active_creators_3plus if skins else None,
        "active_creators_3plus_pct": active_creators_3plus_pct,
        "skins_per_week_30d": len(recent_skins) * 7 / 30 if skins else None,
        "share_3d_30d_pct": recent_3d / len(recent_skins) * 100 if recent_skins else None,
        "median_price_30d": statistics.median(recent_prices) if recent_prices else None,
        "catalog_price_shares": {
            band: (
                catalog_price_counts.get(band, 0) / priced_catalog_count * 100
                if priced_catalog_count else None
            )
            for band in ("free", "accessible", "prestige")
        },
        "priced_catalog_count": priced_catalog_count,
        "top_creator_month": creator_names.get(top_creator_id) if top_creator_id else None,
        "top_creator_month_skins": month_creators.get(top_creator_id) if top_creator_id else None,
        "top_creators_30d": top_creators,
        "recent_skin_count": len(recent_skins) if skins else None,
    }


def parse_timestamp(row):
    timestamp = row.get("timestamp_utc", "")
    if timestamp:
        try:
            moment = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
            moment = moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment
            return moment.astimezone(timezone.utc)
        except ValueError:
            pass
    try:
        return datetime.fromisoformat(
            f"{row.get('date_locale', '')}T{row.get('heure_locale', '00:00:00')}"
        ).astimezone(timezone.utc)
    except ValueError:
        return None


def detect_maintenance_events(samples):
    events = []
    was_active = False
    for sample in sorted(samples, key=lambda value: value["timestamp"]):
        is_active = (
            sample["instances_officielles"] is not None
            and sample["instances_officielles"] < 5
            and sample["joueurs_custom"] is not None
            and sample["joueurs_custom"] > 0
        )
        if is_active and not was_active:
            events.append({"timestamp": sample["timestamp"]})
        was_active = is_active
    return list(reversed(events[-5:]))


def build_dashboard_data():
    summary = read_csv(
        "vectaria_synthese_20m.csv",
        (
            "date_locale", "heure_locale", "timestamp_utc", "total_joueurs",
            "joueurs_officiels", "joueurs_custom", "instances_officielles",
            "noeuds_physiques", "capacite_totale",
        ),
    )
    details = read_csv(
        "vectaria_full_stats.csv",
        (
            "timestamp_utc", "type", "id", "nom_serveur", "joueurs_actifs",
            "capacite",
        ),
    )
    store_rows = read_csv(
        "vectaria_store_daily.csv",
        (
            "date_locale", "total_skins", "nouveaux_skins_24h",
            "skins_2d_body", "skins_3d_glb",
        ),
    )
    store_skins = load_store_cache()
    store_insights = build_store_insights(store_skins, store_rows)

    capacities_by_timestamp = defaultdict(lambda: {
        "official": {"players": 0.0, "capacity": 0.0},
        "custom": {"players": 0.0, "capacity": 0.0},
    })
    servers_by_timestamp = defaultdict(list)
    for row in details:
        kind = (row.get("type") or "").lower()
        if kind not in ("official", "custom"):
            continue
        players = as_number(row, "joueurs_actifs")
        capacity = as_number(row, "capacite")
        if players is None:
            continue
        timestamp_key = row.get("timestamp_utc", "")
        server_name = row.get("nom_serveur") or row.get("id") or "Unknown server"
        identity = (
            row.get("createur_ou_uri")
            if kind == "official"
            else row.get("id")
        ) or row.get("id") or server_name
        servers_by_timestamp[timestamp_key].append({
            "key": f"{kind}:{identity}",
            "name": server_name,
            "kind": kind,
            "mode_or_tags": row.get("mode_ou_tags") or "N/A",
            "players": players,
            "capacity": capacity,
        })
        if capacity is not None:
            group = capacities_by_timestamp[timestamp_key][kind]
            group["players"] += players
            group["capacity"] += capacity

    samples = []
    fields = (
        "total_joueurs", "joueurs_officiels", "joueurs_custom",
        "instances_officielles", "noeuds_physiques", "capacite_totale",
        "taux_remplissage_pct", "poki_realtime_users",
    )
    for row in summary:
        moment = parse_timestamp(row)
        if moment is None:
            continue
        sample = {
            "timestamp": moment.isoformat(),
            "snapshot_key": row.get("timestamp_utc", ""),
            "date": moment.date().isoformat(),
            "time": moment.strftime("%H:%M:%S"),
            "label": (
                f"{moment.date().isoformat()} {moment.strftime('%H:%M')} UTC"
            ),
        }
        sample.update({field: as_number(row, field) for field in fields})
        if sample["capacite_totale"] is None:
            groups = capacities_by_timestamp.get(row.get("timestamp_utc", ""), {})
            sample["capacite_totale"] = sum(
                group["capacity"] for group in groups.values()
            )
        if sample["taux_remplissage_pct"] is None:
            capacity = sample["capacite_totale"] or 0
            players = sample["total_joueurs"] or 0
            sample["taux_remplissage_pct"] = (
                players / capacity * 100 if capacity > 0 else None
            )
        samples.append(sample)

    samples.sort(key=lambda sample: sample["timestamp"])
    maintenance_events = detect_maintenance_events(samples)
    if samples:
        latest_timestamp = datetime.fromisoformat(samples[-1]["timestamp"])
        cutoff_30d = latest_timestamp - timedelta(days=30)
        samples = [
            sample for sample in samples
            if datetime.fromisoformat(sample["timestamp"]) >= cutoff_30d
        ]
    instance_values = [
        sample["instances_officielles"] for sample in samples
        if sample["instances_officielles"] is not None
    ]
    median_instances = statistics.median(instance_values) if instance_values else None
    warmup_count = 0
    for sample in samples[:3]:
        instances = sample["instances_officielles"]
        sample["warmup_excluded"] = bool(
            median_instances is not None
            and instances is not None
            and instances < median_instances * 0.5
        )
        if sample["warmup_excluded"]:
            warmup_count += 1
    for sample in samples[3:]:
        sample["warmup_excluded"] = False

    visible_snapshot_keys = {
        sample["snapshot_key"] for sample in samples if sample["snapshot_key"]
    }
    snapshot_leaders = {}
    for timestamp_key, server_rows in servers_by_timestamp.items():
        if timestamp_key not in visible_snapshot_keys:
            continue
        leader = max(
            server_rows,
            key=lambda server: (server["players"], server["name"].lower()),
        )
        snapshot_leaders[timestamp_key] = {
            "name": leader["name"],
            "players": leader["players"],
        }

    server_leader_24h = None
    if samples:
        latest_moment = datetime.fromisoformat(samples[-1]["timestamp"])
        cutoff_24h = latest_moment - timedelta(hours=24)
        recent_samples = [
            sample for sample in samples
            if datetime.fromisoformat(sample["timestamp"]) >= cutoff_24h
        ]
        recent_snapshot_keys = {
            sample["snapshot_key"] for sample in recent_samples
            if sample["snapshot_key"]
        }
        server_totals = {}
        for timestamp_key in recent_snapshot_keys:
            for server in servers_by_timestamp.get(timestamp_key, []):
                stats = server_totals.setdefault(server["key"], {
                    "name_counts": Counter(),
                    "mode_counts": Counter(),
                    "kind_counts": Counter(),
                    "players_total": 0.0,
                    "players_peak": 0.0,
                    "capacity_total": 0.0,
                })
                stats["name_counts"][server["name"]] += 1
                stats["mode_counts"][server["mode_or_tags"]] += 1
                stats["kind_counts"][server["kind"]] += 1
                stats["players_total"] += server["players"]
                stats["players_peak"] = max(stats["players_peak"], server["players"])
                if server["capacity"] is not None:
                    stats["capacity_total"] += server["capacity"]

        if server_totals and recent_snapshot_keys:
            leader_key, leader_stats = max(
                server_totals.items(),
                key=lambda item: (
                    item[1]["players_total"] / len(recent_snapshot_keys),
                    item[1]["name_counts"].most_common(1)[0][0].lower(),
                ),
            )
            server_leader_24h = {
                "name": leader_stats["name_counts"].most_common(1)[0][0],
                "mode_or_tags": leader_stats["mode_counts"].most_common(1)[0][0],
                "kind": leader_stats["kind_counts"].most_common(1)[0][0],
                "average_players": leader_stats["players_total"] / len(recent_snapshot_keys),
                "peak_players": leader_stats["players_peak"],
                "fill_pct": (
                    leader_stats["players_total"] / leader_stats["capacity_total"] * 100
                    if leader_stats["capacity_total"] > 0 else None
                ),
            }

    latest_snapshot = max((row.get("timestamp_utc", "") for row in details), default="")
    latest_custom_rows = [
        row for row in details
        if row.get("timestamp_utc") == latest_snapshot
        and (row.get("type") or "").lower() == "custom"
    ]
    custom_servers = []
    for row in latest_custom_rows:
        players = as_number(row, "joueurs_actifs")
        if players is None:
            continue
        custom_servers.append({
            "id": row.get("id") or "",
            "name": row.get("nom_serveur") or row.get("id") or "Unknown server",
            "players": players,
            "capacity": as_number(row, "capacite"),
            "creator": row.get("createur_ou_uri") or "N/A",
            "mode_or_tags": row.get("mode_ou_tags") or "N/A",
            "views": as_number(row, "vues_cumulees"),
        })
    total_custom_players = sum(server["players"] for server in custom_servers)
    custom_servers.sort(key=lambda server: (-server["players"], server["name"].lower()))
    top3 = custom_servers[:3]
    top3_players = sum(server["players"] for server in top3)
    for server in custom_servers:
        server["share_pct"] = (
            round(server["players"] / total_custom_players * 100, 1)
            if total_custom_players > 0 else None
        )
        server["fill_pct"] = (
            server["players"] / server["capacity"] * 100
            if server["capacity"] and server["capacity"] > 0 else None
        )
    concentration_pct = (
        round(top3_players / total_custom_players * 100, 1)
        if total_custom_players > 0 else None
    )

    store_history = []
    for row in sorted(store_rows, key=lambda value: value.get("date_locale", "")):
        store_history.append({
            "date": row.get("date_locale", ""),
            "total_skins": as_number(row, "total_skins"),
            "new_skins": as_number(row, "nouveaux_skins_24h"),
            "skins_2d": as_number(row, "skins_2d_body"),
            "skins_3d": as_number(row, "skins_3d_glb"),
        })

    latest_skins = sorted(
        store_skins,
        key=lambda skin: parse_skin_created_at(skin)
        or datetime.min.replace(tzinfo=timezone.utc),
        reverse=True,
    )[:60]
    skin_explorer = []
    for skin in latest_skins:
        creator = skin.get("creator")
        if not isinstance(creator, dict):
            creator = {}
        model_url = skin.get("modelUrl")
        is_3d = (
            isinstance(model_url, str)
            and urlparse(model_url).path.lower().endswith(".glb")
        )
        skin_type = str(skin.get("type") or "").lower()
        created_at = parse_skin_created_at(skin)
        price = skin.get("price")
        skin_explorer.append({
            "name": str(skin.get("name") or "Untitled skin"),
            "creator": str(creator.get("nickname") or "Unknown creator"),
            "preview_url": skin.get("previewUrl") if isinstance(skin.get("previewUrl"), str) else "",
            "created_at": created_at.isoformat() if created_at else "",
            "type": skin_type,
            "is_3d": is_3d,
            "is_2d_body": skin_type == "body" and not is_3d,
            "price": (
                float(price)
                if isinstance(price, (int, float)) and not isinstance(price, bool)
                else None
            ),
        })

    custom_history = load_custom_history()
    dates = sorted({sample["date"] for sample in samples})
    return {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "samples": samples,
        "sample_count": len(samples),
        "coverage_start": samples[0]["label"] if samples else "No readings",
        "coverage_end": samples[-1]["label"] if samples else "No readings",
        "coverage_days": len(dates),
        "median_instances": median_instances,
        "warmup_excluded_samples": warmup_count,
        "latest_sample": samples[-1] if samples else {},
        "maintenance_events": maintenance_events,
        "snapshot_leaders": snapshot_leaders,
        "server_leader_24h": server_leader_24h,
        "custom_players": total_custom_players,
        "top3_custom": top3,
        "custom_servers": custom_servers,
        "custom_history": custom_history,
        "top3_custom_share_pct": concentration_pct,
        "store": store_history,
        "latest_store": store_history[-1] if store_history else {},
        "store_insights": store_insights,
        "skin_explorer": skin_explorer,
    }


HTML_TEMPLATE = r"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>VECTARIA.IO - LIVE MONITOR</title>
  <meta property="og:title" content="Vectaria.io — Live Server &amp; Community Monitor">
  <meta property="og:description" content="Live monitoring of Vectaria.io servers, player activity, peak hours and the community UGC skin store.">
  <meta property="og:type" content="website">
  <meta name="theme-color" content="#5b3778">
  <script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.7/dist/chart.umd.min.js" onerror="this.onerror=null;this.src='https://unpkg.com/chart.js@4.4.7/dist/chart.umd.min.js'"></script>
  <style>
    @import url('https://fonts.googleapis.com/css2?family=Nunito:wght@600;700;800;900&display=swap');
    :root {
      color-scheme: light;
      --bg: #9c6b43;
      --panel: #f7efe1;
      --panel-raised: #efe1c9;
      --line: #c59b63;
      --text: #3b2313;
      --muted: #7a5438;
      --blue: #2b6cb0;
      --cyan: #2f855a;
      --green: #46a832;
      --amber: #dd6b20;
      --purple: #6b46c1;
      --wood-shadow: #4a2e19;
      --wood-dark: #3d2516;
      --gold: #d4a64a;
    }
    * { box-sizing: border-box; }
    html, body { width: 100%; height: 100%; margin: 0; }
    body {
      overflow: hidden;
      color: var(--text);
      background-color: #855734;
      background-image:
        repeating-linear-gradient(90deg, transparent 0 142px, rgba(70, 42, 23, .34) 142px 144px, transparent 144px 286px),
        repeating-linear-gradient(180deg, #9c6b43 0 42px, #6b4426 42px 44px, #855734 44px 86px, #6b4426 86px 88px);
      font: 13px/1.35 Inter, "Segoe UI", Arial, sans-serif;
    }
    main {
      height: 100vh;
      height: 100dvh;
      display: grid;
      grid-template-rows: 58px 104px minmax(0, 1fr) auto;
      gap: 10px;
      padding: 12px;
      min-height: 0;
    }
    .header {
      position: relative;
      display: flex;
      align-items: center;
      gap: 16px;
      min-width: 0;
      border: 2px solid var(--gold);
      border-radius: 6px;
      background: var(--wood-dark);
      box-shadow: 0 4px 0 var(--wood-shadow), inset 0 1px 0 #f4d98d;
      padding: 0 8px 0 36px;
    }
    .header::before {
      content: "";
      position: absolute;
      inset: 0 auto 0 0;
      width: 28px;
      border-right: 2px solid var(--gold);
      background: repeating-linear-gradient(90deg, #5b3778 0 14px, #f5ead6 14px 28px);
    }
    h1 {
      margin: 0;
      padding: 4px 16px;
      border: 1px solid var(--gold);
      border-radius: 4px;
      color: #fff2d6;
      background-color: #3d2516;
      background-image:
        radial-gradient(circle at 7px 7px, #d4a64a 0 2px, transparent 2.5px),
        radial-gradient(circle at calc(100% - 7px) 7px, #d4a64a 0 2px, transparent 2.5px),
        radial-gradient(circle at 7px calc(100% - 7px), #d4a64a 0 2px, transparent 2.5px),
        radial-gradient(circle at calc(100% - 7px) calc(100% - 7px), #d4a64a 0 2px, transparent 2.5px);
      box-shadow: inset 0 1px 0 #80603b, 0 2px 0 #24150c;
      font-size: clamp(17px, 1.55vw, 23px);
      letter-spacing: .025em;
      white-space: nowrap;
    }
    .brand-mark {
      flex: 0 0 34px;
      width: 34px;
      height: 34px;
      display: grid;
      place-items: center;
      border: 1px solid var(--gold);
      border-radius: 5px;
      color: #f5ead6;
      background: #68432a;
      box-shadow: 0 2px 0 #24150c;
      font-size: 19px;
    }
    .live-badge, .period-control, .concentration {
      border: 2px solid #3d2516;
      border-radius: 6px;
      box-shadow: 0 3px 0 #4a2e19, inset 0 1px 0 #fff8df;
      white-space: nowrap;
    }
    .live-badge {
      display: inline-flex;
      align-items: center;
      gap: 8px;
      padding: 7px 12px;
      color: #fff9df;
      border-color: #286423;
      background: #46a832;
      font-size: 11px;
      font-weight: 750;
      letter-spacing: .04em;
    }
    .live-dot { width: 8px; height: 8px; border-radius: 50%; background: #d7f58d; box-shadow: 0 0 0 2px #286423; }
    .header-spacer { flex: 1; }
    .tracker-health, .export-button {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      min-height: 31px;
      padding: 5px 10px;
      border: 2px solid #3d2516;
      border-radius: 6px;
      color: #fff9df;
      background: #46a832;
      box-shadow: 0 3px 0 #4a2e19, inset 0 1px 0 #fff8df;
      font-size: 10px;
      font-weight: 700;
      white-space: nowrap;
    }
    .tracker-status-wrap { display: flex; flex-direction: column; align-items: center; gap: 2px; min-width: 0; }
    .last-game-update { color: #f5ead6; font-size: 8px; line-height: 1.1; text-align: center; white-space: nowrap; }
    .share-button { font: inherit; font-size: 10px; cursor: pointer; }
    .restart-history { position: relative; color: #f5ead6; font-size: 8px; line-height: 1.2; }
    .restart-history summary { cursor: pointer; font-size: 7px; font-weight: 700; line-height: 1; text-align: center; }
    .restart-history-list { display: none; position: absolute; top: calc(100% + 6px); right: 0; z-index: 20; width: 250px; max-height: 190px; overflow: auto; margin: 0; padding: 8px 8px 8px 25px; border: 2px solid #c59b63; border-radius: 5px; color: #3b2313; background: #f7efe1; box-shadow: 0 4px 0 #4a2e19; }
    .restart-history[open] .restart-history-list { display: grid; gap: 5px; }
    .restart-history-list li { padding: 3px 2px; border-bottom: 1px solid #d8c29e; }
    .tracker-health.stale { color: #3b2313; border-color: #7c561a; background: #e5b93b; }
    .export-button { color: #3b2313; border-color: #76551e; background: #e5b93b; text-decoration: none; }
    .export-button:hover { background: #f0cb58; transform: translateY(-1px); }
    .period-control { display: flex; align-items: center; gap: 8px; padding: 4px 10px; color: #3b2313; border-color: #76551e; background: #e5b93b; }
    .period-control label { color: #3b2313; font-size: 11px; font-weight: 800; }
    select {
      color: #3b2313;
      background: transparent;
      border: 0;
      outline: 0;
      padding: 5px 2px;
      font: inherit;
      cursor: pointer;
    }
    option { color: #3b2313; background: #f7efe1; }
    .kpis { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 10px; min-height: 0; }
    .kpi, .panel, .simulator {
      background: var(--panel);
      border: 2px solid #c59b63;
      border-radius: 6px;
      box-shadow: 0 4px 0 #4a2e19, inset 0 1px 0 #fffaf0;
      min-width: 0;
    }
    .kpi {
      position: relative;
      overflow: hidden;
      display: grid;
      grid-template-columns: minmax(0, 1fr) 88px;
      grid-template-rows: 19px 1fr 19px;
      align-items: center;
      column-gap: 5px;
      padding: 11px 14px;
    }
    .kpi::before { content: ""; position: absolute; inset: 0 auto 0 0; width: 2px; background: var(--accent); opacity: .8; }
    .kpi-label { color: #7a5438; font-size: 10px; font-weight: 800; letter-spacing: .08em; text-transform: uppercase; }
    .kpi-value { min-width: 0; overflow: hidden; color: var(--accent); font-size: clamp(20px, 2.15vw, 31px); font-weight: 780; line-height: 1; letter-spacing: -.035em; text-overflow: ellipsis; white-space: nowrap; }
    .kpi-sub { grid-column: 1 / -1; overflow: hidden; color: var(--accent); font-size: 10px; font-weight: 650; text-overflow: ellipsis; white-space: nowrap; opacity: .95; }
    .sparkline { grid-column: 2; grid-row: 1 / 3; width: 88px; height: 38px; justify-self: end; align-self: center; overflow: visible; }
    .sparkline polyline { fill: none; stroke: var(--accent); stroke-width: 2.4; stroke-linecap: round; stroke-linejoin: round; }
    .kpi-blue { --accent: #2b6cb0; }
    .kpi-cyan { --accent: #2f855a; }
    .kpi-amber { --accent: #dd6b20; }
    .kpi-green { --accent: #46a832; }
    .middle { display: grid; grid-template-columns: minmax(0, 3fr) minmax(330px, 2fr); gap: 10px; min-height: 0; }
    .panel { padding: 11px 13px; overflow: hidden; }
    .panel-heading { display: flex; align-items: center; gap: 9px; min-height: 24px; margin-bottom: 5px; }
    .panel-icon { color: #6b46c1; font-size: 16px; }
    h2 { margin: 0; color: #3b2313; font-size: 15px; font-weight: 730; letter-spacing: -.01em; }
    .panel-subtitle { margin-left: auto; color: var(--muted); font-size: 10px; white-space: nowrap; }
    .traffic-panel { display: flex; flex-direction: column; min-height: 0; }
    .traffic-chart-wrap { position: relative; flex: 1; min-height: 0; }
    .ugc-panel { display: grid; grid-template-rows: auto minmax(75px, 1fr) auto auto auto; min-height: 0; }
    .hourly-wrap { position: relative; min-height: 0; }
    .hourly-legend { display: flex; justify-content: center; gap: 16px; color: var(--muted); font-size: 10px; margin: -1px 0 3px; }
    .legend-item { display: inline-flex; align-items: center; gap: 6px; }
    .legend-dot { width: 8px; height: 8px; border-radius: 50%; background: var(--dot); }
    .top3-header { display: flex; align-items: center; gap: 8px; border-top: 1px solid var(--line); padding: 8px 0 5px; }
    .top3-header h3 { margin: 0; font-size: 12px; }
    .concentration { margin-left: auto; padding: 4px 9px; color: #2f6d2c; border-color: #6d984a; background: #e2edc8; font-size: 10px; font-weight: 750; }
    .top3-list { display: grid; gap: 3px; padding: 0; margin: 0 0 6px; list-style: none; }
    .top3-list li { display: grid; grid-template-columns: 19px minmax(0, 1fr) 54px; align-items: center; gap: 7px; min-height: 18px; font-size: 11px; }
    .rank { display: grid; place-items: center; width: 17px; height: 17px; border-radius: 3px; color: #fff8df; background: #6b46c1; font-size: 10px; font-weight: 800; }
    .server-name { overflow: hidden; color: #3b2313; text-overflow: ellipsis; white-space: nowrap; }
    .server-share { color: #7a5438; text-align: right; font-variant-numeric: tabular-nums; }
    .server-leader { display: grid; grid-template-columns: minmax(0, 1fr) auto; align-items: center; gap: 3px 8px; padding: 6px 8px; border: 1px solid #c59b63; border-radius: 4px; background: #efe1c9; }
    .server-leader-title { color: #7a5438; font-size: 9px; font-weight: 800; letter-spacing: .04em; text-transform: uppercase; }
    .server-leader-name { overflow: hidden; color: #3b2313; font-size: 11px; font-weight: 750; text-overflow: ellipsis; white-space: nowrap; }
    .server-leader-average { color: #2f6d2c; font-size: 11px; font-weight: 800; white-space: nowrap; }
    .server-leader-meta { grid-column: 1 / -1; overflow: hidden; color: #7a5438; font-size: 9px; text-overflow: ellipsis; white-space: nowrap; }
    .store-insights { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 5px 7px; padding-top: 6px; border-top: 1px solid var(--line); }
    .store-metric { display: grid; align-content: center; gap: 2px; min-width: 0; min-height: 29px; padding: 3px 6px; border: 1px solid #d3b88c; border-radius: 3px; background: #f2e7d4; }
    .store-metric-label { overflow: hidden; color: var(--muted); font-size: 8px; line-height: 1.1; text-overflow: ellipsis; white-space: nowrap; }
    .store-metric-value { overflow: hidden; color: #3b2313; font-size: 10px; font-weight: 700; line-height: 1.15; text-overflow: ellipsis; white-space: nowrap; }
    .store-metric-note { overflow: hidden; color: #7a5438; font-size: 8px; line-height: 1.1; text-overflow: ellipsis; white-space: nowrap; }
    .vip-estimate { grid-column: 1 / -1; margin-top: -4px; padding-left: 2px; color: #6b46c1; font-size: 9px; line-height: 1.2; }
    .simulator { display: grid; grid-template-columns: minmax(370px, .92fr) minmax(0, 1.08fr); gap: 14px; align-items: stretch; padding: 10px 13px; min-height: 0; }
    .sim-controls { display: grid; align-content: center; gap: 5px; min-width: 0; }
    .sim-title { display: flex; align-items: center; gap: 8px; margin: 0 0 1px; font-size: 14px; }
    .sim-title .panel-icon { font-size: 15px; }
    .slider-row { display: grid; grid-template-columns: 142px minmax(60px, 1fr) 64px; align-items: center; gap: 9px; min-width: 0; }
    .slider-label { color: #3b2313; font-size: 11px; white-space: nowrap; }
    input[type="range"] { width: 100%; height: 5px; margin: 0; accent-color: var(--slider-color); cursor: pointer; }
    .slider-value { padding: 4px 7px; border: 1px solid #b18a56; border-radius: 3px; color: #3b2313; background: #efe1c9; text-align: center; font-size: 10px; font-weight: 700; font-variant-numeric: tabular-nums; }
    .sim-results { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); align-content: center; gap: 9px; min-width: 0; border-left: 1px solid var(--line); padding-left: 14px; }
    .result-card { display: grid; align-content: center; gap: 9px; min-height: 92px; padding: 12px; border: 2px solid var(--result-border); border-radius: 5px; background: var(--result-bg); box-shadow: 0 3px 0 #4a2e19; }
    .result-label { color: var(--result-color); font-size: 11px; font-weight: 700; }
    .result-value { overflow: hidden; color: #3b2313; font-size: clamp(19px, 1.8vw, 27px); font-weight: 780; letter-spacing: -.03em; text-overflow: ellipsis; white-space: nowrap; }
    .result-revenue { --result-color: #2f855a; --result-border: #6b9b61; --result-bg: #e5efd8; }
    .result-cost { --result-color: #2b6cb0; --result-border: #7898bc; --result-bg: #e3ebf2; }
    .result-net { --result-color: #a05b16; --result-border: #c79a54; --result-bg: #f7e9c4; }
    .result-value-estimate { --result-color: #6b46c1; --result-border: #9781c5; --result-bg: #ece5f6; }
    .note { align-self: center; margin: 0; color: #7a5438; font-size: 9px; line-height: 1; text-align: right; }
    .investor-section[hidden] { display: none !important; }
    .investor-section { display: grid; grid-template-rows: 20px 34px minmax(184px, 1fr); gap: 8px; min-height: 0; }
    .investor-title { margin: 0; color: #fff2d6; font-size: 13px; letter-spacing: .04em; }
    .scenario-controls { display: flex; align-items: center; gap: 7px; }
    .scenario-button { padding: 5px 10px; border: 2px solid #76551e; border-radius: 4px; color: #3b2313; background: #e5b93b; box-shadow: 0 3px 0 #4a2e19, inset 0 1px 0 #fff8df; font: inherit; font-size: 10px; font-weight: 700; cursor: pointer; }
    .scenario-button:hover, .scenario-button.active { border-color: #3d2516; background: #f0cb58; }
    .scenario-button.active { color: #3b2313; }
    .investor-section .simulator { height: 100%; }
    dialog { width: min(360px, calc(100vw - 32px)); padding: 20px; border: 2px solid #c59b63; border-radius: 6px; color: #3b2313; background: #f7efe1; box-shadow: 0 5px 0 #4a2e19, 0 20px 70px #24150c99; }
    dialog::backdrop { background: #24150c99; backdrop-filter: blur(2px); }
    .secret-form { display: grid; gap: 12px; }
    .secret-form h2 { color: #3b2313; font-size: 15px; }
    .secret-form p { margin: 0; color: #7a5438; font-size: 11px; }
    .secret-form input[type="password"] { width: 100%; padding: 9px 10px; border: 1px solid #b18a56; border-radius: 3px; color: #3b2313; background: #fffaf0; font: inherit; }
    .secret-error { min-height: 14px; color: #a52d25; font-size: 10px; }
    .secret-actions { display: flex; justify-content: flex-end; gap: 8px; }
    .secret-actions button { padding: 7px 11px; border: 2px solid #76551e; border-radius: 4px; color: #3b2313; background: #e5b93b; box-shadow: 0 2px 0 #4a2e19; font: inherit; cursor: pointer; }
    .secret-actions button[type="submit"] { border-color: #286423; color: #fff9df; background: #46a832; }
    .timezone-control { display: flex; align-items: center; gap: 7px; padding: 3px 8px; border: 2px solid #76551e; border-radius: 6px; color: #3b2313; background: #e5b93b; box-shadow: 0 3px 0 #4a2e19, inset 0 1px 0 #fff8df; white-space: nowrap; }
    .timezone-control label { color: #3b2313; font-size: 9px; font-weight: 800; }
    .timezone-control select { padding: 4px 1px; font-size: 10px; }
    .tracker-health.maintenance { color: #3b2313; border-color: #76551e; background: #e5b93b; }
    .tracker-health.operational { color: #fff9df; border-color: #286423; background: #46a832; }
    .tracker-health.delayed { color: #fffaf0; border-color: #914510; background: #dd6b20; }
    .interactive-card, .top3-block { cursor: pointer; transition: transform .12s ease, box-shadow .12s ease, filter .12s ease; }
    .interactive-card:hover, .top3-block:hover { transform: translateY(-2px); filter: brightness(.985); }
    .interactive-card:focus-visible, .top3-block:focus-visible { outline: 3px solid #d4a64a; outline-offset: 2px; }
    #workshop-open::after { content: "Click to browse skins ↗"; position: absolute; right: 9px; bottom: 3px; padding-left: 4px; color: #7a5438; background: #f7efe1; font-size: 7px; font-weight: 700; }
    .top3-header { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 3px 8px; }
    .top3-header h3 { grid-column: 1; grid-row: 1; }
    .top3-header .concentration { grid-column: 2; grid-row: 1; }
    .click-hint { grid-column: 2; grid-row: 2; color: #7a5438; font-size: 8px; font-weight: 700; text-align: right; }
    .top3-block:hover .click-hint, #store-open:hover::after { color: #6b46c1; }
    .store-insights { position: relative; cursor: pointer; }
    .store-insights::after { content: "Click to browse skins ↗"; position: absolute; top: -8px; right: 5px; padding: 0 4px; color: #7a5438; background: #f7efe1; font-size: 7px; font-weight: 700; }
    .paper-modal {
      width: min(1320px, 96vw);
      max-width: 96vw;
      height: min(88dvh, 900px);
      max-height: 92dvh;
      padding: 0;
      overflow: hidden;
      border: 3px solid #c59b63;
      border-radius: 8px;
      color: #3b2313;
      background: #f7efe1;
      box-shadow: 0 7px 0 #4a2e19, 0 24px 80px #24150c99;
    }
    .paper-modal[open] { animation: parchment-open .2s ease-out both; }
    .paper-modal::backdrop { background: rgba(36, 21, 12, .62); backdrop-filter: blur(4px); }
    @keyframes parchment-open { from { opacity: 0; transform: translateY(14px) scale(.985); } to { opacity: 1; transform: translateY(0) scale(1); } }
    .modal-shell { display: grid; grid-template-rows: auto auto minmax(0, 1fr); gap: 10px; height: 100%; min-height: 0; padding: 15px; }
    .servers-modal .modal-shell { grid-template-rows: auto auto auto minmax(0, 1fr); }
    .modal-header { display: flex; align-items: flex-start; justify-content: space-between; gap: 16px; padding: 0 0 10px; border-bottom: 2px solid #c59b63; }
    .modal-header h2 { font-size: 20px; }
    .modal-header p { margin: 3px 0 0; color: #7a5438; font-size: 11px; }
    .modal-close { flex: 0 0 auto; display: grid; place-items: center; width: 32px; height: 32px; padding: 0; border: 2px solid #71241d; border-radius: 5px; color: #fff8ef; background: #c63a2d; box-shadow: 0 3px 0 #70251e; font-size: 17px; font-weight: 900; cursor: pointer; }
    .modal-close:hover { background: #a92c23; transform: translateY(-1px); }
    .modal-toolbar, .skin-toolbar { display: flex; align-items: center; gap: 10px; }
    .modal-toolbar input, .skin-toolbar input { min-width: 180px; flex: 1; padding: 8px 10px; border: 1px solid #b18a56; border-radius: 4px; color: #3b2313; background: #fffaf0; font: inherit; }
    .modal-count { color: #7a5438; font-size: 10px; font-weight: 700; white-space: nowrap; }
    .modal-table-wrap { min-height: 0; overflow: auto; border: 1px solid #c59b63; border-radius: 4px; background: #fffaf0; }
    .data-table { width: 100%; border-collapse: separate; border-spacing: 0; font-size: 11px; }
    .data-table th { position: sticky; top: 0; z-index: 1; padding: 0; border-bottom: 2px solid #c59b63; background: #efe1c9; text-align: left; }
    .data-table th button { width: 100%; padding: 9px 8px; border: 0; color: #3b2313; background: transparent; font: inherit; font-weight: 800; text-align: left; white-space: nowrap; cursor: pointer; }
    .data-table th button:hover { color: #6b46c1; background: #e8d8bd; }
    .data-table td { padding: 7px 8px; border-bottom: 1px solid #e6d6bd; color: #4a3321; vertical-align: middle; }
    .data-table tbody tr:nth-child(even) { background: #f4ead9; }
    .data-table tbody tr:hover { background: #eee0c8; }
    .server-progress { display: grid; grid-template-columns: minmax(74px, 1fr) auto; align-items: center; gap: 6px; min-width: 145px; }
    .server-select-cell { width: 42px; text-align: center !important; }
    .server-select-cell input { width: 14px; height: 14px; accent-color: #6b46c1; cursor: pointer; }
    .server-sparkline { display: block; width: 88px; height: 25px; overflow: visible; }
    .server-sparkline path { fill: none; stroke: #2f855a; stroke-width: 2; stroke-linecap: round; stroke-linejoin: round; }
    .server-comparison { display: grid; grid-template-rows: auto minmax(0, 1fr); gap: 7px; min-height: 0; padding: 8px 10px; border: 1px solid #c59b63; border-radius: 5px; background: #efe1c9; }
    .server-comparison-header { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
    .server-comparison-header h3 { margin: 0; color: #3b2313; font-size: 12px; }
    .server-compare-controls { display: flex; align-items: center; gap: 5px; }
    .server-compare-toggle { padding: 4px 7px; border: 1px solid #b18a56; border-radius: 4px; color: #4a3321; background: #f7efe1; font: inherit; font-size: 9px; font-weight: 800; cursor: pointer; }
    .server-compare-toggle.active { color: #fff8ef; border-color: #5b3778; background: #6b46c1; }
    .server-selection-count { color: #7a5438; font-size: 9px; font-weight: 700; white-space: nowrap; }
    .server-comparison-body { display: grid; grid-template-columns: minmax(0, 1fr) minmax(180px, .34fr); gap: 10px; min-height: 0; }
    .server-chart-frame { position: relative; min-width: 0; min-height: 120px; }
    .server-selection-stats { display: grid; align-content: start; gap: 4px; min-width: 0; max-height: 150px; overflow: auto; }
    .server-selection-stat { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 4px 8px; padding: 4px 6px; border-bottom: 1px solid #d8c29e; font-size: 9px; }
    .server-selection-stat strong { overflow: hidden; color: #3b2313; text-overflow: ellipsis; white-space: nowrap; }
    .server-selection-stat span { color: #7a5438; text-align: right; white-space: nowrap; }
    .server-selection-stat small { grid-column: 1 / -1; color: #7a5438; }
    .progress-track { height: 7px; overflow: hidden; border: 1px solid #b18a56; border-radius: 5px; background: #eadcc4; }
    .progress-fill { height: 100%; background: #46a832; }
    .progress-value { color: #7a5438; font-size: 9px; white-space: nowrap; }
    .skin-toolbar { flex-wrap: wrap; }
    .skin-toolbar input { flex-basis: 210px; }
    .skin-filters { display: flex; flex-wrap: wrap; gap: 5px; }
    .skin-filter { padding: 6px 9px; border: 1px solid #b18a56; border-radius: 4px; color: #4a3321; background: #efe1c9; font: inherit; font-size: 10px; font-weight: 700; cursor: pointer; }
    .skin-filter:hover, .skin-filter.active { color: #fff8ef; border-color: #5b3778; background: #6b46c1; }
    .skin-explorer-layout { display: grid; grid-template-columns: minmax(0, 7fr) minmax(220px, 3fr); gap: 12px; min-height: 0; }
    .skin-grid-panel { display: grid; grid-template-rows: auto minmax(0, 1fr); gap: 6px; min-width: 0; min-height: 0; }
    .skin-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); grid-auto-rows: max-content; align-content: start; gap: 9px; min-height: 0; padding: 2px 4px 8px 2px; overflow: auto; }
    .skin-card { width: 100%; height: auto; min-height: 190px; min-width: 0; overflow: hidden; border: 1px solid #c59b63; border-radius: 5px; background: #fffaf0; box-shadow: 0 2px 0 #d5bd98; }
    .skin-preview { display: block; width: 100%; aspect-ratio: 1 / 1; object-fit: contain; background: rgba(92, 58, 33, 0.08); }
    .skin-preview-placeholder { display: grid; width: 100%; aspect-ratio: 1 / 1; place-items: center; padding: 8px; color: #7a5438; background: rgba(92, 58, 33, 0.08); font-size: 9px; text-align: center; }
    .skin-card-body { display: grid; gap: 3px; padding: 6px; }
    .skin-name { overflow: hidden; color: #3b2313; font-size: 10px; font-weight: 800; text-overflow: ellipsis; white-space: nowrap; }
    .skin-creator { overflow: hidden; color: #7a5438; font-size: 9px; text-overflow: ellipsis; white-space: nowrap; }
    .skin-card-meta { display: flex; align-items: center; justify-content: space-between; gap: 4px; }
    .skin-type, .skin-price { color: #4a3321; font-size: 8px; font-weight: 800; }
    .skin-type { padding: 2px 5px; border: 1px solid #bca27b; border-radius: 3px; background: #efe1c9; }
    .skin-price { color: #7a5438; white-space: nowrap; }
    .creator-rank-panel { min-width: 0; min-height: 0; overflow: auto; padding: 10px; border: 1px solid #c59b63; border-radius: 5px; background: #efe1c9; }
    .creator-rank-panel h3 { margin: 0 0 8px; color: #3b2313; font-size: 13px; }
    .creator-podium { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); align-items: end; gap: 5px; margin: 0 0 10px; }
    .creator-podium-card { display: grid; justify-items: center; gap: 3px; min-width: 0; padding: 5px 3px; border: 2px solid; border-radius: 5px; text-align: center; box-shadow: 0 2px 0 #d5bd98; }
    .creator-podium-card.gold { min-height: 116px; border-color: #b38717; background: #f5e3a9; }
    .creator-podium-card.silver { min-height: 104px; border-color: #858b92; background: #e6e5e2; }
    .creator-podium-card.bronze { min-height: 96px; border-color: #9c5e2a; background: #efd0b2; }
    .creator-podium-medal { color: #4a3321; font-size: 8px; font-weight: 900; }
    .creator-podium-preview, .creator-podium-placeholder { display: grid; width: 48px; height: 48px; place-items: center; border-radius: 4px; background: rgba(92, 58, 33, 0.1); object-fit: contain; }
    .creator-podium-placeholder { color: #7a5438; font-size: 8px; }
    .creator-podium-name { max-width: 100%; overflow: hidden; color: #3b2313; font-size: 8px; font-weight: 800; text-overflow: ellipsis; white-space: nowrap; }
    .creator-podium-count { color: #7a5438; font-size: 7px; font-weight: 700; white-space: nowrap; }
    .creator-rank-heading { margin: 0 0 5px; color: #7a5438; font-size: 9px; text-transform: uppercase; }
    .creator-rank-list { display: grid; gap: 5px; padding: 0; margin: 0; list-style: none; }
    .creator-rank-list li { display: grid; grid-template-columns: 20px minmax(0, 1fr) auto; align-items: center; gap: 6px; padding: 5px 6px; border-bottom: 1px solid #d8c29e; font-size: 10px; }
    .creator-rank-number { color: #6b46c1; font-weight: 900; }
    .creator-rank-name { overflow: hidden; color: #3b2313; font-weight: 700; text-overflow: ellipsis; white-space: nowrap; }
    .creator-rank-count { color: #7a5438; font-variant-numeric: tabular-nums; white-space: nowrap; }
    .peak-window { display: grid; gap: 3px; margin-top: 6px; padding: 6px 8px; border: 1px solid #c59b63; border-radius: 4px; color: #3b2313; background: #efe1c9; }
    .peak-window-heading { display: flex; justify-content: space-between; gap: 6px; color: #7a5438; font-size: 8px; font-weight: 800; text-transform: uppercase; }
    .peak-window-row { display: flex; justify-content: space-between; gap: 5px; font-size: 9px; }
    .peak-window-row strong { color: #3b2313; }
    .peak-window-row span { color: #7a5438; text-align: right; }
    #chart-warning { display: none; position: absolute; inset: 0; place-items: center; padding: 16px; color: #3b2313; background: #f7efe1eF; text-align: center; }
    .empty { color: var(--muted); font-size: 11px; text-align: center; padding: 10px; }
    @media (max-width: 1050px), (max-height: 650px) {
      body { height: auto; min-height: 100%; overflow: auto; }
      main { height: auto; min-height: 100vh; grid-template-rows: auto auto minmax(460px, 1fr) auto; }
      .middle { grid-template-columns: minmax(0, 1.35fr) minmax(300px, 1fr); min-height: 440px; }
      .simulator { min-height: 204px; }
    }
    @media (max-width: 760px) {
      main { display: flex; flex-direction: column; padding: 10px; }
      .header { flex-wrap: wrap; height: auto; min-height: 48px; gap: 8px; }
      h1 { white-space: normal; }
      .header-spacer { flex-basis: 100%; height: 0; }
      .kpis { grid-template-columns: repeat(2, minmax(0, 1fr)); }
      .kpi { min-height: 96px; padding: 9px; grid-template-columns: minmax(0, 1fr) 58px; }
      .sparkline { width: 58px; }
      .middle { display: flex; flex-direction: column; }
      .traffic-panel { min-height: 330px; }
      .ugc-panel { min-height: 390px; }
      .simulator { display: flex; flex-direction: column; }
      .sim-results { border-left: 0; border-top: 1px solid var(--line); padding: 10px 0 0; }
      .slider-row { grid-template-columns: 120px minmax(50px, 1fr) 62px; }
      .note { text-align: center; padding: 0 0 8px; line-height: 1.35; }
      .paper-modal { width: 96vw; height: 92dvh; max-height: 92dvh; }
      .modal-shell { padding: 10px; }
      .skin-explorer-layout { grid-template-columns: 1fr; grid-template-rows: minmax(0, 1fr) auto; }
      .skin-grid { grid-template-columns: repeat(3, minmax(0, 1fr)); }
      .creator-rank-panel { max-height: 190px; }
      .data-table { min-width: 940px; }
      .server-comparison { min-height: 205px; }
      .server-comparison-body { grid-template-columns: minmax(0, 1fr) minmax(130px, .45fr); }
      .skin-filters { width: 100%; }
    }
    @media (max-width: 430px) {
      .live-badge { font-size: 9px; padding: 6px 8px; }
      .period-control { margin-left: auto; }
      .kpi-value { font-size: 20px; }
      .sim-results { grid-template-columns: repeat(2, minmax(0, 1fr)); }
      .result-card { min-height: 70px; }
      .skin-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    }
    :root {
      --bg: #b58150;
      --panel: #f6efe2;
      --panel-raised: #ede2ce;
      --line: #cbb89d;
      --text: #3d2817;
      --muted: #76583a;
      --green: #4da83b;
      --wood-shadow: #2b1a0c;
      --wood-dark: #4a2e16;
      --gold: #e6c88a;
      font-family: "Nunito", "Trebuchet MS", sans-serif;
    }
    body {
      color: #3d2817;
      background-color: #a37041;
      background-image:
        radial-gradient(circle at 12px 20px, #d2a16b 0 2px, #52351c 2.5px 3.5px, transparent 4px),
        radial-gradient(circle at calc(100% - 12px) 20px, #d2a16b 0 2px, #52351c 2.5px 3.5px, transparent 4px),
        repeating-linear-gradient(90deg, transparent 0 118px, rgba(67,42,22,.16) 118px 120px, transparent 120px 238px),
        repeating-linear-gradient(180deg, #b58150 0 46px, #6e4726 46px 49px, #a37041 49px 94px, #6e4726 94px 97px);
      font-family: "Nunito", "Trebuchet MS", sans-serif;
    }
    main {
      position: relative;
      padding: 24px 12px 12px;
      border: 6px solid #5c3a1e;
      outline: 2px solid #2b1a0c;
      outline-offset: -2px;
      background: rgba(68,42,22,.12);
    }
    main::before {
      content: "";
      position: absolute;
      z-index: 3;
      top: 0;
      right: 0;
      left: 0;
      height: 14px;
      border-bottom: 3px solid #5c3a1e;
      background: repeating-linear-gradient(90deg, #f6efe2 0 24px, #8f3540 24px 48px);
      box-shadow: inset 0 1px 0 #fff8eb;
      pointer-events: none;
    }
    .header {
      min-height: 0;
      padding: 0 10px 0 12px;
      border: 3px solid #e6c88a;
      border-radius: 7px;
      color: #fff8eb;
      background: #4a2e16;
      box-shadow: inset 0 2px 0 #765532, 0 4px 0 #2b1a0c;
    }
    .header::before { display: none; }
    h1 {
      position: relative;
      padding: 5px 22px;
      border: 2px solid #e6c88a;
      border-radius: 5px;
      color: #fff8eb;
      background: #4a2e16;
      box-shadow: inset 0 2px 0 #745331, 0 3px 0 #2b1a0c;
      font-family: "Nunito", "Trebuchet MS", sans-serif;
      font-size: clamp(16px, 1.5vw, 22px);
      font-weight: 900;
      letter-spacing: .035em;
      text-shadow: 0 2px 0 #3d2817;
    }
    h1::before, h1::after {
      content: "";
      position: absolute;
      top: 50%;
      width: 7px;
      height: 7px;
      border: 1px solid #8e6938;
      border-radius: 50%;
      background: #e6c88a;
      box-shadow: inset 0 1px 0 #fff8eb, 0 1px 0 #2b1a0c;
      transform: translateY(-50%);
    }
    h1::before { left: 7px; }
    h1::after { right: 7px; }
    .brand-mark {
      border: 2px solid #e6c88a;
      border-radius: 6px;
      color: #fff8eb;
      background: #654426;
      box-shadow: 0 3px 0 #2b1a0c;
    }
    .live-badge, .period-control, .concentration {
      border: 2px solid #3d2817;
      border-radius: 7px;
      box-shadow: inset 0 2px 0 rgba(255,255,255,.45), 0 3px 0 #2b1a0c;
      font-weight: 900;
    }
    .header .live-badge, .header .export-button, .header .period-control,
    .header .timezone-control, .header .share-button {
      display: inline-flex;
      height: 38px;
      align-items: center;
      box-sizing: border-box;
    }
    .live-badge, .tracker-health, .tracker-health.operational {
      color: #fff8eb;
      border: 2px solid #26591c;
      border-bottom: 4px solid #337526;
      background: #4da83b;
      text-shadow: 0 1px 0 #26591c;
    }
    .live-dot { box-shadow: 0 0 0 2px #26591c; }
    .tracker-health.stale, .tracker-health.maintenance {
      color: #3d2817;
      border-color: #76551e;
      border-bottom-color: #b87c14;
      background: #f5b82e;
      text-shadow: none;
    }
    .tracker-health.delayed {
      color: #fff8eb;
      border-color: #783d18;
      border-bottom-color: #9c4a19;
      background: #dd6b20;
      text-shadow: 0 1px 0 #783d18;
    }
    .tracker-status-wrap { gap: 3px; }
    .header .last-game-update { color: #f6efe2; font-weight: 600; }
    .restart-history summary { font-size: 8px; line-height: 1.15; }
    .export-button, .period-control, .timezone-control, .scenario-button,
    .server-compare-toggle, .skin-filter, .secret-actions button {
      border: 2px solid #3d2817;
      border-bottom: 4px solid #b87c14;
      border-radius: 6px;
      color: #3d2817;
      background: #f5b82e;
      box-shadow: inset 0 2px 0 rgba(255,255,255,.45);
      font-family: "Nunito", "Trebuchet MS", sans-serif;
      font-weight: 900;
    }
    .export-button:hover, .scenario-button:hover, .scenario-button.active {
      color: #3d2817;
      border-color: #3d2817;
      border-bottom-color: #a66d10;
      background: #ffca45;
    }
    .export-button:active, .header button:active, .header select:active {
      transform: translateY(2px);
      border-bottom-width: 2px;
    }
    .period-control label, .timezone-control label, select, option {
      color: #3d2817;
      font-family: "Nunito", "Trebuchet MS", sans-serif;
      font-weight: 900;
    }
    .period-control, .timezone-control {
      border-color: #3d2817;
      border-bottom-color: #b87c14;
      background: #f5b82e;
    }
    .kpi, .panel, .simulator {
      border: 2px solid #4a321f;
      border-radius: 10px;
      background: linear-gradient(180deg, #f6efe2 0%, #ede2ce 100%);
      box-shadow: inset 0 2px 0 #fff, 0 4px 0 rgba(43,26,12,.35);
    }
    .kpi { padding: 11px 14px; }
    .kpi-label, .panel-heading h2, .sim-title, .result-label,
    .server-leader-title, .store-metric-label, .top3-header h3 {
      color: #3d2817;
      font-weight: 900;
    }
    .kpi-label {
      display: inline-flex;
      align-items: flex-start;
      justify-self: start;
      gap: 6px;
      padding: 1px 8px 1px 5px;
      border: 1.5px solid #8c6d46;
      border-radius: 999px;
      background: #e3d3b8;
      letter-spacing: .035em;
    }
    .kpi-label::before {
      content: "";
      flex: 0 0 6px;
      width: 6px;
      height: 6px;
      margin-top: 4px;
      border: 1px solid #4a321f;
      border-radius: 50%;
      background: #8c6d46;
    }
    .kpi-value, .result-value { font-weight: 900; }
    .kpi-sub, .panel-subtitle, .note, .server-share, .server-leader-meta,
    .store-metric-note { color: #76583a; }
    .panel-heading { min-width: 0; margin-bottom: 7px; }
    .panel-heading h2 { min-width: 0; font-size: 15px; }
    .panel-icon { color: #8f3540; }
    .top3-header { border-top-color: #cbb89d; }
    .top3-header h3 {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 2px 8px 2px 5px;
      border: 1.5px solid #8c6d46;
      border-radius: 999px;
      background: #e3d3b8;
    }
    .top3-header h3::before {
      content: "";
      width: 6px;
      height: 6px;
      border: 1px solid #4a321f;
      border-radius: 50%;
      background: #8c6d46;
    }
    .rank, .creator-rank-number {
      display: inline-grid;
      place-items: center;
      min-width: 21px;
      min-height: 21px;
      border: 2px solid #4a321f;
      border-radius: 5px;
      color: #fff8eb;
      background: #8f3540;
      box-shadow: inset 0 1px 0 rgba(255,255,255,.35), 0 2px 0 #2b1a0c;
      font-weight: 900;
    }
    .rank:first-child { background: #b1842e; }
    .server-leader, .store-metric, .result-card, .server-comparison,
    .creator-rank-panel, .modal-table-wrap, .server-selection-stat {
      border: 1.5px solid #8c6d46;
      border-radius: 7px;
      background: #ede2ce;
      box-shadow: inset 0 1px 0 #fff8eb;
    }
    .store-metric { padding: 5px 7px; }
    .simulator { padding: 12px 14px; }
    .result-card { box-shadow: inset 0 1px 0 #fff8eb, 0 3px 0 rgba(43,26,12,.28); }
    .investor-title {
      color: #fff8eb;
      font-weight: 900;
      text-shadow: 0 2px 0 #3d2817;
    }
    .paper-modal, dialog {
      border: 3px solid #4a321f;
      border-radius: 10px;
      color: #3d2817;
      background: #f6efe2;
      box-shadow: inset 0 2px 0 #fff8eb, 0 5px 0 rgba(43,26,12,.4);
    }
    .paper-modal::backdrop, dialog::backdrop {
      background: rgba(43,26,12,.72);
      backdrop-filter: blur(4px);
    }
    .modal-shell { background: linear-gradient(180deg, #f6efe2 0%, #ede2ce 100%); }
    .modal-header { border-bottom-color: #8c6d46; }
    .modal-header h2, .creator-rank-panel h3 { color: #3d2817; font-weight: 900; }
    .modal-header p, .modal-count { color: #76583a; }
    .modal-close {
      border: 2px solid #55221d;
      border-bottom: 4px solid #70251e;
      border-radius: 6px;
      color: #fff8eb;
      background: #b83a30;
      box-shadow: inset 0 2px 0 rgba(255,255,255,.3);
    }
    .modal-toolbar input, .skin-toolbar input, .secret-form input[type="password"] {
      border: 2px solid #8c6d46;
      border-radius: 6px;
      color: #3d2817;
      background: #fffaf0;
      font-family: "Nunito", "Trebuchet MS", sans-serif;
      font-weight: 700;
    }
    .data-table th { border-bottom: 2px solid #8c6d46; background: #e3d3b8; }
    .data-table td { border-bottom: 1px solid #cbb89d; color: #4a321f; }
    .data-table tbody tr:nth-child(odd) { background: #f6efe2; }
    .data-table tbody tr:nth-child(even) { background: #ebe0cc; }
    .data-table tbody tr:hover { background: #e3d3b8; }
    .server-compare-toggle, .skin-filter {
      color: #4a321f;
      border-color: #8c6d46;
      border-bottom: 3px solid #a68963;
      background: #e3d3b8;
      box-shadow: inset 0 1px 0 #fff8eb;
    }
    .server-compare-toggle:hover:not(.active), .skin-filter:hover:not(.active) {
      color: #4a321f;
      border-color: #8c6d46;
      border-bottom-color: #a68963;
      background: #e3d3b8;
    }
    .server-compare-toggle.active, .skin-filter.active {
      color: #3d2817;
      border-color: #3d2817;
      border-bottom: 4px solid #b87c14;
      background: #f5b82e;
      box-shadow: inset 0 2px 0 rgba(255,255,255,.45);
    }
    .skin-card {
      border: 2px solid #4a321f;
      border-radius: 8px;
      background: #f6efe2;
      box-shadow: inset 0 1px 0 #fff8eb, 0 3px 0 rgba(43,26,12,.3);
    }
    .skin-preview, .skin-preview-placeholder { background: #e8dcc6; }
    .skin-name {
      padding: 3px 4px;
      background: #e8dac3;
      font-weight: 900;
      text-align: center;
    }
    .skin-type { border: 1px solid #8c6d46; border-radius: 5px; background: #e3d3b8; }
    .creator-rank-list li { border-bottom-color: #cbb89d; }
    @media (max-width: 1050px), (max-height: 650px) {
      .header { flex-wrap: wrap; height: auto; min-height: 58px; gap: 7px; padding: 7px 10px; }
      .header-spacer { display: none; }
      .tracker-status-wrap { margin-left: auto; }
    }
    @media (max-width: 900px), (max-height: 650px) {
      .header { gap: 6px; padding: 7px; }
      .header .export-button, .header .share-button { padding-right: 7px; padding-left: 7px; }
      .header .period-control, .header .timezone-control { gap: 4px; padding-right: 6px; padding-left: 6px; }
      .header .period-control label, .header .timezone-control label { font-size: 9px; }
      .header .period-control select, .header .timezone-control select { padding: 4px 0; font-size: 10px; }
      .kpis { grid-template-columns: repeat(2, minmax(0, 1fr)); }
      .middle { display: flex; flex-direction: column; }
      .traffic-panel { min-height: 330px; }
      .ugc-panel { min-height: 390px; }
      .traffic-panel .panel-heading { display: grid; grid-template-columns: 16px minmax(0, 1fr); gap: 3px 8px; }
      .traffic-panel .panel-heading .panel-icon { grid-column: 1; grid-row: 1 / 3; }
      .traffic-panel .panel-heading h2 { grid-column: 2; grid-row: 1; white-space: normal; }
      .traffic-panel .panel-heading .panel-subtitle { grid-column: 2; grid-row: 2; margin: 0; white-space: normal; }
    }
    @media (max-width: 760px) {
      main { padding: 24px 9px 10px; }
      .header { gap: 7px; padding: 7px; }
      h1 { white-space: normal; }
      .header-spacer { flex-basis: 100%; height: 0; }
      .tracker-status-wrap { flex: 1 1 100%; align-items: flex-start; margin-left: 0; }
      .last-game-update { white-space: normal; text-align: left; }
    }
  </style>
</head>
<body>
<main>
  <header class="header">
    <span class="brand-mark" aria-hidden="true">⬡</span>
    <h1>VECTARIA.IO - LIVE MONITOR</h1>
    <span class="live-badge" id="live-badge" title="Live monitor status"><span class="live-dot"></span> LIVE • 15 MIN CYCLE</span>
    <span class="header-spacer"></span>
    <div class="tracker-status-wrap">
      <span class="tracker-health" id="tracker-health" aria-live="polite">SERVERS: OPERATIONAL</span>
      <span class="last-game-update" id="last-game-update" aria-live="polite">Last Game Update Detected: None recorded</span>
      <details class="restart-history">
        <summary>Recent restart history · last 5</summary>
        <ol class="restart-history-list" id="restart-event-list"></ol>
      </details>
    </div>
    <a class="export-button" href="vectaria_synthese_20m.csv" download="vectaria_synthese_20m.csv">Export CSV</a>
    <button class="export-button share-button" id="share-button" type="button">Share</button>
    <div class="period-control">
      <label for="period-select">RANGE</label>
      <select id="period-select" aria-label="Displayed time range">
        <option value="all">All time</option>
        <option value="24h">24 hours</option>
        <option value="7d">7 days</option>
      </select>
    </div>
    <div class="timezone-control">
      <label for="timezone-select">TIME ZONE</label>
      <select id="timezone-select" aria-label="Chart time zone">
        <option value="Europe/Paris">Paris (CET)</option>
        <option value="UTC">UTC</option>
        <option value="America/New_York">US East (EST)</option>
      </select>
    </div>
  </header>

  <section class="kpis" aria-label="Community live metrics">
    <article class="kpi kpi-blue">
      <div class="kpi-label">Average Live Players</div>
      <svg class="sparkline" id="spark-ccu" viewBox="0 0 100 40" aria-hidden="true"></svg>
      <div class="kpi-value" id="kpi-ccu">N/A</div>
      <div class="kpi-sub" id="kpi-ccu-sub">24h low: N/A • 24h peak: N/A • Weekend/weekday: N/A</div>
    </article>
    <article class="kpi kpi-cyan">
      <div class="kpi-label">Estimated Sessions / Day</div>
      <svg class="sparkline" id="spark-sessions" viewBox="0 0 100 40" aria-hidden="true"></svg>
      <div class="kpi-value" id="kpi-sessions">N/A</div>
      <div class="kpi-sub" id="kpi-sessions-sub">Assumed session: N/A</div>
    </article>
    <article class="kpi kpi-amber">
      <div class="kpi-label">Server Capacity Utilization</div>
      <svg class="sparkline" id="spark-fill" viewBox="0 0 100 40" aria-hidden="true"></svg>
      <div class="kpi-value" id="kpi-fill">N/A</div>
      <div class="kpi-sub" id="kpi-fill-sub">N/A active nodes • Capacity: N/A</div>
    </article>
    <article class="kpi kpi-green interactive-card" id="workshop-open" role="button" tabindex="0" aria-label="Browse UGC skins">
      <div class="kpi-label">UGC Skin Workshop</div>
      <svg class="sparkline" id="spark-workshop" viewBox="0 0 100 40" aria-hidden="true"></svg>
      <div class="kpi-value" id="kpi-workshop">N/A</div>
      <div class="kpi-sub" id="kpi-workshop-sub">N/A skins • N/A skins/week • Top creator: N/A</div>
    </article>
  </section>

  <section class="middle">
    <article class="panel traffic-panel">
      <div class="panel-heading">
        <span class="panel-icon" aria-hidden="true">▥</span>
        <h2>Live Players vs Server Capacity</h2>
        <span class="panel-subtitle" id="coverage-label"></span>
      </div>
      <div class="traffic-chart-wrap">
        <canvas id="traffic-chart" aria-label="Live players, Poki audience and server capacity"></canvas>
        <div id="chart-warning">Chart.js could not be loaded. Metrics are still available; check your internet connection.</div>
      </div>
    </article>

    <aside class="panel ugc-panel">
      <div>
        <div class="panel-heading">
          <span class="panel-icon" aria-hidden="true">⬡</span>
          <h2>Peak Hours &amp; UGC Skin Store</h2>
        </div>
        <div class="hourly-legend">
          <span class="legend-item"><i class="legend-dot" style="--dot:var(--blue)"></i>Official</span>
          <span class="legend-item"><i class="legend-dot" style="--dot:var(--cyan)"></i>Custom</span>
        </div>
        <section class="peak-window" aria-label="Best time to play and live mode split">
          <div class="peak-window-heading">
            <strong>Best Time to Play · Live Mode Split</strong>
            <span id="peak-window-zone">Paris (CET)</span>
          </div>
          <div class="peak-window-row"><strong>Official</strong><span id="peak-window-official">N/A</span></div>
          <div class="peak-window-row"><strong>Custom</strong><span id="peak-window-custom">N/A</span></div>
        </section>
      </div>
      <div class="hourly-wrap"><canvas id="hourly-chart" aria-label="Average players by hour: official vs custom"></canvas></div>
      <div class="top3-block" id="top3-open" role="button" tabindex="0" aria-label="Browse all custom servers">
        <div class="top3-header">
          <h3>Top Custom Servers</h3>
          <span class="concentration" id="concentration-badge">Top 3 share: N/A</span>
          <span class="click-hint">Click for all servers ↗</span>
        </div>
        <ol class="top3-list" id="top3-list"></ol>
      </div>
      <div class="server-leader" id="server-leader-24h" aria-label="24-hour server leader">
        <span class="server-leader-title">24h Server Leader</span>
        <span class="server-leader-average" id="server-leader-average">N/A</span>
        <span class="server-leader-name" id="server-leader-name">N/A</span>
        <span></span>
        <span class="server-leader-meta" id="server-leader-meta">Mode/tags: N/A • Peak: N/A • Fill: N/A</span>
      </div>
      <div class="store-insights interactive-card" id="store-open" role="button" tabindex="0" aria-label="Browse UGC skins">
        <div class="store-metric">
          <span class="store-metric-label">Active creators (30d) / all-time • 3+ skins</span>
          <span class="store-metric-value" id="store-creators">N/A</span>
        </div>
        <div class="store-metric">
          <span class="store-metric-label">Publishing / week (30d) • .glb models</span>
          <span class="store-metric-value" id="store-publishing">N/A</span>
        </div>
        <div class="store-metric">
          <span class="store-metric-label">Median price (30d) • rewarded ads equivalent</span>
          <span class="store-metric-value" id="store-median-coupons">N/A</span>
          <span class="store-metric-note" id="store-price-bands">Catalog F/A/P: N/A</span>
        </div>
        <div class="store-metric">
          <span class="store-metric-label">Top creator this month</span>
          <span class="store-metric-value" id="store-top-creator">N/A</span>
        </div>
      </div>
    </aside>
  </section>

  <section class="investor-section" id="investor-section" aria-label="Financial and valuation simulator" hidden>
  <h2 class="investor-title">FINANCIAL &amp; VALUATION SIMULATOR</h2>
  <div class="scenario-controls" aria-label="Revenue scenarios">
    <button class="scenario-button active" type="button" data-rpm="0.50">Conservative 0.50€</button>
    <button class="scenario-button" type="button" data-rpm="1.05">Realistic 1.05€</button>
    <button class="scenario-button" type="button" data-rpm="2.20">Optimized 2.20€</button>
  </div>
  <section class="simulator" aria-label="Financial simulator">
    <div class="sim-controls">
      <h3 class="sim-title"><span class="panel-icon" aria-hidden="true">▦</span>Monthly assumptions</h3>
      <label class="slider-row" for="rpm">
        <span class="slider-label">Net RPM: <span id="rpm-label">€0.50</span></span>
        <input id="rpm" type="range" min="0.5" max="3" step="0.05" value="0.5" style="--slider-color:var(--blue)">
        <output class="slider-value" id="rpm-value">€0.50</output>
      </label>
      <label class="slider-row" for="node-cost">
        <span class="slider-label">Cost / node: <span id="node-cost-label">€300</span></span>
        <input id="node-cost" type="range" min="100" max="500" step="10" value="300" style="--slider-color:var(--cyan)">
        <output class="slider-value" id="node-cost-value">€300</output>
      </label>
      <label class="slider-row" for="vip-rate">
        <span class="slider-label">VIP conversion rate: <span id="vip-label">0.08%</span></span>
        <input id="vip-rate" type="range" min="0" max="2" step="0.02" value="0.08" style="--slider-color:var(--purple)">
        <output class="slider-value" id="vip-value">0.08%</output>
        <small class="vip-estimate" id="vip-subscriber-estimate">Estimated monthly VIP subscribers: N/A</small>
      </label>
      <label class="slider-row" for="vip-price">
        <span class="slider-label">VIP price: <span id="vip-price-label">€9.99</span></span>
        <input id="vip-price" type="range" min="1.99" max="19.99" step="0.50" value="9.99" style="--slider-color:var(--purple)">
        <output class="slider-value" id="vip-price-value">€9.99</output>
      </label>
    </div>
    <div class="sim-results">
      <article class="result-card result-revenue">
        <div class="result-label">Monthly Revenue</div>
        <div class="result-value" id="result-revenue">N/A</div>
      </article>
      <article class="result-card result-cost">
        <div class="result-label">Infrastructure Cost</div>
        <div class="result-value" id="result-cost">N/A</div>
      </article>
      <article class="result-card result-net">
        <div class="result-label">Estimated Net Result</div>
        <div class="result-value" id="result-net">N/A</div>
      </article>
      <article class="result-card result-value-estimate">
        <div class="result-label">Estimated Valuation (1.5x–2.5x annual net)</div>
        <div class="result-value" id="result-valuation">N/A</div>
      </article>
    </div>
  </section>
  </section>
</main>
<dialog id="investor-dialog" aria-labelledby="investor-dialog-title">
  <form class="secret-form" id="investor-form" method="dialog">
    <h2 id="investor-dialog-title">Investor access</h2>
    <p>Enter the access phrase to reveal the private financial simulator.</p>
    <input id="investor-password" type="password" autocomplete="current-password" aria-label="Access phrase" required>
    <div class="secret-error" id="investor-error" role="status" aria-live="polite"></div>
    <div class="secret-actions">
      <button type="button" id="investor-cancel">Cancel</button>
      <button type="submit">Continue</button>
    </div>
  </form>
</dialog>
<dialog class="paper-modal servers-modal" id="servers-modal" aria-labelledby="servers-modal-title">
  <div class="modal-shell">
    <header class="modal-header">
      <div>
        <h2 id="servers-modal-title">All Custom Servers</h2>
        <p>Latest custom server snapshot</p>
      </div>
      <button class="modal-close" type="button" aria-label="Close dialog">✕</button>
    </header>
    <div class="modal-toolbar">
      <input id="server-search" type="search" placeholder="Search server, creator or tags…" aria-label="Search servers">
      <span class="modal-count" id="server-count"></span>
    </div>
    <section class="server-comparison" aria-label="Custom server 7-day comparison">
      <div class="server-comparison-header">
        <h3>7-Day Custom Server Comparison</h3>
        <div class="server-compare-controls">
          <button type="button" class="server-compare-toggle active" data-server-metric="players">Players Count</button>
          <button type="button" class="server-compare-toggle" data-server-metric="fill">Fill Rate %</button>
          <span class="server-selection-count" id="server-selection-count">0 / 5 selected</span>
        </div>
      </div>
      <div class="server-comparison-body">
        <div class="server-chart-frame"><canvas id="custom-compare-chart" aria-label="Selected server history chart"></canvas></div>
        <div class="server-selection-stats" id="server-selection-stats"></div>
      </div>
    </section>
    <div class="modal-table-wrap">
      <table class="data-table">
        <thead>
          <tr>
            <th class="server-select-cell">Compare</th>
            <th><button type="button" data-server-sort="rank">Rank</button></th>
            <th><button type="button" data-server-sort="name">Server name</button></th>
            <th><button type="button" data-server-sort="creator">Creator</button></th>
            <th><button type="button" data-server-sort="mode_or_tags">Tags / mode</button></th>
            <th><button type="button" data-server-sort="players">Players / capacity</button></th>
            <th><button type="button" data-server-sort="share_pct">Custom traffic</button></th>
            <th>7d Trend</th>
            <th><button type="button" data-server-sort="views">Cumulative views</button></th>
          </tr>
        </thead>
        <tbody id="servers-table-body"></tbody>
      </table>
    </div>
  </div>
</dialog>
<dialog class="paper-modal skins-modal" id="skins-modal" aria-labelledby="skins-modal-title">
  <div class="modal-shell">
    <header class="modal-header">
      <div>
        <h2 id="skins-modal-title">UGC Skin Workshop Explorer</h2>
        <p>Latest 60 skins from the store cache</p>
      </div>
      <button class="modal-close" type="button" aria-label="Close dialog">✕</button>
    </header>
    <div class="skin-toolbar">
      <input id="skin-search" type="search" placeholder="Search by skin or creator…" aria-label="Search skins">
      <div class="skin-filters" role="group" aria-label="Filter skins">
        <button type="button" class="skin-filter active" data-skin-filter="all">All</button>
        <button type="button" class="skin-filter" data-skin-filter="3d">3D (.glb)</button>
        <button type="button" class="skin-filter" data-skin-filter="body">2D Body</button>
        <button type="button" class="skin-filter" data-skin-filter="free">Free (0)</button>
        <button type="button" class="skin-filter" data-skin-filter="prestige">Prestige (&gt;50)</button>
      </div>
    </div>
    <div class="skin-explorer-layout">
      <section class="skin-grid-panel" aria-label="Recent skins">
        <div class="modal-count" id="skin-count"></div>
        <div class="skin-grid" id="skin-grid"></div>
      </section>
      <aside class="creator-rank-panel">
        <h3>Creator Podium · 30 days</h3>
        <div class="creator-podium" id="creator-podium"></div>
        <h4 class="creator-rank-heading">Top 10 creators</h4>
        <ol class="creator-rank-list" id="creator-rank-list"></ol>
      </aside>
    </div>
  </div>
</dialog>

<script>
const DATA = __DATA__;
const $ = id => document.getElementById(id);
const samples = DATA.samples || [];
let shareFeedbackTimeout = null;
const fmt = (value, digits=0) => {
  if (value === null || value === undefined || !Number.isFinite(Number(value))) return "N/A";
  return Number(value).toLocaleString("en-GB", {minimumFractionDigits:digits, maximumFractionDigits:digits});
};
const euro = (value, digits=0) => new Intl.NumberFormat("en-IE", {
  style:"currency", currency:"EUR", minimumFractionDigits:digits, maximumFractionDigits:digits
}).format(value);
const compactRange = (low, high) => {
  if (low === null || high === null) return "N/A";
  if (low >= 10000 && high >= 10000) return `${fmt(low / 1000)}–${fmt(high / 1000)} k€`;
  return `${euro(low)} – ${euro(high)}`;
};
const setText = (id, value) => { $(id).textContent = value; };
const sum = values => values.reduce((total, value) => total + value, 0);
const zoneFormatters = new Map();
function activeTimeZone() {
  return $("timezone-select").value;
}
function activeTimeZoneLabel() {
  return $("timezone-select").selectedOptions[0].textContent;
}
function zonedDateTime(sample) {
  const timeZone = activeTimeZone();
  let formatter = zoneFormatters.get(timeZone);
  if (!formatter) {
    formatter = new Intl.DateTimeFormat("en-GB", {
      timeZone,
      year:"numeric", month:"2-digit", day:"2-digit",
      hour:"2-digit", minute:"2-digit", second:"2-digit",
      hourCycle:"h23"
    });
    zoneFormatters.set(timeZone, formatter);
  }
  const parts = Object.fromEntries(
    formatter.formatToParts(new Date(sample.timestamp))
      .filter(part => part.type !== "literal")
      .map(part => [part.type, part.value])
  );
  const date = `${parts.year}-${parts.month}-${parts.day}`;
  const time = `${parts.hour}:${parts.minute}:${parts.second}`;
  return {date, time, label:`${date} ${time.slice(0,5)}`};
}
let trafficChart = null;
let hourlyChart = null;
const SESSION_DURATION = 15;

function activeRange() {
  const period = $("period-select").value;
  if (period === "all" || !samples.length) return samples;
  const end = Date.parse(samples[samples.length - 1].timestamp);
  const duration = period === "24h" ? 24 * 60 * 60 * 1000 : 7 * 24 * 60 * 60 * 1000;
  const start = end - duration;
  return samples.filter(sample => Date.parse(sample.timestamp) >= start);
}

function bestThreeHourWindow(hourlyValues) {
  let best = null;
  for (let startHour = 0; startHour < 24; startHour++) {
    const values = [0, 1, 2]
      .map(offset => hourlyValues[(startHour + offset) % 24])
      .filter(value => value !== null && value !== undefined && Number.isFinite(Number(value)))
      .map(Number);
    if (values.length !== 3) continue;
    const average = sum(values) / values.length;
    if (!best || average > best.average) {
      best = {startHour, endHour:(startHour + 3) % 24, average};
    }
  }
  return best;
}

function peakWindowLabel(window) {
  if (!window) return "Not enough hourly data";
  const hour = value => `${String(value).padStart(2, "0")}:00`;
  return `${hour(window.startHour)}–${hour(window.endHour)} · ${fmt(window.average)} avg players`;
}

function sparkline(id, values) {
  const element = $(id);
  const points = values.filter(value => value !== null && value !== undefined && Number.isFinite(Number(value)));
  if (points.length < 2) {
    element.innerHTML = "";
    return;
  }
  const width = 100;
  const height = 40;
  const low = Math.min(...points);
  const high = Math.max(...points);
  const spread = high - low || 1;
  const coordinates = points.map((value, index) => {
    const x = 2 + index * (width - 4) / (points.length - 1);
    const y = height - 3 - (Number(value) - low) / spread * (height - 8);
    return `${x.toFixed(1)},${y.toFixed(1)}`;
  }).join(" ");
  element.innerHTML = `<polyline points="${coordinates}"></polyline>`;
}

function calculateMetrics(range) {
  const analysis = range.filter(sample => !sample.warmup_excluded);
  const playerSamples = analysis.filter(sample => sample.total_joueurs !== null);
  const ccu = playerSamples.length
    ? sum(playerSamples.map(sample => sample.total_joueurs)) / playerSamples.length
    : null;
  const peak = playerSamples.length
    ? Math.max(...playerSamples.map(sample => sample.total_joueurs))
    : null;
  const latestTimestamp = samples.length
    ? Date.parse(samples[samples.length - 1].timestamp)
    : NaN;
  const recent24hPlayers = samples
    .filter(sample =>
      Number.isFinite(latestTimestamp)
      && Date.parse(sample.timestamp) >= latestTimestamp - 24 * 60 * 60 * 1000
      && !sample.warmup_excluded
      && sample.total_joueurs !== null
    )
    .map(sample => sample.total_joueurs);
  const average24h = recent24hPlayers.length
    ? sum(recent24hPlayers) / recent24hPlayers.length
    : null;
  const min24h = recent24hPlayers.length ? Math.min(...recent24hPlayers) : null;
  const peak24h = recent24hPlayers.length ? Math.max(...recent24hPlayers) : null;

  const weekdays = [];
  const weekends = [];
  for (const sample of playerSamples) {
    const localDate = zonedDateTime(sample).date;
    const day = new Date(`${localDate}T12:00:00Z`).getUTCDay();
    (day === 0 || day === 6 ? weekends : weekdays).push(sample.total_joueurs);
  }
  const weekendAverage = weekends.length ? sum(weekends) / weekends.length : null;
  const weekdayAverage = weekdays.length ? sum(weekdays) / weekdays.length : null;
  const weekendRatio = weekendAverage !== null && weekdayAverage > 0
    ? weekendAverage / weekdayAverage
    : null;

  const sessionDuration = SESSION_DURATION;
  const sessionsPerDay = ccu === null
    ? null
    : ccu * (1440 / sessionDuration);

  const latest = range.length ? range[range.length - 1] : {};
  const fillValues = analysis
    .map(sample => sample.taux_remplissage_pct)
    .filter(value => value !== null && value !== undefined && Number.isFinite(Number(value)))
    .map(Number);
  const nodeValues = analysis
    .map(sample => sample.noeuds_physiques)
    .filter(value => value !== null && value !== undefined && Number.isFinite(Number(value)))
    .map(Number);
  const fill = fillValues.length ? sum(fillValues) / fillValues.length : null;
  const nodes = nodeValues.length ? sum(nodeValues) / nodeValues.length : null;
  const instanceValues = analysis
    .map(sample => sample.instances_officielles)
    .filter(value => value !== null && value !== undefined && Number.isFinite(Number(value)))
    .map(Number);
  const instanceRange = instanceValues.length
    ? [Math.min(...instanceValues), Math.max(...instanceValues)]
    : null;
  const hourlyOfficial = Array.from({length:24}, () => []);
  const hourlyCustom = Array.from({length:24}, () => []);
  for (const sample of analysis) {
    const hour = Number(zonedDateTime(sample).time.slice(0, 2));
    if (hour < 0 || hour > 23) continue;
    if (sample.joueurs_officiels !== null) hourlyOfficial[hour].push(sample.joueurs_officiels);
    if (sample.joueurs_custom !== null) hourlyCustom[hour].push(sample.joueurs_custom);
  }
  const averageHours = values => values.map(hour => hour.length ? sum(hour) / hour.length : null);
  const hourlyOfficialAverage = averageHours(hourlyOfficial);
  const hourlyCustomAverage = averageHours(hourlyCustom);

  return {
    analysis,
    ccu,
    peak,
    average24h,
    min24h,
    peak24h,
    weekendRatio,
    sessionsPerDay,
    sessionDuration,
    latest,
    fill,
    nodes,
    instanceRange,
    hourlyOfficial: hourlyOfficialAverage,
    hourlyCustom: hourlyCustomAverage,
    peakWindowOfficial: bestThreeHourWindow(hourlyOfficialAverage),
    peakWindowCustom: bestThreeHourWindow(hourlyCustomAverage)
  };
}

function financials(metrics) {
  const rpm = Number($("rpm").value);
  const nodeCost = Number($("node-cost").value);
  const vipRate = Number($("vip-rate").value);
  const vipPrice = Number($("vip-price").value);
  const vipNetPrice = vipPrice * 0.85;
  const playerHoursMonth = metrics.ccu === null
    ? null
    : metrics.ccu * 24 * 30;
  const monthlySessions = playerHoursMonth === null
    ? null
    : playerHoursMonth * (60 / metrics.sessionDuration);
  const effectiveRpm = rpm * (metrics.sessionDuration / 15);
  const adRevenue = monthlySessions === null
    ? 0
    : monthlySessions * effectiveRpm / 1000;
  const estimatedMau = metrics.sessionsPerDay === null
    ? null
    : metrics.ccu * 115;
  const vipSubscribers = estimatedMau === null
    ? null
    : estimatedMau * (vipRate / 100);
  const vipRevenue = vipSubscribers === null
    ? 0
    : vipSubscribers * vipNetPrice;
  const monthlyRevenue = adRevenue + vipRevenue;
  const monthlyCost = (metrics.nodes || 0) * nodeCost;
  const net = monthlyRevenue - monthlyCost;
  const breakEven = Math.ceil(monthlyCost / vipNetPrice);
  return {
    rpm, nodeCost, vipRate, vipPrice, vipNetPrice, vipRevenue,
    playerHoursMonth, estimatedMau, vipSubscribers,
    sessionDuration: metrics.sessionDuration,
    monthlyRevenue, monthlyCost, net, breakEven,
    valuationLow: net > 0 ? net * 12 * 1.5 : null,
    valuationHigh: net > 0 ? net * 12 * 2.5 : null
  };
}

function renderSparklines(metrics) {
  sparkline("spark-ccu", metrics.analysis.map(sample => sample.total_joueurs));
  sparkline("spark-sessions", metrics.analysis.map(sample =>
    sample.total_joueurs === null
      ? null
      : sample.total_joueurs * (1440 / SESSION_DURATION)
  ));
  sparkline("spark-fill", metrics.analysis.map(sample => sample.taux_remplissage_pct));
  sparkline("spark-workshop", (DATA.store || []).map(day => day.total_skins));
}

function renderTopThree() {
  const list = $("top3-list");
  list.replaceChildren();
  const servers = DATA.top3_custom || [];
  if (!servers.length) {
    const empty = document.createElement("li");
    empty.className = "empty";
    empty.textContent = "No detailed custom server readings.";
    list.appendChild(empty);
  } else {
    servers.forEach((server, index) => {
      const item = document.createElement("li");
      const rank = document.createElement("span");
      rank.className = "rank";
      rank.textContent = String(index + 1);
      const name = document.createElement("span");
      name.className = "server-name";
      name.textContent = server.name;
      const share = document.createElement("span");
      share.className = "server-share";
      share.textContent = `${fmt(server.share_pct,1)} %`;
      item.append(rank, name, share);
      list.appendChild(item);
    });
  }
  const concentration = DATA.top3_custom_share_pct;
  setText(
    "concentration-badge",
    `Top 3 share: ${concentration === null ? "N/A" : `${fmt(concentration,1)}%`}`,
  );
}

function renderServerLeader() {
  const leader = DATA.server_leader_24h;
  if (!leader) {
    setText("server-leader-name", "No server data for the last 24 hours");
    setText("server-leader-average", "N/A");
    setText("server-leader-meta", "Mode/tags: N/A • Peak: N/A • Fill: N/A");
    return;
  }
  const serverType = leader.kind === "custom" ? "Custom" : "Official";
  const modeOrTags = leader.kind === "custom"
    ? leader.mode_or_tags
        .split(",")
        .map(tag => tag.trim())
        .filter(tag => tag && tag.toLowerCase() !== "official")
        .join(", ") || "N/A"
    : leader.mode_or_tags;
  setText("server-leader-name", leader.name);
  setText("server-leader-average", `${fmt(leader.average_players,1)} avg players`);
  setText(
    "server-leader-meta",
    `${serverType} • ${modeOrTags} • Peak ${fmt(leader.peak_players)} • Fill ${
      leader.fill_pct === null ? "N/A" : `${fmt(leader.fill_pct,1)}%`
    }`,
  );
  $("server-leader-24h").title =
    `${leader.name} (${serverType} • ${modeOrTags}): ${fmt(leader.average_players,1)} average players over the last 24 hours.`;
  $("server-leader-meta").title =
    `${serverType} • ${leader.kind === "custom" ? "Tags" : "Mode"}: ${modeOrTags} • 24h peak: ${fmt(leader.peak_players)} players • Average fill: ${
      leader.fill_pct === null ? "N/A" : `${fmt(leader.fill_pct,1)}%`
    }`;
}

function verticalMarkers(samples) {
  const byDay = new Map();
  samples.forEach((sample, index) => {
    const local = zonedDateTime(sample);
    const parts = local.time.split(":");
    const minute = Number(parts[0]) * 60 + Number(parts[1]);
    if (!Number.isFinite(minute)) return;
    const distance = Math.min(Math.abs(minute - 5), 1440 - Math.abs(minute - 5));
    if (distance > 12) return;
    const current = byDay.get(local.date);
    if (!current || distance < current.distance) byDay.set(local.date, {index, distance});
  });
  return Array.from(byDay.values(), value => value.index);
}

const auditMarkersPlugin = {
  id: "vectariaAuditMarkers",
  afterDatasetsDraw(chart, args, options) {
    const xScale = chart.scales.x;
    const area = chart.chartArea;
    const markers = options.skinMarkers || [];
    const context = chart.ctx;
    context.save();
    for (let index = 0; index < chart.data.labels.length; index += 1) {
      const x = xScale.getPixelForValue(index);
      if (x < area.left || x > area.right) continue;
      const skinTime = markers.includes(index);
      context.beginPath();
      context.moveTo(x, area.top);
      context.lineTo(x, area.bottom);
      if (skinTime) {
        context.strokeStyle = "#d4a64a";
        context.lineWidth = 5;
        context.stroke();
      }
      context.strokeStyle = skinTime ? "#6b46c1" : "rgba(92, 58, 33, 0.15)";
      context.lineWidth = skinTime ? 2.5 : 1;
      context.stroke();
      if (skinTime) {
        const label = "00:05 SKIN SCAN";
        context.font = "700 9px Inter, Arial, sans-serif";
        const width = context.measureText(label).width + 14;
        const left = Math.max(area.left, Math.min(area.right - width, x - width / 2));
        const top = Math.min(area.bottom - 18, area.top + 5);
        context.beginPath();
        context.roundRect(left, top, width, 16, 8);
        context.fillStyle = "#f7efe1";
        context.fill();
        context.strokeStyle = "#d4a64a";
        context.lineWidth = 1.5;
        context.stroke();
        context.fillStyle = "#3d2516";
        context.textAlign = "center";
        context.textBaseline = "middle";
        context.fillText(label, left + width / 2, top + 8);
      }
    }
    if (Number.isFinite(options.average24h)) {
      const averageY = chart.scales.y.getPixelForValue(options.average24h);
      if (averageY >= area.top && averageY <= area.bottom) {
        context.font = "9px Inter, Arial, sans-serif";
        context.textAlign = "right";
        context.textBaseline = "bottom";
        context.fillStyle = "#5c3a21";
        context.fillText(
          `24h avg: ${fmt(options.average24h)}`,
          area.right - 4,
          averageY - 3
        );
      }
    }
    context.restore();
  }
};

function drawCharts(range, metrics) {
  if (typeof Chart === "undefined") {
    $("chart-warning").style.display = "grid";
    return;
  }
  $("chart-warning").style.display = "none";
  if (trafficChart) trafficChart.destroy();
  if (hourlyChart) hourlyChart.destroy();

  const labels = range.map(sample => zonedDateTime(sample).time.slice(0, 5));
  const capacityValues = range
    .map(sample => sample.capacite_totale)
    .filter(value => value !== null && value !== undefined && Number.isFinite(Number(value)))
    .map(Number);
  const capacityScale = Math.max(
    1000,
    Math.ceil(Math.max(0, ...capacityValues) / 1000) * 1000
  );
  const pokiValues = range
    .map(sample => sample.poki_realtime_users)
    .filter(value =>
      value !== null
      && value !== undefined
      && value !== ""
      && Number.isFinite(Number(value))
      && Number(value) > 0
    )
    .map(Number);
  const sharedScale = Math.max(
    capacityScale,
    Math.ceil(Math.max(0, ...pokiValues) / 1000) * 1000
  );
  const markerSet = verticalMarkers(range);
  const moyenne_24h = Number.isFinite(metrics.average24h)
    ? metrics.average24h
    : null;
  const moyenne24hData = Array.from({length:range.length}, () => moyenne_24h);
  trafficChart = new Chart($("traffic-chart"), {
    type: "line",
    data: {
      labels,
      datasets: [
        {
          label: "Official Players",
          data: range.map(sample => sample.joueurs_officiels),
          borderColor: "#2b6cb0",
          backgroundColor: "rgba(43,108,176,.38)",
          fill: true,
          stack: "players",
          pointRadius: 0,
          borderWidth: 2,
          tension: .28,
          yAxisID: "y"
        },
        {
          label: "Custom Players",
          data: range.map(sample => sample.joueurs_custom),
          borderColor: "#2f855a",
          backgroundColor: "rgba(47,133,90,.34)",
          fill: true,
          stack: "players",
          pointRadius: 0,
          borderWidth: 2,
          tension: .28,
          yAxisID: "y"
        },
        {
          label: "Total Server Capacity",
          data: range.map(sample => sample.capacite_totale),
          borderColor: "#dd6b20",
          backgroundColor: "#dd6b20",
          borderDash: [8, 6],
          fill: false,
          pointRadius: 0,
          borderWidth: 2,
          tension: .28,
          yAxisID: "y1"
        },
        {
          label: "Poki Realtime Users",
          stack: "poki",
          data: range.map(sample => {
            const value = sample.poki_realtime_users;
            return value === null
              || value === undefined
              || value === ""
              || !Number.isFinite(Number(value))
              || Number(value) <= 0
              ? null
              : Number(value);
          }),
          borderColor: "#6b46c1",
          backgroundColor: "#6b46c1",
          borderDash: [3, 5],
          fill: false,
          pointRadius: 0,
          borderWidth: 2,
          tension: 0,
          spanGaps: false,
          yAxisID: "y"
        },
        {
          label: "24h Average Players",
          stack: "average",
          data: moyenne24hData,
          borderColor: "#5c3a21",
          backgroundColor: "#5c3a21",
          borderDash: [3, 4],
          fill: false,
          pointRadius: 0,
          borderWidth: 1.5,
          tension: 0,
          yAxisID: "y"
        }
      ]
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      interaction: {mode:"index", intersect:false},
      layout: {padding:{top:18, right:2, left:0, bottom:0}},
      plugins: {
        legend: {
          position: "top",
          align: "end",
          labels: {color:"#3b2313", usePointStyle:true, boxWidth:8, boxHeight:8, padding:14, font:{size:10}}
        },
        tooltip: {
          backgroundColor: "#fffaf0",
          titleColor: "#3b2313",
          bodyColor: "#3b2313",
          borderColor: "#c59b63",
          borderWidth: 1,
          callbacks: {
            title(items) {
              const sample = range[items[0].dataIndex];
              return sample ? zonedDateTime(sample).label : "";
            },
            afterTitle(items) {
              const sample = range[items[0].dataIndex];
              const leader = sample && DATA.snapshot_leaders
                ? DATA.snapshot_leaders[sample.snapshot_key]
                : null;
              return leader
                ? `Top server: ${leader.name} • ${fmt(leader.players)} players`
                : "Top server: N/A";
            }
          }
        },
        vectariaAuditMarkers: {
          skinMarkers:markerSet,
          average24h:metrics.average24h
        }
      },
      scales: {
        x: {
          grid: {display:false},
          ticks: {
            color:"#3b2313",
            maxTicksLimit:12,
            autoSkip:true,
            maxRotation:0,
            callback(value, index) {
              const sample = range[index];
              if (!sample) return "";
              return zonedDateTime(sample).time.slice(0,5);
            },
            font:{size:9}
          }
        },
        y: {
          stacked:true,
          min:0,
          max:sharedScale,
          title:{display:true, text:"Players", color:"#3b2313", font:{size:9}},
          ticks:{color:"#3b2313", font:{size:9}},
          grid:{color:"rgba(92, 58, 33, 0.12)"}
        },
        y1: {
          position:"right",
          min:0,
          max:sharedScale,
          title:{display:true, text:"Capacity", color:"#3b2313", font:{size:9}},
          ticks:{color:"#3b2313", font:{size:9}},
          grid:{drawOnChartArea:false}
        }
      }
    },
    plugins: [auditMarkersPlugin]
  });

  hourlyChart = new Chart($("hourly-chart"), {
    type:"bar",
    data:{
      labels:Array.from({length:24}, (_, hour) => `${hour}h`),
      datasets:[
        {label:"Official", data:metrics.hourlyOfficial, backgroundColor:"#2b6cb0", borderRadius:2, barPercentage:.82, categoryPercentage:.78},
        {label:"Custom", data:metrics.hourlyCustom, backgroundColor:"#2f855a", borderRadius:2, barPercentage:.82, categoryPercentage:.78}
      ]
    },
    options:{
      responsive:true,
      maintainAspectRatio:false,
      plugins:{
        legend:{display:false},
        tooltip:{
          mode:"index",
          intersect:false,
          backgroundColor:"#fffaf0",
          titleColor:"#3b2313",
          bodyColor:"#3b2313",
          borderColor:"#c59b63",
          borderWidth:1
        }
      },
      scales:{
        x:{grid:{display:false}, ticks:{color:"#3b2313", maxRotation:0, autoSkip:false, callback(value,index){return index % 4 === 0 ? `${index}h` : "";}, font:{size:8}}},
        y:{beginAtZero:true, ticks:{color:"#3b2313", maxTicksLimit:4, font:{size:8}}, grid:{color:"rgba(92, 58, 33, 0.12)"}}
      }
    }
  });
}

function updateDashboard() {
  const range = activeRange();
  const metrics = calculateMetrics(range);
  const finance = financials(metrics);
  setText("peak-window-zone", activeTimeZoneLabel());
  setText("peak-window-official", peakWindowLabel(metrics.peakWindowOfficial));
  setText("peak-window-custom", peakWindowLabel(metrics.peakWindowCustom));
  const min24hText = metrics.min24h === null ? "N/A" : fmt(metrics.min24h);
  const peak24hText = metrics.peak24h === null ? "N/A" : fmt(metrics.peak24h);
  const ratioText = metrics.weekendRatio === null ? "N/A" : `${fmt(metrics.weekendRatio,2)}x`;
  setText("kpi-ccu", fmt(metrics.ccu,0));
  setText(
    "kpi-ccu-sub",
    `24h low: ${min24hText} • 24h peak: ${peak24hText} • Weekend/weekday: ${ratioText}`,
  );

  setText("kpi-sessions", metrics.sessionsPerDay === null ? "N/A" : fmt(metrics.sessionsPerDay,0));
  setText(
    "kpi-sessions-sub",
    `Assumed session duration: ${fmt(metrics.sessionDuration,0)} min`,
  );
  setText(
    "vip-subscriber-estimate",
    finance.vipSubscribers === null
      ? "Estimated monthly VIP subscribers: N/A"
      : `≈ ${fmt(finance.vipSubscribers)} estimated VIP subscribers/month • Estimated MAU: ${fmt(finance.estimatedMau)}`,
  );
  renderStoreInsights();

  setText("kpi-fill", metrics.fill === null ? "N/A" : `${fmt(metrics.fill,1)}%`);
  const instanceRangeText = metrics.instanceRange
    ? `${fmt(metrics.instanceRange[0])}–${fmt(metrics.instanceRange[1])} official instances`
    : "Official instance range: N/A";
  setText(
    "kpi-fill-sub",
    `${fmt(metrics.nodes,1)} average active nodes • ${instanceRangeText}`,
  );

  const latestStore = DATA.latest_store || {};
  const storeInsights = DATA.store_insights || {};
  const topCreator = storeInsights.top_creator_month || "N/A";
  setText("kpi-workshop", latestStore.total_skins === null || latestStore.total_skins === undefined
    ? "N/A"
    : fmt(latestStore.total_skins));
  setText(
    "kpi-workshop-sub",
    `${storeInsights.skins_per_week_30d === null || storeInsights.skins_per_week_30d === undefined
      ? "N/A"
      : `+${fmt(storeInsights.skins_per_week_30d,1)} skins/week`} • Top creator: ${topCreator}`,
  );

  setText("result-revenue", euro(finance.monthlyRevenue));
  setText("result-cost", euro(finance.monthlyCost));
  setText("result-net", `${finance.net >= 0 ? "+" : ""}${euro(finance.net)}`);
  const valuationText = finance.valuationLow === null
    ? "N/A"
    : compactRange(finance.valuationLow, finance.valuationHigh);
  setText("result-valuation", valuationText);
  $("result-valuation").title = valuationText;
  setText(
    "coverage-label",
    `${range.length} readings · Official instances: ${
      metrics.instanceRange
        ? `${fmt(metrics.instanceRange[0])}–${fmt(metrics.instanceRange[1])}`
        : "N/A"
    } · ${range.length
      ? `${zonedDateTime(range[0]).label} → ${zonedDateTime(range[range.length - 1]).label}`
      : "No data"} • ${activeTimeZoneLabel()}`,
  );

  renderSparklines(metrics);
  drawCharts(range, metrics);
}

function updateSliderLabels() {
  const rpm = Number($("rpm").value);
  const nodeCost = Number($("node-cost").value);
  const vipRate = Number($("vip-rate").value);
  const vipPrice = Number($("vip-price").value);
  setText("rpm-label", euro(rpm,2));
  setText("rpm-value", euro(rpm,2));
  setText("node-cost-label", euro(nodeCost));
  setText("node-cost-value", euro(nodeCost));
  setText("vip-label", `${fmt(vipRate,2)}%`);
  setText("vip-value", `${fmt(vipRate,2)}%`);
  setText("vip-price-label", euro(vipPrice,2));
  setText("vip-price-value", euro(vipPrice,2));
}

function updateTrackerHealth() {
  const badge = $("tracker-health");
  const lastGameUpdate = $("last-game-update");
  const latest = DATA.latest_sample || {};
  const timestamp = latest.timestamp;
  const measuredAt = timestamp ? Date.parse(timestamp) : NaN;
  const elapsedMinutes = Number.isFinite(measuredAt)
    ? Math.max(0, Math.floor((Date.now() - measuredAt) / 60000))
    : Infinity;
  const gameUpdate = latest.instances_officielles !== null
    && latest.joueurs_custom !== null
    && Number.isFinite(Number(latest.instances_officielles))
    && Number(latest.instances_officielles) < 5
    && Number(latest.joueurs_custom) > 0;
  const activeKey = "vectaria-game-update-active";
  const detectedKey = "vectaria-last-game-update-detected";
  let detectedAt = null;
  try {
    const wasActive = localStorage.getItem(activeKey) === "true";
    if (gameUpdate && !wasActive) {
      localStorage.setItem(detectedKey, new Date(measuredAt).toISOString());
    }
    if (gameUpdate) {
      localStorage.setItem(activeKey, "true");
    } else {
      localStorage.removeItem(activeKey);
    }
    detectedAt = localStorage.getItem(detectedKey);
  } catch (error) {
    console.warn("Could not persist the last game update detection time.", error);
  }

  badge.classList.remove("stale", "delayed", "maintenance", "operational");
  const readingTitle = Number.isFinite(measuredAt)
    ? `Last reading: ${new Date(measuredAt).toLocaleString("en-GB", {timeZone:activeTimeZone()})} (${activeTimeZoneLabel()})`
    : "No valid tracker reading is available.";
  const detectedAtMs = detectedAt ? Date.parse(detectedAt) : NaN;
  const detectedLabel = Number.isFinite(detectedAtMs)
    ? new Date(detectedAtMs).toLocaleString("en-GB", {
        timeZone: activeTimeZone(),
        dateStyle: "short",
        timeStyle: "short",
      })
    : "None recorded";
  lastGameUpdate.textContent = `Last Game Update Detected: ${detectedLabel}`;
  if (elapsedMinutes > 35) {
    badge.textContent = "TRACKER DELAYED";
    badge.classList.add("delayed");
    badge.title = `${readingTitle} • ${Number.isFinite(elapsedMinutes) ? `${elapsedMinutes} minutes old` : "reading unavailable"}`;
  } else if (gameUpdate) {
    badge.textContent = "GAME UPDATE / MAINTENANCE";
    badge.classList.add("maintenance");
    badge.title = `${readingTitle} • Last Game Update Detected: ${detectedLabel}`;
  } else {
    badge.textContent = "SERVERS: OPERATIONAL";
    badge.classList.add("operational");
    badge.title = readingTitle;
  }
  renderMaintenanceEvents();
}

function renderMaintenanceEvents() {
  const list = $("restart-event-list");
  list.replaceChildren();
  const events = (DATA.maintenance_events || []).slice(0, 5);
  if (!events.length) {
    const empty = document.createElement("li");
    empty.textContent = "No restart or maintenance events detected.";
    list.appendChild(empty);
    return;
  }
  events.forEach(event => {
    const item = document.createElement("li");
    const measuredAt = Date.parse(event.timestamp);
    const eventTime = Number.isFinite(measuredAt)
      ? new Date(measuredAt).toLocaleString("en-GB", {
          timeZone: activeTimeZone(),
          day: "2-digit",
          month: "2-digit",
          hour: "2-digit",
          minute: "2-digit",
          hourCycle: "h23",
        })
      : "Unknown time";
    item.textContent = `${eventTime} — Server Restart Detected`;
    list.appendChild(item);
  });
}

function renderStoreInsights() {
  const store = DATA.store_insights || {};
  const activeCreators = store.active_creators_30d;
  const historicalCreators = store.historical_creators;
  const activeCreatorsThreePlus = store.active_creators_3plus_pct;
  setText(
    "store-creators",
    `${fmt(activeCreators)} / ${fmt(historicalCreators)} • ${
      activeCreatorsThreePlus === null || activeCreatorsThreePlus === undefined
        ? "N/A"
        : `${fmt(activeCreatorsThreePlus,1)}% with 3+`
    }`,
  );
  $("store-creators").title =
    `${fmt(activeCreators)} creators published in the last 30 days out of ${fmt(historicalCreators)} all-time creators; ` +
    `${fmt(store.active_creators_3plus_count)} active creators published at least 3 skins ` +
    `(${activeCreatorsThreePlus === null || activeCreatorsThreePlus === undefined ? "N/A" : `${fmt(activeCreatorsThreePlus,1)}% of active creators`}).`;
  setText(
    "store-publishing",
    store.skins_per_week_30d === null || store.skins_per_week_30d === undefined
      ? "N/A"
      : `${fmt(store.skins_per_week_30d,1)} skins/week • ${fmt(store.share_3d_30d_pct,1)}% 3D`,
  );
  const priceShares = store.catalog_price_shares || {};
  const freeShare = priceShares.free;
  const accessibleShare = priceShares.accessible;
  const prestigeShare = priceShares.prestige;
  const medianPrice = store.median_price_30d;
  const rewardedVideos = medianPrice === null || medianPrice === undefined
    ? null
    : Math.ceil(medianPrice / 10);
  setText(
    "store-median-coupons",
    medianPrice === null || medianPrice === undefined
      ? "N/A"
      : `${fmt(medianPrice,1)} coupons • ≈${fmt(rewardedVideos)} ads`,
  );
  $("store-median-coupons").title =
    medianPrice === null || medianPrice === undefined
      ? "Median price is unavailable for skins published in the last 30 days."
      : "Median price of skins published in the last 30 days; ad estimate assumes 10 coupons per rewarded ad.";
  setText(
    "store-price-bands",
    freeShare === null || freeShare === undefined
      ? "Catalog mix (free / accessible / prestige): N/A"
      : `Free / accessible / prestige: ${fmt(freeShare,1)}% / ${fmt(accessibleShare,1)}% / ${fmt(prestigeShare,1)}%`,
  );
  $("store-price-bands").title =
    `Price distribution across ${fmt(store.priced_catalog_count)} priced skins: free at 0, accessible from 1 to 50, prestige above 50 coupons.`;
  setText(
    "store-top-creator",
    store.top_creator_month
      ? `${store.top_creator_month} • ${fmt(store.top_creator_month_skins)} skins`
      : "N/A",
  );
  $("store-top-creator").title = store.top_creator_month
    ? `${fmt(store.top_creator_month_skins)} skins published this month.`
    : "No attributable creator publications this month in the available data.";
}

let serverSort = {field:"players", direction:-1};
let selectedCustomServers = new Set();
let customServerMetric = "players";
let customCompareChart = null;
const customServerColors = ["#2b6cb0", "#2f855a", "#dd6b20", "#6b46c1", "#c05621"];

function customHistoryForServer(name) {
  const history = DATA.custom_history || {};
  const servers = history.servers || {};
  return servers[name] || null;
}

function createServerSparkline(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("class", "server-sparkline");
  svg.setAttribute("viewBox", "0 0 90 26");
  svg.setAttribute("role", "img");
  svg.setAttribute("aria-label", `${name} 7-day player trend`);
  const series = customHistoryForServer(name);
  const values = series ? series.players : [];
  const capacity = Number(series && series.capacity);
  const valid = values.map(value => (
    typeof value === "number" && Number.isFinite(value)
      ? (capacity > 0 ? value / capacity * 100 : value)
      : null
  ));
  const available = valid.filter(value => value !== null);
  if (!available.length) {
    svg.setAttribute("title", "No 7-day history available");
    return svg;
  }
  const maximum = Math.max(1, ...available);
  const denominator = Math.max(1, valid.length - 1);
  let pathData = "";
  let drawing = false;
  valid.forEach((value, index) => {
    if (value === null) {
      drawing = false;
      return;
    }
    const x = 1 + index / denominator * 88;
    const y = 24 - (value / maximum * 21);
    pathData += `${drawing ? "L" : "M"}${x.toFixed(1)},${y.toFixed(1)} `;
    drawing = true;
  });
  const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
  path.setAttribute("d", pathData.trim());
  svg.appendChild(path);
  svg.setAttribute("title", `${available.length} available readings · peak ${fmt(Math.max(...available),1)}${capacity > 0 ? "% capacity" : " players"}`);
  return svg;
}

function renderCustomComparisonChart() {
  const history = DATA.custom_history || {timestamps:[], servers:{}};
  const timestamps = history.timestamps || [];
  const selectedNames = Array.from(selectedCustomServers);
  const statsPanel = $("server-selection-stats");
  statsPanel.replaceChildren();
  setText("server-selection-count", `${selectedNames.length} / 5 selected`);
  if (customCompareChart) {
    customCompareChart.destroy();
    customCompareChart = null;
  }

  const datasets = selectedNames.map((name, datasetIndex) => {
    const series = customHistoryForServer(name);
    const values = series ? series.players : [];
    const capacity = Number(series && series.capacity);
    const plotted = timestamps.map((_, index) => {
      const players = values[index];
      if (typeof players !== "number" || !Number.isFinite(players)) return null;
      if (customServerMetric === "fill") {
        return capacity > 0 ? players / capacity * 100 : null;
      }
      return players;
    });
    const measured = plotted.filter(value => value !== null);
    const stat = document.createElement("div");
    stat.className = "server-selection-stat";
    const title = document.createElement("strong");
    title.textContent = name;
    title.title = name;
    const summary = document.createElement("span");
    if (measured.length) {
      const suffix = customServerMetric === "fill" ? "%" : "";
      const precision = customServerMetric === "fill" ? 1 : 0;
      summary.textContent = `Peak ${fmt(Math.max(...measured), precision)}${suffix} · Avg ${fmt(measured.reduce((sum, value) => sum + value, 0) / measured.length, precision)}${suffix}`;
    } else {
      summary.textContent = "Peak N/A · Avg N/A";
    }
    const capacityNote = document.createElement("small");
    capacityNote.textContent = `Capacity: ${Number.isFinite(capacity) && capacity > 0 ? fmt(capacity) : "N/A"}`;
    stat.append(title, summary, capacityNote);
    statsPanel.appendChild(stat);
    return {
      label: name,
      data: plotted,
      borderColor: customServerColors[datasetIndex % customServerColors.length],
      backgroundColor: customServerColors[datasetIndex % customServerColors.length],
      borderWidth: 2,
      pointRadius: 0,
      pointHitRadius: 5,
      tension: .22,
      spanGaps: false,
    };
  });

  if (!selectedNames.length) {
    const empty = document.createElement("div");
    empty.className = "empty";
    empty.textContent = "Select up to five servers below to compare their 7-day history.";
    statsPanel.appendChild(empty);
  } else if (!timestamps.length || !globalThis.Chart) {
    const empty = document.createElement("div");
    empty.className = "empty";
    empty.textContent = !timestamps.length
      ? "No custom server history available yet."
      : "Chart.js could not be loaded.";
    statsPanel.appendChild(empty);
  }

  if (!timestamps.length || !globalThis.Chart) return;
  const labels = timestamps.map(timestamp => {
    const date = new Date(timestamp);
    return Number.isNaN(date.getTime())
      ? timestamp
      : date.toLocaleString("en-GB", {
          timeZone: activeTimeZone(),
          day: "2-digit",
          month: "2-digit",
          hour: "2-digit",
          minute: "2-digit",
        });
  });
  customCompareChart = new Chart($("custom-compare-chart"), {
    type: "line",
    data: {labels, datasets},
    options: {
      responsive: true,
      maintainAspectRatio: false,
      animation: false,
      interaction: {mode:"index", intersect:false},
      plugins: {
        legend: {
          display: datasets.length > 0,
          position: "bottom",
          labels: {color:"#3b2313", boxWidth:10, font:{size:9}},
        },
        tooltip: {
          callbacks: {
            label(context) {
              const suffix = customServerMetric === "fill" ? "%" : " players";
              return `${context.dataset.label}: ${fmt(context.parsed.y, customServerMetric === "fill" ? 1 : 0)}${suffix}`;
            },
          },
        },
      },
      scales: {
        x: {
          grid: {color:"rgba(92, 58, 33, 0.08)"},
          ticks: {color:"#3b2313", maxTicksLimit:8, autoSkip:true, maxRotation:0, font:{size:8}},
        },
        y: {
          beginAtZero: true,
          max: customServerMetric === "fill" ? 100 : undefined,
          title: {
            display: true,
            text: customServerMetric === "fill" ? "Fill Rate (%)" : "Players",
            color: "#3b2313",
            font: {size:9},
          },
          grid: {color:"rgba(92, 58, 33, 0.12)"},
          ticks: {color:"#3b2313", font:{size:8}},
        },
      },
    },
  });
}

function updateCustomServerCheckboxes() {
  document.querySelectorAll("#servers-table-body input[type='checkbox']").forEach(checkbox => {
    checkbox.disabled = !checkbox.checked && selectedCustomServers.size >= 5;
    checkbox.title = checkbox.disabled
      ? "The comparison is limited to five servers."
      : "Select this server for comparison.";
  });
}

function renderCustomServers() {
  const search = $("server-search").value.trim().toLowerCase();
  const servers = (DATA.custom_servers || [])
    .filter(server =>
      `${server.name} ${server.creator} ${server.mode_or_tags}`.toLowerCase().includes(search)
    )
    .slice()
    .sort((left, right) => {
      const leftValue = serverSort.field === "rank" ? left.players : left[serverSort.field];
      const rightValue = serverSort.field === "rank" ? right.players : right[serverSort.field];
      if (typeof leftValue === "number" || typeof rightValue === "number") {
        return ((Number(leftValue) || 0) - (Number(rightValue) || 0)) * serverSort.direction;
      }
      return String(leftValue || "").localeCompare(String(rightValue || ""), "en")
        * serverSort.direction;
    });
  const body = $("servers-table-body");
  body.replaceChildren();
  setText("server-count", `${servers.length} / ${(DATA.custom_servers || []).length} servers`);
  if (!servers.length) {
    const row = document.createElement("tr");
    const cell = document.createElement("td");
    cell.colSpan = 9;
    cell.className = "empty";
    cell.textContent = "No matching custom servers.";
    row.appendChild(cell);
    body.appendChild(row);
    return;
  }
  servers.forEach((server, index) => {
    const row = document.createElement("tr");
    const addCell = (value, title) => {
      const cell = document.createElement("td");
      cell.textContent = value;
      if (title) cell.title = title;
      row.appendChild(cell);
    };
    const selectCell = document.createElement("td");
    selectCell.className = "server-select-cell";
    const checkbox = document.createElement("input");
    checkbox.type = "checkbox";
    checkbox.checked = selectedCustomServers.has(server.name);
    checkbox.setAttribute("aria-label", `Compare ${server.name}`);
    checkbox.disabled = !checkbox.checked && selectedCustomServers.size >= 5;
    checkbox.title = checkbox.disabled
      ? "The comparison is limited to five servers."
      : "Select this server for comparison.";
    checkbox.addEventListener("change", () => {
      if (checkbox.checked && !selectedCustomServers.has(server.name)) {
        if (selectedCustomServers.size >= 5) {
          checkbox.checked = false;
          updateCustomServerCheckboxes();
          return;
        }
        selectedCustomServers.add(server.name);
      } else {
        selectedCustomServers.delete(server.name);
      }
      updateCustomServerCheckboxes();
      renderCustomComparisonChart();
    });
    selectCell.appendChild(checkbox);
    row.appendChild(selectCell);
    addCell(String(index + 1));
    addCell(server.name, server.name);
    addCell(server.creator, server.creator);
    addCell(server.mode_or_tags, server.mode_or_tags);

    const playersCell = document.createElement("td");
    const progress = document.createElement("div");
    progress.className = "server-progress";
    const track = document.createElement("div");
    track.className = "progress-track";
    const fill = document.createElement("div");
    fill.className = "progress-fill";
    const fillPercent = Number.isFinite(Number(server.fill_pct))
      ? Math.max(0, Math.min(100, Number(server.fill_pct)))
      : 0;
    fill.style.width = `${fillPercent}%`;
    track.appendChild(fill);
    const progressValue = document.createElement("span");
    progressValue.className = "progress-value";
    progressValue.textContent = server.capacity === null
      ? `${fmt(server.players)} / N/A`
      : `${fmt(server.players)} / ${fmt(server.capacity)}`;
    progress.append(track, progressValue);
    playersCell.appendChild(progress);
    row.appendChild(playersCell);
    addCell(server.share_pct === null ? "N/A" : `${fmt(server.share_pct,1)}%`);
    const trendCell = document.createElement("td");
    trendCell.appendChild(createServerSparkline(server.name));
    row.appendChild(trendCell);
    addCell(server.views === null ? "N/A" : fmt(server.views));
    body.appendChild(row);
  });
}

let activeSkinFilter = "all";
function renderCreatorPodium(creators) {
  const podium = $("creator-podium");
  podium.replaceChildren();
  const entries = [
    {creator:creators[1], label:"Silver · #2", medal:"silver"},
    {creator:creators[0], label:"Gold · #1", medal:"gold"},
    {creator:creators[2], label:"Bronze · #3", medal:"bronze"},
  ].filter(entry => entry.creator);

  entries.forEach(entry => {
    const creator = entry.creator;
    const card = document.createElement("article");
    card.className = `creator-podium-card ${entry.medal}`;
    card.setAttribute("aria-label", `${entry.label}: ${creator.name}, ${fmt(creator.skins)} skins`);
    const medal = document.createElement("span");
    medal.className = "creator-podium-medal";
    medal.textContent = entry.label;

    let previewUrl = "";
    if (creator.preview_url) {
      try {
        const parsedUrl = new URL(creator.preview_url);
        if (parsedUrl.protocol === "https:") previewUrl = parsedUrl.href;
      } catch (error) {
        console.warn("Ignoring an invalid creator podium preview URL.", error);
      }
    }
    let preview;
    if (previewUrl) {
      preview = document.createElement("img");
      preview.className = "creator-podium-preview";
      preview.alt = `${creator.latest_skin_name || creator.name}'s latest skin`;
      preview.title = creator.latest_skin_name || "Latest skin";
      preview.loading = "lazy";
      preview.onerror = () => {
        const placeholder = document.createElement("div");
        placeholder.className = "creator-podium-placeholder";
        placeholder.textContent = "No preview";
        preview.replaceWith(placeholder);
      };
      preview.src = previewUrl;
    } else {
      preview = document.createElement("div");
      preview.className = "creator-podium-placeholder";
      preview.textContent = "No preview";
    }

    const name = document.createElement("span");
    name.className = "creator-podium-name";
    name.textContent = creator.name;
    name.title = `${creator.name} · ${creator.latest_skin_name || "Latest skin unavailable"}`;
    const count = document.createElement("span");
    count.className = "creator-podium-count";
    count.textContent = `${fmt(creator.skins)} skins`;
    card.append(medal, preview, name, count);
    podium.appendChild(card);
  });
}

function renderSkinExplorer() {
  const search = $("skin-search").value.trim().toLowerCase();
  const skins = (DATA.skin_explorer || []).filter(skin => {
    const searchMatch = `${skin.name} ${skin.creator}`.toLowerCase().includes(search);
    const filterMatch = activeSkinFilter === "all"
      || (activeSkinFilter === "3d" && skin.is_3d)
      || (activeSkinFilter === "body" && skin.is_2d_body)
      || (activeSkinFilter === "free" && skin.price === 0)
      || (activeSkinFilter === "prestige" && skin.price !== null && skin.price > 50);
    return searchMatch && filterMatch;
  });
  const grid = $("skin-grid");
  grid.replaceChildren();
  setText("skin-count", `${skins.length} / ${(DATA.skin_explorer || []).length} skins`);
  if (!skins.length) {
    const empty = document.createElement("div");
    empty.className = "empty";
    empty.textContent = "No skins match this search or filter.";
    grid.appendChild(empty);
  }
  skins.forEach(skin => {
    const card = document.createElement("article");
    card.className = "skin-card";
    const preview = document.createElement("img");
    preview.className = "skin-preview";
    preview.alt = `${skin.name} preview`;
    preview.loading = "lazy";
    preview.onerror = () => {
      const placeholder = document.createElement("div");
      placeholder.className = "skin-preview-placeholder";
      placeholder.textContent = "Preview unavailable";
      preview.replaceWith(placeholder);
    };
    if (skin.preview_url) {
      try {
        const previewUrl = new URL(skin.preview_url);
        if (previewUrl.protocol === "https:") preview.src = previewUrl.href;
      } catch (error) {
        console.warn("Ignoring an invalid skin preview URL.", error);
      }
    }

    const content = document.createElement("div");
    content.className = "skin-card-body";
    const name = document.createElement("div");
    name.className = "skin-name";
    name.textContent = skin.name;
    name.title = skin.name;
    const creator = document.createElement("div");
    creator.className = "skin-creator";
    creator.textContent = skin.creator;
    creator.title = skin.creator;
    const meta = document.createElement("div");
    meta.className = "skin-card-meta";
    const type = document.createElement("span");
    type.className = "skin-type";
    type.textContent = skin.is_3d ? "3D" : skin.is_2d_body ? "2D BODY" : "2D";
    const price = document.createElement("span");
    price.className = "skin-price";
    price.textContent = skin.price === null ? "N/A" : `${fmt(skin.price)} coupons`;
    meta.append(type, price);
    content.append(name, creator, meta);
    card.append(preview, content);
    grid.appendChild(card);
  });

  const creators = (DATA.store_insights && DATA.store_insights.top_creators_30d) || [];
  renderCreatorPodium(creators);
  const creatorList = $("creator-rank-list");
  creatorList.replaceChildren();
  if (creators.length <= 3) {
    const empty = document.createElement("li");
    empty.className = "empty";
    empty.textContent = "No additional creators to display.";
    creatorList.appendChild(empty);
    return;
  }
  creators.slice(3, 10).forEach((creator, index) => {
    const row = document.createElement("li");
    const rank = document.createElement("span");
    rank.className = "creator-rank-number";
    rank.textContent = String(index + 4);
    const name = document.createElement("span");
    name.className = "creator-rank-name";
    name.textContent = creator.name;
    name.title = creator.name;
    const count = document.createElement("span");
    count.className = "creator-rank-count";
    count.textContent = `${fmt(creator.skins)} skins`;
    row.append(rank, name, count);
    creatorList.appendChild(row);
  });
}

function openContentModal(dialog, focusTarget, opener) {
  dialog.dataset.opener = opener.id;
  dialog.showModal();
  if (focusTarget) focusTarget.focus();
}

function bindModal(dialogId, openerId, focusId, render, afterOpen) {
  const dialog = $(dialogId);
  const opener = $(openerId);
  const open = () => {
    render();
    openContentModal(dialog, $(focusId), opener);
    if (afterOpen) afterOpen();
  };
  opener.addEventListener("click", open);
  opener.addEventListener("keydown", event => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      open();
    }
  });
  dialog.querySelector(".modal-close").addEventListener("click", () => dialog.close());
  dialog.addEventListener("click", event => {
    if (event.target === dialog) dialog.close();
  });
  dialog.addEventListener("keydown", event => {
    if (event.key === "Escape") {
      event.preventDefault();
      dialog.close();
    }
  });
  dialog.addEventListener("close", () => {
    const previousOpener = $(dialog.dataset.opener);
    if (previousOpener) previousOpener.focus();
  });
}

renderTopThree();
renderServerLeader();
updateSliderLabels();
updateTrackerHealth();
setInterval(updateTrackerHealth, 30000);
["rpm", "node-cost", "vip-rate", "vip-price"].forEach(id =>
  $(id).addEventListener("input", () => {
    updateSliderLabels();
    updateDashboard();
  })
);
document.querySelectorAll(".scenario-button").forEach(button => {
  button.addEventListener("click", () => {
    $("rpm").value = button.dataset.rpm;
    document.querySelectorAll(".scenario-button").forEach(option =>
      option.classList.toggle("active", option === button)
    );
    updateSliderLabels();
    updateDashboard();
  });
});
$("period-select").addEventListener("change", updateDashboard);
$("timezone-select").addEventListener("change", () => {
  updateDashboard();
  updateTrackerHealth();
  if ($("servers-modal").open) renderCustomComparisonChart();
});
$("share-button").addEventListener("click", async () => {
  const button = $("share-button");
  try {
    if (!navigator.clipboard || typeof navigator.clipboard.writeText !== "function") {
      throw new Error("Clipboard API unavailable.");
    }
    await navigator.clipboard.writeText(location.href);
  } catch (clipboardError) {
    try {
      const field = document.createElement("textarea");
      field.value = location.href;
      field.setAttribute("readonly", "");
      field.style.position = "fixed";
      field.style.left = "-9999px";
      document.body.appendChild(field);
      let copied;
      try {
        field.select();
        copied = document.execCommand("copy");
      } finally {
        field.remove();
      }
      if (!copied) throw new Error("Browser rejected clipboard fallback.");
    } catch (fallbackError) {
      console.error("Could not copy the dashboard URL.", fallbackError || clipboardError);
      button.textContent = "Copy failed";
      clearTimeout(shareFeedbackTimeout);
      shareFeedbackTimeout = setTimeout(() => { button.textContent = "Share"; }, 1800);
      return;
    }
  }
  button.textContent = "Copied!";
  clearTimeout(shareFeedbackTimeout);
  shareFeedbackTimeout = setTimeout(() => { button.textContent = "Share"; }, 1800);
});
setText("coverage-label", `${DATA.sample_count} readings · ${DATA.coverage_start} → ${DATA.coverage_end} • ${activeTimeZoneLabel()}`);
updateDashboard();

const investorDialog = $("investor-dialog");
const investorForm = $("investor-form");
const investorHash = "441916106b8cbb627272f01c1077ad042bdb0b52e8c1d9b6367682ff2b8c9415";
function openInvestorPrompt() {
  if ($("investor-section").hidden && !investorDialog.open) {
    $("investor-error").textContent = "";
    $("investor-password").value = "";
    investorDialog.showModal();
    $("investor-password").focus();
  }
}
$("live-badge").addEventListener("click", () => {
  $("live-badge").dataset.clickCount = String(Number($("live-badge").dataset.clickCount || 0) + 1);
  clearTimeout(Number($("live-badge").dataset.clickTimer));
  const count = Number($("live-badge").dataset.clickCount);
  if (count >= 5) {
    $("live-badge").dataset.clickCount = "0";
    openInvestorPrompt();
  } else {
    $("live-badge").dataset.clickTimer = String(setTimeout(() => {
      $("live-badge").dataset.clickCount = "0";
    }, 1800));
  }
});
document.addEventListener("keydown", event => {
  if (event.ctrlKey && event.shiftKey && event.key.toLowerCase() === "k") {
    event.preventDefault();
    openInvestorPrompt();
  }
});
$("investor-cancel").addEventListener("click", () => investorDialog.close());
investorForm.addEventListener("submit", async event => {
  event.preventDefault();
  const error = $("investor-error");
  if (!globalThis.crypto || !globalThis.crypto.subtle) {
    error.textContent = "Secure password verification is unavailable in this browser context.";
    return;
  }
  let submittedHash;
  try {
    const bytes = new TextEncoder().encode($("investor-password").value);
    const digest = await crypto.subtle.digest("SHA-256", bytes);
    submittedHash = Array.from(new Uint8Array(digest), byte =>
      byte.toString(16).padStart(2, "0")
    ).join("");
  } catch (verificationError) {
    error.textContent = "Password verification failed in this browser context.";
    console.error("Investor password hash verification failed.", verificationError);
    return;
  }
  if (submittedHash !== investorHash) {
    error.textContent = "Incorrect access phrase.";
    $("investor-password").select();
    return;
  }
  $("investor-section").hidden = false;
  investorDialog.close();
  document.querySelector(".investor-section").scrollIntoView({block:"nearest", behavior:"smooth"});
});

function prepareCustomServerModal() {
  selectedCustomServers = new Set();
  const topServer = (DATA.custom_servers || [])[0];
  if (topServer) selectedCustomServers.add(topServer.name);
  renderCustomServers();
}

bindModal(
  "servers-modal",
  "top3-open",
  "server-search",
  prepareCustomServerModal,
  () => requestAnimationFrame(renderCustomComparisonChart),
);
bindModal("skins-modal", "workshop-open", "skin-search", renderSkinExplorer);
$("store-open").addEventListener("click", () => {
  renderSkinExplorer();
  openContentModal($("skins-modal"), $("skin-search"), $("store-open"));
});
$("store-open").addEventListener("keydown", event => {
  if (event.key === "Enter" || event.key === " ") {
    event.preventDefault();
    $("store-open").click();
  }
});
$("server-search").addEventListener("input", renderCustomServers);
document.querySelectorAll("[data-server-metric]").forEach(button => {
  button.addEventListener("click", () => {
    customServerMetric = button.dataset.serverMetric;
    document.querySelectorAll("[data-server-metric]").forEach(toggle =>
      toggle.classList.toggle("active", toggle === button)
    );
    renderCustomComparisonChart();
  });
});
document.querySelectorAll("[data-server-sort]").forEach(button => {
  button.addEventListener("click", () => {
    const field = button.dataset.serverSort;
    if (field === "rank") {
      serverSort = {field:"players", direction:-1};
    } else {
      serverSort = {
        field,
        direction: serverSort.field === field ? -serverSort.direction : (
          ["players", "capacity", "share_pct", "views"].includes(field) ? -1 : 1
        )
      };
    }
    renderCustomServers();
  });
});
$("skin-search").addEventListener("input", renderSkinExplorer);
document.querySelectorAll("[data-skin-filter]").forEach(button => {
  button.addEventListener("click", () => {
    activeSkinFilter = button.dataset.skinFilter;
    document.querySelectorAll("[data-skin-filter]").forEach(filter =>
      filter.classList.toggle("active", filter === button)
    );
    renderSkinExplorer();
  });
});
</script>
</body>
</html>
"""


def render_dashboard(data=None):
    data = data if data is not None else build_dashboard_data()
    json_data = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    json_data = (
        json_data.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
    )
    return HTML_TEMPLATE.replace("__DATA__", json_data)


def generate_dashboard(output_file=OUTPUT_FILE):
    output_file.write_text(render_dashboard(), encoding="utf-8")
    return output_file


class DashboardRequestHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        request_path = self.path.split("?", 1)[0]
        if request_path == "/vectaria_synthese_20m.csv":
            csv_path = WORKSPACE / "vectaria_synthese_20m.csv"
            if not csv_path.is_file():
                self.send_error(404)
                return
            content = csv_path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header(
                "Content-Disposition",
                'attachment; filename="vectaria_synthese_20m.csv"',
            )
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store, max-age=0")
            self.end_headers()
            self.wfile.write(content)
            return
        if request_path not in ("/", "/index.html"):
            self.send_error(404)
            return
        page = render_dashboard().encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(page)))
        self.send_header("Cache-Control", "no-store, max-age=0")
        self.end_headers()
        self.wfile.write(page)

    def log_message(self, format_string, *args):
        return


class DashboardHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = False


def main():
    parser = argparse.ArgumentParser(description="Lance le tableau de bord local Vectaria.")
    parser.add_argument("--no-open", action="store_true", help="Ne pas ouvrir le navigateur.")
    parser.add_argument("--static", action="store_true", help="Générer dashboard.html puis quitter.")
    parser.add_argument("--port", type=int, default=8050, help="Port HTTP local (défaut : 8050).")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("--port doit être compris entre 1 et 65535.")
    if args.static:
        output = generate_dashboard()
        print(f"Tableau de bord statique généré : {output}")
        if not args.no_open:
            webbrowser.open(output.as_uri())
        return

    server = None
    for port in range(args.port, min(args.port + 20, 65536)):
        try:
            server = DashboardHTTPServer(("127.0.0.1", port), DashboardRequestHandler)
            break
        except OSError:
            continue
    if server is None:
        raise OSError(
            f"Aucun port local disponible entre {args.port} et "
            f"{min(args.port + 19, 65535)}."
        )

    url = f"http://127.0.0.1:{server.server_address[1]}/"
    if server.server_address[1] != args.port:
        print(f"Le port {args.port} est occupé; utilisation du port {server.server_address[1]}.")
    print(f"Dashboard actualisé depuis les CSV à chaque requête : {url}")
    print("Arrêtez avec Ctrl+C.")
    if not args.no_open:
        opener = threading.Timer(0.7, webbrowser.open, args=(url,), kwargs={"new": 2})
        opener.daemon = True
        opener.start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("Arrêt du tableau de bord.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
