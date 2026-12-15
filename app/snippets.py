"""Local, parsed summary cards for supported email threads."""

from __future__ import annotations

import html as html_lib
import re
from html.parser import HTMLParser
from typing import Any

GITHUB_SUBJECT_RE = re.compile(
    r"^(?:(?:re|fw|fwd):\s*)*\[([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)\]\s*(.*)"
    r"\((PR|Issue)?\s*#(\d+)\)\s*$",
    re.IGNORECASE,
)
GITHUB_NOTIFICATIONS = "notifications@github.com"
COMMIT_RE = re.compile(r"^([0-9a-fA-F]{7,40})\s+(.+)$")
DEPLOYMENT_STATUSES = (
    "Ready",
    "Building",
    "Deploying",
    "Queued",
    "Error",
    "Failed",
    "Canceled",
    "Cancelled",
)
BLOCK_TAGS = {
    "p",
    "div",
    "br",
    "li",
    "tr",
    "td",
    "th",
    "table",
    "ul",
    "ol",
    "h1",
    "h2",
    "h3",
    "h4",
    "pre",
    "blockquote",
    "hr",
}


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip_depth = 0

    def handle_starttag(self, tag: str, _attrs: Any) -> None:
        tag = tag.lower()
        if tag in ("script", "style", "head"):
            self.skip_depth += 1
            return
        if tag in BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in ("script", "style", "head"):
            if self.skip_depth:
                self.skip_depth -= 1
            return
        if tag in BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self.skip_depth:
            self.parts.append(data)


class _TableExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[list[str]] = []
        self._row: list[str] | None = None
        self._cell: list[str] | None = None

    def handle_starttag(self, tag: str, _attrs: Any) -> None:
        tag = tag.lower()
        if tag == "tr":
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = []
        elif tag == "br" and self._cell is not None:
            self._cell.append(" ")

    def handle_data(self, data: str) -> None:
        if self._cell is not None:
            self._cell.append(data)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in ("td", "th") and self._cell is not None and self._row is not None:
            self._row.append(" ".join("".join(self._cell).split()))
            self._cell = None
        elif tag == "tr" and self._row is not None:
            if any(cell for cell in self._row):
                self.rows.append(self._row)
            self._row = None


def _html_to_text(value: str) -> str:
    parser = _TextExtractor()
    try:
        parser.feed(value or "")
        parser.close()
    except Exception:
        return ""
    return "".join(parser.parts)


def _message_text(message: dict[str, Any]) -> str:
    text = str(message.get("body_text") or "")
    if not text.strip():
        text = _html_to_text(str(message.get("body_html") or ""))
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _clean_lines(text: str) -> list[str]:
    lines: list[str] = []
    for raw in text.split("\n"):
        stripped = raw.strip()
        if (
            stripped in ("--", "—")
            or stripped.startswith("Reply to this email directly")
            or stripped.startswith("Unsubscribe from this thread")
            or stripped.startswith("You are receiving this because")
            or stripped.startswith("Message ID:")
        ):
            break
        if stripped.startswith("[vc]:"):
            continue
        lines.append(raw.rstrip())
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    return lines


def _actor(message: dict[str, Any], first_line: str) -> str:
    from_name = str(message.get("from_name") or "").strip()
    mention = re.match(r"@([A-Za-z0-9][A-Za-z0-9-]*(?:\[bot\])?)", first_line)
    if from_name and from_name.lower() not in ("github", "notifications"):
        return from_name
    if mention:
        return mention.group(1)
    return from_name or "GitHub"


def _plain_excerpt(value: str) -> str:
    text = re.sub(r"!\[[^\]]*\]\([^)]+\)", "", value)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"`([^`]+)`", r"\1", text)
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return ""
    if len(text) > 180:
        return text[:177].rstrip() + "…"
    return text


def _first_prose(lines: list[str]) -> str:
    collected: list[str] = []
    started = False
    for raw in lines:
        stripped = raw.strip()
        if not stripped:
            if started:
                break
            continue
        if stripped.startswith((">", "|", "```", "~~~")):
            if started:
                break
            continue
        if not started and (
            stripped.startswith(("+", "-", "@@"))
            or re.match(r"^\d+\s*[:.)]\s", stripped)
        ):
            continue
        collected.append(stripped)
        started = True
    return _plain_excerpt(" ".join(collected))


