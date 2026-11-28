"""Minimal GitHub contents-API helper. Writes ONLY to caringwellness2-commits/solana-paper-trader
(main branch), and only the files index.html and state.json at the repo root."""
import base64, os, requests

REPO = "caringwellness2-commits/solana-paper-trader"
BRANCH = "main"
ALLOWED = {"index.html", "state.json"}
API = "https://api.github.com"


def token():
    return os.environ.get("GITHUB_TOKEN_PAPER_TRADER", "").strip()


def headers():
    return {"Authorization": f"Bearer {token()}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "paper-trader-publisher"}


def _get_sha(url):
    r = requests.get(url, headers=headers(), params={"ref": BRANCH}, timeout=(10, 20))
    if r.status_code not in (200, 404):
        raise RuntimeError(f"GET: HTTP {r.status_code} {r.text[:200]}")
    return r.json().get("sha") if r.status_code == 200 else None


def put_file(path, data: bytes, message, known_sha=None):
    """PUT a file. Returns (commit_sha, new_blob_sha). If known_sha is given the GET is
    skipped; on a sha conflict (409/422) it re-reads the sha once and retries."""
    if path not in ALLOWED:
        raise ValueError(f"refusing to write {path}: only {ALLOWED} allowed")
    url = f"{API}/repos/{REPO}/contents/{path}"
    sha = known_sha or _get_sha(url)
    for attempt in range(3):
        body = {"message": message, "content": base64.b64encode(data).decode(), "branch": BRANCH}
        if sha:
            body["sha"] = sha
        r = requests.put(url, headers=headers(), json=body, timeout=(10, 40))
        if r.status_code in (200, 201):
            j = r.json()
            return j.get("commit", {}).get("sha"), j.get("content", {}).get("sha")
        if r.status_code in (409, 422) and attempt < 2:
            sha = _get_sha(url); continue
        raise RuntimeError(f"PUT {path}: HTTP {r.status_code} {r.text[:300]}")


def pages_build_busy(max_age_s=300):
    """True if the latest GitHub Pages build is still queued/building (and younger than
    max_age_s). Pushing during a build cancels it, so the publisher waits instead."""
    import datetime
    r = requests.get(f"{API}/repos/{REPO}/pages/builds/latest", headers=headers(), timeout=15)
    if r.status_code != 200:
        return False
    j = r.json()
    if j.get("status") not in ("queued", "building"):
        return False
    try:
        t = datetime.datetime.strptime(j["created_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
        return (datetime.datetime.now(datetime.timezone.utc) - t).total_seconds() < max_age_s
    except Exception:
        return True


def request_pages_build():
    try:
        r = requests.post(f"{API}/repos/{REPO}/pages/builds", headers=headers(), timeout=15)
        return r.status_code
    except Exception:
        return None
