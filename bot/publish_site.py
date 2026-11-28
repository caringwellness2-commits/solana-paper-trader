#!/usr/bin/env python3
"""Commit site/index.html to the repo root and enable GitHub Pages (main, /)."""
import os, sys, requests
from gh import put_file, token, headers, API, REPO, BRANCH

BASE = os.path.dirname(os.path.abspath(__file__))


def main():
    if not token():
        print("GITHUB_TOKEN_PAPER_TRADER not set; not publishing")
        return 1
    data = open(os.path.join(BASE, "site", "index.html"), "rb").read()
    print("index.html commit:", put_file("index.html", data, "Update paper-trading dashboard index.html")[0])
    r = requests.post(f"{API}/repos/{REPO}/pages", headers=headers(), timeout=30,
                      json={"source": {"branch": BRANCH, "path": "/"}})
    if r.status_code in (201, 200):
        print("Pages enabled:", r.json().get("html_url"))
    elif r.status_code == 409:
        print("Pages already enabled")
    else:
        print(f"Pages enable failed: HTTP {r.status_code} {r.text[:300]}")
    g = requests.get(f"{API}/repos/{REPO}/pages", headers=headers(), timeout=30)
    if g.status_code == 200:
        j = g.json()
        print("Pages status:", j.get("status"), j.get("html_url"), j.get("source"))
    else:
        print("Pages GET:", g.status_code, g.text[:200])
    return 0


if __name__ == "__main__":
    sys.exit(main())
