# pr.py - turn the agent's proposed action into a GitHub Pull Request.
# The PR IS the human approval step: nothing changes in the cluster until a person merges it
# (ArgoCD only deploys the main branch). The agent never pushes to main.
import base64
import json
import logging
import os
import re
import time
import urllib.error
import urllib.request

log = logging.getLogger("oncall-agent.pr")

API = "https://api.github.com"
REPO = os.environ.get("GITHUB_REPO", "Parbodh-ai/k8s-platform")
BASE = os.environ.get("GITHUB_BASE", "main")
VALUES_PATH = os.environ.get("VALUES_PATH", "charts/incident-board/values.yaml")  # the ONLY file it may edit
TOKEN = os.environ.get("GITHUB_TOKEN", "")
ENABLED = os.environ.get("PR_ENABLED", "false").lower() == "true"  # kill switch

_opened = set()  # don't open the same PR twice (alerts repeat)


def _gh(method, path, body=None):
    req = urllib.request.Request(
        API + path,
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={
            "Authorization": f"Bearer {TOKEN}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "oncall-agent",
        },
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.load(resp)


def _file_at(ref):
    data = _gh("GET", f"/repos/{REPO}/contents/{VALUES_PATH}?ref={ref}")
    return base64.b64decode(data["content"]).decode(), data["sha"]


def _has_tag(text, tag):
    return re.search(rf"^\s*tag:\s*{re.escape(tag)}\s*$", text, re.MULTILINE) is not None


def _failing_tags(bundle):
    dep = (bundle.get("facts") or {}).get("deployment") or {}
    return [img.rsplit(":", 1)[1] for img in dep.get("images", []) if ":" in img]


def _body(bundle, d, redact, extra):
    alert = bundle.get("alert", {})
    action = d.get("action", {})
    evidence = "\n".join(f"- {redact(str(e))}" for e in d.get("evidence", []))
    return f"""## oncall-agent proposal - needs human review

**Alert:** `{alert.get("name")}` - {redact(alert.get("summary") or "")}

**Diagnosis** ({d.get("backend")}, confidence: **{d.get("confidence")}**):
{redact(d.get("root_cause") or "")}

**Evidence**
{evidence}

**Proposed action:** `{action.get("type")}` on `{action.get("target")}` - {redact(action.get("reason") or "")}

{extra}

### Before merging
- [ ] The diagnosis matches what you see in the cluster
- [ ] The diff only changes what you expect
- [ ] CI is green

Merging deploys this through ArgoCD. Closing the PR changes nothing.
_Opened automatically by oncall-agent. It can only edit `{VALUES_PATH}` and never pushes to `{BASE}`._
"""


def _open_pr(prefix, new_content, commit_msg, title, body):
    branch = f"oncall-agent/{prefix}-{int(time.time())}"
    head = _gh("GET", f"/repos/{REPO}/git/ref/heads/{BASE}")["object"]["sha"]
    _gh("POST", f"/repos/{REPO}/git/refs", {"ref": f"refs/heads/{branch}", "sha": head})
    _, blob_sha = _file_at(branch)
    _gh(
        "PUT",
        f"/repos/{REPO}/contents/{VALUES_PATH}",
        {
            "message": commit_msg,
            "content": base64.b64encode(new_content.encode()).decode(),
            "sha": blob_sha,
            "branch": branch,
        },
    )
    pr = _gh("POST", f"/repos/{REPO}/pulls", {"title": title, "head": branch, "base": BASE, "body": body})
    return {"status": "opened", "url": pr["html_url"], "number": pr["number"], "branch": branch}


def _revert(bundle, d, redact):
    commits = _gh("GET", f"/repos/{REPO}/commits?sha={BASE}&path={VALUES_PATH}&per_page=2")
    if len(commits) < 2:
        return {"status": "skipped", "reason": "no earlier version of the values file"}
    last, previous = commits[0], commits[1]
    current, _ = _file_at(last["sha"])
    old, _ = _file_at(previous["sha"])
    # SAFETY: only revert if that commit introduced the failing image tag AND it is still on main.
    # (If a human already fixed it, the last change is the fix - reverting it would re-break things.)
    tags = _failing_tags(bundle)
    if not any(_has_tag(current, t) and not _has_tag(old, t) for t in tags):
        return {"status": "skipped", "reason": f"last change does not introduce failing tag(s) {tags} - maybe already fixed"}
    key = ("revert", last["sha"])
    if key in _opened:
        return {"status": "skipped", "reason": "PR already opened for this change"}
    short = last["sha"][:7]
    msg = last["commit"]["message"].splitlines()[0]
    extra = (
        f"**Reverts:** `{short}` \"{redact(msg)}\" by {last['commit']['author']['name']} "
        f"at {last['commit']['author']['date']}"
    )
    result = _open_pr(
        f"revert-{short}",
        old,
        f"Revert {short}: {msg}",
        f"[oncall-agent] Revert {short}: {msg}"[:120],
        _body(bundle, d, redact, extra),
    )
    _opened.add(key)
    return result


def _raise_hpa_max(bundle, d, redact):
    new_max = d["action"]["params"]["max_replicas"]
    current, _ = _file_at(BASE)
    pattern = re.compile(r"^(\s*maxReplicas:\s*)(\d+)", re.MULTILINE)
    m = pattern.search(current)
    if not m:
        return {"status": "skipped", "reason": "maxReplicas not found in values file"}
    if int(m.group(2)) >= new_max:
        return {"status": "skipped", "reason": f"maxReplicas is already {m.group(2)}"}
    key = ("hpa", new_max)
    if key in _opened:
        return {"status": "skipped", "reason": "PR already opened for this change"}
    updated = pattern.sub(rf"\g<1>{new_max}", current, count=1)
    extra = f"**Change:** `api.autoscaling.maxReplicas` {m.group(2)} -> {new_max}"
    result = _open_pr(
        f"hpa-max-{new_max}",
        updated,
        f"Raise API maxReplicas {m.group(2)} -> {new_max}",
        f"[oncall-agent] Raise API maxReplicas {m.group(2)} -> {new_max}",
        _body(bundle, d, redact, extra),
    )
    _opened.add(key)
    return result


HANDLERS = {"revert_last_change": _revert, "raise_hpa_max": _raise_hpa_max}


def propose(bundle, d, redact):
    kind = d.get("action", {}).get("type")
    if kind not in HANDLERS:
        return {"status": "skipped", "reason": f"no PR for action {kind!r}"}
    if not (ENABLED and TOKEN):
        return {"status": "disabled", "reason": "PR_ENABLED is false or no GITHUB_TOKEN"}
    try:
        return HANDLERS[kind](bundle, d, redact)
    except urllib.error.HTTPError as err:
        detail = err.read()[:200].decode(errors="replace")
        return {"status": "error", "reason": f"GitHub API {err.code}: {detail}"}
    except (OSError, ValueError, KeyError, IndexError) as err:
        return {"status": "error", "reason": str(err)[:200]}
