from flask import Flask, request, jsonify, send_from_directory
import requests
from bs4 import BeautifulSoup
from urllib.parse import urljoin, urlparse, parse_qs
from concurrent.futures import ThreadPoolExecutor, as_completed
import re
import warnings

warnings.filterwarnings("ignore", message="Unverified HTTPS request")

app = Flask(__name__, static_folder="static")

UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"

# Known logo hosting domains — results from these are more trustworthy
LOGO_SITES = [
    "worldvectorlogo.com", "seeklogo.com", "brandslogos.com",
    "logowik.com", "logos-world.net", "wikimedia.org",
    "commons.wikimedia.org", "upload.wikimedia.org",
    "cdn.worldvectorlogo.com", "logodownload.org",
    "1000logos.net", "pngimg.com",
]

FORMAT_PRIORITY = {".svg": 0, ".ai": 1, ".png": 2, ".jpg": 3, ".jpeg": 3}
MIN_LOGO_SIZE = 1500  # bytes — skip images smaller than this


def robust_get(url, **kwargs):
    kwargs.setdefault("timeout", 5)
    kwargs.setdefault("headers", {"User-Agent": UA})
    kwargs.setdefault("allow_redirects", True)
    try:
        return requests.get(url, **kwargs)
    except requests.exceptions.SSLError:
        try:
            return requests.get(url, verify=False, **kwargs)
        except requests.RequestException:
            return None
    except requests.RequestException:
        return None


def robust_head(url, **kwargs):
    kwargs.setdefault("timeout", 3)
    kwargs.setdefault("headers", {"User-Agent": UA})
    kwargs.setdefault("allow_redirects", True)
    # Try HEAD first, fall back to GET only on SSL error
    try:
        return requests.head(url, **kwargs)
    except requests.exceptions.SSLError:
        try:
            return requests.head(url, verify=False, **kwargs)
        except requests.RequestException:
            return None
    except requests.RequestException:
        return None


def guess_domain(company_name):
    clean = re.sub(r"[^a-zA-Z0-9 ]", "", company_name).strip().lower().replace(" ", "")
    if not clean:
        return []
    return [f"{clean}.{tld}" for tld in ["com", "io", "co", "org", "net"]]


def google_lucky(query):
    """Follow Google 'I'm Feeling Lucky' redirect. Returns final URL or None."""
    try:
        resp = requests.get(
            "https://www.google.com/search",
            params={"q": query, "btnI": "1"},
            headers={"User-Agent": UA}, timeout=5, allow_redirects=True,
        )
        final = resp.url
        if "url?q=" in final:
            real = parse_qs(urlparse(final).query).get("q", [None])[0]
            if real:
                final = real
        if "google." not in urlparse(final).netloc:
            return final
    except requests.RequestException:
        pass
    return None


def resolve_domain(company_name):
    def check(domain):
        resp = robust_head(f"https://{domain}")
        if resp and resp.status_code < 400:
            return urlparse(resp.url).netloc
        return None

    # Check all guessed domains in parallel
    domains = guess_domain(company_name)
    with ThreadPoolExecutor(max_workers=len(domains) + 1) as pool:
        # Submit domain checks + Google lucky in parallel
        domain_futures = {pool.submit(check, d): d for d in domains}
        google_future = pool.submit(google_lucky, f"{company_name} official site")

        # Prefer .com first, then others in order
        for domain in domains:
            future = next(f for f, d in domain_futures.items() if d == domain)
            result = future.result()
            if result:
                return result

        # Fall back to Google
        domain_url = google_future.result()
        if domain_url:
            domain = urlparse(domain_url).netloc
            if domain:
                result = check(domain)
                return result or domain
    return None


def score_url(url):
    """Score a URL by format. Lower = better. Returns None if not an image."""
    if url.startswith("data:"):
        return None  # Skip data URIs entirely

    path = urlparse(url).path.lower()
    query = urlparse(url).query.lower()
    for ext, score in FORMAT_PRIORITY.items():
        if path.endswith(ext):
            return score
    combined = path + query
    if "svg" in combined:
        return 0
    if "png" in combined:
        return 2
    if any(x in combined for x in ["jpg", "jpeg"]):
        return 3
    return None


def format_label(score):
    if score < 1:
        return "svg"
    if score < 3:
        return "png"
    return "jpg"


