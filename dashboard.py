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
    month_creators = Counter()
    recent_skins = []
    historical_creators = set()
    catalog_price_counts = Counter()
    for skin in skins:
        creator = skin.get("creator")
        if not isinstance(creator, dict):
            creator = {}
        creator_id = creator.get("_id") or creator.get("nickname")
        creator_name = creator.get("nickname") or "Inconnu"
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
        server_name = row.get("nom_serveur") or row.get("id") or "Serveur inconnu"
        identity = (
            row.get("createur_ou_uri")
            if kind == "official"
            else row.get("id")
        ) or row.get("id") or server_name
        servers_by_timestamp[timestamp_key].append({
            "key": f"{kind}:{identity}",
            "name": server_name,
            "kind": kind,
            "mode_or_tags": row.get("mode_ou_tags") or "N/D",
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

    snapshot_leaders = {}
    for timestamp_key, server_rows in servers_by_timestamp.items():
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
            "name": row.get("nom_serveur") or row.get("id") or "Serveur inconnu",
            "players": players,
        })
    total_custom_players = sum(server["players"] for server in custom_servers)
    custom_servers.sort(key=lambda server: (-server["players"], server["name"].lower()))
    top3 = custom_servers[:3]
    top3_players = sum(server["players"] for server in top3)
    for server in top3:
        server["share_pct"] = (
            round(server["players"] / total_custom_players * 100, 1)
            if total_custom_players > 0 else None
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

    dates = sorted({sample["date"] for sample in samples})
    return {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "samples": samples,
        "sample_count": len(samples),
        "coverage_start": samples[0]["label"] if samples else "Aucun relevé",
        "coverage_end": samples[-1]["label"] if samples else "Aucun relevé",
        "coverage_days": len(dates),
        "median_instances": median_instances,
        "warmup_excluded_samples": warmup_count,
        "latest_sample": samples[-1] if samples else {},
        "snapshot_leaders": snapshot_leaders,
        "server_leader_24h": server_leader_24h,
        "custom_players": total_custom_players,
        "top3_custom": top3,
        "top3_custom_share_pct": concentration_pct,
        "store": store_history,
        "latest_store": store_history[-1] if store_history else {},
        "store_insights": store_insights,
    }


HTML_TEMPLATE = r"""<!doctype html>
<html lang="fr">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>VECTARIA.IO — AUDIT & VALORISATION</title>
  <script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.7/dist/chart.umd.min.js" onerror="this.onerror=null;this.src='https://unpkg.com/chart.js@4.4.7/dist/chart.umd.min.js'"></script>
  <style>
    :root {
      color-scheme: dark;
      --bg: #0b0f19;
      --panel: #101725;
      --panel-raised: #121b2b;
      --line: #1e293b;
      --text: #e6edf7;
      --muted: #8d9bb0;
      --blue: #4e73ff;
      --cyan: #22d3c5;
      --green: #2bd692;
      --amber: #f5a623;
      --purple: #ba72ff;
    }
    * { box-sizing: border-box; }
    html, body { width: 100%; height: 100%; margin: 0; }
    body {
      overflow: hidden;
      color: var(--text);
      background: var(--bg);
      font: 13px/1.35 Inter, "Segoe UI", Arial, sans-serif;
    }
    main {
      height: 100vh;
      height: 100dvh;
      display: grid;
      grid-template-rows: 44px 104px minmax(0, 1fr) 204px 12px;
      gap: 10px;
      padding: 12px;
      min-height: 0;
    }
    .header {
      display: flex;
      align-items: center;
      gap: 16px;
      min-width: 0;
      border-bottom: 1px solid var(--line);
      padding: 0 4px 8px;
    }
    h1 { margin: 0; font-size: clamp(17px, 1.55vw, 23px); letter-spacing: .025em; white-space: nowrap; }
    .brand-mark {
      flex: 0 0 34px;
      width: 34px;
      height: 34px;
      display: grid;
      place-items: center;
      border-radius: 10px;
      color: #8ca4ff;
      background: #182440;
      font-size: 19px;
    }
    .live-badge, .period-control, .concentration {
      border: 1px solid var(--line);
      border-radius: 999px;
      background: #101827;
      white-space: nowrap;
    }
    .live-badge {
      display: inline-flex;
      align-items: center;
      gap: 8px;
      padding: 7px 12px;
      color: #62e5ad;
      border-color: #14583e;
      background: #0e211e;
      font-size: 11px;
      font-weight: 750;
      letter-spacing: .04em;
    }
    .live-dot { width: 8px; height: 8px; border-radius: 50%; background: var(--green); box-shadow: 0 0 9px #2bd69299; }
    .header-spacer { flex: 1; }
    .tracker-health, .export-button {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      min-height: 31px;
      padding: 5px 10px;
      border: 1px solid #14583e;
      border-radius: 999px;
      color: #62e5ad;
      background: #0e211e;
      font-size: 10px;
      font-weight: 700;
      white-space: nowrap;
    }
    .tracker-health.stale { color: #ffc46b; border-color: #76521b; background: #2a2010; }
    .export-button { color: #c9d6e8; border-color: #33445e; background: #152033; text-decoration: none; }
    .export-button:hover { border-color: #5b76a2; background: #1b2b44; }
    .period-control { display: flex; align-items: center; gap: 8px; padding: 4px 10px; }
    .period-control label { color: var(--muted); font-size: 11px; }
    select {
      color: var(--text);
      background: transparent;
      border: 0;
      outline: 0;
      padding: 5px 2px;
      font: inherit;
      cursor: pointer;
    }
    option { color: var(--text); background: #101725; }
    .kpis { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 10px; min-height: 0; }
    .kpi, .panel, .simulator {
      background: var(--panel);
      border: 1px solid var(--line);
      border-radius: 12px;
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
    .kpi-label { color: #aab8ca; font-size: 10px; font-weight: 800; letter-spacing: .08em; text-transform: uppercase; }
    .kpi-value { min-width: 0; overflow: hidden; color: var(--accent); font-size: clamp(20px, 2.15vw, 31px); font-weight: 780; line-height: 1; letter-spacing: -.035em; text-overflow: ellipsis; white-space: nowrap; }
    .kpi-sub { grid-column: 1 / -1; overflow: hidden; color: var(--accent); font-size: 10px; font-weight: 650; text-overflow: ellipsis; white-space: nowrap; opacity: .95; }
    .sparkline { grid-column: 2; grid-row: 1 / 3; width: 88px; height: 38px; justify-self: end; align-self: center; overflow: visible; }
    .sparkline polyline { fill: none; stroke: var(--accent); stroke-width: 2.4; stroke-linecap: round; stroke-linejoin: round; }
    .kpi-blue { --accent: #82a2ff; border-color: #21365a; }
    .kpi-cyan { --accent: #26d8d0; border-color: #164b4d; }
    .kpi-amber { --accent: #ffb84d; border-color: #514021; }
    .kpi-green { --accent: #47e5a1; border-color: #1a5140; }
    .middle { display: grid; grid-template-columns: minmax(0, 3fr) minmax(330px, 2fr); gap: 10px; min-height: 0; }
    .panel { padding: 11px 13px; overflow: hidden; }
    .panel-heading { display: flex; align-items: center; gap: 9px; min-height: 24px; margin-bottom: 5px; }
    .panel-icon { color: #91aaff; font-size: 16px; }
    h2 { margin: 0; font-size: 15px; font-weight: 730; letter-spacing: -.01em; }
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
    .concentration { margin-left: auto; padding: 4px 9px; color: #67e6b2; border-color: #1c6848; background: #0c251e; font-size: 10px; font-weight: 750; }
    .top3-list { display: grid; gap: 3px; padding: 0; margin: 0 0 6px; list-style: none; }
    .top3-list li { display: grid; grid-template-columns: 19px minmax(0, 1fr) 54px; align-items: center; gap: 7px; min-height: 18px; font-size: 11px; }
    .rank { display: grid; place-items: center; width: 17px; height: 17px; border-radius: 50%; color: #a9bdff; background: #24365d; font-size: 10px; font-weight: 800; }
    .server-name { overflow: hidden; color: #dce5f2; text-overflow: ellipsis; white-space: nowrap; }
    .server-share { color: #bac6d8; text-align: right; font-variant-numeric: tabular-nums; }
    .server-leader { display: grid; grid-template-columns: minmax(0, 1fr) auto; align-items: center; gap: 3px 8px; padding: 6px 8px; border: 1px solid #2b3a51; border-radius: 7px; background: #121b2b; }
    .server-leader-title { color: #aebdd0; font-size: 9px; font-weight: 800; letter-spacing: .04em; text-transform: uppercase; }
    .server-leader-name { overflow: hidden; color: #e4edfa; font-size: 11px; font-weight: 750; text-overflow: ellipsis; white-space: nowrap; }
    .server-leader-average { color: #66e4b0; font-size: 11px; font-weight: 800; white-space: nowrap; }
    .server-leader-meta { grid-column: 1 / -1; overflow: hidden; color: #91a0b6; font-size: 9px; text-overflow: ellipsis; white-space: nowrap; }
    .store-insights { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 5px 7px; padding-top: 6px; border-top: 1px solid var(--line); }
    .store-metric { display: grid; align-content: center; gap: 2px; min-width: 0; min-height: 29px; padding: 3px 6px; border: 1px solid #25334a; border-radius: 6px; background: #111a29; }
    .store-metric-label { overflow: hidden; color: var(--muted); font-size: 8px; line-height: 1.1; text-overflow: ellipsis; white-space: nowrap; }
    .store-metric-value { overflow: hidden; color: #dce7f6; font-size: 10px; font-weight: 700; line-height: 1.15; text-overflow: ellipsis; white-space: nowrap; }
    .store-metric-note { overflow: hidden; color: #91a0b6; font-size: 8px; line-height: 1.1; text-overflow: ellipsis; white-space: nowrap; }
    .vip-estimate { grid-column: 1 / -1; margin-top: -4px; padding-left: 2px; color: #b7a5d2; font-size: 9px; line-height: 1.2; }
    .simulator { display: grid; grid-template-columns: minmax(370px, .92fr) minmax(0, 1.08fr); gap: 14px; align-items: stretch; padding: 10px 13px; min-height: 0; }
    .sim-controls { display: grid; align-content: center; gap: 5px; min-width: 0; }
    .sim-title { display: flex; align-items: center; gap: 8px; margin: 0 0 1px; font-size: 14px; }
    .sim-title .panel-icon { font-size: 15px; }
    .slider-row { display: grid; grid-template-columns: 142px minmax(60px, 1fr) 64px; align-items: center; gap: 9px; min-width: 0; }
    .slider-label { color: #d9e2ef; font-size: 11px; white-space: nowrap; }
    input[type="range"] { width: 100%; height: 5px; margin: 0; accent-color: var(--slider-color); cursor: pointer; }
    .slider-value { padding: 4px 7px; border: 1px solid #29384f; border-radius: 8px; color: var(--text); background: #172235; text-align: center; font-size: 10px; font-weight: 700; font-variant-numeric: tabular-nums; }
    .sim-results { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); align-content: center; gap: 9px; min-width: 0; border-left: 1px solid var(--line); padding-left: 14px; }
    .result-card { display: grid; align-content: center; gap: 9px; min-height: 92px; padding: 12px; border: 1px solid var(--result-border); border-radius: 11px; background: var(--result-bg); }
    .result-label { color: var(--result-color); font-size: 11px; font-weight: 700; }
    .result-value { overflow: hidden; color: #e7f2ff; font-size: clamp(19px, 1.8vw, 27px); font-weight: 780; letter-spacing: -.03em; text-overflow: ellipsis; white-space: nowrap; }
    .result-revenue { --result-color: #5debb1; --result-border: #13664c; --result-bg: #0c261f; }
    .result-cost { --result-color: #52d8ee; --result-border: #165e77; --result-bg: #0c202a; }
    .result-value-estimate { --result-color: #ca91ff; --result-border: #5b3685; --result-bg: #21172e; }
    .note { align-self: center; margin: 0; color: #718198; font-size: 9px; line-height: 1; text-align: right; }
    #chart-warning { display: none; position: absolute; inset: 0; place-items: center; padding: 16px; color: var(--muted); background: #0b0f19cc; text-align: center; }
    .empty { color: var(--muted); font-size: 11px; text-align: center; padding: 10px; }
    @media (max-width: 1050px), (max-height: 650px) {
      body { height: auto; min-height: 100%; overflow: auto; }
      main { height: auto; min-height: 100vh; grid-template-rows: auto auto minmax(460px, 1fr) auto auto; }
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
    }
    @media (max-width: 430px) {
      .live-badge { font-size: 9px; padding: 6px 8px; }
      .period-control { margin-left: auto; }
      .kpi-value { font-size: 20px; }
      .sim-results { grid-template-columns: 1fr; }
      .result-card { min-height: 70px; }
    }
  </style>
</head>
<body>
<main>
  <header class="header">
    <span class="brand-mark" aria-hidden="true">⬡</span>
    <h1>VECTARIA.IO — AUDIT &amp; VALORISATION</h1>
    <span class="live-badge"><span class="live-dot"></span> LIVE TRACKER • 20 MIN CYCLE</span>
    <span class="header-spacer"></span>
    <span class="tracker-health" id="tracker-health" aria-live="polite">Relevé : N/D</span>
    <a class="export-button" href="vectaria_synthese_20m.csv" download="vectaria_synthese_20m.csv">Exporter CSV</a>
    <div class="period-control">
      <label for="period-select">PÉRIODE</label>
      <select id="period-select" aria-label="Période affichée">
        <option value="all">Toutes les données</option>
        <option value="24h">24 h</option>
        <option value="7d">7 jours</option>
      </select>
    </div>
  </header>

  <section class="kpis" aria-label="Indicateurs clés">
    <article class="kpi kpi-blue">
      <div class="kpi-label">CCU Moyen</div>
      <svg class="sparkline" id="spark-ccu" viewBox="0 0 100 40" aria-hidden="true"></svg>
      <div class="kpi-value" id="kpi-ccu">N/D</div>
      <div class="kpi-sub" id="kpi-ccu-sub">Pic : N/D • Ratio WE/Sem : N/D</div>
    </article>
    <article class="kpi kpi-cyan">
      <div class="kpi-label">Sessions / Jour*</div>
      <svg class="sparkline" id="spark-sessions" viewBox="0 0 100 40" aria-hidden="true"></svg>
      <div class="kpi-value" id="kpi-sessions">N/D</div>
      <div class="kpi-sub" id="kpi-sessions-sub">Durée moyenne : N/D</div>
    </article>
    <article class="kpi kpi-amber">
      <div class="kpi-label">Remplissage Infra</div>
      <svg class="sparkline" id="spark-fill" viewBox="0 0 100 40" aria-hidden="true"></svg>
      <div class="kpi-value" id="kpi-fill">N/D</div>
      <div class="kpi-sub" id="kpi-fill-sub">N/D nœuds actifs • Coût/joueur : N/D</div>
    </article>
    <article class="kpi kpi-green">
      <div class="kpi-label">Résultat Net mensuel estimé · pub.</div>
      <svg class="sparkline" id="spark-net" viewBox="0 0 100 40" aria-hidden="true"></svg>
      <div class="kpi-value" id="kpi-net">N/D</div>
      <div class="kpi-sub" id="kpi-net-sub">Point mort : N/D VIP • Valo : N/D</div>
    </article>
  </section>

  <section class="middle">
    <article class="panel traffic-panel">
      <div class="panel-heading">
        <span class="panel-icon" aria-hidden="true">▥</span>
        <h2>Trafic Joueurs vs Capacité Serveurs</h2>
        <span class="panel-subtitle" id="coverage-label"></span>
      </div>
      <div class="traffic-chart-wrap">
        <canvas id="traffic-chart" aria-label="Trafic joueurs et capacité serveurs"></canvas>
        <div id="chart-warning">Chart.js n'a pas pu être chargé. Les indicateurs restent disponibles; vérifiez votre connexion Internet.</div>
      </div>
    </article>

    <aside class="panel ugc-panel">
      <div>
        <div class="panel-heading">
          <span class="panel-icon" aria-hidden="true">⬡</span>
          <h2>Structure &amp; Boutique UGC</h2>
        </div>
        <div class="hourly-legend">
          <span class="legend-item"><i class="legend-dot" style="--dot:var(--blue)"></i>Officiel</span>
          <span class="legend-item"><i class="legend-dot" style="--dot:var(--cyan)"></i>Custom</span>
        </div>
      </div>
      <div class="hourly-wrap"><canvas id="hourly-chart" aria-label="Moyennes horaires officielles et custom"></canvas></div>
      <div>
        <div class="top3-header">
          <h3>Top 3 Custom Servers</h3>
          <span class="concentration" id="concentration-badge">Concentration : N/D</span>
        </div>
        <ol class="top3-list" id="top3-list"></ol>
      </div>
      <div class="server-leader" id="server-leader-24h" aria-label="Leader serveur sur 24 heures">
        <span class="server-leader-title">Leader Serveur (24h)</span>
        <span class="server-leader-average" id="server-leader-average">N/D</span>
        <span class="server-leader-name" id="server-leader-name">N/D</span>
        <span></span>
        <span class="server-leader-meta" id="server-leader-meta">Mode/tags : N/D • Pic : N/D • Remplissage : N/D</span>
      </div>
      <div class="store-insights" aria-label="Indicateurs de la boutique UGC">
        <div class="store-metric">
          <span class="store-metric-label">Créateurs actifs (30 j) / historique • ≥3 skins</span>
          <span class="store-metric-value" id="store-creators">N/D</span>
        </div>
        <div class="store-metric">
          <span class="store-metric-label">Publications / sem. (30 j) • modèles .glb</span>
          <span class="store-metric-value" id="store-publishing">N/D</span>
        </div>
        <div class="store-metric">
          <span class="store-metric-label">Prix médian (30 j) • équiv. vidéos récompensées</span>
          <span class="store-metric-value" id="store-median-coupons">N/D</span>
          <span class="store-metric-note" id="store-price-bands">Catalogue G/A/P : N/D</span>
        </div>
        <div class="store-metric">
          <span class="store-metric-label">Top créateur du mois</span>
          <span class="store-metric-value" id="store-top-creator">N/D</span>
        </div>
      </div>
    </aside>
  </section>

  <section class="simulator" aria-label="Simulateur financier">
    <div class="sim-controls">
      <h2 class="sim-title"><span class="panel-icon" aria-hidden="true">▦</span>Simulateur Financier</h2>
      <label class="slider-row" for="rpm">
        <span class="slider-label">RPM Net : <span id="rpm-label">0,50 €</span></span>
        <input id="rpm" type="range" min="0.5" max="3" step="0.1" value="0.5" style="--slider-color:var(--blue)">
        <output class="slider-value" id="rpm-value">0,50 €</output>
      </label>
      <label class="slider-row" for="node-cost">
        <span class="slider-label">Coût/Nœud : <span id="node-cost-label">300 €</span></span>
        <input id="node-cost" type="range" min="100" max="500" step="10" value="300" style="--slider-color:var(--cyan)">
        <output class="slider-value" id="node-cost-value">300 €</output>
      </label>
      <label class="slider-row" for="vip-rate">
        <span class="slider-label">Taux joueurs VIP : <span id="vip-label">0,08 %</span></span>
        <input id="vip-rate" type="range" min="0" max="2" step="0.02" value="0.08" style="--slider-color:var(--purple)">
        <output class="slider-value" id="vip-value">0,08 %</output>
        <small class="vip-estimate" id="vip-subscriber-estimate">Abonnés VIP estimés / mois : N/D</small>
      </label>
      <label class="slider-row" for="vip-price">
        <span class="slider-label">Prix VIP : <span id="vip-price-label">9,99 €</span></span>
        <input id="vip-price" type="range" min="1.99" max="19.99" step="0.50" value="9.99" style="--slider-color:var(--purple)">
        <output class="slider-value" id="vip-price-value">9,99 €</output>
      </label>
      <label class="slider-row" for="session-duration">
        <span class="slider-label">Durée session : <span id="session-duration-label">15 min</span></span>
        <input id="session-duration" type="range" min="5" max="45" step="1" value="15" style="--slider-color:var(--amber)">
        <output class="slider-value" id="session-duration-value">15 min</output>
      </label>
    </div>
    <div class="sim-results">
      <article class="result-card result-revenue">
        <div class="result-label">CA Mensuel</div>
        <div class="result-value" id="result-revenue">N/D</div>
      </article>
      <article class="result-card result-cost">
        <div class="result-label">Coût Infra</div>
        <div class="result-value" id="result-cost">N/D</div>
      </article>
      <article class="result-card result-value-estimate">
        <div class="result-label">Valorisation Estimée 1,5x–2,5x</div>
        <div class="result-value" id="result-valuation">N/D</div>
      </article>
    </div>
  </section>
  <footer class="note">* Sessions/jour = CCU × (1 440 / durée); MAU estimés à 115 × CCU moyen. Revenus VIP nets de 15 % de frais.</footer>
</main>

<script>
const DATA = __DATA__;
const $ = id => document.getElementById(id);
const samples = DATA.samples || [];
const fmt = (value, digits=0) => {
  if (value === null || value === undefined || !Number.isFinite(Number(value))) return "N/D";
  return Number(value).toLocaleString("fr-FR", {minimumFractionDigits:digits, maximumFractionDigits:digits});
};
const euro = (value, digits=0) => new Intl.NumberFormat("fr-FR", {
  style:"currency", currency:"EUR", minimumFractionDigits:digits, maximumFractionDigits:digits
}).format(value);
const compactRange = (low, high) => {
  if (low === null || high === null) return "N/D";
  if (low >= 10000 && high >= 10000) return `${fmt(low / 1000)}–${fmt(high / 1000)} k€`;
  return `${euro(low)} – ${euro(high)}`;
};
const setText = (id, value) => { $(id).textContent = value; };
const sum = values => values.reduce((total, value) => total + value, 0);
const parisDateTimeFormatter = new Intl.DateTimeFormat("en-GB", {
  timeZone:"Europe/Paris",
  year:"numeric", month:"2-digit", day:"2-digit",
  hour:"2-digit", minute:"2-digit", second:"2-digit",
  hourCycle:"h23"
});
function parisDateTime(sample) {
  const parts = Object.fromEntries(
    parisDateTimeFormatter.formatToParts(new Date(sample.timestamp))
      .filter(part => part.type !== "literal")
      .map(part => [part.type, part.value])
  );
  const date = `${parts.year}-${parts.month}-${parts.day}`;
  const time = `${parts.hour}:${parts.minute}:${parts.second}`;
  return {date, time, label:`${date} ${time.slice(0,5)}`};
}
let trafficChart = null;
let hourlyChart = null;

function activeRange() {
  const period = $("period-select").value;
  if (period === "all" || !samples.length) return samples;
  const end = Date.parse(samples[samples.length - 1].timestamp);
  const duration = period === "24h" ? 24 * 60 * 60 * 1000 : 7 * 24 * 60 * 60 * 1000;
  const start = end - duration;
  return samples.filter(sample => Date.parse(sample.timestamp) >= start);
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
    const parisDate = parisDateTime(sample).date;
    const day = new Date(`${parisDate}T12:00:00Z`).getUTCDay();
    (day === 0 || day === 6 ? weekends : weekdays).push(sample.total_joueurs);
  }
  const weekendAverage = weekends.length ? sum(weekends) / weekends.length : null;
  const weekdayAverage = weekdays.length ? sum(weekdays) / weekdays.length : null;
  const weekendRatio = weekendAverage !== null && weekdayAverage > 0
    ? weekendAverage / weekdayAverage
    : null;

  const sessionDuration = Number($("session-duration").value);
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
    const hour = Number(parisDateTime(sample).time.slice(0, 2));
    if (hour < 0 || hour > 23) continue;
    if (sample.joueurs_officiels !== null) hourlyOfficial[hour].push(sample.joueurs_officiels);
    if (sample.joueurs_custom !== null) hourlyCustom[hour].push(sample.joueurs_custom);
  }
  const averageHours = values => values.map(hour => hour.length ? sum(hour) / hour.length : null);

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
    hourlyOfficial: averageHours(hourlyOfficial),
    hourlyCustom: averageHours(hourlyCustom)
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

function trendForProfit(range, rpm, nodeCost, vipRate, vipPrice, sessionDuration) {
  return range.map(sample => {
    if (sample.total_joueurs === null) return null;
    const playerHoursMonth = sample.total_joueurs * 24 * 30;
    const monthlySessions = playerHoursMonth * (60 / sessionDuration);
    const effectiveRpm = rpm * (sessionDuration / 15);
    const advertising = monthlySessions * effectiveRpm / 1000;
    const estimatedMau = sample.total_joueurs * 115;
    const vip = estimatedMau * (vipRate / 100) * vipPrice * 0.85;
    return advertising + vip - (sample.noeuds_physiques || 0) * nodeCost;
  });
}

function renderSparklines(range, metrics, finance) {
  sparkline("spark-ccu", metrics.analysis.map(sample => sample.total_joueurs));
  sparkline("spark-sessions", metrics.analysis.map(sample =>
    sample.total_joueurs === null
      ? null
      : sample.total_joueurs * (1440 / finance.sessionDuration)
  ));
  sparkline("spark-fill", metrics.analysis.map(sample => sample.taux_remplissage_pct));
  sparkline("spark-net", trendForProfit(
    range,
    finance.rpm,
    finance.nodeCost,
    finance.vipRate,
    finance.vipPrice,
    finance.sessionDuration
  ));
}

function renderTopThree() {
  const list = $("top3-list");
  list.replaceChildren();
  const servers = DATA.top3_custom || [];
  if (!servers.length) {
    const empty = document.createElement("li");
    empty.className = "empty";
    empty.textContent = "Aucun relevé custom détaillé.";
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
    `Concentration : ${concentration === null ? "N/D" : `${fmt(concentration,1)} %`}`,
  );
}

function renderServerLeader() {
  const leader = DATA.server_leader_24h;
  if (!leader) {
    setText("server-leader-name", "Aucune donnée serveur sur 24 h");
    setText("server-leader-average", "N/D");
    setText("server-leader-meta", "Mode/tags : N/D • Pic : N/D • Remplissage : N/D");
    return;
  }
  const serverType = leader.kind === "custom" ? "Custom" : "Official";
  const modeOrTags = leader.kind === "custom"
    ? leader.mode_or_tags
        .split(",")
        .map(tag => tag.trim())
        .filter(tag => tag && tag.toLowerCase() !== "official")
        .join(", ") || "N/D"
    : leader.mode_or_tags;
  setText("server-leader-name", leader.name);
  setText("server-leader-average", `${fmt(leader.average_players,1)} j moy.`);
  setText(
    "server-leader-meta",
    `${serverType} • ${modeOrTags} • Pic ${fmt(leader.peak_players)} • Rempl. ${
      leader.fill_pct === null ? "N/D" : `${fmt(leader.fill_pct,1)} %`
    }`,
  );
  $("server-leader-24h").title =
    `${leader.name} (${serverType} • ${modeOrTags}) : ${fmt(leader.average_players,1)} joueurs moyens sur 24 h.`;
  $("server-leader-meta").title =
    `${serverType} • ${leader.kind === "custom" ? "Tags" : "Mode"} : ${modeOrTags} • Pic 24 h : ${fmt(leader.peak_players)} joueurs • Remplissage moyen : ${
      leader.fill_pct === null ? "N/D" : `${fmt(leader.fill_pct,1)} %`
    }`;
}

function verticalMarkers(samples) {
  const byDay = new Map();
  samples.forEach((sample, index) => {
    const local = parisDateTime(sample);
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
      context.strokeStyle = skinTime ? "#64748b" : "#475569";
      context.lineWidth = skinTime ? 3 : 1;
      context.stroke();
      if (skinTime) {
        const label = "00:05 SKINS";
        context.font = "700 9px Inter, Arial, sans-serif";
        const width = context.measureText(label).width + 14;
        const left = Math.max(area.left, Math.min(area.right - width, x - width / 2));
        const top = Math.max(2, area.top - 19);
        context.beginPath();
        context.roundRect(left, top, width, 16, 8);
        context.fillStyle = "#182436";
        context.fill();
        context.strokeStyle = "#475569";
        context.lineWidth = 1;
        context.stroke();
        context.fillStyle = "#d8e2ef";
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
        context.fillStyle = "rgba(255,255,255,.62)";
        context.fillText(
          `Moy. 24h : ${fmt(options.average24h)}`,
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

  const labels = range.map(sample => parisDateTime(sample).time.slice(0, 5));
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
          borderColor: "#4e73ff",
          backgroundColor: "rgba(78,115,255,.62)",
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
          borderColor: "#22d3c5",
          backgroundColor: "rgba(34,211,197,.50)",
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
          borderColor: "#f5a623",
          backgroundColor: "#f5a623",
          borderDash: [8, 6],
          fill: false,
          pointRadius: 0,
          borderWidth: 2,
          tension: .28,
          yAxisID: "y1"
        },
        {
          label: "Poki Realtime Users",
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
          borderColor: "#2bd692",
          backgroundColor: "#2bd692",
          borderDash: [3, 5],
          fill: false,
          pointRadius: 0,
          borderWidth: 2,
          tension: 0,
          spanGaps: false,
          yAxisID: "y"
        },
        {
          label: "Moyenne joueurs 24h",
          data: moyenne24hData,
          borderColor: "rgba(255, 255, 255, 0.45)",
          backgroundColor: "rgba(255, 255, 255, 0.45)",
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
          labels: {color:"#c8d4e5", usePointStyle:true, boxWidth:8, boxHeight:8, padding:14, font:{size:10}}
        },
        tooltip: {
          callbacks: {
            title(items) {
              const sample = range[items[0].dataIndex];
              return sample ? parisDateTime(sample).label : "";
            },
            afterTitle(items) {
              const sample = range[items[0].dataIndex];
              const leader = sample && DATA.snapshot_leaders
                ? DATA.snapshot_leaders[sample.snapshot_key]
                : null;
              return leader
                ? `Leader serveur : ${leader.name} • ${fmt(leader.players)} joueurs`
                : "Leader serveur : N/D";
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
            color:"#8190a6",
            maxTicksLimit:12,
            autoSkip:true,
            maxRotation:0,
            callback(value, index) {
              const sample = range[index];
              if (!sample) return "";
              return parisDateTime(sample).time.slice(0,5);
            },
            font:{size:9}
          }
        },
        y: {
          stacked:true,
          min:0,
          max:sharedScale,
          title:{display:true, text:"Joueurs", color:"#91a0b6", font:{size:9}},
          ticks:{color:"#91a0b6", font:{size:9}},
          grid:{color:"rgba(55,72,97,.48)"}
        },
        y1: {
          position:"right",
          min:0,
          max:sharedScale,
          title:{display:true, text:"Capacité", color:"#f5a623", font:{size:9}},
          ticks:{color:"#f5a623", font:{size:9}},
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
        {label:"Officiel", data:metrics.hourlyOfficial, backgroundColor:"#4e73ff", borderRadius:2, barPercentage:.82, categoryPercentage:.78},
        {label:"Custom", data:metrics.hourlyCustom, backgroundColor:"#22d3c5", borderRadius:2, barPercentage:.82, categoryPercentage:.78}
      ]
    },
    options:{
      responsive:true,
      maintainAspectRatio:false,
      plugins:{legend:{display:false}, tooltip:{mode:"index",intersect:false}},
      scales:{
        x:{grid:{display:false}, ticks:{color:"#91a0b6", maxRotation:0, autoSkip:false, callback(value,index){return index % 4 === 0 ? `${index}h` : "";}, font:{size:8}}},
        y:{beginAtZero:true, ticks:{color:"#91a0b6", maxTicksLimit:4, font:{size:8}}, grid:{color:"rgba(55,72,97,.38)"}}
      }
    }
  });
}

function updateDashboard() {
  const range = activeRange();
  const metrics = calculateMetrics(range);
  const finance = financials(metrics);
  const min24hText = metrics.min24h === null ? "N/D" : fmt(metrics.min24h);
  const peak24hText = metrics.peak24h === null ? "N/D" : fmt(metrics.peak24h);
  const ratioText = metrics.weekendRatio === null ? "N/D" : `${fmt(metrics.weekendRatio,2)}x`;
  setText("kpi-ccu", fmt(metrics.ccu,0));
  setText(
    "kpi-ccu-sub",
    `Min 24h : ${min24hText} • Pic 24h : ${peak24hText} • Ratio WE/Sem : ${ratioText}`,
  );

  setText("kpi-sessions", metrics.sessionsPerDay === null ? "N/D" : fmt(metrics.sessionsPerDay,0));
  setText(
    "kpi-sessions-sub",
    `Durée moyenne : ${fmt(metrics.sessionDuration,0)} min`,
  );
  setText(
    "vip-subscriber-estimate",
    finance.vipSubscribers === null
      ? "Abonnés VIP estimés / mois : N/D"
      : `≈ ${fmt(finance.vipSubscribers)} abonnés VIP/mois • MAU estimés : ${fmt(finance.estimatedMau)}`,
  );
  renderStoreInsights();

  setText("kpi-fill", metrics.fill === null ? "N/D" : `${fmt(metrics.fill,1)} %`);
  const costPerPlayer = metrics.ccu > 0 && metrics.nodes !== null
    ? metrics.nodes * Number($("node-cost").value) / metrics.ccu
    : null;
  setText(
    "kpi-fill-sub",
    `${fmt(metrics.nodes,1)} nœuds actifs moyens • Coût/joueur : ${costPerPlayer === null ? "N/D" : `${euro(costPerPlayer,2)}/mois`}`,
  );

  const netText = `${finance.net >= 0 ? "+" : ""}${euro(finance.net)}/mois`;
  setText("kpi-net", netText);
  $("kpi-net").style.color = finance.net >= 0 ? "var(--green)" : "#ff7885";
  const valuationText = finance.valuationLow === null
    ? "N/D"
    : `${euro(finance.valuationLow)} – ${euro(finance.valuationHigh)}`;
  setText(
    "kpi-net-sub",
    `Point mort : ${finance.breakEven === null ? "N/D" : fmt(finance.breakEven)} abonnés VIP • Valo : ${valuationText}`,
  );

  setText("result-revenue", euro(finance.monthlyRevenue));
  setText("result-cost", euro(finance.monthlyCost));
  setText("result-valuation", compactRange(finance.valuationLow, finance.valuationHigh));
  $("result-valuation").title = valuationText;
  setText(
    "coverage-label",
    `${range.length} relevé(s) · Inst. off. : ${
      metrics.instanceRange
        ? `${fmt(metrics.instanceRange[0])}–${fmt(metrics.instanceRange[1])}`
        : "N/D"
    } · ${range.length
      ? `${parisDateTime(range[0]).label} → ${parisDateTime(range[range.length - 1]).label}`
      : "Aucune donnée"} (Paris)`,
  );

  renderSparklines(range, metrics, finance);
  drawCharts(range, metrics);
}

function updateSliderLabels() {
  const rpm = Number($("rpm").value);
  const nodeCost = Number($("node-cost").value);
  const vipRate = Number($("vip-rate").value);
  const vipPrice = Number($("vip-price").value);
  const sessionDuration = Number($("session-duration").value);
  setText("rpm-label", euro(rpm,2));
  setText("rpm-value", euro(rpm,2));
  setText("node-cost-label", euro(nodeCost));
  setText("node-cost-value", euro(nodeCost));
  setText("vip-label", `${fmt(vipRate,2)} %`);
  setText("vip-value", `${fmt(vipRate,2)} %`);
  setText("vip-price-label", euro(vipPrice,2));
  setText("vip-price-value", euro(vipPrice,2));
  setText("session-duration-label", `${fmt(sessionDuration)} min`);
  setText("session-duration-value", `${fmt(sessionDuration)} min`);
}

function updateTrackerHealth() {
  const badge = $("tracker-health");
  const timestamp = DATA.latest_sample && DATA.latest_sample.timestamp;
  const measuredAt = timestamp ? Date.parse(timestamp) : NaN;
  if (!Number.isFinite(measuredAt)) {
    badge.textContent = "Relevé indisponible";
    badge.classList.add("stale");
    badge.removeAttribute("title");
    return;
  }
  const elapsedMinutes = Math.max(0, Math.floor((Date.now() - measuredAt) / 60000));
  const ageLabel = elapsedMinutes < 1
    ? "à l’instant"
    : elapsedMinutes < 60
      ? `il y a ${elapsedMinutes} min`
      : `il y a ${Math.floor(elapsedMinutes / 60)} h ${elapsedMinutes % 60} min`;
  badge.textContent = `Dernier relevé : ${ageLabel}`;
  badge.classList.toggle("stale", elapsedMinutes > 35);
  badge.title = `Horodatage Europe/Paris : ${new Date(measuredAt).toLocaleString("fr-FR", {timeZone:"Europe/Paris"})}`;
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
        ? "N/D"
        : `${fmt(activeCreatorsThreePlus,1)} % ≥3`
    }`,
  );
  $("store-creators").title =
    `${fmt(activeCreators)} créateurs ont publié sur 30 jours sur ${fmt(historicalCreators)} créateurs historiques; ` +
    `${fmt(store.active_creators_3plus_count)} créateurs actifs ont publié au moins 3 skins ` +
    `(${activeCreatorsThreePlus === null || activeCreatorsThreePlus === undefined ? "N/D" : `${fmt(activeCreatorsThreePlus,1)} % des créateurs actifs`}).`;
  setText(
    "store-publishing",
    store.skins_per_week_30d === null || store.skins_per_week_30d === undefined
      ? "N/D"
      : `${fmt(store.skins_per_week_30d,1)} skins/sem • ${fmt(store.share_3d_30d_pct,1)} % 3D`,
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
      ? "N/D"
      : `${fmt(medianPrice,1)} coupons • ≈${fmt(rewardedVideos)} pubs`,
  );
  $("store-median-coupons").title =
    medianPrice === null || medianPrice === undefined
      ? "Prix médian indisponible pour les skins publiés au cours des 30 derniers jours."
      : `Prix médian des skins publiés sur 30 jours; estimation basée sur 10 coupons par publicité récompensée.`;
  setText(
    "store-price-bands",
    freeShare === null || freeShare === undefined
      ? "Catalogue G/A/P : N/D"
      : `Catalogue G/A/P : ${fmt(freeShare,1)} / ${fmt(accessibleShare,1)} / ${fmt(prestigeShare,1)} %`,
  );
  $("store-price-bands").title =
    `Répartition de ${fmt(store.priced_catalog_count)} skins tarifés : gratuit à 0, accessible de 1 à 50, prestige au-dessus de 50 coupons.`;
  setText(
    "store-top-creator",
    store.top_creator_month
      ? `${store.top_creator_month} • ${fmt(store.top_creator_month_skins)} skins`
      : "N/D",
  );
  $("store-top-creator").title = store.top_creator_month
    ? `${fmt(store.top_creator_month_skins)} skin(s) créé(s) ce mois-ci.`
    : "Aucune publication attribuable ce mois-ci dans le cache.";
}

renderTopThree();
renderServerLeader();
updateSliderLabels();
updateTrackerHealth();
setInterval(updateTrackerHealth, 30000);
["rpm", "node-cost", "vip-rate", "vip-price", "session-duration"].forEach(id =>
  $(id).addEventListener("input", () => {
    updateSliderLabels();
    updateDashboard();
  })
);
$("period-select").addEventListener("change", updateDashboard);
setText("coverage-label", `${DATA.sample_count} relevé(s) · ${DATA.coverage_start} → ${DATA.coverage_end} (Paris)`);
updateDashboard();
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
