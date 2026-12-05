"""CyberShoke server rental (/cs2/rent) through Steam -> Google Sheets. One scan per run, for an hourly timer.

CyberShoke's site does not list rented servers, but every rental is a regular CS2 server registered in Steam on
their hosts. For every host the public Steam API (ISteamApps/GetServersAtAddress, no key) lists CS2 ports; ports
missing from CyberShoke's public list (api/v2/main/data) are queried with A2S_INFO. Rental = only Valve default
tags (valve_ds) and none of CyberShoke's own tags. Verified 05.12.2026 by a control rental: default name
"<nick> сервер", tags "empty,valve_ds,secure"; renaming and a password keep it in Steam with the same tags.
Not visible: price, slots (A2S always shows 64), exact mode, password (A2S flag stays 0), bought-but-not-started
rentals. Rental servers answer A2S intermittently, so counts are a lower bound.

Sheets (GSHEET_ID, or RENT_GSHEET_ID to use another spreadsheet), created on first run:
  cybershoke_rent_summary  one row per scan
  cybershoke_rent_servers  one row per running rental per scan; owner nick is not stored, only name_hash
  cybershoke_rent_hosts    host registry (main/data sometimes moves hundreds of servers to phantom IPs for a few
                           minutes, and some rental hosts carry no public servers, so hosts are accumulated across
                           runs on top of SEED_HOSTS instead of taken from one snapshot)

How to run on the VPS (same image deps as scrape_cybershoke_matches.py: gspread, google-auth; same env):
  - once an hour, NOT at :00/:30 where the matches scraper hits CyberShoke (e.g. :15 Europe/Moscow);
  - one run takes 10-15 min (Steam is polled with a 3 s pause per host), so the job timeout must be >= 30 min;
    do not put it into the 30-minute matches job with its 10-min timeout;
  - needs outbound HTTPS (cybershoke.net, api.steampowered.com, Google) and outbound UDP to CS2 ports (A2S);
  - `python scrape_cybershoke_rent.py --dry-run` prints the result without touching Sheets;
  - exit code 1 = main/data or Steam down (5 hosts in a row) or Sheets write failed; one summary line
    "CyberShoke аренда: ..." goes to stdout; status "warning: в Steam N%" = Steam found < 95% of CyberShoke's
    own listed servers, do not trust that scan.
Rentals are hourly (from 49 coins for 3 h): session length = first..last scan of the same server + name_hash.
"""
import argparse
import hashlib
import json
import os
import re
import socket
import struct
import sys
import time
import urllib.request
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
MAIN_URL = "https://cybershoke.net/api/api/v2/main/data"
STEAM_URL = "https://api.steampowered.com/ISteamApps/GetServersAtAddress/v1/?addr=%s&format=json"
CS2_APPID = 730
STEAM_PAUSE = 3          # Steam starts timing out after ~6 fast calls
STEAM_MAX_FAIL_ROW = 5   # this many hosts failing in a row = Steam is down, abort the run
COVERAGE_WARN = 0.95     # share of CyberShoke's own listed servers that must be found in Steam

