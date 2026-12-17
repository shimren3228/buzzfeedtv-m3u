import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
import re
import threading
import time
import requests

try:
  from curl_cffi import requests as cffi_requests

  HAS_CFFI = True
except ImportError:
  HAS_CFFI = False

SITE_HOST = "buzzfeedtv.com"
DSP_HOST = ".".join(["data-store-trans-cdn", "api", "cms", "amdvids", "com"])
AUTH_HOST = ".".join(["auth", "api", "edge", "amdvids", "com"])
BASIC_AUTH = (
    "YW5kcm9pZC11aS1hcHA6ODlkZDljYTEtMGY1MS00NjFiLWJiMzktYTMwZTY3NWYwMzM5"
)

WEB_HEADERS = {
    "Accept": "application/json, text/html",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
        " (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Referer": f"https://{SITE_HOST}/",
}

EP_PATTERN = re.compile(r"^(.*?)\s*-\s*S(\d+)E(\d+)", re.IGNORECASE)
TOKEN_LOCK = threading.Lock()
CURRENT_TOKEN = None


def http_req(method, url, headers=None, params=None, data=None, timeout=15):
  if HAS_CFFI:
    return cffi_requests.request(
        method,
        url,
        headers=headers,
        params=params,
        data=data,
        impersonate="chrome",
        timeout=timeout,
    )
  return requests.request(
      method, url, headers=headers, params=params, data=data, timeout=timeout
  )


def get_oauth_token(force_refresh=False):
  global CURRENT_TOKEN
  with TOKEN_LOCK:
    if CURRENT_TOKEN and not force_refresh:
      return CURRENT_TOKEN

    client_id, client_secret = (
        base64.b64decode(BASIC_AUTH).decode().split(":", 1)
    )
    token_url = f"https://{AUTH_HOST}/oauth2/token"

    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "Accept": "application/json",
        "User-Agent": WEB_HEADERS["User-Agent"],
        "Origin": f"https://{SITE_HOST}",
        "Referer": f"https://{SITE_HOST}/",
    }
    payload = {
        "grant_type": "client_credentials",
        "client_id": client_id,
        "client_secret": client_secret,
        "scope": "offline openid",
    }

    r = http_req("POST", token_url, headers=headers, data=payload, timeout=15)
    r.raise_for_status()
    token = r.json().get("access_token")
    if not token:
      raise RuntimeError(f"Failed to retrieve access_token: {r.text}")
    CURRENT_TOKEN = token
    return token


def make_dsp_headers(token):
  return {
      "Authorization": f"Basic {BASIC_AUTH}",
      "x-access-token": token,
      "Accept": "application/json",
      "User-Agent": WEB_HEADERS["User-Agent"],
      "Origin": f"https://{SITE_HOST}",
      "Referer": f"https://{SITE_HOST}/",
  }


def get_next_build_id():
  r = http_req("GET", f"https://{SITE_HOST}/", headers=WEB_HEADERS, timeout=15)
  r.raise_for_status()
  match = re.search(r'"buildId"\s*:\s*"([^"]+)"', r.text)
  if not match:
    raise RuntimeError("Could not find Next.js buildId on homepage.")
  return match.group(1)


def fetch_live_channels(dsp_headers):
  print("1. Fetching Live TV & News channels...", flush=True)
  url = f"https://{DSP_HOST}/live/epg/US/website?program_size=1&dma=501&market=nyNewYorkCity,pbs-wnet,pbs-wnjt,pbs-wliw"
  r = http_req("GET", url, headers=dsp_headers, timeout=20)
  r.raise_for_status()

  items, seen = [], set()
  for ch in r.json().get("channels", []):
    ch_id = ch.get("_id")
    if not ch_id or ch_id in seen:
      continue
    seen.add(ch_id)

    genres = ch.get("genres") or ["Live TV"]
    sub = genres[0] if isinstance(genres, list) and genres else "Live TV"
    items.append({
        "id": ch_id,
        "video_id": ch.get("video_id") or ch_id,
        "chno": ch.get("channel_number", ""),
        "title": ch.get("name", "Unknown Channel"),
        "logo": ch.get("logo", ""),
        "group": f"Live TV - {sub}",
        "kind": 0,
    })
  print(f"   -> Loaded {len(items)} Live TV channels.", flush=True)
  return items


