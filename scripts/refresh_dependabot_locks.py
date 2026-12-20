# -*- coding: utf-8 -*-
"""Обновление requirements.lock в ветках открытых PR Dependabot (pip).

Запускается из .github/workflows/dependabot-lock.yml (schedule / workflow_dispatch)
на main. pull_request_target в публичных репозиториях блокируется GitHub
(startup_failure), поэтому ветки Dependabot обрабатываются из доверенного запуска.

Для каждой ветки dependabot/pip/*:
  1. checkout ветки из origin;
  2. python -X utf8 scripts/update_lock.py (перегенерация lock под новые пины);
  3. если lock изменился — commit и push в ветку PR;
  4. перезапуск Unit Tests на ветке через workflow_dispatch tests.yml
     (пуши, сделанные GITHUB_TOKEN, новых запусков workflow не создают).

Переменные окружения: GITHUB_REPOSITORY, GITHUB_API_URL, GH_TOKEN (или GITHUB_TOKEN),
INPUT_REF (необязательно — конкретная ветка вместо автопоиска PR Dependabot).
"""
import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

API_VERSION = "2022-11-28"
LOCK_COMMIT_MSG = "deps(python): regenerate requirements.lock"


def api_base(api_url: str, repo: str) -> str:
    return "%s/repos/%s" % (api_url.rstrip("/"), repo)


def dispatch_url(api_url: str, repo: str) -> str:
    return api_base(api_url, repo) + "/actions/workflows/tests.yml/dispatches"


def api_request(method, url, token, data=None):
    headers = {
        "Authorization": "Bearer " + token,
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": API_VERSION,
        "Content-Type": "application/json",
        "User-Agent": "shorts-bot-ci",
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(data).encode("utf-8") if data is not None else None,
        headers=headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            body = resp.read().decode("utf-8")
            return resp.status, (json.loads(body) if body else {})
    except urllib.error.HTTPError as exc:
        return exc.code, {"message": exc.read().decode("utf-8", "ignore")[:300]}


def dependabot_pip_branches(prs):
    """Ветки открытых PR Dependabot с обновлениями pip (dependabot/pip/*)."""
    branches = []
    for pr in prs:
        if pr.get("state", "open") != "open":
            continue
        if (pr.get("user") or {}).get("login") != "dependabot[bot]":
            continue
        ref = (pr.get("head") or {}).get("ref") or ""
        if ref.startswith("dependabot/pip/"):
            branches.append(ref)
    return sorted(set(branches))


def list_open_prs(api_url, repo, token):
    status, data = api_request("GET", api_base(api_url, repo) + "/pulls?state=open&per_page=100", token)
    if status != 200:
        raise RuntimeError("GET pulls: HTTP %s: %s" % (status, data))
    return data


def dispatch_tests(api_url, repo, token, ref):
    """Перезапустить Unit Tests на ветке ref."""
    status, data = api_request("POST", dispatch_url(api_url, repo), token, {"ref": ref})
    if status != 204:
        raise RuntimeError("dispatch tests.yml на %s: HTTP %s: %s" % (ref, status, data))


def _git(root, *args, check=True):
    return subprocess.run(["git", *args], cwd=str(root), capture_output=True, text=True, check=check)


def refresh_branch(branch, root, run_update=None):
    """Перегенерировать lock в ветке branch. Возвращает True, если был коммит."""
    root = Path(root)
    _git(root, "fetch", "origin", "+refs/heads/*:refs/remotes/origin/*")
    _git(root, "checkout", "-B", branch, "origin/" + branch)
    if run_update is None:
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", "scripts/update_lock.py"],
            cwd=str(root), capture_output=True, text=True,
        )
        if proc.returncode != 0:
            raise RuntimeError("update_lock.py: %s" % ((proc.stderr or proc.stdout)[-500:]))
    else:
        run_update(root)
    changed = bool(_git(root, "diff", "--name-only", "--", "requirements.lock").stdout.strip())
    if not changed:
        return False
    _git(root, "config", "user.name", "github-actions[bot]")
    _git(root, "config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com")
    _git(root, "add", "requirements.lock")
    _git(root, "commit", "-m", LOCK_COMMIT_MSG)
    _git(root, "push", "origin", "HEAD:" + branch)
    return True


def run(api_url, repo, token, input_ref, root, out=print):
    if input_ref:
        branches = [input_ref]
    else:
        branches = dependabot_pip_branches(list_open_prs(api_url, repo, token))
    if not branches:
        out("открытых PR Dependabot с pip-обновлениями нет — нечего обновлять")
        return 0
    failed = 0
    for branch in branches:
        try:
            changed = refresh_branch(branch, root)
        except Exception as exc:  # noqa: BLE001
            failed += 1
            out("%s: ошибка: %s" % (branch, exc))
            continue
        out("%s: %s" % (branch, "requirements.lock обновлён и запушен" if changed
                        else "requirements.lock уже актуален"))
        try:
            dispatch_tests(api_url, repo, token, branch)
            out("%s: Unit Tests перезапущены" % branch)
        except Exception as exc:  # noqa: BLE001
            failed += 1
            out("%s: не удалось перезапустить Unit Tests: %s" % (branch, exc))
    _git(root, "checkout", "-f", "main", check=False)
    return 1 if failed else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Обновление requirements.lock в ветках PR Dependabot")
    parser.add_argument("--ref", default=os.environ.get("INPUT_REF", "").strip(),
                        help="ветка Dependabot (по умолчанию — все открытые PR Dependabot с pip)")
    parser.add_argument("--root", default=str(Path(__file__).resolve().parents[1]))
    args = parser.parse_args(argv)
    api_url = os.environ.get("GITHUB_API_URL", "https://api.github.com")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    if not repo or not token:
        sys.stderr.write("нужны GITHUB_REPOSITORY и GH_TOKEN/GITHUB_TOKEN\n")
        return 2
    return run(api_url, repo, token, args.ref, args.root)


if __name__ == "__main__":
    raise SystemExit(main())