DEFAULT_SHEET_ID = "1tqAvE6Ie6zzwpTYdeXB1BNq1aa0jYy6qKWrADPzxClY"
DEFAULT_CREDS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "service_account.json")
# CyberShoke hosts seen in main/data on 01.12 and 05.12.2026 (incl. 20 hosts with rentals but no public servers now)
SEED_HOSTS = """
    109.248.250.241 109.248.250.64 109.248.250.73 109.248.250.75 135.181.58.32 147.135.138.145
    148.251.21.131 152.233.19.133 152.233.49.6 157.90.1.110 162.55.2.53 162.55.94.181
    168.119.196.20 185.111.109.37 185.111.109.49 185.135.80.191 185.135.83.157 185.135.83.97
    185.156.44.81 185.175.46.248 185.232.86.92 185.40.6.19 185.40.6.31 185.40.6.55
    185.40.6.68 188.169.57.32 194.93.2.20 195.162.69.214 216.52.25.54 217.182.199.16
    217.182.199.30 217.182.199.32 217.182.199.6 23.88.73.61 37.18.21.150 37.18.21.160
    37.18.21.165 37.18.21.169 37.18.21.175 37.18.21.186 37.18.21.190 37.18.21.211
    37.18.21.212 37.18.21.216 37.18.21.217 37.18.21.235 37.230.137.105 37.230.137.164
    37.230.137.197 37.230.137.200 37.230.137.90 37.230.162.19 37.230.162.25 37.230.210.30
    37.230.210.75 37.230.228.104 37.230.228.139 37.230.228.146 37.230.228.170 37.9.15.242
    38.101.112.51 38.79.152.34 45.136.205.160 45.136.205.212 45.136.205.44 45.136.205.64
    45.143.199.231 45.86.81.160 45.86.81.161 45.86.81.162 45.86.81.163 45.86.81.164
    45.92.38.54 45.92.38.55 45.92.39.68 46.174.48.108 46.174.48.207 46.174.48.218
    46.174.49.247 46.174.50.250 46.174.52.109 46.174.52.88 46.174.52.89 46.174.54.206
    46.174.55.115 46.174.55.132 46.174.55.15 46.174.55.208 46.4.77.60 5.39.217.106
    5.9.148.239 5.9.66.207 51.38.118.116 51.68.155.95 51.68.170.125 51.68.170.196
    51.68.170.200 51.75.52.197 51.75.52.198 51.89.24.247 54.36.109.166 54.36.109.46
    54.36.173.60 54.36.173.76 54.36.177.116 54.37.82.217 54.37.84.161 54.38.195.146
    62.122.213.90 62.122.214.144 62.122.214.244 62.122.215.125 62.122.215.164 62.122.215.180
    79.143.20.124 79.143.20.74 79.143.20.95 80.255.190.67 81.163.20.85 82.115.60.10
    82.115.60.111 82.115.60.112 82.115.60.113 82.115.60.114 82.115.60.91 82.115.60.92
    82.148.21.7 85.234.84.150 88.99.11.135 91.103.255.126 91.103.255.134 91.103.255.15
    91.103.255.159 91.103.255.168 91.103.255.200 91.103.255.22 91.103.255.230 91.103.255.87
    91.103.255.90 91.147.96.31 91.147.96.32 91.147.96.33 91.211.118.52 91.211.118.96
    93.174.164.35
""".split()

SUMMARY_WS, SERVERS_WS, HOSTS_WS = "cybershoke_rent_summary", "cybershoke_rent_servers", "cybershoke_rent_hosts"
SUMMARY_COLUMNS = ["timestamp_utc", "hosts_scanned", "hosts_steam_ok", "hosts_steam_empty", "listed_cs2",
                   "listed_cs2_in_steam", "unlisted", "silent", "rent_running", "rent_with_humans", "rent_humans",
                   "rent_default_name", "site_players_on_servers", "duration_s", "status"]
SERVERS_COLUMNS = ["timestamp_utc", "server", "city", "country", "map", "map_type", "humans", "bots",
                   "default_name", "name_hash"]
HOSTS_COLUMNS = ["ip", "location", "city", "country", "first_seen_utc"]

MAP_TYPES = [("SURF", r"^surf_"), ("KZ", r"^(kz|bkz|xc|kzpro)_"), ("BHOP", r"^bhop_"), ("DUELS", r"^duels?_"),
             ("HNS", r"^(hns|seek)_|^krevetka"), ("DEATHRUN", r"^(deathrun|dr)_"), ("JAIL", r"^(jb|jail|ba_jail)_"),
             ("ARENA", r"^(aim|am|awp|arena)_"), ("MINIGAMES", r"^mg_"), ("CLASSIC", r"^(de|cs|ar)_"),
             ("WORKSHOP", r"^\d+$")]


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def fetch_main():
    req = urllib.request.Request(MAIN_URL, headers={"User-Agent": UA, "Origin": "https://cybershoke.net",
                                                    "Referer": "https://cybershoke.net/ru/cs2"})
    with urllib.request.urlopen(req, timeout=40) as r:
        return json.loads(r.read())["data"]["modules"]


def parse_main(modules):
    """CS2 servers of the public list: ip -> {port}, ip -> location; location -> (city, country)."""
    listed, host_loc = defaultdict(set), defaultdict(Counter)
    for game_id, modes in modules["servers"]["data"]["servers"].items():
        if game_id != "2":
            continue
        for cats in modes.values():
            for servers in cats.values():
                for s in servers:
                    if s.get("ip") and s.get("port"):
                        listed[s["ip"]].add(int(s["port"]))
                        host_loc[s["ip"]][s.get("location") or ""] += 1
    locs = {l["location"]: (l.get("city") or "", l.get("country") or "")
            for l in modules.get("servers_locations", {}).get("data") or []}
    host_location = {ip: c.most_common(1)[0][0] for ip, c in host_loc.items()}
    stats = modules["servers"]["data"].get("stats") or {}
    return listed, host_location, locs, stats.get("countPlayersOnServers", "")


def steam_ports(ip):
    last = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(urllib.request.Request(STEAM_URL % ip, headers={"User-Agent": UA}),
                                        timeout=25) as r:
                srv = json.loads(r.read())["response"].get("servers", [])
            return {int(x["gameport"]) for x in srv if x.get("appid") == CS2_APPID}
        except Exception as e:
            last = e
            time.sleep(10 * (attempt + 1))
    raise last