def fetch_movies(build_id):
  print("2. Fetching all Movies...", flush=True)
  url = f"https://{SITE_HOST}/_next/data/{build_id}/movies.json"
  r = http_req("GET", url, headers=WEB_HEADERS, timeout=20)
  r.raise_for_status()

  rails = r.json().get("pageProps", {}).get("page", {}).get("rails", [])
  items, seen = [], set()

  for rail in rails:
    cat_name = rail.get("category", {}).get("name", "Movies")
    for card in rail.get("cards", []):
      mid = card.get("id")
      if not mid or mid in seen:
        continue
      seen.add(mid)
      items.append({
          "id": mid,
          "video_id": mid,
          "chno": "",
          "title": card.get("title", "Untitled Movie"),
          "logo": card.get("image", ""),
          "group": f"Movies - {cat_name}",
          "kind": 1,
      })
  print(f"   -> Loaded {len(items)} unique Movies.", flush=True)
  return items


def fetch_show_episodes(build_id, show_card):
  slug = show_card.get("slug")
  show_title = show_card.get("title", "Unknown Show")
  show_logo = show_card.get("image", "")
  if not slug:
    return []

  url = f"https://{SITE_HOST}/_next/data/{build_id}/shows/{slug}.json"
  for attempt in range(3):
    try:
      r = http_req(
          "GET", url, headers=WEB_HEADERS, params={"slug": slug}, timeout=15
      )
      if r.status_code != 200:
        time.sleep(0.5 * (attempt + 1))
        continue

      pdp = r.json().get("pageProps", {}).get("page", {}).get("pdp", {})
      seasons = pdp.get("seasons") or []
      episodes = []

      if seasons:
        for s in seasons:
          s_num = s.get("season", {}).get("number", 1)
          for idx, ep in enumerate(s.get("cards", []), start=1):
            ep_id = ep.get("id")
            if not ep_id:
              continue
            ep_title = ep.get("title") or f"Episode {idx}"
            full_title = (
                f"{show_title} - S{int(s_num):02d}E{idx:02d} - {ep_title}"
            )
            episodes.append({
                "id": ep_id,
                "video_id": ep_id,
                "chno": "",
                "title": full_title,
                "logo": ep.get("image") or show_logo,
                "group": f"Shows - {show_title}",
                "kind": 2,
            })
      elif pdp.get("videoId"):
        vid = pdp["videoId"]
        episodes.append({
            "id": vid,
            "video_id": vid,
            "chno": "",
            "title": show_title,
            "logo": show_logo,
            "group": "Shows - Specials",
            "kind": 2,
        })
      return episodes
    except Exception:
      time.sleep(0.5 * (attempt + 1))
  return []


def fetch_all_shows(build_id):
  print("3. Fetching Shows catalog and expanding episodes...", flush=True)
  url = f"https://{SITE_HOST}/_next/data/{build_id}/shows.json"
  r = http_req("GET", url, headers=WEB_HEADERS, timeout=20)
  r.raise_for_status()

  rails = r.json().get("pageProps", {}).get("page", {}).get("rails", [])
  unique_shows = {
      c["id"]: c
      for rail in rails
      for c in rail.get("cards", [])
      if c.get("id")
  }

  total_shows = len(unique_shows)
  all_episodes = []
  completed = 0

  with ThreadPoolExecutor(max_workers=10) as pool:
    futures = [
        pool.submit(fetch_show_episodes, build_id, card)
        for card in unique_shows.values()
    ]
    for fut in as_completed(futures):
      all_episodes.extend(fut.result())
      completed += 1
      if completed % 25 == 0 or completed == total_shows:
        print(
            f"   -> Expanded {completed}/{total_shows} series"
            f" ({len(all_episodes)} episodes so far)...",
            flush=True,
        )

  print(f"   -> Total episodes collected: {len(all_episodes)}.", flush=True)
  return all_episodes


