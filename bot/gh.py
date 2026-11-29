"""Minimal GitHub contents-API helper. Writes ONLY to caringwellness2-commits/solana-paper-trader
(main branch), and only the files index.html, state.json and live_signals.json at the repo root."""
import base64, os, requests

REPO = "caringwellness2-commits/solana-paper-trader"
BRANCH = "main"
ALLOWED = {"index.html", "state.json", "live_signals.json"}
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


def put_files(files, message):
    """Commit several root files in ONE commit via the git data API. files: {path: bytes}.
    Returns (commit_sha, {path: blob_sha}). Retries if main moved underneath us."""
    for path in files:
        if path not in ALLOWED:
            raise ValueError(f"refusing to write {path}: only {ALLOWED} allowed")
    g = f"{API}/repos/{REPO}/git"
    for attempt in range(4):
        r = requests.get(f"{g}/ref/heads/{BRANCH}", headers=headers(), timeout=(10, 20))
        r.raise_for_status()
        parent = r.json()["object"]["sha"]
        r = requests.get(f"{g}/commits/{parent}", headers=headers(), timeout=(10, 20))
        r.raise_for_status()
        base_tree = r.json()["tree"]["sha"]
        tree, blobs = [], {}
        for path, data in files.items():
            rb = requests.post(f"{g}/blobs", headers=headers(), timeout=(10, 40),
                               json={"content": base64.b64encode(data).decode(), "encoding": "base64"})
            rb.raise_for_status()
            blobs[path] = rb.json()["sha"]
            tree.append({"path": path, "mode": "100644", "type": "blob", "sha": blobs[path]})
        rt = requests.post(f"{g}/trees", headers=headers(), json={"base_tree": base_tree, "tree": tree},
                           timeout=(10, 40))
        rt.raise_for_status()
        rc = requests.post(f"{g}/commits", headers=headers(), timeout=(10, 40),
                           json={"message": message, "tree": rt.json()["sha"], "parents": [parent]})
        rc.raise_for_status()
        commit = rc.json()["sha"]
        ru = requests.patch(f"{g}/refs/heads/{BRANCH}", headers=headers(), json={"sha": commit, "force": False},
                            timeout=(10, 20))
        if ru.status_code == 200:
            return commit, blobs
        if ru.status_code in (409, 422) and attempt < 3:
            continue  # main moved (another push); rebuild on the new head
        raise RuntimeError(f"update ref: HTTP {ru.status_code} {ru.text[:300]}")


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