def a2s_info(addr, timeout=2.5):
    ip, port = addr
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(timeout)
    req = b"\xff\xff\xff\xffTSource Engine Query\x00"
    try:
        s.sendto(req, (ip, port))
        d = s.recv(1400)
        if d[4:5] == b"A":  # challenge
            s.sendto(req + d[5:9], (ip, port))
            d = s.recv(1400)
    except OSError:
        return addr, None
    finally:
        s.close()
    if d[4:5] != b"I":
        return addr, None
    try:
        p = 6

        def cstr():
            nonlocal p
            e = d.index(b"\x00", p)
            v = d[p:e].decode("utf-8", "replace")
            p = e + 1
            return v
        name, mp, _folder, _game = cstr(), cstr(), cstr(), cstr()
        _appid, players, _maxp, bots = struct.unpack_from("<hBBB", d, p)
        p += 9
        cstr()  # version
        edf = d[p]
        p += 1
        kw = ""
        if edf & 0x80:
            p += 2
        if edf & 0x10:
            p += 8
        if edf & 0x40:
            p += 2
            cstr()
        if edf & 0x20:
            kw = cstr()
        return addr, {"hostname": name, "map": mp, "players": players, "bots": bots, "keywords": kw}
    except Exception:
        return addr, None


def a2s_retry(addr):
    # 05.12.2026: 3 tries x 4 s in 6 threads took 15+ min when a few hundred servers stayed silent
    for _ in range(2):
        _, inf = a2s_info(addr, timeout=3)
        if inf:
            return addr, inf
    return addr, None


def is_rental(inf):
    tags = set(inf["keywords"].split(","))
    return "valve_ds" in tags and "cybershoke" not in tags and "cyber" not in tags


def map_type(m):
    m = (m or "").lower().split("/")[-1]
    for name, pat in MAP_TYPES:
        if re.search(pat, m):
            return name
    return "OTHER"


def scan(registry):
    """registry: ip -> location. Returns (summary, server rows, new registry entries)."""
    t0 = time.monotonic()
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    listed, host_location, locs, site_players = parse_main(fetch_main())
    # new hosts, plus known hosts whose location is filled or changed now. Some hosts carry rentals while having no
    # public servers (05.12.2026: 109.248.250.x), their location stays empty until they show up in main/data again.
    new_hosts = {ip: host_location.get(ip, "") for ip in listed
                 if ip not in registry or (host_location.get(ip) and registry[ip] != host_location[ip])}
    location_of = {**registry, **{ip: loc for ip, loc in host_location.items() if loc}}
    hosts = sorted(set(registry) | set(listed))

    unlisted, ok, empty, listed_n, listed_found, fail_row = [], 0, 0, 0, 0, 0
    for i, ip in enumerate(hosts):
        if i:
            time.sleep(STEAM_PAUSE)
        try:
            ports = steam_ports(ip)
            fail_row = 0
        except Exception as e:
            fail_row += 1
            log("steam %s: %s" % (ip, e))
            if fail_row >= STEAM_MAX_FAIL_ROW:
                raise RuntimeError("Steam API не отвечает: %d хостов подряд" % fail_row)
            continue
        ok += 1
        known = listed.get(ip, set())
        if known and not ports:
            empty += 1  # phantom host of main/data or host down: not counted in coverage
        else:
            listed_n += len(known)
            listed_found += len(ports & known)
        unlisted += [(ip, p) for p in sorted(ports - known)]

    with ThreadPoolExecutor(32) as ex:
        infos = dict(ex.map(a2s_info, unlisted))
    silent = [a for a, inf in infos.items() if not inf]
    with ThreadPoolExecutor(12) as ex:  # slower second pass: busy hosts drop ~30% of parallel queries
        infos.update(dict(ex.map(a2s_retry, silent)))

    rows = []
    for (ip, port), inf in sorted(infos.items()):
        if not inf or not is_rental(inf):
            continue
        city, country = locs.get(location_of.get(ip, ""), ("", ""))
        humans = max(0, (inf["players"] or 0) - (inf["bots"] or 0))
        rows.append({"timestamp_utc": ts, "server": "%s:%d" % (ip, port), "city": city, "country": country,
                     "map": inf["map"], "map_type": map_type(inf["map"]), "humans": humans, "bots": inf["bots"],
                     "default_name": int(bool(re.search(r"\s(сервер|server)$", inf["hostname"].strip(), re.I))),
                     "name_hash": hashlib.sha1(inf["hostname"].encode("utf-8")).hexdigest()[:10]})
    coverage = listed_found / listed_n if listed_n else 0
    summary = {"timestamp_utc": ts, "hosts_scanned": len(hosts), "hosts_steam_ok": ok, "hosts_steam_empty": empty,
               "listed_cs2": listed_n, "listed_cs2_in_steam": listed_found, "unlisted": len(unlisted),
               "silent": sum(1 for inf in infos.values() if not inf), "rent_running": len(rows),
               "rent_with_humans": sum(1 for r in rows if r["humans"]), "rent_humans": sum(r["humans"] for r in rows),
               "rent_default_name": sum(r["default_name"] for r in rows), "site_players_on_servers": site_players,
               "duration_s": round(time.monotonic() - t0),
               "status": "ok" if coverage >= COVERAGE_WARN else "warning: в Steam %.0f%% серверов списка" % (
                   100 * coverage)}
    new_rows = [{"ip": ip, "location": loc, "city": locs.get(loc, ("", ""))[0], "country": locs.get(loc, ("", ""))[1],
                 "first_seen_utc": ts} for ip, loc in sorted(new_hosts.items())]
    return summary, rows, new_rows


