import json
import os
import time
import random
import datetime
import urllib.request
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed

# ==================== KONFIGURIMI ====================
PAGES = 2               # sa faqe për çdo kërkim (100 repos/faqe)
MAX_AGE_DAYS = 21       # vetëm manifest-e të përditësuara brenda 3 javësh
SEARCH_MAX_AGE_DAYS = 21  # kërkimi vetë: mos shfaq repo me push më të vjetër se kaq
RAW_WORKERS = 12        # sa repo-t kontrollohen njëkohësisht (raw.githubusercontent nuk ka limit)

QUERIES = [
    #'"nuvio" "main* manifest.json" in:name,description,readme',
    #'"nuvio * providers" in:name,description,readme',
    #'"nuvio * plugins" "manifest.json" in:name,description,readme',
    '"nuvio" "providers" "manifest.json" in:name,description,readme',
    # shto fraza këtu sipas dëshirës
]
# ====================================================

TOKEN = os.environ["GH_TOKEN"]
API = "https://api.github.com"
OUT_FILE = "nuvio-manifests.txt"

# --- AUTO-LIMIT: GitHub Search API lejon 10 kërkime/min ---
GITHUB_SEARCH_LIMIT = 10
SAFE_REQUESTS = GITHUB_SEARCH_LIMIT - 1
SLEEP_BETWEEN_SEARCHES = 60 / SAFE_REQUESTS      # ~6.7s mes kërkimeve
SLEEP_BETWEEN_COMMITS = 0.5                      # commits API: 5000/orë → 0.5s e sigurt

# ---------------- ndihmës ----------------

def gh_get(url):
    req = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {TOKEN}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "nuvio-manifest-hunter",
    })
    with urllib.request.urlopen(req) as r:
        return json.loads(r.read().decode())

def fetch_text(url):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "nuvio-manifest-hunter"})
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.read().decode("utf-8", errors="replace")
    except Exception:
        return None

def is_recent(date_str, max_age_days):
    """True nëse data është brenda max_age_days (strikte, me orë)."""
    dt = datetime.datetime.fromisoformat(date_str.replace("Z", "+00:00"))
    age_seconds = (datetime.datetime.now(datetime.timezone.utc) - dt).total_seconds()
    return age_seconds <= max_age_days * 86400

def is_nuvio_manifest(text):
    """True vetëm nëse JSON ka 'scrapers' OSE 'providers' (listë jo-boshe)."""
    try:
        data = json.loads(text)
    except Exception:
        return False
    if not isinstance(data, dict):
        return False
    for key in ("scrapers", "providers"):
        if key in data and isinstance(data[key], list) and data[key]:
            return True
    return False

# ---------------- hapat ----------------

def search_repos(query, pages):
    """Faza 1: kërko repos me filtrin e moshës (pushed:>DATA)."""
    repos = []
    cutoff = (datetime.datetime.now(datetime.timezone.utc)
              - datetime.timedelta(days=SEARCH_MAX_AGE_DAYS)).strftime("%Y-%m-%d")
    full_query = f"{query} pushed:>{cutoff}"
    q = urllib.parse.quote(full_query)
    print(f"  (me filtrin pushed:>{cutoff})")
    for page in range(1, pages + 1):
        url = f"{API}/search/repositories?q={q}&sort=updated&order=desc&per_page=100&page={page}"
        data = gh_get(url)
        for item in data.get("items", []):
            repos.append((item["full_name"], item["default_branch"]))
        print(f"  faqja {page}: +{len(data.get('items', []))} repos")
        if len(data.get("items", [])) < 100:
            break
        time.sleep(SLEEP_BETWEEN_SEARCHES)
    return repos

def check_manifest(full_name, branch):
    """Faza 2: a ekziston manifest.json dhe a është format Nuvio? (parallel, pa limit)."""
    raw_url = f"https://raw.githubusercontent.com/{full_name}/{branch}/manifest.json"
    text = fetch_text(raw_url)
    if text is None:
        return None
    if not is_nuvio_manifest(text):
        return None
    return raw_url

def get_manifest_date(full_name):
    """Faza 3: data e fundit e ndryshimit të manifest.json (commits API)."""
    url = f"{API}/repos/{full_name}/commits?path=manifest.json&per_page=1"
    try:
        data = gh_get(url)
        if data:
            return data[0]["commit"]["committer"]["date"]
    except Exception:
        pass
    return None

# ---------------- programi kryesor ----------------

def main():
    total_requests = len(QUERIES) * PAGES
    print(f"Konfigurim: {len(QUERIES)} kërkime × {PAGES} faqe = {total_requests} kërkesa search API")
    print(f"Pritje mes kërkimeve: {SLEEP_BETWEEN_SEARCHES:.1f}s | Worker-e paralel: {RAW_WORKERS}\n")

    # --- FAZA 1: kërko repos ---
    all_repos = {}
    for query in QUERIES:
        print(f"Kërkim: {query}")
        for full_name, branch in search_repos(query, PAGES):
            all_repos[full_name] = branch   # deduplikim automatik
        time.sleep(SLEEP_BETWEEN_SEARCHES)
    print(f"\n{len(all_repos)} repos unike. Duke kontrolluar manifest-et (parallel)...")

    # --- FAZA 2: ekziston + format Nuvio ---
    candidates = []
    with ThreadPoolExecutor(max_workers=RAW_WORKERS) as ex:
        futures = {ex.submit(check_manifest, name, branch): name
                   for name, branch in all_repos.items()}
        done = 0
        for fut in as_completed(futures):
            done += 1
            raw_url = fut.result()
            if raw_url:
                candidates.append(raw_url)
            if done % 50 == 0:
                print(f"  [{done}/{len(all_repos)}] ...")
            time.sleep(random.uniform(0.1, 0.3))
    print(f"\n✅ {len(candidates)} manifest-e Nuvio të gjetura. Duke kontrolluar moshën...")

    # --- FAZA 3: mosha ≤ MAX_AGE_DAYS ---
    cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=MAX_AGE_DAYS)
    kept, dropped_old = [], 0
    for raw_url in candidates:
        parts = raw_url.split("/")
        full_name = f"{parts[3]}/{parts[4]}"
        date = get_manifest_date(full_name)
        time.sleep(SLEEP_BETWEEN_COMMITS)
        if date and is_recent(date, MAX_AGE_DAYS):
            kept.append((raw_url, date))
            print(f"  ✅ {full_name} ({date[:10]})")
        else:
            dropped_old += 1
            print(f"  ⏭️  {full_name} (i vjetër: {date[:10] if date else 'i panjohur'})")

    # --- FAZA 4: ruaj (më i riu i pari) ---
    with open(OUT_FILE, "w", encoding="utf-8") as f:
        f.write(f"# Nuvio manifests — përditësimi i fundit: {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())}\n")
        f.write(f"# Filtruar: manifest.json Nuvio, të përditësuara brenda {MAX_AGE_DAYS} ditësh (pas {cutoff:%Y-%m-%d})\n")
        f.write(f"# Gjithsej: {len(kept)}\n\n")
        for raw_url, date in sorted(kept, key=lambda x: x[1], reverse=True):
            f.write(f"{raw_url}\n")

    print(f"\nU ruajtën {len(kept)} URL në {OUT_FILE} (u hoqën {dropped_old} të vjetër)")

if __name__ == "__main__":
    main()