def validate_image(url):
    """Check that URL returns a real image of reasonable size."""
    if url.startswith("data:"):
        return False
    resp = robust_head(url)
    if not resp or resp.status_code != 200:
        return False
    ct = resp.headers.get("Content-Type", "")
    if not ("image" in ct or "svg" in ct or "octet-stream" in ct):
        return False
    # Check size — skip tiny icons
    cl = resp.headers.get("Content-Length")
    if cl and int(cl) < MIN_LOGO_SIZE:
        return False
    return True


def is_from_logo_site(url):
    """Check if URL is from a known logo hosting site."""
    host = urlparse(url).netloc.lower()
    return any(site in host for site in LOGO_SITES)


# ── Source 1: Scrape company website ──────────────────────────────────────────

def scrape_site_logos(domain):
    """Scrape logos from company website. Returns list of candidates."""
    results = []
    base = f"https://{domain}"

    resp = robust_get(base)
    if not resp or resp.status_code != 200:
        return results

    soup = BeautifulSoup(resp.text, "html.parser")

    # 1. Apple-touch-icon (usually a nice 180x180 logo)
    for link in soup.find_all("link", href=True):
        rel = " ".join(link.get("rel", []))
        href = link["href"]
        if "apple-touch" in rel:
            full = urljoin(base, href)
            s = score_url(full)
            if s is not None:
                results.append({"url": full, "score": s, "source": "website"})

    # 2. SVG favicon (best quality)
    for link in soup.find_all("link", href=True):
        rel = " ".join(link.get("rel", []))
        href = link["href"]
        if "icon" in rel and ("svg" in href.lower() or "svg" in link.get("type", "")):
            full = urljoin(base, href)
            results.append({"url": full, "score": 0, "source": "website"})

    # 3. Images with "logo" explicitly in tag attributes
    for img in soup.find_all("img", src=True):
        tag_str = str(img).lower()
        if any(kw in tag_str for kw in ["logo", "brand"]):
            full = urljoin(base, img["src"])
            s = score_url(full)
            if s is not None:
                results.append({"url": full, "score": s, "source": "website"})

    # 4. OG image (usually a decent brand image)
    og = soup.find("meta", property="og:image")
    if og and og.get("content"):
        full = urljoin(base, og["content"])
        s = score_url(full)
        if s is not None:
            results.append({"url": full, "score": s + 0.5, "source": "website"})

    # 5. Common logo paths
    for path in ["/favicon.svg", "/logo.svg", "/apple-touch-icon.png"]:
        full = urljoin(base, path)
        s = score_url(full)
        if s is not None:
            results.append({"url": full, "score": s + 0.1, "source": "website"})

    return results


# ── Source 2: Google search for logos ─────────────────────────────────────────

def scrape_logos_from_page(page_url, company_name):
    """Scrape a landing page for logo images."""
    results = []
    resp = robust_get(page_url)
    if not resp or resp.status_code != 200:
        return results

    soup = BeautifulSoup(resp.text, "html.parser")
    cn = company_name.lower()
    from_logo_site = is_from_logo_site(page_url)

    for img in soup.find_all("img", src=True):
        full = urljoin(page_url, img["src"])
        s = score_url(full)
        if s is None:
            continue
        alt = (img.get("alt", "") + " " + img.get("title", "")).lower()
        url_lower = full.lower()

        # On logo sites, be more permissive — most images there are logos
        if from_logo_site:
            # Boost if company name matches
            bonus = -1 if (cn in url_lower or cn in alt) else 0
            results.append({"url": full, "score": s + bonus, "source": "google search"})
        else:
            # On other sites, require "logo" or company name
            if "logo" in url_lower or "logo" in alt or cn in alt or cn in url_lower:
                bonus = -0.5 if (cn in url_lower or cn in alt) else 0
                results.append({"url": full, "score": s + bonus, "source": "google search"})

    # Also check download links
    for a in soup.find_all("a", href=True):
        full = urljoin(page_url, a["href"])
        s = score_url(full)
        text = a.get_text("", strip=True).lower()
        if s is not None and ("download" in text or "svg" in text or "logo" in text):
            bonus = -0.5 if cn in full.lower() else 0
            results.append({"url": full, "score": s + bonus, "source": "google search"})

    return results