def _table_rows(html: str) -> list[list[str]]:
    if not html:
        return []
    parser = _TableExtractor()
    try:
        parser.feed(html)
        parser.close()
    except Exception:
        return []
    return parser.rows


def _vercel_deployments(message: dict[str, Any], text: str) -> list[dict[str, str]]:
    if "vercel" not in text.lower() and "vercel" not in str(
        message.get("from_name") or ""
    ).lower() and "vercel" not in str(message.get("body_html") or "").lower():
        return []
    deployments: list[dict[str, str]] = []
    for row in _table_rows(str(message.get("body_html") or "")):
        cells = [" ".join(cell.split()) for cell in row if cell.strip()]
        if not cells or cells[0].lower() == "project":
            continue
        project = cells[0]
        status = ""
        for candidate in cells[1:]:
            for known in DEPLOYMENT_STATUSES:
                if known.lower() in candidate.lower():
                    status = known
                    break
            if status:
                break
        if project and status:
            deployments.append({"project": project, "status": status})
        if len(deployments) >= 4:
            break
    if deployments:
        return deployments
    for raw in text.split("\n"):
        if "|" not in raw:
            continue
        cells = [
            _plain_excerpt(part)
            for part in raw.strip().strip("|").split("|")
        ]
        cells = [cell for cell in cells if cell]
        if len(cells) < 2 or cells[0].lower() == "project":
            continue
        project = cells[0]
        status = next(
            (
                known
                for known in DEPLOYMENT_STATUSES
                if any(known.lower() in cell.lower() for cell in cells[1:])
            ),
            "",
        )
        if project and status:
            deployments.append({"project": project, "status": status})
        if len(deployments) >= 4:
            break
    return deployments


def _push_commits(lines: list[str]) -> list[dict[str, str]]:
    commits: list[dict[str, str]] = []
    for raw in lines:
        stripped = raw.strip().lstrip("*•-").strip()
        match = COMMIT_RE.match(stripped)
        if not match:
            continue
        commits.append(
            {
                "sha": match.group(1)[:7],
                "title": match.group(2).strip(),
            }
        )
        if len(commits) >= 8:
            break
    return commits


def _github_activity(
    message: dict[str, Any], kind_label: str
) -> dict[str, Any] | None:
    lines = _clean_lines(_message_text(message))
    if not lines:
        return None
    first = lines[0].strip()
    lower = first.lower()
    actor = _actor(message, first)
    date = int(message.get("date") or 0)
    activity: dict[str, Any] = {
        "message_id": str(message.get("id") or ""),
        "actor": actor,
        "date": date,
    }

    def finish(activity_kind: str, action: str, **extra: Any) -> dict[str, Any]:
        activity.update({"kind": activity_kind, "action": action, **extra})
        return activity

    if re.search(r"\brequested your review\b", lower):
        return finish("review_requested", "requested your review")
    if re.search(r"\bapproved (?:this|these) (?:pull request|changes)\b", lower):
        return finish(
            "approved",
            "approved the pull request"
            if kind_label == "pull request"
            else "approved the changes",
            note=_first_prose(lines[1:]),
        )
    if re.search(r"\brequested changes\b", lower):
        return finish(
            "changes_requested", "requested changes", note=_first_prose(lines[1:])
        )
    merged = re.search(r"\bmerged #(\d+) into (.+?)[.]?\s*$", first, re.I)
    if merged:
        branch = merged.group(2).strip().rstrip(".")
        return finish(
            "merged", f"merged #{merged.group(1)} into {branch}"
        )
    if re.search(r"^closed #\d+", first, re.I) or re.search(
        r"\bclosed (?:this|the) (?:pull request|issue)\b", lower
    ):
        number = re.search(r"#(\d+)", first)
        return finish(
            "closed", f"closed #{number.group(1)}" if number else "closed the pull request"
        )
    if re.search(r"^reopened #\d+", first, re.I) or re.search(
        r"\breopened (?:this|the) (?:pull request|issue)\b", lower
    ):
        number = re.search(r"#(\d+)", first)
        return finish(
            "reopened", f"reopened #{number.group(1)}" if number else "reopened the pull request"
        )
    pushed = re.search(r"\bpushed (\d+) commits?\b", lower)
    if pushed:
        count = int(pushed.group(1))
        commits = _push_commits(lines[1:])
        return finish(
            "pushed",
            f"pushed {count} commit" + ("" if count == 1 else "s"),
            commits=commits,
            commit_count=count,
        )
    deployments = _vercel_deployments(message, "\n".join(lines))
    if deployments:
        return finish("deployment", "deployment update", deployments=deployments)
    if re.search(
        r"\bleft a comment\b|\bcommented on (?:this|the) (?:pull request|issue)\b",
        lower,
    ):
        return finish(
            "commented",
            f"commented on the {kind_label}",
            note=_first_prose(lines[1:]),
        )
    if re.search(r"\bmentioned you\b", lower):
        return finish("mentioned", "mentioned you")
    if re.search(r"\bassigned you\b", lower):
        return finish("assigned", "assigned you")
    if re.search(r"\bopened (?:this|a new) (?:pull request|issue)\b", lower):
        return finish("opened", f"opened the {kind_label}")
    if re.search(r"\badded the .+? label\b", lower):
        label = re.search(r"\badded the (.+?) label\b", first, re.I)
        return finish(
            "labeled", f"added the {label.group(1)} label" if label else "updated labels"
        )
    return None