def open_sheet(sheet_id, creds_path):
    import gspread
    from google.oauth2.service_account import Credentials

    creds = Credentials.from_service_account_file(creds_path,
                                                  scopes=["https://www.googleapis.com/auth/spreadsheets"])
    return gspread.authorize(creds).open_by_key(sheet_id)


def worksheet(sh, name, columns):
    import gspread

    try:
        ws = sh.worksheet(name)
    except gspread.WorksheetNotFound:
        ws = sh.add_worksheet(title=name, rows=1000, cols=len(columns))
    if not ws.row_values(1):
        ws.append_row(columns, value_input_option="RAW")
    return ws


def append(ws, columns, rows):
    if rows:
        ws.append_rows([[r[c] for c in columns] for r in rows], value_input_option="RAW")


def load_registry(hosts_ws):
    reg = {}
    if hosts_ws is not None:
        for r in hosts_ws.get_all_records():  # later rows win, an empty location never overwrites a known one
            ip, loc = str(r.get("ip", "")).strip(), str(r.get("location", "")).strip()
            if ip and (loc or ip not in reg):
                reg[ip] = loc
    for ip in SEED_HOSTS:
        reg.setdefault(ip, "")
    reg.pop("", None)
    return reg


def main():
    ap = argparse.ArgumentParser(description="Аренда серверов CyberShoke через Steam -> Google Sheets.")
    ap.add_argument("--sheet-id", default=os.environ.get("RENT_GSHEET_ID") or os.environ.get("GSHEET_ID")
                    or DEFAULT_SHEET_ID, help="ID таблицы (RENT_GSHEET_ID или GSHEET_ID)")
    ap.add_argument("--creds", default=os.environ.get("GOOGLE_APPLICATION_CREDENTIALS") or DEFAULT_CREDS,
                    help="сервисный JSON (GOOGLE_APPLICATION_CREDENTIALS)")
    ap.add_argument("--dry-run", action="store_true", help="не трогать Sheets, вывести строки в stdout")
    a = ap.parse_args()

    started = time.monotonic()
    try:
        sh = None if a.dry_run else open_sheet(a.sheet_id, a.creds)
        hosts_ws = None if a.dry_run else worksheet(sh, HOSTS_WS, HOSTS_COLUMNS)
        summary, rows, new_hosts = scan(load_registry(hosts_ws))
    except Exception as e:
        print("CyberShoke аренда: ОШИБКА; %s; время %.0f с" % (e, time.monotonic() - started), file=sys.stderr)
        return 1
    if a.dry_run:
        print(json.dumps({"summary": summary, "new_hosts": len(new_hosts), "servers": rows[:20]},
                         ensure_ascii=False, indent=1))
    else:
        try:
            append(hosts_ws, HOSTS_COLUMNS, new_hosts)
            append(worksheet(sh, SERVERS_WS, SERVERS_COLUMNS), SERVERS_COLUMNS, rows)
            append(worksheet(sh, SUMMARY_WS, SUMMARY_COLUMNS), SUMMARY_COLUMNS, [summary])
        except Exception as e:
            print("CyberShoke аренда: ОШИБКА; запись в Google Sheets: %s" % e, file=sys.stderr)
            return 1
    print("CyberShoke аренда: %s; аренд %d, с людьми %d, людей %d; хостов %d (строк в реестр %d); в Steam %s/%s серверов "
          "списка; молчат %d; время %d с" % (
              "успешно" if summary["status"] == "ok" else summary["status"], summary["rent_running"],
              summary["rent_with_humans"], summary["rent_humans"], summary["hosts_scanned"], len(new_hosts),
              summary["listed_cs2_in_steam"], summary["listed_cs2"], summary["silent"], summary["duration_s"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