def resolve_m3u8(item):
  vid = item.get("video_id") or item.get("id")
  if not vid:
    return item, None, "No video_id"

  play_url = f"https://{DSP_HOST}/video/play/{vid}/1920/1080"
  params = {
      "page_url": f"https://{SITE_HOST}/channels",
      "device_devicetype": "desktop_web",
      "app_version": "0.0.0",
      "app_bundle": "web.localnow",
      "ssid": "",
  }

  last_reason = "Unknown"
  for attempt in range(4):
    try:
      token = get_oauth_token(force_refresh=(attempt == 2))
      headers = make_dsp_headers(token)
      r = http_req(
          "GET", play_url, headers=headers, params=params, timeout=15
      )
      if r.status_code == 200:
        data = r.json()
        m3u8 = data.get("video_m3u8") or data.get("stream_url") or data.get("url")
        if m3u8:
          return item, m3u8, "OK"
        last_reason = "No video_m3u8 in JSON"
      elif r.status_code == 401:
        get_oauth_token(force_refresh=True)
        last_reason = "HTTP 401"
      elif r.status_code == 429:
        last_reason = "HTTP 429 (Rate Limited)"
        time.sleep(1.5 * (attempt + 1))
        continue
      else:
        last_reason = f"HTTP {r.status_code}"
    except Exception as e:
      last_reason = type(e).__name__

    time.sleep(0.6 * (attempt + 1))

  return item, None, last_reason


def sort_key(entry):
  item, _ = entry
  kind = item["kind"]
  group = item["group"].lower()
  title = item["title"]

  if kind == 0:
    return (0, group, title.lower(), 0, 0)
  if kind == 1:
    return (1, group, title.lower(), 0, 0)

  m = EP_PATTERN.match(title)
  if m:
    return (
        2,
        m.group(1).lower(),
        int(m.group(2)),
        int(m.group(3)),
        title.lower(),
    )
  return (2, group, 0, 0, title.lower())


def main():
  print("0. Minting fresh OAuth2 access token...", flush=True)
  access_token = get_oauth_token()
  print("   -> Token acquired successfully!", flush=True)
  dsp_headers = make_dsp_headers(access_token)

  build_id = get_next_build_id()
  print(f"Detected live Next.js buildId: {build_id}\n", flush=True)

  raw_catalog = (
      fetch_live_channels(dsp_headers)
      + fetch_movies(build_id)
      + fetch_all_shows(build_id)
  )

  # Deduplicate catalog BEFORE resolving so progress counts only unique items
  unique_catalog = []
  seen_catalog_ids = set()
  for item in raw_catalog:
    if item["id"] not in seen_catalog_ids:
      seen_catalog_ids.add(item["id"])
      unique_catalog.append(item)
  total_items = len(unique_catalog)
  print(
    f"\n4. Resolving playable .m3u8 links for {total_items} unique items"
    f" (filtered {len(raw_catalog) - total_items} duplicates)...",
    flush=True,
  )
  resolved_entries = []
  failed_reasons = {}
  processed = 0

  with ThreadPoolExecutor(max_workers=10) as pool:
    futures = [pool.submit(resolve_m3u8, item) for item in unique_catalog]
    for fut in as_completed(futures):
      item, stream_url, reason = fut.result()
      processed += 1
      if stream_url:
        resolved_entries.append((item, stream_url))
      else:
        failed_reasons[reason] = failed_reasons.get(reason, 0) + 1
      if processed % 250 == 0 or processed == total_items:
        pct = (processed / total_items) * 100 if total_items else 100
        print(
          f"   -> Progress: {processed}/{total_items} ({pct:.1f}%) |"
          f" Playable streams found: {len(resolved_entries)}",
          flush=True,
        )
  print(
    "\n5. Sorting playable streams by category, title, season & episode...",
    flush=True,
  )
  resolved_entries.sort(key=sort_key)
  m3u_lines = ["#EXTM3U"]
  for item, stream_url in resolved_entries:
    chno = f' tvg-chno="{item["chno"]}"' if item["chno"] else ""
    clean_title = item["title"].replace(",", " -")
    m3u_lines.append(
      f'#EXTINF:-1 tvg-id="{item["id"]}"{chno} tvg-name="{clean_title}"'
      f' tvg-logo="{item["logo"]}" group-title="{item["group"]}",{clean_title}'
    )
    m3u_lines.append(stream_url)
  with open("buzzfeedtv_complete.m3u", "w", encoding="utf-8") as f:
    f.write("\n".join(m3u_lines) + "\n")
  print(
    f"\nDone! Exported {len(resolved_entries)}/{total_items} unique playable"
    " streams to buzzfeedtv_complete.m3u.",
    flush=True,
  )
  if failed_reasons:
    print("Skipped summary:", failed_reasons, flush=True)


if __name__ == "__main__":
  main()