def search_google_logos(company_name):
    """Search Google for logo images. Returns list of candidates."""
    results = []
    seen_pages = set()

    # Targeted queries — try logo sites first, then general
    queries = [
        f"{company_name} logo site:worldvectorlogo.com",
        f"{company_name} logo site:seeklogo.com",
        f"{company_name} logo svg",
        f"{company_name} logo png transparent",
        f"{company_name} logo",
    ]

    # Fire all Google Lucky queries in parallel
    with ThreadPoolExecutor(max_workers=len(queries)) as pool:
        lucky_urls = list(pool.map(google_lucky, queries))

    # Collect unique landing pages
    pages_to_scrape = []
    for url in lucky_urls:
        if not url:
            continue
        norm = urlparse(url).netloc + urlparse(url).path
        if norm in seen_pages:
            continue
        seen_pages.add(norm)

        # Direct image file?
        s = score_url(url)
        if s is not None:
            results.append({"url": url, "score": s, "source": "google search"})
        else:
            pages_to_scrape.append(url)

    # Scrape all landing pages in parallel
    if pages_to_scrape:
        with ThreadPoolExecutor(max_workers=len(pages_to_scrape)) as pool:
            page_results = list(pool.map(
                lambda u: scrape_logos_from_page(u, company_name),
                pages_to_scrape
            ))
        for pr in page_results:
            results.extend(pr)

    return results


# ── Main logic ────────────────────────────────────────────────────────────────

def find_logos(company_name, max_results=5):
    """Find up to max_results logo candidates from all sources."""
    # Run domain resolution and Google search in parallel
    with ThreadPoolExecutor(max_workers=2) as pool:
        domain_future = pool.submit(resolve_domain, company_name)
        google_future = pool.submit(search_google_logos, company_name)

        google_results = google_future.result()
        domain = domain_future.result()

    all_candidates = list(google_results)

    # Source 2: Company website (supplement with site scraping)
    if domain:
        all_candidates.extend(scrape_site_logos(domain))

    # Source 3: Google favicon (last resort, always works)
    if domain:
        fav_url = f"https://www.google.com/s2/favicons?domain={domain}&sz=128"
        all_candidates.append({"url": fav_url, "score": 10, "source": "google favicon"})

    # Deduplicate by URL path (ignore query params for dedup)
    seen = set()
    unique = []
    for c in all_candidates:
        parsed = urlparse(c["url"])
        norm = parsed.netloc + parsed.path
        if norm not in seen:
            seen.add(norm)
            unique.append(c)

    # Sort: logo sites first, then by format score
    def sort_key(c):
        site_bonus = -2 if is_from_logo_site(c["url"]) else 0
        return (c["score"] + site_bonus, c["source"])

    unique.sort(key=sort_key)

    # Validate in parallel — check all candidates at once
    with ThreadPoolExecutor(max_workers=min(len(unique), 10)) as pool:
        valid_flags = list(pool.map(validate_image, [c["url"] for c in unique]))

    validated = []
    for c, is_valid in zip(unique, valid_flags):
        if len(validated) >= max_results:
            break
        if is_valid:
            validated.append({
                "url": c["url"],
                "format": format_label(c["score"]),
                "source": c["source"],
                "domain": domain,
            })

    return validated


# ── Routes ────────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    return send_from_directory("static", "index.html")


@app.route("/api/search", methods=["POST"])
def search():
    data = request.get_json()
    company = data.get("company", "").strip()
    if not company:
        return jsonify({"error": "Company name is required"}), 400

    results = find_logos(company)
    if results:
        return jsonify({"success": True, "results": results})
    else:
        return jsonify({"success": False, "error": f"Could not find a logo for '{company}'"}), 404


@app.route("/api/debug", methods=["POST"])
def debug():
    data = request.get_json()
    company = data.get("company", "").strip()
    log = []

    log.append(f"Company: {company}")
    domain = resolve_domain(company)
    log.append(f"Resolved domain: {domain}")

    if domain:
        logos = scrape_site_logos(domain)
        log.append(f"Site logos: {len(logos)}")
        for l in logos[:5]:
            log.append(f"  [{l['score']:.1f}] {l['source']}: {l['url'][:120]}")

    glogos = search_google_logos(company)
    log.append(f"Google logos: {len(glogos)}")
    for l in glogos[:8]:
        log.append(f"  [{l['score']:.1f}] {l['source']}: {l['url'][:120]}")

    # Show final results
    results = find_logos(company)
    log.append(f"Final results: {len(results)}")
    for r in results:
        log.append(f"  {r['format']} via {r['source']}: {r['url'][:120]}")

    return jsonify({"log": log})


if __name__ == "__main__":
    app.run(debug=False, port=5001)