def github_snippet(
    thread: dict[str, Any], messages: list[dict[str, Any]]
) -> dict[str, Any] | None:
    subject = html_lib.unescape(str(thread.get("subject") or "")).strip()
    match = GITHUB_SUBJECT_RE.match(subject)
    if not match:
        return None
    repo = match.group(1)
    title = match.group(2).strip() or f"{repo}#{match.group(4)}"
    kind = (
        "pull_request"
        if (match.group(3) or "").upper() == "PR"
        else "issue"
    )
    number = int(match.group(4))
    kind_label = "pull request" if kind == "pull_request" else "issue"
    ordered = sorted(messages, key=lambda message: int(message.get("date") or 0))
    github_messages = [
        message
        for message in ordered
        if str(message.get("from_email") or "").strip().lower()
        == GITHUB_NOTIFICATIONS
    ]
    if not github_messages:
        return None
    activities: list[dict[str, Any]] = []
    for message in github_messages:
        activity = _github_activity(message, kind_label)
        if activity:
            activities.append(activity)
    if not activities:
        return None
    activities.sort(key=lambda activity: int(activity.get("date") or 0))

    state = "open"
    review_state: str | None = None
    for activity in activities:
        activity_kind = activity.get("kind")
        if activity_kind == "merged":
            state = "merged"
        elif activity_kind == "closed":
            state = "closed"
        elif activity_kind == "reopened":
            state = "open"
            review_state = None
        elif activity_kind == "pushed":
            review_state = None
        elif activity_kind == "approved":
            review_state = "approved"
        elif activity_kind == "changes_requested":
            review_state = "changes_requested"
        elif activity_kind == "review_requested":
            review_state = "review_requested"

    if state == "merged":
        status, tone = "Merged", "merged"
    elif state == "closed":
        status, tone = "Closed", "closed"
    elif review_state == "approved":
        status, tone = "Approved", "approved"
    elif review_state == "changes_requested":
        status, tone = "Changes requested", "changes"
    elif review_state == "review_requested":
        status, tone = "Review requested", "review"
    else:
        status, tone = "Open", "open"

    path = "pull" if kind == "pull_request" else "issues"
    return {
        "id": "github",
        "provider": "GitHub",
        "kind": kind,
        "title": title,
        "repo": repo,
        "number": number,
        "url": f"https://github.com/{repo}/{path}/{number}",
        "status": status,
        "tone": tone,
        "activities": activities,
    }


def extract_snippets(
    thread: dict[str, Any], messages: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    snippets: list[dict[str, Any]] = []
    github = github_snippet(thread, messages)
    if github:
        snippets.append(github)
    return snippets
